"""Bounded Hyper-V operations on the configured VM."""

import json
from time import monotonic, time

from ..common import BackendError, count, timestamp_or_none
from .windows import audit_powershell, powershell


LOAD_HYPERV = r"""
$moduleRoot = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\Modules\Hyper-V'
$manifest = Join-Path $moduleRoot 'Hyper-V.psd1'
if (-not [IO.File]::Exists($manifest)) {
    $manifest = Get-ChildItem -LiteralPath $moduleRoot -Directory |
        Where-Object { $_.Name -match '^[0-9]+(?:\.[0-9]+){1,3}$' } |
        Sort-Object { [version]$_.Name } -Descending |
        ForEach-Object { Join-Path $_.FullName 'Hyper-V.psd1' } |
        Where-Object { [IO.File]::Exists($_) } | Select-Object -First 1
}
if (-not $manifest) { throw 'System Hyper-V module unavailable' }
Import-Module -Name $manifest -ErrorAction Stop
"""

GET_VM = LOAD_HYPERV + r"""
if ($env:STUDIO_VM_ID) {
    $vm = Get-VM -Id ([Guid]$env:STUDIO_VM_ID)
} else {
    $vm = Get-VM | Where-Object { [string]::Equals($_.Name, $env:STUDIO_VM_NAME, [StringComparison]::OrdinalIgnoreCase) }
}
if (@($vm).Count -ne 1 -or $null -eq $vm) { throw 'VM unavailable' }
"""

OFF_ONLY = """if ($vm.State -ne 'Off') { throw 'VM must be off' }
"""

COMPUTE_LOCK = r"""
$mutex = [Threading.Mutex]::new($false, "Global\ClaudeVM-Studio-$($vm.Id)")
$held = $false
try {
    try { $held = $mutex.WaitOne(15000) }
    catch [Threading.AbandonedMutexException] { $held = $true }
    if (!$held) { throw 'VM operation busy' }
    $vm = Get-VM -Id $vm.Id -ErrorAction Stop
    if (!$env:STUDIO_VM_ID -and ![string]::Equals($vm.Name, $env:STUDIO_VM_NAME, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'VM binding changed'
    }
""" + OFF_ONLY

COMPUTE_UNLOCK = """
} finally {
    if ($held) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
"""

# The process wrapper discards stderr. Return only a known conflict marker.
DYNAMIC_GPU_CHECK = """
try {
    if (Get-Command -Name Get-VMGpuPartitionAdapter -Module Hyper-V -ErrorAction SilentlyContinue) {
        if (@(Get-VMGpuPartitionAdapter -VM $vm -ErrorAction Stop).Count -gt 0) {
            throw 'GPU partitions require fixed memory'
        }
    }
} catch {
    if ($_.Exception.Message -ne 'GPU partitions require fixed memory') { throw }
    return 'GPU_REQUIRES_FIXED_MEMORY'
}
"""

GPU_SAMPLE = """
$gpu = @{state='unknown'; adapter_count=$null}
try {
    if (Get-Command -Name Get-VMGpuPartitionAdapter -Module Hyper-V -ErrorAction SilentlyContinue) {
        $devices = @(Get-VMGpuPartitionAdapter -VM $vm -ErrorAction Stop)
        $gpu.adapter_count = $devices.Count
        if ($devices.Count -eq 0) { $gpu.state = 'detached' }
        elseif ($devices.Count -eq 1 -and $null -ne $devices[0]) { $gpu.state = 'attached' }
        else { $gpu.state = 'conflict' }
    } else { $gpu.state = 'unavailable' }
} catch {}
"""


def gpu_partition(sample=None):
    if not isinstance(sample, dict):
        return {"state": "unknown", "adapter_count": None}
    state, n = sample.get("state"), sample.get("adapter_count")
    if state in ("unknown", "unavailable") and n is None:
        return {"state": state, "adapter_count": None}
    if type(n) is not int or n < 0:
        return {"state": "conflict", "adapter_count": None}
    expected = {0: "detached", 1: "attached"}.get(n, "conflict")
    return {"state": expected if state == expected else "conflict", "adapter_count": n}


INSPECT = """
$system = $null
try {
    $cim = @{ClassName = 'Win32_OperatingSystem'; ErrorAction = 'Stop'}
    if ($env:STUDIO_COMPUTER -and
        $env:STUDIO_COMPUTER -notin @('.', 'localhost', $env:COMPUTERNAME)) {
        $cim.ComputerName = $env:STUDIO_COMPUTER
    }
    $system = Get-CimInstance @cim
} catch {}
[pscustomobject]@{
    name = $vm.Name
    state = [string]$vm.State
    uptime_sec = [long]$vm.Uptime.TotalSeconds
    cpu_count = [int]$vm.ProcessorCount
    dynamic_memory = [bool]$vm.DynamicMemoryEnabled
    memory_startup_mb = [long]($vm.MemoryStartup / 1MB)
    memory_assigned_mb = [long]($vm.MemoryAssigned / 1MB)
    memory_demand_mb = [long]($vm.MemoryDemand / 1MB)
    memory_min_mb = [long]($vm.MemoryMinimum / 1MB)
    memory_max_mb = [long]($vm.MemoryMaximum / 1MB)
    host_ram_free_mb = [long]($system.FreePhysicalMemory / 1KB)
    host_ram_total_mb = [long]($system.TotalVisibleMemorySize / 1KB)
} | ConvertTo-Json -Compress
"""

START = """
if ($vm.State -ne 'Running') { Start-VM -VM $vm | Out-Null }
"""
STOP = """
if ($vm.State -eq 'Running') { Stop-VM -VM $vm }
elseif ($vm.State -ne 'Off') { throw 'VM must be running or off' }
"""
METRICS = (
    "uptime_sec", "cpu_count", "memory_startup_mb", "memory_assigned_mb", "memory_demand_mb",
    "memory_min_mb", "memory_max_mb", "host_ram_free_mb", "host_ram_total_mb",
)
STATES = {"Running", "Off", "Starting", "Stopping", "Saved", "Paused"}


def vm_snapshot(config):
    return {
        "name": config["vm_name"],
        "state": "Unknown",
        **dict.fromkeys(METRICS, 0),
        "uptime_started_at": None,
        "dynamic_memory": False,
        "gpu_partition": gpu_partition(),
        "rdp_state": "disconnected",
        "rdp_resolution": "",
        "rdp_status_text": "Disconnected",
        "policies": {
            "clipboard_enabled": config["rdp"]["redirect_clipboard"],
            "drives_blocked": True,
            "timezone_redirection_blocked": True,
            "audio_capture_blocked": True,
        },
    }


class HyperVAdapter:
    def __init__(self, config):
        self.config = config

    def _run(self, script, *, timeout, **values):
        name = self.config["vm_name"]
        vm_id = self.config["vm_id"]
        if not vm_id and (not name or any(char in name for char in "*?[]")):
            raise BackendError("CONFIG_INVALID", "Configure a VM ID or exact VM name first.")
        return powershell(
            GET_VM + script,
            {
                "STUDIO_VM_NAME": name,
                "STUDIO_VM_ID": vm_id,
                "STUDIO_COMPUTER": self.config["computer_name"],
                **values,
            },
            timeout=timeout,
        )

    def audit_inspect(self, script, *, operation, deadline, vm_id="", **values):
        return audit_powershell(
            GET_VM + script,
            {"STUDIO_VM_NAME": self.config["vm_name"], "STUDIO_VM_ID": vm_id or self.config["vm_id"], **values},
            operation=operation, deadline=deadline,
        )

    @staticmethod
    def inventory(*, operation=None, deadline=None):
        """Read exact VM and static NIC bindings in one bounded local operation."""
        script = LOAD_HYPERV + """
            $inventory = @(Get-VM | ForEach-Object {
                $entry = $_
                $nics = @(Get-VMNetworkAdapter -VM $entry | Where-Object { -not $_.DynamicMacAddressEnabled } |
                    ForEach-Object { $_.MacAddress })
                [pscustomobject]@{vm_id=[string]$entry.Id; vm_name=$entry.Name; static_macs=$nics}
            })
            ConvertTo-Json -InputObject $inventory -Compress
            """
        raw = (powershell(script, {}, timeout=6) if operation is None else
               audit_powershell(script, operation=operation, deadline=deadline))
        try:
            rows = json.loads(raw)
            if not isinstance(rows, list) or not all(
                isinstance(row, dict) and isinstance(row.get("vm_id"), str) and row["vm_id"]
                and isinstance(row.get("vm_name"), str) and row["vm_name"]
                and isinstance(row.get("static_macs"), list)
                and all(isinstance(mac, str) for mac in row["static_macs"])
                for row in rows
            ):
                raise ValueError
            return rows
        except ValueError:
            raise BackendError("CONFIG_INVALID", "The local VM inventory could not be verified.") from None

    def resolve(self, inventory):
        name = self.config["vm_name"].casefold()
        vm_id = self.config["vm_id"].casefold()
        by_name = [vm for vm in inventory if vm["vm_name"].casefold() == name] if name else []
        matches = [vm for vm in inventory if vm["vm_id"].casefold() == vm_id] if vm_id else by_name
        if len(matches) != 1 or (name and by_name != matches):
            raise BackendError("CONFIG_INVALID", "The VM name and ID must identify one local VM.")
        return matches[0]

    def inspect(self):
        result = vm_snapshot(self.config)
        try:
            before, utc_before = monotonic(), time()
            raw = self._run(INSPECT, timeout=6)
            sampled_at = utc_before + (monotonic() - before) / 2
            data = json.loads(raw)
        except (BackendError, ValueError):
            return result
        if isinstance(data, dict):
            result.update({field: count(data.get(field)) for field in METRICS})
            result["dynamic_memory"] = data.get("dynamic_memory") is True
            if isinstance(data.get("state"), str) and data["state"] in STATES:
                result["state"] = data["state"]
            if result["state"] == "Off":
                result["memory_assigned_mb"] = 0
            if not result["dynamic_memory"]:
                result["memory_min_mb"] = result["memory_max_mb"] = result["memory_startup_mb"]
            try:
                raw = self._run(GPU_SAMPLE + "$gpu | ConvertTo-Json -Compress", timeout=4)
                result["gpu_partition"] = gpu_partition(json.loads(raw))
            except (BackendError, ValueError, OSError):
                pass
            if isinstance(data.get("name"), str):
                result["name"] = data["name"]
            if result["state"] == "Running" and type(data.get("uptime_sec")) is int:
                result["uptime_started_at"] = timestamp_or_none(sampled_at - result["uptime_sec"])
        return result

    def power(self, action):
        self._run({"start": START, "stop": STOP, "restart": STOP + "\nStart-VM -VM $vm | Out-Null\n"}[action], timeout=45)

    def host_logical_cpus(self):
        try:
            return int(self._run(
                "(Get-CimInstance -ClassName Win32_ComputerSystem).NumberOfLogicalProcessors", timeout=6,
            ))
        except (BackendError, ValueError):
            return 0

    def set_cpu(self, count):
        self._run(COMPUTE_LOCK + "Set-VMProcessor -VM $vm -Count ([int]$env:STUDIO_CPU_COUNT)" + COMPUTE_UNLOCK,
                  timeout=30, STUDIO_CPU_COUNT=str(count))

    def set_memory(self, memory):
        values = {"STUDIO_STARTUP_MB": str(memory["memory_startup_mb"])}
        if memory["dynamic_memory"]:
            script = DYNAMIC_GPU_CHECK + """
                Set-VMMemory -VM $vm -DynamicMemoryEnabled $true `
                    -MinimumBytes ([long]$env:STUDIO_MIN_MB * 1MB) `
                    -StartupBytes ([long]$env:STUDIO_STARTUP_MB * 1MB) `
                    -MaximumBytes ([long]$env:STUDIO_MAX_MB * 1MB)
            """
            values.update(STUDIO_MIN_MB=str(memory["memory_min_mb"]), STUDIO_MAX_MB=str(memory["memory_max_mb"]))
        else:
            script = """
                Set-VMMemory -VM $vm -DynamicMemoryEnabled $false `
                    -StartupBytes ([long]$env:STUDIO_STARTUP_MB * 1MB)
            """
        result = self._run(COMPUTE_LOCK + script + COMPUTE_UNLOCK, timeout=30, **values)
        if result.strip() == "GPU_REQUIRES_FIXED_MEMORY":
            raise BackendError("GPU_REQUIRES_FIXED_MEMORY", "GPU partitions require fixed memory.")
