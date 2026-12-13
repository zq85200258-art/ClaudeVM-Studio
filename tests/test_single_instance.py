import ctypes
import hashlib
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from backend import __main__ as launcher
from backend import single_instance as si
from backend.common import BackendError


class SingleInstanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.storage = self.root / "state" / "webview"

    def test_deterministic_key_and_names(self):
        expected_norm = os.path.normcase(str(self.storage.resolve()))
        expected_key = hashlib.sha256(expected_norm.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(len(expected_key), 16)
        self.assertEqual(si.instance_key(self.storage), expected_key)
        mutex_name, wake_name, pid_file = si.instance_names(self.storage)
        self.assertEqual(mutex_name, f"Local\\ClaudeVMStudio.Desktop.{expected_key}")
        self.assertEqual(wake_name, f"Local\\ClaudeVMStudio.Wake.{expected_key}")
        self.assertEqual(pid_file, self.root / "state" / "instance.pid")
        if os.name == "nt":
            alt_case = Path(str(self.storage).upper())
            self.assertEqual(si.instance_key(alt_case), expected_key)

    def test_non_windows_stub_is_noop_primary(self):
        with patch.object(si.os, "name", "posix"):
            with si.acquire_single_instance(self.storage) as guard:
                self.assertTrue(guard.is_primary)
                guard.start_listener(lambda: None)
            guard.close()
            self.assertFalse(si.set_foreground_window(12345))

    @unittest.skipUnless(os.name == "nt", "Windows Win32 single-instance test")
    def test_win32_ctypes_signatures_and_sddl_builder(self):
        win32 = si._win32()
        self.assertIs(win32.HANDLE, ctypes.c_void_p)
        self.assertIs(win32.LPVOID, ctypes.c_void_p)
        self.assertIs(win32.LPCWSTR, ctypes.c_wchar_p)
        self.assertEqual(ctypes.sizeof(win32.HANDLE), ctypes.sizeof(ctypes.c_void_p))

        checked = (
            (win32.kernel32, ("GetCurrentProcess", "CloseHandle", "LocalFree", "WaitForSingleObject",
                              "WaitForMultipleObjects", "CreateMutexW", "ReleaseMutex",
                              "CreateEventW", "OpenEventW", "SetEvent")),
            (win32.advapi32, ("OpenProcessToken", "GetTokenInformation", "ConvertSidToStringSidW",
                              "ConvertStringSecurityDescriptorToSecurityDescriptorW")),
            (win32.user32, ("AllowSetForegroundWindow", "SetForegroundWindow")),
        )
        for dll, names in checked:
            for fn_name in names:
                fn = getattr(dll, fn_name)
                self.assertIsNotNone(fn.argtypes, f"{fn_name}.argtypes must be explicitly declared")
                self.assertIsNotNone(fn.restype, f"{fn_name}.restype must be explicitly declared")

        sd_addr, sddl = si._build_security_descriptor(win32)
        try:
            self.assertIsNotNone(sd_addr)
            self.assertTrue(sd_addr > 0)
            self.assertIsNotNone(sddl)
            self.assertTrue(sddl.startswith("D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;S-1-"))
            self.assertTrue(sddl.endswith(")S:(ML;;NW;;;ME)"))
        finally:
            if sd_addr:
                win32.kernel32.LocalFree(sd_addr)

    @unittest.skipUnless(os.name == "nt", "Windows Win32 single-instance test")
    def test_real_win32_primary_secondary_contention_wakeup_and_reacquire(self):
        woke = Event()
        wake_count = 0

        def on_wake():
            nonlocal wake_count
            wake_count += 1
            woke.set()

        primary = si.acquire_single_instance(self.storage)
        self.addCleanup(primary.close)
        self.assertTrue(primary.is_primary)
        pid_file = self.storage.parent / "instance.pid"
        self.assertEqual(pid_file.read_text(encoding="ascii").strip(), str(os.getpid()))

        primary.start_listener(on_wake)

        # 1. Cross-thread contention hits real Win32 WAIT_TIMEOUT and signals wake event.
        secondary_results = []

        def run_secondary():
            with si.acquire_single_instance(self.storage) as sec:
                secondary_results.append(sec.is_primary)

        worker = Thread(target=run_secondary, daemon=True)
        worker.start()
        worker.join(2)
        self.assertEqual(secondary_results, [False])
        self.assertTrue(woke.wait(1.0), "Primary wake callback did not fire within 1s")
        self.assertEqual(wake_count, 1)

        # 2. Same-thread contention also returns False and wakes listener without mutex recursion leak.
        woke.clear()
        same_thread_sec = si.acquire_single_instance(self.storage)
        self.assertFalse(same_thread_sec.is_primary)
        same_thread_sec.close()
        self.assertTrue(woke.wait(1.0), "Same-thread secondary did not wake primary within 1s")
        self.assertEqual(wake_count, 2)

        # 3. Cross-process contention wakes primary and exits cleanly as secondary.
        woke.clear()
        repo_root = Path(__file__).resolve().parent.parent
        child_code = (
            "import pathlib, sys; "
            "from backend.single_instance import acquire_single_instance; "
            "g = acquire_single_instance(pathlib.Path(sys.argv[1])); "
            "print('PRIMARY' if g.is_primary else 'SECONDARY'); "
            "g.close()"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", child_code, str(self.storage)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "SECONDARY")
        self.assertTrue(woke.wait(1.0), "Subprocess secondary did not wake primary within 1s")
        self.assertEqual(wake_count, 3)

        # 4. Closing primary is idempotent, removes owned instance.pid, and allows immediate re-acquisition.
        primary.close()
        primary.close()
        self.assertFalse(pid_file.exists())

        with si.acquire_single_instance(self.storage) as reacquired:
            self.assertTrue(reacquired.is_primary)
            self.assertEqual(pid_file.read_text(encoding="ascii").strip(), str(os.getpid()))

    @unittest.skipUnless(os.name == "nt", "Windows Win32 single-instance test")
    def test_sddl_failure_falls_back_cleanly_and_unowned_or_reparse_pid_is_protected(self):
        pid_file = self.storage.parent / "instance.pid"
        with patch.object(si, "_build_security_descriptor", return_value=(None, None)):
            with si.acquire_single_instance(self.storage) as guard:
                self.assertTrue(guard.is_primary)
                # Overwrite PID file with another PID; close() must NOT delete another owner's PID.
                pid_file.write_text("99999999", encoding="ascii")
            self.assertTrue(pid_file.exists())
            self.assertEqual(pid_file.read_text(encoding="ascii"), "99999999")

        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p.name == "instance.pid"):
            self.assertIsNone(si._read_pid_file(pid_file))

    def test_signal_existing_primary_falls_back_to_asfw_any_and_retries_open_event(self):
        pid_file = self.storage.parent / "instance.pid"
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("4242", encoding="ascii")

        fake_win32 = SimpleNamespace(
            user32=SimpleNamespace(AllowSetForegroundWindow=Mock(side_effect=[False, True])),
            kernel32=SimpleNamespace(
                OpenEventW=Mock(side_effect=[None, None, 777]),
                SetEvent=Mock(return_value=True),
                CloseHandle=Mock(return_value=True),
            ),
        )
        with patch.object(si, "sleep") as fake_sleep:
            si._signal_existing_primary(fake_win32, "Local\\ClaudeVMStudio.Wake.test", pid_file)

        self.assertEqual(
            [c.args for c in fake_win32.user32.AllowSetForegroundWindow.call_args_list],
            [(4242,), (si.ASFW_ANY,)],
        )
        self.assertEqual(fake_win32.kernel32.OpenEventW.call_count, 3)
        self.assertEqual(fake_sleep.call_count, 2)
        fake_win32.kernel32.SetEvent.assert_called_once_with(777)
        fake_win32.kernel32.CloseHandle.assert_called_once_with(777)


class LauncherSingleInstanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))

    def test_duplicate_desktop_launch_exits_zero_without_backend_or_webview(self):
        fake_guard = Mock(is_primary=False)
        with (
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher, "acquire_single_instance", return_value=fake_guard) as acquire,
            patch.object(launcher, "_desktop_module") as desktop_mod,
            patch.object(launcher, "ConfigStore") as config_store,
            patch.object(launcher, "LiveBackend") as live_backend,
            patch.object(launcher, "MockBackend") as mock_backend,
            patch.object(launcher, "_desktop") as desktop_run,
        ):
            rc = launcher.main([])

        self.assertEqual(rc, 0)
        acquire.assert_called_once_with(self.root / "state" / "webview")
        self.assertGreaterEqual(fake_guard.close.call_count, 1)
        desktop_mod.assert_not_called()
        config_store.assert_not_called()
        live_backend.assert_not_called()
        mock_backend.assert_not_called()
        desktop_run.assert_not_called()
        self.assertFalse((self.root / "state" / "webview").exists())

    def test_dev_http_does_not_acquire_single_instance(self):
        server = MagicMock()
        server.__enter__.return_value = server
        server.server_address = ("127.0.0.1", 18799)
        server.serve_forever.side_effect = KeyboardInterrupt
        with (
            patch.object(launcher, "acquire_single_instance") as acquire,
            patch.object(launcher, "ApiServer", return_value=server),
            patch("sys.stdout"),
        ):
            rc = launcher.main(["--mock", "--dev-http", "--port", "0"])

        self.assertEqual(rc, 0)
        acquire.assert_not_called()

    def test_primary_desktop_wires_guard_listener_to_tray_and_closes_guard_in_finally(self):
        index = self.root / "frontend" / "dist" / "index.html"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_bytes(b"<html>studio</html>")

        fake_guard = Mock(is_primary=True)
        fake_tray = Mock()
        webview_mock = SimpleNamespace(create_window=Mock(return_value=MagicMock()), start=Mock())

        with (
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher, "acquire_single_instance", return_value=fake_guard) as acquire,
            patch.object(launcher, "_desktop_module", return_value=webview_mock),
            patch.object(launcher, "set_process_app_id"),
            patch.object(launcher, "StudioTray", return_value=fake_tray),
        ):
            rc = launcher.main(["--mock"])

        self.assertEqual(rc, 0)
        acquire.assert_called_once_with(self.root / "state" / "webview")
        fake_tray.bind.assert_called_once()
        fake_guard.start_listener.assert_called_once_with(fake_tray.request_restore)
        fake_guard.close.assert_called_once_with()

    def test_primary_desktop_closes_guard_when_frontend_missing(self):
        fake_guard = Mock(is_primary=True)
        with (
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher, "acquire_single_instance", return_value=fake_guard),
            patch.object(launcher, "_desktop_module", return_value=SimpleNamespace()),
            patch("sys.stderr"),
        ):
            rc = launcher.main(["--mock"])

        self.assertEqual(rc, 1)
        fake_guard.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
