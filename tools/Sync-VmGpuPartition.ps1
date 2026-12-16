#Requires -Version 5.1
[CmdletBinding(DefaultParameterSetName = 'Name', PositionalBinding = $false)]
param(
    [Parameter(Mandatory, ParameterSetName = 'Name')][string]$VmName,
    [Parameter(Mandatory, ParameterSetName = 'Id')][string]$VmId,
    [switch]$Apply, [switch]$PrepareVm, [switch]$SyncDrivers, [switch]$Force, [switch]$Probe, [switch]$Remove,
    [string]$GpuInstancePath, [string]$CredentialFile,
    [string]$StateRoot = (Join-Path $env:ProgramData 'ClaudeVM-Studio\gpupv')
)
$ErrorActionPreference = 'Stop'
$direct = Import-Module (Join-Path $PSScriptRoot 'VmDirect.psm1') -PassThru

function Save-GpuState([string]$stage) {
    $state.last_successful_stage = $stage
    $null = [IO.Directory]::CreateDirectory($StateRoot)
    $temp = Join-Path $StateRoot ([guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temp, ($state | ConvertTo-Json -Depth 6))
        if ([IO.File]::Exists($file)) { [IO.File]::Replace($temp, $file, [NullString]::Value) }
        else { [IO.File]::Move($temp, $file) }
    } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}

function Confirm-GpuSettings($expected, $adapter, [switch]$Removed) {
    $current = Resolve-ExactLocalVm -VmId $id
    foreach ($key in $expected.Keys) {
        if ($current.$key -ne $expected[$key]) { throw "VM_READBACK_FAILED $key" }
    }
    if ($null -ne $adapter -and $adapter.id) {
        $found = @(Get-VMGpuPartitionAdapter -VM $current | Where-Object { $_.Id -eq $adapter.id })
        if ($Removed) {
            if ($found.Count) { throw 'ADAPTER_READBACK_FAILED' }
        } elseif ($found.Count -ne 1 -or $found[0].InstancePath -ne $adapter.path) {
            throw 'ADAPTER_READBACK_FAILED'
        }
    }
}

function Resolve-StoreInf([string]$inf) {
    if (!('VmStoreApi' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class VmStoreApi {
    [DllImport("setupapi.dll", CharSet=CharSet.Unicode, ExactSpelling=true, SetLastError=true)]
    public static extern bool SetupGetInfDriverStoreLocationW(string inf, IntPtr platform,
        IntPtr locale, StringBuilder result, uint capacity, out uint needed);
}
'@
    }
    $buffer = [Text.StringBuilder]::new(32768)
    [uint32]$needed = 0
    if (![VmStoreApi]::SetupGetInfDriverStoreLocationW($inf, [IntPtr]::Zero, [IntPtr]::Zero,
        $buffer, $buffer.Capacity, [ref]$needed)) { throw 'DRIVER_STORE_LOOKUP_FAILED' }
    return $buffer.ToString()
}

function Get-ActiveDriver($path) {
    # Device interface path -> exact PnP device instance, including the PCI slot.
    $device = ($path -replace '^\\\\\?\\', '' -replace '#\{.*$', '') -replace '#', '\'
    $drivers = @(Get-CimInstance -ClassName Win32_PnPSignedDriver -Filter "DeviceClass='DISPLAY'" |
        Where-Object { $_.DeviceID -eq $device -and $_.DriverProviderName -match 'NVIDIA' })
    if ($drivers.Count -ne 1 -or !$drivers[0].DriverVersion -or $drivers[0].InfName -notmatch '^oem\d+\.inf$') {
        throw 'ACTIVE_NVIDIA_DRIVER_REQUIRED'
    }
    return $drivers[0]
}

function Get-DriverPayload($driver) {
    $inf = Resolve-StoreInf (Join-Path $env:SystemRoot "INF\$($driver.InfName)")
    $directory = [IO.Path]::GetDirectoryName($inf)
    $package = [IO.Path]::GetFileName($directory)
    $system = [Environment]::SystemDirectory
    if ([IO.Path]::GetDirectoryName($directory) -ne (Join-Path $system 'DriverStore\FileRepository') -or
        $package -notmatch '^nv[\w.-]+\.inf_[\w.-]+$' -or ![IO.File]::Exists($inf)) {
        throw 'DRIVER_PACKAGE_INVALID'
    }
    # Guest System32 name -> alternate package filename from NVIDIA CopyFiles.
    $loaders = [ordered]@{
        'nvapi64.dll' = $null
        'nvcuda.dll' = 'nvcuda_loader64.dll'
        'nvEncodeAPI64.dll' = $null
        'nvcuvid.dll' = 'nvcuvid64.dll'
        'nvofapi64.dll' = $null
        'nvml.dll' = 'nvml_loader.dll'
        'nvidia-smi.exe' = $null
        'nvinfo.pb' = $null
        'OpenCL.dll' = 'OpenCL64.dll'
        'vulkan-1.dll' = 'vulkan-1-x64.dll'
        'vulkaninfo.exe' = 'vulkaninfo-x64.exe'
    }
    $runtime = foreach ($name in $loaders.Keys) {
        $source = Join-Path $system $name
        if (![IO.File]::Exists($source) -and $loaders[$name]) {
            $source = Join-Path $directory $loaders[$name]
        }
        if (![IO.File]::Exists($source)) { $source = Join-Path $directory $name }
        if ([IO.File]::Exists($source)) { @{ Source = $source; TargetName = $name } }
    }
    # Preserve the complete package layout, including Vulkan ICD manifests and libraries.
    $files = [Collections.Generic.List[string]]::new()
    foreach ($item in Get-ChildItem -LiteralPath $directory -Force -Recurse) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'DRIVER_PACKAGE_INVALID' }
        if (!$item.PSIsContainer) {
            $relative = $item.FullName.Substring($directory.Length)
            $files.Add("HostDriverStore\FileRepository\$package$relative")
        }
    }
    foreach ($entry in $runtime) { $files.Add($entry.TargetName) }
    return @{ Directory = $directory; Package = $package; Runtime = $runtime; Files = $files.ToArray() }
}

function Register-GuestVulkanIcd($session, $package, [switch]$Flush) {
    Invoke-BoundedVmCommand -Session $session -ArgumentList $package,([bool]$Flush) -ScriptBlock {
        param($package, $flush)
        $ErrorActionPreference = 'Stop'
        if (![Environment]::Is64BitProcess) { throw 'GUEST_X64_REQUIRED' }
        $system = [Environment]::SystemDirectory
        $icd = Join-Path $system "HostDriverStore\FileRepository\$package\nv-vk64.json"
        $ogl = Join-Path $system "HostDriverStore\FileRepository\$package\nvoglv64.dll"
        $prefix = Join-Path $system 'HostDriverStore\FileRepository\nv'
        for ($part = $icd; $part -ne $system; $part = [IO.Path]::GetDirectoryName($part)) {
            if (!$part -or ((Test-Path -LiteralPath $part) -and
                ((Get-Item -LiteralPath $part -Force).Attributes -band [IO.FileAttributes]::ReparsePoint))) {
                throw 'INVALID_DESTINATION'
            }
        }

        # The registry provider follows links. Inspect each key with REG_OPTION_OPEN_LINK.
        if (!('VmIcdRegistry' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32;
using Microsoft.Win32.SafeHandles;
public static class VmIcdRegistry {
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode)]
    static extern int RegOpenKeyEx(SafeRegistryHandle root, string path, int options, int access, out SafeRegistryHandle key);
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode)]
    static extern int RegQueryValueEx(SafeRegistryHandle key, string name, IntPtr reserved, out int type, IntPtr data, ref int size);
    public static bool Exists(string path) {
        SafeRegistryHandle key;
        int error = RegOpenKeyEx(Registry.LocalMachine.Handle, path, 8, 1, out key);
        if (error == 2) return false;
        if (error != 0) throw new Win32Exception(error);
        using (key) {
            int type, size = 0;
            error = RegQueryValueEx(key, "SymbolicLinkValue", IntPtr.Zero, out type, IntPtr.Zero, ref size);
            if (error == 2) return true;
            if (error != 0) throw new Win32Exception(error);
            if (type == 6) throw new InvalidOperationException("INVALID_DESTINATION");
            return true;
        }
    }
}
'@
        }
        if ((Test-Path -LiteralPath $ogl) -and
            ((Get-Item -LiteralPath $ogl -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'INVALID_DESTINATION'
        }
        $hasIcd = [IO.File]::Exists($icd)
        $hasOgl = [IO.File]::Exists($ogl)
        if ($hasIcd) {
            $path = ''
            foreach ($component in 'SOFTWARE','Khronos','Vulkan','Drivers') {
                $path = ($path + '\' + $component).TrimStart('\')
                $key = "HKLM:\$path"
                if (![VmIcdRegistry]::Exists($path)) {
                    New-Item -Path $key -Force | Out-Null
                }
            }
            New-ItemProperty -LiteralPath $key -Name $icd -PropertyType DWord -Value 0 -Force | Out-Null
            $drivers = Get-Item -LiteralPath $key
            try {
                foreach ($name in $drivers.GetValueNames()) {
                    if (![string]::Equals($name, $icd, [StringComparison]::OrdinalIgnoreCase) -and
                        $name.EndsWith('\nv-vk64.json', [StringComparison]::OrdinalIgnoreCase) -and
                        $name.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
                        $drivers.GetValueKind($name) -eq [Microsoft.Win32.RegistryValueKind]::DWord) {
                        Remove-ItemProperty -LiteralPath $key -Name $name
                    }
                }
            } finally { $drivers.Dispose() }
        }

        function Get-DisplayRegistryPath($relative) {
            # CurrentControlSet itself is the Windows-managed link to the active control set.
            $path = 'SYSTEM\CurrentControlSet'
            foreach ($component in $relative.Split('\')) {
                $path += "\$component"
                if (![VmIcdRegistry]::Exists($path)) { throw 'INVALID_DESTINATION' }
            }
            return "HKLM:\$path"
        }
        if ($hasIcd -or $hasOgl) {
            $devices = Get-CimInstance -ClassName Win32_PnPEntity -Filter "PNPClass='Display'" |
                Where-Object { $_.PNPDeviceID -like 'PCI\VEN_1414&DEV_008E*' }
            foreach ($device in $devices) {
                $id = $device.PNPDeviceID
                if ($id.Contains('..') -or $id -match '[/\x00]|(?:^|\\)\.?(?:\\|$)') {
                    throw 'INVALID_DESTINATION'
                }
                $enumKey = Get-DisplayRegistryPath "Enum\$id"
                $driver = (Get-ItemProperty -LiteralPath $enumKey -Name Driver).Driver
                if ($driver -isnot [string] -or
                    $driver -notmatch '^\{4d36e968-e325-11ce-bfc1-08002be10318\}\\[0-9]{4}\z') {
                    throw 'INVALID_DESTINATION'
                }
                $classKey = Get-DisplayRegistryPath "Control\Class\$driver"
                if ($hasIcd) {
                    New-ItemProperty -LiteralPath $classKey -Name VulkanDriverName -PropertyType String -Value $icd -Force | Out-Null
                    New-ItemProperty -LiteralPath $classKey -Name VulkanImplicitLayers -PropertyType String -Value $icd -Force | Out-Null
                }
                if ($hasOgl) {
                    New-ItemProperty -LiteralPath $classKey -Name OpenGLDriverName -PropertyType MultiString -Value ([string[]]@($ogl)) -Force | Out-Null
                    New-ItemProperty -LiteralPath $classKey -Name OpenGLFlags -PropertyType DWord -Value 3 -Force | Out-Null
                    New-ItemProperty -LiteralPath $classKey -Name OpenGLVersion -PropertyType DWord -Value 4096 -Force | Out-Null
                }
            }
        }
        if ($flush -and (Get-Command Write-VolumeCache -ErrorAction SilentlyContinue)) {
            Write-VolumeCache -DriveLetter $system.Substring(0, 1) -ErrorAction SilentlyContinue | Out-Null
        }
    }
}

function Send-DriverPayload($session, $payload) {
    $stage = Invoke-BoundedVmCommand -Session $session -ScriptBlock {
        $ErrorActionPreference = 'Stop'
        if (![Environment]::Is64BitProcess) { throw 'GUEST_X64_REQUIRED' }
        $system = [Environment]::SystemDirectory
        if ([IO.File]::GetAttributes($system) -band [IO.FileAttributes]::ReparsePoint) { throw 'INVALID_STAGE' }
        $path = Join-Path $system ('GpuPv-' + [guid]::NewGuid().ToString('N'))
        (New-Item -ItemType Directory -Path $path).FullName
    }
    if (!(@($stage).Count -eq 1 -and $stage -is [string])) { throw 'INVALID_STAGE' }
    $stage = [string]$stage
    if ($stage -notmatch '^[a-z]:\\[^:]+\\System32\\GpuPv-[a-f0-9]{32}$') { throw 'INVALID_STAGE' }
    try {
        $runner = [powershell]::Create()
        $copy = {
            param($session, $payload, $stage)
            $ErrorActionPreference = 'Stop'
            $ProgressPreference = 'SilentlyContinue'
            Copy-Item -LiteralPath $payload.Directory -Destination $stage -Force -Recurse -ToSession $session
            foreach ($entry in $payload.Runtime) {
                Copy-Item -LiteralPath $entry.Source -Destination (Join-Path $stage $entry.TargetName) -ToSession $session
            }
        }
        $null = $runner.AddScript($copy.ToString()).AddArgument($session).AddArgument($payload).AddArgument($stage)
        & $direct { param($pipeline) Invoke-DirectPipeline $pipeline 1800 } $runner
        Invoke-BoundedVmCommand -Session $session -TimeoutSec 300 -ArgumentList $stage,$payload.Package,$payload.Files -ScriptBlock {
            param($stage, $package, $expected)
            $ErrorActionPreference = 'Stop'
            $system = [Environment]::SystemDirectory
            if ([IO.Path]::GetDirectoryName($stage) -ine $system -or
                ([IO.File]::GetAttributes($system) -band [IO.FileAttributes]::ReparsePoint) -or
                ([IO.File]::GetAttributes($stage) -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'INVALID_STAGE'
            }
            $root = Join-Path $stage $package
            $repo = Join-Path $system "HostDriverStore\FileRepository\$package"
            function Install-StagedFile($source, $dest) {
                for ($part = $dest; $part -ne $system; $part = [IO.Path]::GetDirectoryName($part)) {
                    if (!$part) { throw 'INVALID_DESTINATION' }
                    if ((Test-Path -LiteralPath $part) -and
                        ((Get-Item -LiteralPath $part -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                        throw 'INVALID_DESTINATION'
                    }
                }
                $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest))
                try {
                    if ([IO.File]::Exists($dest)) {
                        try {
                            [IO.File]::Replace($source, $dest, [NullString]::Value)
                            return
                        } catch {
                            $code = $_.Exception.GetBaseException().HResult -band 65535
                            if ($code -notin 1392,1179) { throw }
                            Remove-Item -LiteralPath $dest -Force -ErrorAction Stop
                        }
                    }
                    [IO.File]::Move($source, $dest)
                } catch {
                    $code = $_.Exception.GetBaseException().HResult -band 65535
                    if ($code -in 32,33,1224) { throw 'REBOOT_REQUIRED' }
                    throw
                }
            }
            $remaining = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
            foreach ($path in $expected) {
                if (!$remaining.Add($path)) { throw 'INCOMPLETE_TRANSFER' }
            }
            $entries = @(Get-ChildItem -LiteralPath $stage -Force)
            foreach ($entry in $entries) {
                if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                    ($entry.PSIsContainer -and ![string]::Equals($entry.FullName, $root, [StringComparison]::OrdinalIgnoreCase))) {
                    throw 'INVALID_STAGE'
                }
            }
            $systemFiles = @($entries | Where-Object { !$_.PSIsContainer })
            $packageFiles = @(Get-ChildItem -LiteralPath $root -Recurse -Force | Where-Object {
                if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'INVALID_STAGE' }
                !$_.PSIsContainer
            })
            foreach ($item in $packageFiles) {
                $relative = "HostDriverStore\FileRepository\$package" + $item.FullName.Substring($root.Length)
                if (!$remaining.Remove($relative)) { throw 'INCOMPLETE_TRANSFER' }
            }
            foreach ($item in $systemFiles) {
                if (!$remaining.Remove($item.Name)) { throw 'INCOMPLETE_TRANSFER' }
            }
            if (!$packageFiles.Count -or $remaining.Count) { throw 'INCOMPLETE_TRANSFER' }
            foreach ($item in $packageFiles) {
                Install-StagedFile $item.FullName ($repo + $item.FullName.Substring($root.Length))
            }
            foreach ($item in $systemFiles) {
                Install-StagedFile $item.FullName (Join-Path $system $item.Name)
            }
        }
        Register-GuestVulkanIcd $session $payload.Package -Flush
    } finally {
        if ($session.State -eq 'Opened' -and $session.Availability -eq 'Available') {
            try {
                Invoke-BoundedVmCommand -Session $session -ArgumentList $stage -ScriptBlock {
                    param($stage)
                    $system = [Environment]::SystemDirectory
                    if ([IO.Path]::GetDirectoryName($stage) -ieq $system -and
                        !([IO.File]::GetAttributes($system) -band [IO.FileAttributes]::ReparsePoint) -and
                        !([IO.File]::GetAttributes($stage) -band [IO.FileAttributes]::ReparsePoint) -and
                        [IO.Path]::GetFileName($stage) -match '^GpuPv-[a-f0-9]{32}$') {
                        Remove-Item -LiteralPath $stage -Force -Recurse
                    }
                }
            } catch { Write-Warning 'Guest staging cleanup incomplete.' }
        }
    }
}

if (!(Test-IsElevatedSession)) { throw 'ELEVATION_REQUIRED' }
$guest = $SyncDrivers -or $Probe
if (($Remove -and ($guest -or $PrepareVm)) -or ($guest -and $PrepareVm)) { throw 'SEPARATE_VM_STAGES' }
if ($guest -and $Apply -and !$CredentialFile) { throw 'CREDENTIAL_REQUIRED' }
if ($VmName) { $vm = Resolve-ExactLocalVm -VmName $VmName }
else { $vm = Resolve-ExactLocalVm -VmId $VmId }
$id = ([guid]$vm.Id).ToString()
$guard = $null
$session = $null
try {
    if ($Apply) {
        $guard = Enter-VmOperationLock -VmId $id
        $vm = Resolve-ExactLocalVm -VmId $id
        if ($VmName -and ![string]::Equals($vm.Name, $VmName, [StringComparison]::OrdinalIgnoreCase)) { throw 'BINDING_CHANGED' }
    }
    if ($vm.Generation -ne 2) { throw 'GENERATION_2_REQUIRED' }
    if ($vm.State -notin 'Running','Off') { throw 'VM_STATE_INVALID' }
    if ($Apply -and !$guest -and $vm.State -ne 'Off') { throw 'VM_OFF_REQUIRED' }
    if ($Apply -and $guest -and $vm.State -ne 'Running') { throw 'VM_RUNNING_REQUIRED' }
    if (@(Get-VMSnapshot -VM $vm).Count) { throw 'CHECKPOINTS_PRESENT' }
    if (!$Remove) {
        if ($vm.DynamicMemoryEnabled) { throw 'FIXED_MEMORY_REQUIRED' }
        if (($vm.AutomaticCheckpointsEnabled -or $vm.AutomaticStopAction -eq 'Save') -and !$PrepareVm) {
            throw 'PREPARE_VM_REQUIRED'
        }
        if (!(Get-Command Get-VMHostPartitionableGpu -ErrorAction SilentlyContinue)) { throw 'GPU_PV_UNAVAILABLE' }
        $gpus = @(Get-VMHostPartitionableGpu)
        if (!$gpus.Count) { throw 'GPU_NOT_PARTITIONABLE' }
        if ($GpuInstancePath) { $gpus = @($gpus | Where-Object { $_.Name -eq $GpuInstancePath }) }
        if ($gpus.Count -ne 1 -or !$gpus[0].Name) { throw 'GPU_INSTANCE_PATH_REQUIRED' }
        $GpuInstancePath = $gpus[0].Name
    }
    $adapters = @(Get-VMGpuPartitionAdapter -VM $vm)
    $matching = @($adapters | Where-Object { $_.InstancePath -eq $GpuInstancePath })
    if (!$Remove -and ($matching.Count -ne $adapters.Count -or $matching.Count -gt 1)) {
        throw 'FOREIGN_ADAPTER'
    }
    if ($guest -and !$matching.Count) { throw 'ADAPTER_REQUIRED' }

    $StateRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($StateRoot)
    if ($StateRoot -notmatch '^[a-z]:\\[^:]+$') { throw 'INVALID_STATE_ROOT' }
    $file = Join-Path $StateRoot "$id.json"
    for ($part = $file; $part; $part = [IO.Path]::GetDirectoryName($part)) {
        if ((Test-Path -LiteralPath $part) -and
            ((Get-Item -LiteralPath $part -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'INVALID_STATE_ROOT'
        }
    }
    $keys = 'LowMemoryMappedIoSpace','HighMemoryMappedIoSpace','GuestControlledCacheTypes',
        'AutomaticCheckpointsEnabled','CheckpointType','AutomaticStopAction'
    $state = [pscustomobject]@{
        format_version = 1; vm_id = $id; driver_version = ''; driver_package = ''; published_inf = ''
        managed_files = @(); managed_adapter = $null; previous_vm_settings = $null
        last_successful_stage = 'none'
    }
    if ([IO.File]::Exists($file)) {
        $state = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($file))
        if ($state.format_version -ne 1 -or $state.vm_id -ne $id) { throw 'INVALID_STATE' }
    }
    $plan = [ordered]@{
        vm_id = $id; dry_run = !$Apply; gpu = $GpuInstancePath; add_adapter = !$Remove -and !$matching.Count
        remove_adapter = $false; settings = @{}; driver_sync = 'skip'; probe = [bool]$Probe
    }
    $owned = $state.managed_adapter
    if ($Remove) {
        if (!$state.previous_vm_settings) { throw 'NO_MANAGED_SETTINGS' }
        foreach ($key in $keys) {
            if ($null -eq $state.previous_vm_settings.$key) { throw 'INVALID_STATE' }
            $plan.settings[$key] = $state.previous_vm_settings.$key
        }
        $target = @($adapters | Where-Object { $null -ne $owned -and $owned.id -and $_.Id -eq $owned.id })
        if ($target.Count -gt 1 -or ($target.Count -and $target[0].InstancePath -ne $owned.path)) {
            throw 'ADAPTER_BINDING_CHANGED'
        }
        $plan.remove_adapter = [bool]$target.Count
        if ($Apply) {
            if ($target.Count) { Remove-VMGpuPartitionAdapter -VMGpuPartitionAdapter $target[0] -Confirm:$false }
            $restore = $plan.settings
            Set-VM -VM $vm @restore
            Confirm-GpuSettings $restore $owned -Removed
            $state.managed_adapter = $null
            $state.previous_vm_settings = $null
            Save-GpuState 'removed'
        }
    } elseif (!$guest) {
        $settings = @{
            LowMemoryMappedIoSpace = [Math]::Max([uint64]$vm.LowMemoryMappedIoSpace, [uint64]1GB)
            HighMemoryMappedIoSpace = [Math]::Max([uint64]$vm.HighMemoryMappedIoSpace, [uint64]32GB)
            GuestControlledCacheTypes = $true
        }
        if ($PrepareVm) {
            $settings.AutomaticCheckpointsEnabled = $false
            $settings.CheckpointType = 'Disabled'
            $settings.AutomaticStopAction = 'ShutDown'
        }
        $plan.settings = $settings
        if ($Apply) {
            if (!$state.previous_vm_settings) {
                $previous = @{}
                foreach ($key in $keys) { $previous[$key] = $vm.$key }
                $previous.CheckpointType = [string]$vm.CheckpointType
                $previous.AutomaticStopAction = [string]$vm.AutomaticStopAction
                $state.previous_vm_settings = $previous
                Save-GpuState 'snapshot'
            }
            if (@($settings.Keys | Where-Object { $vm.$_ -ne $settings[$_] }).Count) {
                Set-VM -VM $vm @settings
            }
            if (!$matching.Count) {
                $added = Add-VMGpuPartitionAdapter -VM $vm -InstancePath $GpuInstancePath -Passthru
                try {
                    if (!$added.Id -or $added.InstancePath -ne $GpuInstancePath) { throw 'ADAPTER_READBACK_FAILED' }
                    $state.managed_adapter = @{ id = [string]$added.Id; path = $GpuInstancePath }
                    Save-GpuState 'adapter_added'
                } catch {
                    Remove-VMGpuPartitionAdapter -VMGpuPartitionAdapter $added -Confirm:$false -ErrorAction SilentlyContinue
                    if (@(Get-VMGpuPartitionAdapter -VM $vm -ErrorAction Stop |
                        Where-Object { $_.Id -eq $added.Id }).Count) { throw 'ADAPTER_ROLLBACK_FAILED' }
                    throw
                }
                $expectedAdapter = $state.managed_adapter
            } else {
                $expectedAdapter = @{ id = $matching[0].Id; path = $GpuInstancePath }
            }
            Confirm-GpuSettings $settings $expectedAdapter
            Save-GpuState 'configured'
        }
    } else {
        if ($SyncDrivers) {
            $driver = Get-ActiveDriver $GpuInstancePath
            $plan.driver_sync = 'required'
            $plan.version = $driver.DriverVersion
            if (!$Force -and $state.driver_version -eq $driver.DriverVersion -and $state.published_inf -eq $driver.InfName -and
                $state.driver_package -and $state.managed_files.Count) { $plan.driver_sync = 'unchanged' }
            if ($Apply) {
                $payload = Get-DriverPayload $driver
                if ($state.driver_package -ne $payload.Package -or
                    $state.managed_files.Count -ne $payload.Files.Count -or
                    (Compare-Object $state.managed_files $payload.Files)) {
                    $plan.driver_sync = 'required'
                }
            }
        }
        if ($Apply) {
            $credential = Import-ProtectedVmCredential -CredentialFile $CredentialFile
            $session = Open-BoundedVmSession -VmId $id -Credential $credential
            if ($plan.driver_sync -eq 'required') {
                # A partial upgrade must not look like a valid install after a host rollback.
                $state.driver_version = ''
                Save-GpuState $state.last_successful_stage
                Send-DriverPayload $session $payload
                $state.driver_version = $driver.DriverVersion
                $state.driver_package = $payload.Package
                $state.published_inf = $driver.InfName
                $state.managed_files = $payload.Files
                Save-GpuState 'drivers'
                $plan.driver_sync = 'synced'
            } elseif ($plan.driver_sync -eq 'unchanged') {
                Register-GuestVulkanIcd $session $payload.Package
            }
            if ($Probe) {
                $json = & (Join-Path $PSScriptRoot 'Test-GuestGpu.ps1') -Session $session
                $plan.probe = ConvertFrom-Json -InputObject $json
            }
        }
    }
    $plan | ConvertTo-Json -Depth 9 -Compress
} finally {
    Close-BoundedVmSession $session
    if ($guard) { $guard.Dispose() }
}
