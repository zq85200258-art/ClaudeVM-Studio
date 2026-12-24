import json
import sys
import unittest
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from backend.api import BackendAPI
from backend.common import BackendError, iso_utc
from backend.config_store import ConfigStore
from backend.mock_backend import MockBackend
from backend.tray import (
    DEFAULT_UI_APPEARANCE,
    StudioTray,
    _action_result,
    _limit_tooltip,
    build_tray_menu_payload,
    format_exit_confirmation,
    format_tray_menu_model,
    format_tray_status_lines,
    format_tray_tooltip,
    validate_appearance_patch,
)


NOW = 1_800_000_000


def snapshot():
    return {
        "vm": {
            "name": "Test VM",
            "state": "Running",
            "memory_assigned_mb": 4608,
            "memory_max_mb": 12288,
            "rdp_state": "connected",
            "rdp_resolution": "1440x900",
        },
        "network": {
            "actual_country": "US",
            "actual_exit_ip": "203.0.113.10",
            "gateway_state": "online",
            "exit_verified": True,
        },
        "bridge": {
            "default_model": "opus",
            "guest_claude_logged_in": True,
            "daemon_healthy": True,
            "quota": {
                "sampled_at": iso_utc(NOW),
                "five_hour": {"enabled": True, "used_percent": 28},
                "weekly": {"enabled": True, "used_percent": 16.5},
            },
        },
    }


class TrayFormattingTests(unittest.TestCase):
    def test_exit_off_saved_and_unknown_never_request_shutdown(self):
        for state in ("Off", "Saved", "Unknown", None):
            with self.subTest(state=state):
                data = {"vm": {"state": state}}
                title, message, shutdown, active = format_exit_confirmation(data)
                self.assertIn("退出", title)
                self.assertIn("完全退出 ClaudeVM Studio", message)
                self.assertIn("不会发送关机指令", message)
                self.assertFalse(shutdown)
                self.assertFalse(active)
                self.assertEqual(build_tray_menu_payload(data)["actions"][-1]["label"], "退出 ClaudeVM Studio")

    def test_exit_running_requests_save_and_reports_assigned_or_startup_memory(self):
        data = snapshot()
        for state in ("Running", "Starting", "Paused", "Stopping"):
            with self.subTest(state=state):
                data["vm"].update(state=state, memory_assigned_mb=0, memory_startup_mb=16384)
                _, message, shutdown, active = format_exit_confirmation(data)
                self.assertTrue(shutdown)
                self.assertFalse(active)
                if state == "Paused":
                    self.assertIn("先恢复运行", message)
                for text in ("当前虚拟机", "已保存", "约 16 GB", "安全关闭虚拟机", "完全退出 ClaudeVM Studio"):
                    self.assertIn(text, message)
                self.assertEqual(build_tray_menu_payload(data)["actions"][-1]["label"], "完全退出并关机")
        data["vm"]["memory_assigned_mb"] = 4608
        self.assertIn("约 4.5 GB", format_exit_confirmation(data)[1])
        data["vm"].update(memory_startup_mb=None, memory_assigned_mb=-1)
        self.assertNotIn(" GB", format_exit_confirmation(data)[1])

    def test_each_active_signal_warns_before_shutdown(self):
        data = snapshot()
        for bridge in ({"live_job": {"active": True}}, {"queues": {"running": 1}},
                       {"queues": {"queued": 1}}, {"active_job_id": "job"}):
            with self.subTest(bridge=bridge):
                data["bridge"] = bridge
                title, message, shutdown, active = format_exit_confirmation(data)
                self.assertTrue(active and shutdown)
                self.assertIn("中断", title)
                for text in ("Claude 任务", "中断", "否", "「Claude 桥接」", "「停止并保稿」", "完全退出"):
                    self.assertIn(text, message)
        data["bridge"] = {"live_job": {"active": 1}, "queues": {"running": True, "queued": True}}
        self.assertFalse(format_exit_confirmation(data)[3])
        data["vm"]["state"] = "Off"
        data["bridge"] = {"active_job_id": "old"}
        self.assertEqual(format_exit_confirmation(data)[2:], (False, True))

    def test_validate_appearance_patch_strips_epoch_and_rejects_invalid_types(self):
        values = {"glass_opacity": 18, "blur_px": 48, "glow_intensity": 100, "rim_intensity": 0}
        self.assertEqual(validate_appearance_patch({**values, "expected_snapshot_epoch": "epoch"}), values)
        for data in (None, [], {"theme": []}, {"blur_px": 1.0}, {"expected_snapshot_epoch": "\n"}):
            with self.subTest(data=data), self.assertRaises(BackendError) as raised:
                validate_appearance_patch(data)
            self.assertEqual(raised.exception.code, "INVALID_PAYLOAD")

    def test_normal_tooltip(self):
        self.assertEqual(
            format_tray_tooltip(snapshot()),
            "ClaudeVM Studio\n运行中\nUS · 已登录 · 5h 28%",
        )

    def test_long_tooltip_fits_winforms_limit(self):
        for vm_name in ("A" * 100, "A" + "🖥" * 40):
            with self.subTest(vm_name=vm_name):
                state = snapshot()
                state["vm"]["name"] = vm_name
                state["network"]["actual_exit_ip"] = "2001:db8:1234:5678:90ab:cdef:1234:5678"
                tooltip = format_tray_tooltip(state)
                self.assertNotIn(vm_name, tooltip)
                self.assertNotIn(state["network"]["actual_exit_ip"], format_tray_status_lines(state)[1])
                limited = _limit_tooltip(vm_name)
                self.assertTrue(limited.endswith("…"))
                self.assertLessEqual(len(limited.encode("utf-16-le")) // 2, 63)

    def test_missing_and_empty_fields(self):
        for state in ({}, {"vm": {"name": " \n "}, "network": None, "bridge": {"quota": None}}):
            with self.subTest(state=state):
                self.assertEqual(format_tray_tooltip(state), "ClaudeVM Studio\n状态未知\n-- · 待登录")
                self.assertEqual(format_tray_status_lines(state), [
                    "虚拟机：状态未知",
                    "出口：--（待核验）",
                    "桥接：-- · 待登录 · 守护离线 · 5h -- · 周 --",
                    "桌面：未连接",
                ])

    def test_live_status_lines(self):
        with patch("backend.tray.time", return_value=NOW):
            self.assertEqual(format_tray_status_lines(snapshot()), [
                "虚拟机：运行中（4.5/12 GB）",
                "出口：US（已校验）",
                "桥接：OPUS · 已登录 · 5h 28% · 周 16.5%",
                "桌面：已连接（1440x900）",
            ])

    def test_offline_and_disconnected(self):
        state = snapshot()
        state["vm"].update(state="Off", memory_assigned_mb=0, rdp_state="disconnected")
        state["network"].update(gateway_state="offline", actual_country="", actual_exit_ip="", exit_verified=False)
        state["bridge"].update(guest_claude_logged_in=False, daemon_healthy=False)
        state["bridge"]["quota"]["five_hour"]["used_percent"] = None
        with patch("backend.tray.time", return_value=NOW):
            self.assertEqual(format_tray_tooltip(state), "ClaudeVM Studio\n已关机\n离线 · 待登录")
            self.assertEqual(format_tray_status_lines(state), [
                "虚拟机：已关机",
                "出口：--（离线）",
                "桥接：OPUS · 待登录 · 守护离线 · 5h -- · 周 16.5%",
                "桌面：未连接",
            ])

    def test_connecting_and_unverified(self):
        state = snapshot()
        state["vm"].update(rdp_state="connecting", memory_max_mb=None)
        state["network"]["exit_verified"] = False
        lines = format_tray_status_lines(state)
        self.assertEqual(lines[0], "虚拟机：运行中")
        self.assertEqual(lines[1], "出口：US（待核验）")
        self.assertEqual(lines[3], "桌面：连接中")

    def test_quota_is_stale_only_after_fifteen_minutes(self):
        state = snapshot()
        with patch("backend.tray.time", return_value=NOW + 15 * 60):
            self.assertNotIn("偏旧", format_tray_status_lines(state)[2])
        with patch("backend.tray.time", return_value=NOW + 15 * 60 + 1):
            self.assertTrue(format_tray_status_lines(state)[2].endswith(" · 偏旧"))

    def test_disabled_quota_windows_are_omitted(self):
        state = snapshot()
        quota = state["bridge"]["quota"]
        quota["five_hour"]["enabled"] = False
        quota["weekly"]["enabled"] = False
        with patch("backend.tray.time", return_value=NOW):
            self.assertEqual(format_tray_status_lines(state)[2], "桥接：OPUS · 已登录")
        self.assertEqual(format_tray_tooltip(state), "ClaudeVM Studio\n运行中\nUS · 已登录")


class Hook:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def fire(self, *args):
        for handler in self.handlers:
            handler(*args)


class StudioTrayTests(unittest.TestCase):
    def setUp(self):
        self.state = snapshot()
        self.backend = Mock()
        self.backend.snapshot.return_value = self.state
        self.backend.dock.is_fullscreen.return_value = False
        self.confirm = Mock(return_value=True)
        self.tray = StudioTray(self.backend, confirm_fn=self.confirm)
        self.addCleanup(self.tray.dispose)

        self.form = Mock(
            IsDisposed=False, Visible=True, WindowState="Normal",
            FormClosing=Hook(), FormClosed=Hook(), Resize=Hook(), Activated=Hook(),
        )
        self.icon = Mock(MouseClick=Hook())
        self.timer = Mock(Tick=Hook())
        self.menu_items = []
        self.menu = Mock(Items=Mock(Add=self.menu_items.append), Opening=Hook())
        self.bold_font = Mock()
        forms = SimpleNamespace(
            NotifyIcon=lambda: self.icon,
            ContextMenuStrip=lambda: self.menu,
            ToolStripMenuItem=lambda label: Mock(Text=label, Enabled=True, Click=Hook()),
            ToolStripSeparator=lambda: None,
            MouseButtons=SimpleNamespace(Left="Left"),
            CloseReason=SimpleNamespace(UserClosing="UserClosing"),
            FormWindowState=SimpleNamespace(Normal="Normal", Minimized="Minimized", Maximized="Maximized"),
            ToolTipIcon=SimpleNamespace(Info="Info"),
            Timer=lambda: self.timer,
        )
        drawing = SimpleNamespace(
            Font=Mock(return_value=self.bold_font), FontStyle=SimpleNamespace(Bold="Bold"),
            Icon=Mock(), SystemIcons=SimpleNamespace(Application=object()),
        )
        self.window = SimpleNamespace(
            native=self.form, events=SimpleNamespace(before_show=Hook(), closed=Hook()), evaluate_js=Mock(),
        )
        with patch("backend.tray.os.name", "nt"), patch.dict(sys.modules, {
            "System.Windows.Forms": forms,
            "System.Drawing": drawing,
        }):
            self.tray.bind(self.window)
            self.window.events.before_show.fire()

    def close(self, reason):
        args = SimpleNamespace(CloseReason=reason, Cancel=False)
        self.form.FormClosing.fire(self.form, args)
        return args.Cancel

    def test_user_close_leaves_fullscreen_hides_and_shows_tip_once(self):
        self.backend.dock.is_fullscreen.side_effect = [True, False]
        self.form.WindowState = "Normal"

        def leave_fullscreen(enabled, *, animate):
            self.assertFalse(animate)
            self.assertFalse(enabled)
            self.form.Hide.assert_not_called()
            self.form.WindowState = "Maximized"

        self.backend.dock.set_fullscreen.side_effect = leave_fullscreen
        self.assertTrue(self.close("UserClosing"))
        self.assertTrue(self.tray._was_maximized)
        self.assertTrue(self.close("UserClosing"))
        self.backend.dock.set_fullscreen.assert_called_with(False, animate=False)
        self.assertEqual(self.form.Hide.call_count, 2)
        self.icon.ShowBalloonTip.assert_called_once()
        self.confirm.assert_not_called()
        self.backend.vm_power.assert_not_called()

    def test_system_close_releases_resources_on_native_closed(self):
        for reason in ("WindowsShutDown", "TaskManagerClosing", "ApplicationExitCall"):
            with self.subTest(reason=reason):
                self.assertFalse(self.close(reason))
        self.form.Hide.assert_not_called()
        self.window.events.closed.fire()
        self.assertTrue(self.icon.Visible)
        self.icon.Dispose.assert_not_called()
        self.form.FormClosed.fire(self.form, None)
        self.assertFalse(self.icon.Visible)
        self.icon.Dispose.assert_called_once_with()

    def test_left_click_and_restore_menu_restore_window_state(self):
        self.form.WindowState = "Maximized"
        self.assertTrue(self.close("UserClosing"))
        self.form.WindowState = "Minimized"
        self.icon.MouseClick.fire(self.icon, SimpleNamespace(Button="Right"))
        self.form.Show.assert_not_called()
        self.icon.MouseClick.fire(self.icon, SimpleNamespace(Button="Left"))
        self.assertTrue(self.form.ShowInTaskbar)
        self.assertEqual(self.form.WindowState, "Maximized")
        self.form.Show.assert_called_once_with()
        self.form.Activate.assert_called_once_with()
        self.form.BringToFront.assert_called_once_with()

        self.form.WindowState = "Normal"
        self.form.Resize.fire(self.form, None)
        self.form.WindowState = "Minimized"
        self.menu_items[5].Click.fire(None, None)
        self.assertEqual(self.form.WindowState, "Normal")

    def test_visibility_events_notify_backend_and_post_webview_messages(self):
        self.backend.reset_mock()
        core = Mock()
        self.form.browser = SimpleNamespace(webview=SimpleNamespace(CoreWebView2=core))
        late_resize = self.form.Resize.handlers[0]
        self.form.WindowState = "Minimized"
        self.form.Resize.fire(self.form, None)
        self.backend.set_visible.assert_called_once_with(False)

        self.backend.reset_mock()
        self.form.WindowState = "Normal"
        self.form.Activated.fire(self.form, None)
        self.backend.set_visible.assert_called_once_with(True)

        self.backend.set_visible.reset_mock()
        self.close("UserClosing")
        self.icon.MouseClick.fire(self.icon, SimpleNamespace(Button="Left"))
        self.assertEqual([call.args for call in self.backend.set_visible.call_args_list], [(False,), (True,)])
        self.window.evaluate_js.assert_not_called()
        self.assertEqual([args.args[0] for args in core.PostWebMessageAsJson.call_args_list], [
            '{"type":"studio-visibility","visible":false}',
            '{"type":"studio-visibility","visible":true}',
            '{"type":"studio-fullscreen","fullscreen":false}',
            '{"type":"studio-visibility","visible":false}',
            '{"type":"studio-visibility","visible":true}',
        ])
        self.tray.dispose()
        self.assertEqual(self.form.Resize.handlers, [])
        self.assertEqual(self.form.Activated.handlers, [])
        self.backend.set_visible.reset_mock()
        late_resize(self.form, None)
        self.backend.set_visible.assert_not_called()

    def test_menu_and_timer_read_latest_snapshot(self):
        self.assertTrue(self.icon.Visible)
        self.assertIs(self.icon.Icon, self.form.Icon)
        self.assertIs(self.icon.ContextMenuStrip, self.menu)
        self.assertTrue(all(item.Enabled is False for item in self.menu_items[:4]))
        restore, verify, quota, exit_item = (self.menu_items[i] for i in (5, 6, 7, 9))
        self.assertEqual([item.Text for item in (restore, verify, quota, exit_item)], [
            "显示主窗口", "立即巡检出口", "刷新额度状态", "完全退出并关机",
        ])
        self.assertIs(restore.Font, self.bold_font)
        self.assertEqual(self.timer.Interval, 150)
        self.timer.Start.assert_called_once_with()

        self.state["vm"].update(state="Off", memory_assigned_mb=0, rdp_state="disconnected")
        self.menu.Opening.fire(self.menu, None)
        self.assertEqual(exit_item.Text, "退出 ClaudeVM Studio")
        self.assertEqual(self.menu_items[0].Text, "虚拟机：已关机")
        self.assertEqual(self.menu_items[3].Text, "桌面：未连接")
        for _ in range(19):
            self.timer.Tick.fire(self.timer, None)
        self.assertIn("运行中", self.icon.Text)
        self.timer.Tick.fire(self.timer, None)
        self.assertIn("已关机", self.icon.Text)

        with patch.object(self.tray, "_run_background_action") as run_action:
            verify.Click.fire(verify, None)
            run_action.assert_called_once_with("network_verify")
            run_action.reset_mock()
            quota.Click.fire(quota, None)
            run_action.assert_called_once_with("bridge_refresh_quota")

    def test_confirm_no_ignores_nested_click_and_keeps_studio_running(self):
        def decline(title, message):
            self.tray.request_exit()
            return False

        self.confirm.side_effect = decline
        self.menu_items[9].Click.fire(None, None)
        self.confirm.assert_called_once()
        self.backend.vm_disconnect.assert_not_called()
        self.backend.vm_power.assert_not_called()
        self.form.Close.assert_not_called()
        self.assertTrue(self.icon.Visible)
        self.assertFalse(self.tray._shutdown_in_progress)
        self.assertFalse(self.tray._exiting)

    def test_default_dialog_uses_no_and_warns_for_active_job(self):
        self.tray._confirm_fn = None
        self.state["bridge"]["queues"] = {"running": 1}
        show = Mock(return_value="No")
        forms = SimpleNamespace(
            MessageBox=SimpleNamespace(Show=show), DialogResult=SimpleNamespace(Yes="Yes"),
            MessageBoxButtons=SimpleNamespace(YesNo="YesNo"), MessageBoxIcon=SimpleNamespace(Warning="Warning"),
            MessageBoxDefaultButton=SimpleNamespace(Button2="No"),
        )
        with patch.dict(sys.modules, {"System.Windows.Forms": forms}):
            self.tray.request_exit()
        title, message, *_ = format_exit_confirmation(self.state)
        show.assert_called_once_with(message, title, "YesNo", "Warning", "No")
        self.backend.vm_power.assert_not_called()
        self.form.Close.assert_not_called()

    def _simulate_sta(self):
        sta = current_thread()
        pending = Queue()
        type(self.form).InvokeRequired = PropertyMock(side_effect=lambda: current_thread() is not sta)
        self.form.BeginInvoke.side_effect = pending.put
        self.error_box = Mock()
        forms = SimpleNamespace(
            ToolTipIcon=SimpleNamespace(Info="Info"), MessageBox=SimpleNamespace(Show=self.error_box),
            MessageBoxButtons=SimpleNamespace(OK="OK"), MessageBoxIcon=SimpleNamespace(Error="Error", Warning="Warning"),
        )
        self.enterContext(patch.dict(sys.modules, {
            "System": SimpleNamespace(Action=lambda callback: callback), "System.Windows.Forms": forms,
        }))
        return pending

    def test_shutdown_is_single_flight_and_finalizes_on_sta(self):
        pending = self._simulate_sta()
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        events = []
        self.state["snapshot_epoch"] = "confirmed-profile"
        self.state["bridge"]["live_job"] = {"active": True}

        def stop(action, **kwargs):
            events.append((action, current_thread()))
            entered.set()
            release.wait(3)
            return {"state": "Off"}

        self.backend.vm_disconnect.side_effect = lambda **kw: events.append(("disconnect", current_thread()))
        self.backend.vm_power.side_effect = stop
        self.form.Close.side_effect = lambda: events.append(("close", current_thread()))
        self.tray.request_exit(confirm=True)
        self.assertTrue(entered.wait(2))
        self.assertTrue(self.tray._shutdown_in_progress)
        self.assertFalse(self.menu_items[9].Enabled)
        self.assertTrue(self.close("UserClosing"))
        self.tray.request_exit()
        self.tray._dispatch_tray_action("exit")
        self.confirm.assert_called_once()
        self.assertIn("停止并保稿", self.confirm.call_args.args[1])
        self.backend.vm_disconnect.assert_not_called()
        self.backend.vm_power.assert_called_once_with("stop", force=True, expected_snapshot_epoch="confirmed-profile")
        self.tray._refresh_tooltip(None, None)
        self.assertIn("正在安全关机并退出", self.icon.Text)
        self.assertLessEqual(len(self.icon.Text.encode("utf-16-le")), 126)
        self.assertIn("释放内存", self.icon.ShowBalloonTip.call_args_list[0].args[2])
        release.set()
        callback = pending.get(timeout=2)
        self.form.Close.assert_not_called()
        callback()
        self.tray.request_exit()
        self.form.Close.assert_called_once_with()
        self.assertEqual([name for name, _ in events], ["stop", "close"])
        self.assertTrue(events[0][1].daemon)
        self.assertIsNot(events[0][1], current_thread())
        self.assertIs(events[-1][1], current_thread())

    def test_job_started_during_confirmation_keeps_desktop_and_requires_new_confirmation(self):
        pending = self._simulate_sta()
        self.state["snapshot_epoch"] = "first"
        self.confirm.side_effect = lambda *_: self.state["bridge"].update(queues={"queued": 1}) or True
        self.backend.vm_power.side_effect = [BackendError("ACTION_BUSY", "secret"), {"state": "Off"}]
        self.tray.request_exit()
        pending.get(timeout=2)()
        self.backend.vm_power.assert_called_once_with("stop", force=False, expected_snapshot_epoch="first")
        self.backend.vm_disconnect.assert_not_called()
        self.assertTrue(self.menu_items[9].Enabled)
        self.assertFalse(self.tray._exiting)
        self.assertIn("停止并保稿", self.error_box.call_args.args[0])
        self.assertNotIn("secret", self.error_box.call_args.args[0])
        self.assertNotIn("关机失败", self.error_box.call_args.args[1])
        self.tray.request_exit()
        pending.get(timeout=2)()
        self.backend.vm_power.assert_called_with("stop", force=True, expected_snapshot_epoch="first")

    def test_shutdown_failure_timeout_and_unverified_stop_recover_and_allow_retry(self):
        pending = self._simulate_sta()
        self.backend.vm_disconnect.side_effect = RuntimeError("already disconnected")
        self.backend.vm_power.side_effect = [
            BackendError("VM_ERROR", "internal detail"), TimeoutError(), {"state": "Running"}, None, {"state": "Off"},
        ]
        for attempt in range(4):
            self.tray.request_exit()
            callback = pending.get(timeout=2)
            self.assertTrue(self.tray._shutdown_in_progress)
            callback()
            self.assertFalse(self.tray._shutdown_in_progress)
            self.assertFalse(self.tray._exiting)
            self.assertTrue(self.menu_items[9].Enabled)
            self.assertIn("运行中", self.icon.Text)
            self.form.Close.assert_not_called()
            self.assertEqual(self.error_box.call_count, attempt + 1)
            self.assertIn("未强制断电", self.error_box.call_args.args[0])
            self.assertNotIn("internal detail", self.error_box.call_args.args[0])
            self.backend.vm_power.assert_called_with("stop", force=False)
        self.tray.request_exit()
        pending.get(timeout=2)()
        self.form.Close.assert_called_once_with()

    def test_request_exit_off_disposes_before_closing_without_power_action(self):
        self.state["vm"]["state"] = "Off"
        custom_icon = Mock()
        self.tray._ico_handle = custom_icon
        visible_at_disposal = []
        self.icon.Dispose.side_effect = lambda: visible_at_disposal.append(self.icon.Visible)

        def close_form():
            self.assertTrue(self.tray._exiting)
            self.icon.Dispose.assert_called_once_with()
            self.timer.Stop.assert_called_once_with()
            self.timer.Dispose.assert_called_once_with()
            self.menu.Dispose.assert_called_once_with()
            self.bold_font.Dispose.assert_called_once_with()
            custom_icon.Dispose.assert_called_once_with()
            self.assertFalse(self.close("UserClosing"))

        self.form.Close.side_effect = close_form
        self.menu_items[9].Click.fire(None, None)
        self.confirm.assert_called_once()
        self.backend.vm_disconnect.assert_not_called()
        self.form.Close.assert_called_once_with()
        self.assertEqual(visible_at_disposal, [False])
        self.form.Icon.Dispose.assert_not_called()
        self.form.Hide.assert_not_called()
        self.backend.vm_power.assert_not_called()

    def test_dispose_is_idempotent_when_a_component_raises(self):
        self.timer.Stop.side_effect = RuntimeError("timer already stopped")
        self.icon.Dispose.side_effect = RuntimeError("icon already disposed")
        self.tray.dispose()
        self.tray.dispose()
        self.assertFalse(self.icon.Visible)
        self.timer.Stop.assert_called_once_with()
        self.timer.Dispose.assert_called_once_with()
        self.icon.Dispose.assert_called_once_with()
        self.menu.Dispose.assert_called_once_with()

    def test_worker_dispose_retries_closed_handle_and_cleans_up_on_ui_once(self):
        sta = current_thread()
        menu = self.tray._native_menu = Mock(ActionSelected=Hook(), InvokeRequired=True)
        menu.ActionSelected += self.tray._dispatch_tray_action
        menu.Invoke.side_effect = RuntimeError("handle closed")
        self.form.InvokeRequired = True
        pending, done = Queue(), Event()
        calls = []

        def invoke(callback):
            pending.put(callback)
            done.wait(3)

        self.form.Invoke.side_effect = invoke
        menu.HideMenu.side_effect = lambda animate: calls.append(
            ("hide", current_thread(), animate, len(menu.ActionSelected.handlers))
        )
        menu.Dispose.side_effect = lambda: calls.append(("dispose", current_thread()))
        with patch.dict(sys.modules, {"System": SimpleNamespace(Action=lambda callback: callback)}):
            worker = Thread(target=self.tray.dispose)
            worker.start()
            try:
                callback = pending.get(timeout=3)
                self.assertTrue(worker.is_alive())
                self.assertEqual(calls, [])
                callback()
            finally:
                done.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.tray.dispose()
        self.assertEqual(calls, [("hide", sta, False, 0), ("dispose", sta)])
        self.icon.Dispose.assert_called_once_with()
        menu.BeginInvoke.assert_not_called()
        self.form.BeginInvoke.assert_not_called()

    def test_background_actions_deduplicate_and_allow_retry_after_error(self):
        self.state["snapshot_epoch"] = "first"
        started, release = Event(), Event()
        threads = []

        def verify(**kwargs):
            started.set()
            release.wait(3)
            raise RuntimeError("adapter failed")

        def new_thread(**kwargs):
            thread = Thread(**kwargs)
            threads.append(thread)
            return thread

        self.backend.network_verify.side_effect = verify
        with patch("backend.tray.Thread", side_effect=new_thread):
            try:
                self.tray._run_background_action("network_verify")
                self.assertTrue(started.wait(3))
                self.tray._run_background_action("network_verify")
                self.assertEqual(len(threads), 1)
                self.tray._run_background_action("bridge_refresh_quota")
                threads[1].join(3)
                self.backend.bridge_refresh_quota.assert_called_once_with(expected_snapshot_epoch="first")
                self.assertTrue(all(thread.daemon for thread in threads))
            finally:
                release.set()
                for thread in threads:
                    thread.join(3)

            self.assertEqual(self.tray._action_threads_active, set())
            self.backend.network_verify.assert_called_once_with(expected_snapshot_epoch="first")
            self.tray._run_background_action("network_verify")
            threads[-1].join(3)
            self.assertEqual(self.backend.network_verify.call_count, 2)
            self.assertEqual(self.tray._action_threads_active, set())

    def test_profile_scoped_actions_and_late_callbacks_on_ui_thread(self):
        pending = self._simulate_sta()
        name = "network_verify"
        gates = {epoch: Event() for epoch in ("a", "b", "c")}
        for gate in gates.values():
            self.addCleanup(gate.set)

        def verify(*, expected_snapshot_epoch):
            gates[expected_snapshot_epoch].wait(5)
            if expected_snapshot_epoch == "a":
                raise BackendError("GATEWAY_TIMEOUT", "private")
            return {"gateway_state": "online", "exit_verified": True}

        self.backend.network_verify = verify
        self.state["snapshot_epoch"] = "a"
        self.tray._run_background_action(name)
        self.state["snapshot_epoch"] = "b"
        self.tray._run_background_action(name)
        self.assertEqual(self.tray._action_threads_active, {("a", name), ("b", name)})
        self.tray._refresh_tooltip(None, None)
        self.assertIn("正在核验代理", self.icon.Text)
        gates["a"].set()
        pending.get(timeout=2)()
        self.assertIn(("b", name), self.tray._action_threads_active)
        self.icon.ShowBalloonTip.assert_not_called()
        gates["b"].set()
        late_success = pending.get(timeout=2)
        self.state["snapshot_epoch"] = "c"
        self.tray._run_background_action(name)
        self.tray._refresh_status(None, None)
        self.assertIn("正在核验代理", self.menu_items[1].Text)
        gates["c"].set()
        finish = pending.get(timeout=2)
        self.icon.ShowBalloonTip.assert_not_called()
        finish()
        late_success()
        self.icon.ShowBalloonTip.assert_called_once()
        self.assertEqual(self.icon.ShowBalloonTip.call_args.args[2], "代理核验通过")
        self.assertEqual(set(self.tray._action_feedback), {("c", name)})
        self.assertEqual(self.tray._action_feedback[("c", name)]["state"], "ok")

    def test_action_failures_use_only_allowlisted_messages_on_all_surfaces(self):
        pending = self._simulate_sta()
        name = "network_verify"
        self.state["snapshot_epoch"] = "first"
        secret = "private-fixture"
        self.state["vm"].update(name=secret, rdp_resolution=secret)
        self.state["network"].update(actual_country=secret, actual_exit_ip=secret)
        self.state["bridge"]["default_model"] = secret
        self.assertNotIn(secret, str(format_exit_confirmation(self.state)))
        for failure, text in (
            (BackendError("GATEWAY_TIMEOUT", secret), "核验超时"),
            (BackendError("GATEWAY_OFFLINE", secret), "网关离线"),
            (BackendError("ACTION_BUSY", secret), "任务正在进行"),
            (BackendError(secret, secret), "操作失败"),
            (RuntimeError(secret), "操作失败"),
        ):
            self.backend.network_verify.side_effect = failure
            self.tray._run_background_action(name)
            pending.get(timeout=2)()
            self.tray._refresh_status(None, None)
            native = build_tray_menu_payload(self.tray._feedback_summary())
            for value in (self.icon.Text, self.icon.ShowBalloonTip.call_args.args[2], self.menu_items[1].Text,
                          native["status_rows"][1]["value"]):
                self.assertIn(text, value)
            record = self.tray._action_feedback[("first", name)]
            self.assertEqual(record["state"], "error")
            self.assertNotIn(secret, str((native, record, self.icon.Text, self.icon.ShowBalloonTip.call_args_list)))
        self.icon.ShowBalloonTip.side_effect = RuntimeError(secret)
        self.backend.network_verify.side_effect = None
        self.backend.network_verify.return_value = {"gateway_state": "offline"}
        self.tray._run_background_action(name)
        pending.get(timeout=2)()
        self.assertIn("网关离线", self.icon.Text)

    def test_quota_cooldown_is_local_and_thread_start_failure_allows_retry(self):
        pending = self._simulate_sta()
        name = "bridge_refresh_quota"
        self.state["snapshot_epoch"] = "first"
        with patch("backend.tray.Thread", side_effect=RuntimeError):
            self.tray._run_background_action(name)
        self.assertFalse(self.tray._action_threads_active)
        self.backend.bridge_refresh_quota.return_value = {"quota_refresh_state": "timeout"}
        self.tray._run_background_action(name)
        pending.get(timeout=2)()
        self.assertIn("刷新超时", self.icon.Text)
        self.tray._run_background_action(name)
        self.assertIn("冷却", self.icon.Text)
        self.backend.bridge_refresh_quota.assert_called_once()
        self.state["snapshot_epoch"] = "second"
        self.backend.bridge_refresh_quota.return_value = {"quota_refresh_state": "sampled"}
        self.tray._run_background_action(name)
        pending.get(timeout=2)()
        self.assertIn("额度已刷新", self.icon.Text)
        self.assertEqual(self.backend.bridge_refresh_quota.call_count, 2)
        self.assertEqual(set(self.tray._action_feedback), {("second", name)})

    def test_missing_epoch_profile_change_and_exit_suppress_callbacks(self):
        pending = self._simulate_sta()
        self.tray._run_background_action("network_verify")
        self.backend.network_verify.assert_not_called()
        self.assertIn("配置不可用", self.icon.ShowBalloonTip.call_args.args[2])
        self.icon.ShowBalloonTip.reset_mock()
        self.state["snapshot_epoch"] = "first"
        self.backend.network_verify.side_effect = BackendError("PROFILE_CHANGED", "private")
        self.tray._run_background_action("network_verify")
        pending.get(timeout=2)()
        self.backend.network_verify.side_effect = None
        for flag in ("_confirming_exit", "_shutdown_in_progress", "_exiting"):
            self.tray._run_background_action("network_verify")
            callback = pending.get(timeout=2)
            setattr(self.tray, flag, True)
            callback()
            setattr(self.tray, flag, False)
        self.assertFalse(self.tray._action_feedback)
        self.icon.ShowBalloonTip.assert_not_called()

    def test_return_values_are_interpreted_before_reporting_success(self):
        for state in ("sampled", "deferred", "timeout", "failed"):
            self.assertEqual(_action_result("bridge_refresh_quota", {"quota_refresh_state": state}), state.upper())
        self.assertEqual(_action_result("bridge_refresh_quota", {"daemon_healthy": False}), "DAEMON_OFFLINE")
        self.assertEqual(_action_result("network_verify", {"gateway_state": "online"}), "UNVERIFIED")
        self.assertEqual(_action_result("network_verify", {"gateway_state": "degraded"}), "DEGRADED")
        self.assertEqual(_action_result("network_verify", None), "NO_RESULT")

    def test_tray_prefers_tray_summary_when_available_and_forwards_snapshot_epoch_to_actions(self):
        summary = snapshot()
        summary["vm"]["name"] = "Summary VM"
        summary["snapshot_epoch"] = "epoch_tray_123"
        self.backend.tray_summary.reset_mock()
        self.backend.tray_summary.return_value = summary
        self.backend.snapshot.reset_mock()
        for _ in range(20):
            self.timer.Tick.fire(self.timer, None)
        self.assertNotIn("Summary VM", self.icon.Text)
        self.assertIn("运行中", self.icon.Text)
        self.backend.tray_summary.assert_called_once_with()
        self.backend.snapshot.assert_not_called()

        captured_epochs = []

        def verify(*, expected_snapshot_epoch=None):
            captured_epochs.append(expected_snapshot_epoch)

        self.backend.network_verify = verify
        threads = []
        with patch("backend.tray.Thread", side_effect=lambda **kw: (threads.append(Thread(**kw)), threads[-1])[1]):
            self.tray._run_background_action("network_verify")
            threads[-1].join(2)
        self.assertEqual(captured_epochs, ["epoch_tray_123"])

    def test_request_restore_is_off_thread_safe_and_drains_on_sta_tick(self):
        self.form.WindowState = "Maximized"
        self.assertTrue(self.close("UserClosing"))
        self.form.WindowState = "Minimized"
        self.form.Handle.ToInt64.return_value = 0x100020003
        self.form.Show.reset_mock()
        self.form.Activate.reset_mock()
        self.form.BringToFront.reset_mock()

        results = []
        worker = Thread(target=lambda: results.append(self.tray.request_restore()), daemon=True)
        worker.start()
        worker.join(2)

        self.assertEqual(results, [True])
        self.assertTrue(self.tray._restore_pending)
        self.form.Show.assert_not_called()
        self.form.Activate.assert_not_called()
        self.form.BringToFront.assert_not_called()

        with patch("backend.tray.os.name", "nt"), patch("backend.tray.set_foreground_window") as set_fg:
            self.timer.Tick.fire(self.timer, None)
            self.assertFalse(self.tray._restore_pending)
            self.form.Show.assert_called_once_with()
            self.form.Activate.assert_called_once_with()
            self.form.BringToFront.assert_called_once_with()
            self.assertEqual(self.form.WindowState, "Maximized")
            set_fg.assert_called_once_with(0x100020003)

            self.timer.Tick.fire(self.timer, None)
            self.assertEqual(self.form.Show.call_count, 1)

    def test_pre_bind_wake_signal_restores_once_sta_timer_starts(self):
        early_tray = StudioTray(self.backend)
        self.addCleanup(early_tray.dispose)
        early_form = Mock(
            IsDisposed=False, Visible=False, WindowState="Minimized",
            FormClosing=Hook(), FormClosed=Hook(), Resize=Hook(), Activated=Hook(),
        )
        early_form.Handle.ToInt64.return_value = 0x200040005
        early_timer = Mock(Tick=Hook())
        forms = SimpleNamespace(
            NotifyIcon=lambda: Mock(MouseClick=Hook()),
            ContextMenuStrip=lambda: Mock(Items=Mock(Add=lambda _item: None), Opening=Hook()),
            ToolStripMenuItem=lambda label: Mock(Text=label, Enabled=True, Click=Hook()),
            ToolStripSeparator=lambda: None,
            MouseButtons=SimpleNamespace(Left="Left"),
            CloseReason=SimpleNamespace(UserClosing="UserClosing"),
            FormWindowState=SimpleNamespace(Normal="Normal", Minimized="Minimized", Maximized="Maximized"),
            ToolTipIcon=SimpleNamespace(Info="Info"),
            Timer=lambda: early_timer,
        )
        drawing = SimpleNamespace(
            Font=Mock(return_value=Mock()), FontStyle=SimpleNamespace(Bold="Bold"),
            Icon=Mock(), SystemIcons=SimpleNamespace(Application=object()),
        )
        early_window = SimpleNamespace(
            native=early_form, events=SimpleNamespace(before_show=Hook(), closed=Hook()),
        )
        with patch("backend.tray.os.name", "nt"), patch.dict(sys.modules, {
            "System.Windows.Forms": forms,
            "System.Drawing": drawing,
        }), patch("backend.tray.set_foreground_window") as set_fg:
            early_tray.bind(early_window)
            early_tray.request_restore()
            early_form.Show.assert_not_called()
            early_window.events.before_show.fire()
            early_timer.Tick.fire(early_timer, None)
            early_form.Show.assert_called_once_with()
            self.assertEqual(early_form.WindowState, "Normal")
            set_fg.assert_called_once_with(0x200040005)

    def test_user_close_clears_stale_pending_wake(self):
        self.tray.request_restore()
        self.assertTrue(self.tray._restore_pending)
        self.assertTrue(self.close("UserClosing"))
        self.assertFalse(self.tray._restore_pending)
        self.form.Show.reset_mock()
        self.timer.Tick.fire(self.timer, None)
        self.form.Show.assert_not_called()

    def test_maximize_then_minimize_then_wake_preserves_maximized_state(self):
        self.form.Visible = True
        self.form.WindowState = "Maximized"
        self.form.Resize.fire(self.form, None)
        self.assertTrue(self.tray._was_maximized)

        # User minimizes to taskbar (Form.WindowState == Minimized).
        self.form.WindowState = "Minimized"
        self.form.Resize.fire(self.form, None)
        self.assertTrue(self.tray._was_maximized)

        # Secondary wake restores straight back to Maximized (not Normal), and preserves Maximized across another minimize.
        with patch("backend.tray.os.name", "nt"), patch("backend.tray.set_foreground_window"):
            self.tray.request_restore()
            self.timer.Tick.fire(self.timer, None)
            self.assertEqual(self.form.WindowState, "Maximized")
            self.assertTrue(self.tray._was_maximized)

            self.form.WindowState = "Minimized"
            self.form.Resize.fire(self.form, None)
            self.assertTrue(self.close("UserClosing"))
            self.assertTrue(self.tray._was_maximized)
            self.tray.request_restore()
            self.timer.Tick.fire(self.timer, None)
            self.assertEqual(self.form.WindowState, "Maximized")

    def test_webview_visibility_recovers_after_uninitialized_core_or_transient_post_error(self):
        self.backend.reset_mock()
        # 1. CoreWebView2 not initialized yet -> backend receives True once, _webview_visible stays None.
        self.form.browser = SimpleNamespace(webview=SimpleNamespace(CoreWebView2=None))
        self.form.WindowState = "Normal"
        self.form.Activated.fire(self.form, None)
        self.backend.set_visible.assert_called_once_with(True)
        self.assertIsNone(self.tray._webview_visible)

        # 2. CoreWebView2 exists, but PostWebMessageAsJson fails transiently -> _webview_visible still None.
        core = Mock()
        core.PostWebMessageAsJson.side_effect = [RuntimeError("webview busy"), None, None]
        self.form.browser.webview.CoreWebView2 = core
        self.form.Activated.fire(self.form, None)
        self.backend.set_visible.assert_called_once_with(True)
        self.assertIsNone(self.tray._webview_visible)

        # 3. Next wake retries delivery and records _webview_visible = True; subsequent wake forces re-post on reload.
        with patch("backend.tray.os.name", "nt"), patch("backend.tray.set_foreground_window"):
            self.tray.request_restore()
            self.timer.Tick.fire(self.timer, None)
            self.assertIs(self.tray._webview_visible, True)
            self.tray.request_restore()
            self.timer.Tick.fire(self.timer, None)

        self.assertEqual(
            [c.args[0] for c in core.PostWebMessageAsJson.call_args_list],
            [
                '{"type":"studio-visibility","visible":true}',
                '{"type":"studio-visibility","visible":true}',
                '{"type":"studio-visibility","visible":true}',
            ],
        )

    def test_on_exit_fires_on_request_exit_or_form_closed_never_on_bind_ui_failure_or_dispose(self):
        # 1. bind_ui() failure cleans up tray resources via dispose() WITHOUT firing on_exit while window stays open.
        rollback_events = []
        failing_backend = Mock()
        failing_backend.tray_summary.return_value = None
        failing_backend.snapshot.side_effect = RuntimeError("snapshot unavailable")
        rollback_tray = StudioTray(failing_backend, on_exit=lambda: rollback_events.append("on_exit"))
        rollback_menu = Mock(Items=Mock(Add=lambda _item: None), Opening=Hook())
        rollback_menu.Dispose.side_effect = lambda: rollback_events.append("menu.Dispose")
        rollback_form = Mock(
            IsDisposed=False, Visible=True, WindowState="Normal",
            FormClosing=Hook(), FormClosed=Hook(), Resize=Hook(), Activated=Hook(),
        )
        forms = SimpleNamespace(
            NotifyIcon=lambda: Mock(MouseClick=Hook()),
            ContextMenuStrip=lambda: rollback_menu,
            ToolStripMenuItem=lambda label: Mock(Text=label, Enabled=True, Click=Hook()),
            ToolStripSeparator=lambda: None,
            MouseButtons=SimpleNamespace(Left="Left"),
            CloseReason=SimpleNamespace(UserClosing="UserClosing"),
            FormWindowState=SimpleNamespace(Normal="Normal", Minimized="Minimized", Maximized="Maximized"),
            ToolTipIcon=SimpleNamespace(Info="Info"),
            Timer=lambda: Mock(Tick=Hook()),
        )
        drawing = SimpleNamespace(
            Font=Mock(return_value=Mock()), FontStyle=SimpleNamespace(Bold="Bold"),
            Icon=Mock(), SystemIcons=SimpleNamespace(Application=object()),
        )
        rollback_window = SimpleNamespace(
            native=rollback_form, events=SimpleNamespace(before_show=Hook(), closed=Hook()),
        )
        with patch("backend.tray.os.name", "nt"), patch.dict(sys.modules, {
            "System.Windows.Forms": forms,
            "System.Drawing": drawing,
        }):
            rollback_tray.bind(rollback_window)
            with self.assertRaises(RuntimeError):
                rollback_window.events.before_show.fire()
        self.assertEqual(rollback_events, ["menu.Dispose"])
        self.assertFalse(rollback_tray.request_restore())

        # Once the fallback window actually closes, _on_window_closed fires on_exit once.
        rollback_window.events.closed.fire()
        rollback_window.events.closed.fire()
        self.assertEqual(rollback_events, ["menu.Dispose", "on_exit"])
        self.assertFalse(rollback_tray.request_restore())

        # 2. Direct dispose() cleans up UI resources without invoking on_exit.
        direct_calls = []
        tray_dispose_only = StudioTray(self.backend, on_exit=lambda: direct_calls.append("on_exit"))
        tray_dispose_only.dispose()
        tray_dispose_only.dispose()
        self.assertEqual(direct_calls, [])

        # 3. request_exit() invokes on_exit once before dispose() and form.Close(), and rejects subsequent restores.
        events = []

        def on_exit():
            events.append("on_exit")
            raise RuntimeError("ignored exit hook error")

        tray = StudioTray(self.backend, on_exit=on_exit)
        form = Mock(IsDisposed=False)
        form.Close.side_effect = lambda: events.append("form.Close")
        icon = Mock()
        icon.Dispose.side_effect = lambda: events.append("icon.Dispose")
        tray._form = form
        tray._icon = icon

        tray.request_exit(confirm=False)
        self.assertFalse(tray.request_restore())
        tray._on_form_closed()
        tray.dispose()
        self.assertEqual(events, ["on_exit", "icon.Dispose", "form.Close"])

        # 4. Native FormClosed invokes on_exit once and disposes tray resources.
        closed_events = []
        tray_closed = StudioTray(self.backend, on_exit=lambda: closed_events.append("on_exit"))
        closed_icon = Mock()
        closed_icon.Dispose.side_effect = lambda: closed_events.append("icon.Dispose")
        tray_closed._form = Mock(IsDisposed=False)
        tray_closed._icon = closed_icon
        tray_closed._on_form_closed()
        tray_closed._on_form_closed()
        self.assertFalse(tray_closed.request_restore())
        self.assertEqual(closed_events, ["on_exit", "icon.Dispose"])


class TrayMenuModelAndNativePopupTests(unittest.TestCase):
    def test_mock_exit_without_form_stops_guest_and_fires_on_exit_once(self):
        temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        backend = MockBackend(ConfigStore(temp / "profile.json", mock=True))
        done = Event()
        confirm = Mock(return_value=True)
        on_exit = Mock(side_effect=done.set)
        tray = StudioTray(backend, confirm_fn=confirm, on_exit=on_exit)
        tray.request_exit()
        self.assertTrue(done.wait(2))
        tray.request_exit()
        on_exit.assert_called_once_with()
        confirm.assert_called_once()
        self.assertIn("停止并保稿", confirm.call_args.args[1])
        self.assertEqual(backend.snapshot()["vm"]["state"], "Off")

    def test_format_tray_menu_model_tones_paused_state_and_appearance(self):
        with patch("backend.tray.time", return_value=NOW):
            model = format_tray_menu_model(
                snapshot(),
                {"theme": "dark", "color_style": "warm", "glass_opacity": 62, "blur_px": 20, "glow_intensity": 55, "rim_intensity": 70},
            )
        self.assertEqual(model["title"], "ClaudeVM Studio")
        self.assertEqual(model["badge"], {"text": "运行中", "tone": "ok"})
        self.assertEqual(model["appearance"], {
            "theme": "dark", "color_style": "warm", "glass_opacity": 62,
            "blur_px": 20, "glow_intensity": 55, "rim_intensity": 70,
        })
        self.assertEqual(model["status_rows"], [
            {"key": "虚拟机", "value": "运行中（4.5/12 GB）", "tone": "ok"},
            {"key": "出口", "value": "US（已校验）", "tone": "ok"},
            {"key": "桥接", "value": "OPUS · 已登录 · 5h 28% · 周 16.5%", "tone": "ok"},
            {"key": "桌面", "value": "已连接（1440x900）", "tone": "ok"},
        ])
        self.assertEqual([a["id"] for a in model["actions"]], [
            "restore", "network_verify", "bridge_refresh_quota", "exit",
        ])
        self.assertTrue(model["actions"][0]["primary"])
        self.assertTrue(model["actions"][3]["danger"])
        self.assertTrue(model["actions"][3]["separator_before"])

        # Paused VM, offline network, tripped breaker, error RDP -> semantic warn/danger tones
        paused = snapshot()
        paused["vm"].update(state="Paused", rdp_state="error")
        paused["network"].update(gateway_state="offline", exit_verified=False)
        paused["bridge"]["circuit_breaker"] = {"tripped": True}
        with patch("backend.tray.time", return_value=NOW):
            m2 = format_tray_menu_model(paused, {"theme": "auto"})
        self.assertEqual(m2["badge"], {"text": "已暂停", "tone": "warn"})
        self.assertEqual(m2["appearance"], DEFAULT_UI_APPEARANCE)
        self.assertEqual([r["tone"] for r in m2["status_rows"]], ["warn", "danger", "danger", "danger"])

        # Disabled bridge -> idle (not danger); connecting RDP -> info; unverified network -> warn; stale quota -> warn
        disabled = snapshot()
        disabled["vm"].update(state="Off", memory_assigned_mb=0, rdp_state="connecting")
        disabled["network"].update(gateway_state="degraded", exit_verified=False)
        disabled["bridge"].update(enabled=False, daemon_healthy=False)
        with patch("backend.tray.time", return_value=NOW):
            m3 = format_tray_menu_model(disabled)
        self.assertEqual(m3["badge"], {"text": "已关机", "tone": "idle"})
        self.assertEqual([r["tone"] for r in m3["status_rows"]], ["idle", "warn", "idle", "info"])
        self.assertEqual(m3["status_rows"][2]["value"], "已停用")

        stale = snapshot()
        with patch("backend.tray.time", return_value=NOW + 16 * 60):
            m4 = format_tray_menu_model(stale)
        self.assertEqual(m4["status_rows"][2]["tone"], "warn")
        self.assertTrue(m4["status_rows"][2]["value"].endswith(" · 偏旧"))

    def test_native_liquid_glass_tray_menu_show_dispatch_and_dispose(self):
        state = snapshot()
        backend = Mock()
        backend.tray_summary.return_value = state
        backend.get_ui_appearance.return_value = {
            "theme": "dark", "color_style": "cool", "glass_opacity": 54,
            "blur_px": 30, "glow_intensity": 45, "rim_intensity": 60,
        }
        backend.dock.is_fullscreen.return_value = False

        native_menu = Mock(ActionSelected=Hook())
        form = Mock(
            IsDisposed=False, Visible=True, WindowState="Normal",
            FormClosing=Hook(), FormClosed=Hook(), Resize=Hook(), Activated=Hook(),
        )
        icon = Mock(MouseClick=Hook(), MouseUp=Hook())
        timer = Mock(Tick=Hook())
        forms = SimpleNamespace(
            NotifyIcon=lambda: icon,
            ContextMenuStrip=Mock(side_effect=AssertionError("ContextMenuStrip must not be used when native menu loads")),
            ToolStripMenuItem=Mock(),
            ToolStripSeparator=Mock(),
            Cursor=SimpleNamespace(Position=SimpleNamespace(X=1820, Y=1040)),
            MouseButtons=SimpleNamespace(Left="Left", Right="Right"),
            CloseReason=SimpleNamespace(UserClosing="UserClosing"),
            FormWindowState=SimpleNamespace(Normal="Normal", Minimized="Minimized", Maximized="Maximized"),
            ToolTipIcon=SimpleNamespace(Info="Info"),
            Timer=lambda: timer,
        )
        drawing = SimpleNamespace(
            Font=Mock(), FontStyle=SimpleNamespace(Bold="Bold"),
            Icon=Mock(), SystemIcons=SimpleNamespace(Application=object()),
        )
        window = SimpleNamespace(
            native=form, events=SimpleNamespace(before_show=Hook(), closed=Hook()), evaluate_js=Mock(),
        )
        confirm = Mock(return_value=True)
        tray = StudioTray(backend, confirm_fn=confirm)
        self.addCleanup(tray.dispose)

        with (
            patch("backend.tray.os.name", "nt"),
            patch("backend.tray._load_native_tray_menu", return_value=lambda: native_menu),
            patch("backend.tray.time", return_value=NOW),
            patch.dict(sys.modules, {"System.Windows.Forms": forms, "System.Drawing": drawing}),
        ):
            tray.bind(window)
            window.events.before_show.fire()

        self.assertIsNone(icon.ContextMenuStrip)
        self.assertIs(tray._native_menu, native_menu)
        native_menu.EnsureHandleCreated.assert_called_once_with()

        # Right-click fires ShowMenu with live appearance + snapshot JSON and cursor position
        with patch("backend.tray.time", return_value=NOW):
            icon.MouseUp.fire(icon, SimpleNamespace(Button="Right"))
        native_menu.ShowMenu.assert_called_once()
        payload_json, anchor_x, anchor_y = native_menu.ShowMenu.call_args.args
        self.assertEqual((anchor_x, anchor_y), (1820, 1040))
        parsed = json.loads(payload_json)
        self.assertEqual(parsed["appearance"]["theme"], "dark")
        self.assertEqual(parsed["appearance"]["color_style"], "cool")
        self.assertEqual(parsed["badge"], {"text": "运行中", "tone": "ok"})

        # Left-click hides native menu immediately and restores window
        icon.MouseUp.fire(icon, SimpleNamespace(Button="Left"))
        native_menu.HideMenu.assert_called_once_with(False)
        form.Show.assert_called_once_with()

        # ActionSelected dispatches restore, background actions, and exit cleanly
        with patch.object(tray, "_run_background_action") as run_bg, patch.object(tray, "_restore_window") as restore_fn:
            native_menu.ActionSelected.fire("restore")
            restore_fn.assert_called_once_with()
            native_menu.ActionSelected.fire("network_verify")
            native_menu.ActionSelected.fire("bridge_refresh_quota")
            self.assertEqual([c.args for c in run_bg.call_args_list], [("network_verify",), ("bridge_refresh_quota",)])
            native_menu.ActionSelected.fire("unknown_action")

        # Exit action hides & disposes native menu cleanly before closing form
        native_menu.HideMenu.reset_mock()
        state["vm"]["state"] = "Off"

        def confirm_after_hide(title, message):
            native_menu.HideMenu.assert_called_once_with(False)
            return True

        confirm.side_effect = confirm_after_hide
        native_menu.ActionSelected.fire("exit")
        confirm.assert_called_once()
        backend.vm_power.assert_not_called()
        native_menu.Dispose.assert_called_once_with()
        self.assertEqual(native_menu.ActionSelected.handlers, [])
        form.Close.assert_called_once_with()

    def test_ui_set_appearance_api_sync_and_validation(self):
        temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        backend = MockBackend(ConfigStore(temp / "profile.json", mock=True))
        api = BackendAPI(backend)

        # Initial appearance inherits saved config ui defaults
        self.assertEqual(backend.get_ui_appearance(), DEFAULT_UI_APPEARANCE)

        # Partial update works without expected_snapshot_epoch even in Schema 2.0
        self.assertTrue(api.profile_create({"migrate": True, "catalog_revision": 0})["ok"])
        updated = api.ui_set_appearance({"theme": "dark", "color_style": "cool", "glass_opacity": 72})
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(updated["data"], {
            "theme": "dark", "color_style": "cool", "glass_opacity": 72,
            "blur_px": 28, "glow_intensity": 40, "rim_intensity": 48,
        })
        self.assertEqual(backend.get_ui_appearance(), updated["data"])

        # Strict validation rejects bad enums, booleans, out-of-range ints, and unknown keys
        for bad in (
            {"theme": "auto"},
            {"color_style": "neon"},
            {"glass_opacity": True},
            {"glass_opacity": 17},
            {"glass_opacity": 95},
            {"blur_px": 49},
            {"glow_intensity": -1},
            {"rim_intensity": 101},
            {"unknown": 1},
        ):
            with self.subTest(bad=bad):
                res = api.ui_set_appearance(bad)
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"]["code"], "INVALID_PAYLOAD")
