import base64
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from backend.adapters.egress import EgressAdapter, TraceCancellation, fetch_trace, socks_connect
from backend.adapters.hyperv import HyperVAdapter
from backend.adapters.windows import powershell, restart_task
from backend.adapters.services import ServiceAdapter
from backend.api import BackendAPI
from backend.common import ROOT, BackendError, iso_utc, read_json
from backend.rdp_dock import RdpDock, _append_fullscreen_log, read_credential


class RdpDockTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.config = read_json(ROOT / "config.example.json")["vm"]
        self.config["credential_ref"] = "demo.credential.xml"
        self.layout = {
            "visible": True, "hidden": False, "x": 10, "y": 20, "width": 880, "height": 640,
            "viewport_width": 1000, "viewport_height": 800, "corner_radius": 20,
        }
        self.form = SimpleNamespace(
            Controls=Mock(),
            ClientSize=SimpleNamespace(Width=1250, Height=1000),
        )
        self.form.Controls.GetChildIndex.return_value = 0
        self.host = Mock(ConnectionState=1, DisplayGeneration=1, Status="Connected", Resolution="1100x800")
        self.host.ResizeSession.return_value = True
        self.dock = RdpDock(native_dir=self.temp)
        self.dock.bind(SimpleNamespace(native=self.form))
        self.dock._ui_thread_id = get_ident()
        self.dock._accept_ui = True
        self.dock._bounds_type = lambda *args: args
        self.dock._uint_type = int
        self.dock._host_type = lambda: self.host

    def run_from_worker(self, operation):
        queued = Event()
        enqueue = self.dock._ui_calls.put_nowait

        def put(item):
            enqueue(item)
            queued.set()

        with patch.object(self.dock._ui_calls, "put_nowait", side_effect=put), ThreadPoolExecutor(1) as worker:
            pending = worker.submit(operation)
            pending.add_done_callback(lambda _result: queued.set())
            while not pending.done():
                self.assertTrue(queued.wait(1))
                queued.clear()
                self.dock._drain_ui()
            return pending.result()

    def test_running_ui_timeout_returns_without_waiting_and_fences_completion(self):
        running, release, failed = Event(), Event(), Event()
        self.dock._host = self.host
        queued = Event()
        enqueue = self.dock._ui_calls.put_nowait
        errors = []
        bounded = []

        def put(item):
            enqueue(item)
            queued.set()

        def operation(_form):
            running.set()
            release.wait(2)
            self.host.Visible = True

        def request():
            try:
                self.dock._on_ui(operation, lambda: None)
            except BackendError as exc:
                errors.append(exc.code)
                failed.set()

        def unblock():
            if running.wait(1):
                bounded.append(failed.wait(0.5))
            release.set()

        with patch("backend.rdp_dock.UI_TIMEOUT_SEC", 0.05), patch.object(self.dock._ui_calls, "put_nowait", side_effect=put):
            worker, verifier = Thread(target=request), Thread(target=unblock)
            worker.start()
            verifier.start()
            self.assertTrue(queued.wait(1))
            self.dock._drain_ui()
            worker.join(1)
            verifier.join(1)
        self.assertEqual(bounded, [True])
        self.assertEqual(errors, ["NATIVE_RDP_FAILED"])
        self.assertFalse(self.host.Visible)
        with self.assertRaises(BackendError):
            self.dock.update_layout(self.layout)
        self.host.IsDisposed = False
        self.host.DetachAndDispose.return_value = SimpleNamespace(IsCompleted=True, IsFaulted=False, IsCanceled=False, Result=False)
        with self.assertRaises(BackendError):
            self.dock.quiesce()
        self.assertIs(self.dock._host, self.host)
        self.assertIsNone(self.dock._detach_task)
        self.assertTrue(self.dock._tainted)
        with self.assertRaises(BackendError):
            self.dock.quiesce()
        self.assertEqual(self.host.DetachAndDispose.call_count, 2)
        self.host.DetachAndDispose.return_value = SimpleNamespace(IsCompleted=True, IsFaulted=False, IsCanceled=False, Result=True)
        self.dock.quiesce()
        self.assertIsNone(self.dock._host)
        self.assertFalse(self.dock._tainted)
        self.assertTrue(self.dock._gate_closed)

    def test_tainted_dock_permits_hide_exit_fullscreen_and_disconnect_while_blocking_show(self):
        self.dock._host = self.host
        self.host.Visible = True
        self.dock._fullscreen_state["active"] = True
        self.dock._close_gate(tainted=True)
        self.assertTrue(self.dock.tainted)

        for blocked in (
            {**self.layout, "visible": True, "hidden": False},
            {**self.layout, "visible": True, "hidden": True, "require_hidden_ack": True},
        ):
            with self.subTest(blocked=blocked), self.assertRaises(BackendError) as raised:
                self.dock.update_layout({**blocked, "_generation": self.dock.layout_generation})
            self.assertEqual(raised.exception.code, "NATIVE_RDP_FAILED")

        with self.assertRaises(BackendError) as raised:
            self.dock.set_fullscreen(True)
        self.assertEqual(raised.exception.code, "NATIVE_RDP_FAILED")

        fullscreen_calls = []

        def fake_fullscreen(_form, state, enabled, **kwargs):
            fullscreen_calls.append((enabled, kwargs.get("animate")))
            state["active"] = enabled
            return enabled

        with patch("backend.rdp_dock.apply_window_fullscreen", side_effect=fake_fullscreen):
            self.assertEqual(self.dock.set_fullscreen(False, animate=True), {"fullscreen": False})
        self.assertFalse(self.dock.is_fullscreen())
        self.assertEqual(fullscreen_calls, [(False, False), (False, False)])

        hide_result = self.dock.update_layout({
            **self.layout, "hidden": True, "visible": False, "require_hidden_ack": True,
            "_generation": self.dock.layout_generation,
        })
        self.assertTrue(hide_result["hidden_ack"])
        self.assertFalse(self.host.Visible)
        self.assertTrue(self.dock.tainted)
        with self.assertRaises(BackendError):
            self.dock.update_layout({
                **self.layout, "visible": True, "hidden": False, "_generation": self.dock.layout_generation,
            })

        self.host.DetachAndDispose.return_value = SimpleNamespace(
            IsCompleted=True, IsFaulted=False, IsCanceled=False, Result=True,
        )
        with patch("backend.rdp_dock.apply_window_fullscreen", return_value=False):
            disconnected = self.dock.disconnect()
        self.assertEqual(disconnected["connection_state"], 0)
        self.assertFalse(self.dock.tainted)

        # Re-taint and verify connect() also recovers via quiesce() and unblocks visible=True.
        self.dock._host = self.host
        self.host.IsDisposed = False
        self.host.ConnectionState = 0
        self.host.Open.side_effect = lambda *_args: setattr(self.host, "ConnectionState", 1)
        self.dock._close_gate(tainted=True)
        with (
            patch.object(self.dock, "ensure_available"),
            patch("backend.rdp_dock.read_credential", return_value=("", "fixture", "fixture")),
            patch("backend.rdp_dock.apply_window_fullscreen", return_value=False),
        ):
            connected = self.dock.connect(self.config, self.temp)
        self.assertFalse(self.dock.tainted)
        self.assertEqual(connected["connection_state"], 1)
        shown = self.dock.update_layout({
            **self.layout, "visible": True, "hidden": False, "_generation": self.dock.layout_generation,
        })
        self.assertTrue(shown["attached"])
        self.assertTrue(self.host.Visible)

    def test_connect_uses_exact_signature_and_invokes_ui_thread(self):
        identity = ("", "fixture-" + uuid4().hex, uuid4().hex)
        rdp = self.config["rdp"]
        rdp["allowed_drive_letter"] = "D"
        self.host.Open.side_effect = lambda *_args: self.assertEqual(get_ident(), self.dock._ui_thread_id)
        with patch.object(self.dock, "ensure_available"), patch("backend.rdp_dock.read_credential", return_value=identity):
            result = self.run_from_worker(lambda: self.dock.connect(self.config, self.temp))
        self.assertTrue(result["attached"])
        self.form.Controls.Add.assert_called_once_with(self.host)
        self.host.Open.assert_called_once_with(
            rdp["host"], rdp["port"], *identity, rdp["redirect_clipboard"], False, "",
        )
        self.assertNotIn(identity[2], json.dumps(result))

    def test_fixed_rdp_modes_keep_host_layout_but_skip_session_resizes(self):
        rdp = self.config["rdp"]
        rdp["dynamic_resize"] = False
        for resolution in ("1600x900", "1920x1080"):
            rdp["fixed_resolution"] = resolution
            self.host.ConnectionState = 0
            self.host.Open.side_effect = lambda *_args: setattr(self.host, "ConnectionState", 1)
            with patch.object(self.dock, "ensure_available"), patch(
                "backend.rdp_dock.read_credential", return_value=("", "fixture", "fixture"),
            ):
                self.dock.connect(self.config, self.temp)
            self.host.SetSizingMode.assert_called_with(False, resolution)
            self.dock.update_layout(self.layout)
            self.dock.update_layout({**self.layout, "width": 850})
            self.host.ResizeSession.assert_not_called()
            self.assertEqual(self.host.Bounds, (12, 25, 1062, 800))

    def test_layout_scales_rounds_deduplicates_resize_and_hides_immediately(self):
        self.dock._host = self.host
        self.dock.update_layout(self.layout)
        self.dock.update_layout(self.layout)
        self.assertEqual(self.host.Bounds, (12, 25, 1100, 800))
        self.host.ResizeSession.assert_called_once_with(1100, 800, 100)
        self.host.RoundCorners.assert_called_with(25)
        self.host.BringToFront.reset_mock()
        self.dock.update_layout({**self.layout, "hidden": True})
        self.assertFalse(self.host.Visible)
        self.host.BringToFront.assert_not_called()
        self.dock.update_layout({**self.layout, "visible": False})
        self.assertFalse(self.host.Visible)
        self.dock.disconnect()
        self.host.Disconnect.assert_called_once()

    def test_visible_host_is_brought_to_front_when_its_child_index_changes(self):
        self.dock._host = self.host
        self.host.Visible = True
        child_index = self.form.Controls.GetChildIndex
        self.dock.update_layout(self.layout)
        child_index.assert_called_once_with(self.host)
        self.host.BringToFront.assert_not_called()

        child_index.return_value = 1
        self.dock.update_layout(self.layout)
        self.host.BringToFront.assert_called_once_with()

    def test_visible_host_stays_visible_when_child_index_is_unavailable(self):
        self.dock._host = self.host
        self.host.Visible = True
        self.form.Controls.GetChildIndex.side_effect = RuntimeError("Control index unavailable")

        self.assertTrue(self.dock.update_layout(self.layout)["attached"])
        self.assertIs(self.host.Visible, True)
        self.host.BringToFront.assert_not_called()

    def test_generation_reapplies_corners_retriggers_resize_and_clears_fullscreen_radius(self):
        self.dock._host = self.host
        self.dock.update_layout(self.layout)
        self.assertEqual(self.host.ResizeSession.call_count, 1)
        self.host.RoundCorners.reset_mock()
        self.host.DisplayGeneration = 2
        self.dock.update_layout(self.layout)
        self.host.RoundCorners.assert_called_once_with(25)
        self.assertEqual(self.host.ResizeSession.call_count, 2)
        self.dock.update_layout(self.layout)
        self.assertEqual(self.host.ResizeSession.call_count, 2)
        self.dock.update_layout({**self.layout, "corner_radius": 0})
        self.host.RoundCorners.assert_called_with(0)
        self.dock.bind(None)
        self.assertEqual(self.dock.set_fullscreen(True), {"fullscreen": True})
        self.assertEqual(self.dock.set_fullscreen(False, dark=True), {"fullscreen": False})

    def test_fullscreen_updates_transition_flags_only_on_ui_thread_and_state_change(self):
        ui_thread = self.dock._ui_thread_id
        self.dock._host = self.host
        self.dock._layout = self.layout

        def fullscreen(form, state, enabled, **options):
            self.assertEqual(get_ident(), ui_thread)
            self.assertIs(form, self.form)
            self.assertTrue(options["dark_theme"])
            self.assertIs(options["rdp_host"], self.host)
            state["active"] = enabled
            return enabled

        with patch("backend.rdp_dock.apply_window_fullscreen", side_effect=fullscreen):
            self.assertEqual(self.run_from_worker(lambda: self.dock.set_fullscreen(True, dark=True)), {"fullscreen": True})
            self.assertTrue(self.dock._immediate_resize)
            deadline = self.dock._transition_deadline
            self.assertGreater(deadline, 0)
            self.dock._immediate_resize = False
            self.run_from_worker(lambda: self.dock.set_fullscreen(True, dark=True))
            self.assertFalse(self.dock._immediate_resize)
            self.assertEqual(self.dock._transition_deadline, deadline)

    def test_background_calls_never_touch_winforms_and_invalid_handle_returns_disconnected(self):
        ui_thread = self.dock._ui_thread_id
        reads = []

        class GuardedForm:
            InvokeRequired = False
            IsHandleCreated = True
            IsDisposed = False

            def __getattribute__(self, name):
                reads.append((get_ident(), name))
                return super().__getattribute__(name)

        form = GuardedForm()
        self.dock.bind(SimpleNamespace(native=form))
        self.dock._host = self.host
        status = self.run_from_worker(self.dock.status)
        self.assertEqual(status["connection_state"], 1)
        self.assertTrue(reads)
        for disposed, has_handle in ((False, False), (True, True)):
            form.IsDisposed = disposed
            form.IsHandleCreated = has_handle
            for operation in (self.dock.status, lambda: self.dock.update_layout(self.layout), self.dock.disconnect):
                with self.subTest(disposed=disposed, has_handle=has_handle, operation=operation):
                    self.assertEqual(self.run_from_worker(operation)["connection_state"], 0)
        self.host.Disconnect.assert_not_called()
        self.assertEqual({thread for thread, _ in reads}, {ui_thread})
        self.assertNotIn("InvokeRequired", [name for _, name in reads])
        self.dock.cleanup()
        self.assertEqual(self.dock.status()["connection_state"], 0)

    def test_layout_sequences_drop_stale_requests_and_disconnect_is_versioned(self):
        self.dock._host = self.host
        first = self.dock.update_layout({**self.layout, "seq": 5})
        stale = self.dock.update_layout({**self.layout, "seq": 4, "hidden": True})
        self.assertTrue(self.host.Visible)
        self.assertGreater(stale["_seq"], first["_seq"])
        self.dock.update_layout({**self.layout, "seq": 5, "hidden": True})
        self.assertTrue(self.host.Visible)
        self.dock.update_layout({**self.layout, "hidden": True})
        self.assertFalse(self.host.Visible)
        closed = self.dock.disconnect()
        current = self.dock.status()
        self.assertGreater(current["_seq"], closed["_seq"])
        self.assertEqual(current["connection_state"], 0)

    def test_layout_epoch_resets_sequence_and_ignores_stale_page_requests(self):
        self.dock._host = self.host
        current = {**self.layout, "epoch": 100}
        self.dock.update_layout({**current, "seq": 5, "hidden": True})
        self.assertIs(self.host.Visible, False)

        for seq in (4, 5):
            with self.subTest(seq=seq):
                self.dock.update_layout({**current, "seq": seq})
                self.assertIs(self.host.Visible, False)
                self.assertEqual(self.dock._layout_seq, 5)

        self.dock.update_layout({**current, "seq": 6})
        self.assertIs(self.host.Visible, True)
        self.dock.update_layout({**current, "seq": 7, "hidden": True})
        self.assertIs(self.host.Visible, False)

        reloaded = {**current, "epoch": 101, "seq": 1}
        self.host.BringToFront.reset_mock()
        self.dock.update_layout(reloaded)
        self.assertIs(self.host.Visible, True)
        self.host.BringToFront.assert_called_once_with()
        self.assertEqual(self.dock._layout_seq, 1)

        self.dock.update_layout({**current, "seq": 8, "hidden": True})
        self.assertIs(self.host.Visible, True)
        self.assertEqual(self.dock._layout, reloaded)
        self.assertEqual(self.dock._layout_seq, 1)

    def test_layouts_without_epoch_keep_monotonic_sequence_after_epoch_is_set(self):
        self.dock._host = self.host
        self.dock.update_layout({**self.layout, "epoch": 100, "seq": 3, "hidden": True})
        self.dock.update_layout({**self.layout, "seq": 3})
        self.assertIs(self.host.Visible, False)

        self.dock.update_layout({**self.layout, "seq": 4})
        self.assertIs(self.host.Visible, True)
        self.assertEqual(self.dock._layout_seq, 4)
        self.assertEqual(self.dock._layout_epoch, 100)

    def test_cleanup_is_idempotent_and_unwraps_backend_errors_on_sta(self):
        class TargetInvocationException(Exception):
            InnerException = BackendError("NOT_FOUND", "Expected domain error.")

        with patch.object(self.dock, "_status", side_effect=TargetInvocationException):
            with self.assertRaisesRegex(BackendError, "Expected domain error") as raised:
                self.run_from_worker(self.dock.status)
        self.assertEqual(raised.exception.code, "NOT_FOUND")
        self.dock._cached_hwnd_id = 456
        helper = Mock()
        self.dock._ui_timer = timer = Mock()
        with patch("backend.rdp_dock._load_window_helper", return_value=helper):
            self.dock.cleanup()
            self.dock.cleanup()
        helper.CleanupWindow.assert_called_once_with(456)
        timer.Stop.assert_called_once()
        timer.Dispose.assert_called_once()
        self.assertEqual(self.dock.status()["connection_state"], 0)

    def test_resize_hook_tracks_restore_and_unsubscribes_on_cleanup(self):
        class ResizeHandlers(list):
            def __iadd__(self, handler):
                self.append(handler)
                return self

            def __isub__(self, handler):
                self.remove(handler)
                return self

        self.form.Resize = ResizeHandlers()
        self.dock._hook_form_resize(self.form)
        self.dock._hook_form_resize(self.form)
        handler, = self.form.Resize
        self.form.WindowState = "Minimized"
        handler(self.form, None)
        self.assertTrue(self.dock._was_minimized)
        self.form.WindowState = "Normal"
        handler(self.form, None)
        self.assertTrue(self.dock._restore_pending)
        self.dock.cleanup()
        self.assertEqual(self.form.Resize, [])
        self.form.WindowState = "Minimized"
        handler(self.form, None)
        self.assertFalse(self.dock._was_minimized)

    def test_cancelled_closing_keeps_dispatch_active_until_form_closed(self):
        self.dock._host = self.host

        class EventHandlers(list):
            def __iadd__(self, handler):
                self.append(handler)
                return self

        self.form.FormClosed = EventHandlers()
        self.dock.prepare_cleanup()
        self.dock.prepare_cleanup()
        self.assertEqual(len(self.form.FormClosed), 1)
        self.assertEqual(self.run_from_worker(self.dock.status)["connection_state"], 1)
        self.form.FormClosed[0](self.form, None)
        self.assertEqual(self.dock.status()["connection_state"], 0)

    def test_window_fullscreen_validates_optional_dark_and_rotates_log(self):
        fake_backend = SimpleNamespace(window_fullscreen=Mock(return_value={"fullscreen": True}))
        api = BackendAPI(fake_backend)
        ok_default = api.window_fullscreen({"fullscreen": True})
        self.assertTrue(ok_default["ok"])
        fake_backend.window_fullscreen.assert_called_with(True, dark=False)
        ok_dark = api.window_fullscreen({"fullscreen": True, "dark": True})
        self.assertTrue(ok_dark["ok"])
        fake_backend.window_fullscreen.assert_called_with(True, dark=True)
        self.assertTrue(api.window_fullscreen({"fullscreen": False, "animate": False})["ok"])
        fake_backend.window_fullscreen.assert_called_with(False, dark=False, animate=False)
        bad_dark = api.window_fullscreen({"fullscreen": True, "dark": "yes"})
        self.assertFalse(bad_dark["ok"])
        self.assertEqual(bad_dark["error"]["code"], "INVALID_PAYLOAD")

        log_path = self.temp / "fullscreen.log"
        for i in range(55):
            _append_fullscreen_log(f'{{"seq":{i}}}', log_path=log_path)
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 40)
        self.assertEqual(lines[0], '{"seq":15}')
        self.assertEqual(lines[-1], '{"seq":54}')

    def test_dpapi_credential_parsing_stays_in_memory(self):
        domain, user, value = (uuid4().hex for _ in range(3))
        path = self.temp / self.config["credential_ref"]
        path.touch()
        with patch("backend.rdp_dock.powershell", return_value=json.dumps({
            "username": domain + "\\" + user, "password": value,
        })) as shell:
            self.assertEqual(read_credential(path), (domain, user, value))
        script, values = shell.call_args.args
        self.assertIn("Import-Clixml -LiteralPath", script)
        self.assertNotIn(str(path), script)
        self.assertEqual(values, {"STUDIO_CREDENTIAL_FILE": str(path)})
        self.assertEqual(path.read_bytes(), b"")
        with patch("backend.rdp_dock.powershell", return_value=value):
            with self.assertRaises(BackendError) as raised:
                read_credential(path)
        self.assertEqual(raised.exception.code, "CREDENTIAL_UNAVAILABLE")
        self.assertNotIn(value, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_credential_path_rejects_device_unc_and_reparse_before_shell(self):
        path = self.temp / "credential.xml"
        with (
            patch("backend.rdp_dock.powershell") as shell,
            patch.object(Path, "is_junction", autospec=True, side_effect=lambda item: item == self.temp),
        ):
            for unsafe in (path, Path(r"\\example.invalid\share\credential.xml"), Path(r"\\?\C:\fixtures\credential.xml")):
                with self.subTest(unsafe=unsafe), self.assertRaises(BackendError):
                    read_credential(unsafe)
            shell.assert_not_called()

    def test_reap_detached_retains_undisposed_host_on_faulted_or_canceled_task(self):
        self.host.IsDisposed = False
        for bad_task in (
            SimpleNamespace(IsCompleted=True, IsFaulted=True, IsCanceled=False, Result=True),
            SimpleNamespace(IsCompleted=True, IsFaulted=False, IsCanceled=True, Result=True),
            SimpleNamespace(IsCompleted=True, IsFaulted=False, IsCanceled=False, Result=False),
        ):
            with self.subTest(task=bad_task):
                self.dock._host = self.host
                self.dock._detach_task = bad_task
                self.dock._reap_detached()
                self.assertIs(self.dock._host, self.host)
                self.assertIsNone(self.dock._detach_task)

        # If host.IsDisposed is True even when task faulted, _reap_detached clears _host.
        self.host.IsDisposed = True
        self.dock._detach_task = SimpleNamespace(IsCompleted=True, IsFaulted=True, IsCanceled=False, Result=False)
        self.dock._reap_detached()
        self.assertIsNone(self.dock._host)
        self.assertIsNone(self.dock._detach_task)

    def test_status_polling_tracks_connecting_connected_and_async_disconnecting(self):
        events = []
        self.dock.set_status_callback(events.append)
        self.dock._host = self.host
        self.host.IsDisposed = False
        self.host.ConnectionState = 2
        self.host.Status = "Connecting..."
        self.dock._last_conn_state = 0
        self.dock._last_status_poll_at = 0.0

        clock = [10.0]
        with patch("backend.rdp_dock.monotonic", side_effect=lambda: clock[0]):
            self.dock._drain_ui()
            self.assertEqual(len(events), 1)
            self.assertEqual((events[-1]["attached"], events[-1]["connection_state"]), (True, 2))

            # Within 250ms, no duplicate poll occurs even if state changed.
            self.host.ConnectionState = 1
            self.host.Status = "Connected"
            clock[0] = 10.10
            self.dock._drain_ui()
            self.assertEqual(len(events), 1)

            # After 250ms, 2 -> 1 transition fires callback automatically without update_layout.
            clock[0] = 10.30
            self.dock._drain_ui()
            self.assertEqual(len(events), 2)
            self.assertEqual((events[-1]["attached"], events[-1]["connection_state"]), (True, 1))

            # Async Disconnect: host remains ConnectionState == 1 briefly after Disconnect().
            disc_status = self.dock.disconnect()
            self.assertTrue(self.dock._disconnecting)
            self.assertFalse(disc_status["attached"])
            self.assertEqual(disc_status["connection_state"], 0)
            self.assertEqual(disc_status["status_text"], "Disconnecting...")

            # Once host reaches ConnectionState == 0, timer poll settles _disconnecting and notifies.
            self.host.ConnectionState = 0
            self.host.Status = "Disconnected"
            clock[0] = 10.60
            self.dock._drain_ui()
            self.assertFalse(self.dock._disconnecting)
            self.assertTrue(self.dock._disconnect_requested)
            self.assertEqual(len(events), 3)
            self.assertEqual((events[-1]["attached"], events[-1]["connection_state"], events[-1]["status_text"]),
                             (False, 0, "Disconnected"))

            # R02: If _status() raises transiently on a state transition, _last_conn_state is NOT advanced
            # so the next 250ms tick retries and delivers the transition!
            self.host.ConnectionState = 1
            self.host.Status = "Connected"
            self.dock._disconnect_requested = False
            clock[0] = 10.90
            with patch.object(self.dock, "_status", side_effect=RuntimeError("transient COM busy")):
                self.dock._drain_ui()
            self.assertEqual(self.dock._last_conn_state, 0)
            self.assertEqual(len(events), 3)

            clock[0] = 11.20
            self.dock._drain_ui()
            self.assertEqual(self.dock._last_conn_state, 1)
            self.assertEqual(len(events), 4)
            self.assertEqual(events[-1]["connection_state"], 1)

            # R02 nit: If on_status_change callback itself raises, _last_conn_state is NOT advanced
            # so the next 250ms tick retries the callback!
            self.host.ConnectionState = 2
            self.host.Status = "Connecting..."
            clock[0] = 11.50
            self.dock.set_status_callback(Mock(side_effect=RuntimeError("callback error")))
            self.dock._drain_ui()
            self.assertEqual(self.dock._last_conn_state, 1)

            self.dock.set_status_callback(events.append)
            clock[0] = 11.80
            self.dock._drain_ui()
            self.assertEqual(self.dock._last_conn_state, 2)
            self.assertEqual(len(events), 5)
            self.assertEqual(events[-1]["connection_state"], 2)

    def test_failed_resize_session_applies_bounded_backoff_and_resets_on_size_or_generation_change(self):
        self.dock._host = self.host
        self.host.ResizeSession.return_value = False
        clock = [100.0]
        with patch("backend.rdp_dock.monotonic", side_effect=lambda: clock[0]):
            # First failure -> 0.5s backoff
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 1)

            clock[0] = 100.3
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 1)

            # Second failure at +0.5s -> 1.0s backoff
            clock[0] = 100.5
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 2)

            clock[0] = 101.4
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 2)

            # Third failure at +1.0s -> 2.0s backoff
            clock[0] = 101.5
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 3)

            # Fourth failure at +2.0s -> 5.0s cap
            clock[0] = 103.5
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 4)

            clock[0] = 108.4
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 4)

            # DisplayGeneration increment resets backoff immediately
            self.host.DisplayGeneration = 2
            self.dock.update_layout(self.layout)
            self.assertEqual(self.host.ResizeSession.call_count, 5)

            # Target size change also resets backoff
            changed_layout = {**self.layout, "width": 920}
            clock[0] = 108.5
            self.dock.update_layout(changed_layout)
            clock[0] = 108.8  # settle 0.28s
            self.host.ResizeSession.return_value = True
            self.dock.update_layout(changed_layout)
            self.assertEqual(self.host.ResizeSession.call_count, 6)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.config = read_json(ROOT / "config.example.json")

    def test_gpu_probe_runs_fast_script_with_process_policy_bypass(self):
        adapter = HyperVAdapter({**self.config["vm"], "vm_name": "Demo", "credential_ref": "demo.xml"})
        vm = {"state": "Running", "gpu_partition": {"state": "attached"}}
        result = SimpleNamespace(returncode=0, stdout='{"checks":{"pnp":{"status":"pass"}}}')
        with (
            patch("backend.adapters.windows.os.name", "nt"),
            patch("backend.adapters.windows.subprocess.CREATE_NO_WINDOW", 0, create=True),
            patch("backend.adapters.windows.subprocess.run", return_value=result) as run,
        ):
            self.assertEqual(adapter.probe_gpu(vm, self.temp)["checks"]["pnp"], "pass")
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[-4:-1], ["-ExecutionPolicy", "Bypass", "-EncodedCommand"])
        script = base64.b64decode(argv[-1]).decode("utf-16-le")
        self.assertRegex(script, r"& \$env:STUDIO_GPU_PROBE .* -SkipBlender\b")
        self.assertEqual(run.call_args.kwargs["timeout"], 60)
        self.assertEqual(run.call_args.kwargs["env"]["STUDIO_GPU_PROBE"], str(ROOT / "tools" / "Test-GuestGpu.ps1"))

    def test_companion_subprocess_uses_only_configured_argv(self):
        service = {**self.config["companion_services"][0], "enabled": True, "start_command": ["helper", "start"]}
        adapter = ServiceAdapter(service, self.temp)
        with patch("backend.adapters.services.tcp_open", return_value=True), patch(
            "backend.adapters.services.subprocess.run", return_value=SimpleNamespace(returncode=0)
        ) as run:
            result = adapter.action("start")
        self.assertTrue(result["running"])
        self.assertEqual(run.call_args.args[0], service["start_command"])
        self.assertIs(run.call_args.kwargs["shell"], False)
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    def test_scheduled_task_restart_selects_an_exact_configured_task(self):
        with patch("backend.adapters.windows.powershell") as shell:
            restart_task(r"\Folder\Example task")
            script, values = shell.call_args.args
            self.assertIn("Get-ScheduledTask -TaskName $env:STUDIO_TASK", script)
            self.assertEqual(values["STUDIO_TASK"], "Example task")
            self.assertEqual(values["STUDIO_TASK_PATH"], "\\Folder\\")
            self.assertGreater(shell.call_args.kwargs["timeout"], 0)
            shell.reset_mock()
            with self.assertRaises(BackendError):
                restart_task("*")
            shell.assert_not_called()

    def test_hyperv_offline_compute_scripts(self):
        adapter = HyperVAdapter(self.config["vm"])
        with patch("backend.adapters.hyperv.powershell") as shell:
            adapter.set_memory({"dynamic_memory": True, "memory_min_mb": 4096,
                                "memory_startup_mb": 4096, "memory_max_mb": 8192})
            script, values = shell.call_args.args
            self.assertIn("Set-VMMemory -VM $vm -DynamicMemoryEnabled $true", script)
            self.assertIn("$vm.State -ne 'Off'", script)
            self.assertLess(script.index("Get-VMGpuPartitionAdapter -VM"), script.index("Set-VMMemory"))
            self.assertEqual(values["STUDIO_MIN_MB"], "4096")
            self.assertNotIn(adapter.config["vm_name"], script)
            adapter.set_memory({"dynamic_memory": False, "memory_startup_mb": 8192})
            script, values = shell.call_args.args
            self.assertIn("-DynamicMemoryEnabled $false", script)
            self.assertEqual(values["STUDIO_STARTUP_MB"], "8192")
            adapter.set_cpu(8)
            script, values = shell.call_args.args
            self.assertIn("Set-VMProcessor -VM $vm -Count", script)
            self.assertEqual(values["STUDIO_CPU_COUNT"], "8")
            for call in shell.call_args_list:
                script = call.args[0]
                self.assertIn(r"Global\ClaudeVM-Studio-$($vm.Id)", script)
                self.assertIn("AbandonedMutexException", script)
                self.assertLess(script.index("WaitOne(15000)"), script.index("$vm.State"))
                self.assertLess(script.index("$vm.State"), script.index("Set-VM"))
                self.assertLess(script.index("Set-VM"), script.index("ReleaseMutex"))
            shell.return_value = "GPU_REQUIRES_FIXED_MEMORY\r\n"
            with self.assertRaises(BackendError) as error:
                adapter.set_memory({"dynamic_memory": True, "memory_min_mb": 4096,
                                    "memory_startup_mb": 4096, "memory_max_mb": 8192})
            self.assertEqual(error.exception.code, "GPU_REQUIRES_FIXED_MEMORY")

    def test_gpu_count_classification(self):
        from backend.adapters.hyperv import gpu_partition

        for state, count in (("unknown", None), ("unavailable", None), ("detached", 0),
                             ("attached", 1), ("conflict", 2)):
            sample = {"state": state, "adapter_count": count}
            self.assertEqual({key: gpu_partition(sample)[key] for key in sample}, sample)
        for value in (-1, True, "1", None, 2):
            self.assertEqual(gpu_partition({"state": "attached", "adapter_count": value})["state"], "conflict")

    def test_gpu_query_failure_preserves_vm_metrics(self):
        data = dict(state="Off", cpu_count=8, dynamic_memory=False, memory_startup_mb=8192,
                    memory_assigned_mb=4096, memory_min_mb=1024, memory_max_mb=16384)
        with patch("backend.adapters.hyperv.powershell",
                   side_effect=[json.dumps(data), BackendError("COMMAND_FAILED", "fixture")]):
            vm = HyperVAdapter(self.config["vm"]).inspect()
        self.assertEqual(vm["gpu_partition"]["state"], "unknown")
        self.assertIsNone(vm["gpu_partition"]["adapter_count"])
        self.assertEqual(vm["cpu_count"], 8)
        self.assertEqual(vm["memory_assigned_mb"], 0)
        self.assertEqual(vm["memory_min_mb"], 8192)
        self.assertEqual(vm["memory_max_mb"], 8192)

    def test_hyperv_inspect_imports_only_the_pinned_system_manifest(self):
        with patch("backend.adapters.hyperv.powershell", return_value='{"state":"Running"}') as shell:
            self.assertEqual(HyperVAdapter(self.config["vm"]).inspect()["state"], "Running")
        script, values = shell.call_args.args
        self.assertIn(r"Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\Modules\Hyper-V'", script)
        self.assertIn("Join-Path $moduleRoot 'Hyper-V.psd1'", script)
        self.assertIn("Get-ChildItem -LiteralPath $moduleRoot", script)
        self.assertIn("Import-Module -Name $manifest -ErrorAction Stop", script)
        self.assertEqual(values["STUDIO_VM_NAME"], self.config["vm"]["vm_name"])

    def test_hyperv_running_uptime_projects_monotonic_midpoint_to_utc(self):
        with (
            patch("backend.adapters.hyperv.monotonic", side_effect=(20, 24)),
            patch("backend.adapters.hyperv.time", return_value=1_800_000_000),
            patch("backend.adapters.hyperv.powershell", return_value='{"state":"Running","uptime_sec":30}'),
        ):
            result = HyperVAdapter(self.config["vm"]).inspect()
        self.assertEqual(result["uptime_sec"], 30)
        self.assertEqual(result["uptime_started_at"], iso_utc(1_800_000_000 - 28))

    def test_trace_uses_configured_socks_and_matches_ip_country(self):
        config = {**self.config["network"], "expected_exit_ip": "203.0.113.15", "expected_country": "GB",
                  "trace_url": "https://trace.example.net/route"}
        adapter = EgressAdapter(config, self.temp)
        with patch("backend.adapters.egress.tcp_open", return_value=True), patch(
            "backend.adapters.egress.fetch_trace", return_value={"ip": "203.0.113.15", "loc": "GB"}
        ) as fetch:
            result = adapter.probe()
        self.assertEqual(fetch.call_args.args[1]["id"], "socks")
        self.assertTrue(result["exit_verified"])
        self.assertEqual(result["gateway_state"], "online")
        with patch("backend.adapters.egress.tcp_open", return_value=False), patch(
            "backend.adapters.egress.fetch_trace"
        ) as fetch:
            result = adapter.probe()
        self.assertEqual(result["gateway_state"], "offline")
        fetch.assert_not_called()

    def test_gateway_status_file_fallback_supports_auth_proxies_and_rejects_stale(self):
        import time

        status_path = self.temp / "gateway-status.json"
        status_path.write_text(json.dumps({
            "State": "Online", "ExitIP": "203.0.113.42", "Country": "US", "Time": iso_utc(),
        }), encoding="utf-8")
        config = {
            **self.config["network"],
            "trace_url": "",
            "gateway_status_path": str(status_path),
            "expected_exit_ip": "203.0.113.42",
            "expected_country": "US",
        }
        adapter = EgressAdapter(config, self.temp)
        with patch("backend.adapters.egress.tcp_open", return_value=True):
            fresh = adapter.probe()
        self.assertTrue(fresh["exit_verified"])
        self.assertEqual(fresh["actual_exit_ip"], "203.0.113.42")
        self.assertEqual(fresh["gateway_state"], "online")

        status_path.write_text(json.dumps({
            "State": "Online", "ExitIP": "203.0.113.42", "Country": "US", "Time": iso_utc(time.time() - 3600),
        }), encoding="utf-8")
        with patch("backend.adapters.egress.tcp_open", return_value=True):
            stale = adapter.probe()
        self.assertFalse(stale["exit_verified"])
        self.assertEqual(stale["actual_exit_ip"], "")
        self.assertEqual(stale["gateway_state"], "degraded")

    def test_windows_shell_pins_system_executable_and_uses_only_the_environment_allowlist(self):
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        expected = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        environ = {
            "SystemRoot": system_root, "WINDIR": system_root, "TEMP": str(self.temp),
            "CLAUDEVM_HTTP_TOKEN": "fixture", "PSModulePath": r"C:\fixture\user-modules",
            "PATH": r"C:\fixture\bin", "APPDATA": r"C:\fixture\appdata", "STUDIO_VM_NAME": "inherited",
        }
        with (
            patch.dict(os.environ, environ, clear=True),
            patch("backend.adapters.windows.os.name", "nt"),
            patch("backend.adapters.windows.subprocess.CREATE_NO_WINDOW", 0, create=True),
            patch("backend.adapters.windows.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="")) as run,
        ):
            powershell("Write-Output 'fixture'", {"STUDIO_VM_NAME": "Demo"})
            with self.assertRaises(BackendError):
                powershell("Write-Output 'fixture'", {"PSModulePath": r"C:\fixture\user-modules"})
        run.assert_called_once()
        self.assertNotIn("-ExecutionPolicy", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][0], str(expected))
        self.assertIs(run.call_args.kwargs["shell"], False)
        self.assertEqual(run.call_args.kwargs["env"], {
            "SystemRoot": system_root, "WINDIR": system_root, "TEMP": str(self.temp),
            "PSModulePath": str(expected.parent / "Modules"), "STUDIO_VM_NAME": "Demo",
        })

    def test_audit_powershell_uses_fixed_launcher_and_stdin_under_the_job(self):
        from backend.adapters.windows import audit_powershell
        from backend.isolation_audit import AuditOperation, GUEST_EVIDENCE

        operation = AuditOperation()
        deadline = operation.deadline()
        with patch("backend.adapters.windows.run_job", return_value="{}") as run:
            self.assertEqual(audit_powershell(GUEST_EVIDENCE, operation=operation, deadline=deadline), "{}")
        command, environment = run.call_args.args
        self.assertLess(len(command[-1]), 4096)
        self.assertEqual(run.call_args.kwargs["input_data"], GUEST_EVIDENCE.encode("utf-8"))
        self.assertIs(run.call_args.kwargs["operation"], operation)
        self.assertEqual(run.call_args.kwargs["deadline"], deadline)
        self.assertNotIn("CLAUDEVM_HTTP_TOKEN", environment)

    def trace_sockets(self):
        raw, tls = MagicMock(), MagicMock()
        raw.__enter__.return_value = raw
        tls.__enter__.return_value = tls
        raw.recv.side_effect = [b"\x05\x00", b"\x05\x00\x00\x01", b"\xc0\xa8\x00\x01\x00\x00"]
        context = Mock()
        context.wrap_socket.return_value = tls
        return raw, tls, context

    def test_socks_tls_and_http_share_one_deadline_including_body_reads(self):
        raw, tls, context = self.trace_sockets()
        clock = [100.0]
        raw.connect.side_effect = lambda _address: clock.__setitem__(0, 101.0)
        tls.do_handshake.side_effect = lambda: clock.__setitem__(0, 102.0)
        chunks = iter([
            (103.0, b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n"),
            (104.1, b"part"),
        ])

        def recv_into(buffer):
            clock[0], chunk = next(chunks)
            buffer[:len(chunk)] = chunk
            return len(chunk)

        tls.recv_into.side_effect = recv_into
        ssl = SimpleNamespace(create_default_context=lambda: context)
        with (
            patch.dict(sys.modules, {"ssl": ssl}),
            patch("backend.adapters.egress.socket.socket", return_value=raw),
            patch("backend.adapters.egress.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaises(TimeoutError):
                fetch_trace("https://trace.example.invalid/path", {"host": "192.168.0.1", "port": 1080})
        raw.connect.assert_called_once_with(("192.168.0.1", 1080))
        self.assertEqual(raw.settimeout.call_args_list[0].args, (4.0,))
        self.assertEqual([call.args[0] for call in tls.settimeout.call_args_list], [3.0, 2.0, 2.0, 1.0])
        self.assertEqual(tls.recv_into.call_count, 2)

    def test_cancellation_closes_raw_and_tls_sockets_during_blocking_calls(self):
        for blocked_phase in ("connect", "handshake"):
            with self.subTest(blocked_phase=blocked_phase):
                raw, tls, context = self.trace_sockets()
                entered, released = Event(), Event()
                stop = TraceCancellation()

                def block(*_args):
                    entered.set()
                    if not released.wait(3):
                        raise AssertionError("Cancellation did not interrupt the socket.")
                    raise OSError("Fixture socket closed")

                if blocked_phase == "connect":
                    raw.connect.side_effect = block
                    raw.shutdown.side_effect = lambda _how: released.set()
                else:
                    tls.do_handshake.side_effect = block
                    tls.shutdown.side_effect = lambda _how: released.set()
                ssl = SimpleNamespace(create_default_context=lambda: context)
                with (
                    patch.dict(sys.modules, {"ssl": ssl}),
                    patch("backend.adapters.egress.socket.socket", return_value=raw),
                    ThreadPoolExecutor(max_workers=1) as worker,
                ):
                    trace = worker.submit(fetch_trace, "https://trace.example.invalid",
                                          {"host": "192.168.0.1", "port": 1080}, cancelled=stop)
                    try:
                        self.assertTrue(entered.wait(1))
                        stop.cancel()
                        with self.assertRaisesRegex(OSError, "Fixture socket closed"):
                            trace.result(timeout=1)
                    finally:
                        released.set()
                raw.close.assert_called()
                if blocked_phase == "handshake":
                    tls.close.assert_called()

    def test_trace_proxy_never_resolves_a_dns_name(self):
        with patch("backend.adapters.egress.socket.socket") as create_socket:
            with self.assertRaises(ValueError):
                socks_connect({"host": "proxy.example.invalid", "port": 1080}, "trace.example.invalid", 443)
            create_socket.assert_not_called()

    def test_trace_requires_socks_and_missing_socks_degrades(self):
        config = self.config["network"]
        config["probe_ports"] = [port for port in config["probe_ports"] if port["id"] != "socks"]
        config["expected_exit_ip"] = "203.0.113.15"
        config["trace_url"] = "https://trace.example.net/route"
        adapter = EgressAdapter(config, self.temp)
        with patch("backend.adapters.egress.tcp_open", return_value=True), patch("backend.adapters.egress.fetch_trace") as fetch:
            result = adapter.probe()
        fetch.assert_not_called()
        self.assertFalse(result["exit_verified"])
        self.assertEqual(result["gateway_state"], "degraded")

    def test_gateway_status_requires_valid_timestamp_with_small_future_tolerance(self):
        from time import time

        now = int(time())
        config = self.config["network"]
        config.update(trace_url="", gateway_status_path="gateway.json", expected_exit_ip="203.0.113.42")
        path = self.temp / config["gateway_status_path"]
        adapter = EgressAdapter(config, self.temp)
        with patch("backend.adapters.egress.tcp_open", return_value=True), patch("backend.adapters.egress.time", return_value=now):
            for stamp, verified in ((None, False), ("invalid", False), (now + 301, False), (now + 300, True)):
                with self.subTest(stamp=stamp):
                    status = {"State": "Online", "ExitIP": "203.0.113.42", "Country": "US"}
                    if stamp is not None:
                        status["Time"] = stamp
                    path.write_text(json.dumps(status), encoding="utf-8")
                    result = adapter.probe()
                    self.assertEqual(result["exit_verified"], verified)
                    self.assertEqual(result["gateway_state"], "online" if verified else "degraded")
