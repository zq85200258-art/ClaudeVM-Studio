"""Windows single-instance desktop lock and wake-event signaling."""

from __future__ import annotations

import ctypes
import hashlib
import os
import stat
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from threading import Lock, Thread, current_thread, get_ident
from time import sleep
from types import SimpleNamespace

from .common import reject_reparse_chain

SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
EVENT_MODIFY_STATE = 0x0002
ASFW_ANY = 0xFFFFFFFF
WAKE_OPEN_RETRIES = 20
WAKE_OPEN_DELAY_SEC = 0.05
LISTENER_JOIN_TIMEOUT_SEC = 0.5

_WIN32_LOCK = Lock()
_WIN32_API: SimpleNamespace | None = None
_ACTIVE_LOCK = Lock()
_ACTIVE_OWNERS: dict[str, tuple[int, int]] = {}


def instance_key(storage_dir: Path) -> str:
    """Derive a deterministic 16-hex-char instance key from the storage path."""
    target = Path(storage_dir)
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target.absolute()
    normalized = os.path.normcase(str(resolved))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def instance_names(storage_dir: Path) -> tuple[str, str, Path]:
    """Return (mutex_name, wake_event_name, pid_file_path) for storage_dir."""
    storage = Path(storage_dir)
    key = instance_key(storage)
    mutex_name = f"Local\\ClaudeVMStudio.Desktop.{key}"
    wake_name = f"Local\\ClaudeVMStudio.Wake.{key}"
    pid_file = storage.parent / "instance.pid"
    return mutex_name, wake_name, pid_file


def _win32() -> SimpleNamespace:
    """Bind Win32 APIs with explicit 64-bit-safe argtypes and restype."""
    global _WIN32_API
    if _WIN32_API is not None:
        return _WIN32_API
    with _WIN32_LOCK:
        if _WIN32_API is not None:
            return _WIN32_API

        from ctypes import wintypes

        HANDLE = ctypes.c_void_p
        LPVOID = ctypes.c_void_p
        LPCWSTR = ctypes.c_wchar_p

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", LPVOID),
                ("bInheritHandle", wintypes.BOOL),
            ]

        class SID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("Sid", LPVOID),
                ("Attributes", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        kernel32.GetCurrentProcess.argtypes = ()
        kernel32.GetCurrentProcess.restype = HANDLE

        kernel32.CloseHandle.argtypes = (HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        kernel32.LocalFree.argtypes = (LPVOID,)
        kernel32.LocalFree.restype = LPVOID

        kernel32.WaitForSingleObject.argtypes = (HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD

        kernel32.WaitForMultipleObjects.argtypes = (
            wintypes.DWORD,
            ctypes.POINTER(HANDLE),
            wintypes.BOOL,
            wintypes.DWORD,
        )
        kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

        kernel32.CreateMutexW.argtypes = (LPVOID, wintypes.BOOL, LPCWSTR)
        kernel32.CreateMutexW.restype = HANDLE

        kernel32.ReleaseMutex.argtypes = (HANDLE,)
        kernel32.ReleaseMutex.restype = wintypes.BOOL

        kernel32.CreateEventW.argtypes = (LPVOID, wintypes.BOOL, wintypes.BOOL, LPCWSTR)
        kernel32.CreateEventW.restype = HANDLE

        kernel32.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, LPCWSTR)
        kernel32.OpenEventW.restype = HANDLE

        kernel32.SetEvent.argtypes = (HANDLE,)
        kernel32.SetEvent.restype = wintypes.BOOL

        advapi32.OpenProcessToken.argtypes = (HANDLE, wintypes.DWORD, ctypes.POINTER(HANDLE))
        advapi32.OpenProcessToken.restype = wintypes.BOOL

        advapi32.GetTokenInformation.argtypes = (
            HANDLE,
            ctypes.c_int,
            LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        advapi32.GetTokenInformation.restype = wintypes.BOOL

        advapi32.ConvertSidToStringSidW.argtypes = (LPVOID, ctypes.POINTER(LPVOID))
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
            LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(LPVOID),
            ctypes.POINTER(wintypes.ULONG),
        )
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

        user32.AllowSetForegroundWindow.argtypes = (wintypes.DWORD,)
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL

        user32.SetForegroundWindow.argtypes = (HANDLE,)
        user32.SetForegroundWindow.restype = wintypes.BOOL

        _WIN32_API = SimpleNamespace(
            HANDLE=HANDLE,
            LPVOID=LPVOID,
            LPCWSTR=LPCWSTR,
            DWORD=wintypes.DWORD,
            SECURITY_ATTRIBUTES=SECURITY_ATTRIBUTES,
            SID_AND_ATTRIBUTES=SID_AND_ATTRIBUTES,
            kernel32=kernel32,
            advapi32=advapi32,
            user32=user32,
        )
        return _WIN32_API


def _current_user_sid(win32: SimpleNamespace) -> str | None:
    h_token = win32.HANDLE()
    if not win32.advapi32.OpenProcessToken(
        win32.kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(h_token)
    ) or not h_token.value:
        return None
    try:
        needed = win32.DWORD(0)
        win32.advapi32.GetTokenInformation(h_token.value, TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not win32.advapi32.GetTokenInformation(
            h_token.value, TOKEN_USER_CLASS, buf, needed.value, ctypes.byref(needed)
        ):
            return None
        token_user = win32.SID_AND_ATTRIBUTES.from_buffer(buf)
        if not token_user.Sid:
            return None
        sid_ptr = win32.LPVOID()
        if not win32.advapi32.ConvertSidToStringSidW(token_user.Sid, ctypes.byref(sid_ptr)) or not sid_ptr.value:
            return None
        try:
            user_sid = ctypes.wstring_at(sid_ptr.value)
        finally:
            win32.kernel32.LocalFree(sid_ptr.value)
        return user_sid if user_sid.startswith("S-1-") else None
    finally:
        win32.kernel32.CloseHandle(h_token.value)


def _build_security_descriptor(win32: SimpleNamespace) -> tuple[int | None, str | None]:
    """Construct cross-integrity SDDL (same user Medium <-> High safe)."""
    try:
        user_sid = _current_user_sid(win32)
        if not user_sid:
            return None, None
        sddl = f"D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;{user_sid})S:(ML;;NW;;;ME)"
        sd_ptr = win32.LPVOID()
        if not win32.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
        ) or not sd_ptr.value:
            return None, sddl
        return int(sd_ptr.value), sddl
    except Exception:
        return None, None


def _write_pid_file(pid_file: Path, pid: int) -> None:
    with suppress(OSError, ValueError):
        target = pid_file.absolute()
        reject_reparse_chain(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        reject_reparse_chain(target)
        try:
            info = target.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISREG(info.st_mode):
            return
        target.write_text(str(pid), encoding="ascii")


def _read_pid_file(pid_file: Path) -> int | None:
    with suppress(OSError, ValueError):
        target = pid_file.absolute()
        reject_reparse_chain(target)
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64:
            return None
        pid = int(target.read_text(encoding="ascii").strip())
        if pid > 0:
            return pid
    return None


def _remove_owned_pid_file(pid_file: Path, expected_pid: int) -> None:
    with suppress(OSError, ValueError):
        if _read_pid_file(pid_file) == expected_pid:
            target = pid_file.absolute()
            reject_reparse_chain(target)
            target.unlink(missing_ok=True)


def set_foreground_window(hwnd: int) -> bool:
    """Foreground a top-level Win32 window handle (no-op on non-Windows)."""
    if os.name != "nt" or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    win32 = _win32()
    return bool(win32.user32.SetForegroundWindow(hwnd))


class SingleInstanceGuard:
    """Context manager holding primary desktop lock and background wake listener."""

    def __init__(
        self,
        *,
        is_primary: bool,
        key: str = "",
        pid_file: Path | None = None,
        owner_pid: int | None = None,
        win32: SimpleNamespace | None = None,
        h_mutex: int | None = None,
        h_wake: int | None = None,
        h_stop: int | None = None,
    ) -> None:
        self.is_primary = bool(is_primary)
        self._key = key
        self._pid_file = pid_file
        self._owner_pid = owner_pid
        self._win32 = win32
        self._h_mutex = h_mutex
        self._h_wake = h_wake
        self._h_stop = h_stop
        self._lock = Lock()
        self._closed = False
        self._defer_event_close = False
        self._listener: Thread | None = None
        self._guard_token = id(self)

    def __enter__(self) -> SingleInstanceGuard:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start_listener(self, on_wake_callback: Callable[[], object]) -> None:
        if not self.is_primary or os.name != "nt" or not callable(on_wake_callback):
            return
        with self._lock:
            if self._closed or self._listener is not None:
                return
            if not self._win32 or not self._h_stop or not self._h_wake:
                return
            thread = Thread(
                target=self._listen_loop,
                args=(on_wake_callback,),
                name="claudevm-single-instance",
                daemon=True,
            )
            self._listener = thread
        thread.start()

    def _listen_loop(self, on_wake_callback: Callable[[], object]) -> None:
        win32 = self._win32
        if win32 is None:
            return
        try:
            with self._lock:
                h_stop = self._h_stop
                h_wake = self._h_wake
            if not h_stop or not h_wake:
                return
            handles = (win32.HANDLE * 2)(h_stop, h_wake)
            while True:
                if self._closed:
                    break
                rc = win32.kernel32.WaitForMultipleObjects(2, handles, False, INFINITE)
                if rc == WAIT_OBJECT_0:
                    break
                if rc == WAIT_OBJECT_0 + 1:
                    if self._closed:
                        break
                    with suppress(Exception):
                        on_wake_callback()
                else:
                    break
        finally:
            with self._lock:
                defer = self._defer_event_close
                h_wake = self._h_wake if defer else None
                h_stop = self._h_stop if defer else None
                if defer:
                    self._h_wake = None
                    self._h_stop = None
            if h_wake:
                win32.kernel32.CloseHandle(h_wake)
            if h_stop:
                win32.kernel32.CloseHandle(h_stop)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            win32 = self._win32
            h_mutex = self._h_mutex
            self._h_mutex = None
            h_stop = self._h_stop
            listener = self._listener

        if self._key:
            with _ACTIVE_LOCK:
                current = _ACTIVE_OWNERS.get(self._key)
                if current is not None and current[0] == self._guard_token:
                    _ACTIVE_OWNERS.pop(self._key, None)

        if win32 is None:
            return

        if h_stop:
            win32.kernel32.SetEvent(h_stop)

        if listener is not None and listener is not current_thread():
            listener.join(LISTENER_JOIN_TIMEOUT_SEC)

        if self._pid_file is not None and self._owner_pid is not None:
            _remove_owned_pid_file(self._pid_file, self._owner_pid)

        if h_mutex:
            win32.kernel32.ReleaseMutex(h_mutex)
            win32.kernel32.CloseHandle(h_mutex)

        with self._lock:
            still_running = listener is not None and listener.is_alive() and listener is not current_thread()
            if still_running:
                self._defer_event_close = True
                close_wake = None
                close_stop = None
            else:
                close_wake, self._h_wake = self._h_wake, None
                close_stop, self._h_stop = self._h_stop, None

        if close_wake:
            win32.kernel32.CloseHandle(close_wake)
        if close_stop:
            win32.kernel32.CloseHandle(close_stop)


def _signal_existing_primary(win32: SimpleNamespace, wake_name: str, pid_file: Path) -> None:
    owner_pid = _read_pid_file(pid_file)
    allowed = False
    if owner_pid is not None and 0 < owner_pid < ASFW_ANY:
        with suppress(Exception):
            allowed = bool(win32.user32.AllowSetForegroundWindow(owner_pid))
    if not allowed:
        with suppress(Exception):
            win32.user32.AllowSetForegroundWindow(ASFW_ANY)

    for attempt in range(WAKE_OPEN_RETRIES):
        h_event = win32.kernel32.OpenEventW(EVENT_MODIFY_STATE, False, wake_name)
        if h_event:
            try:
                win32.kernel32.SetEvent(h_event)
            finally:
                win32.kernel32.CloseHandle(h_event)
            return
        if attempt + 1 < WAKE_OPEN_RETRIES:
            sleep(WAKE_OPEN_DELAY_SEC)


def acquire_single_instance(storage_dir: Path) -> SingleInstanceGuard:
    """Acquire primary desktop instance lock or wake the running primary instance."""
    if os.name != "nt":
        return SingleInstanceGuard(is_primary=True)

    storage = Path(storage_dir)
    key = instance_key(storage)
    mutex_name, wake_name, pid_file = instance_names(storage)
    win32 = _win32()

    sd_addr, _ = _build_security_descriptor(win32)
    sa = None
    sa_ptr = None
    if sd_addr:
        sa = win32.SECURITY_ATTRIBUTES(
            nLength=ctypes.sizeof(win32.SECURITY_ATTRIBUTES),
            lpSecurityDescriptor=sd_addr,
            bInheritHandle=False,
        )
        sa_ptr = ctypes.byref(sa)

    try:
        h_mutex = win32.kernel32.CreateMutexW(sa_ptr, False, mutex_name)
        if not h_mutex and sa_ptr is not None:
            h_mutex = win32.kernel32.CreateMutexW(None, False, mutex_name)
        if not h_mutex:
            raise ctypes.WinError(ctypes.get_last_error())

        caller_tid = get_ident()
        with _ACTIVE_LOCK:
            active_owner = _ACTIVE_OWNERS.get(key)
            same_thread_reentry = active_owner is not None and active_owner[1] == caller_tid

        if same_thread_reentry:
            wait_rc = WAIT_TIMEOUT
        else:
            wait_rc = win32.kernel32.WaitForSingleObject(h_mutex, 0)

        if wait_rc in (WAIT_OBJECT_0, WAIT_ABANDONED):
            h_wake = win32.kernel32.CreateEventW(sa_ptr, False, False, wake_name)
            if not h_wake and sa_ptr is not None:
                h_wake = win32.kernel32.CreateEventW(None, False, False, wake_name)
            if not h_wake:
                err = ctypes.WinError(ctypes.get_last_error())
                win32.kernel32.ReleaseMutex(h_mutex)
                win32.kernel32.CloseHandle(h_mutex)
                raise err

            h_stop = win32.kernel32.CreateEventW(None, True, False, None)
            if not h_stop:
                err = ctypes.WinError(ctypes.get_last_error())
                win32.kernel32.CloseHandle(h_wake)
                win32.kernel32.ReleaseMutex(h_mutex)
                win32.kernel32.CloseHandle(h_mutex)
                raise err

            pid = os.getpid()
            _write_pid_file(pid_file, pid)
            guard = SingleInstanceGuard(
                is_primary=True,
                key=key,
                pid_file=pid_file,
                owner_pid=pid,
                win32=win32,
                h_mutex=int(h_mutex),
                h_wake=int(h_wake),
                h_stop=int(h_stop),
            )
            with _ACTIVE_LOCK:
                _ACTIVE_OWNERS[key] = (guard._guard_token, caller_tid)
            return guard

        if wait_rc == WAIT_TIMEOUT:
            win32.kernel32.CloseHandle(h_mutex)
            _signal_existing_primary(win32, wake_name, pid_file)
            return SingleInstanceGuard(is_primary=False, key=key)

        err = ctypes.WinError(ctypes.get_last_error())
        win32.kernel32.CloseHandle(h_mutex)
        raise err
    finally:
        if sd_addr:
            win32.kernel32.LocalFree(sd_addr)
