"""Windows single-instance desktop lock and wake-event signaling."""

from __future__ import annotations

import ctypes
import hashlib
import os
import secrets
import stat
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from threading import Lock, Thread, current_thread, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

from .common import BackendError, reject_reparse_chain, retry_sharing

SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
EVENT_MODIFY_STATE = 0x0002
SYNCHRONIZE = 0x00100000
ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183
ERROR_PRIVILEGE_NOT_HELD = 1314
FLASHW_ALL = 0x00000003
FLASHW_TIMERNOFG = 0x0000000C
FLASHW_DEFAULT_FLAGS = FLASHW_ALL | FLASHW_TIMERNOFG
FLASHW_DEFAULT_COUNT = 3
DEFAULT_ACQUIRE_TIMEOUT_SEC = 2.5
DEFAULT_ACK_TIMEOUT_MS = 250
CONTENTION_RETRY_DELAY_SEC = 0.05
CONFLICT_RETRY_DELAY_SEC = 0.03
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
    pid_file = storage.parent / f"instance.{key}.pid"
    return mutex_name, wake_name, pid_file


def ack_event_name(storage_dir: Path) -> str:
    """Return the wake acknowledgement event name for storage_dir."""
    return f"Local\\ClaudeVMStudio.Ack.{instance_key(storage_dir)}"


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

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", HANDLE),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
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

        kernel32.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
        kernel32.ProcessIdToSessionId.restype = wintypes.BOOL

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

        user32.FlashWindowEx.argtypes = (ctypes.POINTER(FLASHWINFO),)
        user32.FlashWindowEx.restype = wintypes.BOOL

        _WIN32_API = SimpleNamespace(
            HANDLE=HANDLE,
            LPVOID=LPVOID,
            LPCWSTR=LPCWSTR,
            DWORD=wintypes.DWORD,
            UINT=wintypes.UINT,
            BOOL=wintypes.BOOL,
            SECURITY_ATTRIBUTES=SECURITY_ATTRIBUTES,
            SID_AND_ATTRIBUTES=SID_AND_ATTRIBUTES,
            FLASHWINFO=FLASHWINFO,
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


def _sddl_to_sd(win32: SimpleNamespace, sddl: str) -> int | None:
    sd_ptr = win32.LPVOID()
    if not win32.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, SDDL_REVISION_1, ctypes.byref(sd_ptr), None
    ) or not sd_ptr.value:
        return None
    return int(sd_ptr.value)


def _build_security_descriptor(win32: SimpleNamespace) -> tuple[int | None, int | None]:
    """Construct (full_sd_addr, dacl_only_sd_addr) for the current user."""
    full_sd: int | None = None
    dacl_sd: int | None = None
    try:
        user_sid = _current_user_sid(win32)
        if not user_sid:
            return None, None
        dacl_only_sddl = f"D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;{user_sid})"
        full_sddl = f"{dacl_only_sddl}S:(ML;;NW;;;ME)"
        dacl_sd = _sddl_to_sd(win32, dacl_only_sddl)
        if dacl_sd is None:
            return None, None
        full_sd = _sddl_to_sd(win32, full_sddl)
        return full_sd, dacl_sd
    except Exception:
        if full_sd:
            win32.kernel32.LocalFree(full_sd)
        if dacl_sd:
            win32.kernel32.LocalFree(dacl_sd)
        return None, None


def _write_pid_file(pid_file: Path, pid: int) -> None:
    with suppress(OSError, ValueError):
        target = pid_file.absolute()
        parent = target.parent
        reject_reparse_chain(target)
        parent.mkdir(parents=True, exist_ok=True)
        reject_reparse_chain(parent)
        reject_reparse_chain(target)
        try:
            info = target.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISREG(info.st_mode):
            return

        temp_path = parent / f".{target.name}.{pid}.{secrets.token_hex(6)}.tmp"
        reject_reparse_chain(temp_path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temp_path, flags, 0o600)
        try:
            try:
                opened = os.fstat(fd)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink > 1
                    or (getattr(opened, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    return
                payload = str(pid).encode("ascii")
                written = 0
                while written < len(payload):
                    chunk = os.write(fd, payload[written:])
                    if chunk <= 0:
                        raise OSError("Short write to PID file.")
                    written += chunk
            finally:
                os.close(fd)
            reject_reparse_chain(parent)
            reject_reparse_chain(target)
            retry_sharing(os.replace, temp_path, target)
        finally:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _read_pid_file(pid_file: Path) -> int | None:
    with suppress(OSError, ValueError):
        target = pid_file.absolute()
        reject_reparse_chain(target.parent)
        reject_reparse_chain(target)
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_size > 64:
            return None
        if os.name == "nt":
            import _winapi
            import msvcrt

            handle = _winapi.CreateFile(
                str(target),
                _winapi.GENERIC_READ,
                0x7,
                0,
                _winapi.OPEN_EXISTING,
                0x00300000,
                0,
            )
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except OSError:
                _winapi.CloseHandle(handle)
                return None
        else:
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink > 1
                or opened.st_size > 64
                or (getattr(opened, "st_file_attributes", 0) or 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return None
            raw = stream.read(65)
        if len(raw) > 64:
            return None
        pid = int(raw.decode("ascii").strip())
        if pid > 0:
            return pid
    return None


def _remove_owned_pid_file(pid_file: Path, expected_pid: int) -> None:
    with suppress(OSError, ValueError):
        if _read_pid_file(pid_file) != expected_pid:
            return
        target = pid_file.absolute()
        reject_reparse_chain(target.parent)
        reject_reparse_chain(target)
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            return
        target.unlink(missing_ok=True)


def set_foreground_window(hwnd: int) -> bool:
    """Foreground a top-level Win32 window handle, flashing taskbar if denied."""
    if os.name != "nt" or isinstance(hwnd, bool) or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    win32 = _win32()
    ok = bool(win32.user32.SetForegroundWindow(hwnd))
    if not ok:
        with suppress(Exception):
            info = win32.FLASHWINFO(
                cbSize=ctypes.sizeof(win32.FLASHWINFO),
                hwnd=hwnd,
                dwFlags=FLASHW_DEFAULT_FLAGS,
                uCount=FLASHW_DEFAULT_COUNT,
                dwTimeout=0,
            )
            win32.user32.FlashWindowEx(ctypes.byref(info))
    return ok


def _close_handles(win32: SimpleNamespace | None, *handles: int | None) -> None:
    if win32 is None:
        return
    first_exc: BaseException | None = None
    for handle in handles:
        if handle:
            try:
                win32.kernel32.CloseHandle(handle)
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
    if first_exc is not None:
        raise first_exc


class SingleInstanceGuard:
    """Context manager holding primary desktop lock and background wake listener."""

    def __init__(
        self,
        *,
        is_primary: bool,
        key: str = "",
        pid_file: Path | None = None,
        owner_pid: int | None = None,
        owner_tid: int | None = None,
        win32: SimpleNamespace | None = None,
        h_mutex: int | None = None,
        h_wake: int | None = None,
        h_ack: int | None = None,
        h_stop: int | None = None,
    ) -> None:
        self.is_primary = bool(is_primary)
        self._key = key
        self._pid_file = pid_file
        self._owner_pid = owner_pid
        self._owner_tid = owner_tid
        self._win32 = win32
        self._h_mutex = h_mutex
        self._h_wake = h_wake
        self._h_ack = h_ack
        self._h_stop = h_stop
        self._lock = Lock()
        self._closed = False
        self._listener_active = False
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
            self._listener_active = True
        try:
            thread.start()
        except RuntimeError:
            close_wake = None
            close_ack = None
            close_stop = None
            win32 = self._win32
            with self._lock:
                self._listener = None
                self._listener_active = False
                if self._closed:
                    close_wake, self._h_wake = self._h_wake, None
                    close_ack, self._h_ack = self._h_ack, None
                    close_stop, self._h_stop = self._h_stop, None
            _close_handles(win32, close_wake, close_ack, close_stop)
            raise

    def _listen_loop(self, on_wake_callback: Callable[[], object]) -> None:
        win32 = self._win32
        try:
            if win32 is None:
                return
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
                    try:
                        accepted = on_wake_callback() is not False
                    except Exception:
                        accepted = False
                    if accepted:
                        with self._lock:
                            if self._h_ack and not self._closed:
                                win32.kernel32.SetEvent(self._h_ack)
                else:
                    break
        finally:
            close_wake = None
            close_ack = None
            close_stop = None
            with self._lock:
                self._listener_active = False
                if self._closed:
                    close_wake, self._h_wake = self._h_wake, None
                    close_ack, self._h_ack = self._h_ack, None
                    close_stop, self._h_stop = self._h_stop, None
            _close_handles(win32, close_wake, close_ack, close_stop)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            win32 = self._win32
            h_mutex, self._h_mutex = self._h_mutex, None
            if self._h_stop and win32 is not None:
                win32.kernel32.SetEvent(self._h_stop)
            listener = self._listener

        if self._key:
            with _ACTIVE_LOCK:
                current = _ACTIVE_OWNERS.get(self._key)
                if current is not None and current[0] == self._guard_token:
                    _ACTIVE_OWNERS.pop(self._key, None)

        if self._pid_file is not None and self._owner_pid is not None:
            _remove_owned_pid_file(self._pid_file, self._owner_pid)

        if win32 is None:
            return

        try:
            if h_mutex:
                try:
                    if self._owner_tid is not None and get_ident() == self._owner_tid:
                        win32.kernel32.ReleaseMutex(h_mutex)
                finally:
                    win32.kernel32.CloseHandle(h_mutex)
        finally:
            try:
                if listener is not None and listener is not current_thread():
                    with suppress(RuntimeError):
                        listener.join(LISTENER_JOIN_TIMEOUT_SEC)
            finally:
                with self._lock:
                    if not self._listener_active:
                        close_wake, self._h_wake = self._h_wake, None
                        close_ack, self._h_ack = self._h_ack, None
                        close_stop, self._h_stop = self._h_stop, None
                    else:
                        close_wake = None
                        close_ack = None
                        close_stop = None
                _close_handles(win32, close_wake, close_ack, close_stop)


def _signal_existing_primary(
    win32: SimpleNamespace,
    wake_name: str,
    ack_name: str,
    pid_file: Path,
    *,
    ack_timeout_ms: int = DEFAULT_ACK_TIMEOUT_MS,
) -> bool:
    h_wake = win32.kernel32.OpenEventW(EVENT_MODIFY_STATE, False, wake_name)
    if not h_wake:
        return False
    h_ack = None
    try:
        h_ack = win32.kernel32.OpenEventW(SYNCHRONIZE, False, ack_name)
        if not h_ack:
            return False
        owner_pid = _read_pid_file(pid_file)
        my_pid = os.getpid()
        if owner_pid is not None and 0 < owner_pid < 0xFFFFFFFF and owner_pid != my_pid:
            with suppress(Exception):
                dword_type = getattr(win32, "DWORD", ctypes.c_uint32)
                owner_session = dword_type(0)
                my_session = dword_type(0)
                if (
                    win32.kernel32.ProcessIdToSessionId(owner_pid, ctypes.byref(owner_session))
                    and win32.kernel32.ProcessIdToSessionId(my_pid, ctypes.byref(my_session))
                    and owner_session.value == my_session.value
                ):
                    win32.user32.AllowSetForegroundWindow(owner_pid)
        # Drain any stale unconsumed acknowledgement left by a previously timed-out caller.
        win32.kernel32.WaitForSingleObject(h_ack, 0)
        if not win32.kernel32.SetEvent(h_wake):
            return False
        return win32.kernel32.WaitForSingleObject(h_ack, max(0, int(ack_timeout_ms))) == WAIT_OBJECT_0
    finally:
        _close_handles(win32, h_wake, h_ack)


def acquire_single_instance(
    storage_dir: Path,
    *,
    timeout_sec: float = DEFAULT_ACQUIRE_TIMEOUT_SEC,
) -> SingleInstanceGuard:
    """Acquire primary desktop instance lock or wake the running primary instance."""
    if os.name != "nt":
        return SingleInstanceGuard(is_primary=True)

    storage = Path(storage_dir)
    key = instance_key(storage)
    mutex_name, wake_name, pid_file = instance_names(storage)
    ack_name = f"Local\\ClaudeVMStudio.Ack.{key}"
    win32 = _win32()

    full_sd_addr, dacl_only_sd_addr = _build_security_descriptor(win32)
    try:
        if not full_sd_addr and not dacl_only_sd_addr:
            raise BackendError(
                "SINGLE_INSTANCE_FAILED",
                "Could not initialize desktop instance security descriptor.",
            )

        full_sa = None
        full_sa_ptr = None
        if full_sd_addr:
            full_sa = win32.SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(win32.SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=full_sd_addr,
                bInheritHandle=False,
            )
            full_sa_ptr = ctypes.byref(full_sa)

        dacl_sa = None
        dacl_sa_ptr = None
        if dacl_only_sd_addr:
            dacl_sa = win32.SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(win32.SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=dacl_only_sd_addr,
                bInheritHandle=False,
            )
            dacl_sa_ptr = ctypes.byref(dacl_sa)

        use_dacl_only = full_sa_ptr is None
        caller_tid = get_ident()
        deadline = monotonic() + max(0.0, float(timeout_sec))

        while True:
            active_sa_ptr = dacl_sa_ptr if use_dacl_only else full_sa_ptr
            if active_sa_ptr is None:
                raise BackendError(
                    "SINGLE_INSTANCE_FAILED",
                    "Could not initialize desktop instance security attributes.",
                )

            ctypes.set_last_error(0)
            h_mutex = win32.kernel32.CreateMutexW(active_sa_ptr, False, mutex_name)
            if not h_mutex:
                err = ctypes.get_last_error()
                if not use_dacl_only and err == ERROR_PRIVILEGE_NOT_HELD and dacl_sa_ptr is not None:
                    use_dacl_only = True
                    active_sa_ptr = dacl_sa_ptr
                    ctypes.set_last_error(0)
                    h_mutex = win32.kernel32.CreateMutexW(active_sa_ptr, False, mutex_name)
                    if not h_mutex:
                        err = ctypes.get_last_error()
                if not h_mutex:
                    if err == ERROR_ACCESS_DENIED:
                        had_pid_before = _read_pid_file(pid_file)
                        ack_wait_ms = min(DEFAULT_ACK_TIMEOUT_MS, max(50, int((deadline - monotonic()) * 1000)))
                        if _signal_existing_primary(
                            win32, wake_name, ack_name, pid_file, ack_timeout_ms=ack_wait_ms
                        ):
                            pid_vanished = had_pid_before is not None and _read_pid_file(pid_file) != had_pid_before
                            if not pid_vanished:
                                ctypes.set_last_error(0)
                                h_recheck = win32.kernel32.CreateMutexW(active_sa_ptr, False, mutex_name)
                                if not h_recheck and ctypes.get_last_error() == ERROR_ACCESS_DENIED:
                                    return SingleInstanceGuard(is_primary=False, key=key)
                                if h_recheck:
                                    win32.kernel32.CloseHandle(h_recheck)
                                    continue
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise BackendError(
                                "SINGLE_INSTANCE_DENIED",
                                "Another desktop instance owns the lock with incompatible permissions.",
                            )
                        sleep(min(CONTENTION_RETRY_DELAY_SEC, remaining))
                        continue
                    raise BackendError(
                        "SINGLE_INSTANCE_FAILED",
                        f"Could not create desktop instance lock (WinError {err}).",
                    )

            with _ACTIVE_LOCK:
                active_owner = _ACTIVE_OWNERS.get(key)
                same_thread_reentry = active_owner is not None and active_owner[1] == caller_tid

            if same_thread_reentry:
                wait_rc = WAIT_TIMEOUT
            else:
                ctypes.set_last_error(0)
                wait_rc = win32.kernel32.WaitForSingleObject(h_mutex, 0)

            if wait_rc in (WAIT_OBJECT_0, WAIT_ABANDONED):
                named_events: list[int] = []
                conflict = False
                for ev_name, ev_label in ((wake_name, "wake"), (ack_name, "wake acknowledgement")):
                    active_sa_ptr = dacl_sa_ptr if use_dacl_only else full_sa_ptr
                    ctypes.set_last_error(0)
                    h_ev = win32.kernel32.CreateEventW(active_sa_ptr, False, False, ev_name)
                    last_err = ctypes.get_last_error()
                    if (
                        not h_ev
                        and not use_dacl_only
                        and last_err == ERROR_PRIVILEGE_NOT_HELD
                        and dacl_sa_ptr is not None
                    ):
                        use_dacl_only = True
                        active_sa_ptr = dacl_sa_ptr
                        ctypes.set_last_error(0)
                        h_ev = win32.kernel32.CreateEventW(active_sa_ptr, False, False, ev_name)
                        last_err = ctypes.get_last_error()

                    if not h_ev:
                        _close_handles(win32, *named_events)
                        win32.kernel32.ReleaseMutex(h_mutex)
                        win32.kernel32.CloseHandle(h_mutex)
                        raise BackendError(
                            "SINGLE_INSTANCE_FAILED",
                            f"Could not create desktop {ev_label} event (WinError {last_err}).",
                        )

                    named_events.append(int(h_ev))
                    if last_err == ERROR_ALREADY_EXISTS:
                        _close_handles(win32, *named_events)
                        win32.kernel32.ReleaseMutex(h_mutex)
                        win32.kernel32.CloseHandle(h_mutex)
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise BackendError(
                                "SINGLE_INSTANCE_CONFLICT",
                                f"Existing desktop {ev_label} event is still active.",
                            )
                        sleep(min(CONFLICT_RETRY_DELAY_SEC, remaining))
                        conflict = True
                        break
                if conflict:
                    continue
                h_wake, h_ack = named_events

                ctypes.set_last_error(0)
                h_stop = win32.kernel32.CreateEventW(None, True, False, None)
                if not h_stop:
                    stop_err = ctypes.get_last_error()
                    _close_handles(win32, h_wake, h_ack)
                    win32.kernel32.ReleaseMutex(h_mutex)
                    win32.kernel32.CloseHandle(h_mutex)
                    raise BackendError(
                        "SINGLE_INSTANCE_FAILED",
                        f"Could not create desktop stop event (WinError {stop_err}).",
                    )

                pid = os.getpid()
                _write_pid_file(pid_file, pid)
                guard = SingleInstanceGuard(
                    is_primary=True,
                    key=key,
                    pid_file=pid_file,
                    owner_pid=pid,
                    owner_tid=caller_tid,
                    win32=win32,
                    h_mutex=int(h_mutex),
                    h_wake=h_wake,
                    h_ack=h_ack,
                    h_stop=int(h_stop),
                )
                with _ACTIVE_LOCK:
                    _ACTIVE_OWNERS[key] = (guard._guard_token, caller_tid)
                return guard

            if wait_rc == WAIT_TIMEOUT:
                had_pid_before = _read_pid_file(pid_file)
                ack_wait_ms = min(DEFAULT_ACK_TIMEOUT_MS, max(50, int((deadline - monotonic()) * 1000)))
                signaled = _signal_existing_primary(
                    win32, wake_name, ack_name, pid_file, ack_timeout_ms=ack_wait_ms
                )
                if signaled:
                    if same_thread_reentry:
                        win32.kernel32.CloseHandle(h_mutex)
                        return SingleInstanceGuard(is_primary=False, key=key)
                    # Confirm primary has not closed (even across threads) or released the mutex right after Ack.
                    pid_vanished = had_pid_before is not None and _read_pid_file(pid_file) != had_pid_before
                    recheck_rc = win32.kernel32.WaitForSingleObject(h_mutex, 0)
                    if recheck_rc == WAIT_TIMEOUT and not pid_vanished:
                        win32.kernel32.CloseHandle(h_mutex)
                        return SingleInstanceGuard(is_primary=False, key=key)
                    if recheck_rc in (WAIT_OBJECT_0, WAIT_ABANDONED):
                        win32.kernel32.ReleaseMutex(h_mutex)
                win32.kernel32.CloseHandle(h_mutex)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise BackendError(
                        "SINGLE_INSTANCE_UNAVAILABLE",
                        "Existing desktop instance did not accept the wakeup signal in time.",
                    )
                sleep(min(CONTENTION_RETRY_DELAY_SEC, remaining))
                continue

            wait_err = ctypes.get_last_error()
            win32.kernel32.CloseHandle(h_mutex)
            raise BackendError(
                "SINGLE_INSTANCE_FAILED",
                f"Could not acquire desktop instance lock (WinError {wait_err}).",
            )
    finally:
        if full_sd_addr:
            win32.kernel32.LocalFree(full_sd_addr)
        if dacl_only_sd_addr and dacl_only_sd_addr != full_sd_addr:
            win32.kernel32.LocalFree(dacl_only_sd_addr)
