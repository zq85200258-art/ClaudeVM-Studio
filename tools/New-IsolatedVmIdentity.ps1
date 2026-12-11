#Requires -Version 5.1
<#
.SYNOPSIS
Plans or applies a local Hyper-V identity. The default is a dry run.
.DESCRIPTION
Use -Apply to set a static MAC while the VM is Off. Guest rename is a separate
explicit operation on a Running VM with a static MAC. Use -RebootGuest with
-RenameGuest to activate the name and verify it in a new PowerShell Direct session.
The credential file is an existing PSCredential CLIXML for the current Windows user.
#>
[CmdletBinding(DefaultParameterSetName = 'Name', PositionalBinding = $false)]
param(
    [Parameter(Mandatory, ParameterSetName = 'Name')]
    [ValidateNotNullOrEmpty()][string]$VmName,
    [Parameter(Mandatory, ParameterSetName = 'Id')]
    [guid]$VmId,
    [string]$AdapterName,
    [string]$MacAddress,
    [string]$GuestComputerName,
    [string]$CatalogPath,
    [string]$CredentialFile,
    [switch]$RenameGuest,
    [switch]$RebootGuest,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
$system32 = [Environment]::SystemDirectory
$env:PSModulePath = Join-Path $system32 'WindowsPowerShell\v1.0\Modules'
$env:PATH = $system32
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run the identity helper in an elevated Windows PowerShell session.'
}
if (($RebootGuest -or $CredentialFile) -and !$RenameGuest) {
    throw 'Guest credential and reboot options require -RenameGuest.'
}
if ($RenameGuest -and $Apply -and !$CredentialFile) {
    throw 'Applying a guest rename requires a credential file reference.'
}
if ($VmName -match '[*?\[\]\x00-\x1f]' -or $AdapterName -match '[\x00-\x1f]') {
    throw 'Use an exact VM name and adapter name.'
}
if ($PSCmdlet.ParameterSetName -eq 'Id' -and $VmId -eq [Guid]::Empty) {
    throw 'Choose a nonempty VM ID.'
}

$explicitCatalog = [bool]$CatalogPath
if (!$CatalogPath) {
    $CatalogPath = Join-Path (Split-Path -Parent $PSScriptRoot) 'config.local.json'
    if (![IO.File]::Exists($CatalogPath) -and $env:APPDATA) {
        $CatalogPath = Join-Path $env:APPDATA 'ClaudeVM-Studio\config.json'
    }
}
try {
    $CatalogPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CatalogPath)
    if ($CredentialFile) {
        $CredentialFile = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CredentialFile)
    }
} catch { throw 'Use local file references.' }

$request = @{
    VmId = $VmId; VmName = $VmName; AdapterName = $AdapterName; Mac = $MacAddress
    Hostname = $GuestComputerName; Catalog = $CatalogPath; CatalogRequired = $explicitCatalog
    CredentialFile = $CredentialFile; RenameGuest = [bool]$RenameGuest
    RebootGuest = [bool]$RebootGuest; Apply = [bool]$Apply
}

$identityWorker = {
    param($request, [string]$system32)
    $ErrorActionPreference = 'Stop'
    $WarningPreference = 'SilentlyContinue'
    $ProgressPreference = 'SilentlyContinue'
    function Import-SystemHyperVModule {
        $root = Join-Path $system32 'WindowsPowerShell\v1.0\Modules'
        $hyperV = Join-Path $root 'Hyper-V'
        $manifest = Join-Path $hyperV 'Hyper-V.psd1'
        if (![IO.File]::Exists($manifest)) {
            $manifest = Get-ChildItem -LiteralPath $hyperV -Directory |
                Where-Object { $_.Name -match '^[0-9]+(?:\.[0-9]+){1,3}$' } |
                Sort-Object { [version]$_.Name } -Descending |
                ForEach-Object { Join-Path $_.FullName 'Hyper-V.psd1' } |
                Where-Object { [IO.File]::Exists($_) } | Select-Object -First 1
        }
        if (!$manifest) { throw 'HYPERV_UNAVAILABLE' }
        Import-Module -Name $manifest -ErrorAction Stop
    }

    function Get-LocalInputFile([string]$filePath, [int]$maxBytes, [bool]$optional) {
        if ($filePath -notmatch '^[A-Za-z]:\\' -or $filePath.Substring(2).Contains(':')) { throw 'FILE_INVALID' }
        $chain = [Collections.Generic.Stack[string]]::new()
        for ($current = $filePath; $current; $current = [IO.Path]::GetDirectoryName($current)) {
            $chain.Push($current)
        }
        $item = $null
        foreach ($part in $chain) {
            try { $item = Get-Item -LiteralPath $part -Force }
            catch [System.Management.Automation.ItemNotFoundException] {
                if ($optional) { return $null }
                throw 'FILE_INVALID'
            }
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'FILE_INVALID' }
        }
        if ($item -isnot [IO.FileInfo] -or $item.Length -gt $maxBytes) { throw 'FILE_INVALID' }
        return $item.FullName
    }

    function Get-CatalogProfiles {
        $file = Get-LocalInputFile $request.Catalog 1048576 (!$request.CatalogRequired)
        if (!$file) { return }
        try { $document = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($file)) }
        catch { throw 'CATALOG_INVALID' }
        if ($document.schema_version -eq '2.0' -and $document.profiles -is [array] -and $document.profiles.Count) {
            foreach ($entryProfile in $document.profiles) {
                if (!$entryProfile.id -or !$entryProfile.vm -or !$entryProfile.identity) { throw 'CATALOG_INVALID' }
                $entryProfile
            }
        } elseif ($document.schema_version -eq '1.1' -or (!$document.schema_version -and $document.vm)) {
            [pscustomobject]@{ vm = $document.vm; identity = $null }
        } else { throw 'CATALOG_INVALID' }
    }

    function Get-TargetVm {
        if ($request.VmId -and $request.VmId -ne [Guid]::Empty) {
            $found = @(Get-VM -Id $request.VmId)
        } else {
            $found = @(Get-VM | Where-Object { $_.Name -eq $request.VmName })
        }
        if ($found.Count -ne 1 -or !$found[0].Id) { throw 'VM_NOT_UNIQUE' }
        return $found[0]
    }

    function Get-TargetAdapter($vm) {
        $selected = @(Get-VMNetworkAdapter -VM $vm | Where-Object {
            !$request.AdapterName -or $_.Name -eq $request.AdapterName
        })
        if ($selected.Count -ne 1 -or !$selected[0].Id) { throw 'ADAPTER_NOT_UNIQUE' }
        return $selected[0]
    }

    function Convert-Mac([string]$value, [bool]$allowHyperVOui) {
        if ($value -notmatch '^(?:[0-9a-f]{12}|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|(?:[0-9a-f]{2}-){5}[0-9a-f]{2})$') {
            throw 'MAC_INVALID'
        }
        $mac = $value.ToUpperInvariant() -replace '[:-]', ''
        # Bit zero is multicast, bit one is local. Require local unicast.
        if (([Convert]::ToByte($mac.Substring(0, 2), 16) -band 3) -ne 2 -and
            !($allowHyperVOui -and $mac.StartsWith('00155D', [StringComparison]::Ordinal))) { throw 'MAC_INVALID' }
        return $mac
    }

    function New-CryptoMac($rng) {
        $bytes = [byte[]]::new(6)
        $rng.GetBytes($bytes)
        $bytes[0] = ($bytes[0] -band 252) -bor 2
        return [BitConverter]::ToString($bytes).Replace('-', '')
    }

    function New-CryptoHostname($rng) {
        $alphabet = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'
        $buffer = [byte[]]::new(1)
        $hostname = 'DESKTOP-'
        for ($i = 0; $i -lt 7; $i++) {
            do { $rng.GetBytes($buffer) } while ($buffer[0] -ge 252)
            $hostname += $alphabet[$buffer[0] % 36]
        }
        return $hostname
    }

    function Get-Collisions($vm, $adapter) {
        $macs = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        $names = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($entry in Get-VM) {
            $null = $names.Add($entry.Name)
            foreach ($nic in Get-VMNetworkAdapter -VM $entry) {
                if ($entry.Id -ne $vm.Id -or $nic.Id -ne $adapter.Id) {
                    if ($nic.MacAddress) { $null = $macs.Add($nic.MacAddress) }
                }
            }
        }
        foreach ($nic in Get-VMNetworkAdapter -ManagementOS) {
            if ($nic.MacAddress) { $null = $macs.Add($nic.MacAddress) }
        }
        $null = $names.Add($env:COMPUTERNAME)
        foreach ($component in Get-CimInstance -Namespace 'root\virtualization\v2' -ClassName Msvm_KvpExchangeComponent) {
            if ([string]$component.SystemName -eq [string]$vm.Id) { continue }
            foreach ($raw in $component.GuestIntrinsicExchangeItems) {
                $xml = [Xml.XmlDocument]::new()
                $xml.XmlResolver = $null
                $settings = [Xml.XmlReaderSettings]::new()
                $settings.DtdProcessing = [Xml.DtdProcessing]::Prohibit
                $settings.MaxCharactersInDocument = 4096
                $stringReader = [IO.StringReader]::new($raw)
                $reader = [Xml.XmlReader]::Create($stringReader, $settings)
                try { $xml.Load($reader) } finally { $reader.Dispose(); $stringReader.Dispose() }
                $key = $xml.SelectSingleNode('/INSTANCE/PROPERTY[@NAME="Name"]/VALUE')
                $value = $xml.SelectSingleNode('/INSTANCE/PROPERTY[@NAME="Data"]/VALUE')
                if ($key -and $value -and $key.InnerText -in @('FullyQualifiedDomainName', 'HostName')) {
                    $null = $names.Add($value.InnerText.Split('.')[0])
                }
            }
        }
        $existingBindings = 0
        foreach ($entryProfile in Get-CatalogProfiles) {
            $profileId = $entryProfile.identity.vm_id
            $configuredId = $entryProfile.vm.vm_id
            if ($profileId -and $configuredId -and [Guid]$profileId -ne [Guid]$configuredId) {
                throw 'CATALOG_INVALID'
            }
            if (!$profileId) { $profileId = $configuredId }
            $sameVm = if ($profileId) { [Guid]$profileId -eq $vm.Id } else { $entryProfile.vm.vm_name -eq $vm.Name }
            if ($sameVm) { $existingBindings++ }
            if ($existingBindings -gt 1) { throw 'CATALOG_INVALID' }
            $pin = $entryProfile.identity.static_mac
            if ($pin -and !$sameVm) {
                $null = $macs.Add(($pin -replace '[:-]', ''))
            }
            if ($entryProfile.identity.guest_computer_name -and !$sameVm) {
                $null = $names.Add($entryProfile.identity.guest_computer_name)
            }
        }
        return @{ Macs = $macs; Names = $names }
    }

    function Select-UniqueValue([string]$given, $taken, [scriptblock]$generate, $rng) {
        if ($given) {
            if ($taken.Contains($given)) { throw 'IDENTITY_COLLISION' }
            return $given
        }
        for ($attempt = 0; $attempt -lt 32; $attempt++) {
            $candidate = & $generate $rng
            if (!$taken.Contains($candidate)) { return $candidate }
        }
        throw 'IDENTITY_COLLISION'
    }

    function Invoke-GuestIdentity([guid]$targetId, [PSCredential]$credential, [string]$mode, [string]$hostname) {
        $guest = [powershell]::Create()
        $guestWork = {
            param($targetId, [PSCredential]$credential, $mode, $hostname)
            $ErrorActionPreference = 'Stop'
            $session = $null
            try {
                $session = New-PSSession -VMId $targetId -Credential $credential
                Invoke-Command -Session $session -ArgumentList $mode,$hostname -ScriptBlock {
                    param($mode, $hostname)
                    $ErrorActionPreference = 'Stop'
                    if ($mode -eq 'rename') {
                        if ($env:COMPUTERNAME -ne $hostname) {
                            Rename-Computer -NewName $hostname -Force -WarningAction SilentlyContinue
                        }
                        $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ComputerName'
                        return (Get-ItemProperty -LiteralPath $key -Name ComputerName).ComputerName -eq $hostname
                    }
                    if ($mode -eq 'reboot') {
                        # Schedule Windows' normal reboot with time for PS Direct to acknowledge.
                        & (Join-Path $env:SystemRoot 'System32\shutdown.exe') /r /t 5 2>&1 | Out-Null
                        return $LASTEXITCODE -eq 0
                    }
                    return $env:COMPUTERNAME -eq $hostname
                }
            } finally {
                if ($session) { Remove-PSSession -Session $session -ErrorAction SilentlyContinue }
            }
        }
        try {
            $null = $guest.AddScript($guestWork.ToString()).AddArgument($targetId).AddArgument($credential).AddArgument($mode).AddArgument($hostname)
            $timeoutMs = 8000
            $pending = $guest.BeginInvoke()
            if (!$pending.AsyncWaitHandle.WaitOne($timeoutMs)) {
                $null = $guest.BeginStop($null, $null)
                throw 'GUEST_TIMEOUT'
            }
            $result = @($guest.EndInvoke($pending))
            if ($guest.HadErrors -or $result.Count -ne 1) { throw 'GUEST_UNAVAILABLE' }
            return $result[0] -is [bool] -and $result[0]
        } finally { $guest.Dispose() }
    }

    function Open-IdentityLock {
        $programFiles = [Environment]::GetFolderPath('ProgramFiles')
        $directory = Join-Path $programFiles 'ClaudeVMStudio.Identity'
        $admins = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
        $system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
        $security = [Security.AccessControl.DirectorySecurity]::new()
        $security.SetOwner($admins)
        $security.SetAccessRuleProtection($true, $false)
        foreach ($sid in @($admins, $system)) {
            $security.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                $sid, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
        }
        if ((Get-Item -LiteralPath $programFiles -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'FILE_INVALID'
        }
        $null = [IO.Directory]::CreateDirectory($directory, $security)
        $lockPath = Join-Path $directory 'identity.lock'
        foreach ($path in @($directory, $lockPath)) {
            try { $entry = Get-Item -LiteralPath $path -Force }
            catch [System.Management.Automation.ItemNotFoundException] { continue }
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'FILE_INVALID' }
            $acl = Get-Acl -LiteralPath $path
            if ($acl.GetOwner([Security.Principal.SecurityIdentifier]) -notin @($admins, $system)) { throw 'FILE_INVALID' }
            foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
                $bits = [BitConverter]::ToUInt32([BitConverter]::GetBytes([int]$rule.FileSystemRights.value__), 0)
                if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference -notin @($admins, $system) -and
                    ($bits -band [uint32]0x520d0156)) { throw 'FILE_INVALID' }
            }
        }
        $timer = [Diagnostics.Stopwatch]::StartNew()
        do {
            try { return [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None) }
            catch [IO.IOException] {
                $failure = $_.Exception
                if ($failure.InnerException -is [IO.IOException]) { $failure = $failure.InnerException }
                if (($failure.HResult -band 0xffff) -notin @(32, 33)) { throw }
                Start-Sleep -Milliseconds 50
            }
        } while ($timer.ElapsedMilliseconds -lt 2000)
        throw 'IDENTITY_BUSY'
    }

    $guard = $null
    try {
        if ($request.Apply) { $guard = Open-IdentityLock }
        Import-SystemHyperVModule
        $vm = Get-TargetVm
        $adapter = Get-TargetAdapter $vm
        $collisions = Get-Collisions $vm $adapter
        $requestedMac = if ($request.Mac) { Convert-Mac $request.Mac $request.RenameGuest } else { '' }
        if ($request.RenameGuest) {
            if ($adapter.DynamicMacAddressEnabled -ne $false) { throw 'STATIC_MAC_REQUIRED' }
            $existingMac = Convert-Mac $adapter.MacAddress $true
            if ($requestedMac -and $requestedMac -ne $existingMac) { throw 'STATIC_MAC_REQUIRED' }
            $requestedMac = $existingMac
        }
        if ($request.Hostname -and $request.Hostname -cnotmatch '^DESKTOP-[0-9A-Z]{7}$') {
            throw 'HOSTNAME_INVALID'
        }
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        try {
            $mac = Select-UniqueValue $requestedMac $collisions.Macs ${function:New-CryptoMac} $rng
            $hostname = Select-UniqueValue $request.Hostname $collisions.Names ${function:New-CryptoHostname} $rng
        } finally { $rng.Dispose() }

        $expectedState = if ($request.RenameGuest) { 'Running' } else { 'Off' }
        $status = 'proposed'
        if ($request.Apply) {
            $credential = $null
            if ($request.RenameGuest) {
                $credentialPath = Get-LocalInputFile $request.CredentialFile 65536 $false
                $credential = Import-Clixml -LiteralPath $credentialPath
                if ($credential -isnot [PSCredential]) { throw 'GUEST_UNAVAILABLE' }
            }
            $current = Get-TargetVm
            $currentAdapter = Get-TargetAdapter $current
            if ($current.Id -ne $vm.Id -or $currentAdapter.Id -ne $adapter.Id) { throw 'BINDING_CHANGED' }
            $collisions = Get-Collisions $current $currentAdapter
            if ($collisions.Macs.Contains($mac) -or $collisions.Names.Contains($hostname)) { throw 'IDENTITY_COLLISION' }
            $current = Get-VM -Id $vm.Id
            $currentAdapter = Get-TargetAdapter $current
            if ($currentAdapter.Id -ne $adapter.Id) { throw 'BINDING_CHANGED' }
            if ($current.State -ne $expectedState) { throw 'VM_STATE_INVALID' }
            if ($request.RenameGuest) {
                if ($currentAdapter.DynamicMacAddressEnabled -ne $false -or $currentAdapter.MacAddress -ne $mac) {
                    throw 'STATIC_MAC_REQUIRED'
                }
                if (!(Invoke-GuestIdentity $vm.Id $credential 'rename' $hostname)) { throw 'HOSTNAME_READBACK_FAILED' }
                $status = 'pending_reboot'
                if ($request.RebootGuest) {
                    if (!(Invoke-GuestIdentity $vm.Id $credential 'reboot' $hostname)) { throw 'GUEST_UNAVAILABLE' }
                    Start-Sleep -Seconds 6
                    $rebootDeadline = [Diagnostics.Stopwatch]::StartNew()
                    do {
                        try { $verified = Invoke-GuestIdentity $vm.Id $credential 'read' $hostname }
                        catch { $verified = $false }
                        if (!$verified) { Start-Sleep -Seconds 2 }
                    } while (!$verified -and $rebootDeadline.Elapsed.TotalSeconds -lt 55)
                    if (!$verified) { throw 'HOSTNAME_READBACK_FAILED' }
                    $status = 'verified'
                }
            } else {
                Set-VMNetworkAdapter -VMNetworkAdapter $currentAdapter -StaticMacAddress $mac
            }
            $readVm = Get-VM -Id $vm.Id
            $readNic = Get-TargetAdapter $readVm
            if ($readVm.Id -ne $vm.Id -or $readNic.Id -ne $adapter.Id -or
                $readNic.DynamicMacAddressEnabled -ne $false -or $readNic.MacAddress -ne $mac) {
                throw 'MAC_READBACK_FAILED'
            }
        }

        [ordered]@{
            dry_run = !$request.Apply
            state_ready = ($vm.State -eq $expectedState)
            guest_hostname_status = $status
            identity = [ordered]@{ vm_id = [string]$vm.Id; static_mac = $mac; guest_computer_name = $hostname }
        } | ConvertTo-Json -Depth 3 -Compress
    } finally {
        if ($guard) { $guard.Dispose() }
    }
}

$runner = [powershell]::Create()
$errors = @{
    HYPERV_UNAVAILABLE = 'The system Hyper-V module is unavailable.'
    FILE_INVALID = 'An input file is unavailable or unsafe.'
    CATALOG_INVALID = 'The selected profile catalog is invalid.'
    VM_NOT_UNIQUE = 'Select one local VM by exact name or ID.'
    ADAPTER_NOT_UNIQUE = 'Select one VM network adapter by exact name.'
    MAC_INVALID = 'Supply a locally administered unicast MAC.'
    HOSTNAME_INVALID = 'Use DESKTOP- followed by seven uppercase base-36 characters.'
    IDENTITY_COLLISION = 'A local adapter or catalog binding already uses the candidate identity.'
    IDENTITY_BUSY = 'Another identity apply is running.'
    BINDING_CHANGED = 'The VM or adapter selection changed during apply.'
    VM_STATE_INVALID = 'Static MAC assignment requires an Off VM. Guest rename requires a Running VM.'
    STATIC_MAC_REQUIRED = 'Guest rename requires the selected adapter to have the proposed static MAC.'
    GUEST_UNAVAILABLE = 'The guest operation could not be verified.'
    GUEST_TIMEOUT = 'PowerShell Direct exceeded its operation deadline.'
    HOSTNAME_READBACK_FAILED = 'The guest name could not be verified. Inspect the guest before retrying.'
    MAC_READBACK_FAILED = 'The VM or adapter readback did not match. Inspect the VM before retrying.'
}
try {
    $null = $runner.AddScript($identityWorker.ToString()).AddArgument($request).AddArgument($system32)
    $timeoutMs = if ($Apply -and $RebootGuest) { 120000 } else { 30000 }
    $pending = $runner.BeginInvoke()
    if (!$pending.AsyncWaitHandle.WaitOne($timeoutMs)) {
        $null = $runner.BeginStop($null, $null)
        throw 'Identity helper timed out. Inspect the VM before retrying an apply.'
    }
    $output = $runner.EndInvoke($pending)
    if ($runner.HadErrors -or $output.Count -ne 1) { throw 'HELPER_FAILED' }
    $output
} catch {
    $message = $null
    for ($cause = $_.Exception; $cause; $cause = $cause.InnerException) {
        if ($errors.ContainsKey($cause.Message)) { $message = $errors[$cause.Message]; break }
    }
    foreach ($record in $runner.Streams.Error) {
        if ($errors.ContainsKey($record.Exception.Message)) { $message = $errors[$record.Exception.Message]; break }
    }
    if (!$message -and $_.Exception.Message -like 'Identity helper timed out.*') { throw }
    if (!$message) { $message = 'The identity operation did not complete. Check the VM, permissions and input references.' }
    throw $message
} finally { $runner.Dispose() }
