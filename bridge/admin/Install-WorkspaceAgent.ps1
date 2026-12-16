#Requires -Version 5.1
<#
.SYNOPSIS
    Registers the ClaudeVM workspace AF_HYPERV service on the host and (optionally) deploys
    ClaudeVMGuestAgent.exe into the guest over PowerShell Direct.

.DESCRIPTION
    Host:  HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Virtualization\GuestCommunicationServices\<ServiceId>
           (ElementName = "ClaudeVM Workspace Agent"). Without this key Hyper-V refuses AF_HYPERV connects.
    Guest: copies the agent (SHA-256 verified, temp file + atomic replace, no reparse points) to the dedicated
           guest user's %LOCALAPPDATA%\ClaudeVM\WorkspaceAgent and registers an at-logon scheduled task that runs
           as that user (Interactive, Limited, hidden). Claude Code itself is never modified or wrapped.

    Build the agent first with native\Build-HvSocket.ps1.

.EXAMPLE
    .\Install-WorkspaceAgent.ps1 -VMName Claude-Sandbox-VM -GuestUser WORKSTATION-01\ClaudeUser
.EXAMPLE
    .\Install-WorkspaceAgent.ps1 -ConfigPath C:\ProgramData\ClaudeVM-Bridge\bridge.config.json -DryRun
.EXAMPLE
    .\Install-WorkspaceAgent.ps1 -VMName Claude-Sandbox-VM -Uninstall
#>
[CmdletBinding()]
param(
    [string]$VMName,
    [string]$VMId,
    [ValidatePattern('\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\z')]
    [string]$ServiceId = 'a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80',
    [string]$ConfigPath,
    [ValidatePattern('\A(?:[A-Za-z0-9._-]{1,63}\\)?[A-Za-z0-9._ -]{1,64}\z')]
    [string]$GuestUser,
    [pscredential]$Credential,
    [string]$AgentPath,
    [string]$GuestInstallDir,
    [string]$GuestWorkspaceRoot,
    [ValidatePattern('\A[A-Za-z0-9._-]{1,64}\z')]
    [string]$TaskName = 'ClaudeVM-WorkspaceAgent',
    [switch]$Uninstall,
    [switch]$SkipGuestDeploy,
    [switch]$SkipVerify,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ElementName = 'ClaudeVM Workspace Agent'
$TaskPath = '\ClaudeVM\'
$RegistryParent = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Virtualization\GuestCommunicationServices'
$ServiceKeyName = ([guid]$ServiceId).ToString('D')
$ServiceKey = Join-Path $RegistryParent $ServiceKeyName
$system32 = [Environment]::SystemDirectory
$psHomeSystem = Join-Path $system32 'WindowsPowerShell\v1.0'
$devicePattern = '^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|CLOCK\$|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])$'

function Write-Step {
    param([string]$Message)
    if ($DryRun) { Write-Host "[dry-run] $Message" -ForegroundColor Yellow }
    else { Write-Host "[*] $Message" -ForegroundColor Cyan }
}

function Assert-LocalPath {
    param([string]$Path)
    if ($Path -notmatch '^[A-Za-z]:\\' -or $Path.Substring(2) -match '[:*?"<>|\p{Cc}]' -or $Path -match '\\\\') {
        throw "Expected an exact absolute local path: $Path"
    }
    foreach ($part in ($Path.Substring(3) -split '\\')) {
        if ($part -and ($part -in @('.', '..') -or $part.EndsWith(' ') -or $part.EndsWith('.') -or
            ($part -split '\.', 2)[0].TrimEnd(' ') -match $devicePattern)) {
            throw "Path contains an unsafe Windows name: $Path"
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
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Reparse point rejected: $current" }
        } catch [System.Management.Automation.ItemNotFoundException] {}
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Test-IsAdministrator {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Import-SystemHyperVModule {
    $root = Join-Path $psHomeSystem 'Modules\Hyper-V'
    $manifest = Join-Path $root 'Hyper-V.psd1'
    if (-not [IO.File]::Exists($manifest)) {
        $manifest = $null
        if ([IO.Directory]::Exists($root)) {
            $manifest = Get-ChildItem -LiteralPath $root -Directory |
                Where-Object { $_.Name -match '^[0-9]+(?:\.[0-9]+){1,3}$' } |
                Sort-Object { [version]$_.Name } -Descending |
                ForEach-Object { Join-Path $_.FullName 'Hyper-V.psd1' } |
                Where-Object { [IO.File]::Exists($_) } | Select-Object -First 1
        }
    }
    if (-not $manifest) { throw 'System Hyper-V PowerShell module unavailable (is Hyper-V enabled?).' }
    Import-Module -Name $manifest -ErrorAction Stop
}

function Resolve-TargetVM {
    param([string]$Id, [string]$Name)
    if ($Name -match '[*?\[\]\p{Cc}]') { throw 'Expected an exact VM name (no wildcards).' }
    if ($Id) { $found = @(Get-VM -Id ([guid]$Id)) }
    elseif ($Name) { $found = @(Get-VM | Where-Object { $_.Name -ieq $Name }) }
    else { throw 'Specify -VMName, -VMId or -ConfigPath.' }
    if ($found.Count -ne 1) { throw 'The target VM is unavailable or ambiguous.' }
    return $found[0]
}

function Invoke-AgentPing {
    param([string]$Exe, [guid]$TargetVmId)
    $psi = [Diagnostics.ProcessStartInfo]::new($Exe)
    $psi.Arguments = "--ping-hv $($TargetVmId.ToString('D')) --service-id $ServiceKeyName"
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $proc = [Diagnostics.Process]::Start($psi)
    $out = $proc.StandardOutput.ReadToEnd()
    $err = $proc.StandardError.ReadToEnd()
    if (-not $proc.WaitForExit(15000)) { try { $proc.Kill() } catch {}; return $null }
    if ($proc.ExitCode -ne 0) { Write-Verbose $err; return $null }
    return $out.Trim()
}

# ---------------------------------------------------------------------------------------------
# Resolve configuration
# ---------------------------------------------------------------------------------------------
$guestProfileHint = ''
if ($ConfigPath) {
    Assert-NoReparsePath $ConfigPath
    if (-not [IO.File]::Exists($ConfigPath)) { throw "Config not found: $ConfigPath" }
    $config = [IO.File]::ReadAllText($ConfigPath, [Text.UTF8Encoding]::new($false)) | ConvertFrom-Json
    $vmSection = $config.vm
    if ($vmSection) {
        if (-not $VMId -and $vmSection.PSObject.Properties['id'] -and $vmSection.id) { $VMId = [string]$vmSection.id }
        if (-not $VMName -and $vmSection.PSObject.Properties['name'] -and $vmSection.name) { $VMName = [string]$vmSection.name }
        if (-not $GuestUser -and $vmSection.PSObject.Properties['guest_username'] -and $vmSection.guest_username) {
            $computer = if ($vmSection.PSObject.Properties['guest_computer_name']) { [string]$vmSection.guest_computer_name } else { '' }
            $GuestUser = if ($computer) { "$computer\$($vmSection.guest_username)" } else { [string]$vmSection.guest_username }
        }
        if (-not $GuestWorkspaceRoot -and $vmSection.PSObject.Properties['guest_workspace_root'] -and $vmSection.guest_workspace_root) {
            $GuestWorkspaceRoot = [string]$vmSection.guest_workspace_root
        }
        if ($vmSection.PSObject.Properties['guest_profile_dir']) { $guestProfileHint = [string]$vmSection.guest_profile_dir }
    }
}
if ($VMId -and -not ($VMId -match '\A[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\z')) { throw 'VMId must be a GUID.' }
if ($GuestInstallDir) { Assert-LocalPath $GuestInstallDir }
if ($GuestWorkspaceRoot) { Assert-LocalPath $GuestWorkspaceRoot }
if (-not $AgentPath) { $AgentPath = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'native\ClaudeVMGuestAgent.exe' }
$AgentPath = [IO.Path]::GetFullPath($AgentPath)

Write-Host "ClaudeVM workspace agent installer ($(if ($Uninstall) { 'uninstall' } else { 'install' }))" -ForegroundColor Green
Write-Host "    Service GUID : $ServiceKeyName"
Write-Host "    Registry key : $ServiceKey"
Write-Host "    VM           : $(if ($VMId) { $VMId } elseif ($VMName) { $VMName } else { '<none>' })"
Write-Host "    Guest user   : $(if ($GuestUser) { $GuestUser } else { '<credential user>' })"
Write-Host "    Agent binary : $AgentPath"
Write-Host "    Guest task   : $TaskPath$TaskName"

if (-not $DryRun -and -not (Test-IsAdministrator)) {
    throw 'Run this script from an elevated (Administrator) PowerShell, or use -DryRun to preview.'
}

# ---------------------------------------------------------------------------------------------
# Guest-side script (runs inside the VM via PowerShell Direct as the dedicated guest user)
# ---------------------------------------------------------------------------------------------
$guestScript = {
    param([byte[]]$Bytes, [string]$ExpectedSha, [string]$InstallDir, [string]$WorkspaceRoot, [string]$TaskName,
          [string]$TaskPath, [string]$ServiceId, [string]$UserId, [bool]$Remove)
    Set-StrictMode -Version Latest
    $ErrorActionPreference = 'Stop'

    function Assert-GuestPlainPath {
        param([string]$Path)
        if ($Path -notmatch '^[A-Za-z]:\\' -or $Path.Substring(2) -match '[:*?"<>|\p{Cc}]') { throw "Unsafe guest path: $Path" }
        $current = [IO.Path]::GetFullPath($Path)
        while ($current) {
            try {
                $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
                if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Guest path contains a reparse point: $current" }
            } catch [System.Management.Automation.ItemNotFoundException] {}
            $current = [IO.Path]::GetDirectoryName($current)
        }
    }

    function Stop-GuestAgentProcesses {
        param([string]$ExePath)
        $targets = @(Get-CimInstance Win32_Process -Filter "Name = 'ClaudeVMGuestAgent.exe'" |
            Where-Object { $_.ExecutablePath -and ($_.ExecutablePath -ieq $ExePath) })
        foreach ($proc in $targets) {
            $procId = [int]$proc.ProcessId
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            Wait-Process -Id $procId -Timeout 10 -ErrorAction SilentlyContinue
        }
    }

    function Invoke-GuestFileRetry {
        param([scriptblock]$Operation, [string]$ExePath, [int]$MaxAttempts = 20, [int]$DelayMs = 150)
        for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
            try {
                & $Operation
                return
            } catch {
                $ex = $_.Exception
                while ($ex.InnerException) { $ex = $ex.InnerException }
                $retryable = ($ex -is [IO.IOException]) -or ($ex -is [UnauthorizedAccessException])
                if (-not $retryable -or $attempt -ge $MaxAttempts) { throw }
                if ($ExePath) { Stop-GuestAgentProcesses -ExePath $ExePath }
                Start-Sleep -Milliseconds $DelayMs
            }
        }
    }

    if (-not $UserId) { $UserId = [Security.Principal.WindowsIdentity]::GetCurrent().Name }
    if (-not $InstallDir) { $InstallDir = Join-Path $env:LOCALAPPDATA 'ClaudeVM\WorkspaceAgent' }
    if (-not $WorkspaceRoot) { $WorkspaceRoot = Join-Path $env:USERPROFILE 'Workspaces' }
    Assert-GuestPlainPath $InstallDir
    Assert-GuestPlainPath $WorkspaceRoot
    $exe = Join-Path $InstallDir 'ClaudeVMGuestAgent.exe'

    $existing = Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue
    if ($existing) {
        Disable-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue | Out-Null
        Stop-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue
    }
    Stop-GuestAgentProcesses -ExePath $exe

    if ($Remove) {
        if ($existing) { Unregister-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Confirm:$false }
        Invoke-GuestFileRetry -ExePath $exe -Operation {
            if ([IO.File]::Exists($exe)) { [IO.File]::Delete($exe) }
        }
        if ([IO.Directory]::Exists($InstallDir) -and -not (Get-ChildItem -LiteralPath $InstallDir -Force)) {
            Invoke-GuestFileRetry -ExePath '' -Operation {
                if ([IO.Directory]::Exists($InstallDir) -and -not (Get-ChildItem -LiteralPath $InstallDir -Force)) {
                    [IO.Directory]::Delete($InstallDir, $false)
                }
            }
        }
        return [pscustomobject]@{ Removed = $true; Exe = $exe; Task = "$TaskPath$TaskName" }
    }

    [void][IO.Directory]::CreateDirectory($InstallDir)
    [void][IO.Directory]::CreateDirectory($WorkspaceRoot)
    Assert-GuestPlainPath $InstallDir
    Assert-GuestPlainPath $WorkspaceRoot

    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = -join ($sha.ComputeHash($Bytes) | ForEach-Object { $_.ToString('x2') }) } finally { $sha.Dispose() }
    if ($actual -ne $ExpectedSha) { throw 'Agent payload SHA-256 mismatch inside the guest.' }

    $tmp = Join-Path $InstallDir ('.agent-' + [guid]::NewGuid().ToString('N') + '.tmp')
    try {
        $stream = [IO.FileStream]::new($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None, 65536, [IO.FileOptions]::WriteThrough)
        try { $stream.Write($Bytes, 0, $Bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
        Invoke-GuestFileRetry -ExePath $exe -Operation {
            if ([IO.File]::Exists($exe)) { [IO.File]::Replace($tmp, $exe, $null, $true) } else { [IO.File]::Move($tmp, $exe) }
        }
    } finally {
        if ([IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }

    $quotedRoot = '"' + $WorkspaceRoot.TrimEnd('\') + '"'
    $action = New-ScheduledTaskAction -Execute $exe -Argument "--workspace-root $quotedRoot --service-id $ServiceId" -WorkingDirectory $InstallDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
    $principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description 'ClaudeVM Studio workspace agent (AF_HYPERV).' -Force | Out-Null
    try { Start-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath } catch { Write-Warning "Task registered; it will start at next logon ($($_.Exception.Message))." }
    return [pscustomobject]@{ Removed = $false; Exe = $exe; Sha256 = $actual; WorkspaceRoot = $WorkspaceRoot; Task = "$TaskPath$TaskName"; User = $UserId }
}

# ---------------------------------------------------------------------------------------------
# Guest deployment / removal
# ---------------------------------------------------------------------------------------------
$vm = $null
if (-not $SkipGuestDeploy) {
    $bytes = $null
    $hostSha = ''
    if (-not $Uninstall) {
        Assert-NoReparsePath $AgentPath
        if (-not [IO.File]::Exists($AgentPath)) { throw "Agent not built: $AgentPath (run native\Build-HvSocket.ps1)." }
        $bytes = [IO.File]::ReadAllBytes($AgentPath)
        if ($bytes.Length -lt 1024 -or $bytes.Length -gt 16MB -or $bytes[0] -ne 0x4D -or $bytes[1] -ne 0x5A) {
            throw 'Agent binary is not a plausible PE image.'
        }
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $hostSha = -join ($sha.ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') }) } finally { $sha.Dispose() }
        Write-Host "    Agent sha256 : $hostSha"
    }
    if ($DryRun) {
        if ($Uninstall) { Write-Step "PowerShell Direct -> stop + unregister guest task $TaskPath$TaskName and delete the agent binary" }
        else {
            $installHint = if ($GuestInstallDir) { $GuestInstallDir } else { '%LOCALAPPDATA%\ClaudeVM\WorkspaceAgent' }
            $rootHint = if ($GuestWorkspaceRoot) { $GuestWorkspaceRoot } elseif ($guestProfileHint) { "$guestProfileHint\Workspaces" } else { '%USERPROFILE%\Workspaces' }
            Write-Step "PowerShell Direct -> copy agent to $installHint\ClaudeVMGuestAgent.exe (sha256 verified, atomic replace)"
            Write-Step "PowerShell Direct -> register at-logon task $TaskPath$TaskName as $(if ($GuestUser) { $GuestUser } else { '<credential user>' }) (--workspace-root $rootHint --service-id $ServiceKeyName)"
        }
    } else {
        Import-SystemHyperVModule
        $vm = Resolve-TargetVM $VMId $VMName
        if ($vm.State -ne 'Running') { throw "VM '$($vm.Name)' must be running for guest deployment (or pass -SkipGuestDeploy)." }
        if (-not $Credential) {
            $prompt = 'Enter the dedicated guest user credential (PowerShell Direct).'
            $Credential = if ($GuestUser) { Get-Credential -UserName $GuestUser -Message $prompt } else { Get-Credential -Message $prompt }
        }
        if (-not $Credential) { throw 'A guest credential is required for PowerShell Direct.' }
        if ($GuestUser -and $Credential.UserName -ine $GuestUser -and $Credential.UserName -ine ($GuestUser -split '\\')[-1] -and $Credential.UserName -ine ".\$(($GuestUser -split '\\')[-1])") {
            throw 'The guest credential principal differs from -GuestUser.'
        }
        Write-Step "Opening PowerShell Direct session to '$($vm.Name)'..."
        $session = New-PSSession -VMId $vm.Id -Credential $Credential -ErrorAction Stop
        try {
            $result = Invoke-Command -Session $session -ScriptBlock $guestScript -ArgumentList @(
                $bytes, $hostSha, [string]$GuestInstallDir, [string]$GuestWorkspaceRoot, $TaskName, $TaskPath,
                $ServiceKeyName, [string]$GuestUser, [bool]$Uninstall)
            if ($Uninstall) { Write-Host "[OK] Guest agent removed ($($result.Task))." -ForegroundColor Green }
            else {
                if ($result.Sha256 -ne $hostSha) { throw 'Guest reported a different agent hash.' }
                Write-Host "[OK] Guest agent deployed: $($result.Exe) as $($result.User); task $($result.Task); workspace $($result.WorkspaceRoot)" -ForegroundColor Green
            }
        } finally {
            Remove-PSSession -Session $session -ErrorAction SilentlyContinue
        }
    }
} else {
    Write-Step 'Skipping guest deployment (-SkipGuestDeploy).'
}

# ---------------------------------------------------------------------------------------------
# Host registry (AF_HYPERV service registration)
# ---------------------------------------------------------------------------------------------
$existingKey = Get-Item -LiteralPath $ServiceKey -ErrorAction SilentlyContinue
$existingName = if ($existingKey) { [string]$existingKey.GetValue('ElementName', '') } else { '' }
if ($Uninstall) {
    if (-not $existingKey) {
        Write-Step "Registry key not present: $ServiceKey"
    } elseif ($existingName -cne $ElementName) {
        throw "Refusing to delete $ServiceKey (ElementName '$existingName' is not owned by ClaudeVM)."
    } else {
        Write-Step "Removing $ServiceKey"
        if (-not $DryRun) { Remove-Item -LiteralPath $ServiceKey -Recurse:$false -Force }
    }
} else {
    if ($existingKey -and $existingName -and $existingName -cne $ElementName) {
        throw "Service GUID $ServiceKeyName is already registered by '$existingName'; choose another -ServiceId."
    }
    Write-Step "Registering $ServiceKey (ElementName = '$ElementName')"
    if (-not $DryRun) {
        if (-not (Test-Path -LiteralPath $RegistryParent)) {
            Write-Warning 'GuestCommunicationServices key is missing (Hyper-V not enabled yet?); creating it.'
            [void](New-Item -Path $RegistryParent -Force)
        }
        if (-not $existingKey) { [void](New-Item -Path $RegistryParent -Name $ServiceKeyName) }
        Set-ItemProperty -LiteralPath $ServiceKey -Name 'ElementName' -Value $ElementName -Type String
        $check = [string](Get-Item -LiteralPath $ServiceKey).GetValue('ElementName', '')
        if ($check -cne $ElementName) { throw 'Registry verification failed.' }
        Write-Host "[OK] AF_HYPERV service registered: $ServiceKey" -ForegroundColor Green
    }
}

# ---------------------------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------------------------
if (-not $Uninstall -and -not $DryRun -and -not $SkipVerify -and -not $vm -and ($VMId -or $VMName)) {
    try { Import-SystemHyperVModule; $vm = Resolve-TargetVM $VMId $VMName } catch { Write-Warning "Skipping ping verification: $($_.Exception.Message)" }
}
if (-not $Uninstall -and -not $DryRun -and -not $SkipVerify -and $vm -and [IO.File]::Exists($AgentPath)) {
    Write-Step 'Verifying AF_HYPERV reachability (ping)...'
    $pong = $null
    for ($attempt = 0; $attempt -lt 6 -and -not $pong; $attempt++) {
        if ($attempt) { Start-Sleep -Seconds 2 }
        $pong = Invoke-AgentPing -Exe $AgentPath -TargetVmId $vm.Id
    }
    if ($pong) { Write-Host "[OK] Agent reachable: $pong" -ForegroundColor Green }
    else { Write-Warning 'Agent did not answer yet. It starts when the guest user is logged on; re-run with -SkipGuestDeploy to re-check later.' }
}

if ($DryRun) { Write-Host '[dry-run] No changes were made.' -ForegroundColor Yellow }
