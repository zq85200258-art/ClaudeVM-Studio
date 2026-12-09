#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$RunOnce,
    [int]$PollIntervalMs = 1500,
    [int]$HeartbeatIntervalSec = 15,
    [int]$GuestProbeIntervalSec = 1200,
    [int]$GuestUsageIntervalSec = 30,
    [string]$ConfigPath = '',
    [string]$BridgeRoot = ''
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security

$ScriptBinDir = $PSScriptRoot
$sourceRoot = Split-Path -Parent $ScriptBinDir
$configName = 'bridge.config.local.json'
if (-not $ConfigPath) {
    $ConfigPath = Join-Path $ScriptBinDir $configName
    if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
        $lookupRoot = if ($BridgeRoot) { $BridgeRoot } else { $sourceRoot }
        $ConfigPath = Join-Path $lookupRoot $configName
    }
}
$ConfigPath = [System.IO.Path]::GetFullPath($ConfigPath)
$config = $null
if (Test-Path -LiteralPath $ConfigPath -PathType Leaf) {
    $config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($config -isnot [pscustomobject]) { throw 'Bridge configuration must be a JSON object.' }
}

function Get-BridgeSetting {
    param([string]$Section, [string]$Name, $Default)
    $value = $config.$Section
    if ($null -ne $value) {
        if ($value -isnot [pscustomobject]) { throw "Configuration section $Section must be an object." }
        $property = $value.PSObject.Properties[$Name]
        if ($null -ne $property) { return ,$property.Value }
    }
    return ,$Default
}

if (-not $BridgeRoot) {
    $configuredRoot = [string](Get-BridgeSetting 'host' 'bridge_root' '')
    if ($configuredRoot) {
        $BridgeRoot = [System.IO.Path]::Combine((Split-Path -Parent $ConfigPath), $configuredRoot)
    } else {
        $BridgeRoot = $sourceRoot
    }
}
$BridgeRoot = [System.IO.Path]::GetFullPath($BridgeRoot)

$StateDir         = Join-Path $BridgeRoot 'state'
$LogsDir          = Join-Path $BridgeRoot 'logs'
$JobsDir          = Join-Path $BridgeRoot 'jobs'
$QueuedDir        = Join-Path $JobsDir 'queued'
$RunningDir       = Join-Path $JobsDir 'running'
$StagedDirRoot    = Join-Path $JobsDir 'staged'
$CompletedDir     = Join-Path $JobsDir 'completed'
$StatusPath       = Join-Path $StateDir 'status.json'
$QuotaRefreshReqPath = Join-Path $StateDir 'quota_refresh_request.json'
$LogPath          = Join-Path $LogsDir 'daemon.log'

$CredDir          = Get-BridgeSetting 'host' 'locked_dir' 'C:\ProgramData\ClaudeVM-Bridge'
$CredentialXml    = Get-BridgeSetting 'host' 'credential_xml' 'C:\ProgramData\ClaudeVM-Bridge\guest-cred.xml'
$DaemonTaskName   = Get-BridgeSetting 'host' 'daemon_task_name' 'ClaudeVM-Bridge'
$PreferredPython  = Get-BridgeSetting 'host' 'python_exe' ''
$LockedBinDir     = [System.IO.Path]::GetFullPath((Join-Path $CredDir 'bin'))
$GuestRunSrc      = Join-Path $ScriptBinDir 'Guest-RunClaude.ps1'
if ($ScriptBinDir -ieq $LockedBinDir) {
    $GatePyPath = Join-Path $LockedBinDir 'gate.py'
} else {
    $GatePyPath = Join-Path $sourceRoot 'gate.py'
}

$CredDpapiPath    = Join-Path $CredDir 'vm-cred.dpapi'
$CredEntropyPath  = Join-Path $CredDir 'entropy.bin'

$GatewayEnabled   = Get-BridgeSetting 'gateway' 'enabled' $false
if ($GatewayEnabled -isnot [bool]) { throw 'gateway.enabled must be a boolean.' }
$GatewayStatus    = Get-BridgeSetting 'gateway' 'status_file' 'C:\ProgramData\ClaudeVM-Network\status.json'
$GatewayPaused    = Get-BridgeSetting 'gateway' 'paused_file' 'C:\ProgramData\ClaudeVM-Network\paused'
$GatewayTaskName  = Get-BridgeSetting 'gateway' 'task_name' 'VM-Gateway-Task'
$ExpectedExitIP   = [string](Get-BridgeSetting 'gateway' 'expected_exit_ip' '')
$GatewayProbePorts = Get-BridgeSetting 'gateway' 'probe_ports' @(
    @{ host = '127.0.0.1'; port = 1080 }
    @{ host = '172.16.0.1'; port = 8080 }
)

$VmId             = Get-BridgeSetting 'vm' 'id' ''
$VmName           = Get-BridgeSetting 'vm' 'name' 'Claude-Sandbox-VM'
$GuestComputer    = Get-BridgeSetting 'vm' 'guest_computer_name' 'WORKSTATION-01'
$GuestUsername    = Get-BridgeSetting 'vm' 'guest_username' 'ClaudeUser'
$GuestUser        = "$GuestComputer\$GuestUsername"
$GuestProfileDir  = Get-BridgeSetting 'vm' 'guest_profile_dir' ([System.IO.Path]::Combine('C:\Users', 'ClaudeUser'))
$GuestWorkRoot    = Get-BridgeSetting 'vm' 'guest_work_root' 'C:\CCWork'
$DefaultModel     = Get-BridgeSetting 'policy' 'default_model' 'opus'
$MutexName        = "Global\ClaudeVMBridgeDaemon-$DaemonTaskName"
$MaxPayloadBytes  = 4 * 1024 * 1024
$JobIdPattern     = '^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$'
$Utf8NoBom        = New-Object System.Text.UTF8Encoding($false)

foreach ($d in @($StateDir, $LogsDir, $QueuedDir, $RunningDir, $StagedDirRoot, $CompletedDir)) {
    if (-not (Test-Path -LiteralPath $d)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
}

function Write-DaemonLog {
    param(
        [string]$Message,
        [ValidateSet('INFO', 'WARN', 'ERROR')][string]$Level = 'INFO'
    )
    try {
        if (Test-Path -LiteralPath $LogPath) {
            $fi = Get-Item -LiteralPath $LogPath -ErrorAction SilentlyContinue
            if ($fi -and $fi.Length -gt 5242880) {
                $rot = "$LogPath.1"
                if (Test-Path -LiteralPath $rot) { Remove-Item -LiteralPath $rot -Force -ErrorAction SilentlyContinue }
                Move-Item -LiteralPath $LogPath -Destination $rot -Force -ErrorAction SilentlyContinue
            }
        }
        $line = '[{0}] [{1}] {2}' -f ([DateTime]::UtcNow.ToString('o')), $Level, $Message
        [System.IO.File]::AppendAllText($LogPath, $line + [Environment]::NewLine, $Utf8NoBom)
    } catch {
        # Best-effort logging
    }
}

function Write-AtomicJson {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Object,
        [int]$Depth = 10
    )
    $parent = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $tmp = '{0}.{1}.tmp' -f $Path, ([guid]::NewGuid().ToString('N'))
    $json = $Object | ConvertTo-Json -Depth $Depth
    try {
        [System.IO.File]::WriteAllText($tmp, $json, $Utf8NoBom)
        if (Test-Path -LiteralPath $Path) {
            for ($attempt = 0; $attempt -le 3; $attempt++) {
                try {
                    [System.IO.File]::Replace($tmp, $Path, [NullString]::Value)
                    break
                } catch [System.IO.IOException] {
                    if ($attempt -eq 3) { throw }
                    Start-Sleep -Milliseconds 50
                }
            }
        } else {
            [System.IO.File]::Move($tmp, $Path)
        }
    } finally {
        if (Test-Path -LiteralPath $tmp) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
    }
}

function Clear-StaleStatusTmpFiles {
    try {
        $stale = @(Get-ChildItem -LiteralPath $StateDir -Filter 'status.json.*.tmp' -File -ErrorAction SilentlyContinue)
        foreach ($f in $stale) {
            Remove-Item -LiteralPath $f.FullName -Force -ErrorAction SilentlyContinue
        }
        if ($stale.Count -gt 0) {
            Write-DaemonLog -Message "Purged $($stale.Count) stale status.json.*.tmp file(s) on startup." -Level 'INFO'
        }
    } catch {
        Write-DaemonLog -Message "Failed to purge stale status tmp files: $($_.Exception.Message)" -Level 'WARN'
    }
}

function Import-SystemHyperVModule {
    if (Get-Module -Name Hyper-V) { return }
    $sysPs = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $modRoot = Join-Path (Split-Path -Parent $sysPs) 'Modules\Hyper-V\'
    $hvMod = Get-Module -Name Hyper-V -ListAvailable | Where-Object {
        $_.Path.StartsWith($modRoot, [StringComparison]::OrdinalIgnoreCase)
    } | Sort-Object Version -Descending | Select-Object -First 1 -ExpandProperty Path
    if (-not $hvMod) {
        throw 'System Hyper-V PowerShell module was not found.'
    }
    Import-Module -Name $hvMod -ErrorAction Stop
}

function Get-PythonPath {
    if ($PreferredPython) {
        if (Test-Path -LiteralPath $PreferredPython -PathType Leaf) { return $PreferredPython }
        throw "host.python_exe was not found: $PreferredPython"
    }
    $venv = [System.IO.Path]::GetFullPath((Join-Path $BridgeRoot '..\.venv\Scripts\python.exe'))
    if (Test-Path -LiteralPath $venv -PathType Leaf) { return $venv }
    $cmd = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    return $null
}

function Get-VMBusCredential {
    if (-not (Test-Path -LiteralPath $CredDpapiPath -PathType Leaf)) {
        if (-not (Test-Path -LiteralPath $CredentialXml -PathType Leaf)) {
            throw 'Guest credential is missing. Export it to host.credential_xml and run bridge/admin/Install-Bridge.ps1.'
        }
        $credential = Import-Clixml -LiteralPath $CredentialXml
        if ($credential -isnot [pscredential]) { throw 'host.credential_xml must contain a PSCredential.' }
        return $credential
    }
    if (-not (Test-Path -LiteralPath $CredEntropyPath -PathType Leaf)) {
        throw "Missing DPAPI entropy file: $CredEntropyPath"
    }
    $protected = [System.IO.File]::ReadAllBytes($CredDpapiPath)
    $entropy   = [System.IO.File]::ReadAllBytes($CredEntropyPath)
    $plainBytes = $null
    $chars = $null
    try {
        $plainBytes = [System.Security.Cryptography.ProtectedData]::Unprotect(
            $protected,
            $entropy,
            [System.Security.Cryptography.DataProtectionScope]::LocalMachine
        )
        $chars = [System.Text.Encoding]::UTF8.GetChars($plainBytes)
        $sec = New-Object System.Security.SecureString
        foreach ($ch in $chars) { $sec.AppendChar($ch) }
        $sec.MakeReadOnly()
        return [pscredential]::new($GuestUser, $sec)
    } finally {
        if ($chars) { [Array]::Clear($chars, 0, $chars.Length) }
        if ($plainBytes) { [Array]::Clear($plainBytes, 0, $plainBytes.Length) }
        if ($entropy)    { [Array]::Clear($entropy, 0, $entropy.Length) }
    }
}

function Test-PortListening {
    param(
        [string]$Address,
        [int]$Port
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $connection = $client.ConnectAsync($Address, $Port)
        return ($connection.Wait(500) -and $client.Connected)
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

function Get-GatewayPortStates {
    $ports = [ordered]@{}
    if ($GatewayEnabled) {
        foreach ($probe in $GatewayProbePorts) {
            $address = [string]$probe.host
            $port = [int]$probe.port
            $endpoint = if ($address.Contains(':')) { '[{0}]:{1}' -f $address, $port } else { '{0}:{1}' -f $address, $port }
            $ports[$endpoint] = Test-PortListening -Address $address -Port $port
        }
    }
    return $ports
}

function Get-GatewayStatusObject {
    if (-not (Test-Path -LiteralPath $GatewayStatus -PathType Leaf)) {
        return $null
    }
    try {
        return (Get-Content -LiteralPath $GatewayStatus -Raw -ErrorAction Stop | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Test-GatewayStatusFresh {
    param(
        $StatusObj,
        [int]$MaxAgeSec = 180
    )
    if ($null -eq $StatusObj) { return $false }
    $timeStr = if ($StatusObj.PSObject.Properties.Name -contains 'Time') { [string]$StatusObj.Time } else { '' }
    if ([string]::IsNullOrWhiteSpace($timeStr)) { return $false }
    $parsed = [DateTimeOffset]::MinValue
    if (-not [DateTimeOffset]::TryParse($timeStr, [ref]$parsed)) { return $false }
    $ageSec = ([DateTimeOffset]::UtcNow - $parsed.ToUniversalTime()).TotalSeconds
    return ($ageSec -le $MaxAgeSec -and $ageSec -ge -300)
}

function Ensure-GatewayHealthy {
    if (-not $GatewayEnabled) { return $true }

    $task = Get-ScheduledTask -TaskName $GatewayTaskName -ErrorAction SilentlyContinue
    if (-not $task) { throw "Gateway scheduled task '$GatewayTaskName' was not found." }
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    $startAttempted = $false
    do {
        if (Test-Path -LiteralPath $GatewayPaused -PathType Leaf) {
            throw "Gateway task '$GatewayTaskName' is manually paused."
        }
        $ports = Get-GatewayPortStates
        $st = Get-GatewayStatusObject
        $fresh = Test-GatewayStatusFresh -StatusObj $st
        if (($ports.Values -notcontains $false) -and $fresh -and $st.State -eq 'Online' -and
            (-not $ExpectedExitIP -or $st.ExitIP -eq $ExpectedExitIP)) {
            return $true
        }
        if (-not $startAttempted -and $task.State -ne 'Running') {
            $startAttempted = $true
            Write-DaemonLog -Message "Starting gateway scheduled task '$GatewayTaskName'." -Level 'WARN'
            Start-ScheduledTask -TaskName $GatewayTaskName -ErrorAction SilentlyContinue
        }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)

    $portDetails = ($ports | ConvertTo-Json -Compress)
    throw "Gateway unhealthy (ports=$portDetails, state=$($st.State), exit IP=$($st.ExitIP), fresh=$fresh). Check $GatewayStatus and '$GatewayTaskName'."
}

function Get-BridgeVM {
    Import-SystemHyperVModule
    $parsedId = [guid]::Empty
    if ([guid]::TryParse([string]$VmId, [ref]$parsedId) -and $parsedId -ne [guid]::Empty) {
        return Get-VM -Id $parsedId -ErrorAction Stop
    }
    return Get-VM -Name $VmName -ErrorAction Stop
}

function Ensure-VMRunningAndSession {
    param([pscredential]$Credential)
    $vm = Get-BridgeVM
    if ($vm.State -in @('Off', 'Saved')) {
        Write-DaemonLog -Message "Starting $VmName from state $($vm.State)."
        Start-VM -VM $vm | Out-Null
    } elseif ($vm.State -eq 'Paused') {
        Write-DaemonLog -Message "Resuming $VmName from Paused state."
        Resume-VM -VM $vm | Out-Null
    } elseif ($vm.State -notin @('Running', 'Starting', 'Resuming')) {
        throw "$VmName cannot be started from state $($vm.State)."
    }

    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    $lastErr = $null
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            $s = New-PSSession -VMId $vm.Id -Credential $Credential -ErrorAction Stop
            return $s
        } catch {
            $lastErr = $_.Exception.Message
            Start-Sleep -Seconds 2
        }
    }
    throw "PowerShell Direct session to $VmName failed to become ready within 120s: $lastErr"
}

function Test-PureAsciiBytes {
    param([byte[]]$Bytes)
    foreach ($b in $Bytes) {
        if ($b -gt 127) { return $false }
        if ($b -lt 32 -and $b -ne 9 -and $b -ne 10 -and $b -ne 13) { return $false }
    }
    return $true
}

function Test-JobAirlockDefenseInDepth {
    param(
        [string]$RunningJobPath,
        $JobObj
    )
    $violations = New-Object System.Collections.Generic.List[string]

    $fileJobId = [System.IO.Path]::GetFileNameWithoutExtension($RunningJobPath)
    if ($JobObj.job_id -cne $fileJobId) {
        $violations.Add('The job_id must match the queue filename.')
    }
    $slug = [string]$JobObj.project_slug
    if (-not $slug -or $slug -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {
        $violations.Add('Invalid project_slug format (must be pure ASCII identifier).')
    }
    $resumeRaw = if ($JobObj.PSObject.Properties.Name -contains 'resume_session_id' -and $null -ne $JobObj.resume_session_id) { [string]$JobObj.resume_session_id } else { '' }
    if (-not [string]::IsNullOrWhiteSpace($resumeRaw)) {
        if ($resumeRaw.Trim() -notmatch '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$') {
            $violations.Add('Invalid resume_session_id format (must be a strict UUID).')
        }
    }
    $prompt = [string]$JobObj.prompt
    if (-not $prompt) {
        $violations.Add('Prompt is empty.')
    } else {
        $promptBytes = $Utf8NoBom.GetBytes($prompt)
        if (-not (Test-PureAsciiBytes -Bytes $promptBytes)) {
            $violations.Add('Prompt contains non-ASCII or disallowed control bytes.')
        }
    }

    $totalBytes = if ($prompt) { $Utf8NoBom.GetByteCount($prompt) } else { 0 }
    $stagedDir = [string]$JobObj.staged_dir
    $stagedFiles = @()
    if ($JobObj.staged_files) { $stagedFiles = @($JobObj.staged_files) }

    if ($stagedFiles.Count -gt 0) {
        $expectedStaging = [System.IO.Path]::GetFullPath((Join-Path $StagedDirRoot $fileJobId)).TrimEnd('\')
        if (-not $stagedDir -or [System.IO.Path]::GetFullPath($stagedDir).TrimEnd('\') -ine $expectedStaging) {
            $violations.Add('The staged directory must be inside jobs\staged and match the queue filename.')
        } elseif (-not (Test-Path -LiteralPath $stagedDir -PathType Container)) {
            $violations.Add('The job staging directory was not found.')
        } else {
            $stagedRootFull = [System.IO.Path]::GetFullPath($stagedDir).TrimEnd('\') + '\'
            foreach ($rel in $stagedFiles) {
                $relStr = [string]$rel
                if (-not (Test-PureAsciiBytes -Bytes ($Utf8NoBom.GetBytes($relStr)))) {
                    $violations.Add("Staged relative path contains non-ASCII bytes: $relStr")
                    continue
                }
                if ($relStr -match '(^|[\\/])\.\.([\\/]|$)' -or [System.IO.Path]::IsPathRooted($relStr)) {
                    $violations.Add("Illegal path traversal or rooted path: $relStr")
                    continue
                }
                $fullPath = [System.IO.Path]::GetFullPath((Join-Path $stagedDir $relStr))
                if (-not $fullPath.StartsWith($stagedRootFull, [StringComparison]::OrdinalIgnoreCase)) {
                    $violations.Add("Staged file escapes staged_dir: $relStr")
                    continue
                }
                if (-not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
                    $violations.Add("Staged file missing: $relStr")
                    continue
                }
                $item = Get-Item -LiteralPath $fullPath -Force
                if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    $violations.Add("Symlink/reparse point rejected: $relStr")
                    continue
                }
                $bytes = [System.IO.File]::ReadAllBytes($fullPath)
                $totalBytes += $bytes.Length
                if ($totalBytes -gt $MaxPayloadBytes) {
                    $violations.Add("Total payload exceeds $MaxPayloadBytes bytes.")
                    break
                }
                if (-not (Test-PureAsciiBytes -Bytes $bytes)) {
                    $violations.Add("Staged file contains non-ASCII or binary bytes: $relStr")
                }
            }
        }
    }

    # Avoid opening rejected staging paths in the Python verifier.
    if ($violations.Count -gt 0) { return $violations.ToArray() }

    # Re-verify via Python gate.py --check-job (FAIL-CLOSED)
    $pyExe = Get-PythonPath
    if (-not $pyExe) {
        $violations.Add('Fail-closed: Python executable not found for gate.py verification.')
    } elseif (-not (Test-Path -LiteralPath $GatePyPath -PathType Leaf)) {
        $violations.Add("Fail-closed: gate.py not found at $GatePyPath.")
    } else {
        try {
            $saveEap = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                $gateOut = & $pyExe -I -S -B $GatePyPath '--config' $ConfigPath '--check-job' $RunningJobPath 2>&1
                $gateCode = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $saveEap
            }
            if ($gateCode -ne 0) {
                $msg = ($gateOut | Out-String).Trim()
                if (-not $msg) { $msg = "gate.py --check-job exited with code $gateCode" }
                $violations.Add("gate.py rejected job: $msg")
            }
        } catch {
            $violations.Add("gate.py check execution failed: $($_.Exception.Message)")
        }
    }

    return @($violations)
}

function Sync-GuestRunScript {
    param([System.Management.Automation.Runspaces.PSSession]$Session)
    if (-not (Test-Path -LiteralPath $GuestRunSrc -PathType Leaf)) {
        throw "Host Guest-RunClaude.ps1 not found at $GuestRunSrc"
    }
    $localItem = Get-Item -LiteralPath $GuestRunSrc
    $needCopy = Invoke-Command -Session $Session -ArgumentList $GuestWorkRoot, $localItem.Length, $localItem.LastWriteTimeUtc.Ticks -ScriptBlock {
        param([string]$WorkRoot, [long]$ExpectedLen, [long]$ExpectedTicks)
        $binDir = Join-Path $WorkRoot 'bin'
        if (-not (Test-Path -LiteralPath $binDir)) {
            New-Item -ItemType Directory -Path $binDir -Force | Out-Null
        }
        $dst = Join-Path $binDir 'Guest-RunClaude.ps1'
        if (-not (Test-Path -LiteralPath $dst -PathType Leaf)) { return $true }
        $fi = Get-Item -LiteralPath $dst
        return ($fi.Length -ne $ExpectedLen -or $fi.LastWriteTimeUtc.Ticks -lt $ExpectedTicks)
    }
    if ($needCopy) {
        $destination = [System.IO.Path]::Combine($GuestWorkRoot, 'bin\Guest-RunClaude.ps1')
        Copy-Item -LiteralPath $GuestRunSrc -Destination $destination -ToSession $Session -Force
    }
}

function Stop-GuestClaudeOrphans {
    param([pscredential]$Credential)
    $ks = $null
    try {
        $vm = Get-BridgeVM
        $ks = New-PSSession -VMId $vm.Id -Credential $Credential -ErrorAction Stop
        Invoke-Command -Session $ks -ScriptBlock {
            $ErrorActionPreference = 'Continue'
            Get-CimInstance -ClassName Win32_Process -Filter "Name = 'claude.exe'" |
                Where-Object { $_.ProcessId -ne $PID } | ForEach-Object {
                    & taskkill.exe /F /PID $_.ProcessId /T 2>$null | Out-Null
                }
        } | Out-Null
        Write-DaemonLog -Message 'Executed orphan claude.exe cleanup inside Guest.' -Level 'WARN'
    } catch {
        Write-DaemonLog -Message "Failed to run orphan claude.exe cleanup inside Guest: $($_.Exception.Message)" -Level 'ERROR'
    } finally {
        if ($ks) { Remove-PSSession -Session $ks -ErrorAction SilentlyContinue }
    }
}

$script:LastGuestProbeUtc = [DateTime]::MinValue
$script:LastGuestUsageUtc = [DateTime]::MinValue
$script:LastManualUsageRefreshUtc = [DateTime]::MinValue
$script:AuthInvalidated = $false
$script:AuthInvalidatedCredTicks = [int64]0
$script:LastKnownCredTicks = [int64]0
$script:CachedGuestInfo = @{
    guest_claude_installed = $null
    guest_claude_logged_in = $null
    guest_exit_ip          = $null
    official_usage         = $null
    probe_error            = $null
}

function Get-UnexpiredQuotaUsage {
    param($Usage, [DateTimeOffset]$Now = [DateTimeOffset]::UtcNow)
    if ($null -eq $Usage) { return }

    $validUsage = @{ source_kind = $Usage.source_kind; sampled_at = $null }
    $latestPercentStamp = $null
    $latestResetStamp = $null
    foreach ($name in @('five_hour', 'seven_day', 'seven_day_opus')) {
        $window = $Usage[$name]
        $stamp = [DateTimeOffset]::MinValue
        $reset = [DateTimeOffset]::MinValue
        $maxAgeHours = if ($name -eq 'five_hour') { 5 } else { 168 }
        $validUsage[$name] = @{ used_percent = $null; resets_at = $null; sampled_at = $null }
        if ($name -eq 'seven_day_opus') { $validUsage[$name].utilization = $null }
        if ($null -eq $window -or -not [DateTimeOffset]::TryParse([string]$window.sampled_at, [ref]$stamp) -or
            $stamp -lt $Now.AddHours(-$maxAgeHours) -or $stamp -gt $Now.AddSeconds(300)) { continue }
        if ($window.resets_at -and
            (-not [DateTimeOffset]::TryParse([string]$window.resets_at, [ref]$reset) -or $reset -lt $Now)) { continue }

        $validUsage[$name] = $window
        if ($null -ne $window.used_percent -and ($null -eq $latestPercentStamp -or $stamp -gt $latestPercentStamp)) {
            $latestPercentStamp = $stamp
        }
        if ($window.resets_at -and ($null -eq $latestResetStamp -or $stamp -gt $latestResetStamp)) {
            $latestResetStamp = $stamp
        }
    }

    $latestStamp = if ($null -ne $latestPercentStamp) { $latestPercentStamp } else { $latestResetStamp }
    if ($null -eq $latestStamp) { return }
    $validUsage.sampled_at = $latestStamp.ToString('o')
    return $validUsage
}

function Probe-GuestHealth {
    param(
        [pscredential]$Credential,
        [System.Management.Automation.Runspaces.PSSession]$ExistingSession = $null,
        [switch]$SkipExitIpProbe
    )
    $info = @{
        guest_claude_installed = $script:CachedGuestInfo.guest_claude_installed
        guest_claude_logged_in = $script:CachedGuestInfo.guest_claude_logged_in
        guest_exit_ip          = $script:CachedGuestInfo.guest_exit_ip
        official_usage         = $script:CachedGuestInfo.official_usage
        probe_error            = $null
    }
    $ps = $ExistingSession
    $ownsSession = ($null -eq $ExistingSession)
    try {
        if ($ownsSession) {
            $vm = Get-BridgeVM
            $ps = New-PSSession -VMId $vm.Id -Credential $Credential -ErrorAction Stop
        }
        $res = Invoke-Command -Session $ps -ArgumentList ([bool]$SkipExitIpProbe), $GuestProfileDir, $GuestWorkRoot -ScriptBlock {
            param([bool]$SkipExit, [string]$ProfileDir, [string]$WorkRoot)
            $ErrorActionPreference = 'Continue'
            $claudeExe = (Join-Path $ProfileDir '.local\bin\claude.exe')
            $installed = Test-Path -LiteralPath $claudeExe -PathType Leaf
            $now = [DateTimeOffset]::UtcNow
            $credFile = Get-Item -LiteralPath (Join-Path $ProfileDir '.claude\.credentials.json') -Force -ErrorAction SilentlyContinue
            # Use file metadata as a startup sign-in hint. Job results still invalidate it.
            $loggedIn = $credFile -is [System.IO.FileInfo] -and $credFile.Length -gt 0 -and
                ($credFile.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0
            $credMtimeTicks = if ($loggedIn) { [int64]$credFile.LastWriteTimeUtc.Ticks } else { [int64]0 }

            function Get-QuotaField {
                param($Object, [string[]]$Names)
                if ($null -eq $Object) { return }
                foreach ($name in $Names) {
                    $property = $Object.PSObject.Properties[$name]
                    if ($null -ne $property -and $null -ne $property.Value) { return ,$property.Value }
                }
            }

            function Convert-QuotaPercent {
                param($Value, [switch]$FractionAllowed)
                if ($Value -isnot [string] -and ($Value -isnot [ValueType] -or $Value -is [bool])) { return }
                $number = [double]0
                $culture = [Globalization.CultureInfo]::InvariantCulture
                if (-not [double]::TryParse([Convert]::ToString($Value, $culture), [Globalization.NumberStyles]::Float, $culture, [ref]$number)) { return }
                if ([double]::IsNaN($number) -or $number -lt 0 -or $number -gt 100) { return }
                if ($FractionAllowed -and $number -gt 0 -and $number -lt 1) { $number *= 100 }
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

            function Test-QuotaCandidate {
                param([string]$Name, $Percent, $Reset, $Sample)
                if ($null -eq $Sample -or ($null -eq $Percent -and $null -eq $Reset)) { return $false }
                $maxAgeHours = if ($Name -eq 'five_hour') { 5 } else { 168 }
                return ($Sample -ge $now.AddHours(-$maxAgeHours) -and $Sample -le $now.AddSeconds(300) -and
                    ($null -eq $Reset -or $Reset -ge $now))
            }

            function Add-QuotaCandidate {
                param([string]$Name, $Percent, $Reset, $Sample, [string]$Source)
                if (-not (Test-QuotaCandidate $Name $Percent $Reset $Sample)) { return }
                $candidates[$Name].Add(@{ used_percent = $Percent; resets_at = $Reset; sampled_at = $Sample; source_kind = $Source })
            }

            function Merge-QuotaCandidates {
                param([hashtable]$Candidates)
                $usage = @{ source_kind = $null; sampled_at = $null }
                $numericSources = @{}
                $resetSources = @{}
                $latestSample = $null
                $latestResetSample = $null
                foreach ($name in @('five_hour', 'seven_day', 'seven_day_opus')) {
                    $winner = $null
                    $resetWinner = $null
                    foreach ($entry in $Candidates[$name]) {
                        if ($null -ne $entry.used_percent -and ($null -eq $winner -or $entry.sampled_at -gt $winner.sampled_at)) {
                            $winner = $entry
                        }
                        if ($null -ne $entry.resets_at -and ($null -eq $resetWinner -or $entry.sampled_at -gt $resetWinner.sampled_at)) {
                            $resetWinner = $entry
                        }
                    }

                    $window = @{ used_percent = $null; resets_at = $null; sampled_at = $null }
                    if ($winner) {
                        $window.used_percent = $winner.used_percent
                        $window.sampled_at = $winner.sampled_at.ToString('o')
                        $numericSources[$winner.source_kind] = $true
                        if ($null -eq $latestSample -or $winner.sampled_at -gt $latestSample) { $latestSample = $winner.sampled_at }
                    } elseif ($resetWinner) {
                        $window.sampled_at = $resetWinner.sampled_at.ToString('o')
                        $resetSources[$resetWinner.source_kind] = $true
                        if ($null -eq $latestResetSample -or $resetWinner.sampled_at -gt $latestResetSample) {
                            $latestResetSample = $resetWinner.sampled_at
                        }
                    }
                    $windowDurationSec = if ($name -eq 'five_hour') { 5 * 3600 } else { 7 * 86400 }
                    $reset = if ($winner -and $null -ne $winner.resets_at) {
                        $winner.resets_at
                    } elseif ($resetWinner -and (-not $winner -or
                        (($resetWinner.resets_at - $winner.sampled_at).TotalSeconds -le ($windowDurationSec + 180) -and
                         $resetWinner.sampled_at -ge $winner.sampled_at.AddMinutes(-5)))) {
                        $resetWinner.resets_at
                    }
                    if ($null -ne $reset) { $window.resets_at = $reset.ToString('o') }
                    if ($name -eq 'seven_day_opus') { $window.utilization = $window.used_percent }
                    $usage[$name] = $window
                }
                if ($null -ne $latestSample) {
                    $usage.sampled_at = $latestSample.ToString('o')
                    $usage.source_kind = if ($numericSources.Count -gt 1) { 'mixed' } else { @($numericSources.Keys)[0] }
                } elseif ($null -ne $latestResetSample) {
                    $usage.sampled_at = $latestResetSample.ToString('o')
                    $usage.source_kind = if ($resetSources.Count -gt 1) { 'mixed' } else { @($resetSources.Keys)[0] }
                } else {
                    return
                }
                return $usage
            }

            $windowNames = @('five_hour', 'seven_day', 'seven_day_opus')
            $candidates = @{}
            foreach ($name in $windowNames) { $candidates[$name] = New-Object System.Collections.Generic.List[hashtable] }

            $quotaRead = @{ failed = $false; parsed = $false }
            function Read-GuestQuotaJson {
                param([string]$Path, [switch]$Configuration)
                try {
                    $file = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
                } catch [System.Management.Automation.ItemNotFoundException] {
                    return
                } catch {
                    if (-not $Configuration) { $quotaRead.failed = $true }
                    return
                }
                if ($file -isnot [System.IO.FileInfo] -or
                    ($file.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { return }
                try {
                    $json = Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 -ErrorAction Stop
                    $data = ConvertFrom-Json -InputObject $json -ErrorAction Stop
                    if ($null -ne $data -and -not $Configuration) { $quotaRead.parsed = $true }
                    return ,$data
                } catch {
                    if (-not $Configuration) { $quotaRead.failed = $true }
                    return
                }
            }

            # Quota sources are read independently so a damaged cache cannot mask the others.
            $desktopDir = Join-Path $ProfileDir 'AppData\Roaming\Claude'
            $packageRoot = Join-Path $ProfileDir 'AppData\Local\Packages'
            $desktopRoots = @($desktopDir)
            foreach ($package in Get-ChildItem -LiteralPath $packageRoot -Filter 'Claude_*' -Directory -Force -ErrorAction SilentlyContinue) {
                if (($package.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0) {
                    $desktopRoots += Join-Path $package.FullName 'LocalCache\Roaming\Claude'
                }
            }

            $desktopFields = @{
                five_hour      = @{ percent = @('fh'); reset = @('fhr', 'fh_resets_at', 'five_hour_resets_at') }
                seven_day      = @{ percent = @('sd'); reset = @('sdr', 'sd_resets_at', 'seven_day_resets_at') }
                seven_day_opus = @{ percent = @('sdo', 'opus', 'seven_day_opus'); reset = @('sdor', 'sdo_resets_at', 'opus_resets_at', 'seven_day_opus_resets_at') }
            }
            foreach ($root in $desktopRoots) {
                $orgUuid = $null
                $config = Read-GuestQuotaJson -Path (Join-Path $root 'config.json') -Configuration
                $id = Get-QuotaField $config @('orgUuid', 'activeOrganizationUuid', 'lastActiveOrganizationUuid', 'organizationUuid')
                if ($null -eq $id) {
                    $organization = Get-QuotaField $config @('activeOrganization', 'organization')
                    $id = Get-QuotaField $organization @('uuid', 'id')
                }
                $uuid = [guid]::Empty
                if ($id -is [string] -and [guid]::TryParse($id, [ref]$uuid)) { $orgUuid = $uuid }

                $history = Read-GuestQuotaJson -Path (Join-Path $root 'plan-usage-history.json')
                $samples = Get-QuotaField $history 'samples'
                if ($null -eq $samples) { continue }
                if ($null -ne $orgUuid) {
                    $matching = @($samples | Where-Object { ((Get-QuotaField $_ 'org') -as [guid]) -eq $orgUuid })
                    $samples = if ($matching.Count -gt 0) { $matching } else {
                        @($samples | Where-Object { $null -ne $_ -and $null -eq $_.PSObject.Properties['org'] })
                    }
                }
                $latestWindows = @{}
                foreach ($record in $samples) {
                    $stamp = Convert-QuotaTime (Get-QuotaField $record 't')
                    $values = Get-QuotaField $record 'u'
                    if ($null -eq $stamp -or $stamp -lt $now.AddDays(-7) -or $stamp -gt $now.AddSeconds(300)) { continue }
                    foreach ($name in $windowNames) {
                        if ($latestWindows.ContainsKey($name) -and $stamp -le $latestWindows[$name].time) { continue }
                        $fields = $desktopFields[$name]
                        $percent = $null
                        foreach ($key in $fields.percent) {
                            $percent = Convert-QuotaPercent (Get-QuotaField $values $key)
                            if ($null -ne $percent) { break }
                        }
                        $reset = Convert-QuotaTime (Get-QuotaField $values $fields.reset)
                        if ($null -eq $reset) { $reset = Convert-QuotaTime (Get-QuotaField $record $fields.reset) }
                        if (Test-QuotaCandidate $name $percent $reset $stamp) {
                            $latestWindows[$name] = @{ percent = $percent; reset = $reset; time = $stamp }
                        }
                    }
                }
                foreach ($name in $latestWindows.Keys) {
                    $window = $latestWindows[$name]
                    Add-QuotaCandidate $name $window.percent $window.reset $window.time 'claude_desktop_history'
                }
            }

            $cliCaches = [ordered]@{}
            $cliCaches[(Join-Path $WorkRoot 'state\statusline-rate-limits.json')] = 'claude_code_statusline'
            $cliCaches[(Join-Path $WorkRoot 'state\cli-rate-limits.json')] = 'claude_code_stream'
            foreach ($path in $cliCaches.Keys) {
                $cache = Read-GuestQuotaJson -Path $path
                foreach ($name in $windowNames) {
                    $window = Get-QuotaField $cache $name
                    $percent = Convert-QuotaPercent (Get-QuotaField $window 'used_percent')
                    $reset = Convert-QuotaTime (Get-QuotaField $window 'resets_at')
                    $stamp = Convert-QuotaTime (Get-QuotaField $window 'sampled_at')
                    Add-QuotaCandidate $name $percent $reset $stamp $cliCaches[$path]
                }
            }

            $metaPath = Join-Path $ProfileDir '.claude.json'
            $stampKeys = @('sampled_at', 'sampledAt', 'timestamp', 'updated_at', 'updatedAt', 'lastUpdatedAt', 'fetchedAt', 'cachedAt', 't')
            $meta = Read-GuestQuotaJson -Path $metaPath
            foreach ($sectionName in @('cachedUsageUtilization', 'rateLimits')) {
                $section = Get-QuotaField $meta $sectionName
                if ($null -eq $section) { continue }
                $sectionStamp = Convert-QuotaTime (Get-QuotaField $section $stampKeys)
                foreach ($name in $windowNames) {
                    $value = Get-QuotaField $section $name
                    $percent = if ($value -is [ValueType] -or $value -is [string]) {
                        Convert-QuotaPercent $value
                    } else {
                        Convert-QuotaPercent (Get-QuotaField $value @('used_percentage', 'used_percent'))
                    }
                    if ($null -eq $percent) {
                        $percent = Convert-QuotaPercent (Get-QuotaField $value 'utilization') -FractionAllowed
                    }
                    $reset = Convert-QuotaTime (Get-QuotaField $value @('resets_at', 'resetsAt'))
                    if ($null -eq $reset) { $reset = Convert-QuotaTime (Get-QuotaField $section ($name + '_resets_at')) }
                    $windowStamp = Get-QuotaField $value $stampKeys
                    $stamp = if ($null -ne $windowStamp) { Convert-QuotaTime $windowStamp } else { $sectionStamp }
                    Add-QuotaCandidate $name $percent $reset $stamp 'claude_local_cache'
                }
            }

            $officialUsage = Merge-QuotaCandidates -Candidates $candidates

            $exitIp = $null
            $exitErr = $null
            if (-not $SkipExit) {
                try {
                    $trace = @(& curl.exe -fs --noproxy '*' --connect-timeout 4 --max-time 6 'https://www.cloudflare.com/cdn-cgi/trace' 2>$null)
                    if ($LASTEXITCODE -eq 0) {
                        foreach ($line in $trace) {
                            if ($line -match '^ip=(.+)$') { $exitIp = $Matches[1].Trim() }
                        }
                        if (-not $exitIp) { $exitErr = 'Guest trace returned empty IP.' }
                    } else {
                        $exitErr = "Guest exit IP probe curl exited with code $LASTEXITCODE."
                    }
                } catch {
                    $exitErr = "Guest exit IP probe failed: $($_.Exception.Message)"
                }
            }
            @{
                installed      = $installed
                loggedIn       = $loggedIn
                credMtimeTicks = $credMtimeTicks
                officialUsage  = $officialUsage
                preserveUsage  = $quotaRead.failed -and -not $quotaRead.parsed
                exitIp         = $exitIp
                exitErr        = $exitErr
                skippedExit    = $SkipExit
            }
        }
        $credTicks = [int64]$res.credMtimeTicks
        $script:LastKnownCredTicks = $credTicks
        $effectiveLoggedIn = [bool]$res.loggedIn
        if ($script:AuthInvalidated) {
            if ($credTicks -gt $script:AuthInvalidatedCredTicks) {
                $script:AuthInvalidated = $false
            } else {
                $effectiveLoggedIn = $false
            }
        }
        $info.guest_claude_installed = [bool]$res.installed
        $info.guest_claude_logged_in = $effectiveLoggedIn
        $info.official_usage = if ($res.preserveUsage) {
            Get-UnexpiredQuotaUsage $script:CachedGuestInfo.official_usage
        } else {
            $res.officialUsage
        }
        if (-not $res.skippedExit) {
            $info.guest_exit_ip      = $res.exitIp
            if ($ExpectedExitIP) { $info.probe_error = $res.exitErr }
        }
    } catch {
        $info.probe_error = "Guest health probe failed: $($_.Exception.Message)"
        if (-not $SkipExitIpProbe) {
            $info.guest_exit_ip = $null
        }
    } finally {
        if ($ownsSession -and $ps) { Remove-PSSession -Session $ps -ErrorAction SilentlyContinue }
    }
    return $info
}

function Update-Heartbeat {
    param(
        [string]$DaemonState = 'running',
        [string]$LastError = $null,
        [pscredential]$Credential = $null,
        [switch]$ForceGuestProbe,
        [switch]$ForceUsageProbe,
        [switch]$RequireStatusWrite
    )
    $vmState = 'Unknown'
    try {
        $vm = Get-BridgeVM
        $vmState = [string]$vm.State
    } catch {
        $vmState = 'Error'
    }

    $gatewayPorts = Get-GatewayPortStates
    $exitIp  = $null
    $effectiveError = $LastError

    if ($vmState -eq 'Running' -and $Credential) {
        $age = ([DateTime]::UtcNow - $script:LastGuestProbeUtc).TotalSeconds
        $usageAge = ([DateTime]::UtcNow - $script:LastGuestUsageUtc).TotalSeconds
        if ($ForceGuestProbe -or $age -ge $GuestProbeIntervalSec -or (-not $ForceUsageProbe -and -not $script:CachedGuestInfo.guest_exit_ip -and $age -ge 60)) {
            $script:CachedGuestInfo = Probe-GuestHealth -Credential $Credential
            $nowUtc = [DateTime]::UtcNow
            $script:LastGuestProbeUtc = $nowUtc
            $script:LastGuestUsageUtc = $nowUtc
        } elseif ($ForceUsageProbe -or $usageAge -ge $GuestUsageIntervalSec) {
            $script:CachedGuestInfo = Probe-GuestHealth -Credential $Credential -SkipExitIpProbe
            $script:LastGuestUsageUtc = [DateTime]::UtcNow
        }
        $exitIp = $script:CachedGuestInfo.guest_exit_ip
        if (-not $effectiveError) { $effectiveError = $script:CachedGuestInfo.probe_error }
    } elseif ($vmState -ne 'Running') {
        $script:LastGuestProbeUtc = [DateTime]::MinValue
        $script:LastGuestUsageUtc = [DateTime]::MinValue
        $script:CachedGuestInfo = @{
            guest_claude_installed = $null
            guest_claude_logged_in = $null
            guest_exit_ip          = $null
            official_usage         = $script:CachedGuestInfo.official_usage
            probe_error            = $null
        }
    }

    $qQueued    = @(Get-ChildItem -LiteralPath $QueuedDir -Filter '*.json' -File -ErrorAction SilentlyContinue).Count
    $qRunning   = @(Get-ChildItem -LiteralPath $RunningDir -Filter '*.json' -File -ErrorAction SilentlyContinue).Count
    $qCompleted = @(Get-ChildItem -LiteralPath $CompletedDir -Directory -ErrorAction SilentlyContinue).Count

    $payload = [ordered]@{
        daemon                 = $DaemonState
        updated_at             = [DateTime]::UtcNow.ToString('o')
        vm_state               = $vmState
        gateway_enabled       = $GatewayEnabled
        gateway_ports         = $gatewayPorts
        guest_claude_installed = $script:CachedGuestInfo.guest_claude_installed
        guest_claude_logged_in = $script:CachedGuestInfo.guest_claude_logged_in
        guest_exit_ip          = $exitIp
        queues                 = [ordered]@{
            queued    = $qQueued
            running   = $qRunning
            completed = $qCompleted
        }
        official_usage         = $script:CachedGuestInfo.official_usage
        last_error             = $effectiveError
    }
    try {
        Write-AtomicJson -Path $StatusPath -Object $payload -Depth 6
    } catch {
        Write-DaemonLog -Message "Failed to write status.json: $($_.Exception.Message)" -Level 'ERROR'
        if ($RequireStatusWrite) { throw }
    }
}

function Write-JobResult {
    param(
        [string]$JobId,
        [string]$State,
        [string]$Model,
        [string]$SessionId,
        [string]$ResponseText,
        [string[]]$ChangedFiles,
        [long]$DurationMs,
        [string]$ErrorMessage,
        $RawCliMeta
    )
    $jobOutDir = Join-Path $CompletedDir $JobId
    $outputsDir = Join-Path $jobOutDir 'outputs'
    if (-not (Test-Path -LiteralPath $outputsDir)) {
        New-Item -ItemType Directory -Path $outputsDir -Force | Out-Null
    }
    $cfList = New-Object System.Collections.Generic.List[string]
    if ($null -ne $ChangedFiles) {
        foreach ($cf in $ChangedFiles) {
            if (-not [string]::IsNullOrEmpty($cf)) {
                $cfList.Add([string]$cf)
            }
        }
    }
    $cfArray = [string[]]$cfList.ToArray()
    $resultObj = [ordered]@{
        job_id        = $JobId
        state         = $State
        finished_at   = [DateTime]::UtcNow.ToString('o')
        model         = $Model
        session_id    = $SessionId
        response_text = $ResponseText
        changed_files = $cfArray
        duration_ms   = $DurationMs
        error         = $ErrorMessage
        raw_cli_meta  = $RawCliMeta
    }
    Write-AtomicJson -Path (Join-Path $jobOutDir 'result.json') -Object $resultObj -Depth 12
}

function Recover-OrphanedRunningJobs {
    try {
        $orphans = @(Get-ChildItem -LiteralPath $RunningDir -Filter '*.json' -File -ErrorAction SilentlyContinue)
        foreach ($of in $orphans) {
            $orphanId = [System.IO.Path]::GetFileNameWithoutExtension($of.Name)
            if ($orphanId -notmatch $JobIdPattern -or
                ($of.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
            $orphanModel = $DefaultModel
            try {
                $obj = Get-Content -LiteralPath $of.FullName -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json
                if ($obj -and $obj.PSObject.Properties.Name -contains 'model' -and $obj.model) {
                    $orphanModel = [string]$obj.model
                }
            } catch {}
            Write-JobResult -JobId $orphanId -State 'error' -Model $orphanModel -SessionId $null `
                -ResponseText '' -ChangedFiles @() -DurationMs 0 `
                -ErrorMessage 'Recovered orphaned running job after daemon restart.' -RawCliMeta $null
            Remove-Item -LiteralPath $of.FullName -Force -ErrorAction SilentlyContinue
            $orphanPrompt = Join-Path $RunningDir "$orphanId.prompt.txt"
            if (Test-Path -LiteralPath $orphanPrompt) {
                Remove-Item -LiteralPath $orphanPrompt -Force -ErrorAction SilentlyContinue
            }
            Write-DaemonLog -Message "Recovered orphaned running job '$orphanId' as state='error'." -Level 'WARN'
        }
    } catch {
        Write-DaemonLog -Message "Orphaned running jobs recovery error: $($_.Exception.Message)" -Level 'ERROR'
    }
}

function Invoke-QueuedJob {
    param(
        [System.IO.FileInfo]$QueuedFile,
        [pscredential]$Credential
    )
    $jobId = [System.IO.Path]::GetFileNameWithoutExtension($QueuedFile.Name)
    if ($jobId -notmatch $JobIdPattern -or
        ($QueuedFile.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        return 'Rejected a queue entry with an invalid filename or reparse point.'
    }
    $runningPath = Join-Path $RunningDir $QueuedFile.Name
    try {
        [System.IO.File]::Move($QueuedFile.FullName, $runningPath)
    } catch {
        # Already claimed or removed
        return $null
    }

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $jobObj = $null
    $session = $null
    $tempPromptPath = $null
    $guestRunDir = $null
    $lastErr = $null

    try {
        $jobObj = Get-Content -LiteralPath $runningPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $mode        = if ($jobObj.mode) { [string]$jobObj.mode } else { 'ask' }
        $projectSlug = if ($jobObj.project_slug) { [string]$jobObj.project_slug } else { 'default' }
        $model       = if ($jobObj.model) { [string]$jobObj.model } else { $DefaultModel }
        $resumeId    = if ($jobObj.resume_session_id) { [string]$jobObj.resume_session_id } else { '' }
        $maxTurns    = if ($jobObj.max_turns) { [int]$jobObj.max_turns } else { 10 }
        $allowBash   = [bool]$jobObj.allow_bash
        $timeoutSec  = if ($jobObj.timeout_sec) { [int]$jobObj.timeout_sec } else { 420 }
        if ($timeoutSec -lt 30) { $timeoutSec = 30 }
        if ($timeoutSec -gt 1800) { $timeoutSec = 1800 }

        Write-DaemonLog -Message "Claimed job $jobId (mode=$mode, project=$projectSlug, model=$model, timeout=${timeoutSec}s)."

        # Defense-in-depth Airlock verification before VMBus copy
        $violations = @(Test-JobAirlockDefenseInDepth -RunningJobPath $runningPath -JobObj $jobObj)
        if ($violations.Count -gt 0) {
            $errMsg = 'Airlock rejected job before VMBus transfer: ' + ($violations -join '; ')
            Write-DaemonLog -Message "$jobId rejected: $errMsg" -Level 'WARN'
            Write-JobResult -JobId $jobId -State 'rejected' -Model $model -SessionId $null `
                -ResponseText '' -ChangedFiles @() -DurationMs $sw.ElapsedMilliseconds `
                -ErrorMessage $errMsg -RawCliMeta $null
            return $errMsg
        }

        # Verify Gateway & VM, and probe Guest health immediately before executing job
        $null = Ensure-GatewayHealthy
        $session = Ensure-VMRunningAndSession -Credential $Credential
        $script:CachedGuestInfo = Probe-GuestHealth -Credential $Credential -ExistingSession $session
        $nowJobProbe = [DateTime]::UtcNow
        $script:LastGuestProbeUtc = $nowJobProbe
        $script:LastGuestUsageUtc = $nowJobProbe
        if ($ExpectedExitIP -and $script:CachedGuestInfo.guest_exit_ip -ne $ExpectedExitIP) {
            throw "Pre-job Guest exit IP check failed (got '$($script:CachedGuestInfo.guest_exit_ip)', expected '$ExpectedExitIP'; $($script:CachedGuestInfo.probe_error))."
        }
        Sync-GuestRunScript -Session $session

        $guestWorkspace = [System.IO.Path]::Combine($GuestWorkRoot, "workspace\$projectSlug")
        $guestRunDir    = [System.IO.Path]::Combine($GuestWorkRoot, "runs\$jobId")
        $guestOutputs   = "$guestRunDir\outputs"
        $guestPrompt    = "$guestRunDir\prompt.txt"
        $guestResult    = "$guestRunDir\result.json"

        Invoke-Command -Session $session -ArgumentList $guestWorkspace, $guestRunDir, $guestOutputs -ScriptBlock {
            param($ws, $rd, $od)
            foreach ($p in @($ws, $rd, $od)) {
                if (-not (Test-Path -LiteralPath $p)) {
                    New-Item -ItemType Directory -Path $p -Force | Out-Null
                }
            }
        } | Out-Null

        # Copy prompt.txt to Guest
        $tempPromptPath = Join-Path $RunningDir "$jobId.prompt.txt"
        [System.IO.File]::WriteAllText($tempPromptPath, [string]$jobObj.prompt, $Utf8NoBom)
        Copy-Item -LiteralPath $tempPromptPath -Destination $guestPrompt -ToSession $session -Force

        # Copy staged files into Guest workspace
        $stagedDir = [string]$jobObj.staged_dir
        $stagedFiles = if ($jobObj.staged_files) { @($jobObj.staged_files) } else { @() }
        if ($stagedFiles.Count -gt 0 -and $stagedDir) {
            $relDirs = @($stagedFiles | ForEach-Object {
                $d = Split-Path -Parent ([string]$_)
                if ($d) { $d.Replace('/', '\') }
            } | Where-Object { $_ } | Select-Object -Unique)

            if ($relDirs.Count -gt 0) {
                Invoke-Command -Session $session -ArgumentList $guestWorkspace, (,$relDirs) -ScriptBlock {
                    param($ws, $dirs)
                    foreach ($d in $dirs) {
                        $target = Join-Path $ws $d
                        if (-not (Test-Path -LiteralPath $target)) {
                            New-Item -ItemType Directory -Path $target -Force | Out-Null
                        }
                    }
                } | Out-Null
            }

            foreach ($rel in $stagedFiles) {
                $relWin = ([string]$rel).Replace('/', '\')
                $srcFile = Join-Path $stagedDir $relWin
                $dstFile = Join-Path $guestWorkspace $relWin
                Copy-Item -LiteralPath $srcFile -Destination $dstFile -ToSession $session -Force
            }
        }

        # Invoke Guest-RunClaude.ps1 asynchronously with outer host timeout
        $psJob = Invoke-Command -Session $session -AsJob -ArgumentList @(
            $jobId, $mode, $projectSlug, $guestPrompt, $model, $resumeId, $maxTurns, $allowBash, $timeoutSec,
            $ExpectedExitIP, $GuestProfileDir, $GuestWorkRoot
        ) -ScriptBlock {
            param(
                [string]$JobId,
                [string]$Mode,
                [string]$ProjectSlug,
                [string]$PromptFile,
                [string]$Model,
                [string]$ResumeSessionId,
                [int]$MaxTurns,
                [bool]$AllowBash,
                [int]$TimeoutSec,
                [string]$ExpectedExitIP,
                [string]$GuestProfileDir,
                [string]$GuestWorkRoot
            )
            $ErrorActionPreference = 'Stop'
            try { Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force -ErrorAction SilentlyContinue } catch {}
            $invokeParams = @{
                JobId          = $JobId
                Mode           = $Mode
                ProjectSlug    = $ProjectSlug
                PromptFile     = $PromptFile
                Model          = $Model
                MaxTurns       = $MaxTurns
                TimeoutSec     = $TimeoutSec
                ExpectedExitIP = $ExpectedExitIP
                GuestProfileDir = $GuestProfileDir
                GuestWorkRoot   = $GuestWorkRoot
            }
            if ($ResumeSessionId) { $invokeParams['ResumeSessionId'] = $ResumeSessionId }
            if ($AllowBash)       { $invokeParams['AllowBash'] = $true }
            & (Join-Path $GuestWorkRoot 'bin\Guest-RunClaude.ps1') @invokeParams
        }

        $outerTimeout = $timeoutSec + 30
        $completedJob = Wait-Job -Job $psJob -Timeout $outerTimeout
        if (-not $completedJob) {
            Write-DaemonLog -Message "Job $jobId exceeded outer host timeout (${outerTimeout}s); killing Guest claude.exe." -Level 'ERROR'
            Stop-Job -Job $psJob -ErrorAction SilentlyContinue
            Remove-Job -Job $psJob -Force -ErrorAction SilentlyContinue
            Remove-PSSession -Session $session -ErrorAction SilentlyContinue
            $session = $null
            Stop-GuestClaudeOrphans -Credential $Credential
            $errMsg = "Job timed out after ${timeoutSec}s (host watchdog ${outerTimeout}s); terminated orphan claude.exe in Guest."
            Write-JobResult -JobId $jobId -State 'timeout' -Model $model -SessionId $null `
                -ResponseText '' -ChangedFiles @() -DurationMs $sw.ElapsedMilliseconds `
                -ErrorMessage $errMsg -RawCliMeta $null
            return $errMsg
        }

        $jobErrs = @()
        try {
            $null = Receive-Job -Job $psJob -ErrorAction SilentlyContinue -ErrorVariable jobErrs
        } finally {
            Remove-Job -Job $psJob -Force -ErrorAction SilentlyContinue
        }

        # Check if session is still open; reopen if needed to retrieve outputs/result
        if (-not $session -or $session.State -ne 'Opened') {
            Stop-GuestClaudeOrphans -Credential $Credential
            $session = Ensure-VMRunningAndSession -Credential $Credential
        }

        $jobCompletedDir = Join-Path $CompletedDir $jobId
        $hostOutputsDir  = Join-Path $jobCompletedDir 'outputs'
        if (-not (Test-Path -LiteralPath $hostOutputsDir)) {
            New-Item -ItemType Directory -Path $hostOutputsDir -Force | Out-Null
        }

        # Copy changed/new output files back from Guest
        $guestOutList = @(Invoke-Command -Session $session -ArgumentList $guestOutputs -ScriptBlock {
            param($od)
            if (-not (Test-Path -LiteralPath $od)) { return @() }
            $base = $od.TrimEnd('\') + '\'
            Get-ChildItem -LiteralPath $od -File -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
                $_.FullName.Substring($base.Length)
            }
        })

        foreach ($relOut in $guestOutList) {
            if (-not $relOut) { continue }
            $srcGuestFile = Join-Path $guestOutputs $relOut
            $dstHostFile  = Join-Path $hostOutputsDir $relOut
            $dstParent    = Split-Path -Parent $dstHostFile
            if (-not (Test-Path -LiteralPath $dstParent)) {
                New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
            }
            Copy-Item -LiteralPath $srcGuestFile -Destination $dstHostFile -FromSession $session -Force
        }

        # Retrieve Guest result.json
        $hasGuestResult = Invoke-Command -Session $session -ArgumentList $guestResult -ScriptBlock {
            param($p) Test-Path -LiteralPath $p -PathType Leaf
        }

        if ($hasGuestResult) {
            $tmpHostResult = Join-Path $jobCompletedDir 'result.guest.tmp.json'
            Copy-Item -LiteralPath $guestResult -Destination $tmpHostResult -FromSession $session -Force
            $parsed = Get-Content -LiteralPath $tmpHostResult -Raw -Encoding UTF8 | ConvertFrom-Json
            Remove-Item -LiteralPath $tmpHostResult -Force -ErrorAction SilentlyContinue

            if ($session -and $session.State -eq 'Opened') {
                try {
                    $freshInfo = Probe-GuestHealth -Credential $Credential -ExistingSession $session -SkipExitIpProbe
                    if ($freshInfo.probe_error) {
                        Write-DaemonLog -Message "Post-job quota probe failed for ${jobId}: $($freshInfo.probe_error)" -Level 'WARN'
                    } else {
                        $script:CachedGuestInfo = $freshInfo
                        $script:LastGuestUsageUtc = [DateTime]::UtcNow
                    }
                } catch {
                    Write-DaemonLog -Message "Post-job quota probe failed for ${jobId}: $($_.Exception.Message)" -Level 'WARN'
                }
            }

            $rState   = if ($parsed.state) { [string]$parsed.state } else { 'completed' }
            $rModel   = if ($parsed.model) { [string]$parsed.model } else { $model }
            $rSessId  = if ($parsed.session_id) { [string]$parsed.session_id } else { $null }
            $rResp    = if ($null -ne $parsed.response_text) { [string]$parsed.response_text } else { '' }
            $rChanged = if ($parsed.changed_files) { @($parsed.changed_files | ForEach-Object { [string]$_ }) } else { @($guestOutList | ForEach-Object { ([string]$_).Replace('\', '/') }) }
            $rDur     = if ($parsed.duration_ms) { [long]$parsed.duration_ms } else { $sw.ElapsedMilliseconds }
            $rErr     = if ($parsed.error) { [string]$parsed.error } else { $null }
            $rMeta    = $parsed.raw_cli_meta

            if ($rState -eq 'auth_required') {
                $script:AuthInvalidated = $true
                $script:AuthInvalidatedCredTicks = $script:LastKnownCredTicks
                $script:CachedGuestInfo.guest_claude_logged_in = $false
            } elseif ($rState -eq 'completed') {
                $script:AuthInvalidated = $false
                $script:CachedGuestInfo.guest_claude_logged_in = $true
            }

            Write-JobResult -JobId $jobId -State $rState -Model $rModel -SessionId $rSessId `
                -ResponseText $rResp -ChangedFiles $rChanged -DurationMs $rDur `
                -ErrorMessage $rErr -RawCliMeta $rMeta
            Write-DaemonLog -Message "Completed job $jobId (state=$rState, changed=$($rChanged.Count), duration_ms=$rDur)."
            return $rErr
        } else {
            $errDetail = if ($jobErrs.Count -gt 0) { ($jobErrs | ForEach-Object { $_.ToString() }) -join '; ' } else { 'Guest-RunClaude.ps1 did not produce result.json.' }
            Write-DaemonLog -Message "Job $jobId missing Guest result.json: $errDetail" -Level 'ERROR'
            Write-JobResult -JobId $jobId -State 'error' -Model $model -SessionId $null `
                -ResponseText '' -ChangedFiles @() -DurationMs $sw.ElapsedMilliseconds `
                -ErrorMessage $errDetail -RawCliMeta $null
            return $errDetail
        }
    } catch {
        $lastErr = $_.Exception.Message
        Write-DaemonLog -Message "Job $jobId failed with exception: $lastErr" -Level 'ERROR'
        if ($session -and $session.State -ne 'Opened') {
            Stop-GuestClaudeOrphans -Credential $Credential
        }
        $fallbackModel = if ($jobObj -and $jobObj.model) { [string]$jobObj.model } else { $DefaultModel }
        Write-JobResult -JobId $jobId -State 'error' -Model $fallbackModel -SessionId $null `
            -ResponseText '' -ChangedFiles @() -DurationMs $sw.ElapsedMilliseconds `
            -ErrorMessage $lastErr -RawCliMeta $null
        return $lastErr
    } finally {
        if ($session -and $guestRunDir) {
            try {
                if ($session.State -eq 'Opened') {
                    Invoke-Command -Session $session -ArgumentList $guestRunDir -ScriptBlock {
                        param($rd)
                        if (Test-Path -LiteralPath $rd) {
                            Remove-Item -LiteralPath $rd -Recurse -Force -ErrorAction SilentlyContinue
                        }
                    } | Out-Null
                }
            } catch {}
        }
        if ($session) {
            Remove-PSSession -Session $session -ErrorAction SilentlyContinue
        }
        if ($tempPromptPath -and (Test-Path -LiteralPath $tempPromptPath)) {
            Remove-Item -LiteralPath $tempPromptPath -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $runningPath) {
            Remove-Item -LiteralPath $runningPath -Force -ErrorAction SilentlyContinue
        }
    }
}

# Single-instance mutex
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, $MutexName, [ref]$createdNew)
if (-not $createdNew) {
    $mutex.Dispose()
    exit 0
}

try {
    Write-DaemonLog -Message "Host-VMBusDaemon starting (BridgeRoot=$BridgeRoot, GatePy=$GatePyPath, GuestProbeIntervalSec=$GuestProbeIntervalSec, GuestUsageIntervalSec=$GuestUsageIntervalSec)."
    Clear-StaleStatusTmpFiles
    Recover-OrphanedRunningJobs
    $cred = $null
    $lastError = $null
    try {
        $cred = Get-VMBusCredential
    } catch {
        $lastError = $_.Exception.Message
        Write-DaemonLog -Message "Credential load failed: $lastError" -Level 'ERROR'
    }

    Update-Heartbeat -DaemonState 'running' -LastError $lastError -Credential $cred -ForceGuestProbe
    $lastHeartbeat = [DateTime]::UtcNow
    $warnedAboutQuotaTrigger = $false

    while ($true) {
        if (-not $cred) {
            try {
                $cred = Get-VMBusCredential
                $lastError = $null
                Write-DaemonLog -Message 'Loaded VMBus credential.'
            } catch {
                $lastError = $_.Exception.Message
            }
        }

        $trigger = Get-ChildItem -LiteralPath $StateDir -Filter 'quota_refresh_request.json' -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -eq 'quota_refresh_request.json' } | Select-Object -First 1
        if ($trigger -and ($trigger.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            if (-not $warnedAboutQuotaTrigger) {
                Write-DaemonLog -Message 'Rejected reparse point at quota_refresh_request.json.' -Level 'WARN'
                $warnedAboutQuotaTrigger = $true
            }
        } else {
            $warnedAboutQuotaTrigger = $false
            if ($trigger -is [System.IO.FileInfo] -and $cred) {
                $triggerTicks = $trigger.LastWriteTimeUtc.Ticks
                $forceUsage = ([DateTime]::UtcNow - $script:LastManualUsageRefreshUtc).TotalSeconds -ge 5
                try {
                    Update-Heartbeat -DaemonState 'running' -LastError $lastError -Credential $cred -ForceUsageProbe:$forceUsage -RequireStatusWrite
                    $lastHeartbeat = [DateTime]::UtcNow
                    $current = Get-Item -LiteralPath $QuotaRefreshReqPath -Force -ErrorAction SilentlyContinue
                    if ($current -is [System.IO.FileInfo] -and
                        ($current.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0 -and
                        $current.LastWriteTimeUtc.Ticks -eq $triggerTicks) {
                        Remove-Item -LiteralPath $QuotaRefreshReqPath -Force -ErrorAction SilentlyContinue
                    }
                } catch {
                    # Keep the trigger pending if the heartbeat could not be written.
                }
                if ($forceUsage) { $script:LastManualUsageRefreshUtc = [DateTime]::UtcNow }
            }
        }

        $queued = @(Get-ChildItem -LiteralPath $QueuedDir -Filter '*.json' -File -ErrorAction SilentlyContinue | Sort-Object CreationTimeUtc)
        if ($queued.Count -gt 0 -and $cred) {
            foreach ($qf in $queued) {
                $jobErr = Invoke-QueuedJob -QueuedFile $qf -Credential $cred
                $lastError = $jobErr
                Update-Heartbeat -DaemonState 'running' -LastError $lastError -Credential $cred
                $lastHeartbeat = [DateTime]::UtcNow
            }
        }

        if (([DateTime]::UtcNow - $lastHeartbeat).TotalSeconds -ge $HeartbeatIntervalSec) {
            Update-Heartbeat -DaemonState 'running' -LastError $lastError -Credential $cred
            $lastHeartbeat = [DateTime]::UtcNow
        }

        if ($RunOnce) { break }
        Start-Sleep -Milliseconds $PollIntervalMs
    }
} finally {
    try {
        Update-Heartbeat -DaemonState 'stopped' -LastError $lastError -Credential $null
    } catch {}
    Write-DaemonLog -Message 'Host-VMBusDaemon exiting.'
    try { $mutex.ReleaseMutex() } catch {}
    $mutex.Dispose()
}
