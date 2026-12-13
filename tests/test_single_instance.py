import ctypes
from ctypes import wintypes
import hashlib
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from backend import __main__ as launcher
from backend import single_instance as si
from backend.common import BackendError


class SingleInstanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.storage = self.root / "state" / "webview"

    def test_deterministic_key_and_per_key_pid_names(self):
        expected_norm = os.path.normcase(str(self.storage.resolve()))
        expected_key = hashlib.sha256(expected_norm.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(len(expected_key), 16)
        self.assertEqual(si.instance_key(self.storage), expected_key)
        mutex_name, wake_name, pid_file = si.instance_names(self.storage)
        self.assertEqual(mutex_name, f"Local\\ClaudeVMStudio.Desktop.{expected_key}")
        self.assertEqual(wake_name, f"Local\\ClaudeVMStudio.Wake.{expected_key}")
        self.assertEqual(si.ack_event_name(self.storage), f"Local\\ClaudeVMStudio.Ack.{expected_key}")
        self.assertEqual(pid_file, self.root / "state" / f"instance.{expected_key}.pid")

        mock_storage = self.root / "state" / "webview-mock"
        _, _, mock_pid_file = si.instance_names(mock_storage)
        self.assertNotEqual(pid_file, mock_pid_file)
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
    def test_win32_ctypes_signatures_flashwinfo_layout_and_sddl_builder(self):
        self.assertFalse(hasattr(si, "ASFW_ANY"))
        win32 = si._win32()
        self.assertIs(win32.HANDLE, ctypes.c_void_p)
        self.assertIs(win32.LPVOID, ctypes.c_void_p)
        self.assertIs(win32.LPCWSTR, ctypes.c_wchar_p)
        self.assertIs(win32.DWORD, wintypes.DWORD)
        self.assertIs(win32.UINT, wintypes.UINT)
        self.assertIs(win32.BOOL, wintypes.BOOL)
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(win32.FLASHWINFO), 32)

        p_handle = ctypes.POINTER(ctypes.c_void_p)
        p_dword = ctypes.POINTER(wintypes.DWORD)
        p_ulong = ctypes.POINTER(wintypes.ULONG)
        p_flash = ctypes.POINTER(win32.FLASHWINFO)

        expected_signatures = (
            (win32.kernel32.GetCurrentProcess, (), ctypes.c_void_p),
            (win32.kernel32.CloseHandle, (ctypes.c_void_p,), wintypes.BOOL),
            (win32.kernel32.LocalFree, (ctypes.c_void_p,), ctypes.c_void_p),
            (win32.kernel32.WaitForSingleObject, (ctypes.c_void_p, wintypes.DWORD), wintypes.DWORD),
            (
                win32.kernel32.WaitForMultipleObjects,
                (wintypes.DWORD, p_handle, wintypes.BOOL, wintypes.DWORD),
                wintypes.DWORD,
            ),
            (win32.kernel32.CreateMutexW, (ctypes.c_void_p, wintypes.BOOL, ctypes.c_wchar_p), ctypes.c_void_p),
            (win32.kernel32.ReleaseMutex, (ctypes.c_void_p,), wintypes.BOOL),
            (
                win32.kernel32.CreateEventW,
                (ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, ctypes.c_wchar_p),
                ctypes.c_void_p,
            ),
            (win32.kernel32.OpenEventW, (wintypes.DWORD, wintypes.BOOL, ctypes.c_wchar_p), ctypes.c_void_p),
            (win32.kernel32.SetEvent, (ctypes.c_void_p,), wintypes.BOOL),
            (win32.kernel32.ProcessIdToSessionId, (wintypes.DWORD, p_dword), wintypes.BOOL),
            (win32.advapi32.OpenProcessToken, (ctypes.c_void_p, wintypes.DWORD, p_handle), wintypes.BOOL),
            (
                win32.advapi32.GetTokenInformation,
                (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, p_dword),
                wintypes.BOOL,
            ),
            (win32.advapi32.ConvertSidToStringSidW, (ctypes.c_void_p, p_handle), wintypes.BOOL),
            (
                win32.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW,
                (ctypes.c_wchar_p, wintypes.DWORD, p_handle, p_ulong),
                wintypes.BOOL,
            ),
            (win32.user32.AllowSetForegroundWindow, (wintypes.DWORD,), wintypes.BOOL),
            (win32.user32.SetForegroundWindow, (ctypes.c_void_p,), wintypes.BOOL),
            (win32.user32.FlashWindowEx, (p_flash,), wintypes.BOOL),
        )
        for fn, expected_args, expected_res in expected_signatures:
            self.assertEqual(tuple(fn.argtypes), expected_args)
            self.assertIs(fn.restype, expected_res)

        full_sd, dacl_sd = si._build_security_descriptor(win32)
        try:
            self.assertIsNotNone(full_sd)
            self.assertIsNotNone(dacl_sd)
            self.assertGreater(full_sd, 0)
            self.assertGreater(dacl_sd, 0)
            self.assertNotEqual(full_sd, dacl_sd)
        finally:
            if full_sd:
                win32.kernel32.LocalFree(full_sd)
            if dacl_sd and dacl_sd != full_sd:
                win32.kernel32.LocalFree(dacl_sd)

    @unittest.skipUnless(os.name == "nt", "Windows Win32 single-instance test")
    def test_real_win32_primary_secondary_contention_wakeup_and_reacquire(self):
        woke = Event()
        wake_count = 0

        def on_wake():
            nonlocal wake_count
            wake_count += 1
            woke.set()

        _, _, pid_file = si.instance_names(self.storage)
        primary = si.acquire_single_instance(self.storage)
        self.addCleanup(primary.close)
        self.assertTrue(primary.is_primary)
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

        # 4. Closing primary is idempotent, removes owned instance.<key>.pid, and allows immediate re-acquisition.
        primary.close()
        primary.close()
        self.assertFalse(pid_file.exists())

        with si.acquire_single_instance(self.storage) as reacquired:
            self.assertTrue(reacquired.is_primary)
            self.assertEqual(pid_file.read_text(encoding="ascii").strip(), str(os.getpid()))

    @unittest.skipUnless(os.name == "nt", "Windows Win32 single-instance test")
    def test_exit_handoff_scenarios_a_b_c(self):
        win32 = si._win32()

        # Scenario A: Old primary closed its wake event and releases mutex shortly after; contender becomes primary.
        storage_a = self.root / "state" / "webview-a"
        mutex_a, _, _ = si.instance_names(storage_a)
        held_a, release_a = Event(), Event()

        def hold_then_exit():
            h_m = win32.kernel32.CreateMutexW(None, False, mutex_a)
            self.assertTrue(h_m)
            self.assertEqual(win32.kernel32.WaitForSingleObject(h_m, 0), si.WAIT_OBJECT_0)
            held_a.set()
            release_a.wait(2)
            win32.kernel32.ReleaseMutex(h_m)
            win32.kernel32.CloseHandle(h_m)

        holder_a = Thread(target=hold_then_exit, daemon=True)
        holder_a.start()
        self.assertTrue(held_a.wait(1))
        TimerThread = Thread(target=lambda: (sleep(0.06), release_a.set()), daemon=True)
        TimerThread.start()
        with si.acquire_single_instance(storage_a, timeout_sec=1.0) as promoted:
            self.assertTrue(promoted.is_primary)
        holder_a.join(2)

        # Scenario B: Primary holds mutex first and creates wake+ack events ~60ms later; secondary wakes it and gets ack.
        storage_b = self.root / "state" / "webview-b"
        mutex_b, wake_b, _ = si.instance_names(storage_b)
        ack_b = si.ack_event_name(storage_b)
        held_b, done_b, signaled_b = Event(), Event(), Event()

        def delayed_event_primary():
            h_m = win32.kernel32.CreateMutexW(None, False, mutex_b)
            self.assertEqual(win32.kernel32.WaitForSingleObject(h_m, 0), si.WAIT_OBJECT_0)
            held_b.set()
            sleep(0.06)
            h_w = win32.kernel32.CreateEventW(None, False, False, wake_b)
            h_a = win32.kernel32.CreateEventW(None, False, False, ack_b)
            try:
                if win32.kernel32.WaitForSingleObject(h_w, 1500) == si.WAIT_OBJECT_0:
                    signaled_b.set()
                    win32.kernel32.SetEvent(h_a)
                done_b.wait(2)
            finally:
                win32.kernel32.CloseHandle(h_a)
                win32.kernel32.CloseHandle(h_w)
                win32.kernel32.ReleaseMutex(h_m)
                win32.kernel32.CloseHandle(h_m)

        holder_b = Thread(target=delayed_event_primary, daemon=True)
        holder_b.start()
        self.assertTrue(held_b.wait(1))
        try:
            with si.acquire_single_instance(storage_b, timeout_sec=1.0) as sec:
                self.assertFalse(sec.is_primary)
            self.assertTrue(signaled_b.wait(1))
        finally:
            done_b.set()
            holder_b.join(2)

        # Scenario C: Broken/hung mutex owner never exposes or never acknowledges wake -> raises SINGLE_INSTANCE_UNAVAILABLE.
        storage_c1 = self.root / "state" / "webview-c1"
        mutex_c1, _, _ = si.instance_names(storage_c1)
        held_c1, done_c1 = Event(), Event()

        def hung_owner():
            h_m = win32.kernel32.CreateMutexW(None, False, mutex_c1)
            self.assertEqual(win32.kernel32.WaitForSingleObject(h_m, 0), si.WAIT_OBJECT_0)
            held_c1.set()
            done_c1.wait(2)
            win32.kernel32.ReleaseMutex(h_m)
            win32.kernel32.CloseHandle(h_m)

        holder_c1 = Thread(target=hung_owner, daemon=True)
        holder_c1.start()
        self.assertTrue(held_c1.wait(1))
        try:
            with self.assertRaises(BackendError) as ctx:
                si.acquire_single_instance(storage_c1, timeout_sec=0.12)
            self.assertEqual(ctx.exception.code, "SINGLE_INSTANCE_UNAVAILABLE")
        finally:
            done_c1.set()
            holder_c1.join(2)

        storage_c2 = self.root / "state" / "webview-c2"
        with si.acquire_single_instance(storage_c2) as rejecting_primary:
            rejecting_primary.start_listener(lambda: False)
            errors_c2 = []

            def contend_rejected():
                try:
                    si.acquire_single_instance(storage_c2, timeout_sec=0.12)
                except BackendError as exc:
                    errors_c2.append(exc.code)

            contender_c2 = Thread(target=contend_rejected, daemon=True)
            contender_c2.start()
            contender_c2.join(2)
            self.assertEqual(errors_c2, ["SINGLE_INSTANCE_UNAVAILABLE"])

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_m1_dying_primary_after_open_event_promotes_secondary_to_primary(self):
        primary_ready = Event()
        secondary_opened_events = Event()
        primary_closed = Event()

        def run_primary():
            primary = si.acquire_single_instance(self.storage)
            self.assertTrue(primary.is_primary)
            primary.start_listener(lambda: True)
            primary_ready.set()
            self.assertTrue(secondary_opened_events.wait(2))
            primary.close()
            primary_closed.set()

        primary_thread = Thread(target=run_primary, daemon=True)
        primary_thread.start()
        self.assertTrue(primary_ready.wait(2))

        orig_read_pid = si._read_pid_file
        read_calls = 0
        intercepted = False

        def pause_after_open_events(pid_file):
            nonlocal read_calls, intercepted
            read_calls += 1
            pid = orig_read_pid(pid_file)
            # 1st read is pre-signal snapshot; 2nd read is inside _signal_existing_primary after OpenEventW(wake & ack).
            if read_calls == 2 and not intercepted:
                intercepted = True
                secondary_opened_events.set()
                self.assertTrue(primary_closed.wait(2))
            return pid

        with patch.object(si, "_read_pid_file", side_effect=pause_after_open_events):
            with si.acquire_single_instance(self.storage, timeout_sec=1.5) as promoted:
                self.assertTrue(intercepted)
                self.assertTrue(promoted.is_primary)

        primary_thread.join(2)

        # Residual pre-signaled Ack + exiting primary still promotes secondary to primary.
        residual_storage = self.root / "state" / "webview-residual-ack"
        res_ready = Event()
        res_opened = Event()
        res_closed = Event()

        def run_residual_primary():
            primary = si.acquire_single_instance(residual_storage)
            self.assertTrue(primary.is_primary)
            primary.start_listener(lambda: True)
            # Pre-signal Ack as if an earlier secondary timed out before consuming its Ack.
            win32 = si._win32()
            win32.kernel32.SetEvent(primary._h_ack)
            res_ready.set()
            self.assertTrue(res_opened.wait(2))
            primary.close()
            res_closed.set()

        res_thread = Thread(target=run_residual_primary, daemon=True)
        res_thread.start()
        self.assertTrue(res_ready.wait(2))

        res_read_calls = 0
        intercepted_res = False

        def pause_with_residual_ack(pid_file):
            nonlocal res_read_calls, intercepted_res
            res_read_calls += 1
            pid = orig_read_pid(pid_file)
            if res_read_calls == 2 and not intercepted_res:
                intercepted_res = True
                res_opened.set()
                self.assertTrue(res_closed.wait(2))
            return pid

        with patch.object(si, "_read_pid_file", side_effect=pause_with_residual_ack):
            with si.acquire_single_instance(residual_storage, timeout_sec=1.5) as promoted_res:
                self.assertTrue(intercepted_res)
                self.assertTrue(promoted_res.is_primary)

        res_thread.join(2)

        # Post-Ack mutex recheck: primary genuinely ACKs the wake, then releases mutex right before recheck -> secondary promotes!
        post_ack_storage = self.root / "state" / "webview-post-ack-exit"
        pa_ready = Event()
        pa_acked = Event()
        pa_closed = Event()

        def run_post_ack_primary():
            primary = si.acquire_single_instance(post_ack_storage)
            self.assertTrue(primary.is_primary)

            def ack_then_signal():
                pa_acked.set()
                return True

            primary.start_listener(ack_then_signal)
            pa_ready.set()
            self.assertTrue(pa_acked.wait(2))
            # Wait briefly so _listen_loop finishes SetEvent(h_ack), then close primary while secondary is paused after _signal_existing_primary.
            sleep(0.02)
            primary.close()
            pa_closed.set()

        pa_thread = Thread(target=run_post_ack_primary, daemon=True)
        pa_thread.start()
        self.assertTrue(pa_ready.wait(2))

        orig_signal = si._signal_existing_primary
        saw_true_ack = False

        def signal_then_wait_primary_exit(*args, **kwargs):
            nonlocal saw_true_ack
            ok = orig_signal(*args, **kwargs)
            if ok and not saw_true_ack:
                saw_true_ack = True
                self.assertTrue(pa_closed.wait(2))
            return ok

        with patch.object(si, "_signal_existing_primary", side_effect=signal_then_wait_primary_exit):
            with si.acquire_single_instance(post_ack_storage, timeout_sec=1.5) as promoted_pa:
                self.assertTrue(saw_true_ack)
                self.assertTrue(promoted_pa.is_primary)

        pa_thread.join(2)

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_preexisting_manual_reset_wake_or_ack_event_rejected_until_closed(self):
        win32 = si._win32()
        _, wake_name, _ = si.instance_names(self.storage)
        ack_name = si.ack_event_name(self.storage)

        for target_name in (wake_name, ack_name):
            with self.subTest(target_name=target_name):
                squatter = win32.kernel32.CreateEventW(None, True, True, target_name)
                self.assertTrue(squatter)
                closed_squatter = False
                try:
                    with self.assertRaises(BackendError) as ctx:
                        si.acquire_single_instance(self.storage, timeout_sec=0.12)
                    self.assertEqual(ctx.exception.code, "SINGLE_INSTANCE_CONFLICT")

                    def delayed_close():
                        nonlocal closed_squatter
                        sleep(0.05)
                        win32.kernel32.CloseHandle(squatter)
                        closed_squatter = True

                    closer = Thread(target=delayed_close, daemon=True)
                    closer.start()
                    with si.acquire_single_instance(self.storage, timeout_sec=1.0) as guard:
                        self.assertTrue(guard.is_primary)
                    closer.join(2)
                finally:
                    if not closed_squatter:
                        win32.kernel32.CloseHandle(squatter)

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_low_integrity_1314_falls_back_to_dacl_only_never_none(self):
        class FakeSA(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL),
            ]

        seen_mutex_sds = []
        seen_named_event_sds = []
        freed = []
        next_handle = 5001

        def fake_create_mutex(sa_ptr, initial_owner, name):
            self.assertIsNotNone(sa_ptr, "CreateMutexW must never receive None SECURITY_ATTRIBUTES")
            sa = ctypes.cast(sa_ptr, ctypes.POINTER(FakeSA)).contents
            seen_mutex_sds.append(sa.lpSecurityDescriptor)
            if sa.lpSecurityDescriptor == 101:
                ctypes.set_last_error(si.ERROR_PRIVILEGE_NOT_HELD)
                return None
            ctypes.set_last_error(0)
            return 5001

        def fake_create_event(sa_ptr, manual_reset, initial_state, name):
            nonlocal next_handle
            next_handle += 1
            if name is not None:
                self.assertIsNotNone(sa_ptr, "Named CreateEventW must never receive None SECURITY_ATTRIBUTES")
                sa = ctypes.cast(sa_ptr, ctypes.POINTER(FakeSA)).contents
                seen_named_event_sds.append(sa.lpSecurityDescriptor)
                ctypes.set_last_error(0)
                return next_handle
            ctypes.set_last_error(0)
            return next_handle

        fake_win32 = SimpleNamespace(
            HANDLE=ctypes.c_void_p,
            DWORD=wintypes.DWORD,
            SECURITY_ATTRIBUTES=FakeSA,
            kernel32=SimpleNamespace(
                CreateMutexW=Mock(side_effect=fake_create_mutex),
                WaitForSingleObject=Mock(return_value=si.WAIT_OBJECT_0),
                CreateEventW=Mock(side_effect=fake_create_event),
                SetEvent=Mock(return_value=True),
                ReleaseMutex=Mock(return_value=True),
                CloseHandle=Mock(return_value=True),
                LocalFree=Mock(side_effect=lambda ptr: freed.append(ptr)),
            ),
            user32=SimpleNamespace(),
        )

        with (
            patch.object(si, "_win32", return_value=fake_win32),
            patch.object(si, "_build_security_descriptor", return_value=(101, 202)),
        ):
            with si.acquire_single_instance(self.storage) as guard:
                self.assertTrue(guard.is_primary)

        self.assertEqual(seen_mutex_sds, [101, 202])
        self.assertEqual(seen_named_event_sds, [202, 202])
        self.assertEqual(freed, [101, 202])

        # Event-stage 1314 fallback: CreateMutexW succeeds with 101 while CreateEventW returns 1314 on 101 and retries 202.
        seen_mutex_sds.clear()
        seen_named_event_sds.clear()
        freed.clear()

        def mutex_ok_101(sa_ptr, initial_owner, name):
            sa = ctypes.cast(sa_ptr, ctypes.POINTER(FakeSA)).contents
            seen_mutex_sds.append(sa.lpSecurityDescriptor)
            ctypes.set_last_error(0)
            return 5101

        def event_1314_on_101(sa_ptr, manual_reset, initial_state, name):
            nonlocal next_handle
            next_handle += 1
            if name is not None:
                sa = ctypes.cast(sa_ptr, ctypes.POINTER(FakeSA)).contents
                seen_named_event_sds.append(sa.lpSecurityDescriptor)
                if sa.lpSecurityDescriptor == 101:
                    ctypes.set_last_error(si.ERROR_PRIVILEGE_NOT_HELD)
                    return None
            ctypes.set_last_error(0)
            return next_handle

        fake_win32.kernel32.CreateMutexW.side_effect = mutex_ok_101
        fake_win32.kernel32.CreateEventW.side_effect = event_1314_on_101
        with (
            patch.object(si, "_win32", return_value=fake_win32),
            patch.object(si, "_build_security_descriptor", return_value=(101, 202)),
        ):
            with si.acquire_single_instance(self.storage) as guard_ev:
                self.assertTrue(guard_ev.is_primary)
        self.assertEqual(seen_mutex_sds, [101])
        self.assertEqual(seen_named_event_sds, [101, 202, 202])
        self.assertEqual(freed, [101, 202])

        # Complete SDDL builder failure raises SINGLE_INSTANCE_FAILED rather than calling CreateMutexW(None, ...).
        fake_win32.kernel32.CreateMutexW.reset_mock()
        with (
            patch.object(si, "_win32", return_value=fake_win32),
            patch.object(si, "_build_security_descriptor", return_value=(None, None)),
        ):
            with self.assertRaises(BackendError) as ctx:
                si.acquire_single_instance(self.storage)
            self.assertEqual(ctx.exception.code, "SINGLE_INSTANCE_FAILED")
        fake_win32.kernel32.CreateMutexW.assert_not_called()

        # ERROR_ACCESS_DENIED post-Ack recheck: if restricted primary exits right after Ack (even without readable PID), contender promotes!
        denied_calls = 0

        def denied_once_then_open(sa_ptr, initial_owner, name):
            nonlocal denied_calls
            denied_calls += 1
            if denied_calls == 1:
                ctypes.set_last_error(si.ERROR_ACCESS_DENIED)
                return None
            ctypes.set_last_error(0)
            return 5200 + denied_calls

        fake_win32.kernel32.CreateMutexW.side_effect = denied_once_then_open
        fake_win32.kernel32.CreateEventW.side_effect = fake_create_event
        with (
            patch.object(si, "_win32", return_value=fake_win32),
            patch.object(si, "_build_security_descriptor", return_value=(101, 202)),
            patch.object(si, "_signal_existing_primary", return_value=True),
            patch.object(si, "_read_pid_file", return_value=None),
        ):
            with si.acquire_single_instance(self.storage, timeout_sec=1.0) as promoted_denied:
                self.assertTrue(promoted_denied.is_primary)
        self.assertEqual(denied_calls, 3)

    def test_signal_existing_primary_validates_same_session_waits_for_ack_and_never_uses_asfw_any(self):
        _, wake_name, pid_file = si.instance_names(self.storage)
        ack_name = si.ack_event_name(self.storage)
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        other_pid = os.getpid() + 100
        pid_file.write_text(str(other_pid), encoding="ascii")

        # 1. Missing wake or ack event returns False immediately and closes any opened handle.
        missing_win32 = SimpleNamespace(
            DWORD=wintypes.DWORD,
            user32=SimpleNamespace(AllowSetForegroundWindow=Mock()),
            kernel32=SimpleNamespace(
                OpenEventW=Mock(side_effect=[None, 776, None]),
                ProcessIdToSessionId=Mock(),
                SetEvent=Mock(),
                WaitForSingleObject=Mock(),
                CloseHandle=Mock(),
            ),
        )
        self.assertFalse(si._signal_existing_primary(missing_win32, wake_name, ack_name, pid_file))
        self.assertFalse(si._signal_existing_primary(missing_win32, wake_name, ack_name, pid_file))
        missing_win32.user32.AllowSetForegroundWindow.assert_not_called()
        missing_win32.kernel32.SetEvent.assert_not_called()
        missing_win32.kernel32.CloseHandle.assert_called_once_with(776)

        # 2. Matching session grants foreground strictly to owner_pid, signals wake, waits for ack, and closes both handles.
        def same_session(pid, out_ptr):
            ctypes.cast(out_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = 1
            return True

        same_win32 = SimpleNamespace(
            DWORD=wintypes.DWORD,
            user32=SimpleNamespace(AllowSetForegroundWindow=Mock(return_value=False)),
            kernel32=SimpleNamespace(
                OpenEventW=Mock(side_effect=[777, 877]),
                ProcessIdToSessionId=Mock(side_effect=same_session),
                SetEvent=Mock(return_value=True),
                WaitForSingleObject=Mock(return_value=si.WAIT_OBJECT_0),
                CloseHandle=Mock(return_value=True),
            ),
        )
        self.assertTrue(si._signal_existing_primary(same_win32, wake_name, ack_name, pid_file))
        same_win32.user32.AllowSetForegroundWindow.assert_called_once_with(other_pid)
        same_win32.kernel32.SetEvent.assert_called_once_with(777)
        self.assertEqual(
            [c.args for c in same_win32.kernel32.WaitForSingleObject.call_args_list],
            [(877, 0), (877, si.DEFAULT_ACK_TIMEOUT_MS)],
        )
        self.assertEqual([c.args[0] for c in same_win32.kernel32.CloseHandle.call_args_list], [777, 877])

        # 3. Unacknowledged wake returns False while still closing both handles in finally.
        timeout_win32 = SimpleNamespace(
            DWORD=wintypes.DWORD,
            user32=SimpleNamespace(AllowSetForegroundWindow=Mock(return_value=True)),
            kernel32=SimpleNamespace(
                OpenEventW=Mock(side_effect=[779, 879]),
                ProcessIdToSessionId=Mock(side_effect=same_session),
                SetEvent=Mock(return_value=True),
                WaitForSingleObject=Mock(return_value=si.WAIT_TIMEOUT),
                CloseHandle=Mock(return_value=True),
            ),
        )
        self.assertFalse(si._signal_existing_primary(timeout_win32, wake_name, ack_name, pid_file, ack_timeout_ms=120))
        self.assertEqual(
            [c.args for c in timeout_win32.kernel32.WaitForSingleObject.call_args_list],
            [(879, 0), (879, 120)],
        )
        self.assertEqual([c.args[0] for c in timeout_win32.kernel32.CloseHandle.call_args_list], [779, 879])

        # 4. Mismatched session skips AllowSetForegroundWindow completely and still signals wake + awaits ack.
        def diff_session(pid, out_ptr):
            ctypes.cast(out_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = 1 if pid == os.getpid() else 2
            return True

        diff_win32 = SimpleNamespace(
            DWORD=wintypes.DWORD,
            user32=SimpleNamespace(AllowSetForegroundWindow=Mock()),
            kernel32=SimpleNamespace(
                OpenEventW=Mock(side_effect=[778, 878]),
                ProcessIdToSessionId=Mock(side_effect=diff_session),
                SetEvent=Mock(return_value=True),
                WaitForSingleObject=Mock(return_value=si.WAIT_OBJECT_0),
                CloseHandle=Mock(return_value=True),
            ),
        )
        self.assertTrue(si._signal_existing_primary(diff_win32, wake_name, ack_name, pid_file))
        diff_win32.user32.AllowSetForegroundWindow.assert_not_called()
        diff_win32.kernel32.SetEvent.assert_called_once_with(778)

        # 5. Bogus 0xFFFFFFFF PID in PID file is rejected and never forwarded as ASFW_ANY.
        pid_file.write_text(str(0xFFFFFFFF), encoding="ascii")
        same_win32.user32.AllowSetForegroundWindow.reset_mock()
        same_win32.kernel32.OpenEventW.side_effect = [780, 880]
        self.assertTrue(si._signal_existing_primary(same_win32, wake_name, ack_name, pid_file))
        same_win32.user32.AllowSetForegroundWindow.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_set_foreground_window_flashes_taskbar_when_denied(self):
        class FakeFlashInfo(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", ctypes.c_void_p),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        captured = []

        def fake_flash(ptr):
            info = ctypes.cast(ptr, ctypes.POINTER(FakeFlashInfo)).contents
            captured.append((info.cbSize, info.hwnd, info.dwFlags, info.uCount, info.dwTimeout))
            return True

        fake_win32 = SimpleNamespace(
            FLASHWINFO=FakeFlashInfo,
            user32=SimpleNamespace(
                SetForegroundWindow=Mock(side_effect=[0, 1]),
                FlashWindowEx=Mock(side_effect=fake_flash),
            ),
        )
        with patch.object(si, "_win32", return_value=fake_win32):
            self.assertFalse(si.set_foreground_window(0x12345678))
            self.assertTrue(si.set_foreground_window(0x12345678))

        self.assertEqual(
            captured,
            [(ctypes.sizeof(FakeFlashInfo), 0x12345678, 0x0F, 3, 0)],
        )
        self.assertEqual(fake_win32.user32.FlashWindowEx.call_count, 1)

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_owner_thread_release_mutex_locked_stop_signal_and_listener_active_cleanup(self):
        events = []
        fake_win32 = SimpleNamespace(
            HANDLE=ctypes.c_void_p,
            kernel32=SimpleNamespace(
                ReleaseMutex=Mock(side_effect=lambda h: events.append(("release", h)) or True),
                CloseHandle=Mock(side_effect=lambda h: events.append(("close", h)) or True),
                SetEvent=Mock(side_effect=lambda h: events.append(("set", h)) or True),
                WaitForMultipleObjects=Mock(return_value=si.WAIT_OBJECT_0),
            ),
        )

        # 1. Cross-thread close signals h_stop under lock, skips ReleaseMutex (wrong thread), and closes all handles.
        cross_guard = si.SingleInstanceGuard(
            is_primary=True,
            owner_tid=-1,
            win32=fake_win32,
            h_mutex=11,
            h_wake=22,
            h_ack=25,
            h_stop=33,
        )
        cross_guard.close()
        fake_win32.kernel32.ReleaseMutex.assert_not_called()
        self.assertEqual(
            events,
            [("set", 33), ("close", 11), ("close", 22), ("close", 25), ("close", 33)],
        )

        # 2. thread.start() RuntimeError rolls back _listener / _listener_active and leaves handles closable.
        events.clear()
        rollback_guard = si.SingleInstanceGuard(
            is_primary=True,
            owner_tid=si.get_ident(),
            win32=fake_win32,
            h_mutex=44,
            h_wake=55,
            h_ack=58,
            h_stop=66,
        )
        bad_thread = Mock()
        bad_thread.start.side_effect = RuntimeError("thread limit reached")
        with patch.object(si, "Thread", return_value=bad_thread):
            with self.assertRaises(RuntimeError):
                rollback_guard.start_listener(lambda: None)
        self.assertIsNone(rollback_guard._listener)
        self.assertFalse(rollback_guard._listener_active)
        rollback_guard.close()
        fake_win32.kernel32.ReleaseMutex.assert_called_once_with(44)
        self.assertEqual(
            events,
            [("set", 66), ("release", 44), ("close", 44), ("close", 55), ("close", 58), ("close", 66)],
        )

        # 3. Deferred cleanup via _listener_active when callback outlives join timeout, and h_stop is never signaled after close.
        in_callback, finish_callback = Event(), Event()
        closed_handles = []
        signaled_handles = []
        wait_calls = 0

        def slow_wait(count, handles, wait_all, timeout):
            nonlocal wait_calls
            wait_calls += 1
            return si.WAIT_OBJECT_0 + 1 if wait_calls == 1 else si.WAIT_OBJECT_0

        def checked_set_event(h):
            self.assertNotIn(h, closed_handles, "SetEvent must never be called on a closed handle")
            signaled_handles.append(h)
            return True

        slow_win32 = SimpleNamespace(
            HANDLE=ctypes.c_void_p,
            kernel32=SimpleNamespace(
                ReleaseMutex=Mock(return_value=True),
                CloseHandle=Mock(side_effect=lambda h: closed_handles.append(h) or True),
                SetEvent=Mock(side_effect=checked_set_event),
                WaitForMultipleObjects=Mock(side_effect=slow_wait),
            ),
        )
        deferred_guard = si.SingleInstanceGuard(
            is_primary=True,
            owner_tid=si.get_ident(),
            win32=slow_win32,
            h_mutex=77,
            h_wake=88,
            h_ack=92,
            h_stop=99,
        )

        def slow_wake():
            in_callback.set()
            finish_callback.wait(2)
            return True

        with patch.object(si, "LISTENER_JOIN_TIMEOUT_SEC", 0.02):
            deferred_guard.start_listener(slow_wake)
            self.assertTrue(in_callback.wait(1))
            deferred_guard.close()
            # Only h_mutex (77) was closed during close(); h_wake (88), h_ack (92), h_stop (99) remain alive for listener!
            self.assertEqual(closed_handles, [77])
            self.assertEqual(signaled_handles, [99])
            finish_callback.set()
            deferred_guard._listener.join(2)

        # Because _closed became True while slow_wake blocked, h_ack (92) was NOT signaled after close!
        self.assertEqual(signaled_handles, [99])
        self.assertEqual(closed_handles, [77, 88, 92, 99])

    def test_atomic_pid_file_replacement_hardlink_and_reparse_rejection(self):
        _, _, pid_file = si.instance_names(self.storage)
        pid_file.parent.mkdir(parents=True, exist_ok=True)

        # Hardlink protection: read and unlink refuse st_nlink > 1, and atomic write breaks the link safely.
        victim = pid_file.parent / "victim.txt"
        victim.write_text("1234", encoding="ascii")
        os.link(victim, pid_file)
        self.assertGreater(pid_file.lstat().st_nlink, 1)

        self.assertIsNone(si._read_pid_file(pid_file))
        si._remove_owned_pid_file(pid_file, 1234)
        self.assertTrue(pid_file.exists())
        self.assertEqual(victim.read_text(encoding="ascii"), "1234")

        si._write_pid_file(pid_file, 5678)
        self.assertEqual(victim.read_text(encoding="ascii"), "1234")
        self.assertEqual(victim.lstat().st_nlink, 1)
        self.assertEqual(pid_file.lstat().st_nlink, 1)
        self.assertEqual(si._read_pid_file(pid_file), 5678)

        # Unowned PID file is preserved.
        si._remove_owned_pid_file(pid_file, 9999)
        self.assertTrue(pid_file.exists())
        si._remove_owned_pid_file(pid_file, 5678)
        self.assertFalse(pid_file.exists())

        # Reparse/symlink PID file is rejected.
        si._write_pid_file(pid_file, 5678)
        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p.name == pid_file.name):
            self.assertIsNone(si._read_pid_file(pid_file))


class LauncherSingleInstanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))

    def test_desktop_storage_dir_isolates_mock_and_custom_config(self):
        custom_cfg = self.root / "profiles" / "alt.json"
        custom_cfg.parent.mkdir(parents=True, exist_ok=True)
        custom_cfg.write_text("{}", encoding="utf-8")
        suffix = si.instance_key(custom_cfg.resolve())
        appdata_root = self.root / "appdata"
        appdata_cfg = appdata_root / "ClaudeVM-Studio" / "config.json"

        with patch.object(launcher, "ROOT", self.root), patch.dict(os.environ, {"APPDATA": str(appdata_root)}):
            self.assertEqual(
                launcher._desktop_storage_dir(None, mock=False),
                self.root / "state" / "webview",
            )
            self.assertEqual(
                launcher._desktop_storage_dir(self.root / "config.local.json", mock=False),
                self.root / "state" / "webview",
            )
            self.assertEqual(
                launcher._desktop_storage_dir(None, mock=True),
                self.root / "state" / "webview-mock",
            )
            self.assertEqual(
                launcher._desktop_storage_dir(custom_cfg, mock=False),
                self.root / "state" / f"webview-{suffix}",
            )
            self.assertEqual(
                launcher._desktop_storage_dir(custom_cfg, mock=True),
                self.root / "state" / f"webview-mock-{suffix}",
            )

            # When ROOT/config.local.json is absent and %APPDATA%\ClaudeVM-Studio\config.json exists,
            # default launch and explicit --config <appdata_cfg> share the exact same key, distinct from explicit config.local.json.
            appdata_cfg.parent.mkdir(parents=True, exist_ok=True)
            appdata_cfg.write_text("{}", encoding="utf-8")
            appdata_suffix = si.instance_key(appdata_cfg.resolve())
            self.assertEqual(
                launcher._desktop_storage_dir(None, mock=False),
                self.root / "state" / f"webview-{appdata_suffix}",
            )
            self.assertEqual(
                launcher._desktop_storage_dir(appdata_cfg, mock=False),
                self.root / "state" / f"webview-{appdata_suffix}",
            )
            self.assertEqual(
                launcher._desktop_storage_dir(self.root / "config.local.json", mock=False),
                self.root / "state" / "webview",
            )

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
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher, "ConfigStore", return_value=Mock()) as config_store,
            patch.object(launcher, "MockBackend", return_value=Mock()),
            patch.object(launcher, "BackendAPI", return_value=Mock()),
            patch.object(launcher, "acquire_single_instance") as acquire,
            patch.object(launcher, "ApiServer", return_value=server),
            patch("sys.stdout"),
        ):
            rc = launcher.main(["--mock", "--dev-http", "--port", "0"])

        self.assertEqual(rc, 0)
        acquire.assert_not_called()
        config_store.assert_called_once_with(None, mock=True)

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_primary_live_desktop_isolates_storage_wires_on_exit_and_closes_guard_before_backend(self):
        index = self.root / "frontend" / "dist" / "index.html"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_bytes(b"<html>studio</html>")
        custom_cfg = self.root / "custom.json"
        custom_cfg.write_text("{}", encoding="utf-8")
        expected_storage = self.root / "state" / f"webview-{si.instance_key(custom_cfg.resolve())}"

        order = []
        created_backends = []

        class FakeLiveBackend:
            def __init__(self, store, *, desktop=False):
                self.store = store
                self.desktop = desktop
                self.dock = None
                created_backends.append(self)

            def close(self):
                order.append("backend.close")

        fake_guard = Mock(is_primary=True)
        fake_guard.close.side_effect = lambda: order.append("guard.close")
        fake_tray = Mock()
        fake_tray.dispose.side_effect = lambda: order.append("tray.dispose")
        fake_store = Mock()
        webview_mock = SimpleNamespace(create_window=Mock(return_value=MagicMock()), start=Mock())

        with (
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher, "acquire_single_instance", return_value=fake_guard) as acquire,
            patch.object(launcher, "_desktop_module", return_value=webview_mock),
            patch.object(launcher, "ConfigStore", return_value=fake_store) as config_store,
            patch.object(launcher, "LiveBackend", FakeLiveBackend),
            patch.object(launcher, "MockBackend") as mock_backend,
            patch.object(launcher, "BackendAPI", return_value=Mock()),
            patch.object(launcher, "set_process_app_id"),
            patch.object(launcher, "StudioTray", return_value=fake_tray) as tray_cls,
        ):
            rc = launcher.main(["--config", str(custom_cfg)])

        self.assertEqual(rc, 0)
        config_store.assert_called_once_with(custom_cfg, mock=False)
        mock_backend.assert_not_called()
        self.assertEqual(len(created_backends), 1)
        self.assertTrue(created_backends[0].desktop)
        acquire.assert_called_once_with(expected_storage)
        self.assertEqual(webview_mock.start.call_args.kwargs["storage_path"], str(expected_storage))
        self.assertIsNone(tray_cls.call_args.kwargs.get("on_exit"))
        fake_tray.bind.assert_called_once()
        fake_guard.start_listener.assert_called_once_with(fake_tray.request_restore)
        self.assertLess(order.index("guard.close"), order.index("backend.close"))

    @unittest.skipUnless(os.name == "nt", "Windows-only Win32 test")
    def test_primary_mock_desktop_isolates_storage_without_calling_backend_close(self):
        index = self.root / "frontend" / "dist" / "index.html"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_bytes(b"<html>studio</html>")
        custom_cfg = self.root / "custom.json"
        custom_cfg.write_text("{}", encoding="utf-8")
        expected_storage = self.root / "state" / f"webview-mock-{si.instance_key(custom_cfg.resolve())}"

        order = []

        class FakeLiveBackend:
            pass

        class FakeMockBackend:
            def __init__(self, store):
                self.store = store
                self.dock = None

        fake_guard = Mock(is_primary=True)
        fake_guard.close.side_effect = lambda: order.append("guard.close")
        fake_tray = Mock()
        fake_tray.dispose.side_effect = lambda: order.append("tray.dispose")
        webview_mock = SimpleNamespace(create_window=Mock(return_value=MagicMock()), start=Mock())

        with (
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher, "acquire_single_instance", return_value=fake_guard) as acquire,
            patch.object(launcher, "_desktop_module", return_value=webview_mock),
            patch.object(launcher, "ConfigStore", return_value=Mock()) as config_store,
            patch.object(launcher, "LiveBackend", FakeLiveBackend),
            patch.object(launcher, "MockBackend", FakeMockBackend),
            patch.object(launcher, "BackendAPI", return_value=Mock()),
            patch.object(launcher, "set_process_app_id"),
            patch.object(launcher, "StudioTray", return_value=fake_tray) as tray_cls,
        ):
            rc = launcher.main(["--mock", "--config", str(custom_cfg)])

        self.assertEqual(rc, 0)
        config_store.assert_called_once_with(custom_cfg, mock=True)
        acquire.assert_called_once_with(expected_storage)
        self.assertEqual(webview_mock.start.call_args.kwargs["storage_path"], str(expected_storage))
        self.assertIsNone(tray_cls.call_args.kwargs.get("on_exit"))
        self.assertEqual(order, ["tray.dispose", "guard.close", "guard.close"])

    def test_primary_desktop_closes_guard_when_frontend_missing(self):
        fake_guard = Mock(is_primary=True)
        with (
            patch.object(launcher, "ROOT", self.root),
            patch.object(launcher, "acquire_single_instance", return_value=fake_guard) as acquire,
            patch.object(launcher, "_desktop_module", return_value=SimpleNamespace()),
            patch.object(launcher, "ConfigStore") as config_store,
            patch("sys.stderr"),
        ):
            rc = launcher.main(["--mock"])

        self.assertEqual(rc, 1)
        acquire.assert_called_once_with(self.root / "state" / "webview-mock")
        config_store.assert_not_called()
        fake_guard.close.assert_called_once_with()

    def test_desktop_http_port_and_exclusive_wsgi_server_prevent_port_collision(self):
        with patch.object(launcher, "ROOT", self.root):
            default_storage = self.root / "state" / "webview"
            mock_storage = self.root / "state" / "webview-mock"
            self.assertEqual(launcher._desktop_http_port(default_storage), launcher.DEFAULT_DESKTOP_HTTP_PORT)
            self.assertGreaterEqual(launcher._desktop_http_port(mock_storage), 42100)

        # Force two servers onto the EXACT same preferred port concurrently: OS exclusive bind must assign distinct live ports.
        def dummy_app(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        srv1, port1 = launcher._bind_exclusive_wsgi_server(dummy_app, 42851)
        try:
            srv2, port2 = launcher._bind_exclusive_wsgi_server(dummy_app, port1)
            try:
                self.assertNotEqual(port1, port2)
                self.assertGreater(port2, 0)
            finally:
                srv2.server_close()
        finally:
            srv1.server_close()


if __name__ == "__main__":
    unittest.main()
