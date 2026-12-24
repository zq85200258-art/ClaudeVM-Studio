"""Bounded Hyper-V operations on the configured VM."""

import json
import os
import re
from fractions import Fraction
from pathlib import Path
from time import monotonic, time

from ..common import ROOT, BackendError, as_dict, count, iso_utc, read_json, timestamp_or_none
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


# Device identifiers stay inside PowerShell. Never guess between physical cards.
MATCH_GPU = r"""
$cards = @(Get-VMHostPartitionableGpu -ErrorAction Stop)
if ($adapter.InstancePath) {
    $cards = @($cards | Where-Object { $_.Name -eq $adapter.InstancePath })
}
if ($cards.Count -ne 1) { throw 'GPU match unavailable' }
$card = $cards[0]
"""

GPU_DETAILS = r"""
if ($gpu.state -eq 'attached') {
    $adapter = $devices[0]
    $gpu.vm_id = [string]$vm.Id
    if ($null -ne $adapter.MaxPartitionVRAM) { $gpu.MaxPartitionVRAM = [string]$adapter.MaxPartitionVRAM }
    try {
""" + MATCH_GPU + r"""
        $gpu.TotalVRAM = [string]$card.TotalVRAM
        $pnp = (($card.Name -split '#\{')[0] -replace '^\\\\\?\\','').Replace('#','\')
        $video = @(Get-CimInstance Win32_VideoController | Where-Object { $_.PNPDeviceID -eq $pnp })
        if ($video.Count -eq 1) {
            $gpu.gpu_name = $video[0].Name
            $gpu.host_driver_version = $video[0].DriverVersion
            $class = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
            $keys = @(Get-ItemProperty -Path "$class\*" -ErrorAction SilentlyContinue |
                Where-Object { $_.DriverDesc -eq $gpu.gpu_name })
            if ($keys.Count -eq 1) {
                if ($keys[0].DriverVersion) { $gpu.host_driver_version = $keys[0].DriverVersion }
                $size = $keys[0].'HardwareInformation.qwMemorySize'
                if ($size -is [byte[]] -and $size.Length -eq 8) { $size = [BitConverter]::ToUInt64($size,0) }
                if (($size -is [long] -or $size -is [uint64]) -and $size -gt 0) {
                    $gpu.host_vram_mb = [long]($size -shr 20)
                }
            }
            if (!$gpu.host_vram_mb -and $gpu.gpu_name -match '^NVIDIA ') {
                foreach ($exe in "$env:SystemRoot\System32\nvidia-smi.exe", "$env:SystemDrive\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe") {
                    if (![IO.File]::Exists($exe)) { continue }
                    $mb = @(& $exe --query-gpu=memory.total --format=csv,noheader,nounits 2>$null)
                    if ($LASTEXITCODE -eq 0 -and $mb.Count -eq 1 -and $mb[0] -match '^[0-9]+$') {
                        $gpu.host_vram_mb = [long]$mb[0]
                    }
                    break
                }
            }
        }
    } catch {}
}
$gpu | ConvertTo-Json -Compress
"""

RESOURCES = ("VRAM", "Decode", "Compute", "Encode")
LIMITS = ("Min", "Max", "Optimal")
GPU_QUOTA = COMPUTE_LOCK + r"""
$devices = @(Get-VMGpuPartitionAdapter -VM $vm -ErrorAction Stop)
if ($devices.Count -ne 1) { throw 'GPU unavailable' }
$adapter = $devices[0]
""" + MATCH_GPU + r"""
$totals = @{}
$current = @{}
foreach ($resource in 'VRAM','Decode','Compute','Encode') {
    $total = $card.("Total" + $resource)
    if (!$total) { throw 'GPU scale unavailable' }
    $totals[$resource] = [string]$total
    foreach ($limit in 'Min','Max','Optimal') {
        $key = $limit + 'Partition' + $resource
        if (!$adapter.PSObject.Properties[$key]) { throw 'GPU limit unavailable' }
        $v = $adapter.$key
        if ($null -eq $v) { $v = if ($limit -eq 'Min') { 0 } else { $total } }
        $current[$key] = [string]$v
    }
}
if (!$env:STUDIO_GPU_QUOTA) {
    @{ totals=$totals; values=$current } | ConvertTo-Json -Compress
} else {
    $request = $env:STUDIO_GPU_QUOTA | ConvertFrom-Json
    foreach ($resource in $totals.Keys) {
        if ($totals[$resource] -cne $request.totals.$resource) { throw 'GPU scale changed' }
    }
    $params = @{}
    foreach ($key in $current.Keys) {
        if ($request.expected -and $current[$key] -cne $request.expected.$key) { throw 'GPU settings changed' }
        $params[$key] = [uint64]::Parse($request.values.$key)
    }
    Set-VMGpuPartitionAdapter -VM $vm @params -ErrorAction Stop | Out-Null
    $after = @(Get-VMGpuPartitionAdapter -VM $vm -ErrorAction Stop)
    if ($after.Count -ne 1 -or $after[0].Id -ne $adapter.Id) { throw 'GPU changed' }
    foreach ($key in $params.Keys) {
        if ([string]$after[0].$key -cne [string]$params[$key]) { throw 'GPU readback failed' }
    }
    'VERIFIED'
}
""" + COMPUTE_UNLOCK


def quota_target(totals, pct):
    # Python integers are exact even for UINT64_MAX * 100. Only decimal
    # strings cross the JSON boundary to avoid PowerShell 5.1 double coercion.
    if type(pct) is not int or not 1 <= pct <= 100:
        raise BackendError("INVALID_PAYLOAD", "显存配额无效。")
    values = {}
    for resource in RESOURCES:
        total = _uint(totals.get(resource))
        if not total:
            raise BackendError("COMPUTE_VERIFY_FAILED", "无法确认显卡资源总量。")
        target = total if pct == 100 else total * pct // 100
        for limit in LIMITS:
            values[limit + "Partition" + resource] = "0" if limit == "Min" else str(target)
    return values


STAGES = ("none", "snapshot", "adapter_added", "configured", "drivers", "removed")
CHECKS = ("pnp", "dx12", "cuda", "nvenc", "vulkan", "opengl")
POOL_NOTE = "消费级显卡直通走共享显存池，客机按配额上限与宿主机动态共享物理显存"


def _driver_record(vm_id):
    root = os.environ.get("ProgramData")
    if not root or not isinstance(vm_id, str) or not re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", vm_id, re.I | re.ASCII
    ):
        return {}
    try:
        path = Path(root) / "ClaudeVM-Studio" / "gpupv" / (vm_id.lower() + ".json")
        data = as_dict(read_json(path, max_bytes=65536))
        return {k: data.get(k) for k in ("driver_version", "last_successful_stage")}
    except (ValueError, OSError, RecursionError):
        return {}


def _version(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value) else None


def _gpu_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9 ._+\-/()]+", value):
        return None
    name = value.strip()
    if (not re.match(r"(?:NVIDIA|AMD|Intel|Radeon|GeForce|RTX|GTX|Quadro|Arc|Tesla)\b", name, re.I)
            or re.search(r"luid|pci|slot|ven_|dev_|0x[0-9a-f]|(?:[0-9]+\.){3}[0-9]+|/[^ ]{2,}/|\.\.", name, re.I)):
        return None
    return name[:80].rstrip()


def _uint(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value < 1 << 64 else None


def gpu_partition(sample=None, record=None):
    sample = as_dict(sample)
    state, n = sample.get("state", "unknown"), sample.get("adapter_count")
    if type(n) is int and n >= 0:
        if state != {0: "detached", 1: "attached"}.get(n, "conflict"):
            state = "conflict"
    elif n is not None or state not in ("unknown", "unavailable"):
        state, n = "conflict", None
    attached = state == "attached"
    data = sample if attached else {}
    host_mb = data.get("host_vram_mb")
    if type(host_mb) is not int or not 0 < host_mb < 1 << 44:
        host_mb = None
    pct, mode = None, "none"
    if attached:
        maximum, total = data.get("MaxPartitionVRAM"), _uint(data.get("TotalVRAM"))
        if maximum is None:
            pct, mode = 100, "default_shared"
        else:
            mode = "capped"
            limit = _uint(maximum)
            if total and limit is not None:
                pct = min(100, max(1, round(Fraction(limit * 100, total))))
    record = as_dict(record) if attached else {}
    stage = record.get("last_successful_stage")
    guest = _version(record.get("driver_version"))
    host = _version(data.get("host_driver_version"))
    return {
        "state": state, "adapter_count": n,
        "gpu_name": _gpu_name(data.get("gpu_name")), "host_vram_mb": host_mb,
        "quota_mode": mode, "vram_quota_pct": pct,
        "vram_quota_mb": round(Fraction(host_mb * pct, 100)) if host_mb and pct else None,
        "shared_pool_note": POOL_NOTE if attached else None,
        "driver_sync": {
            "synced": bool(guest and guest == host and stage == "drivers"),
            "guest_driver_version": guest, "host_driver_version": host,
            "needs_resync": bool(guest and host and guest != host),
            "last_stage": stage if stage in STAGES else None,
        },
        "probe": None,
    }


def gpu_probe(vm, raw=None):
    checks = dict.fromkeys(CHECKS, "skip")
    if vm["state"] != "Running":
        code = "VM_OFF"
    elif as_dict(vm.get("gpu_partition")).get("state") != "attached":
        code = "UNATTACHED"
    else:
        source = as_dict(as_dict(raw).get("checks"))
        for key in (*CHECKS, "ConfigManagerErrorCode"):
            name = {"vulkan": "Vulkan", "opengl": "OpenGL"}.get(key, key)
            status = as_dict(source.get(name, source.get(key))).get("status")
            if key == "ConfigManagerErrorCode":
                if status == "fail":
                    checks["pnp"] = "fail"
            elif status in ("pass", "warn", "fail", "skip"):
                checks[key] = status
        core = [checks[k] for k in ("pnp", "dx12", "cuda")]
        if "fail" in core:
            code = "DRIVER_ERROR"
        elif checks["dx12"] == checks["cuda"] == "pass" and (
                checks["vulkan"] in ("warn", "fail") or checks["opengl"] == "warn"):
            code = "SESSION0_PARTIAL"
        elif all(status == "pass" for status in core):
            code = "READY"
        else:
            code = "UNPROBED"
    return {"probed_at": iso_utc(), "summary_code": code, "checks": checks}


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
$watch = [Diagnostics.Stopwatch]::StartNew()
$resumed = $stopping = $false
while ($vm.State -ne 'Off') {
    if ($watch.Elapsed.TotalSeconds -ge 44) { throw 'Shutdown timed out' }
    if ($vm.State -eq 'Running' -and !$stopping) {
        Stop-VM -VM $vm -ErrorAction Stop
        $stopping = $true
    } elseif ($vm.State -eq 'Paused' -and !$resumed -and !$stopping) {
        Resume-VM -VM $vm -ErrorAction Stop
        $resumed = $true
    } elseif ($vm.State -notin @('Starting', 'Stopping', 'Running', 'Paused', 'Resuming')) {
        throw 'Unsupported power state'
    }
    Start-Sleep -Milliseconds 200
    $vm = Get-VM -Id $vm.Id -ErrorAction Stop
}
"""
METRICS = (
    "uptime_sec", "cpu_count", "memory_startup_mb", "memory_assigned_mb", "memory_demand_mb",
    "memory_min_mb", "memory_max_mb", "host_ram_free_mb", "host_ram_total_mb",
)
STATES = {"Running", "Off", "Starting", "Stopping", "Saved", "Paused"}


def vm_snapshot(config):
    return {
        "name": "工作站",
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

    def _run(self, script, *, timeout, bypass_execution_policy=False, **values):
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
            timeout=timeout, bypass_execution_policy=bypass_execution_policy,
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
                raw = self._run(GPU_SAMPLE + GPU_DETAILS, timeout=6)
                sample = as_dict(json.loads(raw))
                record = _driver_record(sample.get("vm_id")) if sample.get("state") == "attached" else {}
                result["gpu_partition"] = gpu_partition(sample, record)
            except (BackendError, ValueError, OSError):
                pass
            if result["state"] == "Running" and type(data.get("uptime_sec")) is int:
                result["uptime_started_at"] = timestamp_or_none(sampled_at - result["uptime_sec"])
        return result

    def probe_gpu(self, vm, base):
        if (vm["state"] != "Running" or vm["gpu_partition"]["state"] != "attached"
                or not self.config.get("credential_ref")):
            return gpu_probe(vm)
        try:
            raw = self._run("""
                if ($vm.State -ne 'Running') { throw 'VM offline' }
                & $env:STUDIO_GPU_PROBE -VmId $vm.Id -CredentialFile $env:STUDIO_CREDENTIAL_FILE -SkipBlender
            """, timeout=60, bypass_execution_policy=True,
                STUDIO_GPU_PROBE=str(ROOT / "tools" / "Test-GuestGpu.ps1"),
                STUDIO_CREDENTIAL_FILE=str((base / self.config["credential_ref"]).absolute()))
            return gpu_probe(vm, json.loads(raw))
        except (BackendError, ValueError, OSError, RecursionError):
            return gpu_probe(vm)

    def power(self, action):
        self._run({"start": START, "stop": STOP, "restart": STOP + "\nStart-VM -VM $vm | Out-Null\n"}[action], timeout=45)

    def host_logical_cpus(self):
        try:
            return int(self._run(
                "(Get-CimInstance -ClassName Win32_ComputerSystem).NumberOfLogicalProcessors", timeout=6,
            ))
        except (BackendError, ValueError):
            return 0

    def read_gpu_quota(self):
        try:
            raw = as_dict(json.loads(self._run(GPU_QUOTA, timeout=30)))
            totals = as_dict(raw.get("totals"))
            values = as_dict(raw.get("values"))
            keys = quota_target(totals, 100)
            if any(_uint(values.get(key)) is None for key in keys):
                raise ValueError
            return ({r: str(_uint(totals[r])) for r in RESOURCES},
                    {key: str(_uint(values[key])) for key in keys})
        except (BackendError, ValueError, RecursionError, OSError):
            raise BackendError("COMPUTE_VERIFY_FAILED", "无法读取原显卡配额。") from None

    def set_gpu_quota(self, totals, values, *, expected=None):
        request = json.dumps({"totals": totals, "values": values, "expected": expected})
        try:
            if self._run(GPU_QUOTA, timeout=30, STUDIO_GPU_QUOTA=request).strip() == "VERIFIED":
                return
        except (BackendError, OSError):
            pass
        raise BackendError("COMPUTE_VERIFY_FAILED", "显卡配额写入或回读失败。")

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
