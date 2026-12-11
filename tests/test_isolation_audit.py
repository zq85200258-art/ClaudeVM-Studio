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
        })
        guest.update(browsers=None, timezone_policy="missing", clock=False)
        host["switches"] = "unsafe"
        checks = dict(_verdicts(self.profile, True, host, guest, "GUEST_UNAVAILABLE"))
        self.assertEqual(checks["rdp_locks"], "RDP_UNSAFE")
        self.assertEqual(checks["guest_locale"], "LOCALE_UNKNOWN")
        self.assertEqual(checks["guest_timezone"], "TIMEZONE_MISMATCH")
        self.assertEqual(checks["guest_clock"], "CLOCK_SKEW_UTC_RTC")
        self.assertEqual(checks["egress_boundary"], "EGRESS_UNSAFE_SWITCH")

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
        self.assertEqual(result["checks"][-1]["code"], "IDENTITY_MISMATCH")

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


if __name__ == "__main__":
    unittest.main()
