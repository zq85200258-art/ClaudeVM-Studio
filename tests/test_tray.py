import sys
import unittest
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.common import iso_utc
from backend.tray import StudioTray, format_tray_status_lines, format_tray_tooltip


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
    def test_normal_tooltip(self):
        self.assertEqual(
            format_tray_tooltip(snapshot()),
            "ClaudeVM Studio\nTest VM · 运行中\nUS · 已登录 · 5h 28%",
        )

    def test_long_tooltip_fits_winforms_limit(self):
        for vm_name in ("A" * 100, "A" + "🖥" * 40):
            with self.subTest(vm_name=vm_name):
                state = snapshot()
                state["vm"]["name"] = vm_name
                state["network"]["actual_exit_ip"] = "2001:db8:1234:5678:90ab:cdef:1234:5678"
                tooltip = format_tray_tooltip(state)
                self.assertTrue(tooltip.startswith("ClaudeVM Studio\nA"))
                self.assertTrue(tooltip.endswith("…"))
                self.assertLessEqual(len(tooltip), 63)
                self.assertLessEqual(len(tooltip.encode("utf-16-le")) // 2, 63)
                self.assertIn(state["network"]["actual_exit_ip"], format_tray_status_lines(state)[1])

    def test_missing_and_empty_fields(self):
        for state in ({}, {"vm": {"name": " \n "}, "network": None, "bridge": {"quota": None}}):
            with self.subTest(state=state):
                self.assertEqual(format_tray_tooltip(state), "ClaudeVM Studio\n-- · 状态未知\n-- · 待登录")
                self.assertEqual(format_tray_status_lines(state), [
                    "虚拟机：-- · 状态未知",
                    "出口：-- · --（待核验）",
                    "桥接：-- · 待登录 · 守护离线 · 5h -- · 周 --",
                    "桌面：未连接",
                ])

    def test_live_status_lines(self):
        with patch("backend.tray.time", return_value=NOW):
            self.assertEqual(format_tray_status_lines(snapshot()), [
                "虚拟机：Test VM · 运行中（4.5/12 GB）",
                "出口：US · 203.0.113.10（已校验）",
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
            self.assertEqual(format_tray_tooltip(state), "ClaudeVM Studio\nTest VM · 已关机\n离线 · 待登录")
            self.assertEqual(format_tray_status_lines(state), [
                "虚拟机：Test VM · 已关机",
                "出口：-- · --（离线）",
                "桥接：OPUS · 待登录 · 守护离线 · 5h -- · 周 16.5%",
                "桌面：未连接",
            ])

    def test_connecting_and_unverified(self):
        state = snapshot()
        state["vm"].update(rdp_state="connecting", memory_max_mb=None)
        state["network"]["exit_verified"] = False
        lines = format_tray_status_lines(state)
        self.assertEqual(lines[0], "虚拟机：Test VM · 运行中")
        self.assertEqual(lines[1], "出口：US · 203.0.113.10（待核验）")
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
        self.assertEqual(format_tray_tooltip(state), "ClaudeVM Studio\nTest VM · 运行中\nUS · 已登录")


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
        self.tray = StudioTray(self.backend)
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
            "显示主窗口", "立即巡检出口", "刷新额度状态", "退出 ClaudeVM Studio",
        ])
        self.assertIs(restore.Font, self.bold_font)
        self.assertEqual(self.timer.Interval, 150)
        self.timer.Start.assert_called_once_with()

        self.state["vm"].update(state="Off", memory_assigned_mb=0, rdp_state="disconnected")
        self.menu.Opening.fire(self.menu, None)
        self.assertEqual(self.menu_items[0].Text, "虚拟机：Test VM · 已关机")
        self.assertEqual(self.menu_items[3].Text, "桌面：未连接")
        for _ in range(19):
            self.timer.Tick.fire(self.timer, None)
        self.assertIn("Test VM · 运行中", self.icon.Text)
        self.timer.Tick.fire(self.timer, None)
        self.assertIn("Test VM · 已关机", self.icon.Text)

        with patch.object(self.tray, "_run_background_action") as run_action:
            verify.Click.fire(verify, None)
            run_action.assert_called_once_with("network_verify")
            run_action.reset_mock()
            quota.Click.fire(quota, None)
            run_action.assert_called_once_with("bridge_refresh_quota")

    def test_request_exit_disposes_before_closing_without_power_action(self):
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

    def test_background_actions_deduplicate_and_allow_retry_after_error(self):
        started, release = Event(), Event()
        threads = []

        def verify():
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
                self.backend.bridge_refresh_quota.assert_called_once_with()
                self.assertTrue(all(thread.daemon for thread in threads))
            finally:
                release.set()
                for thread in threads:
                    thread.join(3)

            self.assertEqual(self.tray._action_threads_active, set())
            self.backend.network_verify.assert_called_once_with()
            self.tray._run_background_action("network_verify")
            threads[-1].join(3)
            self.assertEqual(self.backend.network_verify.call_count, 2)
            self.assertEqual(self.tray._action_threads_active, set())

    def test_tray_prefers_tray_summary_when_available_and_forwards_snapshot_epoch_to_actions(self):
        summary = snapshot()
        summary["vm"]["name"] = "Summary VM"
        summary["snapshot_epoch"] = "epoch_tray_123"
        self.backend.tray_summary.reset_mock()
        self.backend.tray_summary.return_value = summary
        self.backend.snapshot.reset_mock()
        for _ in range(20):
            self.timer.Tick.fire(self.timer, None)
        self.assertIn("Summary VM", self.icon.Text)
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

        worker = Thread(target=self.tray.request_restore, daemon=True)
        worker.start()
        worker.join(2)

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
