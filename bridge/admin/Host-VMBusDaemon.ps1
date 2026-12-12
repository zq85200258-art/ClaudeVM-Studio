#Requires -Version 5.1
[CmdletBinding()]
param([switch]$RunOnce)

$ErrorActionPreference = 'Stop'
$system32 = [Environment]::SystemDirectory
$env:PSModulePath = Join-Path $system32 'WindowsPowerShell\v1.0\Modules'
$adminSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$servicingSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$devicePattern = '^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])$'

# Validate the helper's ownership before importing any code from its directory.
function Assert-LocalPath {
    param([string]$Path)
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path.Substring(2) -match '[:*?"<>|\p{Cc}]') {
        throw 'Expected an absolute local path.'
    }
    foreach ($part in ($Path.Substring(3) -split '[\\/]')) {
        if ($part -and ($part.EndsWith(' ') -or $part.EndsWith('.') -or
            ($part -split '\.', 2)[0].TrimEnd(' ') -match $devicePattern)) {
            throw 'Path contains an unsafe Windows name.'
        }
    }
}

function Assert-NoReparsePath {
    param([string]$Path)
    Assert-LocalPath $Path
    $current = [IO.Path]::GetFullPath($Path)
    while ($current) {
        try {
            $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Reparse point rejected: $current"
            }
        } catch [System.Management.Automation.ItemNotFoundException] {}
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Assert-TrustedPath {
    param(
        [string]$Path,
        [switch]$AncestorOnly,
        [switch]$AllowIngress,
        [string]$IngressParent,
        [System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null
    )
    Assert-NoReparsePath $Path
    $rights = [Security.AccessControl.FileSystemRights]
    $genericWrite = [uint32]0x10000000 -bor [uint32]0x40000000 -bor [uint32]0x02000000
    $replacement = [uint32]($rights::Delete -bor $rights::DeleteSubdirectoriesAndFiles -bor
        $rights::ChangePermissions -bor $rights::TakeOwnership) -bor $genericWrite
    $attributes = [uint32]($rights::WriteAttributes -bor $rights::WriteExtendedAttributes)
    $dataWrite = [uint32]($rights::WriteData -bor $rights::AppendData)
    $commonData = [IO.Path]::GetFullPath([Environment]::GetFolderPath('CommonApplicationData')).TrimEnd('\')
    $current = [IO.Path]::GetFullPath($Path)
    $leaf = -not $AncestorOnly
    $childProtected = $false
    while ($current) {
        $parent = [IO.Path]::GetDirectoryName($current)
        $cacheKey = if ($null -ne $VerifiedPaths) {
            '{0}|L={1}|AI={2}|IP={3}|CP={4}' -f $current.TrimEnd('\'), [int]$leaf, [int][bool]$AllowIngress, [string]$IngressParent, [int]$childProtected
        } else { '' }
        if ($null -ne $VerifiedPaths -and $VerifiedPaths.Contains($cacheKey)) { break }
        $acl = Get-Acl -LiteralPath $current
        $trusted = @($adminSid.Value, $systemSid.Value, $servicingSid)
        if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted) {
            throw "Untrusted path owner: $current"
        }
        $mask = $replacement
        if ($leaf -or $current.TrimEnd('\') -ine $commonData) { $mask = $mask -bor $attributes }
        if ($leaf -and -not $AllowIngress) { $mask = $mask -bor $dataWrite }
        $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
        $ingress = ''
        if (($leaf -and $AllowIngress) -or ($IngressParent -and $current -ieq $IngressParent)) {
            # Recognize only the installer's explicit child delegation paired with directory access.
            $delegates = @($rules | Where-Object {
                $_.AccessControlType -eq 'Allow' -and -not $_.IsInherited -and
                $_.InheritanceFlags -eq 'None' -and $_.PropagationFlags -eq 'None' -and
                $_.IdentityReference.Value -match '\AS-1-(?:5-21(?:-[0-9]+){4}|12-1(?:-[0-9]+){4})\z' -and
                $_.FileSystemRights -in @(
                    [Security.AccessControl.FileSystemRights]'ReadAndExecute, CreateFiles, Synchronize',
                    [Security.AccessControl.FileSystemRights]'ReadAndExecute, CreateFiles, CreateDirectories, Synchronize')
            })
            if ($delegates.Count -eq 1) { $ingress = $delegates[0].IdentityReference.Value }
        }
        foreach ($rule in $rules) {
            $sid = $rule.IdentityReference.Value
            if ($rule.AccessControlType -ne 'Allow' -or $sid -in $trusted) { continue }
            $inheritOnly = $rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly
            if ($inheritOnly -and -not $leaf -and ($sid -eq 'S-1-3-0' -or (-not $parent -and $childProtected))) { continue }
            $bits = [BitConverter]::ToUInt32([BitConverter]::GetBytes([int]$rule.FileSystemRights.value__), 0)
            if ($inheritOnly) {
                if ($sid -eq $ingress -and -not $rule.IsInherited -and $rule.PropagationFlags -eq 'InheritOnly' -and
                    $rule.InheritanceFlags -in @('ObjectInherit', 'ContainerInherit, ObjectInherit') -and
                    $bits -eq [uint32]($rights::Modify -bor $rights::Synchronize)) { continue }
                if ($bits -band ($replacement -bor $attributes -bor $dataWrite)) {
                    throw "Untrusted inheritable path write rights: $current"
                }
            } elseif ($bits -band $mask) {
                throw "Untrusted path write or replacement rights: $current"
            }
        }
        if ($null -ne $VerifiedPaths) { $null = $VerifiedPaths.Add($cacheKey) }
        if ($acl.AreAccessRulesProtected) { $childProtected = $true }
        $leaf = $false
        $current = $parent
    }
}

$startupVerifiedPaths = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
$ScriptBinDir = $PSScriptRoot
$helper = Join-Path $ScriptBinDir 'Install-Bridge.ps1'
Assert-TrustedPath $PSCommandPath -VerifiedPaths $startupVerifiedPaths
Assert-TrustedPath $helper -VerifiedPaths $startupVerifiedPaths
. $helper -RuntimeHelpersOnly
Set-BridgeProcessEnvironment
Initialize-FileBoundary

$ConfigPath = Join-Path $ScriptBinDir 'bridge.config.local.json'
$DefaultsPath = Join-Path $ScriptBinDir 'bridge.config.example.json'
$ValidatorPath = Join-Path $ScriptBinDir 'config_loader.py'
$GatePyPath = Join-Path $ScriptBinDir 'gate.py'
$GuestRunSrc = Join-Path $ScriptBinDir 'Guest-RunClaude.ps1'
$GuestHelperSrc = Join-Path $ScriptBinDir 'GuestJobHelper.dll'
foreach ($path in @($ConfigPath, $DefaultsPath, $ValidatorPath, $GatePyPath, $GuestRunSrc, $GuestHelperSrc)) {
    Assert-TrustedPath $path -VerifiedPaths $startupVerifiedPaths
}
$raw = Read-ConfigObject $ConfigPath
if ($raw.host.locked_dir -isnot [string] -or $raw.host.python_exe -isnot [string]) { throw 'Invalid pinned host settings.' }
$CredDir = $raw.host.locked_dir
if ($ScriptBinDir -ine (Join-Path $CredDir 'bin') -or $CredDir -ine (Get-CanonicalLocalPath $CredDir)) {
    throw 'The daemon must run from its pinned instance bin.'
}

function Get-PythonPath {
    param([System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null)
    Assert-PythonRuntime $raw.host.python_exe $CredDir -VerifiedPaths $VerifiedPaths
    return $raw.host.python_exe
}

$PythonExe = Get-PythonPath -VerifiedPaths $startupVerifiedPaths
$verified = Invoke-TrustedPython $PythonExe $ScriptBinDir @($ValidatorPath, $ConfigPath)
$config = $verified | ConvertFrom-Json
$BridgeRoot = $config.host.bridge_root
Assert-LocalPath $BridgeRoot
if ($BridgeRoot -ine (Get-CanonicalLocalPath $BridgeRoot)) { throw 'The data root must be absolute and canonical.' }
Assert-BridgeLayout $CredDir $null $BridgeRoot -VerifiedPaths $startupVerifiedPaths
$layout = Get-DataLayout $BridgeRoot
# Validate the protected roots without rejecting abandoned entries that maintenance must leave alone.
foreach ($name in @('Root', 'Jobs', 'Running', 'Completed', 'Logs', 'Temp')) {
    Assert-TrustedPath $layout[$name] -VerifiedPaths $startupVerifiedPaths
}
foreach ($name in @('State', 'Queued', 'Staged')) { Assert-TrustedPath $layout[$name] -AllowIngress -VerifiedPaths $startupVerifiedPaths }
Assert-TrustedPath $layout.Status -IngressParent $layout.State -VerifiedPaths $startupVerifiedPaths
Assert-ProtectedTree $layout.Logs -VerifiedPaths $startupVerifiedPaths
foreach ($name in @('Queued', 'Running', 'State')) { Assert-PlainTree $layout[$name] }
$startupVerifiedPaths = $null

$StateDir = $layout.State
$LogsDir = $layout.Logs
$QueuedDir = $layout.Queued
$RunningDir = $layout.Running
$StagedDirRoot = $layout.Staged
$CompletedDir = $layout.Completed
$StatusPath = $layout.Status
$StatusTempDir = $layout.Temp
$QuotaRefreshReqPath = Join-Path $StateDir 'quota_refresh_request.json'
$LogPath = Join-Path $LogsDir 'daemon.log'

$CredDpapiPath = Join-Path $CredDir 'vm-cred.dpapi'
$CredEntropyPath = Join-Path $CredDir 'entropy.bin'
$GatewayEnabled = $config.gateway.enabled
$GatewayStatus = $config.gateway.status_file
$GatewayPaused = $config.gateway.paused_file
$GatewayTask = if ($GatewayEnabled) { Split-ExactTask $config.gateway.task_name } else { @{} }
$ExpectedExitIP = $config.gateway.expected_exit_ip
$ExpectedCountry = $config.gateway.expected_country
$TraceUrl = $config.gateway.trace_url
$RequireRouteProof = [bool]($ExpectedExitIP -or $TraceUrl -or ($GatewayEnabled -and $ExpectedCountry))
$GatewayProbePorts = $config.gateway.probe_ports

$VmId = [guid]$config.vm.id
$VmName = $config.vm.name
$GuestUser = "$($config.vm.guest_computer_name)\$($config.vm.guest_username)"
$GuestProfileDir = $config.vm.guest_profile_dir
$GuestControlRoot = $config.vm.guest_control_root
$GuestWorkspaceRoot = $config.vm.guest_workspace_root
$GuestEnrollment = $config.guest_installation
$GuestRunner = if ($GuestEnrollment.runner_script) { $GuestEnrollment.runner_script } else { 'Guest-RunClaude.ps1' }
$StreamCache = if ($GuestEnrollment.stream_cache) { $GuestEnrollment.stream_cache } else { 'cli-rate-limits.json' }
$StatuslineCache = if ($GuestEnrollment.statusline_cache) { $GuestEnrollment.statusline_cache } else { 'statusline-rate-limits.json' }
$CacheMutex = if ($GuestEnrollment.cache_mutex) { $GuestEnrollment.cache_mutex } else { 'ClaudeVMBridgeStreamQuota' }
$DefaultEffort = $config.policy.default_effort
$EffortLevels = @('auto', 'low', 'medium', 'high', 'xhigh', 'max')
$GuestHelperBytes = [Convert]::ToBase64String([BridgeFileBoundary]::Read($GuestHelperSrc, 1048576).Bytes)
$DefaultModel = $config.policy.default_model
$taskKey = Split-ExactTask $config.host.daemon_task_name
$PollIntervalMs = 1500
$HeartbeatIntervalSec = 15
$GuestProbeIntervalSec = [int]$config.guest_sampling.health_interval_sec
$GuestUsageIntervalSec = [int]$config.guest_sampling.usage_interval_sec
$MaxPayloadBytes = 4MB
$MaxOutputBytes = 16MB
$JobIdPattern = '\A[A-Za-z0-9](?:[A-Za-z0-9._-]{0,79}[A-Za-z0-9_-])?\z'
$ProducedJobIdPattern = '\Ajob-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\z'
$Utf8NoBom = [Text.UTF8Encoding]::new($false, $true)

function Test-QueueId {
    param([string]$Id)
    return $Id -cmatch $JobIdPattern -and ($Id -split '\.', 2)[0] -notmatch $devicePattern
}

function Get-VMBusCredential {
    return Read-MachineCredential -VmId $VmId -GuestUser $GuestUser -BlobPath $CredDpapiPath -SaltPath $CredEntropyPath
}

function Write-DaemonLog {
    param(
        [string]$Message,
        [ValidateSet('INFO', 'WARN', 'ERROR')][string]$Level = 'INFO'
    )
    try {
        Assert-NoReparsePath $LogPath
        if (Test-Path -LiteralPath $LogPath) {
            $fi = Get-Item -LiteralPath $LogPath -ErrorAction SilentlyContinue
            if ($fi -and $fi.Length -gt 5242880) {
                $rot = "$LogPath.1"
                Assert-NoReparsePath $rot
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
    Assert-TrustedPath $StatusTempDir
    $parent = [IO.Path]::GetDirectoryName($Path)
    Assert-NoReparsePath $parent
    if (-not [IO.Directory]::Exists($parent)) { $null = [IO.Directory]::CreateDirectory($parent) }
    $tmpName = '{0}.{1}.tmp' -f ([IO.Path]::GetFileName($Path)), ([guid]::NewGuid().ToString('N'))
    $tmp = Join-Path $StatusTempDir $tmpName
    Assert-NoReparsePath $tmp
    $bytes = $Utf8NoBom.GetBytes(($Object | ConvertTo-Json -Depth $Depth))
    $owned = $false
    try {
        $stream = [IO.FileStream]::new($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None,
            4096, [IO.FileOptions]::None)
        $owned = $true
        try {
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        if ([IO.Path]::GetFileName($Path) -cin @('status.json', 'result.json')) {
            Set-BridgeLockedAcl $tmp -ReadAccount $usersSid
        }

        for ($attempt = 0; $attempt -lt 5; $attempt++) {
            try {
                Assert-NoReparsePath $Path
                Assert-NoReparsePath $tmp
                if ([IO.File]::Exists($Path)) {
                    [System.IO.File]::Replace($tmp, $Path, [NullString]::Value)
                } else {
                    [IO.File]::Move($tmp, $Path)
                }
                break
            } catch [IO.IOException], [UnauthorizedAccessException] {
                if ($attempt -eq 4) { throw }
                Start-Sleep -Milliseconds (20 + 10 * $attempt)
            }
        }
    } finally {
        if ($owned) {
            try {
                Assert-NoReparsePath $tmp
                [IO.File]::Delete($tmp)
            } catch {}
        }
    }
}

function Clear-StaleAtomicTemps {
    param([DateTime]$Now)
    try {
        Assert-TrustedPath $StatusTempDir
        $removed = 0
        foreach ($entry in Get-ChildItem -LiteralPath $StatusTempDir -Force -File) {
            if ($entry.Name -cnotmatch '\A(?:status|result|job)\.json\.[0-9a-f]{32}\.tmp\z' -or
                ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                $entry.LastWriteTimeUtc -gt $Now.AddHours(-1)) { continue }
            try {
                Assert-TrustedPath $entry.FullName
                $current = Get-Item -LiteralPath $entry.FullName -Force
                if ($current.PSIsContainer -or $current.LastWriteTimeUtc -gt $Now.AddHours(-1)) { continue }
                # A writer owns its newly minted temp; an open exclusive temp also prevents deletion.
                [IO.File]::Delete($entry.FullName)
                $removed++
            } catch {}
        }
        foreach ($entry in Get-ChildItem -LiteralPath $StatusTempDir -Force -Directory -Filter 'job-*') {
            if ($entry.Name -cnotmatch $ProducedJobIdPattern -or
                ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                $entry.LastWriteTimeUtc -gt $Now.AddHours(-1)) { continue }
            try { Remove-ProtectedCapture $entry.FullName }
            catch { Write-DaemonLog -Message 'Stale capture cleanup was unavailable.' -Level 'WARN' }
        }
        if ($removed) { Write-DaemonLog -Message "Removed $removed stale daemon JSON temporary file(s)." }
    } catch {
        Write-DaemonLog -Message 'Daemon JSON temporary cleanup was unavailable.' -Level 'WARN'
    }
}

function Get-ActiveClientLock {
    $lockPath = Join-Path $StateDir 'client.lock'
    try {
        Assert-TrustedPath $StateDir -AllowIngress
        try { $item = Get-Item -LiteralPath $lockPath -Force }
        catch [System.Management.Automation.ItemNotFoundException] { return @{ Certain = $true; Id = '' } }
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return @{ Certain = $false } }
        $text = $Utf8NoBom.GetString([BridgeFileBoundary]::Read($lockPath, 4096).Bytes)
        if (-not $text.TrimStart().StartsWith('{')) { return @{ Certain = $false } }
        $record = $text | ConvertFrom-Json
        $ownerPid = $record.pid
        if (($ownerPid -isnot [int] -and $ownerPid -isnot [long]) -or $ownerPid -lt 1 -or
            $ownerPid -gt [int]::MaxValue) { return @{ Certain = $false } }
        try { $process = [Diagnostics.Process]::GetProcessById([int]$ownerPid) }
        catch [ArgumentException] { return @{ Certain = $true; Id = '' } }
        try {
            if ($process.HasExited) { return @{ Certain = $true; Id = '' } }
            if ($record.PSObject.Properties['process_creation_time_100ns']) {
                $created = $record.process_creation_time_100ns
                if (($created -isnot [int] -and $created -isnot [long]) -or $created -le 0 -or
                    $record.ownership_token -isnot [string] -or $record.ownership_token -cnotmatch '\A[0-9a-f]{32}\z') {
                    return @{ Certain = $false }
                }
                if ($process.StartTime.ToFileTimeUtc() -ne $created) { return @{ Certain = $true; Id = '' } }
            }
            if ($record.job_id -is [string] -and $record.job_id -cmatch $ProducedJobIdPattern) {
                return @{ Certain = $true; Id = $record.job_id }
            }
        } finally { $process.Dispose() }
    } catch {
        # An inaccessible, changing or incomplete lock cannot prove inactivity.
    }
    return @{ Certain = $false }
}

function Test-InactiveCompletedJob {
    param([string]$Id)
    try {
        foreach ($directory in @($QueuedDir, $RunningDir)) {
            Assert-NoReparsePath $directory
            if (-not [IO.Directory]::Exists($directory)) { return $false }
            try {
                $null = Get-Item -LiteralPath (Join-Path $directory "$Id.json") -Force
                return $false
            } catch [System.Management.Automation.ItemNotFoundException] {}
        }
        $lock = Get-ActiveClientLock
        return $lock.Certain -and $lock.Id -cne $Id
    } catch { return $false }
}

function Get-ProtectedCompletedTree {
    param([string]$Root)
    Assert-TrustedPath $CompletedDir
    Assert-TrustedPath $Root
    $items = [Collections.Generic.List[IO.FileSystemInfo]]::new()
    $items.Add((Get-Item -LiteralPath $Root -Force))
    for ($index = 0; $index -lt $items.Count; $index++) {
        $item = $items[$index]
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unsafe completed job entry.' }
        Assert-TrustedPath $item.FullName
        if ($item -is [IO.DirectoryInfo]) {
            foreach ($child in Get-ChildItem -LiteralPath $item.FullName -Force) { $items.Add($child) }
        }
    }
    return $items.ToArray()
}

function Clear-CompletedJobs {
    param([DateTime]$Now)
    try {
        Assert-TrustedPath $CompletedDir
        $totalBytes = [long]0
        $skipped = $removed = 0
        $jobs = @(foreach ($entry in Get-ChildItem -LiteralPath $CompletedDir -Force) {
            if (-not $entry.PSIsContainer -or $entry.Name -cnotmatch $ProducedJobIdPattern -or
                ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                $skipped++
                continue
            }
            try {
                $tree = @(Get-ProtectedCompletedTree $entry.FullName)
                $resultPath = Join-Path $entry.FullName 'result.json'
                $result = $tree | Where-Object { $_.FullName -ceq $resultPath -and $_ -is [IO.FileInfo] }
                if (-not $result) { $skipped++; continue }
                # The atomic writer's result file is the terminal publication marker.
                $bytes = [long]0
                foreach ($file in $tree) {
                    if ($file -is [IO.FileInfo]) { $bytes += $file.Length }
                }
                $totalBytes += $bytes
                @{ Id = $entry.Name; Path = $entry.FullName; Result = $resultPath
                   Published = $result.LastWriteTimeUtc; Bytes = $bytes }
            } catch { $skipped++ }
        })
        $count = $jobs.Count
        $byteLimit = [long]$config.retention.max_completed_total_mb * 1MB
        foreach ($job in $jobs | Sort-Object -Property { $_.Published }, { $_.Id }) {
            $age = $Now - $job.Published
            if ($age.TotalMinutes -lt 10 -or
                ($age.TotalDays -le $config.retention.max_completed_age_days -and
                    $count -le $config.retention.max_completed_jobs -and $totalBytes -le $byteLimit)) { continue }
            if (-not (Test-InactiveCompletedJob $job.Id)) { continue }
            try {
                $tree = @(Get-ProtectedCompletedTree $job.Path)
                $result = $tree | Where-Object { $_.FullName -ceq $job.Result -and $_ -is [IO.FileInfo] }
                if (-not $result -or $result.LastWriteTimeUtc -ne $job.Published -or
                    -not (Test-InactiveCompletedJob $job.Id)) { continue }
                for ($index = $tree.Count - 1; $index -gt 0; $index--) {
                    $item = $tree[$index]
                    if ($item.FullName -ceq $job.Result) { continue }
                    Assert-NoReparsePath $item.FullName
                    if ($item -is [IO.DirectoryInfo]) { [IO.Directory]::Delete($item.FullName, $false) }
                    else { [IO.File]::Delete($item.FullName) }
                }
                Assert-NoReparsePath $job.Result
                [IO.File]::Delete($job.Result)
                [IO.Directory]::Delete($job.Path, $false)
                $removed++
                $count--
                $totalBytes -= $job.Bytes
            } catch { $skipped++ }
        }
        if ($removed -or $skipped -or $count -gt $config.retention.max_completed_jobs -or $totalBytes -gt $byteLimit) {
            Write-DaemonLog -Message "Completed retention removed $removed, retained $count ($totalBytes bytes), and skipped $skipped legacy, unsafe or incomplete entries."
        }
    } catch {
        Write-DaemonLog -Message 'Completed job cleanup was unavailable.' -Level 'WARN'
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
    if (-not $GatewayStatus -or -not (Test-Path -LiteralPath $GatewayStatus -PathType Leaf)) {
        return $null
    }
    try {
        Assert-TrustedPath $GatewayStatus
        return Read-ConfigObject $GatewayStatus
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

function Get-GatewayProbeKey {
    param($Probe)
    $hostName = ([string]$Probe.host).Trim().Trim([char[]]'[]')
    $address = $null
    if ($hostName -ieq 'localhost') { $hostName = '127.0.0.1' }
    if ([Net.IPAddress]::TryParse($hostName, [ref]$address)) { $hostName = $address.ToString() }
    return ('{0}|{1}' -f $hostName.ToLowerInvariant(), $Probe.port)
}

function Get-GatewayRouteStatus {
    param($StatusObject)
    if (-not $StatusObject) { return }
    if (-not $StatusObject.PSObject.Properties['Routes'] -and -not $StatusObject.PSObject.Properties['Route']) {
        if ($StatusObject.State -eq 'Online' -and (Test-GatewayStatusFresh $StatusObject) -and
            (New-VerifiedRoute ([string]$StatusObject.ExitIP) ([string]$StatusObject.Country) ([string]$StatusObject.Time))) {
            return $StatusObject
        }
        return
    }
    $records = if ($StatusObject.PSObject.Properties['Routes']) { @($StatusObject.Routes) } else { @($StatusObject) }
    $expected = @($GatewayProbePorts | ForEach-Object { Get-GatewayProbeKey $_ } | Sort-Object)
    if ($expected.Count -eq 0) { return }
    $matched = @(
        foreach ($record in $records) {
            if (-not $record.Route) { continue }
            $binding = $record.Route
            if ($binding.VmId) {
                $boundGuid = [Guid]::Empty
                if (-not [Guid]::TryParse(([string]$binding.VmId).Trim(), [ref]$boundGuid) -or $boundGuid -ne $VmId) { continue }
            }
            $observed = @($binding.ProbePorts | ForEach-Object { Get-GatewayProbeKey $_ } | Sort-Object)
            if (($observed -join ';') -ceq ($expected -join ';')) { $record }
        }
    )
    if ($matched.Count -eq 1) { return $matched[0] }
}

function New-VerifiedRoute {
    param([string]$Address, [string]$Country, [string]$Stamp)
    $parsedAddress = $null
    $pinned = $null
    if (-not [Net.IPAddress]::TryParse($Address, [ref]$parsedAddress)) { return }
    if ($ExpectedExitIP -and (-not [Net.IPAddress]::TryParse($ExpectedExitIP, [ref]$pinned) -or
        -not $parsedAddress.Equals($pinned))) { return }
    $countryCode = $Country.ToUpperInvariant()
    if ($ExpectedCountry -and $countryCode -cne $ExpectedCountry) { return }
    if ($countryCode -cnotmatch '\A[A-Z]{2}\z') { $countryCode = '' }
    return @{ ip = $parsedAddress.ToString(); country = $countryCode; time = $Stamp }
}

$script:RouteReady = $false
$script:RouteGeneration = ''
$script:RouteTelemetrySeen = $false
$script:RouteTraceAttempted = $false
$script:RouteTraceProof = $null

function Read-RouteEvent {
    param($Ports, [bool]$GuestRunning)
    $status = Get-GatewayStatusObject
    $route = Get-GatewayRouteStatus $status
    $fresh = Test-GatewayStatusFresh $route
    $availability = if ($fresh) { $route } elseif (
        $status -and -not $status.PSObject.Properties['Routes'] -and
        -not $status.PSObject.Properties['Route'] -and (Test-GatewayStatusFresh $status)
    ) { $status } else { $null }
    $generation = if ($route -and ($route.Generation -is [ValueType] -or $route.Generation -is [string])) {
        [string]$route.Generation
    } else { '' }
    $available = -not $GatewayEnabled -or (
        (-not $GatewayPaused -or -not (Test-Path -LiteralPath $GatewayPaused -PathType Leaf)) -and
        $Ports.Values -notcontains $false -and
        ($Ports.Count -gt 0 -or $availability.State -eq 'Online') -and
        (-not $availability -or $availability.State -eq 'Online')
    )
    $ready = $available -and $GuestRunning
    if (-not $ready -or -not $script:RouteReady -or ($generation -and $generation -cne $script:RouteGeneration)) {
        $script:RouteTraceAttempted = $false
        $script:RouteTraceProof = $null
        $script:RouteTelemetrySeen = $false
    }
    $script:RouteReady = $ready
    if ($generation -or -not $ready) { $script:RouteGeneration = $generation }
    return @{ Available = $available; Ready = $ready; Fresh = $fresh; Record = $route }
}

function Invoke-GuestRouteTrace {
    param($Session)
    return Invoke-DirectCommand -Session $Session -TimeoutMs 8000 -ArgumentList @($TraceUrl) -ScriptBlock {
        param([string]$Url)
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
        $request = [Net.HttpWebRequest]::Create($Url)
        $request.Proxy = $null
        $request.AllowAutoRedirect = $false
        $request.Timeout = 5000
        $request.ReadWriteTimeout = 3000
        $response = $request.GetResponse()
        try {
            if ([int]$response.StatusCode -ne 200) { return }
            $stream = $response.GetResponseStream()
            try {
                $buffer = [byte[]]::new(4097)
                $length = 0
                while ($length -lt $buffer.Length) {
                    $read = $stream.Read($buffer, $length, $buffer.Length - $length)
                    if ($read -eq 0) { break }
                    $length += $read
                }
                if ($length -ge $buffer.Length) { return }
                $ip = ''; $country = ''
                foreach ($line in ([Text.Encoding]::ASCII.GetString($buffer, 0, $length) -split '\r?\n')) {
                    if ($line -cmatch '\Aip=([0-9a-fA-F:.]+)\z') { $ip = $Matches[1] }
                    if ($line -cmatch '\Aloc=([a-zA-Z]{2})\z') { $country = $Matches[1] }
                }
                return @{ IP = $ip; Country = $country }
            } finally { $stream.Dispose() }
        } finally { $response.Dispose() }
    }
}

function Get-VerifiedRoute {
    param($Observation, [pscredential]$Credential, $ExistingSession = $null)
    if (-not $Observation.Ready) { return }
    $record = $Observation.Record
    if ($Observation.Fresh) {
        $script:RouteTelemetrySeen = $true
        $script:RouteTraceProof = $null
        return New-VerifiedRoute ([string]$record.ExitIP) ([string]$record.Country) ([string]$record.Time)
    }
    if ($script:RouteTelemetrySeen) { return }
    if ($TraceUrl -and -not $script:RouteTraceAttempted -and ($Credential -or $ExistingSession)) {
        $script:RouteTraceAttempted = $true
        $session = $ExistingSession
        try {
            if (-not $session) { $session = Open-DirectSession -VmId $VmId -Credential $Credential -TimeoutMs 5000 }
            $sample = Invoke-GuestRouteTrace $session
            if ($sample) {
                $script:RouteTraceProof = New-VerifiedRoute $sample.IP $sample.Country ([DateTimeOffset]::UtcNow.ToString('o'))
            }
        } catch {
            Write-DaemonLog -Message 'The guest route trace failed.' -Level 'WARN'
        } finally {
            if (-not $ExistingSession -and $session) { Close-DirectSession $session }
        }
    }
    if ($script:RouteReady -and $script:RouteTraceProof) {
        return New-VerifiedRoute $script:RouteTraceProof.ip $script:RouteTraceProof.country ([DateTimeOffset]::UtcNow.ToString('o'))
    }
}

function Ensure-GatewayHealthy {
    param([scriptblock]$OnWaitTick = $null)
    if (-not $GatewayEnabled) { return }
    $task = Get-ScheduledTask @GatewayTask -ErrorAction SilentlyContinue
    if (-not $task) { throw 'The configured gateway scheduled task was not found.' }
    $deadline = [DateTime]::UtcNow.AddSeconds(35)
    $startAttempted = $false
    $waitSw = [Diagnostics.Stopwatch]::StartNew()
    $nextTickSec = 10.0
    do {
        if ($GatewayPaused -and (Test-Path -LiteralPath $GatewayPaused -PathType Leaf)) {
            throw 'The configured gateway is manually paused.'
        }
        $routeEvent = Read-RouteEvent (Get-GatewayPortStates) ((Get-BridgeVM).State -eq 'Running')
        if ($routeEvent.Available) { return }
        if (-not $startAttempted -and $task.State -ne 'Running') {
            $startAttempted = $true
            Start-ScheduledTask @GatewayTask -ErrorAction SilentlyContinue
        }
        if ($null -ne $OnWaitTick -and $waitSw.Elapsed.TotalSeconds -ge $nextTickSec) {
            $nextTickSec = $waitSw.Elapsed.TotalSeconds + 10.0
            try { & $OnWaitTick } catch {}
        }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'The configured gateway route is unavailable.'
}

function Get-BridgeVM {
    Import-SystemHyperVModule
    return Resolve-BridgeVM ($VmId.ToString()) $VmName
}

function Ensure-VMRunningAndSession {
    param([pscredential]$Credential, [scriptblock]$OnWaitTick = $null)
    return Start-DeploymentSession -VM (Get-BridgeVM) -Credential $Credential -CanStart -OnWaitTick $OnWaitTick
}

function New-ProtectedCapture {
    $id = 'job-{0}-{1}' -f [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss'), [guid]::NewGuid().ToString('N').Substring(0, 8)
    $path = Join-Path $StatusTempDir $id
    $null = [IO.Directory]::CreateDirectory($path)
    Assert-TrustedPath $path
    return $path
}

function Remove-ProtectedCapture {
    param([string]$Path)
    if ([IO.Path]::GetFileName($Path) -cnotmatch $ProducedJobIdPattern -or
        [IO.Path]::GetDirectoryName($Path) -ine $StatusTempDir) { throw 'Invalid capture path.' }
    Assert-ProtectedTree $Path
    [IO.Directory]::Delete($Path, $true)
}

function Get-VerifiedJob {
    param([string]$RunningJobPath, [string]$JobId, [string]$Capture)
    Assert-NoReparsePath $RunningJobPath
    $record = [BridgeFileBoundary]::Claim($RunningJobPath, 12MB)
    $job = $Utf8NoBom.GetString($record.Bytes) | ConvertFrom-Json
    if ($job -isnot [pscustomobject] -or $job.job_id -cne $JobId -or
        $job.prompt -isnot [string] -or -not $job.prompt -or
        $job.project_slug -isnot [string] -or
        $job.project_slug -cnotmatch '\A[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?\z' -or
        ($job.project_slug -split '\.', 2)[0] -match $devicePattern -or $job.project_slug.Contains('..')) {
        throw 'Invalid job descriptor.'
    }
    if (($job.mode -and $job.mode -cnotin @('ask', 'code')) -or
        ($job.model -and $job.model -cnotin @('opus', 'sonnet')) -or
        ($null -ne $job.allow_bash -and $job.allow_bash -isnot [bool])) { throw 'Invalid job parameters.' }
    if ($job.PSObject.Properties['effort']) {
        if ($job.effort -isnot [string] -or $job.effort -cnotin $EffortLevels) { throw 'Invalid job thinking effort.' }
    } else {
        $job | Add-Member -NotePropertyName effort -NotePropertyValue $DefaultEffort
    }
    foreach ($bound in @(@{ Name = 'max_turns'; Min = 1; Max = 50 }, @{ Name = 'timeout_sec'; Min = 30; Max = 1800 })) {
        $value = $job.($bound.Name)
        if ($null -ne $value -and (($value -isnot [int] -and $value -isnot [long]) -or
            $value -lt $bound.Min -or $value -gt $bound.Max)) { throw 'Invalid job bounds.' }
    }
    if ($null -ne $job.staged_files -and $job.staged_files -isnot [array]) { throw 'Expected staged file array.' }
    $stagedRoot = Join-Path $StagedDirRoot $JobId
    if ($job.staged_dir -or @($job.staged_files | Where-Object { $null -ne $_ }).Count) {
        if ($job.staged_dir -isnot [string] -or $job.staged_dir -ine $stagedRoot) {
            throw 'The staged directory must match the claimed job identifier.'
        }
        Assert-NoReparsePath $stagedRoot
    }
    $capturedFiles = Join-Path $Capture 'payload'
    $null = [IO.Directory]::CreateDirectory($capturedFiles)
    $remaining = $MaxPayloadBytes - $Utf8NoBom.GetByteCount($job.prompt)
    if ($remaining -lt 0) { throw 'Job payload exceeds the byte limit.' }
    foreach ($relative in $job.staged_files) {
        if ($relative -isnot [string]) { throw 'Expected a relative staged file name.' }
        $source = Resolve-TransferPath $stagedRoot $relative
        $destination = Resolve-TransferPath $capturedFiles $relative
        $sample = [BridgeFileBoundary]::ReadStaged($StagedDirRoot, $source, $remaining)
        $remaining -= $sample.Bytes.Length
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination))
        $stream = [IO.File]::Open($destination, 'CreateNew', 'Write', 'None')
        try { $stream.Write($sample.Bytes, 0, $sample.Bytes.Length) } finally { $stream.Dispose() }
    }
    $job | Add-Member -NotePropertyName staged_dir -NotePropertyValue $capturedFiles -Force
    $capturedJob = Join-Path $Capture 'job.json'
    Write-AtomicJson -Path $capturedJob -Object $job
    Assert-TrustedPath $GatePyPath
    $null = Invoke-TrustedPython $PythonExe $ScriptBinDir @($GatePyPath, '--installed-config', $ConfigPath, '--check-job', $capturedJob)
    return $job
}

function Send-GuestFile {
    param($Session, [string]$Path, [byte[]]$Bytes, [scriptblock]$OnWaitTick = $null)
    Invoke-DirectCommand -Session $Session -TimeoutMs 15000 -OnWaitTick $OnWaitTick -ArgumentList @($Path, [Convert]::ToBase64String($Bytes)) -ScriptBlock {
        param([string]$Destination, [string]$Content)
        function Assert-TransferChain {
            param([string]$Path)
            while ($Path) {
                try {
                    $node = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
                    if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Guest transfer reparse point.' }
                } catch [System.Management.Automation.ItemNotFoundException] {}
                $Path = [IO.Path]::GetDirectoryName($Path)
            }
        }
        Assert-TransferChain $Destination
        $parent = [IO.Path]::GetDirectoryName($Destination)
        $null = [IO.Directory]::CreateDirectory($parent)
        Assert-TransferChain $Destination
        $tmp = Join-Path $parent ([guid]::NewGuid().ToString('N') + '.tmp')
        $bytes = [Convert]::FromBase64String($Content)
        $stream = [IO.File]::Open($tmp, 'CreateNew', 'Write', 'None')
        try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
        try {
            if ([IO.File]::Exists($Destination)) { [IO.File]::Replace($tmp, $Destination, [NullString]::Value) }
            else { [IO.File]::Move($tmp, $Destination) }
        } finally { [IO.File]::Delete($tmp) }
    } | Out-Null
}

function Sync-GuestRunScript {
    param([System.Management.Automation.Runspaces.PSSession]$Session, [scriptblock]$OnWaitTick = $null)
    Assert-TrustedPath $GuestRunSrc
    $source = [BridgeFileBoundary]::Read($GuestRunSrc, 1048576)
    Send-GuestFile -Session $Session -Path (Join-Path $GuestControlRoot ('bin\' + $GuestRunner)) -Bytes $source.Bytes -OnWaitTick $OnWaitTick
}

function Stop-GuestClaudeOrphans {
    param([pscredential]$Credential, [string]$GuestRunDir = '')
    if (-not $GuestRunDir) { return }
    $session = $null
    try {
        $vm = Get-BridgeVM
        if ($vm.State -ne 'Running') { return }
        $session = Open-DirectSession -VmId $vm.Id -Credential $Credential
        Invoke-DirectCommand -Session $session -ArgumentList @($GuestRunDir) -ScriptBlock {
            param([string]$RunDir)
            $ErrorActionPreference = 'Stop'
            if (-not $RunDir) { return }
            $pidMetaPath = Join-Path $RunDir 'claude-runner.pid.json'
            $current = $pidMetaPath
            while ($current) {
                try {
                    $node = Get-Item -LiteralPath $current -Force -ErrorAction Stop
                    if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
                } catch [System.Management.Automation.ItemNotFoundException] {}
                $current = [IO.Path]::GetDirectoryName($current)
            }
            if (-not [IO.File]::Exists($pidMetaPath)) { return }
            $metaInfo = Get-Item -LiteralPath $pidMetaPath -Force -ErrorAction SilentlyContinue
            if (-not $metaInfo -or $metaInfo.PSIsContainer -or $metaInfo.Length -le 0 -or $metaInfo.Length -gt 4096) { return }
            $meta = [IO.File]::ReadAllText($pidMetaPath, [Text.UTF8Encoding]::new($false)) | ConvertFrom-Json
            if ($null -eq $meta -or $null -eq $meta.PSObject.Properties['pid'] -or $null -eq $meta.PSObject.Properties['start_ticks']) { return }
            $targetPid = [int]0
            $expectedTicks = [long]0
            if (-not [int]::TryParse([string]$meta.pid, [ref]$targetPid) -or $targetPid -le 0 -or $targetPid -eq $PID) { return }
            if (-not [long]::TryParse([string]$meta.start_ticks, [ref]$expectedTicks) -or $expectedTicks -le 0) { return }
            $p = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
            if (-not $p) { return }
            try {
                try { $null = $p.Handle } catch { return }
                if ($p.ProcessName -ine 'claude') { return }
                if ([long]$p.StartTime.ToUniversalTime().Ticks -ne $expectedTicks) { return }
                foreach ($c in @(Get-CimInstance -ClassName Win32_Process -Filter "ParentProcessId = $targetPid" -ErrorAction SilentlyContinue)) {
                    if ($null -eq $c) { continue }
                    $cPid = [int]$c.ProcessId
                    if ($cPid -le 0 -or $cPid -eq $PID -or $cPid -eq $targetPid) { continue }
                    $cWmiStart = [DateTime]::MinValue
                    try {
                        if (-not $c.CreationDate) { continue }
                        $cWmiStart = if ($c.CreationDate -is [DateTime]) {
                            $c.CreationDate.ToUniversalTime()
                        } else {
                            [Management.ManagementDateTimeConverter]::ToDateTime([string]$c.CreationDate).ToUniversalTime()
                        }
                    } catch { continue }
                    $cp = Get-Process -Id $cPid -ErrorAction SilentlyContinue
                    if (-not $cp) { continue }
                    try {
                        $null = $cp.Handle
                        $cpStartUtc = $cp.StartTime.ToUniversalTime()
                        if ([Math]::Abs(($cpStartUtc - $cWmiStart).TotalMilliseconds) -gt 5) { continue }
                        if ([long]$cpStartUtc.Ticks -lt $expectedTicks) { continue }
                        $recheck = @(Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $cPid" -ErrorAction SilentlyContinue)
                        if ($recheck.Count -ne 1 -or [int]$recheck[0].ParentProcessId -ne $targetPid) { continue }
                        if (-not $cp.HasExited) {
                            try { $cp.Kill() } catch {}
                        }
                    } catch {} finally {
                        try { $cp.Dispose() } catch {}
                    }
                }
                if (-not $p.HasExited) {
                    try { $p.Kill() } catch {}
                }
            } finally {
                try { $p.Dispose() } catch {}
            }
        } | Out-Null
    } catch {
        Write-DaemonLog -Message 'Guest process cleanup was unavailable.' -Level 'WARN'
    } finally {
        if ($session) { Close-DirectSession $session }
    }
}

function Get-GuestTransfer {
    param($Session, [string]$RunDir, [scriptblock]$OnWaitTick = $null)
    return Invoke-DirectCommand -Session $Session -TimeoutMs 30000 -OnWaitTick $OnWaitTick -ArgumentList @($RunDir, $GuestHelperBytes, $MaxOutputBytes) -ScriptBlock {
        param([string]$Root, [string]$Helper, [int]$Limit)
        if (-not ('BridgeFileBoundary' -as [type])) {
            $null = [Reflection.Assembly]::Load([Convert]::FromBase64String($Helper))
        }
        function Assert-ExportChain {
            param([string]$Path)
            while ($Path) {
                $node = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
                if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Guest output reparse point.' }
                $Path = [IO.Path]::GetDirectoryName($Path)
            }
        }

        $resultPath = Join-Path $Root 'result.json'
        Assert-ExportChain $resultPath
        $result = [BridgeFileBoundary]::Read($resultPath, 4MB)
        [pscustomobject]@{ Kind = 'result'; Relative = ''; Content = [Convert]::ToBase64String($result.Bytes) }
        $outputRoot = Join-Path $Root 'outputs'
        Assert-ExportChain $outputRoot
        $pending = [Collections.Generic.Stack[string]]::new()
        $pending.Push($outputRoot)
        $count = 0
        while ($pending.Count) {
            $directory = $pending.Pop()
            Assert-ExportChain $directory
            foreach ($node in Get-ChildItem -LiteralPath $directory -Force) {
                if (++$count -gt 4096) { throw 'Guest output entry limit exceeded.' }
                if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Guest output reparse point.' }
                if ($node.PSIsContainer) {
                    $pending.Push($node.FullName)
                    continue
                }
                Assert-ExportChain $node.FullName
                $sample = [BridgeFileBoundary]::Read($node.FullName, $Limit)
                $Limit -= $sample.Bytes.Length
                [pscustomobject]@{
                    Kind = 'file'
                    Relative = $node.FullName.Substring($outputRoot.Length + 1)
                    Content = [Convert]::ToBase64String($sample.Bytes)
                }
            }
        }
    }
}

function Publish-GuestTransfer {
    param([object[]]$Frames, [string]$JobId)
    $root = Join-Path (Join-Path $CompletedDir $JobId) 'outputs'
    $names = @{}
    $files = @{}
    $directories = @{}
    $result = $null
    $remaining = $MaxOutputBytes
    if ($Frames.Count -gt 4097) { throw 'Guest output entry limit exceeded.' }
    foreach ($frame in $Frames) {
        if ($frame.Content -isnot [string]) { throw 'Invalid guest transfer frame.' }
        if ($frame.Kind -ceq 'result') {
            if ($null -ne $result -or $frame.Content.Length -gt 5592410) { throw 'Invalid guest result frame.' }
            $bytes = [Convert]::FromBase64String($frame.Content)
            $result = $Utf8NoBom.GetString($bytes).TrimStart([char]0xfeff) | ConvertFrom-Json
            if ($result -isnot [pscustomobject] -or $result.job_id -cne $JobId -or
                $result.state -cnotin @('completed','timeout','rate_limited','auth_required','account_restricted','policy_blocked','error')) {
                throw 'Invalid guest job result.'
            }
            continue
        }
        if ($frame.Kind -cne 'file' -or $frame.Relative -isnot [string] -or
            $frame.Content.Length -gt 4 * [Math]::Ceiling($remaining / 3.0)) { throw 'Invalid guest output frame.' }
        $destination = Resolve-TransferPath $root $frame.Relative
        if ($files.ContainsKey($destination) -or $directories.ContainsKey($destination)) { throw 'Duplicate or conflicting guest output path.' }
        $bytes = [Convert]::FromBase64String($frame.Content)
        $remaining -= $bytes.Length
        if ($remaining -lt 0) { throw 'Guest output byte limit exceeded.' }
        $files[$destination] = $bytes
        $name = $destination
        while ($name -ine $root) {
            if ($names.ContainsKey($name) -and $names[$name] -cne $name) { throw 'Guest output case alias.' }
            $names[$name] = $name
            $parent = [IO.Path]::GetDirectoryName($name)
            if ([IO.File]::Exists($parent) -or $files.ContainsKey($parent)) { throw 'Guest output path has a file/directory conflict.' }
            $directories[$parent] = $true
            $name = $parent
        }
        if ([IO.Directory]::Exists($destination)) { throw 'Guest output path has a file/directory conflict.' }
    }
    if ($null -eq $result) { throw 'Guest result was missing.' }
    Assert-TrustedPath $CompletedDir
    $jobOutput = [IO.Path]::GetDirectoryName($root)
    if ([IO.Directory]::Exists($jobOutput)) { Assert-ProtectedTree $jobOutput }
    $relativeFiles = @(foreach ($destination in $files.Keys | Sort-Object) {
        Assert-NoReparsePath $destination
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination))
        Assert-NoReparsePath $destination
        $stream = [IO.File]::Open($destination, 'CreateNew', 'Write', 'None')
        try {
            $bytes = [byte[]]$files[$destination]
            $stream.Write($bytes, 0, $bytes.Length)
        } finally { $stream.Dispose() }
        $destination.Substring($root.Length + 1).Replace('\', '/')
    })
    return @{ Result = $result; Changed = $relativeFiles }
}

$script:LastGuestProbeUtc = [DateTime]::MinValue
$script:LastGuestUsageUtc = [DateTime]::MinValue
$script:LastManualUsageRefreshUtc = [DateTime]::MinValue
$script:QuotaRefreshAck = $null
$script:AuthInvalidated = $false
$script:AuthInvalidatedCredTicks = [int64]0
$script:LastKnownCredTicks = [int64]0
$script:ActiveJobId = $null
$script:ActiveJobStage = $null
$script:CachedGuestInfo = @{
    guest_claude_installed = $null
    guest_claude_logged_in = $null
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
        [switch]$SkipExitIpProbe,
        [switch]$PostJob,
        [switch]$AllowReauth
    )
    $info = @{
        guest_claude_installed = $script:CachedGuestInfo.guest_claude_installed
        guest_claude_logged_in = $script:CachedGuestInfo.guest_claude_logged_in
        official_usage         = $script:CachedGuestInfo.official_usage
        probe_error            = $null
    }
    $ps = $ExistingSession
    $ownsSession = ($null -eq $ExistingSession)
    try {
        if ($ownsSession) {
            $vm = Get-BridgeVM
            if ($vm.State -ne 'Running') { return $info }
            $ps = Open-DirectSession -VmId $vm.Id -Credential $Credential -TimeoutMs 5000
        }
        $reauthAfter = if ($AllowReauth -and $script:AuthInvalidated -and -not $PostJob) {
            $script:AuthInvalidatedCredTicks
        } else { [long]::MaxValue }
        $probeInputs = @($GuestProfileDir, $GuestControlRoot, $StreamCache, $StatuslineCache, $reauthAfter)
        $res = Invoke-DirectCommand -Session $ps -TimeoutMs 8000 -ArgumentList $probeInputs -ScriptBlock {
            param([string]$ProfileDir, [string]$ControlRoot, [string]$StreamCache, [string]$StatuslineCache, [long]$ReauthAfter)
            $ErrorActionPreference = 'Continue'
            $claudeExe = (Join-Path $ProfileDir '.local\bin\claude.exe')
            $installed = Test-Path -LiteralPath $claudeExe -PathType Leaf
            $now = [DateTimeOffset]::UtcNow
            $credFile = Get-Item -LiteralPath (Join-Path $ProfileDir '.claude\.credentials.json') -Force -ErrorAction SilentlyContinue
            # Use file metadata as a startup sign-in hint. Job results still invalidate it.
            $loggedIn = $credFile -is [System.IO.FileInfo] -and $credFile.Length -gt 0 -and
                ($credFile.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -eq 0
            $credMtimeTicks = if ($loggedIn) { [int64]$credFile.LastWriteTimeUtc.Ticks } else { [int64]0 }
            $reauthenticated = $false
            if ($installed -and $loggedIn -and $credMtimeTicks -gt $ReauthAfter) {
                $process = $null
                try {
                    $start = [Diagnostics.ProcessStartInfo]::new($claudeExe, 'auth status')
                    $start.UseShellExecute = $false
                    $start.RedirectStandardOutput = $true
                    $start.CreateNoWindow = $true
                    $process = [Diagnostics.Process]::Start($start)
                    $output = $process.StandardOutput.ReadToEndAsync()
                    if ($process.WaitForExit(2000) -and $output.Wait(200) -and $process.ExitCode -eq 0) {
                        $auth = $output.Result | ConvertFrom-Json
                        $reauthenticated = $auth.loggedIn -is [bool] -and $auth.loggedIn
                    }
                } catch {} finally {
                    if ($process) {
                        if (-not $process.HasExited) { $process.Kill() }
                        $process.Dispose()
                    }
                }
            }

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
                    } elseif ($resetWinner -and
                        ($resetWinner.resets_at - $resetWinner.sampled_at).TotalSeconds -le ($windowDurationSec + 300) -and
                        (-not $winner -or (
                            $resetWinner.resets_at -gt $winner.sampled_at -and
                            ($resetWinner.resets_at - $winner.sampled_at).TotalSeconds -le ($windowDurationSec + 300)))) {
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
            $cliCaches[(Join-Path $ControlRoot ('state\' + $StatuslineCache))] = 'claude_code_statusline'
            $cliCaches[(Join-Path $ControlRoot ('state\' + $StreamCache))] = 'claude_code_stream'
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

            @{
                installed      = $installed
                loggedIn       = $loggedIn
                credMtimeTicks = $credMtimeTicks
                reauthenticated = $reauthenticated
                officialUsage  = $officialUsage
                preserveUsage  = $quotaRead.failed -and -not $quotaRead.parsed
            }
        }
        $credTicks = [int64]$res.credMtimeTicks
        $script:LastKnownCredTicks = $credTicks
        $effectiveLoggedIn = [bool]$res.loggedIn
        if ($script:AuthInvalidated) {
            if ($AllowReauth -and -not $PostJob -and $res.reauthenticated -eq $true -and
                $credTicks -gt $script:AuthInvalidatedCredTicks) {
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
    } catch {
        $info.probe_error = "Guest health probe failed: $($_.Exception.Message)"
    } finally {
        if ($ownsSession -and $ps) { Close-DirectSession $ps }
    }
    return $info
}

function Update-Heartbeat {
    param(
        [string]$DaemonState = 'running',
        [string]$LastError = $null,
        [pscredential]$Credential = $null,
        [switch]$ForceGuestProbe,
        [switch]$AfterJob,
        $RefreshRequest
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
        $nowUtc = [DateTime]::UtcNow
        $age = ($nowUtc - $script:LastGuestProbeUtc).TotalSeconds
        $usageAge = ($nowUtc - $script:LastGuestUsageUtc).TotalSeconds
        $manual = $null -ne $RefreshRequest
        if ($manual) {
            $script:LastManualUsageRefreshUtc = $nowUtc
            $script:LastGuestUsageUtc = $nowUtc
            $script:CachedGuestInfo = Probe-GuestHealth -Credential $Credential -SkipExitIpProbe -AllowReauth
            $script:QuotaRefreshAck = @{
                requested_at = $RefreshRequest.Stamp
                state = if ($script:CachedGuestInfo.probe_error) { 'failed' } else { 'sampled' }
            }
        } elseif ($ForceGuestProbe -or $age -ge $GuestProbeIntervalSec) {
            $script:LastGuestProbeUtc = $nowUtc
            $script:LastGuestUsageUtc = $nowUtc
            $script:CachedGuestInfo = Probe-GuestHealth -Credential $Credential -SkipExitIpProbe -PostJob:$AfterJob -AllowReauth:(-not $AfterJob)
        } elseif (($AfterJob -and -not $script:PostJobUsageProbed) -or $usageAge -ge $GuestUsageIntervalSec) {
            $script:LastGuestUsageUtc = $nowUtc
            $script:CachedGuestInfo = Probe-GuestHealth -Credential $Credential -SkipExitIpProbe -PostJob:$AfterJob -AllowReauth:(-not $AfterJob)
        }
        if (-not $effectiveError) { $effectiveError = $script:CachedGuestInfo.probe_error }
    } elseif ($vmState -ne 'Running') {
        $script:LastGuestProbeUtc = [DateTime]::MinValue
        $script:LastGuestUsageUtc = [DateTime]::MinValue
        $script:CachedGuestInfo = @{
            guest_claude_installed = $null
            guest_claude_logged_in = $null
            official_usage         = $script:CachedGuestInfo.official_usage
            probe_error            = $null
        }
    }

    $routeEvent = Read-RouteEvent $gatewayPorts ($vmState -eq 'Running' -and $DaemonState -eq 'running')
    $routeProof = Get-VerifiedRoute $routeEvent $Credential
    if ($routeProof) { $exitIp = $routeProof.ip }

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
        active_job_id          = $script:ActiveJobId
        active_job_stage       = $script:ActiveJobStage
        official_usage         = $script:CachedGuestInfo.official_usage
        quota_refresh_ack      = $script:QuotaRefreshAck
        last_error             = $effectiveError
    }
    try {
        Write-AtomicJson -Path $StatusPath -Object $payload -Depth 6
    } catch {
        Write-DaemonLog -Message "Failed to write status.json: $($_.Exception.Message)" -Level 'ERROR'
        if ($RefreshRequest) { throw }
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
    if (-not (Test-QueueId $JobId)) { throw 'Invalid result job identifier.' }
    $jobOutDir = Join-Path $CompletedDir $JobId
    $outputsDir = Join-Path $jobOutDir 'outputs'
    Assert-TrustedPath $CompletedDir
    Assert-NoReparsePath $outputsDir
    if ([IO.Directory]::Exists($jobOutDir)) { Assert-TrustedPath $jobOutDir }
    if ([IO.Directory]::Exists($outputsDir)) { Assert-TrustedPath $outputsDir }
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
            try {
                $orphanId = [System.IO.Path]::GetFileNameWithoutExtension($of.Name)
                if (-not (Test-QueueId $orphanId) -or
                    ($of.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
                $existingResultPath = Join-Path (Join-Path $CompletedDir $orphanId) 'result.json'
                Assert-NoReparsePath $existingResultPath
                if ([IO.File]::Exists($existingResultPath)) {
                    $existingObj = $null
                    try {
                        $existingBytes = [BridgeFileBoundary]::Read($existingResultPath, 4194304).Bytes
                        $existingObj = $Utf8NoBom.GetString($existingBytes).TrimStart([char]0xfeff) | ConvertFrom-Json
                    } catch {
                        Write-DaemonLog -Message "Existing result.json for orphaned running job '$orphanId' could not be read or parsed ($($_.Exception.Message)); leaving result.json and running descriptor untouched." -Level 'WARN'
                        continue
                    }
                    if ($existingObj -is [pscustomobject] -and
                        $null -ne $existingObj.PSObject.Properties['state'] -and
                        $existingObj.state -is [string] -and
                        -not [string]::IsNullOrWhiteSpace($existingObj.state)) {
                        Remove-Item -LiteralPath $of.FullName -Force -ErrorAction SilentlyContinue
                        $orphanPrompt = Join-Path $RunningDir "$orphanId.prompt.txt"
                        if ($orphanId -cmatch $ProducedJobIdPattern -and (Test-Path -LiteralPath $orphanPrompt)) {
                            Assert-NoReparsePath $orphanPrompt
                            Remove-Item -LiteralPath $orphanPrompt -Force -ErrorAction SilentlyContinue
                        }
                        Write-DaemonLog -Message "Preserved existing terminal result.json for orphaned running job '$orphanId'."
                        continue
                    }
                    Write-DaemonLog -Message "Existing result.json for orphaned running job '$orphanId' lacks a valid terminal state; leaving result.json and running descriptor untouched." -Level 'WARN'
                    continue
                }
                $orphanModel = $DefaultModel
                try {
                    Assert-NoReparsePath $of.FullName
                    $obj = $Utf8NoBom.GetString([BridgeFileBoundary]::Read($of.FullName, 12MB).Bytes) | ConvertFrom-Json
                    if ($obj -and $obj.PSObject.Properties.Name -contains 'model' -and $obj.model) {
                        $orphanModel = [string]$obj.model
                    }
                } catch {}
                Write-JobResult -JobId $orphanId -State 'error' -Model $orphanModel -SessionId $null `
                    -ResponseText '' -ChangedFiles @() -DurationMs 0 `
                    -ErrorMessage 'Recovered orphaned running job after daemon restart.' -RawCliMeta $null
                Remove-Item -LiteralPath $of.FullName -Force -ErrorAction SilentlyContinue
                $orphanPrompt = Join-Path $RunningDir "$orphanId.prompt.txt"
                if ($orphanId -cmatch $ProducedJobIdPattern -and (Test-Path -LiteralPath $orphanPrompt)) {
                    Assert-NoReparsePath $orphanPrompt
                    Remove-Item -LiteralPath $orphanPrompt -Force -ErrorAction SilentlyContinue
                }
                Write-DaemonLog -Message "Recovered orphaned running job '$orphanId' as state='error'." -Level 'WARN'
            } catch {
                Write-DaemonLog -Message "Orphaned running job recovery failed for '$($of.Name)': $($_.Exception.Message)" -Level 'ERROR'
            }
        }
    } catch {
        Write-DaemonLog -Message "Orphaned running jobs recovery error: $($_.Exception.Message)" -Level 'ERROR'
    }
}

function Clear-GuestRun {
    param($Session, [string]$Id, [string]$WorkRoot)
    if ($Id -cnotmatch $ProducedJobIdPattern) { return }
    Assert-LocalPath $WorkRoot
    Invoke-DirectCommand -Session $Session -ArgumentList @($Id, $WorkRoot) -ScriptBlock {
        param([string]$RunId, [string]$GuestRoot)
        $ErrorActionPreference = 'Stop'
        if ($RunId -cnotmatch '\Ajob-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\z' -or
            $GuestRoot -notmatch '^[A-Za-z]:\\[^\\]' -or $GuestRoot.Substring(2) -match '[:*?"<>|\p{Cc}]') {
            throw 'Unsafe guest run root.'
        }
        $canonical = [IO.Path]::GetFullPath($GuestRoot)
        if ($canonical.TrimEnd('\') -ine $GuestRoot.TrimEnd('\')) { throw 'Noncanonical guest run root.' }
        $directory = Join-Path (Join-Path $canonical 'runs') $RunId

        function Get-PlainRunItem {
            param([string]$Path)
            $parts = [Collections.Generic.Stack[string]]::new()
            $current = $Path
            while ($current) {
                $parts.Push($current)
                $current = [IO.Path]::GetDirectoryName($current)
            }
            while ($parts.Count) {
                try { $item = Get-Item -LiteralPath ($parts.Pop()) -Force }
                catch [System.Management.Automation.ItemNotFoundException] { return }
                if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
                if ($parts.Count -and $item -isnot [IO.DirectoryInfo]) { return }
            }
            return $item
        }

        $run = Get-PlainRunItem $directory
        if ($run -isnot [IO.DirectoryInfo]) { return }
        $entries = [Collections.Generic.List[string]]::new()
        $entries.Add($directory)
        for ($index = 0; $index -lt $entries.Count; $index++) {
            $item = Get-PlainRunItem $entries[$index]
            if ($item -is [IO.DirectoryInfo]) {
                foreach ($child in Get-ChildItem -LiteralPath $item.FullName -Force) {
                    if (-not ($child.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                        $entries.Add($child.FullName)
                    }
                }
            }
        }
        for ($index = $entries.Count - 1; $index -ge 0; $index--) {
            try {
                $item = Get-PlainRunItem $entries[$index]
                if ($item -is [IO.DirectoryInfo]) { [IO.Directory]::Delete($item.FullName, $false) }
                elseif ($item) { [IO.File]::Delete($item.FullName) }
            } catch [IO.IOException], [UnauthorizedAccessException] {
                # Retain a busy or nonempty directory so partial cleanup is safe to retry.
            }
        }
    } | Out-Null
}

function Invoke-QueuedJob {
    param([IO.FileInfo]$QueuedFile, [pscredential]$Credential)
    $script:PostJobNeedsUsage = $false
    $script:PostJobUsageProbed = $false
    $jobId = [IO.Path]::GetFileNameWithoutExtension($QueuedFile.Name)
    if (-not (Test-QueueId $jobId) -or $QueuedFile.Name -cne "$jobId.json" -or
        ($QueuedFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        return 'Rejected a queue entry with an invalid filename or reparse point.'
    }
    Assert-NoReparsePath $QueuedFile.FullName
    $runningPath = Join-Path $RunningDir $QueuedFile.Name
    Assert-NoReparsePath $runningPath
    try { [IO.File]::Move($QueuedFile.FullName, $runningPath) }
    catch [IO.IOException] { return }

    $sw = [Diagnostics.Stopwatch]::StartNew()
    $session = $null
    $capture = $null
    $guestRunDir = $null
    $model = $DefaultModel
    $script:ActiveJobId = $jobId
    $script:ActiveJobStage = 'preparing'
    try {
        Update-Heartbeat
        $capture = New-ProtectedCapture
        try { $job = Get-VerifiedJob $runningPath $jobId $capture }
        catch {
            $message = 'Airlock rejected the claimed job or its staged files.'
            Write-JobResult -JobId $jobId -State rejected -Model $model -ErrorMessage $message -DurationMs $sw.ElapsedMilliseconds
            return $message
        }
        $mode = if ($job.mode) { [string]$job.mode } else { 'ask' }
        $slug = [string]$job.project_slug
        $model = if ($job.model) { [string]$job.model } else { $DefaultModel }
        $turns = if ($job.max_turns) { [int]$job.max_turns } else { 10 }
        $timeout = if ($job.timeout_sec) { [int]$job.timeout_sec } else { 420 }

        Ensure-GatewayHealthy -OnWaitTick { Update-Heartbeat }
        Update-Heartbeat
        $session = Ensure-VMRunningAndSession -Credential $Credential -OnWaitTick { Update-Heartbeat }
        Update-Heartbeat
        $routeEvent = Read-RouteEvent (Get-GatewayPortStates) $true
        $routeProof = Get-VerifiedRoute $routeEvent $Credential $session
        if (-not $routeEvent.Available -or ($RequireRouteProof -and -not $routeProof)) {
            throw 'The configured guest route does not have current matching proof.'
        }
        if (-not $GuestEnrollment.runner_script) { Sync-GuestRunScript -Session $session -OnWaitTick { Update-Heartbeat } }
        $guestWorkspace = Join-Path $GuestWorkspaceRoot $slug
        $guestRunDir = Join-Path $GuestControlRoot "runs\$jobId"
        $guestPrompt = Join-Path $guestRunDir 'prompt.txt'
        Send-GuestFile -Session $session -Path $guestPrompt -Bytes ($Utf8NoBom.GetBytes($job.prompt)) -OnWaitTick { Update-Heartbeat }
        $fileSendSw = [Diagnostics.Stopwatch]::StartNew()
        foreach ($relative in $job.staged_files) {
            $source = Resolve-TransferPath $job.staged_dir $relative
            $bytes = [BridgeFileBoundary]::Read($source, $MaxPayloadBytes).Bytes
            $destination = Join-Path $guestWorkspace ($relative.Replace('/', '\'))
            Send-GuestFile -Session $session -Path $destination -Bytes $bytes -OnWaitTick { Update-Heartbeat }
            if ($fileSendSw.Elapsed.TotalSeconds -ge 10) {
                $fileSendSw.Restart()
                Update-Heartbeat
            }
        }
        $script:PostJobNeedsUsage = $true
        $invokeParams = @{
            JobId = $jobId; Mode = $mode; ProjectSlug = $slug; PromptFile = $guestPrompt
            Model = $model; Effort = [string]$job.effort; MaxTurns = $turns; TimeoutSec = $timeout
            ExpectedExitIP = [string]$ExpectedExitIP; ExpectedCountry = [string]$ExpectedCountry; TraceUrl = [string]$TraceUrl
            RequireRouteProof = $RequireRouteProof; VerifiedRoute = $routeProof
            DisableNonessentialTraffic = [bool]$config.policy.disable_nonessential_traffic
            GuestProfileDir = $GuestProfileDir; GuestWorkspaceRoot = $GuestWorkspaceRoot; GuestControlRoot = $GuestControlRoot
            StreamCache = $StreamCache; CacheMutex = $CacheMutex
        }
        if ($job.resume_session_id) { $invokeParams.ResumeSessionId = [string]$job.resume_session_id }
        if ($job.allow_bash) { $invokeParams.AllowBash = $true }
        $runnerPath = Join-Path $GuestControlRoot ('bin\' + $GuestRunner)
        $script:ActiveJobStage = 'running'
        Update-Heartbeat
        try {
            Invoke-DirectCommand -Session $session -TimeoutMs (($timeout + 30) * 1000) -OnWaitTick { Update-Heartbeat } -ArgumentList @(
                $runnerPath, $invokeParams, $GuestHelperBytes
            ) -ScriptBlock {
                param([string]$Runner, [hashtable]$InvokeParams, [string]$Helper)
                $ErrorActionPreference = 'Stop'
                for ($path = $Runner; $path; $path = [IO.Path]::GetDirectoryName($path)) {
                    $node = Get-Item -LiteralPath $path -Force
                    if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Guest wrapper reparse point.' }
                }
                if (-not ('ClaudeVMJobObject.NativeJob' -as [type])) {
                    $null = [Reflection.Assembly]::Load([Convert]::FromBase64String($Helper))
                }
                try { Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force -ErrorAction SilentlyContinue } catch {}
                & $Runner @InvokeParams | Out-Null
            } | Out-Null
        } catch [TimeoutException] {
            Close-DirectSession $session
            $session = $null
            Stop-GuestClaudeOrphans -Credential $Credential -GuestRunDir $guestRunDir
            $message = "Job timed out after $timeout seconds."
            Write-JobResult -JobId $jobId -State timeout -Model $model -ErrorMessage $message -DurationMs $sw.ElapsedMilliseconds
            return $message
        }
        $script:ActiveJobStage = 'exporting'
        Update-Heartbeat
        if ($session.State -ne 'Opened') {
            Close-DirectSession $session
            $session = Open-DirectSession -VmId $VmId -Credential $Credential
        }
        $frames = @(Get-GuestTransfer -Session $session -RunDir $guestRunDir -OnWaitTick { Update-Heartbeat })
        $export = Publish-GuestTransfer -Frames $frames -JobId $jobId
        $result = $export.Result
        if ($result.state -eq 'auth_required') {
            $script:AuthInvalidated = $true
            $script:AuthInvalidatedCredTicks = $script:LastKnownCredTicks
            $script:CachedGuestInfo.guest_claude_logged_in = $false
        }
        if ($session.State -eq 'Opened') {
            $script:PostJobUsageProbed = $true
            $script:LastGuestUsageUtc = [DateTime]::UtcNow
            $fresh = Probe-GuestHealth -Credential $Credential -ExistingSession $session -SkipExitIpProbe -PostJob
            if (-not $fresh.probe_error) { $script:CachedGuestInfo = $fresh }
            if ($result.state -eq 'auth_required') {
                $script:AuthInvalidatedCredTicks = $script:LastKnownCredTicks
                $script:CachedGuestInfo.guest_claude_logged_in = $false
            }
        }
        $terminal = @{
            JobId = $jobId; State = $result.state; Model = $model; SessionId = $result.session_id
            ResponseText = $result.response_text; ChangedFiles = $export.Changed
            DurationMs = $sw.ElapsedMilliseconds; ErrorMessage = $result.error; RawCliMeta = $result.raw_cli_meta
        }
        Write-JobResult @terminal
        return $result.error
    } catch {
        Write-DaemonLog -Message "Job $jobId failed: $($_.Exception.Message)" -Level 'ERROR'
        $message = 'The bridge could not complete or validate the guest job.'
        Write-JobResult -JobId $jobId -State error -Model $model -ErrorMessage $message -DurationMs $sw.ElapsedMilliseconds
        return $message
    } finally {
        $script:ActiveJobId = $script:ActiveJobStage = $null
        try {
            if ($guestRunDir -and $jobId -cmatch $ProducedJobIdPattern) {
                if (-not $session -or $session.State -ne 'Opened') {
                    if ($session) { Close-DirectSession $session }
                    $session = Open-DirectSession -VmId $VmId -Credential $Credential -TimeoutMs 5000
                }
                Clear-GuestRun -Session $session -Id $jobId -WorkRoot $GuestControlRoot
            }
        } catch {
            Write-DaemonLog -Message "Guest run cleanup was unavailable for $jobId." -Level 'WARN'
        } finally {
            if ($session) { Close-DirectSession $session }
        }
        if ($capture) {
            try { Remove-ProtectedCapture $capture }
            catch { Write-DaemonLog -Message 'Protected capture cleanup was unavailable.' -Level 'WARN' }
        }
        # The descriptor is a single validated protocol file in the protected running directory.
        try { [IO.File]::Delete($runningPath) }
        catch { Write-DaemonLog -Message "Could not remove the running descriptor for $jobId." -Level 'WARN' }
    }
}

function Get-QuotaRefreshRequest {
    Assert-NoReparsePath $QuotaRefreshReqPath
    if (-not [IO.File]::Exists($QuotaRefreshReqPath)) { return }
    $captured = [BridgeFileBoundary]::Read($QuotaRefreshReqPath, 4096)
    $json = $Utf8NoBom.GetString($captured.Bytes).TrimStart([char]0xfeff) | ConvertFrom-Json
    $requestedAt = [DateTimeOffset]::MinValue
    if ($json.requested_at -isnot [string] -or
        -not [DateTimeOffset]::TryParse($json.requested_at, [ref]$requestedAt)) { return }
    return @{ Stamp = $json.requested_at; Time = $requestedAt; Sample = $captured }
}

function Remove-QuotaRefreshRequest {
    param($Consumed)
    $current = Get-QuotaRefreshRequest
    if ($current -and $current.Stamp -ceq $Consumed.Stamp -and $current.Sample.Ticks -eq $Consumed.Sample.Ticks) {
        # The delete handle checks the timestamp and the exact previously read JSON.
        $null = [BridgeFileBoundary]::RemoveMatching($QuotaRefreshReqPath, $Consumed.Sample.Bytes, $Consumed.Sample.Ticks)
    }
}

function Invoke-RequestedUsageProbe {
    param([pscredential]$Credential, [string]$LastError)
    $request = Get-QuotaRefreshRequest
    if (-not $request) { return $false }
    $now = [DateTimeOffset]::UtcNow
    if ($request.Time -lt $now.AddSeconds(-30) -or $request.Time -gt $now.AddSeconds(5)) {
        Remove-QuotaRefreshRequest $request
        return $false
    }
    if (-not $Credential -or (Get-BridgeVM).State -ne 'Running') {
        $script:QuotaRefreshAck = @{ requested_at = $request.Stamp; state = 'deferred' }
        return $false
    }
    if (([DateTime]::UtcNow - $script:LastManualUsageRefreshUtc).TotalSeconds -lt 5) { return $false }
    Update-Heartbeat -Credential $Credential -LastError $LastError -RefreshRequest $request
    if ($script:QuotaRefreshAck.requested_at -cne $request.Stamp) { return $false }
    try { Remove-QuotaRefreshRequest $request } catch {}
    return $true
}

$daemonLockPath = Join-Path $CredDir 'daemon.lock'
Assert-NoReparsePath $daemonLockPath
if ([IO.File]::Exists($daemonLockPath)) { Assert-TrustedPath $daemonLockPath }
try {
    $daemonGuard = [IO.File]::Open($daemonLockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch [IO.IOException] {
    if (($_.Exception.HResult -band 0xffff) -in @(32, 33)) { exit 0 }
    throw
}

try {
    Write-DaemonLog -Message "Host-VMBusDaemon starting (BridgeRoot=$BridgeRoot, GatePy=$GatePyPath, GuestProbeIntervalSec=$GuestProbeIntervalSec, GuestUsageIntervalSec=$GuestUsageIntervalSec)."
    Recover-OrphanedRunningJobs
    $housekeepingClock = [Diagnostics.Stopwatch]::StartNew()
    $nextHousekeepingSec = 60.0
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

    while ($true) {
        $elapsedSec = $housekeepingClock.Elapsed.TotalSeconds
        if ($elapsedSec -ge $nextHousekeepingSec) {
            $nextHousekeepingSec = $elapsedSec + 3600
            $nowUtc = [DateTime]::UtcNow
            Clear-StaleAtomicTemps $nowUtc
            Clear-CompletedJobs $nowUtc
        }

        if (-not $cred) {
            try {
                $cred = Get-VMBusCredential
                $lastError = $null
                Write-DaemonLog -Message 'Loaded VMBus credential.'
            } catch {
                $lastError = $_.Exception.Message
            }
        }

        try {
            if (Invoke-RequestedUsageProbe -Credential $cred -LastError $lastError) {
                $lastHeartbeat = [DateTime]::UtcNow
            }
        } catch {
            # Invalid, inaccessible or newly replaced requests leave the heartbeat unchanged.
        }

        $queued = @(Get-ChildItem -LiteralPath $QueuedDir -Filter '*.json' -File -ErrorAction SilentlyContinue | Sort-Object CreationTimeUtc)
        if ($queued.Count -gt 0 -and $cred) {
            foreach ($qf in $queued) {
                try { $lastError = Invoke-QueuedJob -QueuedFile $qf -Credential $cred }
                catch {
                    $lastError = 'Queued job processing failed.'
                    Write-DaemonLog -Message $lastError -Level 'ERROR'
                }
                Update-Heartbeat -DaemonState 'running' -LastError $lastError -Credential $cred -AfterJob:$script:PostJobNeedsUsage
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
    $daemonGuard.Dispose()
}
