"""Windows notification-area controls and snapshot formatting."""

import inspect
import os
from collections.abc import Callable
from contextlib import suppress

from .rdp_dock import post_fullscreen_reset
from pathlib import Path
from threading import Lock, Thread
from time import time

from .adapters.bridge import percent
from .common import as_dict, count, parse_time
from .single_instance import set_foreground_window


TITLE = "ClaudeVM Studio"
TRAY_TICK_INTERVAL_MS = 150
TOOLTIP_REFRESH_TICKS = 20
VM_STATES = {
    "Running": "运行中",
    "Off": "已关机",
    "Starting": "启动中",
    "Stopping": "停止中",
    "Saved": "已保存",
}


def _label(value: object, default: str = "--") -> str:
    if isinstance(value, str):
        return " ".join(value.replace("\0", "").split()) or default
    return default


def _vm_status(vm: dict) -> str:
    state = VM_STATES.get(_label(vm.get("state")), "状态未知")
    return f"{_label(vm.get('name'))} · {state}"


def _login_status(bridge: dict) -> str:
    return "已登录" if bridge.get("guest_claude_logged_in") is True else "待登录"


def format_tray_tooltip(snapshot: dict) -> str:
    vm = as_dict(snapshot.get("vm"))
    network = as_dict(snapshot.get("network"))
    bridge = as_dict(snapshot.get("bridge"))
    five_hour = as_dict(as_dict(bridge.get("quota")).get("five_hour"))
    country = "离线" if network.get("gateway_state") == "offline" else _label(network.get("actual_country"))
    status = f"{country} · {_login_status(bridge)}"
    used = percent(five_hour.get("used_percent"))
    if five_hour.get("enabled") is not False and used is not None:
        status += f" · 5h {used:g}%"

    tooltip = f"{TITLE}\n{_vm_status(vm)}\n{status}"
    # NotifyIcon.Text counts UTF-16 code units, including both halves of an emoji.
    encoded = tooltip.encode("utf-16-le", errors="replace")
    if len(encoded) > 63 * 2:
        return encoded[:62 * 2].decode("utf-16-le", errors="ignore") + "…"
    return encoded.decode("utf-16-le")


def format_tray_status_lines(snapshot: dict) -> list[str]:
    vm = as_dict(snapshot.get("vm"))
    network = as_dict(snapshot.get("network"))
    bridge = as_dict(snapshot.get("bridge"))
    quota = as_dict(bridge.get("quota"))

    vm_line = f"虚拟机：{_vm_status(vm)}"
    assigned = count(vm.get("memory_assigned_mb"))
    maximum = count(vm.get("memory_max_mb"))
    if assigned and maximum:
        vm_line += f"（{assigned / 1024:.1f}/{maximum / 1024:.0f} GB）"

    network_status = "已校验" if network.get("exit_verified") is True else "待核验"
    if network.get("gateway_state") == "offline":
        network_status = "离线"
    country = _label(network.get("actual_country"))
    ip = _label(network.get("actual_exit_ip"))
    network_line = f"出口：{country} · {ip}（{network_status}）"

    bridge_status = [_label(bridge.get("default_model")).upper(), _login_status(bridge)]
    if not bridge.get("daemon_healthy"):
        bridge_status.append("守护离线")
    for key, label in (("five_hour", "5h"), ("weekly", "周")):
        limit = as_dict(quota.get(key))
        if limit.get("enabled") is not False:
            used = percent(limit.get("used_percent"))
            usage = "--" if used is None else f"{used:g}%"
            bridge_status.append(f"{label} {usage}")
    sampled_at = parse_time(quota.get("sampled_at"))
    if sampled_at is not None and time() - sampled_at > 15 * 60:
        bridge_status.append("偏旧")

    rdp_state = vm.get("rdp_state")
    if rdp_state == "connected":
        rdp_status = "已连接"
        resolution = _label(vm.get("rdp_resolution"), default="")
        if resolution:
            rdp_status += f"（{resolution}）"
    elif rdp_state == "connecting":
        rdp_status = "连接中"
    else:
        rdp_status = "未连接"

    return [vm_line, network_line, "桥接：" + " · ".join(bridge_status), f"桌面：{rdp_status}"]


class StudioTray:
    def __init__(
        self,
        backend,
        *,
        ico_path: Path | None = None,
        on_exit: Callable[[], object] | None = None,
    ):
        self._backend = backend
        self._ico_path = ico_path
        self._on_exit = on_exit
        self._window = None
        self._form = None
        self._icon = None
        self._ico_handle = None
        self._menu = None
        self._status_items = []
        self._timer = None
        self._restore_font = None
        self._window_state = None
        self._visible = None
        self._webview_visible = None
        self._visibility_handler = self._on_visibility_changed
        self._exiting = False
        self._bind_failed = False
        self._shown_hide_tip = False
        self._was_maximized = False
        self._restore_pending = False
        self._tooltip_ticks = 0
        self._action_threads_active = set()
        self._lock = Lock()

    def request_restore(self) -> bool:
        with self._lock:
            if self._exiting or self._bind_failed:
                return False
            self._restore_pending = True
            return True

    def _fire_on_exit(self):
        with self._lock:
            self._exiting = True
            on_exit, self._on_exit = self._on_exit, None
            form = self._form
        if on_exit is not None:
            with suppress(Exception):
                on_exit()
        return form

    def bind(self, window):
        self._window = window
        events = getattr(window, "events", None)
        if os.name == "nt" and events is not None:
            events.before_show += self.bind_ui
            events.closed += self._on_window_closed

    def _on_window_closed(self):
        # pywebview dispatches closed on a worker. Native FormClosed owns UI cleanup.
        with self._lock:
            has_form = self._form is not None
        if not has_form:
            self._fire_on_exit()
            self.dispose()

    def _on_form_closed(self, _sender=None, _args=None):
        self._fire_on_exit()
        self.dispose()

    def bind_ui(self):
        """Create the tray on pywebview's WinForms STA thread."""
        form = getattr(self._window, "native", None)
        if self._form is not None:
            return
        if form is None:
            with self._lock:
                self._bind_failed = True
            return

        try:
            from System.Drawing import Font, FontStyle, Icon, SystemIcons
            from System.Windows.Forms import (
                CloseReason, ContextMenuStrip, FormWindowState, MouseButtons, NotifyIcon,
                Timer, ToolStripMenuItem, ToolStripSeparator, ToolTipIcon,
            )

            self._form = form
            self._window_state = FormWindowState
            if getattr(form, "Visible", False) and form.WindowState != FormWindowState.Minimized:
                self._was_maximized = form.WindowState == FormWindowState.Maximized
            with suppress(Exception):
                if self._ico_path is not None and self._ico_path.is_file():
                    self._ico_handle = Icon(str(self._ico_path))

            self._menu = menu = ContextMenuStrip()
            snapshot = self._read_summary()
            for line in format_tray_status_lines(snapshot):
                item = ToolStripMenuItem(line)
                item.Enabled = False
                menu.Items.Add(item)
                self._status_items.append(item)
            menu.Opening += self._refresh_status
            menu.Items.Add(ToolStripSeparator())

            restore = ToolStripMenuItem("显示主窗口")
            menu.Items.Add(restore)
            self._restore_font = Font(restore.Font, FontStyle.Bold)
            restore.Font = self._restore_font
            restore.Click += lambda _s, _a: self._restore_window()

            for label, action in (("立即巡检出口", "network_verify"), ("刷新额度状态", "bridge_refresh_quota")):
                item = ToolStripMenuItem(label)
                menu.Items.Add(item)
                item.Click += lambda _s, _a, name=action: self._run_background_action(name)

            menu.Items.Add(ToolStripSeparator())
            exit_item = ToolStripMenuItem(f"退出 {TITLE}")
            menu.Items.Add(exit_item)
            exit_item.Click += lambda _s, _a: self.request_exit()

            self._icon = icon = NotifyIcon()
            icon.Icon = self._ico_handle or getattr(form, "Icon", None) or SystemIcons.Application
            icon.ContextMenuStrip = menu
            icon.Text = format_tray_tooltip(snapshot)
            icon.Visible = True

            def on_mouse_click(_sender, args):
                if args.Button == MouseButtons.Left:
                    self._restore_window()

            icon.MouseClick += on_mouse_click

            self._tooltip_ticks = 0
            self._timer = timer = Timer()
            timer.Interval = TRAY_TICK_INTERVAL_MS
            timer.Tick += self._on_timer_tick
            timer.Start()

            form.FormClosed += self._on_form_closed
            form.Resize += self._visibility_handler
            form.Activated += self._visibility_handler
            form.FormClosing += lambda _s, args: self._on_form_closing(args, CloseReason, ToolTipIcon)
        except Exception:
            with self._lock:
                self._bind_failed = True
            self.dispose()
            raise

    def _read_summary(self):
        summary_fn = getattr(self._backend, "tray_summary", None)
        if callable(summary_fn):
            summary = summary_fn()
            if isinstance(summary, dict):
                return summary
        return self._backend.snapshot()

    def _refresh_status(self, _sender, _args):
        lines = format_tray_status_lines(self._read_summary())
        for item, line in zip(self._status_items, lines):
            item.Text = line

    def _on_timer_tick(self, sender, args):
        restore = False
        with self._lock:
            if self._restore_pending and not self._exiting:
                self._restore_pending = False
                restore = True
        if restore:
            self._restore_window()
        self._tooltip_ticks += 1
        if self._tooltip_ticks >= TOOLTIP_REFRESH_TICKS:
            self._tooltip_ticks = 0
            self._refresh_tooltip(sender, args)

    def _refresh_tooltip(self, _sender, _args):
        icon = self._icon
        if icon is not None:
            tooltip = format_tray_tooltip(self._read_summary())
            if icon.Text != tooltip:
                icon.Text = tooltip

    def _set_visible(self, visible, *, force_webview: bool = False):
        if self._visible != visible:
            self._visible = visible
            self._backend.set_visible(visible)
        if force_webview or self._webview_visible != visible:
            delivered = False
            # WebView2 is optional until the page has initialized. This call returns on the STA.
            with suppress(Exception):
                core = self._form.browser.webview.CoreWebView2
                if core is not None:
                    value = "true" if visible else "false"
                    core.PostWebMessageAsJson(f'{{"type":"studio-visibility","visible":{value}}}')
                    delivered = True
            if delivered:
                self._webview_visible = visible
            elif force_webview and self._webview_visible == visible:
                self._webview_visible = None

    def _on_visibility_changed(self, _sender, _args):
        form = self._form
        if form is not None and not self._exiting and not form.IsDisposed:
            is_visible = bool(form.Visible) and form.WindowState != self._window_state.Minimized
            if is_visible:
                self._was_maximized = form.WindowState == self._window_state.Maximized
            self._set_visible(is_visible)

    def _on_form_closing(self, args, close_reason, tooltip_icon):
        form = self._form
        if form is None or self._exiting or args.CloseReason != close_reason.UserClosing:
            return

        args.Cancel = True
        with self._lock:
            self._restore_pending = False
        dock = getattr(self._backend, "dock", None)
        with suppress(Exception):
            if dock is not None:
                dock.set_fullscreen(False, animate=False)
        post_fullscreen_reset(form)
        if form.WindowState != self._window_state.Minimized:
            self._was_maximized = form.WindowState == self._window_state.Maximized
        form.Hide()
        self._set_visible(False)
        if not self._shown_hide_tip:
            self._shown_hide_tip = True
            with suppress(Exception):
                self._icon.ShowBalloonTip(
                    2500, TITLE, "已最小化到系统托盘，左键恢复窗口，右键查看状态或退出。", tooltip_icon.Info,
                )

    def _restore_window(self):
        form = self._form
        if form is None or self._exiting or form.IsDisposed:
            return

        target_maximized = self._was_maximized
        form.ShowInTaskbar = True
        form.Show()
        if target_maximized and form.WindowState != self._window_state.Maximized:
            form.WindowState = self._window_state.Maximized
        elif form.WindowState == self._window_state.Minimized:
            form.WindowState = self._window_state.Normal
        self._was_maximized = form.WindowState == self._window_state.Maximized
        form.Activate()
        form.BringToFront()
        if os.name == "nt":
            with suppress(Exception):
                set_foreground_window(int(form.Handle.ToInt64()))
        self._set_visible(True, force_webview=True)

    def _current_snapshot_epoch(self) -> str | None:
        summary = self._read_summary()
        epoch = summary.get("snapshot_epoch") if isinstance(summary, dict) else None
        if isinstance(epoch, str) and epoch:
            return epoch
        with suppress(Exception):
            snap = self._backend.snapshot()
            if isinstance(snap, dict):
                epoch = snap.get("snapshot_epoch")
                if isinstance(epoch, str) and epoch:
                    return epoch
        return None

    def _run_background_action(self, name):
        with self._lock:
            if self._exiting or name in self._action_threads_active:
                return
            self._action_threads_active.add(name)

        epoch = self._current_snapshot_epoch()

        def run():
            try:
                fn = getattr(self._backend, name)
                if epoch is not None:
                    accepts_epoch = False
                    with suppress(TypeError, ValueError):
                        params = inspect.signature(fn).parameters
                        accepts_epoch = "expected_snapshot_epoch" in params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        )
                    if accepts_epoch:
                        fn(expected_snapshot_epoch=epoch)
                    else:
                        fn()
                else:
                    fn()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._action_threads_active.discard(name)

        try:
            Thread(target=run, daemon=True).start()
        except RuntimeError:
            with self._lock:
                self._action_threads_active.discard(name)

    def request_exit(self):
        form = self._fire_on_exit()
        self.dispose()
        if form is not None and not form.IsDisposed:
            form.Close()

    def dispose(self):
        with self._lock:
            self._restore_pending = False
            timer, self._timer = self._timer, None
            icon, self._icon = self._icon, None
            menu, self._menu = self._menu, None
            restore_font, self._restore_font = self._restore_font, None
            ico_handle, self._ico_handle = self._ico_handle, None
            self._status_items.clear()
            form, self._form = self._form, None
            self._window = None

        if form is not None:
            with suppress(Exception):
                form.Resize -= self._visibility_handler
            with suppress(Exception):
                form.Activated -= self._visibility_handler
        if timer is not None:
            with suppress(Exception):
                timer.Stop()
        if icon is not None:
            with suppress(Exception):
                icon.Visible = False
        for component in (timer, icon, menu, restore_font, ico_handle):
            if component is not None:
                with suppress(Exception):
                    component.Dispose()
