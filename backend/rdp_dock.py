"""Bridge the frontend viewport and the Windows NativeRdpHost control."""

import importlib
import json
import os
import sys
from concurrent.futures import CancelledError, Future, TimeoutError as FutureTimeout
from contextlib import suppress
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Lock, get_ident
from time import monotonic, sleep

from .adapters.windows import powershell
from .common import ROOT, BackendError, is_unsafe_path_str, reject_reparse_chain

RESIZE_SETTLE_SEC = 0.28
RESIZE_BACKOFF_STEPS = (0.5, 1.0, 2.0, 5.0)
STATUS_POLL_INTERVAL_SEC = 0.25
UI_TIMEOUT_SEC = 2.0
DETACH_TIMEOUT_MS = 800
APP_USER_MODEL_ID = "ClaudeVM.Studio"
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_DEFAULT = 0
DWMWCP_DONOTROUND = 1


def disconnected_layout():
    return {"attached": False, "connection_state": 0, "status_text": "Disconnected", "resolution": ""}


def set_process_app_id(app_id: str = APP_USER_MODEL_ID) -> None:
    """Register an explicit AppUserModelID so Windows taskbar binds our custom icon cleanly."""
    if os.name != "nt" or not app_id:
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
    except Exception:
        pass


_HELPER_CACHE: dict[str, object] = {}


def _load_window_helper(native_dir: Path):
    if os.name != "nt":
        return None
    dll_path = Path(native_dir) / "ClaudeVMNative.dll"
    key = str(dll_path)
    cached = _HELPER_CACHE.get(key)
    if cached is not None:
        return cached
    if not dll_path.is_file():
        return None
    try:
        clr = importlib.import_module("clr")
        native_str = str(native_dir)
        if native_str not in sys.path:
            sys.path.append(native_str)
        clr.AddReference(key)
        from ClaudeVMNative import WindowHelper
        _HELPER_CACHE[key] = WindowHelper
        return WindowHelper
    except Exception:
        return None


def _set_dwm_corner_preference(form, preference: int) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        hwnd = ctypes.c_void_p(int(form.Handle.ToInt64()))
        value = ctypes.c_int(preference)
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


def apply_window_branding(form, *, ico_path: Path | None = None, native_dir: Path = ROOT / "native") -> bool:
    """Apply the titlebar and taskbar icons on the owning WinForms thread."""
    if os.name != "nt" or form is None or ico_path is None:
        return False
    ico = Path(ico_path)
    if not ico.is_file():
        return False
    try:
        from System.Drawing import Icon

        form.Icon = Icon(str(ico))
        helper = _load_window_helper(native_dir)
        if helper is not None:
            return bool(helper.SetWindowIcon(form.Handle, str(ico)))
        return True
    except Exception:
        return False


def _append_fullscreen_log(line: str, log_path: Path = ROOT / "state" / "fullscreen.log") -> None:
    """Append a compact, strictly non-sensitive geometry/timing line (keeps last 40 entries)."""
    if not line or line == "{}":
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        existing = log_path.read_text(encoding="utf-8").splitlines() if log_path.is_file() else []
        existing.append(line.strip())
        if len(existing) > 40:
            existing = existing[-40:]
        log_path.write_text("\n".join(existing) + "\n", encoding="utf-8")
    except Exception:
        pass


def notify_transition_ready(
    hwnd_id: int | None,
    *,
    content_ready: bool = False,
    native_dir: Path = ROOT / "native",
) -> None:
    """Signal the native transition from the owning WinForms thread."""
    if os.name != "nt" or not hwnd_id:
        return
    helper = _load_window_helper(native_dir)
    if helper is None:
        return
    try:
        if content_ready and hasattr(helper, "NotifyTransitionContentReadyById"):
            helper.NotifyTransitionContentReadyById(int(hwnd_id))
        elif hasattr(helper, "NotifyTransitionLayoutReadyById"):
            helper.NotifyTransitionLayoutReadyById(int(hwnd_id))
    except Exception:
        pass


def post_fullscreen_reset(form):
    with suppress(Exception):
        core = form.browser.webview.CoreWebView2
        if core is not None:
            core.PostWebMessageAsJson('{"type":"studio-fullscreen","fullscreen":false}')


def apply_window_fullscreen(
    form,
    saved_state: dict,
    enabled: bool,
    *,
    native_dir: Path = ROOT / "native",
    on_before_swap=None,
    on_after_swap=None,
    rdp_host=None,
    bar_height_css: float = 38.0,
    layout_snapshot: dict | None = None,
    last_radius_px: int = 0,
    dark_theme: bool = False,
    animate: bool = True,
) -> bool:
    """Toggle borderless monitor fullscreen on the owning WinForms thread."""
    enabled = bool(enabled)
    if os.name != "nt" or form is None:
        saved_state["active"] = enabled
        return enabled

    try:
        clr = importlib.import_module("clr")
        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        from System import IntPtr
        from System.Drawing import Color
        from System.Windows.Forms import FormBorderStyle, FormWindowState, Screen
    except Exception:
        saved_state["active"] = enabled
        return enabled

    helper = _load_window_helper(native_dir)

    def toggle():
        if (getattr(form, "IsDisposed", False) or not getattr(form, "IsHandleCreated", True)
                or enabled and not getattr(form, "Visible", True)):
            return False
        if not animate and helper is not None and hasattr(helper, "CancelActiveTransition"):
            helper.CancelActiveTransition(int(form.Handle.ToInt64()))
        currently = bool(saved_state.get("active", False))
        if enabled == currently:
            return currently
        try:
            form.BackColor = Color.FromArgb(13, 20, 36) if dark_theme else Color.FromArgb(230, 237, 248)
        except Exception:
            pass
        if callable(on_before_swap):
            try:
                on_before_swap(enabled)
            except Exception:
                pass

        # Fast native Win32 path with verified Maximized double-SWP and dedicated-thread VSync overlay.
        # All WinForms/COM properties (ClientSize, ConnectionState, Visible, Handle) are read strictly
        # here on the STA UI thread to avoid pythonnet GIL + STA COM marshaling deadlocks.
        if helper is not None:
            bar_px = 0
            radius_px = max(0, int(last_radius_px or 0))
            if layout_snapshot is not None:
                try:
                    vp_h = layout_snapshot.get("viewport_height", 0)
                    client_h = form.ClientSize.Height
                    if vp_h > 0 and client_h > 0:
                        scale = client_h / vp_h
                        bar_px = round(max(0.0, float(bar_height_css)) * scale)
                        if radius_px <= 0:
                            base_r = layout_snapshot.get("corner_radius", 21) or 21
                            radius_px = round(base_r * scale)
                except Exception:
                    pass

            rdp_hwnd = IntPtr.Zero
            rdp_connected = False
            if rdp_host is not None and not getattr(rdp_host, "IsDisposed", False):
                try:
                    visible = bool(getattr(rdp_host, "Visible", False))
                    rdp_connected = int(rdp_host.ConnectionState) == 1 and visible
                    if visible and bool(getattr(rdp_host, "IsHandleCreated", True)):
                        rdp_hwnd = rdp_host.Handle
                except Exception:
                    rdp_hwnd = IntPtr.Zero
                    rdp_connected = False

            if animate and hasattr(helper, "SetFullscreenAnimated"):
                active = bool(
                    helper.SetFullscreenAnimated(
                        form.Handle,
                        enabled,
                        rdp_hwnd,
                        max(0, int(bar_px)),
                        max(0, int(radius_px)),
                        bool(dark_theme),
                        bool(rdp_connected),
                    )
                )
            else:
                active = bool(helper.SetFullscreen(form.Handle, enabled))
            saved_state["active"] = active
            if hasattr(helper, "GetLastFullscreenDiagnostics"):
                try:
                    _append_fullscreen_log(str(helper.GetLastFullscreenDiagnostics()))
                except Exception:
                    pass
            if callable(on_after_swap):
                try:
                    on_after_swap(active)
                except Exception:
                    pass
            return active

        # Fallback if native DLL has not been built yet (e.g. mock desktop without compile).
        form.SuspendLayout()
        try:
            if enabled:
                old_state = form.WindowState
                old_bounds = form.RestoreBounds if old_state == FormWindowState.Maximized else form.Bounds
                screen = Screen.FromControl(form)
                saved_state.update(
                    active=True,
                    state=old_state,
                    style=form.FormBorderStyle,
                    bounds=old_bounds,
                    device=getattr(screen, "DeviceName", ""),
                )
                if old_state != FormWindowState.Normal:
                    form.WindowState = FormWindowState.Normal
                form.FormBorderStyle = getattr(FormBorderStyle, "None")
                form.Bounds = screen.Bounds
                _set_dwm_corner_preference(form, DWMWCP_DONOTROUND)
                return True

            old_style = saved_state.get("style", FormBorderStyle.Sizable)
            old_state = saved_state.get("state", FormWindowState.Normal)
            old_bounds = saved_state.get("bounds")
            old_device = saved_state.get("device", "")
            form.FormBorderStyle = old_style
            _set_dwm_corner_preference(form, DWMWCP_DEFAULT)
            form.WindowState = FormWindowState.Normal
            if old_bounds is not None:
                valid = any(getattr(s, "DeviceName", "") == old_device for s in Screen.AllScreens)
                if valid:
                    form.Bounds = old_bounds
                else:
                    form.Size = old_bounds.Size
            if old_state == FormWindowState.Maximized:
                form.WindowState = FormWindowState.Maximized
            saved_state.clear()
            saved_state["active"] = False
            return False
        finally:
            form.ResumeLayout(True)

    try:
        return bool(toggle())
    except Exception as exc:
        raise BackendError("WINDOW_FULLSCREEN_FAILED", "Could not switch desktop fullscreen state.") from exc


def read_credential(path: Path) -> tuple[str, str, str]:
    try:
        if is_unsafe_path_str(str(path)) or path.suffix.lower() != ".xml":
            raise ValueError
        reject_reparse_chain(path.absolute())
        if not path.is_file():
            raise ValueError
        raw = powershell(
            """
            $credential = Import-Clixml -LiteralPath $env:STUDIO_CREDENTIAL_FILE
            if ($credential -isnot [pscredential]) { throw 'Expected a PSCredential' }
            [pscustomobject]@{
                username = $credential.UserName
                password = $credential.GetNetworkCredential().Password
            } | ConvertTo-Json -Compress
            """,
            {"STUDIO_CREDENTIAL_FILE": str(path)},
            timeout=8,
        )
        credential = json.loads(raw)
        identity, password = credential["username"], credential["password"]
        if not isinstance(identity, str) or not identity or not isinstance(password, str):
            raise ValueError
        domain, _, user = identity.rpartition("\\")
        return domain, user, password
    except (BackendError, OSError, ValueError, TypeError, KeyError):
        raw = credential = identity = password = None
    raise BackendError(
        "CREDENTIAL_UNAVAILABLE",
        "Set credential_ref to a PSCredential XML exported with Export-Clixml by this Windows user.",
    ) from None


class RdpDock:
    def __init__(self, *, native_dir=ROOT / "native", on_status_change=None):
        self._native_dir = Path(native_dir)
        self._on_status_change = on_status_change
        self._window = None
        self._host = None
        self._ui_thread_id = None
        self._ui_calls = Queue(maxsize=64)
        self._ui_timer = None
        self._draining_ui = False
        self._accept_ui = False
        self._cached_hwnd_id = None
        self._close_hooked = False
        self._status_lock = Lock()
        self._gate_lock = Lock()
        self._gate_generation = 0
        self._gate_closed = False
        self._tainted = False
        self._taint_hidden_generation = None
        self._detach_task = None
        self._status_seq = 0
        self._layout_seq = 0
        self._layout_epoch = None
        self._bounds_type = None
        self._uint_type = None
        self._host_type = None
        self._layout = None
        self._scale = 100
        self._dynamic_resize = True
        self._last_resize = None
        self._last_bounds = None
        self._last_radius = None
        self._last_generation = None
        self._last_conn_state = 0
        self._disconnecting = False
        self._disconnect_requested = False
        self._session_epoch = 0
        self._resize_backoff_key = None
        self._resize_backoff_failures = 0
        self._resize_backoff_until = 0.0
        self._last_status_poll_at = 0.0
        self._bounds_changed_at = 0.0
        self._immediate_resize = False
        self._transition_deadline = 0.0
        self._was_minimized = False
        self._restore_pending = False
        self._resize_form = None
        self._resize_handler = self._on_form_resize
        self._fullscreen_state: dict = {"active": False}

    def set_status_callback(self, callback):
        self._on_status_change = callback

    def bind(self, window, *, ico_path=None):
        self._window = window
        events = getattr(window, "events", None)
        if os.name == "nt" and events is not None:
            events.before_show += lambda: self.bind_ui(ico_path)

    def bind_ui(self, ico_path=None):
        """Initialize dispatch from pywebview's synchronous WinForms before_show event."""
        if os.name != "nt" or self._window is None:
            return
        form = self._window.native
        if form is None:
            return
        from System.Windows.Forms import Timer

        self._ui_thread_id = get_ident()

        def remember_handle(_sender=None, _args=None):
            if self._form_ready(form):
                self._cached_hwnd_id = int(form.Handle.ToInt64())
                apply_window_branding(form, ico_path=ico_path, native_dir=self._native_dir)

        form.HandleCreated += remember_handle
        form.HandleDestroyed += lambda _sender, _args: self._cleanup_handle()
        remember_handle()
        timer = Timer()
        timer.Interval = 15
        timer.Tick += self._drain_ui
        self._ui_timer = timer
        self._accept_ui = True
        timer.Start()

    def _cleanup_handle(self):
        hwnd_id, self._cached_hwnd_id = self._cached_hwnd_id, None
        if hwnd_id is not None:
            helper = _load_window_helper(self._native_dir)
            if helper is not None:
                try:
                    helper.CleanupWindow(hwnd_id)
                except Exception:
                    pass

    def prepare_cleanup(self):
        # The closing event can be cancelled. Stop dispatch once WinForms confirms the close.
        if self._close_hooked or get_ident() != self._ui_thread_id or self._window is None:
            return
        form = self._window.native
        if form is not None:
            form.FormClosed += lambda _sender, _args: self.cleanup()
            self._close_hooked = True

    def cleanup(self):
        self._accept_ui = False
        if get_ident() == self._ui_thread_id:
            try:
                timer, self._ui_timer = self._ui_timer, None
                if timer is not None:
                    timer.Stop()
                    timer.Dispose()
            except Exception:
                pass
            finally:
                form, self._resize_form = self._resize_form, None
                if form is not None:
                    try:
                        form.Resize -= self._resize_handler
                    except Exception:
                        pass
                self._cleanup_handle()
                self._host = None
        self._window = None
        self._cancel_queued()

    def _cancel_queued(self):
        while True:
            try:
                _, pending = self._ui_calls.get_nowait()
            except Empty:
                break
            pending.cancel()

    @staticmethod
    def _form_ready(form):
        return form is not None and not getattr(form, "IsDisposed", False) and getattr(form, "IsHandleCreated", True)

    def _poll_connection_state(self):
        host = self._host
        if host is None or getattr(host, "IsDisposed", False) is True:
            return
        now = monotonic()
        if now - self._last_status_poll_at < STATUS_POLL_INTERVAL_SEC:
            return
        self._last_status_poll_at = now
        try:
            conn_state = int(host.ConnectionState)
        except Exception:
            return
        was_disconnecting = self._disconnecting
        if conn_state != self._last_conn_state or (conn_state == 0 and was_disconnecting):
            try:
                status = self._status()
                callback = self._on_status_change
                if callable(callback):
                    callback(status)
                if conn_state == 1 and self._last_conn_state != 1:
                    self._session_epoch += 1
                    self._last_resize = None
                    self._reset_resize_backoff()
                self._last_conn_state = conn_state
            except Exception:
                return

    def _reset_resize_backoff(self):
        self._resize_backoff_key = None
        self._resize_backoff_failures = 0
        self._resize_backoff_until = 0.0

    def _drain_ui(self, _sender=None, _args=None):
        if not self._accept_ui or get_ident() != self._ui_thread_id or self._draining_ui:
            return
        # COM can pump Windows messages while a call is in progress.
        self._draining_ui = True
        try:
            self._hide_tainted()
            self._poll_connection_state()
            for _ in range(16):
                try:
                    operation, pending = self._ui_calls.get_nowait()
                except Empty:
                    break
                if pending.set_running_or_notify_cancel():
                    try:
                        pending.set_result(operation())
                    except Exception as exc:
                        pending.set_exception(exc)
        finally:
            self._draining_ui = False

    def is_fullscreen(self) -> bool:
        return bool(self._fullscreen_state.get("active", False))

    def set_fullscreen(self, enabled: bool, *, dark: bool = False, bar_height: float = 38.0,
                       animate: bool = True) -> dict:
        animate = animate and not self._tainted

        def toggle(form):
            previous = self.is_fullscreen()
            active = apply_window_fullscreen(
                form,
                self._fullscreen_state,
                enabled,
                native_dir=self._native_dir,
                rdp_host=self._host,
                bar_height_css=bar_height,
                layout_snapshot=self._layout,
                last_radius_px=self._last_radius or 0,
                dark_theme=bool(dark),
                animate=animate,
            )
            if not animate:
                self._transition_deadline = 0.0
            elif active != previous:
                self._immediate_resize = True
                self._transition_deadline = monotonic() + 1.2
                # Preserve the rounded card until the transition has captured it.
                if active and self._host is not None and bool(self._host.Visible):
                    self._host.RoundCorners(0)
                    self._last_radius = 0
            return active

        if self._window is None or os.name != "nt":
            self._fullscreen_state["active"] = bool(enabled)
            return {"fullscreen": bool(enabled)}
        active = self._on_ui(toggle, self.is_fullscreen, recovery=not enabled)
        return {"fullscreen": active}

    def _signal_transition(self, *, content_ready: bool) -> None:
        if self._transition_deadline <= 0.0:
            return
        if monotonic() > self._transition_deadline:
            self._transition_deadline = 0.0
            return
        notify_transition_ready(
            self._cached_hwnd_id,
            content_ready=content_ready,
            native_dir=self._native_dir,
        )
        if content_ready:
            self._transition_deadline = 0.0

    def ensure_available(self):
        if not (self._native_dir / "ClaudeVMNative.dll").is_file():
            raise BackendError("NATIVE_RDP_NOT_BUILT", "Build the native control with native/Build-NativeRdp.ps1.")
        if os.name != "nt":
            raise BackendError("PLATFORM_UNSUPPORTED", "Embedded RDP requires the Windows desktop.")
        if self._window is None or not self._accept_ui:
            raise BackendError("NATIVE_RDP_DESKTOP_REQUIRED", "Launch the pywebview desktop to use embedded RDP.")

    def _load(self):
        if self._host_type is not None:
            return
        try:
            clr = importlib.import_module("clr")
        except Exception as exc:
            raise BackendError("NATIVE_RDP_DEPENDENCY_MISSING", "Install pythonnet from backend/requirements.txt.") from exc
        try:
            native_dir = str(self._native_dir)
            if native_dir not in sys.path:
                sys.path.append(native_dir)
            clr.AddReference("System.Drawing")
            clr.AddReference(str(self._native_dir / "MSTSCLib.dll"))
            clr.AddReference(str(self._native_dir / "ClaudeVMNative.dll"))
            from System import UInt32
            from System.Drawing import Rectangle
            from ClaudeVMNative import NativeRdpHost

            if not all(hasattr(NativeRdpHost, member) for member in (
                "DetachAndDispose", "SetSizingMode", "HasLockedRedirectionPolicy",
            )):
                raise RuntimeError("The loaded RDP DLL is out of date.")
            self._bounds_type = Rectangle
            self._uint_type = UInt32
            self._host_type = NativeRdpHost
        except Exception as exc:
            raise BackendError(
                "NATIVE_RDP_LOAD_FAILED", "Rebuild both native DLLs and use a compatible Windows desktop runtime."
            ) from exc

    @property
    def layout_generation(self):
        return self._gate_generation

    @property
    def tainted(self):
        return self._tainted

    def _close_gate(self, *, tainted=False):
        with self._gate_lock:
            self._gate_generation += 1
            self._gate_closed = True
            self._tainted = self._tainted or tainted
            generation = self._gate_generation
            self._cancel_queued()
        return generation

    def _reap_detached(self):
        with self._gate_lock:
            host = self._host
            task = self._detach_task
            if host is not None and getattr(host, "IsDisposed", False) is True:
                self._detach_task = None
                self._host = None
                self._disconnecting = False
                return
            if task is not None and getattr(task, "IsCompleted", False):
                succeeded = (
                    not getattr(task, "IsFaulted", False)
                    and not getattr(task, "IsCanceled", False)
                    and bool(getattr(task, "Result", False))
                )
                self._detach_task = None
                if succeeded:
                    self._host = None
                    self._disconnecting = False

    def _hide_tainted(self):
        self._reap_detached()
        generation = self._gate_generation
        if not self._tainted:
            return
        try:
            if self._host is not None:
                self._host.Visible = False
            form = self._window.native if self._window is not None else None
            if self._form_ready(form) and (generation != self._taint_hidden_generation or self.is_fullscreen()):
                apply_window_fullscreen(form, self._fullscreen_state, False,
                                        native_dir=self._native_dir, animate=False)
                post_fullscreen_reset(form)
                self._transition_deadline = 0.0
                self._taint_hidden_generation = generation
        except Exception:
            pass

    def _on_ui(self, operation, unavailable, *, generation=None, recovery=False):
        def run():
            if generation != self._gate_generation or (self._tainted and not recovery):
                raise BackendError("NATIVE_RDP_FAILED", "The desktop layout gate is closed.")
            window = self._window
            form = window.native if window is not None else None
            if not self._accept_ui or not self._form_ready(form):
                return unavailable()
            try:
                value = operation(form)
                if generation != self._gate_generation:
                    raise BackendError("NATIVE_RDP_FAILED", "The desktop request expired.")
                return value
            except BackendError:
                raise
            except Exception as exc:
                if type(exc).__name__ == "TargetInvocationException":
                    inner = getattr(exc, "InnerException", None)
                    if isinstance(inner, BackendError):
                        raise inner from None
                raise BackendError("NATIVE_RDP_FAILED", "The native RDP control could not complete the request.") from None
            finally:
                self._hide_tainted()

        if not self._accept_ui:
            return unavailable()
        if get_ident() == self._ui_thread_id:
            generation = self._gate_generation if generation is None else generation
            return run()
        pending = Future()
        with self._gate_lock:
            generation = self._gate_generation if generation is None else generation
            try:
                self._ui_calls.put_nowait((run, pending))
            except Full:
                raise BackendError("NATIVE_RDP_FAILED", "The desktop UI is busy.") from None
        if not self._accept_ui:
            pending.cancel()
        try:
            return pending.result(timeout=UI_TIMEOUT_SEC)
        except CancelledError:
            if generation != self._gate_generation:
                raise BackendError("NATIVE_RDP_FAILED", "The desktop request was invalidated.") from None
            return unavailable()
        except FutureTimeout:
            pending.cancel()
            self._close_gate(tainted=True)
            raise BackendError("NATIVE_RDP_FAILED", "The desktop UI did not respond in time.") from None

    def quiesce(self):
        generation = self._close_gate()
        if self._window is None:
            self._fullscreen_state["active"] = False
            return

        def unavailable():
            raise BackendError("NATIVE_RDP_FAILED", "The desktop cannot acknowledge detachment.")

        def detach(form):
            self._reap_detached()
            host = self._host
            try:
                if host is not None and getattr(host, "IsDisposed", False) is True:
                    with self._gate_lock:
                        self._host = self._detach_task = host = None
                if host is not None:
                    host.Visible = False
                active = apply_window_fullscreen(
                    form, self._fullscreen_state, False, native_dir=self._native_dir, animate=False,
                )
                if active:
                    raise BackendError("NATIVE_RDP_FAILED", "The desktop did not leave fullscreen.")
                if host is None:
                    return None
                if self._detach_task is None:
                    self._detach_task = host.DetachAndDispose(DETACH_TIMEOUT_MS)
                return self._detach_task
            finally:
                self._transition_deadline = 0.0
                self._layout = None
                self._layout_epoch = None
                self._layout_seq = 0
                self._last_bounds = self._last_radius = self._last_generation = self._last_resize = None
                self._reset_resize_backoff()
                self._last_conn_state = 0
                self._disconnecting = False
                self._disconnect_requested = True

        task = None
        try:
            task = self._on_ui(detach, unavailable, generation=generation, recovery=True)
            if task is not None:
                deadline = monotonic() + DETACH_TIMEOUT_MS / 1000 + 0.25
                if get_ident() != self._ui_thread_id:
                    while not task.IsCompleted and monotonic() < deadline:
                        sleep(0.015)
                if not task.IsCompleted or task.IsFaulted or task.IsCanceled or not task.Result:
                    raise BackendError("NATIVE_RDP_FAILED", "The native RDP session did not detach in time.")
            with self._gate_lock:
                if generation != self._gate_generation:
                    raise BackendError("NATIVE_RDP_FAILED", "The desktop detachment expired.")
                self._tainted = False
        except Exception:
            self._close_gate(tainted=True)
            raise BackendError("NATIVE_RDP_FAILED", "The native RDP session could not be detached.") from None
        finally:
            self._reap_detached()

    def _check_minimized(self, form) -> bool:
        win_state = getattr(form, "WindowState", None)
        minimized = str(win_state) == "Minimized"
        if self._was_minimized and not minimized:
            self._restore_pending = True
        self._was_minimized = minimized
        return minimized

    def _on_form_resize(self, sender, _args):
        if self._accept_ui and self._form_ready(sender):
            self._check_minimized(sender)

    def _hook_form_resize(self, form):
        if self._resize_form is None and hasattr(form, "Resize"):
            form.Resize += self._resize_handler
            self._resize_form = form

    def _next_status_seq(self):
        with self._status_lock:
            self._status_seq += 1
            return self._status_seq

    def _disconnected(self):
        return {**disconnected_layout(), "_seq": self._next_status_seq()}

    def _status(self, _form=None):
        seq = self._next_status_seq()
        host = self._host
        if host is None or getattr(host, "IsDisposed", False) is True:
            return {**disconnected_layout(), "_seq": seq}
        conn_state = int(host.ConnectionState)
        if self._disconnecting:
            if conn_state == 0:
                self._disconnecting = False
                self._disconnect_requested = True
                return {**disconnected_layout(), "_seq": seq}
            return {
                "attached": False,
                "connection_state": 0,
                "status_text": "Disconnecting...",
                "resolution": str(host.Resolution),
                "_seq": seq,
            }
        if self._disconnect_requested:
            return {**disconnected_layout(), "_seq": seq}
        return {
            "attached": True,
            "connection_state": conn_state,
            "status_text": str(host.Status),
            "resolution": str(host.Resolution),
            "_seq": seq,
        }

    def status(self):
        return self._on_ui(self._status, self._disconnected)

    def _place(self, form, layout, *, visible):
        host = self._host
        if self._check_minimized(form):
            host.Visible = False
            return
        if not visible:
            host.Visible = False
        client_w = form.ClientSize.Width
        client_h = form.ClientSize.Height
        vp_w = layout["viewport_width"]
        vp_h = layout["viewport_height"]
        if client_w <= 0 or client_h <= 0 or vp_w <= 0 or vp_h <= 0:
            host.Visible = False
            return
        scale_x = client_w / vp_w
        scale_y = client_h / vp_h
        if abs(scale_x - scale_y) > 0.08 * max(scale_x, scale_y):
            return

        x, width = (round(layout[field] * scale_x) for field in ("x", "width"))
        y, height = (round(layout[field] * scale_y) for field in ("y", "height"))
        if width <= 0 or height <= 0:
            host.Visible = False
            return

        radius = min(round(layout["corner_radius"] * min(scale_x, scale_y)), width // 2, height // 2)
        radius = max(0, radius)
        bounds_tuple = (x, y, width, height)
        bounds_changed = bounds_tuple != self._last_bounds
        radius_changed = radius != self._last_radius
        now = monotonic()
        if bounds_changed:
            host.Bounds = self._bounds_type(x, y, width, height)
            self._last_bounds = bounds_tuple
            self._bounds_changed_at = now

        conn_state = int(host.ConnectionState)
        generation = int(getattr(host, "DisplayGeneration", 0))
        if conn_state == 1 and self._last_conn_state != 1:
            self._session_epoch += 1
            self._last_resize = None
            self._reset_resize_backoff()
        self._last_conn_state = conn_state

        gen_changed = generation != self._last_generation
        if gen_changed:
            self._reset_resize_backoff()
        self._last_generation = generation

        was_visible = bool(host.Visible)
        key = (self._session_epoch, generation, width, height, self._scale)
        target_key = (width, height, self._scale)
        if self._resize_backoff_key is not None and self._resize_backoff_key != target_key:
            self._reset_resize_backoff()
        backoff_ready = self._resize_backoff_key != target_key or now >= self._resize_backoff_until
        settled = (
            self._last_resize is None
            or self._immediate_resize
            or gen_changed
            or (now - self._bounds_changed_at >= RESIZE_SETTLE_SEC)
        )
        will_resize = visible and self._dynamic_resize and conn_state == 1 and self._last_resize != key and settled and backoff_ready
        needs_corner_apply = bounds_changed or radius_changed or gen_changed or (visible and not was_visible) or self._restore_pending

        if needs_corner_apply and not will_resize:
            host.RoundCorners(radius)
            self._last_radius = radius

        if visible:
            if not was_visible:
                host.Visible = True
                host.BringToFront()
            else:
                try:
                    if form.Controls.GetChildIndex(host) != 0:
                        host.BringToFront()
                except Exception:
                    pass
            if will_resize:
                if host.ResizeSession(width, height, self._uint_type(self._scale)):
                    self._last_resize = key
                    self._reset_resize_backoff()
                    self._immediate_resize = False
                    host.RoundCorners(radius)
                    self._last_radius = radius
                    host.RefreshSurface(False)
                    self._restore_pending = False
                    # Reveal windowed chrome behind the shrinking card now; content-ready fires on OnRemoteDesktopSizeChange.
                    self._signal_transition(content_ready=False)
                else:
                    if needs_corner_apply:
                        host.RoundCorners(radius)
                        self._last_radius = radius
                    if self._resize_backoff_key == target_key:
                        self._resize_backoff_failures += 1
                    else:
                        self._resize_backoff_key = target_key
                        self._resize_backoff_failures = 1
                    step_idx = min(self._resize_backoff_failures - 1, len(RESIZE_BACKOFF_STEPS) - 1)
                    self._resize_backoff_until = now + RESIZE_BACKOFF_STEPS[step_idx]
                    self._signal_transition(content_ready=True)
            else:
                if not was_visible or self._restore_pending:
                    host.RefreshSurface(True)
                    self._restore_pending = False
                if not self._dynamic_resize or conn_state != 1 or self._last_resize == key:
                    self._signal_transition(content_ready=True)

    def update_layout(self, layout):
        def update(form):
            seq = layout.get("seq")

            def status():
                result = self._status()
                if layout.get("require_hidden_ack") and (
                    self._host is None or not bool(self._host.Visible)
                ):
                    result["hidden_ack"] = True
                return result
            if seq is not None:
                epoch = layout.get("epoch")
                if epoch is not None and epoch != self._layout_epoch:
                    if self._layout_epoch is not None and epoch < self._layout_epoch:
                        return status()
                    self._layout_epoch = epoch
                elif seq <= self._layout_seq:
                    return status()
                self._layout_seq = seq
            self._layout = layout
            if self._host is not None and not self._disconnect_requested and not self._disconnecting:
                visible = not self._gate_closed and layout["visible"] and not layout["hidden"]
                if visible:
                    self._place(form, layout, visible=True)
                else:
                    self._host.Visible = False
                    self._signal_transition(content_ready=True)
            else:
                self._signal_transition(content_ready=True)
            return status()

        def unavailable():
            result = self._disconnected()
            if self._window is None and layout.get("require_hidden_ack"):
                result["hidden_ack"] = True
            return result

        return self._on_ui(
            update, unavailable, generation=layout.get("_generation"),
            recovery=bool((layout.get("hidden") or layout.get("require_hidden_ack")) and not layout.get("visible")),
        )

    def connect(self, vm, base, *, expected_principal=None):
        self.ensure_available()
        if self._tainted or self._host is not None and (self._disconnect_requested or self._disconnecting):
            self.quiesce()
        generation = self._gate_generation
        current = self._on_ui(self._status, lambda: None)
        if current is None:
            return self._disconnected()
        if current["connection_state"] in (1, 2):
            return current
        identity = read_credential(base / vm["credential_ref"])
        if expected_principal:
            domain, user, _ = identity
            guest = expected_principal["guest_computer_name"].casefold()
            expected = expected_principal["guest_username"].casefold()
            if (expected and user.casefold() != expected
                    or guest and domain.casefold() not in ("", ".", guest)):
                raise BackendError("CREDENTIAL_UNAVAILABLE", "The credential does not match the profile's guest principal.")
        rdp = vm["rdp"]

        def open_session(form):
            self._load()
            current = self._status()
            if current["connection_state"] in (1, 2):
                return current
            if self._host is None:
                host = self._host_type()
                begin_init = getattr(host, "BeginInit", None)
                end_init = getattr(host, "EndInit", None)
                if callable(begin_init):
                    begin_init()
                host.Visible = False
                form.Controls.Add(host)
                if callable(end_init):
                    end_init()
                host.CreateControl()
                # Visible is false, so explicitly create the Panel/ActiveX HWNDs before Open uses GetOcx.
                _ = host.Handle
                self._host = host
                self._hook_form_resize(form)
            self._scale = rdp["dpi_scale_percent"]
            self._dynamic_resize = rdp.get("dynamic_resize", True)
            sizing = getattr(self._host, "SetSizingMode", None)
            if callable(sizing):
                sizing(self._dynamic_resize, rdp.get("fixed_resolution", "1920x1080"))
            elif not self._dynamic_resize:
                raise BackendError("NATIVE_RDP_FAILED", "Rebuild the native RDP control to use fixed resolution.")
            self._session_epoch += 1
            self._last_resize = None
            self._reset_resize_backoff()
            set_scale = getattr(self._host, "SetInitialScale", None)
            if callable(set_scale):
                set_scale(self._uint_type(self._scale))
            if self._layout is not None:
                self._place(form, self._layout, visible=False)
            self._host.Open(
                rdp["host"], rdp["port"], *identity, rdp["redirect_clipboard"], False,
                "",
            )
            with self._gate_lock:
                if generation != self._gate_generation:
                    raise BackendError("NATIVE_RDP_FAILED", "The desktop connection expired.")
                self._disconnecting = False
                self._disconnect_requested = False
                self._gate_closed = False
            self._last_conn_state = int(self._host.ConnectionState)
            self._last_status_poll_at = monotonic()
            return self._status()

        return self._on_ui(open_session, self._disconnected, generation=generation)

    def disconnect(self):
        if self._tainted:
            self.quiesce()
            return self._disconnected()

        def close_session(_form):
            if self._host is None:
                return self._disconnected()
            self._host.Visible = False
            self._host.Disconnect()
            self._session_epoch += 1
            self._last_resize = None
            self._reset_resize_backoff()
            conn_state = int(self._host.ConnectionState)
            self._last_conn_state = conn_state
            self._last_status_poll_at = monotonic()
            if conn_state == 0:
                self._disconnecting = False
                self._disconnect_requested = True
                return self._disconnected()
            self._disconnecting = True
            self._disconnect_requested = False
            return self._status()

        return self._on_ui(close_session, self._disconnected)
