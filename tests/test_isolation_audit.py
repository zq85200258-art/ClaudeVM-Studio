import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import Mock, patch

from backend.adapters.egress import EgressAdapter
from backend.adapters.windows import run_job
from backend.config_store import V1_1_DEFAULTS, _promote, merge
from backend.isolation_audit import (
    AuditBinding, AuditOperation, CHECKS, RESULTS, _verdicts, inspect_isolation, report,
)


VM_ID = "00000000-0000-4000-8000-000000000001"


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        catalog = _promote(merge(V1_1_DEFAULTS, {
            "vm": {"vm_name": "Fixture", "vm_id": VM_ID},
            "bridge": {"enabled": False},
        }))
        self.profile = catalog["profiles"][0]
        self.binding = AuditBinding(catalog, self.base, False, 1)
        self.profile["identity"].update(
            static_mac="020000000001", guest_computer_name="DESKTOP-AAAAAAA", expected_timezone_id="UTC",
        )

    def test_disconnected_native_and_host_policy_survive_no_inventory_or_guest(self):
        dock_independent = Mock(return_value=True)
        with patch("backend.isolation_audit._native_policy", dock_independent), \
                patch("backend.isolation_audit.HyperVAdapter.inventory", side_effect=OSError("private path")), \
                patch("backend.isolation_audit.HyperVAdapter.audit_inspect",
                      return_value='{"running":false,"id_matches":true,"switches":"isolated"}'):
            operation = AuditOperation()
            result = operation.run(lambda: inspect_isolation(self.binding, self.profile, operation, Mock()))
        dock_independent.assert_called_once()
        self.assertEqual([row["check"] for row in result["checks"]], list(CHECKS))
        observed = {row["check"]: row for row in result["checks"]}
        for check, code in (
            ("rdp_locks", "RDP_GUEST_UNKNOWN"), ("profile_uniqueness", "CATALOG_UNVERIFIED"),
            ("guest_locale", "GUEST_OFF"), ("guest_clock", "GUEST_OFF"),
            ("egress_boundary", "EGRESS_UNKNOWN"), ("identity_drift", "IDENTITY_UNKNOWN"),
            ("placeholders", "PLACEHOLDER_RDP_ONLY"), ("proxied_egress", "TRACE_NOT_CONFIGURED"),
        ):
            self.assertEqual(observed[check]["code"], code)
        self.assertFalse(any(row["status"] == "pass" for row in result["checks"]))
        for secret in ("private path", "DESKTOP-AAAAAAA", VM_ID, "020000000001", str(self.base)):
            self.assertNotIn(secret, json.dumps(result))

    def test_identity_timezone_and_locale_need_independent_positive_evidence(self):
        host = dict(id_matches=True, mac_matches=True, switches="isolated", integration_sync=True)
        guest = dict(drives="ok", capture="ok", timezone_policy="ok", keyboard="ok", camera="missing", pnp="missing",
                     locale=True, browsers=True, timezone=True, clock=True, guest_sync=True, rtc_utc=True,
                     hostname=False, boundary="unknown")
        checks = dict(_verdicts(self.profile, True, host, guest, "GUEST_UNAVAILABLE"))
        self.assertEqual(checks, {
            "rdp_locks": "RDP_OPTIONAL_MISSING", "guest_locale": "LOCALE_OK",
            "guest_timezone": "TIMEZONE_OK", "guest_clock": "CLOCK_OK_UTC_RTC",
            "egress_boundary": "EGRESS_UNKNOWN", "identity_drift": "IDENTITY_MISMATCH",
            "gpu_acceleration": "GPU_UNVERIFIED", "memory_footprint": "MEMORY_UNAVAILABLE",
        })
        guest.update(browsers=None, timezone_policy="missing", clock=False)
        host["switches"] = "unsafe"
        checks = dict(_verdicts(self.profile, True, host, guest, "GUEST_UNAVAILABLE"))
        self.assertEqual(checks["rdp_locks"], "RDP_UNSAFE")
        self.assertEqual(checks["guest_locale"], "LOCALE_UNKNOWN")
        self.assertEqual(checks["guest_timezone"], "TIMEZONE_MISMATCH")
        self.assertEqual(checks["guest_clock"], "CLOCK_SKEW_UTC_RTC")
        self.assertEqual(checks["egress_boundary"], "EGRESS_UNSAFE_SWITCH")

    def test_fractional_dynamic_memory_warning(self):
        host = dict(dynamic_memory=True, memory_assigned_mb=4608)
        def memory():
            return dict(_verdicts(self.profile, True, host, {}, "GUEST_UNAVAILABLE"))["memory_footprint"]

        self.assertEqual(memory(), "MEMORY_DYNAMIC_FRACTIONAL")
        host.update(memory_assigned_mb=4096)
        self.assertEqual(memory(), "MEMORY_DYNAMIC")
        host.update(gpu_partition={"state": "attached", "adapter_count": 1})
        self.assertEqual(memory(), "GPU_MEMORY_CONFLICT")
        host.update(dynamic_memory=False, memory_startup_mb=8192, memory_assigned_mb=0)
        self.assertEqual(memory(), "MEMORY_FIXED")

    def test_gpu_audit_redaction(self):
        host = {"gpu_partition": {"state": "attached", "adapter_count": 1, "path": "private-marker"}}
        for evidence, code in (("ready", "GPU_DEVICE_READY"), ("error", "GPU_DRIVER_ERROR"),
                               ("missing", "GPU_DEVICE_MISSING"), ("private-marker", "GPU_UNVERIFIED")):
            guest = {"gpu_device": evidence, "driver": "private-marker"}
            result = report(dict(_verdicts(self.profile, True, host, guest, "GUEST_UNAVAILABLE")))
            self.assertEqual(result["checks"][-2]["code"], code)
            self.assertNotIn("private-marker", json.dumps(result))
        for reason in ("GUEST_OFF", "GUEST_CREDENTIAL_MISSING"):
            self.assertEqual(dict(_verdicts(self.profile, True, host, {}, reason))["gpu_acceleration"], reason)

    def test_placeholders_does_not_treat_bridge_failure_as_enrollment(self):
        from backend.isolation_audit import _placeholders

        self.profile["vm"]["rdp"]["host"] = "192.0.2.10"
        self.assertEqual(_placeholders(self.profile, Mock(), self.base), "PLACEHOLDER_FOUND")
        self.profile["vm"]["rdp"]["host"] = "192.168.0.10"
        self.profile["bridge"].update(enabled=True)
        self.assertEqual(_placeholders(self.profile, Mock(), self.base), "BRIDGE_LEGACY")
        self.profile["bridge"]["locked_dir"] = "fixture"
        invalid = Mock(side_effect=ValueError("data outside the wire contract"))
        self.assertEqual(_placeholders(self.profile, invalid, self.base), "BRIDGE_UNVERIFIED")

    def test_inventory_proves_missing_identity_without_opening_wrong_guest(self):
        operation = AuditOperation()
        with patch("backend.isolation_audit.HyperVAdapter.inventory", return_value=[]), \
                patch("backend.isolation_audit.HyperVAdapter.audit_inspect") as inspect, \
                patch("backend.isolation_audit._native_policy", return_value=None):
            result = operation.run(lambda: inspect_isolation(self.binding, self.profile, operation, Mock()))
        inspect.assert_not_called()
        self.assertEqual(result["checks"][-3]["code"], "IDENTITY_MISMATCH")

    def test_trace_uses_only_configured_proxy_and_redacts_route_evidence(self):
        network = merge(self.profile["network"], {
            "trace_url": "https://203.0.113.21/check", "expected_exit_ip": "203.0.113.14",
            "expected_country": "US",
        })
        deadline = monotonic() + 3
        token = AuditOperation()
        with patch("backend.adapters.egress.fetch_trace", return_value={"ip": "203.0.113.15", "loc": "us"}) as trace, \
                patch("backend.adapters.egress.tcp_open") as tcp:
            code = EgressAdapter(network, self.base).audit_route(cancelled=token, deadline=deadline)
        self.assertEqual(code, "TRACE_MISMATCH")
        trace.assert_called_once_with(network["trace_url"], network["probe_ports"][0], cancelled=token, deadline=deadline)
        tcp.assert_not_called()
        self.assertNotIn("203.0.113", json.dumps(report({"proxied_egress": code})))
        self.assertIn(code, RESULTS)

    def test_deadline_closes_socket_and_job_and_keeps_completed_check(self):
        operation = AuditOperation()
        self.assertLessEqual(operation.deadline() - monotonic(), 8)
        operation.expires = monotonic() + 0.15
        socket, job = Mock(), Mock()
        operation.register(socket)
        operation.job = job

        def inspect():
            operation.record("rdp_locks", "RDP_NATIVE_UNKNOWN")
            operation.done.wait(1)
            operation.record("egress_boundary", "EGRESS_OK")

        result = operation.run(inspect)
        socket.close.assert_called_once()
        job.close.assert_called_once()
        self.assertEqual(result["checks"][0]["code"], "RDP_NATIVE_UNKNOWN")
        self.assertEqual(result["checks"][6]["code"], "DEADLINE")
        with self.assertRaises(TimeoutError):
            operation.deadline()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object test")
    def test_job_cancel_terminates_grandchild(self):
        try:
            import ctypes as c
            from ctypes import wintypes as w
        except ImportError:
            self.skipTest("The sandbox prevents Windows ctypes from initializing")

        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenProcess.restype = w.HANDLE
        kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        pid_file = self.base / "child.pid"
        child_script = "import time; time.sleep(60)"
        parent_script = (
            "import pathlib, subprocess, sys, time; "
            "child = subprocess.Popen([sys.executable, '-c', sys.argv[2]]); "
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='ascii'); time.sleep(60)"
        )
        token = AuditOperation()
        ended, errors = Event(), []

        def launch():
            try:
                run_job([sys.executable, "-c", parent_script, str(pid_file), child_script], None,
                        operation=token, deadline=token.deadline())
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(exc)
            finally:
                ended.set()

        worker = Thread(target=launch, daemon=True)
        worker.start()
        self.addCleanup(token.cancel)
        deadline = monotonic() + 5
        while not ended.is_set() and monotonic() < deadline:
            try:
                pid = int(pid_file.read_text(encoding="ascii"))
                break
            except (ValueError, FileNotFoundError):
                sleep(0.02)
        else:
            self.fail("The suspended audit process did not produce a grandchild")
        handle = kernel.OpenProcess(0x100000, False, pid)
        self.assertTrue(handle)
        try:
            self.assertEqual(kernel.WaitForSingleObject(handle, 0), 258)
            token.cancel()
            self.assertEqual(kernel.WaitForSingleObject(handle, 2000), 0)
            self.assertTrue(ended.wait(1))
            self.assertIsInstance(errors[0], TimeoutError)
        finally:
            kernel.CloseHandle(handle)

    def test_guest_probe_script_zero_browsers_empty_country_and_firewall_egress_boundaries(self):
        from backend.isolation_audit import GUEST_EVIDENCE

        exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0\powershell.exe"
        self.assertTrue(exe.is_file(), "Windows PowerShell 5.1 is required")

        start = GUEST_EVIDENCE.index("$guestScript = {")
        end = GUEST_EVIDENCE.index("\n$worker = [powershell]::Create()", start)
        guest_script_def = GUEST_EVIDENCE[start:end]

        harness = guest_script_def + r"""
function New-FakeRegistryKey([hashtable]$Values) {
    $obj = New-Object PSObject
    $obj | Add-Member -MemberType NoteProperty -Name _Values -Value $Values
    $obj | Add-Member -MemberType ScriptMethod -Name GetValue -Value {
        param($Name)
        if ($this._Values.ContainsKey($Name)) { return $this._Values[$Name] }
        return $null
    }
    $obj | Add-Member -MemberType ScriptMethod -Name GetValueKind -Value {
        param($Name)
        return 'DWord'
    }
    return $obj
}

function Invoke-GuestScenario([string]$Country, [string]$OutboundDefault, [string[]]$AllowRemotes) {
    $env:USERNAME = 'UserOne'
    $env:COMPUTERNAME = 'DESKTOP-AAAAAAA'
    function Get-Item {
        param($LiteralPath, $ErrorAction)
        switch ($LiteralPath) {
            'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services' {
                return New-FakeRegistryKey @{
                    fDisableCdm = 1; fEnableTimeZoneRedirection = 0; fDisableAudioCapture = 1
                    fDisableCam = 1; fDisablePNPRedir = 1
                }
            }
            'HKLM:\SYSTEM\CurrentControlSet\Control\Keyboard Layout' {
                return New-FakeRegistryKey @{ IgnoreRemoteKeyboardLayout = 1 }
            }
            'HKLM:\SYSTEM\CurrentControlSet\Control\TimeZoneInformation' {
                return New-FakeRegistryKey @{ RealTimeIsUniversal = 1 }
            }
            default {
                throw [System.Management.Automation.ItemNotFoundException]::new('Policy key absent')
            }
        }
    }
    function Get-TimeZone { [pscustomobject]@{ Id = 'UTC' } }
    function Get-Service($Name) { [pscustomobject]@{ Name = $Name; Status = 'Running' } }
    function Get-WinUILanguageOverride { $null }
    function Get-WinUserLanguageList { ,([pscustomobject]@{ LanguageTag = 'en-US'; InputMethodTips = @('0409:00000409') }) }
    function Get-WinSystemLocale { [pscustomobject]@{ Name = 'en-US' } }
    function Get-UICulture { [pscustomobject]@{ Name = 'en-US' } }
    function Get-Culture { [pscustomobject]@{ Name = 'en-US' } }
    function Get-WinHomeLocation {
        if (!$Country) { throw 'GeoId must not be checked when expected_country is empty' }
        [pscustomobject]@{ GeoId = ([Globalization.RegionInfo]::new($Country)).GeoId }
    }
    function Get-CimInstance($ClassName, $Filter) {
        if ($ClassName -eq 'Win32_PnPEntity' -and $Filter -eq "PNPClass='Display' OR PNPClass='ComputeAccelerator'") {
            [pscustomobject]@{Name='Virtual Video'; PNPDeviceID='PCI\VEN_1414&DEV_008C\video'}
            [pscustomobject]@{Name='Microsoft Hyper-V Video'; PNPDeviceID='VMBUS\{video}'}
            [pscustomobject]@{Name='Microsoft Remote Display Adapter'; PNPDeviceID='SWD\REMOTEDISPLAYENUM\test'}
            [pscustomobject]@{Name='Microsoft Basic Display Adapter'; PNPDeviceID='PCI\basic'}
            $gpuCards
        }
        if ($ClassName -eq 'Win32_PnPSignedDriver' -and !$Filter) {
            $gpuDrivers
        }
    }
    function Get-ChildItem($LiteralPath, [switch]$Force, $Path, [switch]$File) {
        if ($synced -and $File -and $Path -eq (Join-Path ([Environment]::SystemDirectory) 'HostDriverStore\FileRepository\*\*.inf')) {
            [pscustomobject]@{Name=$packageName}
        }
    }
    function Get-NetIPInterface($PolicyStore) { ,([pscustomobject]@{ InterfaceIndex = 12; ConnectionState = 'Connected' }) }
    function Get-NetConnectionProfile { ,([pscustomobject]@{ InterfaceIndex = 12; NetworkCategory = 'Private' }) }
    function Get-NetFirewallProfile($PolicyStore) {
        ,([pscustomobject]@{ Name = 'Private'; Enabled = 'True'; DefaultOutboundAction = $OutboundDefault })
    }
    function Get-NetFirewallRule($PolicyStore, $Enabled, $Direction, $Action) {
        if ($AllowRemotes -and $AllowRemotes.Count) {
            ,([pscustomobject]@{ Name = 'OutboundAllow'; Profile = 'Any' })
        }
    }
    function Get-NetFirewallAddressFilter {
        [CmdletBinding()]
        param([Parameter(ValueFromPipeline)]$InputObject)
        process { [pscustomobject]@{ RemoteAddress = $AllowRemotes } }
    }
    function Get-NetRoute($PolicyStore) {
        ,([pscustomobject]@{ InterfaceIndex = 12; DestinationPrefix = '0.0.0.0/0'; NextHop = '172.16.0.1'; AddressFamily = 'IPv4' })
    }
    function Get-DnsClientServerAddress { ,([pscustomobject]@{ InterfaceIndex = 12; ServerAddresses = @('172.16.0.1') }) }
    function Get-NetAdapterBinding($ComponentID) {}
    function Get-NetAdapter { ,([pscustomobject]@{ Name = 'Ethernet'; Status = 'Up'; ifIndex = 12 }) }

    $settings = [pscustomobject]@{
        username = 'UserOne'; host_name = 'DESKTOP-AAAAAAA'; timezone = 'UTC'
        country = $Country; gateway = '172.16.0.1'
    }
    return (& $guestScript $settings)
}

$pv = [pscustomobject]@{Name='NVIDIA'; PNPDeviceID='VMBUS\{gpu}'; ConfigManagerErrorCode=0}
$pci = [pscustomobject]@{Name='GPU'; PNPDeviceID='PCI\test'; ConfigManagerErrorCode=0}
$gpuDrivers = @([pscustomobject]@{DeviceID=$pv.PNPDeviceID; DriverVersion='1'; DriverProviderName='NVIDIA'; InfName='test.inf'})
function Get-GpuResult {
    (Invoke-GuestScenario -Country '' -OutboundDefault 'Block').gpu_device
}
$gpuCards = @($pv)
$gpuResults = [ordered]@{pv=Get-GpuResult}
$gpuCards += $pci
$gpuResults.partial = Get-GpuResult
$gpuDrivers += [pscustomobject]@{DeviceID=$pci.PNPDeviceID; DriverVersion='2'; DriverProviderName='Vendor'; InfName='test.inf'}
$gpuResults.both = Get-GpuResult
$pci.ConfigManagerErrorCode = 43
$gpuResults.error = Get-GpuResult
$pci.ConfigManagerErrorCode = $null
$gpuResults.unknown_code = Get-GpuResult
$gpuCards = @($pv)
$gpuDrivers[0].InfName = 'basicdisplay.inf'
$gpuResults.basic = Get-GpuResult
$gpuDrivers[0].InfName = 'test.inf'
$gpuDrivers[0].DriverVersion = ' '
$gpuResults.blank = Get-GpuResult
$vrd = [pscustomobject]@{Name='Microsoft Virtual Render Driver'; PNPDeviceID='PCI\VEN_1414&DEV_008E\render'; ConfigManagerErrorCode=0}
$gpuCards = @($vrd)
$gpuDrivers = @([pscustomobject]@{DeviceID=$vrd.PNPDeviceID; DriverVersion='10'; DriverProviderName='Microsoft'; InfName='vrd.inf'})
$synced = $false
$gpuResults.vrd_empty = Get-GpuResult
$synced = $true
$packageName = 'basicrender.inf'
$gpuResults.basic_package = Get-GpuResult
$packageName = 'nv_dispi.inf'
$gpuDrivers[0].InfName = 'vca.inf'
$gpuResults.wrong_inf = Get-GpuResult
$gpuDrivers[0].InfName = 'vrd.inf'
$gpuResults.vrd_synced = Get-GpuResult
$vca = [pscustomobject]@{Name='Microsoft Virtual Compute Accelerator Driver'; PNPDeviceID='PCI\VEN_1414&DEV_008A\compute'; ConfigManagerErrorCode=0}
$gpuCards += $vca
$gpuResults.vca_unbound = Get-GpuResult
$gpuDrivers += [pscustomobject]@{DeviceID=$vca.PNPDeviceID; DriverVersion='10'; DriverProviderName='Microsoft'; InfName='vca.inf'}
$gpuResults.vca_bound = Get-GpuResult
$gpuCards = @()
[ordered]@{
    gpu = $gpuResults
    empty_country_zero_browsers = Invoke-GuestScenario -Country '' -OutboundDefault 'Block' -AllowRemotes @('172.16.0.1')
    not_configured_outbound     = Invoke-GuestScenario -Country 'US' -OutboundDefault 'NotConfigured' -AllowRemotes @()
    allow_remote_any            = Invoke-GuestScenario -Country 'US' -OutboundDefault 'Block' -AllowRemotes @('Any')
} | ConvertTo-Json -Depth 5 -Compress
"""
        script_path = self.base / "guest-harness.ps1"
        script_path.write_bytes(harness.encode("utf-8-sig"))
        completed = subprocess.run(
            [str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
            capture_output=True, text=True, errors="replace", timeout=20, shell=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        scenarios = json.loads(completed.stdout)
        host = {"id_matches": True, "mac_matches": True, "switches": "isolated", "integration_sync": True}

        zero_browsers = scenarios["empty_country_zero_browsers"]
        self.assertEqual(zero_browsers["gpu_device"], "missing")
        self.assertEqual(scenarios["gpu"], {
            "pv": "ready", "partial": None, "both": "ready", "error": "error",
            "unknown_code": "error", "basic": None, "blank": None,
            "basic_package": None, "wrong_inf": None,
            "vrd_empty": None, "vrd_synced": "ready", "vca_unbound": None, "vca_bound": "ready",
        })
        self.assertIs(zero_browsers["locale"], True)
        self.assertIs(zero_browsers["browsers"], True)
        self.assertEqual(zero_browsers["boundary"], "isolated")
        no_country_profile = merge(self.profile, {
            "vm": {"credential_ref": "guest.xml"},
            "network": {"expected_country": ""},
        })
        (self.base / "guest.xml").write_text("<Objs/>", encoding="ascii")
        verdicts = dict(_verdicts(no_country_profile, True, host, zero_browsers, "GUEST_UNAVAILABLE"))
        self.assertEqual(verdicts["guest_locale"], "LOCALE_OK")
        self.assertEqual(verdicts["egress_boundary"], "EGRESS_OK")

        # Also verify inspect_isolation forwards country="" instead of coalescing to "US".
        guest_inputs = []

        def fake_audit_inspect(script, **kwargs):
            payload = json.loads(kwargs["STUDIO_AUDIT_INPUT"])
            if "STUDIO_CREDENTIAL_FILE" in kwargs:
                guest_inputs.append(payload)
                return json.dumps({**zero_browsers, "principal": True, "keyboard": "ok"})
            return json.dumps({"running": True, **host})

        op = AuditOperation()
        no_country_binding = AuditBinding({**self.binding.catalog, "profiles": [no_country_profile]}, self.base, False, 1)
        with (
            patch("backend.isolation_audit._native_policy", return_value=True),
            patch("backend.isolation_audit.HyperVAdapter.inventory", return_value=[
                {"vm_id": VM_ID, "vm_name": "Fixture", "static_macs": ["020000000001"]},
            ]),
            patch("backend.isolation_audit.HyperVAdapter.audit_inspect", side_effect=fake_audit_inspect),
        ):
            full_report = op.run(lambda: inspect_isolation(no_country_binding, no_country_profile, op, Mock()))
        self.assertEqual(len(guest_inputs), 1)
        self.assertEqual(guest_inputs[0]["country"], "")
        by_check = {row["check"]: row["code"] for row in full_report["checks"]}
        self.assertEqual(by_check["guest_locale"], "LOCALE_OK")
        self.assertEqual(by_check["egress_boundary"], "EGRESS_OK")

        for name in ("not_configured_outbound", "allow_remote_any"):
            with self.subTest(scenario=name):
                sample = scenarios[name]
                self.assertEqual(sample["boundary"], "unsafe")
                verdicts = dict(_verdicts(self.profile, True, host, sample, "GUEST_UNAVAILABLE"))
                self.assertEqual(verdicts["guest_locale"], "LOCALE_OK")
                self.assertEqual(verdicts["egress_boundary"], "EGRESS_UNSAFE_GUEST")

    def test_guest_stage_timeout_preserves_host_and_native_verdicts_and_includes_audit_id(self):
        cred_path = self.base / "guest.xml"
        cred_path.write_text("<Objs/>", encoding="ascii")
        profile = merge(self.profile, {"vm": {"credential_ref": cred_path.name}})
        binding = AuditBinding({**self.binding.catalog, "profiles": [profile]}, self.base, False, 1)
        operation = AuditOperation()
        operation.expires = monotonic() + 0.15

        def fake_audit_inspect(script, **kwargs):
            if "STUDIO_CREDENTIAL_FILE" in kwargs:
                operation.done.wait(1.0)
                raise TimeoutError
            return json.dumps({
                "running": True, "id_matches": True, "mac_matches": True, "switches": "unsafe",
            })

        with (
            patch("backend.isolation_audit._native_policy", return_value=False),
            patch("backend.isolation_audit.HyperVAdapter.inventory", return_value=[
                {"vm_id": VM_ID, "vm_name": "Fixture", "static_macs": ["020000000001"]},
            ]),
            patch("backend.isolation_audit.HyperVAdapter.audit_inspect", side_effect=fake_audit_inspect),
        ):
            result = operation.run(lambda: inspect_isolation(binding, profile, operation, Mock()))

        self.assertEqual(result["audit_id"], operation.audit_id)
        by_check = {row["check"]: row["code"] for row in result["checks"]}
        self.assertEqual(by_check["profile_uniqueness"], "CATALOG_UNIQUE")
        self.assertEqual(by_check["placeholders"], "PLACEHOLDER_RDP_ONLY")
        self.assertEqual(by_check["rdp_locks"], "RDP_UNSAFE")
        self.assertEqual(by_check["egress_boundary"], "EGRESS_UNSAFE_SWITCH")
        self.assertEqual(by_check["guest_locale"], "DEADLINE")
        self.assertEqual(by_check["proxied_egress"], "DEADLINE")


if __name__ == "__main__":
    unittest.main()
