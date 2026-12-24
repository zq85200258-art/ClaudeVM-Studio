#Requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$JobId,
    [ValidateSet('ask', 'code')][string]$Mode = 'ask',
    [string]$ProjectSlug = 'default',
    [Parameter(Mandatory = $true)][string]$PromptFile,
    [ValidateScript({ $_ -cmatch '\A(?:(?:opus|sonnet)|(?:claude-)?(?:opus|sonnet)-[4-9](?:-[0-9]{1,2})?(?:-20[2-9][0-9](?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]))?)(?:\[1m\])?\z' })][string]$Model = 'opus',
    [string]$ResumeSessionId = '',
    [ValidateRange(1, 500)][int]$MaxTurns = 50,
    [switch]$AllowBash,
    [ValidateRange(-2147483648, 604800)][int]$TimeoutSec = 0,
    [int]$MaxApiErrorRetries = 2,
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
$cancelPath = Join-Path $runDir 'cancel.request'
$sessionUuidRegex = '\A[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\z'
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
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Content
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

function New-ClaudeOutput {
    return @{
        result = $null
        saw_result_frame = $false
        windows = @{}
        session_id = ''
        resolved_model = $null
        last_text = ''
        text_buffer = [Text.StringBuilder]::new()
        turn_open = $false
        last_message_id = $null
        new_text = $true
        turns_seen = 0
        last_event_type = ''
        last_tool = ''
        api_retry_count = 0
        last_api_error = ''
        diagnostic = ''
        stream_error = $false
        rate_limit_rejected = $false
        phase = 'starting'
        transition_dirty = $false
        stream_frames_seen = 0L
        last_stream_at = ''
        thinking_blocks_seen = 0
        turn_thinking = $false
        active_tool = ''
        active_tool_target = ''
        tool_id = ''
        tool_event = $null
        tool_stream_bytes = 0L
        tool_json_buffer = $null
        has_write_preview = $false
        write_preview_text = ''
        live_preview_kind = 'thinking'
        live_preview_text = ''
        workspace_files = @()
        last_scan_ms = -2500L
        recent_events = @()
    }
}

function Read-ClaudeOutput {
    param([string]$Text, [DateTimeOffset]$Now = [DateTimeOffset]::UtcNow, [hashtable]$State)
    # Share the parser between a complete transcript and incremental JSONL reads.
    $incremental = $null -ne $State
    if (-not $incremental) {
        if (Get-Command -Name New-ClaudeOutput -ErrorAction SilentlyContinue) {
            $State = New-ClaudeOutput
        } else {
            # The transcript-only fixture imports this parser in isolation.
            $State = @{
                result = $null
                saw_result_frame = $false
                windows = @{}
                session_id = ''
                resolved_model = $null
                last_text = ''
                text_buffer = [Text.StringBuilder]::new()
                turn_open = $false
                last_message_id = $null
                new_text = $true
                turns_seen = 0
                last_event_type = ''
                last_tool = ''
                api_retry_count = 0
                last_api_error = ''
                diagnostic = ''
                stream_error = $false
                rate_limit_rejected = $false
                phase = 'starting'
                transition_dirty = $false
                stream_frames_seen = 0L
                last_stream_at = ''
                thinking_blocks_seen = 0
                turn_thinking = $false
                active_tool = ''
                active_tool_target = ''
                tool_id = ''
                tool_event = $null
                tool_stream_bytes = 0L
                tool_json_buffer = $null
                has_write_preview = $false
                write_preview_text = ''
                live_preview_kind = 'thinking'
                live_preview_text = ''
                workspace_files = @()
                last_scan_ms = -2500L
                recent_events = @()
            }
        }
    }
    $wsRoot = Get-Variable -Name workspaceDir -ValueOnly -ErrorAction SilentlyContinue
    $swObj = Get-Variable -Name stopwatch -ValueOnly -ErrorAction SilentlyContinue
    $elapsedMs = if ($null -ne $swObj) { [long]$swObj.ElapsedMilliseconds } else { 0L }

    function Format-Milestone([string]$Summary) {
        $line = ($Summary -replace '[\r\n]+', ' ').Trim()
        return $line.Substring(0, [Math]::Min(160, $line.Length))
    }
    function Add-Milestone([string]$Kind, [string]$Summary) {
        $entry = [ordered]@{ at_ms = $elapsedMs; kind = $Kind; summary = Format-Milestone $Summary }
        $State.recent_events += $entry
        if ($State.recent_events.Count -gt 12) { $State.recent_events = $State.recent_events[-12..-1] }
        if ($Kind -eq 'tool') { $State.tool_event = $entry }
    }
    function Set-StreamPhase([string]$Phase) {
        if ($State.phase -cne $Phase) { $State.transition_dirty = $true }
        $State.phase = $Phase
        $State.active_tool = ''
        $State.active_tool_target = ''
        $State.tool_stream_bytes = 0L
        $State.tool_id = ''
        $State.tool_json_buffer = $null
        $State.tool_event = $null
    }
    function Set-WritePreview([string]$Value) {
        $State.has_write_preview = $true
        $State.write_preview_text = $Value.Substring([Math]::Max(0, $Value.Length - 4000))
    }
    function Set-ToolTarget([string]$Key, [string]$Value) {
        if (-not $Value) { return }
        $rank = [array]::IndexOf(@('file_path','path','pattern','command'), $Key)
        if ($rank -lt 0 -or $rank -gt $State.tool_json_buffer.rank) { return }
        $State.tool_json_buffer.rank = $rank
        $target = ($Value.Replace('\','/') -replace '[\r\n]+',' ').Trim().TrimStart('/')
        if ($wsRoot) {
            $prefix = ([string]$wsRoot).Replace('\','/').Trim('/') + '/'
            if ($target.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
                $target = $target.Substring($prefix.Length).TrimStart('/')
            }
        }
        $target = $target.Substring(0, [Math]::Min(200, $target.Length))
        if ($target -cne $State.active_tool_target) {
            $State.transition_dirty = $true
            $State.active_tool_target = $target
            $State.tool_event.summary = Format-Milestone "$($State.active_tool) $target"
        }
    }
    function Start-StreamTool($Block, [switch]$Snapshot) {
        $name = [string](Get-QuotaField $Block 'name')
        $id = [string](Get-QuotaField $Block 'id')
        $State.last_tool = $name
        $writing = $name -in @('Write','Edit','MultiEdit')
        # A snapshot can confirm the streamed invocation after content_block_stop.
        if (-not ($Snapshot -and $State.tool_event -and $name -ceq $State.active_tool -and
                   (-not $id -or -not $State.tool_id -or $id -ceq $State.tool_id))) {
            if ($writing) { Set-StreamPhase 'writing_file'; Set-WritePreview '' }
            else { Set-StreamPhase 'running_tool' }
            $State.transition_dirty = $true
            $State.active_tool = $name
            $State.tool_id = $id
            $State.tool_json_buffer = @{
                depth = 0; edits = $false; key = ''; keyNext = $false; role = ''
                token = [Text.StringBuilder]::new(); carry = ''; rank = 4
            }
            Add-Milestone 'tool' $name
        }
        $data = Get-QuotaField $Block 'input'
        foreach ($key in @('file_path','path','pattern','command')) {
            $value = Get-QuotaField $data $key
            if ($value -is [string] -and $value) { Set-ToolTarget $key $value; break }
        }
        if ($writing) {
            foreach ($key in @('content','new_string')) {
                $value = Get-QuotaField $data $key
                if ($value -is [string]) { Set-WritePreview $value }
            }
            foreach ($edit in (Get-QuotaField $data 'edits')) {
                $value = Get-QuotaField $edit 'new_string'
                if ($value -is [string]) { Set-WritePreview $value }
            }
        }
    }

    # Consume each character once. Only an unfinished escape and the current
    # token survive a chunk boundary. Quoted file contents never become keys.
    function Add-ToolJson([string]$PartialJson) {
        $scan = $State.tool_json_buffer
        if ($null -eq $scan) { return }
        $State.tool_stream_bytes += [Text.Encoding]::UTF8.GetByteCount($PartialJson)
        $data = $scan.carry + $PartialJson
        $scan.carry = ''
        $escapes = @{ n = [char]10; r = [char]13; t = [char]9; b = [char]8; f = [char]12 }
        $i = 0
        while ($i -lt $data.Length) {
            if (-not $scan.role) {
                $i = $data.IndexOfAny([char[]]'{}[]",:', $i)
                if ($i -lt 0) { break }
                $ch = $data[$i]
                $i++
                if ($ch -eq '{' -or $ch -eq '[') {
                    if ($scan.depth -eq 1) { $scan.edits = $ch -eq '[' -and $scan.key -ceq 'edits' }
                    $scan.depth++
                    $scan.keyNext = $ch -eq '{'
                    $scan.key = ''
                } elseif ($ch -eq '}' -or $ch -eq ']') {
                    $scan.depth--
                    if ($scan.depth -lt 2) { $scan.edits = $false }
                    $scan.key = ''
                } elseif ($ch -eq ',') {
                    $scan.keyNext = $true
                    $scan.key = ''
                } elseif ($ch -eq ':') {
                    $scan.keyNext = $false
                } else {
                    [void]$scan.token.Clear()
                    $scan.role = 'skip'
                    if ($scan.keyNext) { $scan.role = 'key' }
                    elseif ($scan.depth -eq 1 -and $scan.key -cin @('file_path','path','pattern','command')) {
                        $scan.role = 'target'
                    } elseif ($State.phase -eq 'writing_file' -and (
                        ($scan.depth -eq 1 -and $scan.key -cin @('content','new_string')) -or
                        ($scan.depth -eq 3 -and $scan.edits -and $scan.key -ceq 'new_string'))) {
                        $scan.role = 'preview'
                    }
                }
                continue
            }
            $end = $data.IndexOfAny([char[]]'"\', $i)
            if ($end -lt 0) { $end = $data.Length }
            if ($scan.role -ne 'skip') { [void]$scan.token.Append($data, $i, ($end - $i)) }
            $i = $end
            if ($i -eq $data.Length) { break }
            if ($data[$i] -eq '"') {
                if ($scan.role -eq 'key') { $scan.key = $scan.token.ToString() }
                elseif ($scan.role -eq 'target') { Set-ToolTarget $scan.key $scan.token.ToString() }
                elseif ($scan.role -eq 'preview') { Set-WritePreview $scan.token.ToString() }
                $scan.role = ''
                $i++
                continue
            }
            if ($i + 1 -ge $data.Length) { $scan.carry = '\'; break }
            $code = [string]$data[$i + 1]
            if ($code -ceq 'u') {
                if ($i + 6 -gt $data.Length) { $scan.carry = $data.Substring($i); break }
                $hex = $data.Substring($i + 2, 4)
                if ($scan.role -ne 'skip' -and $hex -match '^[0-9a-f]{4}$') {
                    [void]$scan.token.Append([char][Convert]::ToInt32($hex, 16))
                }
                $i += 6
            } else {
                if ($escapes.ContainsKey($code)) { $code = $escapes[$code] }
                if ($scan.role -ne 'skip') { [void]$scan.token.Append($code) }
                $i += 2
            }
        }
        if ($scan.role -eq 'preview') {
            if ($scan.token.Length -gt 4000) { [void]$scan.token.Remove(0, ($scan.token.Length - 4000)) }
            Set-WritePreview $scan.token.ToString()
        }
    }

    $frames = [Collections.Generic.List[object]]::new()
    $trimmed = $Text.Trim()
    if ($trimmed.StartsWith('[') -or $trimmed.StartsWith('{')) {
        try {
            $decoded = ConvertFrom-Json -InputObject $trimmed -ErrorAction Stop
            foreach ($frame in $decoded) { if ($null -ne $frame) { $frames.Add($frame) } }
        } catch {}
    }
    if ($frames.Count -eq 0 -and -not $incremental -and $Text.Contains("`n")) {
        foreach ($line in ($Text -split "\r?\n")) {
            Read-ClaudeOutput -Text $line -Now $Now -State $State
        }
    } elseif ($frames.Count -eq 0 -and $trimmed -and -not $trimmed.StartsWith('{')) {
        $State.diagnostic = $trimmed.Substring(0, [Math]::Min(4096, $trimmed.Length))
    }

    $windows = $State.windows
    $connectionPattern = 'ECONNRESET|connection (?:was )?(?:dropped|reset|closed)'
    foreach ($frame in $frames) {
        $State.stream_frames_seen++
        $State.last_stream_at = $Now.UtcDateTime.ToString('yyyy-MM-ddTHH:mm:ssZ')
        $type = Get-QuotaField $frame 'type'
        $subtype = Get-QuotaField $frame 'subtype'
        $message = Get-QuotaField $frame 'message'
        $event = Get-QuotaField $frame 'event'
        $eventType = Get-QuotaField $event 'type'
        $resolvedModel = $null
        if ($type -eq 'system' -and $subtype -eq 'init') {
            $resolvedModel = Get-QuotaField $frame 'model'
        } elseif ($type -in @('message_start','assistant')) {
            $resolvedModel = Get-QuotaField $message 'model'
        } elseif ($type -eq 'stream_event' -and $eventType -eq 'message_start') {
            $resolvedModel = Get-QuotaField (Get-QuotaField $event 'message') 'model'
        }
        if ($resolvedModel -is [string] -and $resolvedModel -cmatch '\A[A-Za-z0-9._\-\[\]:/]{1,120}\z') {
            $State.resolved_model = $resolvedModel
        }
        $State.last_event_type = if ($type -eq 'stream_event') { $eventType } else { $type }
        foreach ($source in @($frame, $message, $event, (Get-QuotaField $event 'message'))) {
            $id = Get-QuotaField $source 'session_id'
            if ($id -is [string] -and $id -cmatch '\A[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\z') {
                $State.session_id = $id
                break
            }
        }
        if ($type -eq 'result') {
            $State.result = $frame
            $hasTerminalField = (
                ((Get-QuotaField $frame 'is_error') -is [bool]) -or
                ((Get-QuotaField $frame 'subtype') -is [string] -and -not [string]::IsNullOrWhiteSpace((Get-QuotaField $frame 'subtype'))) -or
                ($null -ne $frame.PSObject.Properties['result'] -and $null -ne $frame.result) -or
                ($null -ne $frame.PSObject.Properties['error'] -and $null -ne $frame.error) -or
                ($null -ne $frame.PSObject.Properties['errors'] -and $null -ne $frame.errors)
            )
            if ($hasTerminalField) { $State.saw_result_frame = $true }
        } elseif (-not $type -and $null -ne $frame.PSObject.Properties['result']) {
            $State.result = $frame
        }

        if ($type -eq 'rate_limit_event') {
            $info = Get-QuotaField $frame 'rate_limit_info'
            $status = Convert-QuotaStatus (Get-QuotaField $info 'status')
            if ($null -eq $status) { $status = Convert-QuotaStatus (Get-QuotaField $frame 'status') }
            if ($status -eq 'rejected') { $State.rate_limit_rejected = $true }
            $rateTypes = @{ fivehour = 'five_hour'; sevenday = 'seven_day'; sevendayopus = 'seven_day_opus' }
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

        $isError = (Get-QuotaField $frame 'is_error') -eq $true
        if ($isError) { $State.stream_error = $true }
        $isApiError = $type -eq 'system' -and $subtype -eq 'api_error'
        $errorDetail = Get-QuotaField $frame 'error'
        if ($null -eq $errorDetail) { $errorDetail = Get-QuotaField $event 'error' }
        if ($null -eq $errorDetail) { $errorDetail = Get-QuotaField $message 'error' }
        if ($null -eq $errorDetail) { $errorDetail = Get-QuotaField $frame 'error_message' }
        if ($null -eq $errorDetail) { $errorDetail = Get-QuotaField $frame 'errors' }
        $systemConnectionError = $type -eq 'system' -and $message -is [string] -and $message -match $connectionPattern
        if ($null -eq $errorDetail -and ($isError -or $systemConnectionError -or $type -eq 'error' -or $subtype -match '(^|_)error($|_)')) {
            $errorDetail = $message
        }
        if ($errorDetail -or $isApiError -or $isError -or $type -eq 'error' -or $eventType -eq 'error') {
            $details = foreach ($item in $errorDetail) {
                if ($item -is [string]) { $item } else {
                    Get-QuotaField $item 'code'
                    Get-QuotaField $item 'message'
                }
            }
            $detail = ($details -join ' ').Trim()
            if ($detail) { $State.diagnostic = $detail }
            $errorFrame = if ($frames.Count -eq 1) { $trimmed } else { $frame | ConvertTo-Json -Compress -Depth 10 }
            if ($isApiError -or $errorFrame -match $connectionPattern) {
                $State.api_retry_count++
                if (-not $detail) { $detail = $errorFrame.Substring(0, [Math]::Min(512, $errorFrame.Length)) }
                $State.last_api_error = $detail
                Add-Milestone 'retry' "API retry #$($State.api_retry_count): $detail"
                continue
            }
            # The CLI can send a synthetic assistant message containing only an error.
            if ($type -eq 'assistant') {
                $State.stream_error = $true
                continue
            }
        }

        # One message can produce a start and several assistant block snapshots.
        # Without IDs, pair the first snapshot with the pending start.
        $isStart = $type -eq 'stream_event' -and $eventType -eq 'message_start'
        if ($isStart -or $type -eq 'assistant') {
            $source = if ($isStart) { Get-QuotaField $event 'message' } else { $message }
            $messageId = Get-QuotaField $source 'id'
            $sameTurn = if ($messageId -and $State.last_message_id) {
                $messageId -ceq $State.last_message_id
            } else {
                -not $isStart -and $State.turn_open
            }
            if (-not $sameTurn) {
                $State.turns_seen++
                $State.new_text = $true
                $State.turn_thinking = $false
                $State.has_write_preview = $false
                $State.write_preview_text = ''
                Add-Milestone 'turn' "Turn $($State.turns_seen) started"
            }
            if ($messageId -or -not $sameTurn) { $State.last_message_id = $messageId }
            $State.turn_open = $isStart
        }
        if ($isStart -or $type -eq 'user') { Set-StreamPhase 'thinking' }
        if ($type -eq 'stream_event') {
            if ($eventType -eq 'content_block_start') {
                $block = Get-QuotaField $event 'content_block'
                $blockType = Get-QuotaField $block 'type'
                if ($blockType -eq 'tool_use') {
                    Start-StreamTool $block
                } elseif ($blockType -eq 'text') {
                    Set-StreamPhase 'streaming_text'
                } else {
                    Set-StreamPhase 'thinking'
                    if ($blockType -in @('thinking','redacted_thinking')) {
                        $State.thinking_blocks_seen++
                        $State.turn_thinking = $true
                        Add-Milestone 'thinking' 'Thinking'
                    }
                }
            } elseif ($eventType -eq 'content_block_delta') {
                $delta = Get-QuotaField $event 'delta'
                $kind = Get-QuotaField $delta 'type'
                $chunk = Get-QuotaField $delta 'text'
                if ($kind -eq 'text_delta') {
                    Set-StreamPhase 'streaming_text'
                } elseif ($kind -in @('thinking_delta','signature_delta')) {
                    Set-StreamPhase 'thinking'
                    if (-not $State.turn_thinking) { $State.thinking_blocks_seen++; $State.turn_thinking = $true }
                } elseif ($kind -eq 'input_json_delta') {
                    $fragment = Get-QuotaField $delta 'partial_json'
                    if ($fragment -is [string]) { Add-ToolJson $fragment }
                }
                if ($kind -eq 'text_delta' -and $chunk -is [string] -and $chunk.Length) {
                    $State.has_write_preview = $false
                    if ($State.new_text) { [void]$State.text_buffer.Clear() }
                    $State.new_text = $false
                    [void]$State.text_buffer.Append($chunk)
                    $State.api_retry_count = 0
                } elseif ($kind -and $kind -ne 'text_delta') {
                    $State.api_retry_count = 0
                }
            }
        } elseif ($type -eq 'assistant') {
            $content = Get-QuotaField $message 'content'
            if ($null -eq $content) { $content = Get-QuotaField $frame 'content' }
            $trailingTool = $null
            $snapshotThinking = $false
            $blocks = foreach ($block in $content) {
                $trailingTool = $null
                if ($block -is [string]) {
                    if ($block.Length) { $block }
                } else {
                    $kind = Get-QuotaField $block 'type'
                    if ($kind -eq 'text') { Get-QuotaField $block 'text' }
                    if ($kind -eq 'tool_use') {
                        $State.last_tool = Get-QuotaField $block 'name'
                        $trailingTool = $block
                    } elseif ($kind -in @('thinking','redacted_thinking')) { $snapshotThinking = $true }
                }
            }
            if ($snapshotThinking -and -not $State.turn_thinking) {
                $State.thinking_blocks_seen++
                $State.turn_thinking = $true
                Add-Milestone 'thinking' 'Thinking'
            }
            $fullText = $blocks -join "`n"
            if ($trailingTool) { Start-StreamTool $trailingTool -Snapshot }
            elseif ($fullText.Length) { Set-StreamPhase 'streaming_text' }
            elseif ($snapshotThinking) { Set-StreamPhase 'thinking' }
            if ($fullText.Length -and $State.phase -ne 'writing_file') { $State.has_write_preview = $false }
            # A tool-only snapshot carries no replacement text.
            if ($fullText.Length) {
                [void]$State.text_buffer.Clear().Append($fullText)
            }
            $State.new_text = $true
            if ($content) { $State.api_retry_count = 0 }
        }
    }
    if ($State.has_write_preview) {
        $State.live_preview_kind = 'tool_write'
        $State.live_preview_text = $State.write_preview_text
    } elseif ($State.text_buffer.Length) {
        $State.live_preview_kind = 'text'
        $length = [Math]::Min(4000, $State.text_buffer.Length)
        $State.live_preview_text = $State.text_buffer.ToString(($State.text_buffer.Length - $length), $length)
    } else {
        $State.live_preview_kind = 'thinking'
        $State.live_preview_text = ''
    }
    if (-not $incremental) {
        $State.last_text = $State.text_buffer.ToString()
        if (-not $State.last_text -and -not $State.result) { $State.last_text = $State.diagnostic }
        return $State
    }
}

function Write-ResultJson {
    param(
        [string]$State,
        [AllowNull()][string]$SessionId = '',
        [string]$ResponseText = '',
        [string[]]$ChangedFiles = @(),
        [string]$ErrorText = '',
        [object]$RawCliMeta = $null,
        $ResolvedModel = $null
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
    $cleanSessionId = if ($null -ne $SessionId -and $SessionId -cmatch $sessionUuidRegex) { [string]$SessionId } else { $null }
    $metaToWrite = $RawCliMeta
    $payload = [ordered]@{
        job_id        = $JobId
        state         = $State
        finished_at   = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        model         = $Model
        resolved_model = $ResolvedModel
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
            foreach ($key in @('exit_code', 'partial', 'turns_seen', 'api_retry_count', 'rate_limits')) {
                if ($metaToWrite -is [System.Collections.IDictionary] -and $metaToWrite.Contains($key)) {
                    $payload['raw_cli_meta'][$key] = $metaToWrite[$key]
                }
            }
            if ($metaToWrite -is [System.Collections.IDictionary] -and $metaToWrite.Contains('modelUsage')) {
                # Keep sanitized usage when a long response forces metadata trimming.
                $usageJson = ConvertTo-Json -InputObject $metaToWrite['modelUsage'] -Depth 5
                if ($utf8Check.GetByteCount($usageJson) -le 64KB) {
                    $payload['raw_cli_meta']['modelUsage'] = $metaToWrite['modelUsage']
                }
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
            resolved_model = $ResolvedModel
            session_id    = $cleanSessionId
            response_text = $ResponseText.Substring(0, [Math]::Min(8192, $ResponseText.Length))
            changed_files = [string[]]@()
            duration_ms   = [int64]$stopwatch.ElapsedMilliseconds
            error         = 'Guest result envelope exceeded the 4 MiB transport byte limit.'
            raw_cli_meta  = $payload['raw_cli_meta']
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
$argList.Add('--include-partial-messages')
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
# 4. Run Claude in a kill-on-close Job Object and consume live JSONL.
# =============================================================================
function Get-LiveRateLimits {
    param([hashtable]$Windows)
    $rateLimits = @{}
    foreach ($name in $Windows.Keys) {
        $window = $Windows[$name]
        if ($null -eq $window.used_percent -and $null -eq $window.resets_at) { continue }
        $rateLimits[$name] = @{
            used_percent = $window.used_percent
            resets_at = if ($null -ne $window.resets_at) { $window.resets_at.ToString('o') } else { $null }
            status = $window.status
        }
    }
    return $rateLimits
}

function Write-AtomicText {
    param([string]$Path, [string]$Content)
    Assert-GuestPath $Path
    $tmp = '{0}.{1}.tmp' -f $Path, [guid]::NewGuid().ToString('N')
    try {
        Write-Utf8NoBom -Path $tmp -Content $Content
        Set-AtomicFile -TempPath $tmp -Path $Path
    } finally {
        if ([IO.File]::Exists($tmp)) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
    }
}

# Progress is best effort. Keep the strict pre/post export snapshots separate.
function Get-LiveWorkspaceFiles {
    $root = [IO.Path]::GetFullPath($workspaceDir).TrimEnd('\')
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($root)
    $changed = while ($pending.Count) {
        $dir = $pending.Pop()
        try {
            Assert-GuestPath $dir
            $entries = Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue
        } catch { continue }
        foreach ($item in $entries) {
            try {
                if ($item.Name -in @('.git','.mcp.json') -or
                    ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
                if ($item.PSIsContainer) { $pending.Push($item.FullName); continue }
                $relPath = $item.FullName.Substring($root.Length + 1)
                $before = $preSnap[$relPath]
                $mtime = $item.LastWriteTimeUtc
                $length = $item.Length
                if (-not $before -or $before.Ticks -ne $mtime.Ticks -or $before.Length -ne $length) {
                    [pscustomobject]@{ path = $relPath.Replace('\','/'); modified = $mtime; size = $length }
                }
            } catch { continue }
        }
    }
    $changed | Sort-Object @{ Expression = 'modified'; Descending = $true }, path |
        Select-Object -First 32 | ForEach-Object {
            [ordered]@{
                path = $_.path
                size_bytes = [long]$_.size
                updated_at = $_.modified.ToString('yyyy-MM-ddTHH:mm:ssZ')
            }
        }
}

function Write-ClaudeProgress {
    param([hashtable]$State, [int]$ProcessId, [switch]$Final)
    if ($Final -or ($stopwatch.ElapsedMilliseconds - $State.last_scan_ms) -ge 2500) {
        try { $State.workspace_files = [object[]]@(Get-LiveWorkspaceFiles) } catch {}
        $State.last_scan_ms = $stopwatch.ElapsedMilliseconds
    }
    $liveText = $State.text_buffer.ToString()
    $progress = [ordered]@{
        job_id = $JobId
        pid = $ProcessId
        resolved_model = $State.resolved_model
        state = 'running'
        updated_at = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
        elapsed_ms = [long]$stopwatch.ElapsedMilliseconds
        session_id = if ($State.session_id) { $State.session_id } else { $null }
        turns_seen = [int]$State.turns_seen
        last_event_type = [string]$State.last_event_type
        last_tool = [string]$State.last_tool
        partial_chars = [int]$liveText.Length
        api_retry_count = [int]$State.api_retry_count
        rate_limits = Get-LiveRateLimits $State.windows
        phase = [string]$State.phase
        stream_frames_seen = [long]$State.stream_frames_seen
        last_stream_at = [string]$State.last_stream_at
        thinking_blocks_seen = [int]$State.thinking_blocks_seen
        active_tool = [string]$State.active_tool
        active_tool_target = [string]$State.active_tool_target
        tool_stream_bytes = [long]$State.tool_stream_bytes
        live_preview_kind = [string]$State.live_preview_kind
        live_preview_text = [string]$State.live_preview_text
        workspace_files = [object[]]$State.workspace_files
        recent_events = [object[]]$State.recent_events
    }
    try {
        Write-AtomicText (Join-Path $runDir 'partial-response.txt') $liveText
        Write-AtomicText (Join-Path $runDir 'progress.json') ($progress | ConvertTo-Json -Depth 6)
    } catch {
        # A locked progress file must not interrupt the CLI or final collection.
        Write-Warning "Progress update failed: $($_.Exception.Message)"
    }
}

$hJob = [IntPtr]::Zero
$proc = $null
$procId = 0
$timedOut = $false
$cancelled = $false
$networkInterrupted = $false
$executionError = ''
$stdinError = ''
$stdin = $null
$cliOutput = New-ClaudeOutput
$progressDirty = $false
$stderrTask = $null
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
    $procId = [int]$proc.Id

    $assigned = [ClaudeVMJobObject.NativeJob]::AssignProcess($hJob, $proc.Handle)
    if (-not $assigned -and -not $proc.HasExited) {
        try { $proc.Kill() } catch {}
        throw 'Failed to assign guest Claude process to Job Object.'
    }

    $deadlineMs = if ($TimeoutSec -gt 0) { $stopwatch.ElapsedMilliseconds + 1000L * $TimeoutSec }
    $stdoutTask = $proc.StandardOutput.ReadLineAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    $pidMetaJson = (@{
        pid         = $procId
        start_ticks = [long]$proc.StartTime.ToUniversalTime().Ticks
    } | ConvertTo-Json -Compress)
    Write-AtomicText (Join-Path $runDir 'claude-runner.pid.json') $pidMetaJson
    Write-ClaudeProgress $cliOutput $procId
    $lastProgressMs = $stopwatch.ElapsedMilliseconds

    # A large prompt must not block the cancellation or timeout checks.
    $inputBytes = [Text.Encoding]::UTF8.GetBytes($promptText)
    $stdin = $proc.StandardInput.BaseStream
    $stdinTask = $stdin.WriteAsync($inputBytes, 0, $inputBytes.Length)
    $nextCheckMs = 0L
    $exited = $false
    while ($true) {
        $nowMs = $stopwatch.ElapsedMilliseconds
        if ($nowMs -ge $nextCheckMs -or $networkInterrupted) {
            $nextCheckMs = $nowMs + 50
            $exited = $proc.HasExited
            if (-not $exited -and -not $networkInterrupted -and $hJob -ne [IntPtr]::Zero) {
                if (Test-Path -LiteralPath $cancelPath) {
                    $cancelled = $true
                } elseif ($TimeoutSec -gt 0 -and $nowMs -ge $deadlineMs) {
                    $timedOut = $true
                }
            }
            # Close inherited pipe writers too, then drain already delivered lines to EOF.
            if ($hJob -ne [IntPtr]::Zero -and ($exited -or $cancelled -or $timedOut -or $networkInterrupted)) {
                [ClaudeVMJobObject.NativeJob]::CloseJob($hJob)
                $hJob = [IntPtr]::Zero
                if (-not $exited -and -not $proc.WaitForExit(1000)) {
                    try { $proc.Kill() } catch {}
                }
                $exited = $proc.HasExited
            }
            if (($progressDirty -and ($nowMs - $lastProgressMs) -ge 1500) -or
                ($nowMs - $cliOutput.last_scan_ms) -ge 2500) {
                Write-ClaudeProgress $cliOutput $procId
                $lastProgressMs = $nowMs
                $progressDirty = $false
            }
        }
        if ($null -ne $stdinTask -and $stdinTask.IsCompleted) {
            if ($stdinTask.IsFaulted -or $stdinTask.IsCanceled) {
                $stdinError = 'Failed to send the prompt to claude.exe.'
            }
            try { $stdin.Close() } catch {}
            $stdin = $null
            $stdinTask = $null
        }
        if ($null -eq $stdoutTask) {
            if ($exited) { break }
            [void]$proc.WaitForExit(50)
            continue
        }
        if (-not $stdoutTask.IsCompleted) {
            [void]$stdoutTask.Wait(50)
            continue
        }
        if ($stdoutTask.IsCompleted -and -not $stdoutTask.IsFaulted -and -not $stdoutTask.IsCanceled) {
            $line = $stdoutTask.Result
        } else {
            throw 'Failed to read Claude stdout.'
        }
        if ($null -eq $line) {
            $stdoutTask = $null
            $nextCheckMs = 0L
            continue
        }
        Read-ClaudeOutput -Text $line -State $cliOutput
        $progressDirty = $true
        if ($cliOutput.transition_dirty) {
            $nowMs = $stopwatch.ElapsedMilliseconds
            Write-ClaudeProgress $cliOutput $procId
            $lastProgressMs = $nowMs
            $progressDirty = $false
            $cliOutput.transition_dirty = $false
        }
        if (-not ($cancelled -or $timedOut -or $networkInterrupted) -and
            $MaxApiErrorRetries -gt 0 -and $cliOutput.api_retry_count -ge $MaxApiErrorRetries) {
            $networkInterrupted = $true
            $apiRetryCount = $cliOutput.api_retry_count
            $lastApiError = $cliOutput.last_api_error
        }
        $stdoutTask = $proc.StandardOutput.ReadLineAsync()
    }
    $exitCode = $proc.ExitCode
} catch {
    $executionError = "Process execution failed: $($_.Exception.Message)"
} finally {
    if ($hJob -ne [IntPtr]::Zero) {
        [ClaudeVMJobObject.NativeJob]::CloseJob($hJob)
        if ($procId) {
            try { [void]$proc.WaitForExit(3000) } catch {}
        }
    }
    try { if ($stdin) { $stdin.Close() } } catch {}
    if ($null -ne $stderrTask) {
        try { [void]$stderrTask.Wait(3000) } catch {}
        if ($stderrTask.IsCompleted -and -not $stderrTask.IsFaulted -and -not $stderrTask.IsCanceled) {
            $stderrText = $stderrTask.Result
        }
    }
    if ($progressDirty -or $procId) { Write-ClaudeProgress $cliOutput $procId -Final }
    if ($proc) { $proc.Dispose() }
}

# =============================================================================
# 5. Save Native Quota Observations and Collect Workspace Changes
# =============================================================================
$cliOutput.last_text = $cliOutput.text_buffer.ToString()
$quotaNow = [DateTimeOffset]::UtcNow
$rateLimits = Get-LiveRateLimits $cliOutput.windows
if ($cliOutput.windows.Count -gt 0) {
    try {
        $null = Write-QuotaCache -Path (Join-Path $GuestControlRoot ('state\' + $StreamCache)) -Windows $cliOutput.windows -Now $quotaNow
    } catch {
        Write-Warning "Quota cache update failed: $($_.Exception.Message)"
    }
}
$remainingOutputBytes = 16MB
$changedFiles = New-Object System.Collections.Generic.List[string]
$collectionError = ''
try {
    $postSnap = Get-WorkspaceSnapshot -RootDir $workspaceDir
} catch {
    $collectionError = "Workspace snapshot failed: $($_.Exception.Message)"
    $postSnap = @{}
}
foreach ($relPath in ($postSnap.Keys | Sort-Object)) {
    $before = $preSnap[$relPath]
    $after = $postSnap[$relPath]
    if ($before -and $before.Ticks -eq $after.Ticks -and $before.Length -eq $after.Length) { continue }
    try {
        $srcFile = Resolve-GuestOutputPath $workspaceDir $relPath
        $dstFile = Resolve-GuestOutputPath $outputsDir $relPath
        $bytes = [BridgeFileBoundary]::Read($srcFile, $remainingOutputBytes).Bytes
        $remainingOutputBytes -= $bytes.Length
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dstFile))
        Assert-GuestPath $dstFile
        $stream = [IO.File]::Open($dstFile, 'CreateNew', 'Write', 'None')
        try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
        $changedFiles.Add(($relPath -replace '\\', '/'))
    } catch {
        $collectionError = "Workspace output collection failed: $($_.Exception.Message)"
    }
}

$cappedStderr = ''
if ($stderrText) {
    $trimmedStderr = $stderrText.Trim()
    $cappedStderr = $trimmedStderr.Substring(0, [Math]::Min(32768, $trimmedStderr.Length))
}

# =============================================================================
# 6. Classify the outcome after saving quota and workspace changes.
# =============================================================================
$parsed = $cliOutput.result
$resolvedSessionId = $cliOutput.session_id
$resultText = [string](Get-QuotaField $parsed 'result')
$isCliError = if ($parsed) {
    (Get-QuotaField $parsed 'is_error') -eq $true -or (Get-QuotaField $parsed 'subtype') -match '^error'
} else { $cliOutput.stream_error }

if (-not $networkInterrupted) { $apiRetryCount = $cliOutput.api_retry_count }
$rawMeta = [ordered]@{
    exit_code = $exitCode
    turns_seen = $cliOutput.turns_seen
    api_retry_count = $apiRetryCount
}
if ($rateLimits.Count -gt 0) { $rawMeta['rate_limits'] = $rateLimits }
if ($cappedStderr) { $rawMeta['stderr'] = $cappedStderr }
if ($parsed) {
    foreach ($metaKey in @('type', 'subtype', 'num_turns', 'duration_ms', 'duration_api_ms', 'total_cost_usd', 'usage', 'modelUsage', 'permission_denials')) {
        if ($parsed.PSObject.Properties.Name -contains $metaKey) {
            if ($metaKey -eq 'modelUsage') {
                # Keep only numeric usage fields. A result frame can also contain transcript data.
                $usage = $parsed.$metaKey
                if ($usage -isnot [pscustomobject]) { continue }
                $byModel = [ordered]@{}
                foreach ($entry in $usage.PSObject.Properties) {
                    if ($entry.Name -cnotmatch '\A[A-Za-z0-9._\-\[\]:/]{1,120}\z' -or
                        $entry.Value -isnot [pscustomobject]) { continue }
                    $metrics = [ordered]@{}
                    foreach ($key in @('inputTokens','outputTokens','cacheReadInputTokens','cacheCreationInputTokens',
                                       'webSearchRequests','costUSD','contextWindow','maxOutputTokens',
                                       'input_tokens','output_tokens','cache_read_input_tokens','cache_creation_input_tokens',
                                       'web_search_requests','cost_usd')) {
                        $value = Get-QuotaField $entry.Value $key
                        if (($value -is [int] -or $value -is [long] -or $value -is [double] -or $value -is [decimal]) -and
                            $value -ge 0 -and -not [double]::IsInfinity($value)) {
                            $metrics[$key] = $value
                        }
                    }
                    $byModel[$entry.Name] = $metrics
                }
                $rawMeta[$metaKey] = $byModel
                # Match the MCP fallback so daemon status also sees result-only models.
                if (-not $cliOutput.resolved_model -and $byModel.Count -eq 1) {
                    $cliOutput.resolved_model = @($byModel.Keys)[0]
                }
            } else {
                $rawMeta[$metaKey] = $parsed.$metaKey
            }
        }
    }
}

$finalState = 'completed'
$errorMsg = ''
if ($cancelled) {
    $finalState = 'cancelled'
    $errorMsg = 'Job cancelled by request.'
} elseif ($networkInterrupted) {
    $finalState = 'network_interrupted'
    $errorMsg = "Aborted after $apiRetryCount consecutive API connection errors ($lastApiError) to prevent silent retry quota burn"
} elseif ($timedOut) {
    $finalState = 'timeout'
    $errorMsg = "claude.exe timed out after ${TimeoutSec}s (process tree terminated)"
} elseif ($executionError) {
    $finalState = 'error'
    $errorMsg = $executionError
} elseif ($isCliError -or $exitCode -ne 0) {
    $details = @($cappedStderr, $cliOutput.diagnostic, $resultText, (Get-QuotaField $parsed 'subtype'))
    $diagnostic = ($details -join "`n").Trim()
    $rawMeta['diagnostic'] = $diagnostic.Substring(0, [Math]::Min(32768, $diagnostic.Length))
    $errorMsg = $rawMeta['diagnostic']
    if ($null -eq $parsed -and $exitCode -ne 0 -and $cliOutput.rate_limit_rejected) {
        $finalState = 'rate_limited'
        if (-not $errorMsg) { $errorMsg = 'Claude Code reported a rejected rate limit.' }
    } elseif (Test-AuthRequiredText -Text $diagnostic) {
        $finalState = 'auth_required'
    } elseif (Test-RateLimitText -Text $diagnostic) {
        $finalState = 'rate_limited'
    } else {
        $finalState = 'error'
        if (-not $diagnostic) { $errorMsg = $stdinError }
        if (-not $errorMsg) { $errorMsg = "claude.exe exited with code $exitCode" }
    }
} elseif ($stdinError) {
    $finalState = 'error'
    $errorMsg = $stdinError
} elseif (-not $cliOutput.saw_result_frame) {
    $finalState = 'error'
    $errorMsg = 'Claude CLI exited without a valid terminal result frame.'
}

$bestText = $cliOutput.last_text
if ($resultText -and ($finalState -eq 'completed' -or -not $bestText)) { $bestText = $resultText }
if ($collectionError) {
    if ($finalState -eq 'completed') { $finalState = 'error' }
    $errorMsg = "$errorMsg $collectionError".Trim()
}
if ($finalState -ne 'completed') { $rawMeta['partial'] = $true }

return (Write-ResultJson `
    -State $finalState `
    -ResolvedModel $cliOutput.resolved_model `
    -SessionId $resolvedSessionId `
    -ResponseText $bestText `
    -ChangedFiles @($changedFiles) `
    -ErrorText $errorMsg `
    -RawCliMeta $rawMeta)
