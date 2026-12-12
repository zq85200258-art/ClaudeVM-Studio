import base64
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.adapters.hyperv import GET_VM
from backend.common import ROOT
from backend.isolation_audit import GUEST_EVIDENCE, HOST_EVIDENCE, NATIVE_POLICY


HELPER = ROOT / "tools" / "New-IsolatedVmIdentity.ps1"
VM_ID = "00000000-0000-4000-8000-000000000001"


class IdentityProvisioningTests(unittest.TestCase):
    def setUp(self):
        self.code = HELPER.read_text(encoding="utf-8")
        self.base = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))

    def powershell(self, script, *, options=None, timeout=25):
        exe = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        exe /= r"System32\WindowsPowerShell\v1.0\powershell.exe"
        if not exe.is_file():
            self.skipTest("Windows PowerShell 5.1 is required")
        args = options or ["-EncodedCommand", base64.b64encode(script.encode("utf-16-le")).decode("ascii")]
        result = subprocess.run(
            [str(exe), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
        if result.returncode & 0xFFFFFFFF == 0xC0000142:
            self.skipTest("The sandbox prevents Windows PowerShell from initializing (0xC0000142)")
        return result

    def test_sources_bound_powershell_direct_and_keep_credentials_secure(self):
        for source in (self.code, GUEST_EVIDENCE):
            self.assertIn("Import-Clixml -LiteralPath", source)
            self.assertIn("New-PSSession -VMId", source)
            self.assertIn("[powershell]::Create()", source)
            self.assertIn(".BeginInvoke()", source)
            self.assertIn(".AsyncWaitHandle.WaitOne($timeoutMs)", source)
            self.assertNotIn("GetNetworkCredential", source)
            self.assertNotRegex(source, r"New-PSSession[^\n]*-Timeout\b")
        self.assertIn("WindowsPrincipal", self.code)
        self.assertIn("$system32 = [Environment]::SystemDirectory", self.code)
        self.assertIn("Join-Path $system32 'WindowsPowerShell\\v1.0\\Modules'", self.code)
        self.assertIn("-StaticMacAddress $mac", self.code)
        self.assertLess(self.code.index("$current.State -ne $expectedState"),
                        self.code.index("Set-VMNetworkAdapter"))
        self.assertIn("$readNic.DynamicMacAddressEnabled -ne $false", self.code)

    def test_windows_powershell_51_parser_accepts_helper_and_audit(self):
        for name, source in {
            "helper": self.code, "host": GET_VM + HOST_EVIDENCE,
            "guest": GET_VM + GUEST_EVIDENCE, "native": NATIVE_POLICY,
        }.items():
            with self.subTest(name=name):
                path = self.base / (name + ".ps1")
                path.write_bytes(source.encode("utf-8-sig"))
                escaped = str(path).replace("'", "''")
                result = self.powershell(
                    "$tokens = $null; $errors = $null; "
                    f"[void][System.Management.Automation.Language.Parser]::ParseFile('{escaped}', [ref]$tokens, [ref]$errors); "
                    "if ($errors.Count) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def fixture(self, *, state="Off", two_adapters=False, bad_readback=False, collision=False):
        source = self.code.replace("if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))", "if ($false)")
        source = source.replace(
            "if ($request.Apply) { $guard = Open-IdentityLock }",
            "if ($false) { $guard = Open-IdentityLock }",
        )
        injected = r"""
        $script:fixtureVm = [pscustomobject]@{Name='Fixture VM'; Id=[Guid]'__VMID__'; State='__STATE__'}
        $script:fixtureNic = [pscustomobject]@{Id='fixture-a'; Name='Private'; MacAddress='020000000009'; DynamicMacAddressEnabled=$true}
        $script:fixtureSpare = [pscustomobject]@{Id='fixture-b'; Name='Spare'; MacAddress='020000000010'; DynamicMacAddressEnabled=$false}
        function Get-VM([guid]$Id) {
            if (!$PSBoundParameters.ContainsKey('Id') -or $Id -eq $script:fixtureVm.Id) { return $script:fixtureVm }
        }
        function Get-VMNetworkAdapter($VM, [switch]$ManagementOS) {
            if ($ManagementOS) {
                if (__COLLISION__) { return $script:fixtureSpare }
                return
            }
            $script:fixtureNic
            if (__TWO__) { $script:fixtureSpare }
        }
        function Get-CimInstance($Namespace, $ClassName) {}
        function Set-VMNetworkAdapter($VMNetworkAdapter, $StaticMacAddress) {
            if (!__BAD__) {
                $VMNetworkAdapter.MacAddress = $StaticMacAddress
                $VMNetworkAdapter.DynamicMacAddressEnabled = $false
            }
        }
"""
        for key, value in {
            "__VMID__": VM_ID, "__STATE__": state,
            "__TWO__": "$true" if two_adapters else "$false",
            "__BAD__": "$true" if bad_readback else "$false",
            "__COLLISION__": "$true" if collision else "$false",
        }.items():
            injected = injected.replace(key, value)
        source = source.replace("        Import-SystemHyperVModule\n        $vm = Get-TargetVm", injected + "        $vm = Get-TargetVm")
        path = self.base / "helper-fixture.ps1"
        path.write_bytes(source.encode("utf-8-sig"))
        return path

    def invoke_fixture(self, *flags, catalog=None, **settings):
        helper = self.fixture(**settings)
        path = self.base / "catalog.json"
        path.write_text(json.dumps(catalog or {"schema_version": "1.1", "vm": {"vm_name": "Fixture VM"}}), encoding="ascii")
        return self.powershell("", options=[
            "-File", str(helper), "-VmName", "Fixture VM", "-CatalogPath", str(path), *flags,
        ])

    def test_dry_run_and_apply_emit_only_reviewable_pins(self):
        result = self.invoke_fixture(state="Running")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data["dry_run"])
        self.assertFalse(data["state_ready"])
        self.assertEqual(set(data["identity"]), {"vm_id", "static_mac", "guest_computer_name"})
        self.assertRegex(data["identity"]["static_mac"], r"^[0-9A-F][26AE][0-9A-F]{10}$")
        self.assertRegex(data["identity"]["guest_computer_name"], r"^DESKTOP-[0-9A-Z]{7}$")

        applied = self.invoke_fixture("-Apply", "-AdapterName", "Private", "-MacAddress", "02-00-00-00-00-01",
                                      "-GuestComputerName", data["identity"]["guest_computer_name"], two_adapters=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        details = json.loads(applied.stdout)
        self.assertFalse(details["dry_run"])
        self.assertEqual(details["identity"]["vm_id"], VM_ID)
        self.assertEqual(details["identity"]["static_mac"], "020000000001")
        self.assertNotIn(str(self.base), applied.stdout)
        self.assertNotIn("Fixture VM", applied.stdout)

    def test_apply_refuses_state_ambiguity_mac_collision_and_failed_readback(self):
        for flags, settings, detail in (
            (("-Apply",), {"state": "Running"}, "Off"),
            ((), {"two_adapters": True}, "adapter"),
            (("-MacAddress", "010000000001"), {}, "unicast"),
            (("-MacAddress", "020000000010"), {"collision": True}, "candidate"),
            (("-Apply", "-MacAddress", "020000000001"), {"bad_readback": True}, "readback"),
        ):
            with self.subTest(detail=detail):
                result = self.invoke_fixture(*flags, **settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "")
                self.assertIn(detail, result.stderr)

    def test_catalog_hostname_collision_is_rejected(self):
        result = self.invoke_fixture("-GuestComputerName", "DESKTOP-ZZZZZZZ", catalog={
            "schema_version": "2.0",
            "profiles": [{"id": "other", "vm": {"vm_name": "Other VM"},
                          "identity": {"guest_computer_name": "DESKTOP-ZZZZZZZ"}}],
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("DESKTOP-ZZZZZZZ", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
