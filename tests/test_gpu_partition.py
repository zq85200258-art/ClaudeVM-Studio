import base64
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[1] / "tools"
VM_ID = "00000000-0000-0000-0000-000000000001"

# Keep state and Hyper-V entirely in memory. Run the real selector inside its module.
FIXTURE = r"""
$ErrorActionPreference = 'Stop'
$direct = Import-Module ./VmDirect.psm1 -PassThru
$global:fixture = [pscustomobject]@{
    Name='vm-test-01'; Id=[guid]'__ID__'; Generation=2; State='Off'
    DynamicMemoryEnabled=$false; AutomaticCheckpointsEnabled=$false
    AutomaticStopAction='ShutDown'; CheckpointType='Production'
    GuestControlledCacheTypes=$false; LowMemoryMappedIoSpace=512MB; HighMemoryMappedIoSpace=4GB
}
& $direct {
    function script:Get-VM($Id) {
        if (!$Id -or $Id -eq $global:fixture.Id) { $global:fixture }
        if ($global:duplicate) { $global:fixture }
    }
}
$gpu = '\\?\PCI#VEN_TEST#SLOT0#{test}'
$adapters = @()
$events = [Collections.Generic.List[string]]::new()
$version = '1.0'
$package = 'nvtest.inf_amd64_test'
function Test-IsElevatedSession { $true }
function Get-VMHostPartitionableGpu {
    [pscustomobject]@{Name=$gpu}
    if ($multiple) { [pscustomobject]@{Name='gpu-two'} }
}
function Get-VMSnapshot($VM) { if ($snapshot) { 'checkpoint' } }
function Get-VMGpuPartitionAdapter($VM) { $script:adapters }
function Set-VM($VM,$LowMemoryMappedIoSpace,$HighMemoryMappedIoSpace,$GuestControlledCacheTypes,
                $AutomaticCheckpointsEnabled,$CheckpointType,$AutomaticStopAction) {
    $events.Add('set')
    if ($ignoreSet) { return }
    foreach ($key in $PSBoundParameters.Keys) {
        if ($key -ne 'VM') { $VM.$key = $PSBoundParameters[$key] }
    }
}
function Add-VMGpuPartitionAdapter($VM,$InstancePath,[switch]$Passthru) {
    $events.Add('add')
    $script:adapters += [pscustomobject]@{ Id='managed'; InstancePath=$InstancePath }
    if ($Passthru) { $script:adapters[-1] }
}
function Remove-VMGpuPartitionAdapter($VMGpuPartitionAdapter,$Confirm) {
    $events.Add('remove')
    $script:adapters = @($script:adapters | Where-Object { $_.Id -ne $VMGpuPartitionAdapter.Id })
}
function Get-CimInstance($ClassName,$Filter) {
    if ($ClassName -ne 'Win32_PnPSignedDriver') { throw 'Unexpected query' }
    foreach ($slot in 'SLOT1','SLOT0') {
        [pscustomobject]@{ DeviceID="PCI\VEN_TEST\$slot"; DriverProviderName='NVIDIA'
            DriverVersion=$version; InfName=if ($slot -eq 'SLOT0') {'oem7.inf'} else {'oem8.inf'} }
    }
}
function Open-BoundedVmSession($VmId,$Credential) { $events.Add('open'); 'session' }
function Import-ProtectedVmCredential($CredentialFile) { 'fixture' }
function Close-BoundedVmSession($Session) { if ($Session) { $events.Add('close') } }
function Invoke-BoundedVmCommand($Session,$ScriptBlock,$ArgumentList) {
    if ($timeoutTransfer) { throw 'GUEST_TIMEOUT' }
    if ($Session -ne 'session' -or $ArgumentList[0] -ne $package -or $ArgumentList[1] -or
        $ScriptBlock.ToString() -notmatch 'nv-vk64.json') { throw 'unexpected guest command' }
    $events.Add('register')
}
function Test-FixtureProbe($Session) {
    if ($Session -ne 'session') { throw 'probe session' }
    $events.Add('probe')
    '{"ok":true}'
}
class MemoryState {
    static [string]$Data
    static [bool]Exists([string]$path) {
        if ($path.EndsWith('.json')) { return !![MemoryState]::Data }
        return $path.ToLowerInvariant().EndsWith('\system32\nvapi64.dll') -or $path.Contains('\FileRepository\')
    }
    static [string]ReadAllText([string]$path) { return [MemoryState]::Data }
    static [void]WriteAllText([string]$path,[string]$data) { [MemoryState]::Data = $data }
    static [void]Replace($src,$dest,$backup) {}
    static [void]Move($src,$dest) {}
    static [void]CreateDirectory($path) {}
}
$source = [IO.File]::ReadAllText((Resolve-Path ./Sync-VmGpuPartition.ps1))
$source = $source.Replace("& (Join-Path `$PSScriptRoot 'Test-GuestGpu.ps1')", 'Test-FixtureProbe')
$source = $source -replace '(?m)^\$direct = Import-Module .+$',''
$source = $source.Replace('[IO.File]::','[MemoryState]::').Replace('[IO.Directory]::','[MemoryState]::')
$mock = @'
function Resolve-StoreInf($inf) {
    if ($inf -notlike '*\INF\oem7.inf') { throw 'Wrong INF' }
    $events.Add('setupapi')
    Join-Path ([Environment]::SystemDirectory) "DriverStore\FileRepository\$package\nvtest.inf"
}
function Get-ChildItem($LiteralPath,[switch]$Force,[switch]$Recurse) {
    foreach ($name in 'nv-vk64.json','nvoptix.dll','nvoptix.bin','nvoglv64.dll','sub\driver.dll') {
        [pscustomobject]@{FullName="$LiteralPath\$name"; Name=$name; DirectoryName=$LiteralPath}
    }
}
if (!$timeoutTransfer) {
    function Send-DriverPayload($session,$payload) {
        $events.Add('transfer')
        $global:runtimeEntries = $payload.Runtime
    }
}
'@
$source = $source.Replace('if (!(Test-IsElevatedSession))', $mock + [Environment]::NewLine + 'if (!(Test-IsElevatedSession))')
$source = $source.Replace('![MemoryState]::Exists($inf)', '$false')
$sync = [scriptblock]::Create($source)
function Run-Sync {
    param([hashtable]$flags=@{})
    if (!$flags.VmId -and !$flags.VmName) { $flags.VmName = $fixture.Name }
    $json = & $sync @flags -StateRoot (Join-Path $PWD 'fixture-state')
    $script:plan = ConvertFrom-Json -InputObject $json
}
$drivers = @{SyncDrivers=$true; Apply=$true; CredentialFile='fixture.xml'}
$errorText = ''
try {
__BODY__
} catch { $errorText = $_.Exception.Message }
$state = if ([MemoryState]::Data) { ConvertFrom-Json -InputObject ([MemoryState]::Data) }
@{error=$errorText; events=$events.ToArray(); vm=$fixture; adapters=$adapters; plan=$plan; state=$state
    runtime=$runtimeEntries; state_written=[bool][MemoryState]::Data} |
    ConvertTo-Json -Depth 8 -Compress
"""


class GpuPartitionTests(unittest.TestCase):
    def powershell(self, script):
        exe = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        exe /= r"System32\WindowsPowerShell\v1.0\powershell.exe"
        if not exe.is_file():
            self.skipTest("Windows PowerShell 5.1 is required")
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        result = subprocess.run(
            [str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            cwd=TOOLS, capture_output=True, encoding="utf-8", errors="replace", timeout=25,
        )
        if result.returncode & 0xFFFFFFFF == 0xC0000142:
            self.skipTest("Windows PowerShell could not initialize in the sandbox")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def fixture(self, body, error=""):
        output = self.powershell(FIXTURE.replace("__ID__", VM_ID).replace("__BODY__", body))
        data = json.loads(output)
        self.assertEqual(data["error"], error, data)
        return data

    def test_dry_run_has_no_mutation(self):
        data = self.fixture("Run-Sync @{PrepareVm=$true}")
        self.assertTrue(data["plan"]["dry_run"])
        self.assertEqual(data["events"], [])
        self.assertFalse(data["state_written"])

    def test_exact_vm_binding(self):
        data = self.fixture("Run-Sync @{VmId=$fixture.Id}")
        self.assertEqual(data["plan"]["vm_id"], VM_ID)
        for name in ("vm*", "vm?", "vm["):
            self.fixture("Run-Sync @{VmName='" + name + "'}", "VM_SELECTOR_INVALID")
        self.fixture("Run-Sync @{VmName='missing'}", "VM_NOT_UNIQUE")
        self.fixture("Run-Sync @{VmName='VM-TEST-01'}")
        self.fixture("Run-Sync @{VmName=('vm-' + [char]0xad + 'test-01')}", "VM_NOT_UNIQUE")
        self.fixture("$global:duplicate=$true; Run-Sync", "VM_NOT_UNIQUE")

    def test_dynamic_write_checks_gpu_inside_mutex(self):
        from backend.adapters.hyperv import COMPUTE_LOCK, COMPUTE_UNLOCK, DYNAMIC_GPU_CHECK

        output = self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            $env:STUDIO_VM_ID = [guid]::NewGuid().ToString()
            function Get-VM($Id) { [pscustomobject]@{Id=$Id; State='Off'} }
            function Get-Command($Name, $Module) { $true }
            function Get-VMGpuPartitionAdapter($VM) { 'attached' }
            $vm = Get-VM $env:STUDIO_VM_ID
        """ + COMPUTE_LOCK + DYNAMIC_GPU_CHECK + "throw 'unexpected write'" + COMPUTE_UNLOCK)
        self.assertEqual(output, "GPU_REQUIRES_FIXED_MEMORY")

    def test_multiple_gpu_requires_selection(self):
        self.fixture("$multiple=$true; Run-Sync", "GPU_INSTANCE_PATH_REQUIRED")
        self.fixture("$multiple=$true; Run-Sync @{GpuInstancePath=$gpu}")

    def test_dynamic_memory_blocks_apply(self):
        data = self.fixture("$fixture.DynamicMemoryEnabled=$true; Run-Sync @{Apply=$true}", "FIXED_MEMORY_REQUIRED")
        self.assertEqual(data["events"], [])

    def test_existing_checkpoint_blocks_apply(self):
        data = self.fixture("$snapshot=$true; Run-Sync @{Apply=$true}", "CHECKPOINTS_PRESENT")
        self.assertEqual(data["events"], [])

    def test_mmio_never_decreases(self):
        data = self.fixture("$fixture.LowMemoryMappedIoSpace=2GB; $fixture.HighMemoryMappedIoSpace=64GB; Run-Sync @{Apply=$true}")
        self.assertEqual(data["vm"]["LowMemoryMappedIoSpace"], 2 << 30)
        self.assertEqual(data["vm"]["HighMemoryMappedIoSpace"], 64 << 30)
        self.assertTrue(data["vm"]["GuestControlledCacheTypes"])

    def test_matching_adapter_is_idempotent(self):
        data = self.fixture("Run-Sync @{Apply=$true}; Run-Sync @{Apply=$true}")
        self.assertEqual(data["events"], ["set", "add"])
        self.assertEqual(data["state"]["previous_vm_settings"]["HighMemoryMappedIoSpace"], 4 << 30)

    def test_adapter_save_failure_removes_new_adapter(self):
        data = self.fixture('''
            $sync = [scriptblock]::Create($source.Replace("Save-GpuState 'adapter_added'", "throw 'SAVE_FAILED'"))
            Run-Sync @{Apply=$true}
        ''', "SAVE_FAILED")
        self.assertEqual(data["events"], ["set", "add", "remove"])
        self.assertEqual(data["adapters"], [])

    def test_failed_restore_keeps_recovery_state(self):
        data = self.fixture("""
            $fixture.HighMemoryMappedIoSpace=32GB
            $fixture.GuestControlledCacheTypes=$true
            Run-Sync @{Apply=$true}
            $ignoreSet=$true
            Run-Sync @{Apply=$true; Remove=$true}
        """, "VM_READBACK_FAILED LowMemoryMappedIoSpace")
        self.assertEqual(data["state"]["previous_vm_settings"]["LowMemoryMappedIoSpace"], 512 << 20)
        self.assertEqual(data["state"]["last_successful_stage"], "configured")

    def test_foreign_adapter_is_preserved(self):
        data = self.fixture("""
            $adapters = @([pscustomobject]@{Id='foreign'; InstancePath='other'})
            Run-Sync @{Apply=$true}
        """, "FOREIGN_ADAPTER")
        self.assertEqual(data["events"], [])
        self.assertEqual(data["adapters"][0]["Id"], "foreign")
        data = self.fixture("""
            $adapters = @([pscustomobject]@{Id='existing'; InstancePath=$gpu})
            Run-Sync @{Apply=$true}
            Run-Sync @{Apply=$true; Remove=$true}
        """)
        self.assertEqual(data["events"], ["set", "set"])
        self.assertEqual(data["adapters"][0]["Id"], "existing")

    def test_preflight_blocks_unsafe_mutation(self):
        for setup, error in (
            ("$fixture.State='Saved'", "VM_STATE_INVALID"),
            ("$fixture.State='Paused'", "VM_STATE_INVALID"),
            ("$fixture.State='Starting'", "VM_STATE_INVALID"),
            ("$fixture.Generation=1", "GENERATION_2_REQUIRED"),
            ("$fixture.AutomaticStopAction='Save'", "PREPARE_VM_REQUIRED"),
            ("function Get-VMHostPartitionableGpu {}", "GPU_NOT_PARTITIONABLE"),
            ("function Test-IsElevatedSession { $false }", "ELEVATION_REQUIRED"),
        ):
            with self.subTest(setup=setup):
                data = self.fixture(setup + "; Run-Sync @{Apply=$true}", error)
                self.assertFalse(data["state_written"])
                self.assertEqual(data["events"], [])

    def test_credentials_reject_unsafe_paths(self):
        output = self.powershell(r"""
            Import-Module ./VmDirect.psm1
            foreach ($path in '\\server-test\share\test.xml','\\?\C:\test.xml','\\.\C:\test.xml','test.txt') {
                try { Import-ProtectedVmCredential -CredentialFile $path }
                catch { $_.Exception.Message }
            }
        """)
        self.assertEqual(output.splitlines(), ["FILE_INVALID"] * 4)

    def test_remove_restores_managed_settings(self):
        data = self.fixture("""
            $fixture.AutomaticCheckpointsEnabled=$true
            $fixture.AutomaticStopAction='Save'
            Run-Sync @{Apply=$true; PrepareVm=$true}
            $adapters += [pscustomobject]@{Id='foreign'; InstancePath=$gpu}
            Run-Sync @{Apply=$true; Remove=$true}
        """)
        self.assertEqual(data["events"], ["set", "add", "remove", "set"])
        self.assertEqual([a["Id"] for a in data["adapters"]], ["foreign"])
        vm = data["vm"]
        self.assertEqual(vm["HighMemoryMappedIoSpace"], 4 << 30)
        self.assertEqual(vm["LowMemoryMappedIoSpace"], 512 << 20)
        self.assertFalse(vm["GuestControlledCacheTypes"])
        self.assertTrue(vm["AutomaticCheckpointsEnabled"])
        self.assertEqual(vm["CheckpointType"], "Production")
        self.assertEqual(vm["AutomaticStopAction"], "Save")

    def test_active_driver_package_selection(self):
        data = self.fixture("Run-Sync @{Apply=$true}; $fixture.State='Running'; Run-Sync $drivers")
        self.assertEqual(data["state"]["driver_package"], "nvtest.inf_amd64_test")
        expected = {
            "nvapi64.dll": "nvapi64.dll", "nvcuda.dll": "nvcuda_loader64.dll",
            "nvEncodeAPI64.dll": "nvEncodeAPI64.dll", "nvcuvid.dll": "nvcuvid64.dll",
            "nvofapi64.dll": "nvofapi64.dll", "nvml.dll": "nvml_loader.dll",
            "nvidia-smi.exe": "nvidia-smi.exe", "nvinfo.pb": "nvinfo.pb",
            "OpenCL.dll": "OpenCL64.dll", "vulkan-1.dll": "vulkan-1-x64.dll",
            "vulkaninfo.exe": "vulkaninfo-x64.exe",
        }
        sources = {e["TargetName"]: e["Source"] for e in data["runtime"]}
        self.assertEqual({k: Path(v).name for k, v in sources.items()}, expected)
        self.assertTrue(sources["nvapi64.dll"].lower().endswith(r"\system32\nvapi64.dll"))
        package = Path("HostDriverStore/FileRepository/nvtest.inf_amd64_test")
        files = ["nv-vk64.json", "nvoptix.dll", "nvoptix.bin", "nvoglv64.dll", "sub/driver.dll"]
        self.assertCountEqual(data["state"]["managed_files"], list(expected) + [str(package / f) for f in files])
        self.assertEqual(data["events"][-4:], ["setupapi", "open", "transfer", "close"])

    def test_native_locale_staging_and_timeouts(self):
        script = (TOOLS / "Sync-VmGpuPartition.ps1").read_text(encoding="utf-8")
        self.assertIn("IntPtr locale", script)
        self.assertIn("SetupGetInfDriverStoreLocationW($inf, [IntPtr]::Zero, [IntPtr]::Zero,", script)
        self.assertIn("Invoke-DirectPipeline $pipeline 1800", script)
        self.assertIn("-TimeoutSec 300 -ArgumentList $stage,$payload.Package", script)
        output = self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            $source = [IO.File]::ReadAllText((Resolve-Path ./Sync-VmGpuPartition.ps1))
            $start = $source.IndexOf('$copy = {')
            . ([scriptblock]::Create($source.Substring($start, $source.IndexOf('$null = $runner.AddScript', $start) - $start)))
            function Copy-Item($LiteralPath, $Destination, $ToSession, [switch]$Force, [switch]$Recurse) {
                if ($ToSession -ne 'fixture') { throw 'session' }
                if ($Recurse -and $Destination -eq $stage) { return $LiteralPath }
                if ($Destination -ne (Join-Path $stage 'vulkan-1.dll')) { throw 'staging name' }
                $LiteralPath
            }
            $payload = @{Directory='package'; Runtime=@(@{Source='vulkan-1-x64.dll'; TargetName='vulkan-1.dll'})}
            & $copy 'fixture' $payload (Join-Path $PWD 'stage')
        """)
        self.assertEqual(output.splitlines(), ["package", "vulkan-1-x64.dll"])

    def test_driver_update_requires_resync(self):
        data = self.fixture("""
            Run-Sync @{Apply=$true}
            $fixture.State='Running'
            Run-Sync $drivers
            Run-Sync $drivers
            $old = ConvertFrom-Json -InputObject ([MemoryState]::Data)
            $old.managed_files = @('nvoptix.dll')
            [MemoryState]::Data = $old | ConvertTo-Json -Depth 6
            Run-Sync $drivers
            $version='2.0'
            Run-Sync $drivers
            $package='nvtest.inf_amd64_other'
            Run-Sync $drivers
        """)
        self.assertEqual(data["events"].count("transfer"), 4)
        self.assertEqual(data["state"]["driver_version"], "2.0")
        self.assertEqual(data["state"]["driver_package"], "nvtest.inf_amd64_other")

    def test_unchanged_registers_without_transfer(self):
        data = self.fixture("""
            Run-Sync @{Apply=$true}
            $fixture.State='Running'
            Run-Sync $drivers
            Run-Sync $drivers
            $drivers.Probe=$true
            Run-Sync $drivers
        """)
        self.assertEqual(data["plan"]["driver_sync"], "unchanged")
        self.assertTrue(data["plan"]["probe"]["ok"])
        self.assertEqual(data["events"].count("transfer"), 1)
        self.assertEqual(data["events"][-9:], [
            "setupapi", "open", "register", "close",
            "setupapi", "open", "register", "probe", "close"])

    def test_force_resync(self):
        data = self.fixture("""
            Run-Sync @{Apply=$true}
            $fixture.State='Running'
            Run-Sync $drivers
            Run-Sync $drivers
            Run-Sync @{SyncDrivers=$true; Force=$true}
            if ($plan.driver_sync -ne 'required') { throw 'force preview' }
            $drivers.Force=$true
            Run-Sync $drivers
        """)
        self.assertEqual(data["events"].count("transfer"), 2)
        self.assertEqual(data["plan"]["driver_sync"], "synced")

    def test_guest_replacement_and_flush(self):
        with tempfile.TemporaryDirectory(dir=TOOLS) as root:
            output = self.powershell(r"""
                $ErrorActionPreference = 'Stop'
                $sandbox = '__ROOT__'
                $text = [IO.File]::ReadAllText((Resolve-Path ./Sync-VmGpuPartition.ps1))
                $start = $text.IndexOf('function Register-GuestVulkanIcd')
                $helper = $text.Substring($start, $text.IndexOf('function Send-DriverPayload') - $start)
                . ([scriptblock]::Create($helper.Replace('[Environment]::SystemDirectory', '$sandbox')))
                class VmIcdRegistry {
                    static [bool] Exists([string]$path) { return $path -notlike '*\Drivers' }
                }
                function Invoke-BoundedVmCommand($Session,$ScriptBlock,$ArgumentList) {
                    & $ScriptBlock @ArgumentList
                }
                $target = 'HKLM:\SOFTWARE\Khronos\Vulkan\Drivers'
                function Get-CimInstance {}
                $repo = "$sandbox\HostDriverStore\FileRepository"
                $current = "$repo\package\nv-vk64.json"
                $old = "$repo\nv_dispi.inf_old\nv-vk64.json".ToUpperInvariant()
                $external = "$sandbox\DriverStore\FileRepository\nvtest\nv-vk64.json"
                $other = "$repo\nv_other\keep.json"
                $values = @{$old='DWord'; $external='DWord'; $other='DWord'}
                $registry = [pscustomobject]@{}
                $registry | Add-Member ScriptMethod GetValueNames { @($values.Keys) }
                $registry | Add-Member ScriptMethod GetValueKind { param($n) $values[$n] }
                $registry | Add-Member ScriptMethod Dispose {}
                function New-Item($Path,[switch]$Force) {
                    if ($Path -ne $target -or !$Force) { throw 'create key' }
                }
                function Get-Item($LiteralPath,[switch]$Force) {
                    if ($LiteralPath -eq $target) { return $registry }
                    Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath -Force
                }
                function Remove-ItemProperty($LiteralPath,$Name) {
                    if (!$values[$current] -or $LiteralPath -ne $target -or $Name -ne $old) { throw 'unexpected prune' }
                    $values.Remove($Name)
                }
                function New-ItemProperty($LiteralPath,$Name,$PropertyType,$Value,[switch]$Force) {
                    if ($LiteralPath -ne $target -or $Name -ne $current -or $PropertyType -ne 'DWord' -or
                        $Value -ne 0 -or !$Force -or ![IO.File]::Exists($current)) { throw 'registration' }
                    $values[$Name] = $PropertyType
                }
                Register-GuestVulkanIcd fixture package
                if (!$values.ContainsKey($old) -or $values.Count -ne 3) { throw 'prune' }
                $values[$old] = 'DWord'
                $start = $text.IndexOf('param($stage, $package, $expected)')
                $body = $text.Substring($start, $text.IndexOf('} finally', $start) - $start)
                $payload = @{Package='package'}
                $body = $body.Replace('param($stage, $package, $expected)', 'param($stage, $package, $expected) & {')
                $body = $body.Replace('[Environment]::SystemDirectory', '$sandbox')
                if ($body -notmatch '\$system = \$sandbox') { throw 'unsafe fixture' }
                $install = [scriptblock]::Create($body.Replace(
                    '[IO.File]::Replace($source, $dest, [NullString]::Value)',
                    'throw [IO.IOException]::new("fixture", $failure)'))
                $stage = Join-Path $sandbox 'stage'
                $null = [IO.Directory]::CreateDirectory("$stage\package")
                function Write-VolumeCache($DriveLetter) {
                    if ($values[$current] -ne 'DWord' -or $values.ContainsKey($old) -or
                        !$values[$external] -or !$values[$other]) { throw 'registry before flush' }
                    if ($DriveLetter -ne $sandbox[0].ToString() -or
                        [IO.File]::ReadAllText("$sandbox\runtime") -ne 'new' -or
                        !(Test-Path $current)) { throw 'flush order' }
                    Write-Host 'flush'
                }
                foreach ($failure in 1392,1179,32,33,1224,5) {
                    [IO.File]::WriteAllText("$stage\package\nv-vk64.json", '{}')
                    [IO.File]::WriteAllText("$stage\runtime", 'new')
                    [IO.File]::WriteAllText("$sandbox\runtime", 'old')
                    $manifest = @('HostDriverStore\FileRepository\package\nv-vk64.json','RUNTIME')
                    try { & $install $stage package @($manifest[0], 'wrong'); throw 'accepted substitution' }
                    catch { if ($_.Exception.Message -ne 'INCOMPLETE_TRANSFER') { throw } }
                    try { & $install $stage package $manifest } catch { $_.Exception.Message }
                }
            """.replace("__ROOT__", root.replace("'", "''")))
        self.assertEqual(output.splitlines(), ["flush"] * 2 + ["REBOOT_REQUIRED"] * 3 + ["fixture"])

    def test_guest_display_class_registration(self):
        with tempfile.TemporaryDirectory(dir=TOOLS) as root:
            output = self.powershell(r"""
                $ErrorActionPreference = 'Stop'
                $sandbox = '__ROOT__'
                $text = [IO.File]::ReadAllText((Resolve-Path ./Sync-VmGpuPartition.ps1))
                $start = $text.IndexOf('function Register-GuestVulkanIcd')
                $helper = $text.Substring($start, $text.IndexOf('function Send-DriverPayload') - $start)
                . ([scriptblock]::Create($helper.Replace('[Environment]::SystemDirectory', '$sandbox')))
                class VmIcdRegistry {
                    static [string] $link
                    static [string] $missing
                    static [bool] Exists([string]$path) {
                        if ($path -eq [VmIcdRegistry]::link) { throw 'INVALID_DESTINATION' }
                        return $path -ne [VmIcdRegistry]::missing
                    }
                }
                function Invoke-BoundedVmCommand($Session,$ScriptBlock,$ArgumentList) {
                    & $ScriptBlock @ArgumentList
                }
                $base = 'SYSTEM\CurrentControlSet'
                $pnp = 'PCI\VEN_1414&DEV_008E&SUBSYS_00000000\1'
                $guid = '{4d36e968-e325-11ce-bfc1-08002be10318}'
                $valid = "$guid\0001"
                $binding = $valid.ToUpperInvariant()
                $folder = "$sandbox\HostDriverStore\FileRepository\package"
                $null = [IO.Directory]::CreateDirectory($folder)
                $manifest = "$folder\nv-vk64.json"
                $library = "$folder\nvoglv64.dll"
                $writes = @{}
                function Get-CimInstance($ClassName,$Filter) {
                    if ($ClassName -ne 'Win32_PnPEntity' -or $Filter -ne "PNPClass='Display'") { throw 'query' }
                    [pscustomobject]@{PNPDeviceID='PCI\VEN_1414&DEV_5353\1'}
                    [pscustomobject]@{PNPDeviceID=$pnp}
                }
                function Get-ItemProperty($LiteralPath,$Name) {
                    if ($LiteralPath -ne "HKLM:\$base\Enum\$pnp" -or $Name -ne 'Driver') { throw 'enum' }
                    [pscustomobject]@{Driver=$binding}
                }
                function Get-Item($LiteralPath,[switch]$Force) {
                    if ($LiteralPath -eq 'HKLM:\SOFTWARE\Khronos\Vulkan\Drivers') {
                        $registry = [pscustomobject]@{}
                        $registry | Add-Member ScriptMethod GetValueNames {}
                        $registry | Add-Member ScriptMethod Dispose {}
                        return $registry
                    }
                    Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath -Force
                }
                function New-ItemProperty($LiteralPath,$Name,$PropertyType,$Value,[switch]$Force) {
                    if ($LiteralPath -eq 'HKLM:\SOFTWARE\Khronos\Vulkan\Drivers') { return }
                    if ($LiteralPath -ne "HKLM:\$base\Control\Class\$valid" -or !$Force) { throw 'class' }
                    if ($Name -eq 'OpenGLDriverName' -and
                        ($Value -isnot [string[]] -or $Value.Count -ne 1)) { throw 'array' }
                    $writes.Add($Name, "$PropertyType $Value")
                }
                [IO.File]::WriteAllText($library, '')
                Register-GuestVulkanIcd fixture package
                if ($writes.Count -ne 3) { throw 'OpenGL only' }
                $writes.Clear()
                [IO.File]::WriteAllText($manifest, '{}')
                Register-GuestVulkanIcd fixture package
                if ($writes.Count -ne 5 -or $writes.VulkanDriverName -ne "String $manifest" -or
                    $writes.VulkanImplicitLayers -ne "String $manifest" -or
                    $writes.OpenGLDriverName -ne "MultiString $library" -or
                    $writes.OpenGLFlags -ne 'DWord 3' -or $writes.OpenGLVersion -ne 'DWord 4096') { throw 'values' }
                $writes.Clear()
                function Assert-Rejected {
                    try { Register-GuestVulkanIcd fixture package; throw 'accepted' }
                    catch { if ($_.Exception.Message -notmatch 'INVALID_DESTINATION') { throw } }
                    if ($writes.Count) { throw 'unsafe write' }
                }
                foreach ($binding in "$guid\00010","$valid\..\0002",'{other}\0001',42) { Assert-Rejected }
                $binding = $valid
                foreach ($link in "Enum\$pnp",'Enum\PCI','Control\Class',"Control\Class\$valid") {
                    [VmIcdRegistry]::link = "$base\$link"
                    Assert-Rejected
                }
                [VmIcdRegistry]::link = ''
                [VmIcdRegistry]::missing = "$base\Control\Class\$valid"
                Assert-Rejected
                [VmIcdRegistry]::missing = ''
                $pnp += '\..\2'
                Assert-Rejected
                'ok'
            """.replace("__ROOT__", root.replace("'", "''")))
        self.assertEqual(output.strip(), "ok")

    def test_guest_transfer_timeout(self):
        data = self.fixture("""
            Run-Sync @{Apply=$true}
            $fixture.State='Running'
            $timeoutTransfer=$true
            Run-Sync $drivers
        """, "GUEST_TIMEOUT")
        self.assertEqual(data["events"][-1], "close")
        self.assertEqual(data["state"]["last_successful_stage"], "configured")
        output = self.powershell("""
            $module = Import-Module ./VmDirect.psm1 -PassThru
            & $module {
                $runner = [powershell]::Create()
                $null = $runner.AddScript('Start-Sleep -Seconds 60')
                try { Invoke-DirectPipeline $runner 1 } catch { $_.Exception.Message }
            }
        """)
        self.assertEqual(output, "GUEST_TIMEOUT")

    def test_probe_pnp_renderers(self):
        output = self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            $source = [IO.File]::ReadAllText((Resolve-Path ./Test-GuestGpu.ps1))
            $start = $source.IndexOf('function Record-Check')
            $pnp = [scriptblock]::Create($source.Substring($start, $source.IndexOf('try {', $source.IndexOf('PnP unavailable')) - $start))
            function Get-CimInstance($ClassName, $Filter) {
                if ($ClassName -ne 'Win32_PnPEntity' -or $Filter -ne "PNPClass='Display' OR PNPClass='ComputeAccelerator'") {
                    throw 'Unexpected query'
                }
                [pscustomobject]@{Name=$renderer; PNPDeviceID=$device; ConfigManagerErrorCode=0}
            }
            $device = 'PCI\test'
            foreach ($renderer in 'Microsoft Virtual Render Driver', 'Microsoft Virtual Compute Accelerator Driver',
                                  'Microsoft Basic Render Driver', 'Microsoft Hyper-V Video', 'Software CPU: Acme') {
                $checks = @{}
                & $pnp
                $checks.pnp.status
            }
            $renderer = 'Acme'
            foreach ($device in 'PCI\VEN_1414&DEV_008C\test','ROOT\test','SWD\REMOTEDISPLAYENUM\test') {
                $checks = @{}
                & $pnp
                $checks.pnp.status
            }
        """)
        self.assertEqual(output.splitlines(), ["pass", "pass"] + ["fail"] * 6)

    def test_probe_stderr(self):
        output = self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            $text = [IO.File]::ReadAllText((Resolve-Path ./Test-GuestGpu.ps1))
            $start = $text.IndexOf('function Invoke-ProbeProcess')
            . ([scriptblock]::Create($text.Substring($start, $text.IndexOf("Invoke-ProbeProcess 'nvenc'") - $start)))
            function Resolve-ProbeApplication { $env:ComSpec }
            function Record-Check($name, $status, $detail) { "$status $detail" }
            Invoke-ProbeProcess test cmd '/d /c "echo. >&2 & echo reason >&2 & echo more >&2 & exit /b 7"' 5
            Invoke-ProbeProcess test cmd ('/d /c "echo ' + ('x' * 200) + ' >&2 & exit /b 8"') 5
            Invoke-ProbeProcess test cmd '/d /c exit /b 9' 5
        """)
        self.assertEqual(output.splitlines(), ["fail exit 7 reason", "fail exit 8 " + "x" * 160, "fail exit 9"])

    def test_native_dx12(self):
        output = self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            $text = [IO.File]::ReadAllText((Resolve-Path ./Test-GuestGpu.ps1))
            $start = $text.IndexOf('using System;')
            Add-Type -TypeDefinition $text.Substring($start, $text.IndexOf("'@", $start) - $start)
            $type = [GuestGpuNative].GetNestedType('AdapterDesc1', 'NonPublic')
            [Runtime.InteropServices.Marshal]::OffsetOf($type, 'Flags').ToInt32()
            [Runtime.InteropServices.Marshal]::SizeOf([type]$type)
            $name = [GuestGpuNative]::Dx12()
            $name -is [string] -and $name -notmatch 'Microsoft Basic|Hyper-V Video|WARP'
        """)
        self.assertIn(output.splitlines(), (["304", "312", "True"], ["292", "296", "True"]))

    def test_probe_rejects_software_renderer(self):
        output = self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            Add-Type -TypeDefinition @'
public static class GuestGpuNative {
    public static string Dx12() { return ""; }
    public static int Cuda() { return 0; }
    public static string OpenGL() { return "GDI Generic"; }
    public static string Device = "llvmpipe";
    public static string Vulkan() {
        if (Device.StartsWith("!")) throw new System.Exception(Device.Substring(1));
        return Device;
    }
}
'@
            function Get-CimInstance {
                [pscustomobject]@{Name='Microsoft Basic Render Driver'; ConfigManagerErrorCode=0}
            }
            function Get-Command {}
            $env:ProgramFiles = $null
            ${env:ProgramFiles(x86)} = $null
            $env:SESSIONNAME='RDP-test'
            ./Test-GuestGpu.ps1 -SkipBlender
            . ./Test-GuestGpu.ps1
            & $probe 'Local'
            & $probe 'PSDirect'
            foreach ($device in 'RTX 5070 Ti','','!vkEnumeratePhysicalDevices','!VK_ERROR_INITIALIZATION_FAILED','!missing DLL','Software CPU: Acme') {
                [GuestGpuNative]::Device = $device
                foreach ($session in 'PSDirect','RDP','Local') { & $probe $session }
            }
        """)
        fast, data, local, direct, *cases = map(json.loads, output.splitlines())
        for mode in ("CUDA", "OPTIX", "EEVEE"):
            key = f"blender_{mode}"
            self.assertEqual(fast["checks"][key], {"status": "skip", "detail": "skipped (fast probe)"})
            self.assertNotEqual(data["checks"][key]["detail"], "skipped (fast probe)")
        self.assertEqual(direct["checks"]["Vulkan"]["status"], "fail")
        self.assertEqual(len(cases), 18)
        for i, case in enumerate(cases):
            check = case["checks"]["Vulkan"]
            if i < 3:
                self.assertEqual(check, {"status": "pass", "detail": "RTX 5070 Ti"})
            elif i < 12 and case["session"] == "PSDirect":
                self.assertEqual(check, {"status": "warn", "detail":
                    "Unavailable in PSDirect Session 0; verify in interactive RDP"})
            else:
                self.assertEqual(check["status"], "fail")
        self.assertEqual(local["checks"]["OpenGL"]["status"], "fail")
        self.assertEqual(direct["checks"]["OpenGL"], {
            "status": "warn", "detail": "GDI Generic (PSDirect Session 0)"})
        self.assertEqual(data["session"], "RDP")
        for key in ("dx12", "OpenGL", "Vulkan", "cuda", "pnp"):
            self.assertEqual(data["checks"][key]["status"], "fail")
        for key in ("nvenc", "blender_OPTIX", "blender_CUDA", "blender_EEVEE"):
            self.assertEqual(data["checks"][key]["status"], "skip")

    def test_blender_install_discovery(self):
        output = self.powershell(r"""
            Set-StrictMode -Version Latest
            $ErrorActionPreference = 'Stop'
            $source = [IO.File]::ReadAllText((Resolve-Path ./Test-GuestGpu.ps1))
            $start = $source.IndexOf('function Resolve-ProbeApplication')
            . ([scriptblock]::Create($source.Substring($start, $source.IndexOf('function Invoke-ProbeProcess') - $start)))
            function Get-Command {}
            $env:ProgramFiles = Join-Path $PWD 'apps'
            ${env:ProgramFiles(x86)} = Join-Path $PWD 'apps32'
            function Get-ChildItem($Path, [switch]$File) {
                if (!$File -or !$Path.EndsWith('Blender Foundation\Blender*\blender.exe')) { throw 'pattern' }
                if ($Path.StartsWith($env:ProgramFiles + '\')) {
                    [pscustomobject]@{Directory=@{Name='Blender 4.9'}; Attributes=0; FullName='old'}
                    [pscustomobject]@{Directory=@{Name='Blender 5.0'}; Attributes=1024; FullName='link'}
                } else {
                    [pscustomobject]@{Directory=@{Name='Blender 4.10'}; Attributes=0; FullName='new'}
                }
            }
            Resolve-ProbeApplication 'blender.exe'
            Resolve-ProbeApplication 'ffmpeg.exe'
        """)
        self.assertEqual(output, "new")

    def test_powershell_51_parser(self):
        self.powershell(r"""
            $ErrorActionPreference = 'Stop'
            if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1) { exit 1 }
            foreach ($file in 'VmDirect.psm1','Sync-VmGpuPartition.ps1','Test-GuestGpu.ps1') {
                $tokens = $null
                $errors = $null
                $ast = [System.Management.Automation.Language.Parser]::ParseFile(
                    (Resolve-Path $file).Path, [ref]$tokens, [ref]$errors)
                if ($errors.Count) { $errors | ForEach-Object { $_.Message }; exit 1 }
                foreach ($node in $ast.FindAll({
                    param($n)
                    $n -is [Management.Automation.Language.StringConstantExpressionAst] -and
                        $n.Value.StartsWith('using System;')
                }, $true)) { Add-Type -TypeDefinition $node.Value }
            }
        """)


if __name__ == "__main__":
    unittest.main()
