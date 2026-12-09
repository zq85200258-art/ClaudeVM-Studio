#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$StatePath = '',
    [string]$ExpectedExitIP = '',
    [string]$GuestProfileDir = $env:USERPROFILE,
    [string]$GuestWorkRoot = 'C:\CCWork'
)

$ErrorActionPreference = 'Stop'
if (-not $StatePath) {
    $StatePath = Join-Path $GuestWorkRoot 'state\statusline-rate-limits.json'
} elseif (-not [System.IO.Path]::IsPathRooted($StatePath)) {
    $StatePath = Join-Path $GuestProfileDir $StatePath
}

# A headless caller can require the runner's verified egress without polling the network.
if ($ExpectedExitIP -and $env:CLAUDE_VM_VERIFIED_EXIT_IP -ne $ExpectedExitIP) {
    [Console]::WriteLine('Claude | egress verification failed')
    exit 1
}

function Get-QuotaField {
    param($Object, [string]$Name)
    if ($null -ne $Object) {
        $property = $Object.PSObject.Properties[$Name]
        if ($null -ne $property) { return ,$property.Value }
    }
}

function Convert-QuotaPercent {
    param($Value)
    if ($Value -isnot [ValueType] -or $Value -is [bool]) { return }
    $number = [double]0
    $culture = [Globalization.CultureInfo]::InvariantCulture
    if (-not [double]::TryParse([Convert]::ToString($Value, $culture), [Globalization.NumberStyles]::Float, $culture, [ref]$number)) { return }
    if ([double]::IsNaN($number) -or $number -lt 0 -or $number -gt 100) { return }
    $rounded = [Math]::Round($number, 1)
    if ($rounded -eq [Math]::Truncate($rounded)) { return [int]$rounded }
    return $rounded
}

function Convert-QuotaTime {
    param($Value)
    if ($Value -is [DateTimeOffset]) { return $Value.ToUniversalTime() }
    if ($Value -is [DateTime]) { return [DateTimeOffset]($Value.ToUniversalTime()) }
    if ($Value -isnot [string] -and ($Value -isnot [ValueType] -or $Value -is [bool])) { return }
    $culture = [Globalization.CultureInfo]::InvariantCulture
    $epoch = [double]0
    if ([double]::TryParse([Convert]::ToString($Value, $culture), [Globalization.NumberStyles]::Float, $culture, [ref]$epoch)) {
        if ([double]::IsNaN($epoch) -or [double]::IsInfinity($epoch) -or $epoch -le 0) { return }
        try {
            $ms = if ($epoch -ge 1e12) { $epoch } else { $epoch * 1000 }
            return [DateTimeOffset]::FromUnixTimeMilliseconds([long][Math]::Truncate($ms))
        } catch { return }
    }
    $time = [DateTimeOffset]::MinValue
    if ($Value -is [string] -and $Value -match '^\d{4}-\d{2}-\d{2}T' -and
        [DateTimeOffset]::TryParse($Value, $culture, [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$time)) {
        return $time.ToUniversalTime()
    }
}

function Get-QuotaWindow {
    param($Object)
    $percent = Convert-QuotaPercent (Get-QuotaField $Object 'used_percentage')
    if ($null -eq $percent) { $percent = Convert-QuotaPercent (Get-QuotaField $Object 'used_percent') }
    $reset = Convert-QuotaTime (Get-QuotaField $Object 'resets_at')
    if ($null -eq $reset) { $reset = Convert-QuotaTime (Get-QuotaField $Object 'resetsAt') }
    if ($null -ne $percent -or $null -ne $reset) {
        return @{ used_percent = $percent; resets_at = $reset }
    }
}

function Test-SameQuotaWindow {
    param([string]$Name, $OldReset, $OldSampledAt, $NewReset, [DateTimeOffset]$Now)
    if ($null -ne $OldReset) {
        return ($Now -lt $OldReset -and [Math]::Abs(($NewReset - $OldReset).TotalSeconds) -le 180)
    }
    $windowDurationSec = if ($Name -eq 'five_hour') { 5 * 3600 } else { 7 * 86400 }
    return (($NewReset - $OldSampledAt).TotalSeconds -le ($windowDurationSec + 180))
}

function Write-QuotaCache {
    param([string]$Path, [hashtable]$Windows, [DateTimeOffset]$Now)

    $gate = New-Object System.Threading.Mutex($false, 'Local\ClaudeVMBridgeStatusLineQuota')
    $held = $false
    $tmp = $null
    try {
        try { $held = $gate.WaitOne(500) }
        catch [System.Threading.AbandonedMutexException] { $held = $true }
        if (-not $held) { return }

        $path = [System.IO.Path]::GetFullPath($Path)
        $previous = $null
        if ([System.IO.File]::Exists($path)) {
            try { $previous = [System.IO.File]::ReadAllText($path) | ConvertFrom-Json -ErrorAction Stop } catch {}
        }
        $stamp = $Now.ToString('o')
        $previousStamp = Convert-QuotaTime (Get-QuotaField $previous 'sampled_at')
        $cacheStamp = if ($null -ne $previousStamp -and $previousStamp -gt $Now -and $previousStamp -le $Now.AddSeconds(300)) {
            $previousStamp.ToString('o')
        } else { $stamp }
        $cache = [ordered]@{ version = 1; source_kind = 'claude_code_statusline'; sampled_at = $cacheStamp }
        foreach ($name in @('five_hour', 'seven_day', 'seven_day_opus')) {
            $old = Get-QuotaField $previous $name
            $oldPercent = Convert-QuotaPercent (Get-QuotaField $old 'used_percent')
            $oldReset = Convert-QuotaTime (Get-QuotaField $old 'resets_at')
            $oldStamp = Convert-QuotaTime (Get-QuotaField $old 'sampled_at')
            $maxAgeHours = if ($name -eq 'five_hour') { 5 } else { 168 }
            $window = [ordered]@{ used_percent = $null; resets_at = $null; sampled_at = $null }
            if ($null -ne $oldStamp -and $oldStamp -ge $Now.AddHours(-$maxAgeHours) -and $oldStamp -le $Now.AddSeconds(300) -and
                ($null -eq $oldReset -or $oldReset -ge $Now)) {
                $window.used_percent = $oldPercent
                $window.resets_at = if ($null -ne $oldReset) { $oldReset.ToString('o') } else { $null }
                $window.sampled_at = $oldStamp.ToString('o')
            }
            if ($Windows.ContainsKey($name) -and ($null -eq $window.sampled_at -or $oldStamp -le $Now)) {
                $update = $Windows[$name]
                $reset = $update.resets_at
                if (($null -eq $reset -or $reset -ge $Now) -and
                    ($null -ne $update.used_percent -or $null -ne $reset)) {
                    if ($null -eq $update.used_percent -and $null -ne $window.used_percent -and
                        -not (Test-SameQuotaWindow $name $oldReset $oldStamp $reset $Now)) {
                        $window.used_percent = $null
                    }
                    if ($null -ne $update.used_percent) { $window.used_percent = $update.used_percent }
                    if ($null -ne $update.used_percent -or $null -eq $window.used_percent) {
                        $window.sampled_at = $stamp
                    }
                    if ($null -ne $reset) { $window.resets_at = $reset.ToString('o') }
                }
            }
            $cache[$name] = $window
        }

        $null = [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($path))
        $tmp = '{0}.{1}.tmp' -f $path, [guid]::NewGuid().ToString('N')
        $encoding = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($tmp, ($cache | ConvertTo-Json -Depth 5), $encoding)
        if ([System.IO.File]::Exists($path)) {
            for ($attempt = 0; $attempt -le 3; $attempt++) {
                try {
                    [System.IO.File]::Replace($tmp, $path, [NullString]::Value)
                    break
                } catch [System.IO.IOException] {
                    if ($attempt -eq 3) { throw }
                    Start-Sleep -Milliseconds 50
                }
            }
        } else {
            [System.IO.File]::Move($tmp, $path)
        }
        return $cache
    } finally {
        if ($tmp -and [System.IO.File]::Exists($tmp)) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
        if ($held) { $gate.ReleaseMutex() }
        $gate.Dispose()
    }
}

$label = 'Claude'
$summary = @()
try {
    if ([Console]::IsInputRedirected) {
        $inputJson = [Console]::In.ReadToEnd()
        if (-not [string]::IsNullOrWhiteSpace($inputJson)) {
            $inputData = ConvertFrom-Json -InputObject $inputJson
            $displayName = Get-QuotaField (Get-QuotaField $inputData 'model') 'display_name'
            if ($displayName -is [string]) {
                $safeName = ($displayName -creplace '[^A-Za-z0-9 .-]', '').Trim()
                if ($safeName) { $label = $safeName }
            }

            $now = [DateTimeOffset]::UtcNow
            $rates = Get-QuotaField $inputData 'rate_limits'
            $windows = @{}
            foreach ($name in @('five_hour', 'seven_day', 'seven_day_opus')) {
                $window = Get-QuotaWindow (Get-QuotaField $rates $name)
                if ($null -ne $window) {
                    $windows[$name] = $window
                }
            }

            if ($windows.Count -gt 0) {
                $cache = $null
                try { $cache = Write-QuotaCache -Path $StatePath -Windows $windows -Now $now } catch {}
                $labels = [ordered]@{ five_hour = '5h'; seven_day = '7d'; seven_day_opus = '7d Opus' }
                foreach ($name in $labels.Keys) {
                    if (-not $windows.ContainsKey($name)) { continue }
                    $percent = $windows[$name].used_percent
                    $reset = $windows[$name].resets_at
                    if ($null -ne $cache) {
                        $percent = $cache[$name].used_percent
                        $reset = Convert-QuotaTime $cache[$name].resets_at
                    }
                    if ($null -ne $percent -and ($null -eq $reset -or $reset -ge $now)) {
                        $summary += '{0} {1}%' -f $labels[$name], $percent.ToString([Globalization.CultureInfo]::InvariantCulture)
                    }
                }
            }
        }
    }
} catch {}
try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    [Console]::WriteLine((@($label) + $summary) -join ' | ')
} catch {}
exit 0
