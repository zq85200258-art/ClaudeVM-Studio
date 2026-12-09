#Requires -Version 5.1
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Alias('SkipStatusLineInstall')][switch]$SkipGuestSetup
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security

$sourceRoot = Split-Path -Parent $PSScriptRoot
$configName = 'bridge.config.local.json'
$configPath = Join-Path $sourceRoot $configName
$examplePath = Join-Path $sourceRoot 'bridge.config.example.json'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$adminSid = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$systemSid = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')

function Read-ConfigObject {
    param([string]$Path)
    $value = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($value -isnot [pscustomobject]) { throw "Expected a JSON object in $Path." }
    return $value
}

if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
    throw "Create $configPath from bridge.config.example.json, set the VM and host values, then rerun this installer."
}

$config = Read-ConfigObject $examplePath
$overrides = Read-ConfigObject $configPath
foreach ($section in $config.PSObject.Properties) {
    $overrideSection = $overrides.PSObject.Properties[$section.Name]
    if ($null -eq $overrideSection) { continue }
    if ($overrideSection.Value -isnot [pscustomobject]) {
        throw "Configuration section $($section.Name) must be an object."
    }
    foreach ($setting in $overrideSection.Value.PSObject.Properties) {
        $section.Value | Add-Member -NotePropertyName $setting.Name -NotePropertyValue $setting.Value -Force
    }
}

$rootSetting = if ($env:CLAUDE_VM_BRIDGE_ROOT) { $env:CLAUDE_VM_BRIDGE_ROOT } else { [string]$config.host.bridge_root }
$bridgeRoot = if ($rootSetting) {
    [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($sourceRoot, $rootSetting))
} else {
    $sourceRoot
}
$config.host.bridge_root = $bridgeRoot
$lockedDir = [System.IO.Path]::GetFullPath([string]$config.host.locked_dir).TrimEnd('\')
$config.host.locked_dir = $lockedDir
$lockedPrefix = "$lockedDir\"
$taskName = [string]$config.host.daemon_task_name
$taskPath = '\'
if ([string]::IsNullOrWhiteSpace($taskName) -or $taskName -match '[\\/]') {
    throw 'host.daemon_task_name must be a task name in the root Task Scheduler folder.'
}
if ($lockedPrefix -eq [System.IO.Path]::GetPathRoot($lockedPrefix) -or
    "$sourceRoot\".StartsWith($lockedPrefix, [StringComparison]::OrdinalIgnoreCase) -or
    "$bridgeRoot\".StartsWith($lockedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'host.locked_dir must be a dedicated directory outside the bridge source and runtime paths it protects.'
}
$lockedBin = Join-Path $lockedDir 'bin'
$stateDir = Join-Path $bridgeRoot 'state'
$runningDir = Join-Path $bridgeRoot 'jobs\running'
$statusPath = Join-Path $stateDir 'status.json'
$quotaRequest = Join-Path $stateDir 'quota_refresh_request.json'
$credentialXml = [string]$config.host.credential_xml
$dpapiPath = Join-Path $lockedDir 'vm-cred.dpapi'
$entropyPath = Join-Path $lockedDir 'entropy.bin'

function Find-Python {
    if ($config.host.python_exe) {
        $path = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($sourceRoot, [string]$config.host.python_exe))
        if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
        throw "host.python_exe was not found: $path"
    }
    $venv = [System.IO.Path]::GetFullPath((Join-Path $bridgeRoot '..\.venv\Scripts\python.exe'))
    if (Test-Path -LiteralPath $venv -PathType Leaf) { return $venv }
    $command = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    throw 'Install Python 3.12 or later on the host, or set host.python_exe to its full path.'
}

function Assert-NoReparsePath {
    param([string]$Path)
    $current = [System.IO.Path]::GetFullPath($Path)
    while ($current) {
        $item = Get-Item -LiteralPath $current -Force -ErrorAction SilentlyContinue
        if ($item -and ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Reparse point rejected in deployment path: $current"
        }
        $current = Split-Path -Parent $current
    }
}

function Set-BridgeLockedAcl {
    param(
        [string]$Path,
        [switch]$Directory,
        [System.Security.Principal.SecurityIdentifier]$ReadAccount
    )
    $inherit = [System.Security.AccessControl.InheritanceFlags]::None
    $acl = if ($Directory) {
        $inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
        [System.Security.AccessControl.DirectorySecurity]::new()
    } else {
        [System.Security.AccessControl.FileSecurity]::new()
    }
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($adminSid)
    foreach ($sid in @($adminSid, $systemSid)) {
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($sid, 'FullControl', $inherit, 'None', 'Allow')
        $acl.AddAccessRule($rule)
    }
    if ($ReadAccount -and $ReadAccount -ne $adminSid -and $ReadAccount -ne $systemSid) {
        $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($ReadAccount, 'Read', 'Allow'))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Assert-NoRunningJobs {
    if ((Test-Path -LiteralPath $runningDir) -and @(Get-ChildItem -LiteralPath $runningDir -Filter '*.json' -File -Force).Count -gt 0) {
        throw 'A job is running. Wait for it to finish, then rerun the installer.'
    }
}

function Write-AtomicBytes {
    param([string]$Path, [byte[]]$Bytes, [switch]$Locked)
    Assert-NoReparsePath $Path
    $tmp = '{0}.{1}.tmp' -f $Path, [guid]::NewGuid().ToString('N')
    try {
        [System.IO.File]::WriteAllBytes($tmp, $Bytes)
        if ($Locked) {
            Set-BridgeLockedAcl $tmp
            if ([System.IO.File]::Exists($Path)) { Set-BridgeLockedAcl $Path }
        }
        for ($attempt = 0; $attempt -le 3; $attempt++) {
            try {
                if ([System.IO.File]::Exists($Path)) {
                    [System.IO.File]::Replace($tmp, $Path, [NullString]::Value)
                } else {
                    [System.IO.File]::Move($tmp, $Path)
                }
                break
            } catch [System.IO.IOException] {
                if ($attempt -eq 3) { throw }
                Start-Sleep -Milliseconds 50
            }
        }
    } finally {
        if ([System.IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
}

function Get-InstalledCredential {
    param([string]$GuestUser)
    if (-not ([System.IO.File]::Exists($dpapiPath) -and [System.IO.File]::Exists($entropyPath))) {
        throw "Export a guest PSCredential to $credentialXml and rerun this installer with the same Windows account."
    }
    foreach ($path in @($dpapiPath, $entropyPath)) { Assert-NoReparsePath $path }
    $entropy = [System.IO.File]::ReadAllBytes($entropyPath)
    $plain = $null
    $chars = $null
    try {
        $plain = [System.Security.Cryptography.ProtectedData]::Unprotect(
            [System.IO.File]::ReadAllBytes($dpapiPath), $entropy, 'LocalMachine'
        )
        $chars = [System.Text.Encoding]::UTF8.GetChars($plain)
        $password = New-Object System.Security.SecureString
        foreach ($ch in $chars) { $password.AppendChar($ch) }
        $password.MakeReadOnly()
        return [pscredential]::new($GuestUser, $password)
    } finally {
        if ($chars) { [Array]::Clear($chars, 0, $chars.Length) }
        if ($plain) { [Array]::Clear($plain, 0, $plain.Length) }
        [Array]::Clear($entropy, 0, $entropy.Length)
    }
}

function Save-MachineCredential {
    param([pscredential]$Credential)
    if ([System.IO.File]::Exists($entropyPath)) {
        Set-BridgeLockedAcl $entropyPath
        $entropy = [System.IO.File]::ReadAllBytes($entropyPath)
    } else {
        $entropy = New-Object byte[] 32
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($entropy) } finally { $rng.Dispose() }
        Write-AtomicBytes -Path $entropyPath -Bytes $entropy -Locked
    }
    $marshal = [System.Runtime.InteropServices.Marshal]
    $ptr = $marshal::SecureStringToBSTR($Credential.Password)
    $chars = New-Object char[] $Credential.Password.Length
    $plain = $null
    try {
        $marshal::Copy($ptr, $chars, 0, $chars.Length)
        $plain = [System.Text.Encoding]::UTF8.GetBytes($chars)
        $protected = [System.Security.Cryptography.ProtectedData]::Protect($plain, $entropy, 'LocalMachine')
        Write-AtomicBytes -Path $dpapiPath -Bytes $protected -Locked
    } finally {
        $marshal::ZeroFreeBSTR($ptr)
        [Array]::Clear($chars, 0, $chars.Length)
        if ($plain) { [Array]::Clear($plain, 0, $plain.Length) }
        [Array]::Clear($entropy, 0, $entropy.Length)
    }
}

function Install-GuestStatusLine {
    param([pscredential]$Credential, [byte[]]$ScriptBytes)
    Import-Module Hyper-V
    $vmId = [guid]::Empty
    $vm = if ([guid]::TryParse([string]$config.vm.id, [ref]$vmId) -and $vmId -ne [guid]::Empty) {
        Get-VM -Id $vmId -ErrorAction Stop
    } else {
        Get-VM -Name $config.vm.name -ErrorAction Stop
    }

    if ($vm.State -in @('Off', 'Saved')) {
        Start-VM -VM $vm | Out-Null
    } elseif ($vm.State -eq 'Paused') {
        Resume-VM -VM $vm | Out-Null
    } elseif ($vm.State -notin @('Running', 'Starting', 'Resuming')) {
        throw "The isolated guest VM cannot start from state $($vm.State)."
    }

    $session = $null
    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    try {
        do {
            try {
                $session = New-PSSession -VMId $vm.Id -Credential $Credential -ErrorAction Stop
            } catch {
                if ([DateTime]::UtcNow -ge $deadline) { throw }
                Start-Sleep -Seconds 2
            }
        } until ($session)

        Invoke-Command -Session $session -ArgumentList $config.vm.guest_profile_dir, $config.vm.guest_work_root,
            ([Convert]::ToBase64String($ScriptBytes)) -ScriptBlock {
            param([string]$ProfileDir, [string]$WorkRoot, [string]$ScriptContent)
            $ErrorActionPreference = 'Stop'
            $utf8 = New-Object System.Text.UTF8Encoding($false)

            function Write-GuestAtomicFile {
                param([string]$Path, [byte[]]$Bytes)
                $existing = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
                if ($existing -and ($existing -isnot [System.IO.FileInfo] -or
                    ($existing.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)) {
                    throw "Expected a regular guest file at $Path."
                }
                $tmp = '{0}.{1}.tmp' -f $Path, [guid]::NewGuid().ToString('N')
                try {
                    [System.IO.File]::WriteAllBytes($tmp, $Bytes)
                    if ($existing) {
                        [System.IO.File]::Replace($tmp, $Path, [NullString]::Value)
                    } else {
                        [System.IO.File]::Move($tmp, $Path)
                    }
                } finally {
                    if ([System.IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
                }
            }

            if (-not (Test-Path -LiteralPath $ProfileDir -PathType Container)) {
                throw "Guest profile directory was not found: $ProfileDir"
            }
            $binDir = Join-Path $WorkRoot 'bin'
            $quotaDir = Join-Path $WorkRoot 'state'
            $claudeDir = Join-Path $ProfileDir '.claude'
            foreach ($path in @($binDir, $quotaDir, $claudeDir)) {
                $null = [System.IO.Directory]::CreateDirectory($path)
            }
            $settingsPath = Join-Path $claudeDir 'settings.json'
            $statusLinePath = Join-Path $binDir 'Guest-StatusLine.ps1'
            $statePath = Join-Path $quotaDir 'statusline-rate-limits.json'
            $command = 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -StatePath "{1}"' -f $statusLinePath.Replace('\', '/'), $statePath.Replace('\', '/')

            $settingsFile = Get-Item -LiteralPath $settingsPath -Force -ErrorAction SilentlyContinue
            $settings = [pscustomobject]@{}
            if ($settingsFile) {
                if ($settingsFile -isnot [System.IO.FileInfo] -or
                    ($settingsFile.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                    throw "Expected a regular guest file at $settingsPath."
                }
                $settings = Get-Content -LiteralPath $settingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($settings -isnot [pscustomobject]) { throw 'Guest settings.json must contain a JSON object.' }
            }
            Write-GuestAtomicFile -Path $statusLinePath -Bytes ([Convert]::FromBase64String($ScriptContent))
            if ($settings.statusLine.type -eq 'command' -and $settings.statusLine.command -ceq $command) { return }

            if ($settingsFile) {
                $backupPath = Join-Path $claudeDir 'settings.before-bridge.json'
                if (-not (Test-Path -LiteralPath $backupPath)) {
                    [System.IO.File]::Copy($settingsPath, $backupPath)
                }
                if ($settings.statusLine) { Write-Warning "Replaced statusLine in $settingsPath. The original settings backup is at $backupPath." }
            }
            $settings | Add-Member -NotePropertyName 'statusLine' -NotePropertyValue ([ordered]@{
                type = 'command'
                command = $command
            }) -Force
            $json = ConvertTo-Json -InputObject $settings -Depth 100
            Write-GuestAtomicFile -Path $settingsPath -Bytes ($utf8.GetBytes($json))
        }
    } finally {
        if ($session) { Remove-PSSession -Session $session -ErrorAction SilentlyContinue }
    }
}

function Wait-DaemonHeartbeat {
    param([DateTimeOffset]$Since, [int]$TimeoutSec, [switch]$Refresh)
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
    do {
        $status = $null
        try { $status = Read-ConfigObject $statusPath } catch {}
        $updated = [DateTimeOffset]::MinValue
        if ($status.daemon -eq 'running' -and
            [DateTimeOffset]::TryParse([string]$status.updated_at, [ref]$updated) -and $updated -ge $Since -and
            (-not $Refresh -or -not (Test-Path -LiteralPath $quotaRequest))) {
            return $status
        }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)

    $logPath = Join-Path $bridgeRoot 'logs\daemon.log'
    if ($Refresh) { throw "The daemon did not acknowledge quota_refresh_request.json. Review $logPath." }
    throw "The scheduled task did not publish a running heartbeat. Review $logPath."
}

$scriptNames = @('Guest-RunClaude.ps1', 'Guest-StatusLine.ps1', 'Host-VMBusDaemon.ps1')
$files = [ordered]@{}
foreach ($name in @('config_loader.py', 'gate.py')) {
    $files[$name] = [System.IO.File]::ReadAllBytes((Join-Path $sourceRoot $name))
}
foreach ($name in $scriptNames) {
    $path = Join-Path $PSScriptRoot $name
    $syntaxTokens = $null
    $syntaxErrors = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$syntaxTokens, [ref]$syntaxErrors)
    if ($syntaxErrors) { throw "PowerShell syntax error in $path : $($syntaxErrors -join '; ')" }
    $files[$name] = [System.IO.File]::ReadAllBytes($path)
}
$mcpServer = Join-Path $sourceRoot 'mcp_server.py'
if (-not (Test-Path -LiteralPath $mcpServer -PathType Leaf)) { throw "Missing MCP server at $mcpServer." }
$python = Find-Python
$null = & $python -I -S -B -c 'import sys; sys.exit(sys.version_info < (3, 12))'
if ($LASTEXITCODE -ne 0) { throw 'The bridge requires Python 3.12 or later. Set host.python_exe and retry.' }
$config.host.python_exe = $python
$config.host.credential_xml = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($sourceRoot, $credentialXml))
$credentialXml = $config.host.credential_xml
$stagedConfig = ConvertTo-Json -InputObject $config -Depth 32

foreach ($path in @($lockedBin, $dpapiPath, $entropyPath, $credentialXml, $statusPath, $quotaRequest, $runningDir)) {
    Assert-NoReparsePath $path
}
$hasXml = Test-Path -LiteralPath $credentialXml -PathType Leaf
$guestUser = "$($config.vm.guest_computer_name)\$($config.vm.guest_username)"
$credential = if ($hasXml) {
    Import-Clixml -LiteralPath $credentialXml
} else {
    Get-InstalledCredential $guestUser
}
if ($credential -isnot [pscredential]) { throw 'host.credential_xml must contain a PSCredential exported by this Windows account.' }

Assert-NoRunningJobs
if (-not $SkipGuestSetup) {
    Write-Host 'Deploying the Claude Code status line over PowerShell Direct.'
    Install-GuestStatusLine -Credential $credential -ScriptBytes $files['Guest-StatusLine.ps1']
}

$powerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$daemonScript = Join-Path $lockedBin 'Host-VMBusDaemon.ps1'
$deployedConfig = Join-Path $lockedBin $configName
$actionArgs = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -ConfigPath "{1}"' -f $daemonScript, $deployedConfig
$action = New-ScheduledTaskAction -Execute $powerShell -Argument $actionArgs -WorkingDirectory $lockedBin
$startup = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$previous = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
$wasEnabled = $previous -and $previous.State -ne 'Disabled'
$previousFiles = @{}
$changedFiles = New-Object System.Collections.Generic.List[string]
Assert-NoRunningJobs
try {
    if ($previous) {
        if ($wasEnabled) { Disable-ScheduledTask -TaskName $taskName -TaskPath $taskPath | Out-Null }
        if ($previous.State -in @('Running', 'Queued')) {
            Stop-ScheduledTask -TaskName $taskName -TaskPath $taskPath
        }
        $stopDeadline = [DateTime]::UtcNow.AddSeconds(15)
        while ((Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath).State -in @('Running', 'Queued')) {
            if ([DateTime]::UtcNow -ge $stopDeadline) { throw "Scheduled task '$taskName' did not stop." }
            Start-Sleep -Milliseconds 200
        }
    }
    Assert-NoRunningJobs
    $null = [System.IO.Directory]::CreateDirectory($lockedDir)
    Set-BridgeLockedAcl -Path $lockedDir -Directory
    $null = [System.IO.Directory]::CreateDirectory($lockedBin)
    Set-BridgeLockedAcl -Path $lockedBin -Directory

    if ($hasXml) {
        if ($credentialXml.StartsWith($lockedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            $studioUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
            Set-BridgeLockedAcl -Path $credentialXml -ReadAccount $studioUser
        }
        Save-MachineCredential $credential
    } else {
        Set-BridgeLockedAcl $dpapiPath
        Set-BridgeLockedAcl $entropyPath
    }

    $files[$configName] = $utf8NoBom.GetBytes($stagedConfig)
    $deploymentOrder = @($files.Keys | Where-Object { $_ -ne 'Host-VMBusDaemon.ps1' }) + 'Host-VMBusDaemon.ps1'
    foreach ($name in $deploymentOrder) {
        $target = Join-Path $lockedBin $name
        Assert-NoReparsePath $target
        if ([System.IO.File]::Exists($target)) {
            $previousFiles[$target] = [System.IO.File]::ReadAllBytes($target)
        }
        Write-AtomicBytes -Path $target -Bytes $files[$name] -Locked
        $changedFiles.Add($target)
    }

    $null = Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action -Trigger $startup -Principal $principal -Settings $settings -Force
} catch {
    foreach ($target in $changedFiles) {
        try {
            if ($previousFiles.ContainsKey($target)) {
                Write-AtomicBytes -Path $target -Bytes $previousFiles[$target] -Locked
            } else {
                [System.IO.File]::Delete($target)
            }
        } catch {
            Write-Warning "Could not restore $target during update recovery."
        }
    }
    if ($wasEnabled) {
        Enable-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue | Out-Null
        Start-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
    }
    throw
}

$launchTime = [DateTimeOffset]::UtcNow
Start-ScheduledTask -TaskName $taskName -TaskPath $taskPath
$null = Wait-DaemonHeartbeat -Since $launchTime -TimeoutSec 45

$requestTime = [DateTimeOffset]::UtcNow
$request = @{ requested_at = $requestTime.ToString('o') } | ConvertTo-Json -Compress
Write-AtomicBytes -Path $quotaRequest -Bytes ($utf8NoBom.GetBytes($request))
$null = Wait-DaemonHeartbeat -Since $requestTime -TimeoutSec 35 -Refresh

Write-Host 'Bridge is running. The daemon acknowledged the quota refresh trigger.'
Write-Host 'Paste this MCP configuration into your client:'
$snippet = [ordered]@{
    mcpServers = [ordered]@{
        'claude-vm' = [ordered]@{
            command = $python
            args = @('-B', $mcpServer)
            env = [ordered]@{
                CLAUDE_VM_BRIDGE_CONFIG = $configPath
                CLAUDE_VM_BRIDGE_ROOT = $bridgeRoot
            }
        }
    }
}
Write-Host (ConvertTo-Json -InputObject $snippet -Depth 6)
