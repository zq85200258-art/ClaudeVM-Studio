#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$JobId,
    [ValidateSet('ask', 'code')][string]$Mode = 'ask',
    [string]$ProjectSlug = 'default',
    [Parameter(Mandatory = $true)][string]$PromptFile,
    [ValidateSet('opus', 'sonnet')][string]$Model = 'opus',
    [string]$ResumeSessionId = '',
    [int]$MaxTurns = 10,
    [switch]$AllowBash,
    [int]$TimeoutSec = 420,
    [string]$Effort = '',
    [string]$ExpectedExitIP = '',
    [string]$ExpectedCountry = '',
    [string]$TraceUrl = '',
    [bool]$RequireRouteProof = $false,
    [System.Collections.IDictionary]$VerifiedRoute,
    [bool]$DisableNonessentialTraffic = $false,
    [string]$GuestProfileDir = $env:USERPROFILE,
    [Parameter(Mandatory = $true)][string]$GuestWorkspaceRoot,
    [Parameter(Mandatory = $true)][string]$GuestControlRoot,
    [Parameter(Mandatory = $true)][string]$StreamCache,
    [Parameter(Mandatory = $true)][string]$CacheMutex
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}
$OutputEncoding = New-Object System.Text.UTF8Encoding($false)

$stopwatch = [System.Diagnostics.Stopwatch]::StartNew()

$devicePattern = '^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])$'
if ($JobId -cnotmatch '\A[A-Za-z0-9](?:[A-Za-z0-9._-]{0,79}[A-Za-z0-9_-])?\z' -or
    ($JobId -split '\.', 2)[0] -match $devicePattern -or
    $ProjectSlug -cnotmatch '\A[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?\z' -or
    ($ProjectSlug -split '\.', 2)[0] -match $devicePattern -or $ProjectSlug.Contains('..')) {
    throw 'Invalid job or project identifier.'
}

function Assert-GuestPath {
    param([string]$Path)
    while ($Path) {
        try {
            $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Guest path contains a reparse point.' }
        } catch [System.Management.Automation.ItemNotFoundException] {}
        $Path = [IO.Path]::GetDirectoryName($Path)
    }
}

function Resolve-GuestOutputPath {
    param([string]$Root, [string]$Relative)
    if (-not $Relative -or $Relative -match '[^\x20-\x7e]|[:*?"<>|]') { throw 'Unsafe guest output path.' }
    foreach ($part in ($Relative -split '[\\/]')) {
        if (-not $part -or $part -ieq '.mcp.json' -or $part.EndsWith('.') -or $part.EndsWith(' ') -or
            ($part -split '\.', 2)[0].TrimEnd(' ') -match $devicePattern) { throw 'Unsafe guest output component.' }
    }
    $path = [IO.Path]::GetFullPath((Join-Path $Root $Relative))
    if (-not $path.StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Guest output path escapes its root.'
    }
    Assert-GuestPath $path
    return $path
}

if (($StreamCache -cnotmatch '\A[0-9a-f]{32}\.json\z' -and $StreamCache -cne 'cli-rate-limits.json') -or
    ($CacheMutex -cnotmatch '\A[0-9a-f]{32}\z' -and $CacheMutex -cne 'ClaudeVMBridgeStreamQuota')) {
    throw 'Invalid guest cache enrollment.'
}
$runDir = Join-Path (Join-Path $GuestControlRoot 'runs') $JobId
$outputsDir = Join-Path $runDir 'outputs'
$workspaceDir = Join-Path $GuestWorkspaceRoot $ProjectSlug
$resultPath = Join-Path $runDir 'result.json'
$claudeBin = Join-Path $GuestProfileDir '.local\bin'
$claudeExe = Join-Path $claudeBin 'claude.exe'
$gitRoot = Join-Path $env:ProgramFiles 'Git'
$gitBashPath = Join-Path $gitRoot 'bin\bash.exe'

foreach ($directory in @($runDir, $outputsDir, $workspaceDir)) {
    Assert-GuestPath $directory
    $null = [IO.Directory]::CreateDirectory($directory)
}

function Write-Utf8NoBom {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Content
    )
    $parent = Split-Path -Path $Path -Parent
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $enc)
}

function Get-QuotaField {
    param($Object, [string]$Name)
    if ($null -ne $Object) {
        $property = $Object.PSObject.Properties[$Name]
        if ($null -ne $property) { return ,$property.Value }
    }
}

function Convert-QuotaPercent {
    param($Value, [switch]$FractionAllowed, [string]$Status = '')
    if ($Value -isnot [ValueType] -and -not ($FractionAllowed -and $Value -is [string])) { return }
    if ($Value -is [bool]) { return }
    $number = [double]0
    $culture = [Globalization.CultureInfo]::InvariantCulture
    if (-not [double]::TryParse([Convert]::ToString($Value, $culture), [Globalization.NumberStyles]::Float, $culture, [ref]$number)) { return }
    if ([double]::IsNaN($number) -or $number -lt 0 -or $number -gt 100) { return }
    if ($FractionAllowed) {
        if ($number -gt 0 -and $number -lt 1) {
            $number *= 100
        } elseif ($number -eq 1 -and ($Status -ieq 'rejected' -or $Value -is [double] -or
                $Value -is [decimal] -or ($Value -is [string] -and $Value -match '\.'))) {
            $number = 100
        }
    }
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

function Convert-QuotaStatus {
    param($Value)
    if ($Value -is [string] -and $Value -in @('allowed', 'allowed_warning', 'rejected')) { return $Value.ToLowerInvariant() }
}

function Test-SameQuotaWindow {
    param([string]$Name, $OldReset, $OldSampledAt, $NewReset, [DateTimeOffset]$Now)
    if ($null -ne $OldReset) {
        return ($Now -lt $OldReset -and [Math]::Abs(($NewReset - $OldReset).TotalSeconds) -le 180)
    }
    $windowDurationSec = if ($Name -eq 'five_hour') { 5 * 3600 } else { 7 * 86400 }
    return (($NewReset - $OldSampledAt).TotalSeconds -le ($windowDurationSec + 180))
}

function Set-AtomicFile {
    param([string]$TempPath, [string]$Path)
    if (-not [System.IO.File]::Exists($Path)) {
        [System.IO.File]::Move($TempPath, $Path)
        return
    }
    for ($attempt = 0; $attempt -le 3; $attempt++) {
        try {
            [System.IO.File]::Replace($TempPath, $Path, [NullString]::Value)
            break
        } catch [System.IO.IOException] {
            if ($attempt -eq 3) { throw }
            Start-Sleep -Milliseconds 50
        }
    }
}

function Write-QuotaCache {
    param([string]$Path, [hashtable]$Windows, [DateTimeOffset]$Now)

    $gate = [Threading.Mutex]::new($false, ('Global\' + $CacheMutex))
    $held = $false
    $tmp = $null
    try {
        try { $held = $gate.WaitOne(500) }
        catch [System.Threading.AbandonedMutexException] { $held = $true }
        if (-not $held) { return }

        $path = [System.IO.Path]::GetFullPath($Path)
        Assert-GuestPath $path
        $previous = $null
        if ([System.IO.File]::Exists($path)) {
            try { $previous = [System.IO.File]::ReadAllText($path) | ConvertFrom-Json -ErrorAction Stop } catch {}
        }
        $stamp = $Now.ToString('o')
        $previousStamp = Convert-QuotaTime (Get-QuotaField $previous 'sampled_at')
        $cacheStamp = if ($null -ne $previousStamp -and $previousStamp -gt $Now -and $previousStamp -le $Now.AddSeconds(300)) {
            $previousStamp.ToString('o')
        } else { $stamp }
        $cache = [ordered]@{ version = 1; source_kind = 'claude_code_stream'; sampled_at = $cacheStamp }
        foreach ($name in @('five_hour', 'seven_day', 'seven_day_opus')) {
            $old = Get-QuotaField $previous $name
            $oldPercent = Convert-QuotaPercent (Get-QuotaField $old 'used_percent')
            $oldReset = Convert-QuotaTime (Get-QuotaField $old 'resets_at')
            $oldStamp = Convert-QuotaTime (Get-QuotaField $old 'sampled_at')
            $maxAgeHours = if ($name -eq 'five_hour') { 5 } else { 168 }
            $window = [ordered]@{ used_percent = $null; resets_at = $null; sampled_at = $null; status = $null }
            if ($null -ne $oldStamp -and $oldStamp -ge $Now.AddHours(-$maxAgeHours) -and $oldStamp -le $Now.AddSeconds(300) -and
                ($null -eq $oldReset -or $oldReset -ge $Now)) {
                $window.used_percent = $oldPercent
                $window.resets_at = if ($null -ne $oldReset) { $oldReset.ToString('o') } else { $null }
                $window.sampled_at = $oldStamp.ToString('o')
                $window.status = Convert-QuotaStatus (Get-QuotaField $old 'status')
            }
            if ($Windows.ContainsKey($name) -and ($null -eq $window.sampled_at -or $oldStamp -le $Now)) {
                $update = $Windows[$name]
                $reset = $update.resets_at
                if (($null -eq $reset -or $reset -ge $Now) -and
                    ($null -ne $update.used_percent -or $null -ne $reset)) {
                    if ($null -eq $update.used_percent -and $null -ne $window.used_percent -and
                        -not (Test-SameQuotaWindow $name $oldReset $oldStamp $reset $Now)) {
                        $window.used_percent = $null
                        $window.status = $null
                    }
                    if ($null -ne $update.used_percent) { $window.used_percent = $update.used_percent }
                    if ($null -ne $update.used_percent -or $null -eq $window.used_percent) {
                        $window.sampled_at = $stamp
                    }
                    if ($null -ne $reset) { $window.resets_at = $reset.ToString('o') }
                    if ($update.status) { $window.status = $update.status }
                }
            }
            $cache[$name] = $window
        }

        $null = [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($path))
        $tmp = '{0}.{1}.tmp' -f $path, [guid]::NewGuid().ToString('N')
        $encoding = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($tmp, ($cache | ConvertTo-Json -Depth 5), $encoding)
        Set-AtomicFile -TempPath $tmp -Path $path
        return $cache
    } finally {
        if ($tmp -and [System.IO.File]::Exists($tmp)) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
        if ($held) { $gate.ReleaseMutex() }
        $gate.Dispose()
    }
}

function Add-StreamQuotaWindow {
    param([hashtable]$Windows, [string]$Name, $Percent, $Reset, $Status, [DateTimeOffset]$Now = [DateTimeOffset]::UtcNow)
    if ($null -eq $Percent -and $null -eq $Reset) { return }
    if (-not $Windows.ContainsKey($Name)) {
        $Windows[$Name] = @{ used_percent = $null; resets_at = $null; status = $null }
    }
    if ($null -ne $Reset -and $Reset -lt $Now) { return }
    $window = $Windows[$Name]
    if ($null -ne $Percent) {
        $window.used_percent = $Percent
    } elseif ($null -ne $window.used_percent -and -not (Test-SameQuotaWindow $Name $window.resets_at $Now $Reset $Now)) {
        $window.used_percent = $null
        $window.status = $null
    }
    if ($null -ne $Reset) { $window.resets_at = $Reset }
    if ($Status) { $window.status = $Status }
}

function Read-ClaudeOutput {
    param([string]$Text, [DateTimeOffset]$Now = [DateTimeOffset]::UtcNow)
    $lines = $Text -split "\r?\n"
    $frames = New-Object System.Collections.Generic.List[object]
    $wholeJson = $false
    if ($Text.TrimStart().StartsWith('[')) {
        try {
            $decoded = ConvertFrom-Json -InputObject $Text -ErrorAction Stop
            foreach ($frame in $decoded) { if ($null -ne $frame) { $frames.Add($frame) } }
            $wholeJson = $true
        } catch {}
    }
    if ($frames.Count -eq 0) {
        foreach ($line in $lines) {
            $line = $line.Trim()
            if ($line.StartsWith('{') -and $line.EndsWith('}')) {
                try {
                    $frame = ConvertFrom-Json -InputObject $line -ErrorAction Stop
                    if ($null -ne $frame) { $frames.Add($frame) }
                } catch {}
            }
        }
    }
    if ($frames.Count -eq 0 -and $Text.TrimStart().StartsWith('{')) {
        try {
            $frame = ConvertFrom-Json -InputObject $Text -ErrorAction Stop
            if ($null -ne $frame) { $frames.Add($frame) }
            $wholeJson = $true
        } catch {}
    }

    $parsed = $null
    $sawResultFrame = $false
    $sessionId = ''
    $lastText = ''
    $rateLimitRejected = $false
    $streamError = $false
    $windows = @{}
    $rateTypes = @{ fivehour = 'five_hour'; sevenday = 'seven_day'; sevendayopus = 'seven_day_opus' }
    foreach ($frame in $frames) {
        $type = Get-QuotaField $frame 'type'
        $frameSessionId = Get-QuotaField $frame 'session_id'
        if ($frameSessionId -is [string] -and -not [string]::IsNullOrWhiteSpace($frameSessionId)) {
            $sessionId = $frameSessionId
        }
        if ($type -eq 'result') {
            $parsed = $frame
            $hasTerminalField = (
                ((Get-QuotaField $frame 'is_error') -is [bool]) -or
                ((Get-QuotaField $frame 'subtype') -is [string] -and -not [string]::IsNullOrWhiteSpace((Get-QuotaField $frame 'subtype'))) -or
                ($null -ne $frame.PSObject.Properties['result'] -and $null -ne $frame.result) -or
                ($null -ne $frame.PSObject.Properties['error'] -and $null -ne $frame.error) -or
                ($null -ne $frame.PSObject.Properties['errors'] -and $null -ne $frame.errors)
            )
            if ($hasTerminalField) { $sawResultFrame = $true }
        } elseif (-not $type -and $null -ne $frame.PSObject.Properties['result']) {
            $parsed = $frame
        }

        if ((Get-QuotaField $frame 'is_error') -eq $true) { $streamError = $true }
        $message = Get-QuotaField $frame 'message'
        if ($type -eq 'assistant') {
            $content = Get-QuotaField $message 'content'
            if ($null -eq $content) { $content = Get-QuotaField $frame 'content' }
            $text = if ($content -is [string]) { $content } else {
                $blocks = foreach ($block in $content) {
                    if ((Get-QuotaField $block 'type') -eq 'text') { Get-QuotaField $block 'text' }
                }
                $blocks -join "`n"
            }
            if (-not [string]::IsNullOrWhiteSpace($text)) { $lastText = $text }
        }

        $errorDetail = Get-QuotaField $frame 'error'
        if ($null -eq $errorDetail) { $errorDetail = Get-QuotaField $message 'error' }
        if ($null -eq $errorDetail -and ($type -eq 'error' -or (Get-QuotaField $frame 'subtype') -match '(^|_)error($|_)')) {
            $errorDetail = $message
        }
        if ($null -eq $errorDetail) { $errorDetail = Get-QuotaField $frame 'error_message' }
        if ($null -ne $errorDetail -and $errorDetail -isnot [string]) {
            $errorDetail = Get-QuotaField $errorDetail 'message'
        }
        if ($errorDetail -is [string] -and -not [string]::IsNullOrWhiteSpace($errorDetail)) {
            $lastText = $errorDetail
        }
        foreach ($detail in (Get-QuotaField $frame 'errors')) {
            if ($detail -isnot [string]) { $detail = Get-QuotaField $detail 'message' }
            if ($detail -is [string] -and -not [string]::IsNullOrWhiteSpace($detail)) { $lastText = $detail }
        }
        if ($type -eq 'rate_limit_event') {
            $info = Get-QuotaField $frame 'rate_limit_info'
            $status = Convert-QuotaStatus (Get-QuotaField $info 'status')
            if ($null -eq $status) { $status = Convert-QuotaStatus (Get-QuotaField $frame 'status') }
            if ($status -eq 'rejected') { $rateLimitRejected = $true }
            $kind = Get-QuotaField $info 'rateLimitType'
            if ($kind -is [string]) {
                $name = $rateTypes[($kind -replace '[_-]', '')]
                if ($name) {
                    $percent = Convert-QuotaPercent (Get-QuotaField $info 'utilization') -FractionAllowed -Status $status
                    $reset = Convert-QuotaTime (Get-QuotaField $info 'resetsAt')
                    if ($null -eq $reset) { $reset = Convert-QuotaTime (Get-QuotaField $info 'resets_at') }
                    Add-StreamQuotaWindow $windows $name $percent $reset $status $Now
                }
            }
        }
        $rates = Get-QuotaField $frame 'rate_limits'
        if ($null -ne $rates) {
            foreach ($name in @('five_hour', 'seven_day', 'seven_day_opus')) {
                $source = Get-QuotaField $rates $name
                $window = Get-QuotaWindow $source
                if ($null -ne $window) {
                    Add-StreamQuotaWindow $windows $name $window.used_percent $window.resets_at (Convert-QuotaStatus (Get-QuotaField $source 'status')) $Now
                }
            }
        }
    }
    if (-not $lastText -and $null -eq $parsed) {
        # Keep plain stdout diagnostics without treating telemetry frames as assistant text.
        if ($frames.Count -eq 0) {
            $lastText = $Text.Trim()
        } elseif (-not $wholeJson) {
            $plainLines = foreach ($line in $lines) {
                $line = $line.Trim()
                if ($line -and -not $line.StartsWith('{')) { $line }
            }
            $lastText = ($plainLines -join "`n").Trim()
        }
        $lastText = $lastText.Substring(0, [Math]::Min(4096, $lastText.Length))
    }
    return @{
        result = $parsed
        saw_result_frame = $sawResultFrame
        windows = $windows
        session_id = $sessionId
        last_text = $lastText
        stream_error = $streamError
        rate_limit_rejected = $rateLimitRejected
    }
}

function Write-ResultJson {
    param(
        [string]$State,
        [AllowNull()][string]$SessionId = '',
        [string]$ResponseText = '',
        [string[]]$ChangedFiles = @(),
        [string]$ErrorText = '',
        [object]$RawCliMeta = $null
    )
    $stopwatch.Stop()
    $cfList = New-Object System.Collections.Generic.List[string]
    if ($null -ne $ChangedFiles) {
        foreach ($cf in $ChangedFiles) {
            if (-not [string]::IsNullOrEmpty($cf)) {
                $cfList.Add([string]$cf)
            }
        }
    }
    $cfArray = [string[]]$cfList.ToArray()
    $sessionUuidRegex = '\A[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\z'
    $cleanSessionId = if ($null -ne $SessionId -and $SessionId -cmatch $sessionUuidRegex) { [string]$SessionId } else { $null }
    $metaToWrite = $RawCliMeta
    $payload = [ordered]@{
        job_id        = $JobId
        state         = $State
        finished_at   = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        model         = $Model
        session_id    = $cleanSessionId
        response_text = $ResponseText
        changed_files = $cfArray
        duration_ms   = [int64]$stopwatch.ElapsedMilliseconds
        error         = $ErrorText
        raw_cli_meta  = $metaToWrite
    }
    Assert-GuestPath $resultPath
    $utf8Check = New-Object System.Text.UTF8Encoding($false)
    $maxResultBytes = 3984588
    $hardMaxResultBytes = 4194303
    $json = $payload | ConvertTo-Json -Depth 10
    if ($utf8Check.GetByteCount($json) -gt $maxResultBytes) {
        $trimmedMeta = [ordered]@{}
        if ($metaToWrite -is [System.Collections.IDictionary]) {
            foreach ($k in $metaToWrite.Keys) {
                if ($k -notin @('stderr', 'diagnostic', 'permission_denials')) {
                    $trimmedMeta[$k] = $metaToWrite[$k]
                }
            }
        } elseif ($null -ne $metaToWrite -and $metaToWrite.PSObject) {
            foreach ($prop in $metaToWrite.PSObject.Properties) {
                if ($prop.Name -notin @('stderr', 'diagnostic', 'permission_denials')) {
                    $trimmedMeta[$prop.Name] = $prop.Value
                }
            }
        }
        $trimmedMeta['truncated'] = $true
        $payload['raw_cli_meta'] = $trimmedMeta
        $json = $payload | ConvertTo-Json -Depth 10
        if ($utf8Check.GetByteCount($json) -gt $maxResultBytes) {
            $payload['raw_cli_meta'] = [ordered]@{ truncated = $true }
            if ($metaToWrite -is [System.Collections.IDictionary] -and $metaToWrite.Contains('exit_code')) {
                $payload['raw_cli_meta']['exit_code'] = $metaToWrite['exit_code']
            }
            $json = $payload | ConvertTo-Json -Depth 10
        }
        if ($utf8Check.GetByteCount($json) -gt $maxResultBytes -and $payload['error'] -and $payload['error'].Length -gt 8192) {
            $payload['error'] = $payload['error'].Substring(0, 8192)
            $json = $payload | ConvertTo-Json -Depth 10
        }
        if ($utf8Check.GetByteCount($json) -gt $maxResultBytes -and $payload['response_text']) {
            $low = 0
            $high = $payload['response_text'].Length
            $bestText = ''
            while ($low -le $high) {
                $mid = [int](($low + $high) / 2)
                $payload['response_text'] = $ResponseText.Substring(0, $mid)
                $candidateJson = $payload | ConvertTo-Json -Depth 10
                if ($utf8Check.GetByteCount($candidateJson) -le $maxResultBytes) {
                    $bestText = $payload['response_text']
                    $json = $candidateJson
                    $low = $mid + 1
                } else {
                    $high = $mid - 1
                }
            }
            $payload['response_text'] = $bestText
            $json = $payload | ConvertTo-Json -Depth 10
        }
    }
    $utf8Bytes = $utf8Check.GetBytes($json)
    if ($utf8Bytes.Length -gt $hardMaxResultBytes) {
        $payload = [ordered]@{
            job_id        = $JobId
            state         = 'error'
            finished_at   = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
            model         = $Model
            session_id    = $cleanSessionId
            response_text = ''
            changed_files = [string[]]@()
            duration_ms   = [int64]$stopwatch.ElapsedMilliseconds
            error         = 'Guest result envelope exceeded the 4 MiB transport byte limit.'
            raw_cli_meta  = [ordered]@{ truncated = $true }
        }
        $json = $payload | ConvertTo-Json -Depth 5
        $utf8Bytes = $utf8Check.GetBytes($json)
    }
    $tmpPath = '{0}.{1}.tmp' -f $resultPath, [guid]::NewGuid().ToString('N')
    try {
        $parent = Split-Path -Path $tmpPath -Parent
        if ($parent -and -not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Force -Path $parent | Out-Null
        }
        [System.IO.File]::WriteAllBytes($tmpPath, $utf8Bytes)
        Set-AtomicFile -TempPath $tmpPath -Path $resultPath
    } finally {
        if ([System.IO.File]::Exists($tmpPath)) {
            Remove-Item -LiteralPath $tmpPath -Force -ErrorAction SilentlyContinue
        }
    }
    return $payload
}

function Get-WorkspaceSnapshot {
    param([string]$RootDir)
    $snapshot = @{}
    Assert-GuestPath $RootDir
    $root = [IO.Path]::GetFullPath($RootDir).TrimEnd('\')
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($root)
    while ($pending.Count) {
        $directory = $pending.Pop()
        Assert-GuestPath $directory
        foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Workspace reparse point.' }
            if ($item.Name -ieq '.mcp.json') { throw 'Workspace contains an MCP configuration.' }
            if ($item.Name -ieq '.git') { continue }
            if ($item.PSIsContainer) {
                $pending.Push($item.FullName)
                continue
            }
            $relative = $item.FullName.Substring($root.Length + 1)
            if ($snapshot.ContainsKey($relative)) { throw 'Workspace contains a file name alias.' }
            $snapshot[$relative] = @{ Ticks = $item.LastWriteTimeUtc.Ticks; Length = $item.Length }
        }
    }
    return $snapshot
}

function Quote-WinArg {
    param([string]$Arg)
    if ($null -eq $Arg) { return '""' }
    if ($Arg -eq '') { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $escaped = $Arg -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

function Test-RateLimitText {
    param([string]$Text)
    if (-not $Text) { return $false }
    return ($Text -imatch '(rate[\s_-]*limit|usage[\s_-]*limit|hit your limit|quota exceeded|too many requests|\b429\b|\b529\b|overloaded_error)')
}

function Test-AuthRequiredText {
    param([string]$Text)
    if (-not $Text) { return $false }
    return ($Text -imatch '(not logged in|login required|please run /login|claude /login|invalid api key|authentication_error|unauthorized|oauth.*expired|re-authenticate)')
}

# The installer compiles this source together with BridgeFileBoundary.
<#
BEGIN_GUEST_JOB_HELPER
using System;
using System.Runtime.InteropServices;

namespace ClaudeVMJobObject
{
    [StructLayout(LayoutKind.Sequential)]
    public struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct IO_COUNTERS
    {
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    public static class NativeJob
    {
        private const int JobObjectExtendedLimitInformation = 9;
        private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetInformationJobObject(
            IntPtr hJob,
            int JobObjectInfoClass,
            IntPtr lpJobObjectInfo,
            uint cbJobObjectInfoLength);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CloseHandle(IntPtr hObject);

        public static IntPtr CreateKillOnCloseJob()
        {
            IntPtr hJob = CreateJobObject(IntPtr.Zero, null);
            if (hJob == IntPtr.Zero)
            {
                throw new InvalidOperationException("CreateJobObject failed: " + Marshal.GetLastWin32Error());
            }

            JOBOBJECT_EXTENDED_LIMIT_INFORMATION info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;

            int length = Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
            IntPtr ptr = Marshal.AllocHGlobal(length);
            try
            {
                Marshal.StructureToPtr(info, ptr, false);
                if (!SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, ptr, (uint)length))
                {
                    int err = Marshal.GetLastWin32Error();
                    CloseHandle(hJob);
                    throw new InvalidOperationException("SetInformationJobObject failed: " + err);
                }
            }
            finally
            {
                Marshal.FreeHGlobal(ptr);
            }
            return hJob;
        }

        public static bool AssignProcess(IntPtr hJob, IntPtr hProcess)
        {
            if (hJob == IntPtr.Zero) return false;
            if (hProcess == IntPtr.Zero) return false;
            return AssignProcessToJobObject(hJob, hProcess);
        }

        public static void CloseJob(IntPtr hJob)
        {
            if (hJob != IntPtr.Zero)
            {
                CloseHandle(hJob);
            }
        }
    }
}
END_GUEST_JOB_HELPER
#>

# =============================================================================
# Prepare the guest process and validate the host route proof.
# =============================================================================
foreach ($varName in @(
    'HTTP_PROXY', 'http_proxy',
    'HTTPS_PROXY', 'https_proxy',
    'ALL_PROXY', 'all_proxy',
    'NO_PROXY', 'no_proxy',
    'NODE_TLS_REJECT_UNAUTHORIZED', 'node_tls_reject_unauthorized'
)) {
    [Environment]::SetEnvironmentVariable($varName, $null, 'Process')
    Remove-Item -Path ("Env:$varName") -ErrorAction SilentlyContinue
}

if ($Effort -cnotin @('', 'auto', 'low', 'medium', 'high', 'xhigh', 'max')) {
    return (Write-ResultJson -State 'error' -ErrorText 'Invalid thinking effort.')
}
if ($RequireRouteProof -or $ExpectedExitIP -or $TraceUrl) {
    $stamp = [DateTimeOffset]::MinValue
    $exitAddress = $null
    $expected = $null
    if ($null -eq $VerifiedRoute -or -not [DateTimeOffset]::TryParse([string]$VerifiedRoute.time, [ref]$stamp) -or
        $stamp -lt [DateTimeOffset]::UtcNow.AddSeconds(-180) -or $stamp -gt [DateTimeOffset]::UtcNow.AddSeconds(300) -or
        -not [Net.IPAddress]::TryParse([string]$VerifiedRoute.ip, [ref]$exitAddress) -or
        ($ExpectedExitIP -and (-not [Net.IPAddress]::TryParse($ExpectedExitIP, [ref]$expected) -or -not $exitAddress.Equals($expected))) -or
        ($ExpectedCountry -and ([string]$VerifiedRoute.country).ToUpperInvariant() -cne $ExpectedCountry.ToUpperInvariant())) {
        return (Write-ResultJson -State 'error' -ErrorText 'The guest route proof is missing, stale or mismatched.')
    }
}

function Assert-NoMcpRegistrations {
    param([string]$Path)
    Assert-GuestPath $Path
    try { $file = Get-Item -LiteralPath $Path -Force -ErrorAction Stop }
    catch [System.Management.Automation.ItemNotFoundException] { return }
    if ($file -isnot [IO.FileInfo] -or $file.Length -gt 4MB) { throw 'Unsafe Claude configuration.' }
    $settings = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($Path))
    if ($settings -isnot [pscustomobject]) { throw 'Invalid Claude configuration.' }
    $entries = @($settings)
    $projects = Get-QuotaField $settings 'projects'
    if ($null -ne $projects) {
        foreach ($property in $projects.PSObject.Properties) { $entries += $property.Value }
    }
    foreach ($entry in $entries) {
        foreach ($key in @('mcpServers', 'enabledPlugins', 'enabledMcpjsonServers', 'enableAllProjectMcpServers', 'hooks', 'apiKeyHelper')) {
            $registration = Get-QuotaField $entry $key
            if ($null -eq $registration) { continue }
            if ($key -eq 'enabledPlugins' -and $registration -is [pscustomobject]) {
                if (-not @($registration.PSObject.Properties | Where-Object { $_.Value -ne $false }).Count) { continue }
            } elseif ($registration -is [pscustomobject] -and -not @($registration.PSObject.Properties).Count) {
                continue
            } elseif ($registration -is [array] -and -not $registration.Count) {
                continue
            }
            if ($registration -isnot [bool] -or $registration) {
                throw 'Unapproved Claude MCP registration.'
            }
        }
    }
}

try {
    if ($env:CLAUDE_CONFIG_DIR) { throw 'Custom Claude configuration directory.' }
    for ($directory = $workspaceDir; $directory; $directory = [IO.Path]::GetDirectoryName($directory)) {
        $discovery = Join-Path $directory '.mcp.json'
        Assert-GuestPath $discovery
        if (Test-Path -LiteralPath $discovery) { throw 'Workspace ancestor contains an MCP configuration.' }
        Assert-NoMcpRegistrations (Join-Path $directory '.claude\settings.json')
        Assert-NoMcpRegistrations (Join-Path $directory '.claude\settings.local.json')
    }
    foreach ($path in @(
        (Join-Path $GuestProfileDir '.claude.json'),
        (Join-Path $GuestProfileDir '.claude\settings.json'),
        (Join-Path $GuestProfileDir '.claude\settings.local.json'),
        (Join-Path $env:ProgramFiles 'ClaudeCode\managed-mcp.json'),
        (Join-Path $env:ProgramFiles 'ClaudeCode\managed-settings.json'),
        (Join-Path $env:ProgramData 'ClaudeCode\managed-mcp.json'),
        (Join-Path $env:ProgramData 'ClaudeCode\managed-settings.json')
    )) {
        Assert-NoMcpRegistrations $path
    }
    $preSnap = Get-WorkspaceSnapshot -RootDir $workspaceDir
} catch {
    return (Write-ResultJson -State 'error' -ErrorText 'Guest workspace or Claude MCP discovery checks failed.')
}

if (-not (Test-Path -LiteralPath $claudeExe)) {
    return (Write-ResultJson -State 'error' -ErrorText "claude.exe not found at $claudeExe; install Claude Code for the configured guest user")
}

if (-not (Test-Path -LiteralPath $PromptFile)) {
    return (Write-ResultJson -State 'error' -ErrorText "PromptFile not found: $PromptFile")
}

$promptText = [System.IO.File]::ReadAllText($PromptFile, (New-Object System.Text.UTF8Encoding($false)))
if ([string]::IsNullOrWhiteSpace($promptText)) {
    return (Write-ResultJson -State 'error' -ErrorText 'PromptFile is empty')
}

# =============================================================================
# 2. Prepare the CLI environment.
if ($DisableNonessentialTraffic) { $env:CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1' }
if (Test-Path -LiteralPath $gitBashPath -PathType Leaf) {
    $env:CLAUDE_CODE_GIT_BASH_PATH = $gitBashPath
}
$gitCmd = Join-Path $gitRoot 'cmd'
$env:PATH = "$claudeBin;$gitCmd;$env:PATH"

# =============================================================================
# 3. Build the Claude CLI arguments.
# =============================================================================
$argList = New-Object System.Collections.Generic.List[string]
$argList.Add('-p')
$argList.Add('--output-format')
$argList.Add('stream-json')
$argList.Add('--verbose')
$argList.Add('--model')
$argList.Add($Model)
$argList.Add('--max-turns')
$argList.Add([string]$MaxTurns)
if ($Effort -and $Effort -cne 'auto') {
    $argList.Add('--effort')
    $argList.Add($Effort)
}

if (-not [string]::IsNullOrWhiteSpace($ResumeSessionId)) {
    $argList.Add('--resume')
    $argList.Add($ResumeSessionId.Trim())
}

if ($Mode -eq 'ask') {
    $argList.Add('--tools')
    $argList.Add('Read,Grep,Glob')
} else {
    $argList.Add('--tools')
    if ($AllowBash) {
        $argList.Add('Read,Edit,Write,Grep,Glob,Bash')
    } else {
        $argList.Add('Read,Edit,Write,Grep,Glob')
    }
    $argList.Add('--permission-mode')
    $argList.Add('acceptEdits')
}

$argString = ($argList | ForEach-Object { Quote-WinArg $_ }) -join ' '

# =============================================================================
# 4. Run claude.exe Bound to Win32 Job Object + Hard Timeout
# =============================================================================
$hJob = [IntPtr]::Zero
$proc = $null
$timedOut = $false
$stdoutText = ''
$stderrText = ''
$exitCode = -1

try {
    $hJob = [ClaudeVMJobObject.NativeJob]::CreateKillOnCloseJob()

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $claudeExe
    $psi.Arguments = $argString
    $psi.WorkingDirectory = $workspaceDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding($false)

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    if (-not $proc.Start()) {
        throw 'Failed to start claude.exe process'
    }

    $assigned = [ClaudeVMJobObject.NativeJob]::AssignProcess($hJob, $proc.Handle)
    if (-not $assigned -and -not $proc.HasExited) {
        try { $proc.Kill() } catch {}
        throw 'Failed to assign guest Claude process to Job Object.'
    }

    $pidMetaPath = Join-Path $runDir 'claude-runner.pid.json'
    Assert-GuestPath $pidMetaPath
    $pidMetaJson = (@{
        pid         = [int]$proc.Id
        start_ticks = [long]$proc.StartTime.ToUniversalTime().Ticks
    } | ConvertTo-Json -Compress)
    $pidMetaTmp = '{0}.{1}.tmp' -f $pidMetaPath, [guid]::NewGuid().ToString('N')
    try {
        Write-Utf8NoBom -Path $pidMetaTmp -Content $pidMetaJson
        Set-AtomicFile -TempPath $pidMetaTmp -Path $pidMetaPath
    } finally {
        if ([System.IO.File]::Exists($pidMetaTmp)) {
            Remove-Item -LiteralPath $pidMetaTmp -Force -ErrorAction SilentlyContinue
        }
    }

    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()

    # Feed prompt via UTF-8 stdin and close stream
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $stdinWriter = New-Object System.IO.StreamWriter($proc.StandardInput.BaseStream, $utf8NoBom)
    $stdinWriter.Write($promptText)
    $stdinWriter.Flush()
    $stdinWriter.Close()

    $waitMs = [Math]::Max(5, $TimeoutSec) * 1000
    if (-not $proc.WaitForExit($waitMs)) {
        $timedOut = $true
        if ($proc.Id -ne $PID) {
            try {
                & (Join-Path ([Environment]::SystemDirectory) 'taskkill.exe') /PID $proc.Id /T /F 2>$null | Out-Null
            } catch {}
            try {
                if (-not $proc.HasExited) { $proc.Kill() }
            } catch {}
        }
        [ClaudeVMJobObject.NativeJob]::CloseJob($hJob)
        $hJob = [IntPtr]::Zero
    } else {
        $exitCode = $proc.ExitCode
    }

    try { [void]$stdoutTask.Wait(3000) } catch {}
    try { [void]$stderrTask.Wait(3000) } catch {}
    if ($stdoutTask.IsCompleted) { $stdoutText = $stdoutTask.Result }
    if ($stderrTask.IsCompleted) { $stderrText = $stderrTask.Result }
} catch {
    return (Write-ResultJson -State 'error' -ErrorText "Process execution failed: $($_.Exception.Message)")
} finally {
    if ($hJob -ne [IntPtr]::Zero) {
        [ClaudeVMJobObject.NativeJob]::CloseJob($hJob)
        $hJob = [IntPtr]::Zero
    }
    if ($proc) {
        try { $proc.Dispose() } catch {}
    }
}

# =============================================================================
# 5. Save Native Quota Observations and Collect Workspace Changes
# =============================================================================
$trimOut = $stdoutText.Trim()
$quotaNow = [DateTimeOffset]::UtcNow
$cliOutput = Read-ClaudeOutput -Text $trimOut -Now $quotaNow
$rateLimits = @{}
if ($cliOutput.windows.Count -gt 0) {
    try {
        $null = Write-QuotaCache -Path (Join-Path $GuestControlRoot ('state\' + $StreamCache)) -Windows $cliOutput.windows -Now $quotaNow
    } catch {
        # Quota telemetry must not change the job outcome.
    }
    foreach ($name in $cliOutput.windows.Keys) {
        $window = $cliOutput.windows[$name]
        if ($null -eq $window.used_percent -and $null -eq $window.resets_at) { continue }
        $rateLimits[$name] = @{
            used_percent = $window.used_percent
            resets_at = if ($null -ne $window.resets_at) { $window.resets_at.ToString('o') } else { $null }
            status = $window.status
        }
    }
}
$remainingOutputBytes = 16MB
$changedFiles = New-Object System.Collections.Generic.List[string]
$postSnap = Get-WorkspaceSnapshot -RootDir $workspaceDir
foreach ($relPath in ($postSnap.Keys | Sort-Object)) {
    $isChanged = $false
    if (-not $preSnap.ContainsKey($relPath)) {
        $isChanged = $true
    } else {
        $before = $preSnap[$relPath]
        $after = $postSnap[$relPath]
        if ($before.Ticks -ne $after.Ticks -or $before.Length -ne $after.Length) {
            $isChanged = $true
        }
    }
    if ($isChanged) {
        $srcFile = Resolve-GuestOutputPath $workspaceDir $relPath
        $dstFile = Resolve-GuestOutputPath $outputsDir $relPath
        $bytes = [BridgeFileBoundary]::Read($srcFile, $remainingOutputBytes).Bytes
        $remainingOutputBytes -= $bytes.Length
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dstFile))
        Assert-GuestPath $dstFile
        $stream = [IO.File]::Open($dstFile, 'CreateNew', 'Write', 'None')
        try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
        $changedFiles.Add(($relPath -replace '\\', '/'))
    }
}

$cappedStderr = ''
if ($stderrText) {
    $trimmedStderr = $stderrText.Trim()
    $cappedStderr = $trimmedStderr.Substring(0, [Math]::Min(32768, $trimmedStderr.Length))
}

if ($timedOut) {
    $timeoutMeta = @{ exit_code = $exitCode; stderr = $cappedStderr }
    if ($rateLimits.Count -gt 0) { $timeoutMeta['rate_limits'] = $rateLimits }
    return (Write-ResultJson -State 'timeout' -ChangedFiles @($changedFiles) -ErrorText "claude.exe timed out after ${TimeoutSec}s (process tree terminated)" -RawCliMeta $timeoutMeta)
}

# =============================================================================
# 6. Parse Claude Code JSON Output & Classify State
# =============================================================================
$parsed = $cliOutput.result
$sawResultFrame = [bool]$cliOutput.saw_result_frame

$resolvedSessionId = if ($cliOutput.session_id -is [string] -and
    $cliOutput.session_id -cmatch '\A[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\z') {
    $cliOutput.session_id
} else { $null }
$responseText = $cliOutput.last_text
$isCliError = $null -eq $parsed -and $cliOutput.stream_error
$rawMeta = [ordered]@{
    exit_code = $exitCode
}

if ($rateLimits.Count -gt 0) { $rawMeta['rate_limits'] = $rateLimits }

if ($parsed) {
    if ($parsed.PSObject.Properties.Name -contains 'result' -and $null -ne $parsed.result) {
        $responseText = [string]$parsed.result
    }
    if ($parsed.PSObject.Properties.Name -contains 'is_error' -and $parsed.is_error) {
        $isCliError = $true
    }
    foreach ($metaKey in @('type', 'subtype', 'num_turns', 'duration_ms', 'duration_api_ms', 'total_cost_usd', 'usage', 'permission_denials')) {
        if ($parsed.PSObject.Properties.Name -contains $metaKey) {
            $rawMeta[$metaKey] = $parsed.$metaKey
        }
    }
}

if ($cappedStderr) {
    $rawMeta['stderr'] = $cappedStderr
}

$structuredErrParts = New-Object System.Collections.Generic.List[string]
if ($cappedStderr) {
    $structuredErrParts.Add($cappedStderr)
}
if ($parsed) {
    foreach ($errKey in @('error', 'subtype')) {
        if ($parsed.PSObject.Properties.Name -contains $errKey -and $parsed.$errKey) {
            $structuredErrParts.Add([string]$parsed.$errKey)
        }
    }
    if ($parsed.PSObject.Properties.Name -contains 'errors' -and $null -ne $parsed.errors) {
        foreach ($eItem in @($parsed.errors)) {
            if ($eItem) { $structuredErrParts.Add([string]$eItem) }
        }
    }
}
if (($isCliError -or $exitCode -ne 0) -and -not [string]::IsNullOrWhiteSpace($responseText)) {
    $structuredErrParts.Add($responseText)
}
$cliErrorDiag = ($structuredErrParts -join "`n")

$finalState = 'completed'
$errorMsg = ''

if ($isCliError -or $exitCode -ne 0) {
    $rawMeta['diagnostic'] = $cliErrorDiag.Substring(0, [Math]::Min(32768, $cliErrorDiag.Length))
    if ($null -eq $parsed -and $exitCode -ne 0 -and $cliOutput.rate_limit_rejected) {
        $finalState = 'rate_limited'
        $errorMsg = if ($cappedStderr) { $cappedStderr } elseif ($responseText) { $responseText } else { 'Claude Code reported a rejected rate limit.' }
    } elseif (Test-AuthRequiredText -Text $cliErrorDiag) {
        $finalState = 'auth_required'
        $errorMsg = if ($cappedStderr) { $cappedStderr } elseif ($responseText) { $responseText } else { $cliErrorDiag }
    } elseif (Test-RateLimitText -Text $cliErrorDiag) {
        $finalState = 'rate_limited'
        $errorMsg = if ($cappedStderr) { $cappedStderr } elseif ($responseText) { $responseText } else { $cliErrorDiag }
    } else {
        $finalState = 'error'
        $errorMsg = if ($cappedStderr) { $cappedStderr } elseif ($responseText) { $responseText } else { "claude.exe exited with code $exitCode" }
    }
    if ($errorMsg -and $errorMsg.Length -gt 32768) {
        $errorMsg = $errorMsg.Substring(0, 32768)
    }
} elseif (-not $sawResultFrame) {
    $finalState = 'error'
    $errorMsg = 'Claude CLI exited without a valid terminal result frame.'
    $resolvedSessionId = $null
}

return (Write-ResultJson `
    -State $finalState `
    -SessionId $resolvedSessionId `
    -ResponseText $responseText `
    -ChangedFiles ([string[]]$changedFiles.ToArray()) `
    -ErrorText $errorMsg `
    -RawCliMeta $rawMeta)
