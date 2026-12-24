"""Antigravity stdio MCP server for claude-vm-bridge (Zero-CN Airlock + VMBus queue).

Pure Python 3.12 stdlib JSON-RPC 2.0 stdio server (protocolVersion 2024-11-05).
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import datetime as dt
import json
import locale
import math
import os
from pathlib import Path, PurePosixPath
import random
import re
import secrets
import stat
import socket
import subprocess
import sys
import time
from typing import Any

DEFAULT_BRIDGE_ROOT = Path(__file__).resolve().parent
__version__ = "2.2.0"
if __package__:
    from . import gate
    from . import config_loader
else:
    if str(DEFAULT_BRIDGE_ROOT) not in sys.path:
        sys.path.insert(0, str(DEFAULT_BRIDGE_ROOT))
    import gate
    import config_loader

EFFORT_LEVELS = config_loader.EFFORT_LEVELS
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MODEL_DESCRIPTION = (
    "Omit for the configured default. 'opus' selects the guest Claude Code CLI's latest Opus "
    "(e.g. claude-opus-5-6). Use lowercase Opus or Sonnet aliases or pin a version, e.g. "
    "'claude-opus-5-6', 'opus-5-6', 'claude-sonnet-4-6' or 'claude-opus-5-6[1m]'. "
    "Check resolved_model for the model actually used."
)
_RESOLVED_MODEL_RE = re.compile(r"[A-Za-z0-9._\-\[\]:/]{1,120}", re.ASCII)
_MODEL_USAGE_FIELDS = frozenset({
    "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
    "webSearchRequests", "costUSD", "contextWindow", "maxOutputTokens",
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
    "web_search_requests", "cost_usd",
})
_EFFORT_OMITTED = object()
EFFORT_UNSUPPORTED_RE = re.compile(
    r"(?:unknown|unsupported|invalid|unrecognized|unexpected|not supported)[^\r\n]{0,120}(?:--effort|(?:thinking\s+)?effort(?:\s+level)?)\b"
    r"|(?:--effort|(?:thinking\s+)?effort(?:\s+level)?)\b[^\r\n]{0,120}(?:unsupported|invalid|not supported|not available|not recognized)", re.I,
)
NON_RETRYABLE_STATES = frozenset({
    "rate_limited",
    "auth_required",
    "policy_blocked",
    "account_restricted",
})
ACCOUNT_RESTRICTED_RE = re.compile(
    r"(?:claude\.ai/restricted|"
    r"account[\s_-]*(?:has\s+been\s+)?(?:suspended|restricted|disabled|banned|terminated)|"
    r"organization[\s_-]*(?:has\s+been\s+)?disabled)",
    re.IGNORECASE,
)
POLICY_BLOCK_RE = re.compile(
    r"(?:usage[\s_-]*policy|acceptable[\s_-]*use[\s_-]*policy|"
    r"(?:content|safety)[\s_-]*policy[\s_-]*violation|\bpolicy[\s_-]*violation\b|"
    r"flagged[\s_-]*(?:for|as|under)[\s_-]*['\"]?cryptanalysis|"
    r"category['\":\s]+cryptanalysis|"
    r"blocked[\s_-]*(?:by|under)[\s_-]*(?:cryptanalysis|cyber[\s_-]*safeguard|usage[\s_-]*policy))",
    re.IGNORECASE,
)
SESSION_RESET_TOKENS = frozenset({"new", "none", "fresh", "reset"})
DAEMON_HEARTBEAT_MAX_AGE_SEC = 90.0
LOCK_MIN_STALE_AGE_SEC = 2.0
POLL_GRACE_SEC = 45.0
MAX_CONTEXT_FILES = 256
RATE_LIMIT_COOLDOWN_SEC = 1800.0
CALL_WINDOW_1H_SEC = 3600.0
CALL_WINDOW_5H_SEC = 18000.0
CALL_RETENTION_SEC = 604800
CALL_CLOCK_SKEW_SEC = 5
STAGED_SWEEP_INTERVAL_SEC = 3600
PRODUCED_JOB_ID = re.compile(r"job-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")


def _dict_field(data: Any, key: str) -> dict | None:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resolved_model(value: Any) -> str | None:
    return value if isinstance(value, str) and _RESOLVED_MODEL_RE.fullmatch(value) else None


def _model_usage(value: Any) -> dict:
    """Only expose numeric CLI metrics, never arbitrary nested result metadata."""
    usage = {}
    if isinstance(value, dict):
        for model, metrics in value.items():
            if not _resolved_model(model) or not isinstance(metrics, dict):
                continue
            usage[model] = {
                key: count for key, count in metrics.items()
                if key in _MODEL_USAGE_FIELDS and type(count) in (int, float) and count >= 0
                and (isinstance(count, int) or math.isfinite(count))
            }
    return usage


def _progress_text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _progress_count(value: Any) -> int:
    return max(0, value) if _is_strict_int(value) else 0


def _rich_progress(source: dict, partial: str = "", *, terminal: str | None = None) -> dict:
    """Project bounded, JSON-safe stream fields for both live and terminal inspection."""
    phase = source.get("phase")
    if terminal is not None:
        phase = terminal if terminal in ("completed", "cancelled") else "error"
    elif phase not in ("starting", "thinking", "streaming_text", "writing_file", "running_tool"):
        phase = "starting"

    preview = source.get("live_preview_text")
    kind = source.get("live_preview_kind")
    if terminal in ("policy_blocked", "account_restricted"):
        preview, kind = "", "text"
    elif not isinstance(preview, str):
        preview = partial if isinstance(partial, str) else ""
        if preview:
            kind = "text"
    if kind not in ("text", "tool_write", "thinking"):
        kind = "text" if preview or terminal else "thinking"

    files = []
    rows = source.get("workspace_files")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            path = _progress_text(row.get("path"), 1024)
            if not path:
                continue
            files.append({
                "path": path, "size_bytes": _progress_count(row.get("size_bytes")),
                "updated_at": _progress_text(row.get("updated_at"), 64),
            })
            if len(files) == 32:
                break
    events = []
    rows = source.get("recent_events")
    if isinstance(rows, list):
        for row in reversed(rows):
            if not isinstance(row, dict):
                continue
            event_kind = _progress_text(row.get("kind"), 32)
            if not event_kind:
                continue
            events.append({
                "at_ms": _progress_count(row.get("at_ms")), "kind": event_kind,
                "summary": re.sub(r"[\r\n]+", " ", _progress_text(row.get("summary"), 160)),
            })
            if len(events) == 12:
                break
        events.reverse()
    return {
        "phase": phase,
        "stream_frames_seen": _progress_count(source.get("stream_frames_seen")),
        "last_stream_at": _progress_text(source.get("last_stream_at"), 64),
        "thinking_blocks_seen": _progress_count(source.get("thinking_blocks_seen")),
        "active_tool": "" if terminal else _progress_text(source.get("active_tool"), 128),
        "active_tool_target": "" if terminal else _progress_text(source.get("active_tool_target"), 200),
        "tool_stream_bytes": 0 if terminal else _progress_count(source.get("tool_stream_bytes")),
        "cancel_requested": terminal == "cancelled" if terminal else source.get("cancel_requested") is True,
        "live_preview_kind": kind, "live_preview_text": preview[-4000:],
        "workspace_files": files, "recent_events": events,
    }


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _utc_iso() -> str:
    return _utc_now().isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso_utc(ts: Any) -> dt.datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # Truncate >6 fractional digits (e.g. .NET 7-digit ticks) for Python fromisoformat.
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        parsed = dt.datetime.fromisoformat(s)
        return parsed.replace(tzinfo=parsed.tzinfo or dt.timezone.utc).astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def _current_quota(quota: dict, now: dt.datetime) -> dict:
    """Expire passive readings on read, without changing the daemon or job record."""
    current = quota.copy()
    sampled_at = _parse_iso_utc(quota.get("sampled_at"))
    week_expired = False
    # Process the weekly window before Opus, which may have its own reset.
    for key in ("five_hour", "seven_day", "weekly", "seven_day_opus"):
        window = _dict_field(quota, key)
        if window is None:
            continue
        reset = _parse_iso_utc(window.get("resets_at"))
        sampled = _parse_iso_utc(window.get("sampled_at")) or sampled_at
        duration = dt.timedelta(hours=5) if key == "five_hour" else dt.timedelta(days=7)
        expired = (
            window.get("window_expired") is True
            or (reset is not None and now >= reset)
            or (sampled is not None and now - sampled > duration)
            or (key == "seven_day_opus" and week_expired and reset is None)
        )
        if not expired:
            continue
        if key in ("seven_day", "weekly"):
            week_expired = True
        cleared = {**window, "used_percent": None, "resets_at": None, "window_expired": True}
        if reset is not None:
            cleared["previous_resets_at"] = window["resets_at"]
        for field in ("used_percentage", "utilization", "opus_used_percent"):
            if field in cleared:
                cleared[field] = None
        current[key] = cleared
    return current


def _quota_views(status: Any) -> tuple[Any, dict | None]:
    """Keep embedded daemon readings and the selected MCP quota consistent."""
    if not isinstance(status, dict):
        return status, None
    now = _utc_now()
    view = status.copy()
    for key in ("official_quota", "official_usage"):
        quota = _dict_field(status, key)
        if quota is not None:
            view[key] = _current_quota(quota, now)
    legacy = _dict_field(view, "official_usage")
    synced = _dict_field(status, "quota")
    if synced and synced.get("source") == "official_sync":
        view["quota"] = _current_quota(synced, now)
        legacy = legacy or view["quota"]
    # An explicit null official_quota takes precedence over legacy readings.
    return view, _dict_field(view, "official_quota") if "official_quota" in view else legacy


def _extract_official_quota(status: Any) -> dict | None:
    return _quota_views(status)[1]


def _call_age(value: Any, now: float) -> float | None:
    try:
        if isinstance(value, str):
            parsed = _parse_iso_utc(value)
            value = parsed.timestamp() if parsed else None
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
        age = now - value
    except (OverflowError, OSError):
        return None
    # Treat a call up to five seconds ahead of this clock as occurring now.
    return max(0.0, age) if age >= -CALL_CLOCK_SKEW_SEC else None

def _blocked_host_prefixes() -> tuple[Path, ...]:
    raw_prefixes: list[str] = [r"C:\Windows", r"C:\ProgramData"]
    for env_key in ("SystemRoot", "WINDIR", "ProgramData"):
        val = os.environ.get(env_key)
        if val:
            raw_prefixes.append(val)
    if os.name != "nt":
        raw_prefixes.extend(["/etc", "/proc", "/sys", "/root"])
    result: list[Path] = []
    seen: set[str] = set()
    for p_str in raw_prefixes:
        try:
            p = Path(p_str).resolve()
        except OSError:
            p = Path(p_str)
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            result.append(p)
    return tuple(result)


def _path_is_under(path: Path, parent: Path) -> bool:
    p_norm = os.path.normcase(str(path))
    par_norm = os.path.normcase(str(parent)).rstrip("\\/")
    if p_norm == par_norm:
        return True
    return p_norm.startswith(par_norm + os.sep) or p_norm.startswith(par_norm + "/")


def _retry_sharing(operation, *values):
    for attempt in range(5):
        try:
            return operation(*values)
        except OSError as exc:
            if attempt == 4 or getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(0.02 + attempt * 0.01)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    payload = json.dumps(data, ensure_ascii=True, indent=2)
    owned = False
    try:
        with tmp.open("x", encoding="ascii") as stream:
            owned = True
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _retry_sharing(os.replace, tmp, path)
    finally:
        if owned:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _read_call_history(path: Path) -> dict:
    # Sharing failures must not turn existing rolling quota inputs into an empty history.
    try:
        history = json.loads(_retry_sharing(path.read_text, "utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    return history if isinstance(history, dict) else {}

def _read_json_safe(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _tcp_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_LOCAL_PROCESS_CREATION = time.time_ns() // 100


def _process_identity(pid: int) -> tuple[bool | None, int | None]:
    """Return liveness and creation ticks from one process handle, or unknown on denial."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, None
        except OSError:
            return None, None
        return True, _LOCAL_PROCESS_CREATION if pid == os.getpid() else None

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel.OpenProcess(0x101000, False, pid)
    if not handle:
        return (False if ctypes.get_last_error() == 87 else None), None
    try:
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, kernel_time, user_time))):
            return None, None
        wait = kernel.WaitForSingleObject(handle, 0)
        if wait != 258:  # WAIT_TIMEOUT means the process is still running.
            return (False if wait == 0 else None), None
        return True, (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


POWER_GUARD_TTL = 300


def _read_power_guard(state_dir: Path) -> dict:
    """Read Studio's lease. Retain the generation even after release or a crash."""
    path = state_dir / "power_guard.json"
    config_loader.reject_reparse_chain(path)
    try:
        info = _plain_stat(path)
    except FileNotFoundError:
        return {"generation": 0, "active": False}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise ValueError
    with path.open("rb") as stream:
        if _file_identity(os.fstat(stream.fileno())) != _file_identity(info):
            raise ValueError
        record = json.loads(stream.read(4097).decode("utf-8-sig"))
    if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
            or record["schema_version"] != 1 or type(record.get("active")) is not bool or type(record.get("generation")) is not int
            or not 0 <= record["generation"] < 2**63):
        raise ValueError
    if record["active"]:
        pid, expires = record.get("owner_pid"), record.get("expires_at")
        if (type(pid) is not int or not 0 < pid <= 2**31 - 1 or type(expires) is not int
                or not isinstance(record.get("owner_token"), str) or not record["owner_token"]):
            raise ValueError
        live, created = _process_identity(pid)
        ticks = record.get("process_creation_time_100ns")
        reused = created is not None and type(ticks) is int and created != ticks
        record["active"] = (live is not False and not reused
                            and time.time() < min(expires, info.st_mtime + POWER_GUARD_TTL))
    return record


def _lock_owner_liveness(record: Any) -> bool | None:
    if not isinstance(record, dict):
        return None
    pid = record.get("pid")
    if not _is_strict_int(pid) or not 0 < pid <= 2**31 - 1:
        return None
    live, creation = _process_identity(pid)
    recorded = record.get("process_creation_time_100ns")
    job_id = record.get("job_id")
    token = record.get("ownership_token")
    if (live is True and creation is not None and _is_strict_int(recorded) and recorded > 0
            and isinstance(job_id, str) and PRODUCED_JOB_ID.fullmatch(job_id)
            and isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token)):
        return creation == recorded
    return live


@contextmanager
def _lock_transition(state_dir: Path):
    """Serialize client lock creation and compare-before-delete across MCP processes."""
    path = state_dir / "client.transition.lock"
    if gate.has_reparse_in_hierarchy(state_dir):
        raise ValueError("Unsafe Bridge transition lock.")
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise ValueError("Unsafe Bridge transition lock.") from exc
    if existing is not None and (
        stat.S_ISLNK(existing.st_mode)
        or not stat.S_ISREG(existing.st_mode)
        or getattr(existing, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Unsafe Bridge transition lock.")
    if os.name == "nt":
        import _winapi
        import msvcrt

        handle = _winapi.CreateFile(
            str(path), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 3, 0, 4, 0x00300000, 0,
        )
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except OSError:
            _winapi.CloseHandle(handle)
            raise

        def acquire():
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)

        def acquire():
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Unsafe Bridge transition lock.")
        deadline = time.monotonic() + 2.0
        while True:
            try:
                acquire()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise OSError("Could not serialize the Bridge client lock.") from None
                time.sleep(0.025)
        yield
    finally:
        os.close(fd)


def _plain_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Reparse point in Bridge cleanup path.")
    return info


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_size


def _observe_descriptor(path: Path, max_bytes: int = 12 * 1024 * 1024):
    if gate.has_reparse_in_hierarchy(path.parent):
        raise ValueError("Unsafe Bridge descriptor directory.")
    info = _plain_stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        raise ValueError("Expected a bounded regular Bridge descriptor.")
    with path.open("rb") as stream:
        if _file_identity(os.fstat(stream.fileno())) != _file_identity(info):
            raise ValueError("Bridge descriptor changed during open.")
        data = stream.read(info.st_size + 1)
    if _file_identity(_plain_stat(path)) != _file_identity(info):
        raise ValueError("Bridge descriptor changed during read.")
    return _file_identity(info), data

def _unlink_observed_descriptor(path: Path, observation, max_bytes: int) -> bool:
    if _observe_descriptor(path, max_bytes) != observation:
        return False
    path.unlink()
    return True


def _schema(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


INLINE_FILE_SCHEMA = _schema(
    {
        "path": {"type": "string", "description": "Relative POSIX file path (ASCII only)."},
        "content": {"type": "string", "description": "Pure printable ASCII file content."},
    },
    "path",
    "content",
)

JOB_ID_SCHEMA = {"type": "string", "pattern": f"^{PRODUCED_JOB_ID.pattern}$"}
SUBMISSION_OPTIONS = {
    "timeout_sec": {
        "type": "integer", "default": 0, "maximum": 604800,
        "anyOf": [{"const": 0}, {"minimum": 30}],
        "description": "Guest runtime limit in seconds. Zero allows unlimited runtime.",
    },
    "wait_sec": {
        "type": "integer", "minimum": 0, "maximum": 3600, "default": 600,
        "description": "Wait this long for the result, then detach. Zero detaches immediately.",
    },
    "async_job": {"type": "boolean", "default": False, "description": "Detach immediately after submission."},
    "allow_high_quota": {"type": "boolean", "default": False,
                         "description": "Allow xhigh/max effort above the configured quota threshold."},
}

TOOL_DEFINITIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "claude_vm_status": (
        "Check the isolated guest VM bridge health, daemon heartbeat, optional gateway ports, "
        "queue counts, cooldown, and saved sessions.",
        _schema({}),
    ),
    "claude_ask": (
        "Ask Claude Code (read-only tools: Read, Grep, Glob) inside the isolated guest VM. "
        "All prompts, slugs, file paths, and file contents must pass the Zero-CN pure-ASCII airlock.",
        _schema(
            {
                "prompt": {"type": "string", "description": "Pure natural English ASCII prompt."},
                "project_slug": {
                    "type": "string",
                    "default": "default",
                    "description": "ASCII workspace slug (e.g. 'video-eval').",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "Optional host file paths to stage (must be clean ASCII).",
                },
                "inline_files": {
                    "type": "array",
                    "items": INLINE_FILE_SCHEMA,
                    "default": [],
                    "description": "Optional inline ASCII files [{path, content}] to stage.",
                },
                "model": {
                    "type": "string",
                    "pattern": config_loader.VALID_MODEL_PATTERN,
                    "description": MODEL_DESCRIPTION,
                },
                "effort": {
                    "type": "string",
                    "enum": list(EFFORT_LEVELS),
                    "description": "Thinking effort. Omit to inherit the Bridge default. Use auto for the native default.",
                },
                "resume_session_id": {
                    "type": "string",
                    "description": (
                        "Explicit session UUID, 'auto' to reuse last session for project_slug, "
                        "or 'new' (or 'none'/'fresh'/'reset') to start a fresh session."
                    ),
                },
                "max_turns": {"type": "integer", "minimum": 1, "maximum": 500, "default": 25},
                **SUBMISSION_OPTIONS,
            },
            "prompt",
        ),
    ),
    "claude_code": (
        "Run Claude Code with file editing tools inside the isolated guest VM. "
        "Changed/new files are returned in jobs/completed/<job_id>/outputs/. "
        "All prompts, slugs, file paths, and file contents must pass the Zero-CN pure-ASCII airlock.",
        _schema(
            {
                "prompt": {"type": "string", "description": "Pure natural English ASCII coding task."},
                "project_slug": {
                    "type": "string",
                    "default": "default",
                    "description": "ASCII workspace slug.",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "Optional host file paths (relative to target_root if given, else explicit).",
                },
                "inline_files": {
                    "type": "array",
                    "items": INLINE_FILE_SCHEMA,
                    "default": [],
                    "description": "Optional inline ASCII files [{path, content}] to stage.",
                },
                "target_root": {
                    "type": "string",
                    "description": "Optional host root directory for resolving relative paths in files.",
                },
                "allow_bash": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether to allow Bash tool inside Guest VM (default false).",
                },
                "model": {
                    "type": "string",
                    "pattern": config_loader.VALID_MODEL_PATTERN,
                    "description": MODEL_DESCRIPTION,
                },
                "effort": {
                    "type": "string",
                    "enum": list(EFFORT_LEVELS),
                    "description": "Thinking effort. Omit to inherit the Bridge default. Use auto for the native default.",
                },
                "resume_session_id": {
                    "type": "string",
                    "description": (
                        "Explicit session UUID, 'auto' to reuse last session for project_slug, "
                        "or 'new' (or 'none'/'fresh'/'reset') to start a fresh session."
                    ),
                },
                "max_turns": {"type": "integer", "minimum": 1, "maximum": 500, "default": 80},
                **SUBMISSION_OPTIONS,
            },
            "prompt",
        ),
    ),
    "claude_job_status": (
        "Read live progress or the terminal result of a guest job.",
        _schema({"job_id": JOB_ID_SCHEMA}, "job_id"),
    ),
    "claude_job_wait": (
        "Wait for a guest job, saving clean completions to the project's sessions.",
        _schema({
            "job_id": JOB_ID_SCHEMA, "project_slug": {"type": "string"},
            "wait_sec": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 600},
        }, "job_id"),
    ),
    "claude_job_cancel": (
        "Request cancellation of a guest job and collect any partial output.",
        _schema({
            "job_id": JOB_ID_SCHEMA,
            "wait_sec": {"type": "integer", "minimum": 0, "maximum": 120, "default": 30},
        }, "job_id"),
    ),
}


class ToolExecutionError(Exception):
    """Structured error returned as MCP isError=true."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        super().__init__(payload.get("message", "Tool execution failed"))


SETTLEMENT_LIMIT = 256


def _state_error():
    return ToolExecutionError({"error": "settlement_conflict", "retryable": False,
                               "message": "Check Bridge completion and settlement state before submitting."})


def _counter(value, *, positive=False) -> int:
    if type(value) is not int or not int(positive) <= value <= 2**63 - 1:
        raise _state_error()
    return value


def _strict_json(path: Path, *, allow_list=False):
    """Only a missing file is absent. Never replace damaged state with defaults."""
    try:
        config_loader.reject_reparse_chain(path)
        raw = json.loads(_retry_sharing(path.read_text, "utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise _state_error() from exc
    if not isinstance(raw, dict) and not (allow_list and isinstance(raw, list)):
        raise _state_error()
    return raw


def _valid_slug(slug):
    return isinstance(slug, str) and ".." not in slug and bool(gate.PROJECT_SLUG_RE.fullmatch(slug))


def _reset_metadata(envelope):
    seq = _counter(envelope.get("reset_seq", 0))
    generations = envelope.get("reset_generations", {})
    if ("reset_generations" in envelope) != ("reset_seq" in envelope):
        raise _state_error()
    if not isinstance(generations, dict) or any(
        (key != "*" and not _valid_slug(key)) or _counter(value) > seq
        for key, value in generations.items()
    ):
        raise _state_error()
    return seq, generations


def _completion_id(value):
    if not isinstance(value, str) or not PRODUCED_JOB_ID.fullmatch(value):
        raise _state_error()
    return value


def _read_completion_state(state_dir: Path):
    head = _strict_json(state_dir / "completion_seq.json")
    if head is None:
        return None
    if _counter(head.get("schema_version")) != 1 or "pending" not in head or "last_job_id" not in head:
        raise _state_error()
    seq = _counter(head.get("completion_seq"))
    job_id = head.get("last_job_id")
    if seq:
        _completion_id(job_id)
    elif job_id is not None:
        raise _state_error()
    pending = head.get("pending")
    if pending is not None:
        if not isinstance(pending, dict) or _counter(pending.get("completion_seq")) != seq + 1:
            raise _state_error()
        reserved = _completion_id(pending.get("job_id"))
        if reserved == job_id:
            raise _state_error()
        result = _strict_json(state_dir.parent / "jobs" / "completed" / reserved / "result.json")
        if result is not None:
            if (result.get("job_id") != reserved or _counter(result.get("completion_seq")) != seq + 1
                    or result.get("previous_job_id") != job_id or not result.get("state")):
                raise _state_error()
            return seq + 1, reserved
    return seq, job_id


def _published_head(state_dir, *, preflight=False):
    # Read the heartbeat first. A newer protected head may already have been
    # committed by the time we look, even if the daemon has not ticked yet.
    status = _strict_json(state_dir / "status.json") or {}
    heartbeat = status.get("last_completion_seq", status.get("completion_seq"))
    head = _read_completion_state(state_dir)
    if head is None:
        if heartbeat is not None or (state_dir / "settled_jobs.json").exists():
            raise _state_error()
    elif heartbeat is not None:
        if _counter(heartbeat) > head[0]:
            raise _state_error()
    elif preflight and status.get("daemon") == "running":
        raise _state_error()
    return head


def _breaker_boundary(cb):
    return max(_counter(cb.get(key, 0)) for key in ("completion_seq", "cleared_at_seq", "cleared_through_seq"))


def _cleared_breaker(seq, reason):
    return {"tripped": False, "reason": "", "until": None, "blocked_until": None,
            "completion_seq": seq, "cleared_through_seq": seq, "cleared_at_seq": seq,
            "cleared_at": _utc_iso(), "cleared_reason": reason}


def _normalize_terminal_state(result, effort=None):
    state = str(result.get("state") or "unknown")
    error = result.get("error")
    meta = _dict_field(result, "raw_cli_meta") or {}
    unsupported = False
    if state != "completed" or error:
        diagnostic = "\n".join(
            value[:16384] for value in (error, meta.get("stderr"), meta.get("diagnostic"))
            if isinstance(value, str)
        )
        if ACCOUNT_RESTRICTED_RE.search(diagnostic):
            state = "account_restricted"
        elif state != "account_restricted" and POLICY_BLOCK_RE.search(diagnostic):
            state = "policy_blocked"
        elif state == "error" and effort != "auto" and EFFORT_UNSUPPORTED_RE.search(diagnostic):
            unsupported = True
    return state, unsupported


class ClaudeVMBridgeServer:
    def __init__(
        self,
        bridge_root: Path | str | None = None,
        cooldown_range: tuple[float, float] | None = None,
        poll_interval: float = 1.0,
        schtasks_enabled: bool = True,
        tcp_timeout: float = 0.5,
        heartbeat_max_age_sec: float = DAEMON_HEARTBEAT_MAX_AGE_SEC,
        poll_grace_sec: float = POLL_GRACE_SEC,
        lock_min_stale_age_sec: float = LOCK_MIN_STALE_AGE_SEC,
        rate_limit_cooldown_sec: float = RATE_LIMIT_COOLDOWN_SEC,
        max_calls_1h: int | None = None,
        max_calls_5h: int | None = None,
        *,
        config_path: Path | str | None = None,
    ):
        lookup = bridge_root or DEFAULT_BRIDGE_ROOT
        self._config_path, _, _ = config_loader.config_location(config_path, bridge_root=lookup)
        self.config = config_loader.load_config(self._config_path, bridge_root=lookup)
        self._has_operator_config = self._config_path.is_file()
        self.root = Path(bridge_root or self.config["host"]["bridge_root"]).absolute()
        self.task_name = self.config["host"]["daemon_task_name"]
        task_path, task_leaf = config_loader.task_parts(self.task_name)
        self._task_path = task_path + task_leaf
        self.gateway = self.config["gateway"]
        if not isinstance(self.gateway["enabled"], bool):
            raise ValueError("gateway.enabled must be a boolean")
        policy = self.config["policy"]
        self.default_model = policy["default_model"]
        if not config_loader.is_valid_model(self.default_model):
            raise ValueError("Invalid policy.default_model. " + MODEL_DESCRIPTION)
        self.state_dir = self.root / "state"
        self.jobs_dir = self.root / "jobs"
        self.queued_dir = self.jobs_dir / "queued"
        self.running_dir = self.jobs_dir / "running"
        self.cancel_dir = self.jobs_dir / "cancel"
        self.staged_dir = self.jobs_dir / "staged"
        self.completed_dir = self.jobs_dir / "completed"
        self.cooldown_range = cooldown_range if cooldown_range is not None else (
            policy["cooldown_min_sec"], policy["cooldown_max_sec"]
        )
        self.poll_interval = poll_interval
        self.schtasks_enabled = schtasks_enabled
        self.tcp_timeout = tcp_timeout
        self.heartbeat_max_age_sec = heartbeat_max_age_sec
        self.poll_grace_sec = poll_grace_sec
        self.lock_min_stale_age_sec = lock_min_stale_age_sec
        self.rate_limit_cooldown_sec = rate_limit_cooldown_sec
        self.max_calls_1h = policy["budget_1h_max"] if max_calls_1h is None else max_calls_1h
        self.max_calls_5h = policy["budget_5h_max"] if max_calls_5h is None else max_calls_5h
        self._owner_token = secrets.token_hex(16)
        self._owned_lock = None
        self._owned_power_generation = None
        self._unreleased_lock: tuple[str, Any] | None = None
        self._next_staged_sweep = 0.0

    def _ensure_dirs(self) -> None:
        for d in (
            self.state_dir,
            self.queued_dir,
            self.running_dir,
            self.staged_dir,
            self.completed_dir,
            self.cancel_dir,
        ):
            if any(
                gate.is_reparse_or_symlink(path)
                for path in reversed((d, *d.parents)) if os.path.lexists(path)
            ):
                raise ToolExecutionError({"error": "unsafe_queue_path", "message": "Bridge directory is unsafe."})
            if d == self.cancel_dir:
                config_loader.reject_reparse_chain(self.cancel_dir)
            if not d.is_dir():
                try:
                    d.mkdir(parents=True, exist_ok=True)
                except PermissionError:
                    # Only the upgraded daemon can add cancel to a locked jobs tree.
                    if d != self.cancel_dir or not self.jobs_dir.is_dir():
                        raise

    def _count_json_files(self, folder: Path) -> int:
        if not folder.is_dir():
            return 0
        return sum(1 for p in folder.glob("*.json")
                   if not p.name.startswith(".") and not p.name.endswith(".progress.json"))

    def _count_completed(self) -> int:
        if not self.completed_dir.is_dir():
            return 0
        return sum(
            1
            for p in self.completed_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and (p / "result.json").is_file()
        )

    def _evaluate_daemon_status(self, status_json: Any) -> tuple[bool, bool, float | None]:
        """Return (daemon_healthy, daemon_stale, heartbeat_age_sec)."""
        if not isinstance(status_json, dict):
            return False, True, None
        updated_dt = _parse_iso_utc(status_json.get("heartbeat_at")) or _parse_iso_utc(status_json.get("updated_at"))
        if updated_dt is None:
            return False, True, None
        age = round(max(0.0, (_utc_now() - updated_dt).total_seconds()), 2)
        stale = age > self.heartbeat_max_age_sec
        running = status_json.get("daemon") == "running"
        healthy = bool(running and not stale)
        return healthy, stale, age

    def _get_call_budget_counts(self) -> tuple[int, int]:
        calls = _read_call_history(self.state_dir / "call_history.json").get("calls")
        now = time.time()
        c_1h = c_5h = 0
        for item in calls if isinstance(calls, list) else ():
            age = _call_age(item.get("ts"), now) if isinstance(item, dict) else None
            if age is not None and 0 <= age <= CALL_WINDOW_5H_SEC:
                c_5h += 1
                if age <= CALL_WINDOW_1H_SEC:
                    c_1h += 1
        return c_1h, c_5h

    def claude_vm_status(self) -> dict[str, Any]:
        self._reconcile_completions()
        status_json = _read_json_safe(self.state_dir / "status.json")
        daemon_healthy, daemon_stale, heartbeat_age_sec = self._evaluate_daemon_status(status_json)
        last_call = _read_json_safe(self.state_dir / "last_call.json")
        raw_sessions = _read_json_safe(self.state_dir / "sessions.json")
        if self._is_sessions_wrapper(raw_sessions) and isinstance(raw_sessions, dict):
            inner_sessions = raw_sessions.get("sessions")
            if isinstance(inner_sessions, dict):
                sessions: dict[str, Any] = inner_sessions
            elif isinstance(inner_sessions, list):
                sessions = {
                    row["slug"]: {k: v for k, v in row.items() if k != "slug"}
                    for row in inner_sessions
                    if isinstance(row, dict) and isinstance(row.get("slug"), str)
                }
            else:
                sessions = {}
        elif isinstance(raw_sessions, list):
            sessions = {
                row["slug"]: {k: v for k, v in row.items() if k != "slug"}
                for row in raw_sessions
                if isinstance(row, dict) and isinstance(row.get("slug"), str)
            }
        elif isinstance(raw_sessions, dict):
            sessions = raw_sessions
        else:
            sessions = {}
        circuit_breaker = _read_json_safe(self.state_dir / "circuit_breaker.json")
        try:
            self.state_dir.lstat()
            _, lock_bytes = _observe_descriptor(self.state_dir / "client.lock", 4096)
            if self._owned_lock is None and self._lock_belongs_to_this_instance(lock_bytes):
                lock_active = False
            else:
                lock_active = _lock_owner_liveness(json.loads(lock_bytes)) is not False
        except FileNotFoundError:
            lock_active = False
        except (OSError, ValueError, RecursionError):
            lock_active = True
        calls_1h, calls_5h = self._get_call_budget_counts()

        seconds_since_last: float | None = None
        if isinstance(last_call, dict) and isinstance(last_call.get("last_completed_at"), (int, float)):
            seconds_since_last = round(max(0.0, time.time() - float(last_call["last_completed_at"])), 2)

        gateway_enabled = self.gateway["enabled"]
        gateway_ports = {}
        if gateway_enabled:
            for probe in self.gateway["probe_ports"]:
                host, port = probe["host"], probe["port"]
                endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                gateway_ports[endpoint] = _tcp_listening(host, port, timeout=self.tcp_timeout)

        daemon_status, official_quota = _quota_views(status_json)
        active_progress = _dict_field(daemon_status, "active_job_progress")
        last_resolved = None
        if isinstance(daemon_status, dict):
            if "last_resolved_model" in daemon_status:
                last_resolved = _resolved_model(daemon_status["last_resolved_model"])
                daemon_status["last_resolved_model"] = last_resolved
            if active_progress and "resolved_model" in active_progress:
                active_progress = dict(active_progress, resolved_model=_resolved_model(active_progress["resolved_model"]))
                daemon_status["active_job_progress"] = active_progress
        return {
            "bridge_root": str(self.root),
            "checked_at": _utc_iso(),
            "gateway_enabled": gateway_enabled,
            "gateway_ports": gateway_ports,
            "tcp_ports": gateway_ports,
            "daemon_healthy": daemon_healthy,
            "daemon_stale": daemon_stale,
            "heartbeat_age_sec": heartbeat_age_sec,
            "daemon_status": daemon_status,
            "official_quota": official_quota,
            "default_model": self.default_model,
            "last_resolved_model": last_resolved,
            "active_job_progress": active_progress,
            "queues": {
                "queued": self._count_json_files(self.queued_dir),
                "running": self._count_json_files(self.running_dir),
                "completed": self._count_completed(),
            },
            "cooldown": {
                "min_sec": self.cooldown_range[0],
                "max_sec": self.cooldown_range[1],
                "seconds_since_last_call": seconds_since_last,
                "last_call": last_call,
            },
            "call_budget": {
                "calls_1h": calls_1h,
                "limit_1h": self.max_calls_1h,
                "calls_5h": calls_5h,
                "limit_5h": self.max_calls_5h,
            },
            "circuit_breaker": circuit_breaker if isinstance(circuit_breaker, dict) else {"tripped": False},
            "client_lock_active": lock_active,
            "sessions": sessions if isinstance(sessions, dict) else {},
        }

    def _validate_host_path(self, candidate: Path, original_entry: str, *, is_dir: bool = False) -> Path:
        """Validate a host path against reparse points, blocked OS/user locations, and sensitive names."""
        if gate.has_reparse_in_hierarchy(candidate):
            raise ToolExecutionError(
                {"error": "symlink_blocked", "message": f"Symlink/reparse point forbidden in path hierarchy: {original_entry}"}
            )

        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise ToolExecutionError({"error": "file_read_error", "message": f"Cannot resolve {original_entry}: {exc}"})

        # 1. Block sensitive OS system locations (C:\Windows, C:\ProgramData, etc.)
        for prefix in _blocked_host_prefixes():
            if _path_is_under(resolved, prefix):
                raise ToolExecutionError(
                    {
                        "error": "blocked_host_path",
                        "message": f"Access to blocked system location is forbidden: {original_entry}",
                    }
                )

        # 2. Block user home dotfiles / dotdirs (.secrets, .ssh, .aws, .gnupg, .kube, .claude, .gemini, etc.)
        try:
            home_resolved = Path.home().resolve()
            rel_home = resolved.relative_to(home_resolved)
            if rel_home.parts and rel_home.parts[0].startswith("."):
                raise ToolExecutionError(
                    {
                        "error": "blocked_host_path",
                        "message": f"Access to user dotfile/dotdir is forbidden: {original_entry}",
                    }
                )
        except ValueError:
            pass
        except OSError:
            pass

        # 3. Scan full host path components (before any parent-path stripping) for blocked dir names
        for path_to_check in (candidate, resolved):
            # Skip drive/root anchor (index 0 when anchored)
            parts = path_to_check.parts[1:] if path_to_check.anchor else path_to_check.parts
            dir_parts = parts if is_dir else parts[:-1]
            for part in dir_parts:
                if part.rstrip(" .").lower() in gate.BLOCKED_DIR_NAMES:
                    raise ToolExecutionError(
                        {
                            "error": "blocked_host_path",
                            "message": f"Host path contains blocked directory {part!r}: {original_entry}",
                        }
                    )

        # 4. Validate basename / suffixes for files
        if not is_dir:
            for name in (candidate.name, resolved.name):
                if name.endswith(" ") or name.endswith("."):
                    raise ToolExecutionError(
                        {
                            "error": "blocked_host_path",
                            "message": f"Host filename ending in space or dot is forbidden: {original_entry}",
                        }
                    )
                lower = name.lower()
                if (
                    lower == ".env"
                    or lower.startswith(".env.")
                    or lower in gate.BLOCKED_BASENAMES
                    or lower in gate.BLOCKED_EXTENSIONS
                    or lower in gate.BLOCKED_DIR_NAMES
                ):
                    raise ToolExecutionError(
                        {
                            "error": "blocked_host_path",
                            "message": f"Access to sensitive host file {name!r} is forbidden: {original_entry}",
                        }
                    )
                for suffix in PurePosixPath(lower).suffixes:
                    if suffix in gate.BLOCKED_EXTENSIONS:
                        raise ToolExecutionError(
                            {
                                "error": "blocked_host_path",
                                "message": f"Host file has blocked extension {suffix!r}: {original_entry}",
                            }
                        )

        return resolved

    def _collect_files(
        self,
        files: list[str] | None,
        inline_files: list[dict[str, Any]] | None,
        target_root: str | None = None,
        *,
        prompt: str = "",
        project_slug: str = "",
    ) -> dict[str, bytes]:
        collected: dict[str, bytes] = {}
        file_list = files or []
        inline_list = inline_files or []

        if not isinstance(file_list, list) or not all(isinstance(x, str) for x in file_list):
            raise ToolExecutionError({"error": "invalid_argument", "message": "files must be a list of strings"})
        if not isinstance(inline_list, list):
            raise ToolExecutionError(
                {"error": "invalid_argument", "message": "inline_files must be a list of {path, content} objects"}
            )
        for item in inline_list:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str):
                raise ToolExecutionError(
                    {"error": "invalid_argument", "message": "Each inline_files item must be {path: str, content: str}"}
                )

        total_file_count = len(file_list) + len(inline_list)
        if total_file_count > MAX_CONTEXT_FILES:
            raise ToolExecutionError(
                {
                    "error": "airlock_rejected",
                    "message": f"Too many context files ({total_file_count} > {MAX_CONTEXT_FILES} max)",
                    "violation_count": 1,
                    "violations": [
                        f"file_count: {total_file_count} files exceeds limit ({MAX_CONTEXT_FILES} max)"
                    ],
                }
            )

        prompt_bytes = len(prompt.encode("utf-8", errors="replace")) if isinstance(prompt, str) else 0
        remaining_bytes = gate.MAX_PAYLOAD_BYTES - prompt_bytes
        if remaining_bytes < 0 and (file_list or inline_list):
            raise ToolExecutionError(
                {
                    "error": "airlock_rejected",
                    "message": f"Total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)",
                    "violation_count": 1,
                    "violations": [
                        f"payload_size: total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                    ],
                }
            )

        root_path: Path | None = None
        root_resolved: Path | None = None
        if target_root is not None:
            if not isinstance(target_root, str) or not target_root.strip():
                raise ToolExecutionError({"error": "invalid_argument", "message": "target_root must be a non-empty string"})
            root_path = Path(target_root)
            if not root_path.is_dir():
                raise ToolExecutionError(
                    {"error": "invalid_target_root", "message": f"target_root does not exist or is not a directory: {target_root}"}
                )
            root_resolved = self._validate_host_path(root_path, target_root, is_dir=True)

        for entry in file_list:
            if root_path is not None and root_resolved is not None:
                p = Path(entry)
                candidate = p if p.is_absolute() else (root_path / p)
                if not candidate.is_file():
                    raise ToolExecutionError({"error": "file_not_found", "message": f"Host file not found: {entry}"})
                resolved = self._validate_host_path(candidate, entry, is_dir=False)
                try:
                    rel = resolved.relative_to(root_resolved)
                except ValueError:
                    raise ToolExecutionError(
                        {"error": "path_escape", "message": f"File escapes target_root: {entry}"}
                    )
                rel_key = rel.as_posix()
            else:
                candidate = Path(entry)
                if not candidate.is_file():
                    raise ToolExecutionError({"error": "file_not_found", "message": f"Host file not found: {entry}"})
                resolved = self._validate_host_path(candidate, entry, is_dir=False)
                rel_key = resolved.name

            if rel_key in collected:
                raise ToolExecutionError(
                    {
                        "error": "duplicate_file_path",
                        "message": f"Duplicate staged relative path {rel_key!r}; pass target_root or inline_files with distinct paths",
                    }
                )

            if remaining_bytes < 0:
                raise ToolExecutionError(
                    {
                        "error": "airlock_rejected",
                        "message": f"Total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)",
                        "violation_count": 1,
                        "violations": [
                            f"payload_size: total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                        ],
                    }
                )

            try:
                size = resolved.stat().st_size
            except OSError as exc:
                raise ToolExecutionError({"error": "file_read_error", "message": f"Cannot stat {entry}: {exc}"})
            if size > remaining_bytes:
                msg = (
                    f"File {rel_key!r} ({size} bytes) exceeds 4 MiB payload limit"
                    if size > gate.MAX_PAYLOAD_BYTES
                    else f"Total payload with {rel_key!r} ({size} bytes) exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                )
                violation = (
                    f"file({rel_key}): {size} bytes exceeds 4 MiB limit"
                    if size > gate.MAX_PAYLOAD_BYTES
                    else f"payload_size: total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                )
                raise ToolExecutionError(
                    {
                        "error": "airlock_rejected",
                        "message": msg,
                        "violation_count": 1,
                        "violations": [violation],
                    }
                )
            try:
                with resolved.open("rb") as stream:
                    chunk = stream.read(remaining_bytes + 1)
            except OSError as exc:
                raise ToolExecutionError({"error": "file_read_error", "message": f"Cannot read {entry}: {exc}"})
            if len(chunk) > remaining_bytes:
                raise ToolExecutionError(
                    {
                        "error": "airlock_rejected",
                        "message": f"Total payload with {rel_key!r} exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)",
                        "violation_count": 1,
                        "violations": [
                            f"payload_size: total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                        ],
                    }
                )
            remaining_bytes -= len(chunk)
            collected[rel_key] = chunk

        for item in inline_list:
            rel_key = item["path"]
            if rel_key in collected:
                raise ToolExecutionError(
                    {"error": "duplicate_file_path", "message": f"Duplicate staged relative path {rel_key!r}"}
                )
            raw_inline = item["content"].encode("utf-8", errors="surrogatepass")
            if len(raw_inline) > remaining_bytes:
                raise ToolExecutionError(
                    {
                        "error": "airlock_rejected",
                        "message": f"Total payload with inline file {rel_key!r} exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)",
                        "violation_count": 1,
                        "violations": [
                            f"payload_size: total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                        ],
                    }
                )
            remaining_bytes -= len(raw_inline)
            collected[rel_key] = raw_inline

        if (file_list or inline_list) and isinstance(project_slug, str) and (
            remaining_bytes - len(project_slug.encode("utf-8", errors="replace")) < 0
        ):
            raise ToolExecutionError(
                {
                    "error": "airlock_rejected",
                    "message": f"Total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)",
                    "violation_count": 1,
                    "violations": [
                        f"payload_size: total payload exceeds 4 MiB limit ({gate.MAX_PAYLOAD_BYTES} bytes)"
                    ],
                }
            )

        return collected

    def _check_power_guard(self, expected_generation: int | None = None) -> int:
        try:
            guard = _read_power_guard(self.state_dir)
            if not guard["active"] and expected_generation in (None, guard["generation"]):
                return guard["generation"]
        except (OSError, ValueError, RecursionError):
            pass
        raise ToolExecutionError({"error": "vm_job_in_progress",
                                  "message": "Bridge power maintenance in progress. Retry later."})

    def _check_active_vm_jobs(self) -> None:
        self._check_power_guard()
        if os.path.lexists(self.root / ".bridge-installing"):
            raise ToolExecutionError({"error": "bridge_installing", "message": "Bridge submission is paused for installation."})
        queued_cnt = self._count_json_files(self.queued_dir)
        running_cnt = self._count_json_files(self.running_dir)
        if not queued_cnt and not running_cnt:
            status = _read_json_safe(self.state_dir / "status.json")
            active_id = status.get("active_job_id") if isinstance(status, dict) else None
            if (isinstance(active_id, str) and PRODUCED_JOB_ID.fullmatch(active_id)
                    and not (self.completed_dir / active_id / "result.json").is_file()
                    and self._evaluate_daemon_status(status)[0]):
                running_cnt = 1
        if queued_cnt > 0 or running_cnt > 0:
            raise ToolExecutionError(
                {
                    "error": "vm_job_in_progress",
                    "message": (
                        f"Cannot start new job while VM queue is non-empty "
                        f"(queued={queued_cnt}, running={running_cnt}). Wait for active job to finish."
                    ),
                    "queued": queued_cnt,
                    "running": running_cnt,
                }
            )

    def _lock_belongs_to_this_instance(self, data: bytes) -> bool:
        try:
            record = json.loads(data)
        except (ValueError, RecursionError):
            return False
        if not isinstance(record, dict):
            return False
        return record.get("pid") == os.getpid() and record.get("owner_token") == self._owner_token

    def _clear_unreleased_lock_locked(self, lock_path: Path) -> bool:
        """Under _lock_transition, reap any leftover lock owned by this instance whose unlink previously failed."""
        unreleased = self._unreleased_lock
        try:
            current = _observe_descriptor(lock_path, 4096)
        except FileNotFoundError:
            self._unreleased_lock = None
            return True
        except (OSError, ValueError):
            return False

        expected = unreleased[1] if unreleased is not None else None
        matches_unreleased = False
        if isinstance(expected, tuple) and current == expected:
            matches_unreleased = True
        elif isinstance(expected, (bytes, bytearray)) and current[1] == bytes(expected):
            matches_unreleased = True
        elif self._lock_belongs_to_this_instance(current[1]):
            matches_unreleased = True

        if not matches_unreleased:
            self._unreleased_lock = None
            return False
        try:
            removed = _retry_sharing(_unlink_observed_descriptor, lock_path, current, 4096)
        except FileNotFoundError:
            self._unreleased_lock = None
            return True
        except (OSError, ValueError):
            return False
        if removed:
            self._unreleased_lock = None
        return bool(removed)

    def _acquire_lock(self, job_id: str) -> Path:
        if not PRODUCED_JOB_ID.fullmatch(job_id):
            raise ValueError("Expected a producer job ID.")
        self._ensure_dirs()
        self._check_active_vm_jobs()
        lock_path = self.state_dir / "client.lock"
        pid = os.getpid()
        live, creation = _process_identity(pid)
        if live is not True or creation is None:
            raise OSError("Could not identify the Bridge client process.")
        payload = json.dumps({
            "pid": pid,
            "process_creation_time_100ns": creation,
            "ownership_token": secrets.token_hex(16),
            "owner_token": self._owner_token,
            "job_id": job_id,
            "acquired_at": _utc_iso(),
        }).encode("ascii")

        with _lock_transition(self.state_dir):
            power_generation = self._check_power_guard()
            if self._unreleased_lock is not None:
                self._clear_unreleased_lock_locked(lock_path)
            for attempt in range(2):
                try:
                    with lock_path.open("xb") as stream:
                        stream.write(payload)
                except FileExistsError:
                    if attempt == 0 and self._reap_stale_lock(lock_path):
                        continue
                    raise ToolExecutionError({
                        "error": "single_flight_locked",
                        "message": "Another claude-vm job owns state/client.lock. Wait for it to finish.",
                    }) from None
                try:
                    observation = _observe_descriptor(lock_path, 4096)
                except FileNotFoundError:
                    raise OSError("The newly created Bridge client lock disappeared.") from None
                except (OSError, ValueError):
                    unlinked = False
                    try:
                        # Best-effort immediate cleanup ONLY if we can verify our exact payload or owner_token.
                        info = _plain_stat(lock_path)
                        if stat.S_ISREG(info.st_mode) and info.st_size <= 4096:
                            raw = lock_path.read_bytes()
                            if raw == payload or self._lock_belongs_to_this_instance(raw):
                                lock_path.unlink()
                                unlinked = True
                    except FileNotFoundError:
                        unlinked = True
                    except (OSError, ValueError):
                        pass
                    if not unlinked:
                        self._unreleased_lock = (job_id, payload)
                    raise
                if observation[1] != payload:
                    raise OSError("The newly created Bridge client lock changed.")
                self._owned_lock = job_id, observation
                self._owned_power_generation = power_generation
                break

        try:
            self._check_active_vm_jobs()
        except (OSError, ToolExecutionError):
            self._release_lock(lock_path, job_id)
            raise
        return lock_path

    def _reap_stale_lock(self, lock_path: Path) -> bool:
        if self._unreleased_lock is not None and self._clear_unreleased_lock_locked(lock_path):
            return True
        try:
            observation = _observe_descriptor(lock_path, 4096)
            identity, data = observation
            if not data:
                # A legacy client can briefly expose an empty lock while writing it.
                stale = time.time() - identity[3] / 1e9 >= self.lock_min_stale_age_sec
            elif self._owned_lock is None and self._lock_belongs_to_this_instance(data):
                stale = True
            else:
                stale = _lock_owner_liveness(json.loads(data)) is False
            if stale:
                removed = _retry_sharing(_unlink_observed_descriptor, lock_path, observation, 4096)
                if removed and self._unreleased_lock is not None:
                    self._unreleased_lock = None
                return removed
        except FileNotFoundError:
            self._unreleased_lock = None
            return True
        except (OSError, ValueError, RecursionError):
            pass
        return False

    def _owns_lock(self, lock_path: Path, job_id: str) -> bool:
        owned = self._owned_lock
        try:
            return bool(owned and owned[0] == job_id and _observe_descriptor(lock_path, 4096) == owned[1])
        except (OSError, ValueError):
            return False

    def _release_lock(self, lock_path: Path | None, job_id: str) -> None:
        if lock_path is None:
            return
        owned = self._owned_lock if (self._owned_lock and self._owned_lock[0] == job_id) else None
        unlinked = False
        try:
            with _lock_transition(self.state_dir):
                if owned is not None:
                    removed = _retry_sharing(_unlink_observed_descriptor, lock_path, owned[1], 4096)
                    unlinked = bool(removed)
        except FileNotFoundError:
            unlinked = True
        except (OSError, ValueError):
            pass
        finally:
            if owned is not None:
                if not unlinked:
                    try:
                        if _observe_descriptor(lock_path, 4096) == owned[1]:
                            self._unreleased_lock = owned
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError):
                        self._unreleased_lock = owned
                self._owned_lock = None

    def _job_is_inactive(self, job_id: str) -> bool:
        # Claim is an atomic queue-to-running move. Check the source first.
        for directory in (self.queued_dir, self.running_dir):
            if gate.has_reparse_in_hierarchy(directory):
                return False
            try:
                (directory / f"{job_id}.json").lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    def _withdraw_queued_job(self, lock_path: Path, job_id: str, record: dict) -> None:
        path = self.queued_dir / f"{job_id}.json"
        try:
            observation = _observe_descriptor(path)
            if json.loads(observation[1]) == record and self._owns_lock(lock_path, job_id):
                if _observe_descriptor(path) == observation:
                    path.unlink()
        except (OSError, ValueError, RecursionError):
            # A successful claim or uncertain observation leaves the descriptor with the daemon.
            pass

    def _remove_staging(self, job_id: str) -> None:
        if not PRODUCED_JOB_ID.fullmatch(job_id) or not self._job_is_inactive(job_id):
            return
        path = self.staged_dir / job_id
        if gate.has_reparse_in_hierarchy(path) or not stat.S_ISDIR(_plain_stat(path).st_mode):
            return
        # Inspect the whole tree before deletion and never enumerate a reparse entry.
        entries = [path]
        for entry in entries:
            if gate.has_reparse_in_hierarchy(entry):
                return
            mode = _plain_stat(entry).st_mode
            if stat.S_ISDIR(mode):
                entries.extend(entry.iterdir())
            elif not stat.S_ISREG(mode):
                return
        if not self._job_is_inactive(job_id):
            return
        for entry in reversed(entries):
            if gate.has_reparse_in_hierarchy(entry):
                return
            mode = _plain_stat(entry).st_mode
            if stat.S_ISDIR(mode):
                entry.rmdir()
            elif stat.S_ISREG(mode):
                entry.unlink()

    def _sweep_staging(self, active_job_id: str) -> None:
        now = time.monotonic()
        if now < self._next_staged_sweep:
            return
        self._next_staged_sweep = now + STAGED_SWEEP_INTERVAL_SEC
        cutoff = time.time() - self.config["retention"]["stale_staged_age_hours"] * 3600
        try:
            if gate.has_reparse_in_hierarchy(self.staged_dir):
                return
            for path in self.staged_dir.iterdir():
                if path.name == active_job_id or not PRODUCED_JOB_ID.fullmatch(path.name):
                    continue
                try:
                    if _plain_stat(path).st_mtime <= cutoff:
                        self._remove_staging(path.name)
                except (OSError, ValueError):
                    continue
        except OSError:
            pass

    @staticmethod
    def _extract_breaker_tripped_ts(cb: dict[str, Any]) -> float | None:
        raw_ts = cb.get("tripped_ts")
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and math.isfinite(float(raw_ts)):
            return float(raw_ts)
        parsed = _parse_iso_utc(cb.get("tripped_at"))
        return parsed.timestamp() if parsed is not None else None

    @staticmethod
    def _extract_status_ts(status_json: Any) -> float | None:
        if not isinstance(status_json, dict):
            return None
        parsed = _parse_iso_utc(status_json.get("heartbeat_at")) or _parse_iso_utc(status_json.get("updated_at"))
        return parsed.timestamp() if parsed is not None else None

    @staticmethod
    def _status_strictly_newer_than_breaker(status_ts: float | None, tripped_ts: float | None) -> bool:
        if status_ts is None or tripped_ts is None:
            return False
        # ISO timestamps truncate to microsecond resolution (1e-6s), whereas time.time() float64
        # can have sub-microsecond bits; compare with microsecond quantization so equal microsecond
        # timestamps never falsely appear newer due to float rounding.
        return round(status_ts * 1_000_000) > round(tripped_ts * 1_000_000)

    @staticmethod
    def _extract_breaker_blocked_until(cb: dict[str, Any]) -> float | None:
        raw_until = cb.get("blocked_until")
        if isinstance(raw_until, (int, float)) and not isinstance(raw_until, bool) and math.isfinite(float(raw_until)):
            return float(raw_until)
        parsed = _parse_iso_utc(cb.get("until"))
        return parsed.timestamp() if parsed is not None else None

    def _check_circuit_breaker(self) -> None:
        with _lock_transition(self.state_dir):
            self._check_circuit_breaker_locked()

    def _check_circuit_breaker_locked(self):
        cb_path = self.state_dir / "circuit_breaker.json"
        cb = _strict_json(cb_path)
        if cb is not None:
            _breaker_boundary(cb)
        if not cb or not cb.get("tripped"):
            return

        reason = str(cb.get("reason") or "unknown")
        if reason == "auth_required":
            status_json = _read_json_safe(self.state_dir / "status.json")
            daemon_healthy, _, _ = self._evaluate_daemon_status(status_json)
            status_ts = self._extract_status_ts(status_json)
            tripped_ts = self._extract_breaker_tripped_ts(cb)
            if (
                daemon_healthy
                and isinstance(status_json, dict)
                and status_json.get("guest_claude_logged_in") is True
                and self._status_strictly_newer_than_breaker(status_ts, tripped_ts)
            ):
                _atomic_write_json(cb_path, _cleared_breaker(_breaker_boundary(cb), "status_confirmed_logged_in"))
                return
            raise ToolExecutionError(
                {
                    "error": "circuit_breaker_open",
                    "reason": "auth_required",
                    "retryable": False,
                    "message": (
                        "Circuit breaker is open due to auth_required. Log into Claude Code inside the isolated guest VM "
                        "and wait for status.json to confirm guest_claude_logged_in=true with a healthy daemon."
                    ),
                }
            )

        if reason == "rate_limited":
            blocked_until = self._extract_breaker_blocked_until(cb)
            if blocked_until is None:
                raise ToolExecutionError(
                    {
                        "error": "circuit_breaker_open",
                        "reason": "rate_limited",
                        "retryable": False,
                        "message": (
                            "Circuit breaker is open due to rate_limited (expiry timestamp missing or invalid). "
                            "Use Studio to reset the breaker after review."
                        ),
                    }
                )
            now = time.time()
            if now < blocked_until:
                remaining = round(blocked_until - now, 1)
                raise ToolExecutionError(
                    {
                        "error": "circuit_breaker_open",
                        "reason": "rate_limited",
                        "retryable": False,
                        "remaining_sec": remaining,
                        "message": (
                            f"Circuit breaker is open due to rate_limited. "
                            f"Wait {remaining}s before calling again."
                        ),
                    }
                )
            _atomic_write_json(cb_path, _cleared_breaker(_breaker_boundary(cb), "cooldown_expired"))
            return

        raise ToolExecutionError(
            {
                "error": "circuit_breaker_open",
                "reason": reason,
                "retryable": False,
                "message": f"Circuit breaker is open (reason={reason}). Use Studio to reset the breaker after review.",
            }
        )

    def _trip_circuit_breaker(self, reason: str, job_id: str, *, seq=None, finished=None) -> None:
        path = self.state_dir / "circuit_breaker.json"
        cb = _strict_json(path) or {}
        boundary = _breaker_boundary(cb)
        if seq is not None and (seq <= boundary or (
                cb.get("tripped") and cb.get("reason") in ("policy_blocked", "account_restricted"))):
            return
        when = finished or _utc_now()
        blocked = None
        if reason == "rate_limited":
            blocked = when + dt.timedelta(seconds=self.rate_limit_cooldown_sec)
            if blocked.timestamp() <= time.time():
                return
        cleared = max(cb.get("cleared_through_seq", 0), cb.get("cleared_at_seq", 0))
        _atomic_write_json(path, {
            "tripped": True, "reason": reason, "job_id": job_id,
            "completion_seq": seq if seq is not None else boundary,
            "cleared_through_seq": cleared, "cleared_at_seq": cleared,
            "tripped_at": when.isoformat().replace("+00:00", "Z"), "tripped_ts": when.timestamp(),
            "blocked_until": blocked.timestamp() if blocked else None,
            "until": blocked.isoformat().replace("+00:00", "Z") if blocked else None,
        })

    def _check_call_budget(self) -> None:
        calls_1h, calls_5h = self._get_call_budget_counts()
        if calls_1h >= self.max_calls_1h:
            raise ToolExecutionError(
                {
                    "error": "call_budget_exceeded",
                    "window": "1h",
                    "count": calls_1h,
                    "limit": self.max_calls_1h,
                    "retryable": False,
                    "message": (
                        f"Rolling 60-minute call budget reached ({calls_1h}/{self.max_calls_1h}). "
                        "Wait before sending another Claude Pro request."
                    ),
                }
            )
        if calls_5h >= self.max_calls_5h:
            raise ToolExecutionError(
                {
                    "error": "call_budget_exceeded",
                    "window": "5h",
                    "count": calls_5h,
                    "limit": self.max_calls_5h,
                    "retryable": False,
                    "message": (
                        f"Rolling 5-hour call budget reached ({calls_5h}/{self.max_calls_5h}). "
                        "Wait for the Pro quota window to roll over."
                    ),
                }
            )

    def _record_call_history(self, job_id: str, mode: str) -> None:
        now = time.time()
        path = self.state_dir / "call_history.json"
        history = _read_call_history(path)
        calls = history.get("calls")
        retained = []
        earliest = now
        for item in calls if isinstance(calls, list) else ():
            age = _call_age(item.get("ts"), now) if isinstance(item, dict) else None
            if age is not None and age <= CALL_RETENTION_SEC:
                retained.append(item)
                earliest = min(earliest, now - age)
        coverage = _parse_iso_utc(history.get("history_coverage_since_utc"))
        if coverage is not None:
            # Moving the retention floor forward never adds earlier coverage.
            earliest = max(now - CALL_RETENTION_SEC, coverage.timestamp())
        retained.append({"ts": now, "job_id": job_id, "mode": mode})
        _atomic_write_json(path, {
            "calls": retained,
            "updated_at": _utc_iso(),
            "history_coverage_since_utc": dt.datetime.fromtimestamp(earliest, dt.timezone.utc).isoformat(),
        })

    def _enforce_cooldown(self) -> None:
        min_cd, max_cd = self.cooldown_range
        if max_cd <= 0:
            return
        last_call = _read_json_safe(self.state_dir / "last_call.json")
        if not isinstance(last_call, dict):
            return
        last_ts = last_call.get("last_completed_at")
        if not isinstance(last_ts, (int, float)):
            return
        target = random.uniform(min_cd, max_cd)
        elapsed = time.time() - float(last_ts)
        if elapsed < target:
            time.sleep(min(max_cd, target - elapsed))

    @staticmethod
    def _is_sessions_wrapper(raw: Any) -> bool:
        if not isinstance(raw, dict):
            return False
        if type(raw.get("schema_version")) is int and isinstance(raw.get("sessions"), (dict, list)):
            return True
        if "schema_version" in raw:
            return False
        if type(raw.get("version")) is int and isinstance(raw.get("sessions"), (dict, list)):
            return True
        if "version" in raw:
            return False
        inner = raw.get("sessions")
        if isinstance(inner, list):
            return True
        if isinstance(inner, dict) and set(raw.keys()) <= {"sessions", "updated_at"}:
            if (
                isinstance(inner.get("session_id"), str)
                and bool(gate.UUID_RE.fullmatch(inner["session_id"].strip()))
                and set(inner.keys()) <= {"session_id", "updated_at", "timestamp", "model"}
            ):
                return False
            return True
        return False

    def _session_data_locked(self):
        raw = _strict_json(self.state_dir / "sessions.json", allow_list=True)
        if self._is_sessions_wrapper(raw):
            return raw, raw["sessions"]
        if isinstance(raw, dict) and (type(raw.get("schema_version")) is int or type(raw.get("version")) is int):
            raise _state_error()
        return {}, raw if raw is not None else {}

    @staticmethod
    def _lookup_session_in_collection(collection: Any, project_slug: str) -> tuple[bool, str | None]:
        """Return (slug_present, valid_uuid_or_None) for dict or list session collections."""
        if isinstance(collection, dict):
            if project_slug not in collection:
                return False, None
            entry = collection[project_slug]
            candidate_id: str | None = None
            if isinstance(entry, dict):
                raw_id = entry.get("session_id", entry.get("id"))
                if isinstance(raw_id, str):
                    candidate_id = raw_id.strip()
            elif isinstance(entry, str):
                candidate_id = entry.strip()
            if candidate_id and gate.UUID_RE.fullmatch(candidate_id):
                return True, candidate_id
            return True, None
        if isinstance(collection, list):
            for item in collection:
                if isinstance(item, dict) and item.get("slug") == project_slug:
                    raw_id = item.get("session_id", item.get("id"))
                    candidate_id = raw_id.strip() if isinstance(raw_id, str) else None
                    if candidate_id and gate.UUID_RE.fullmatch(candidate_id):
                        return True, candidate_id
                    return True, None
        return False, None

    def _resolve_session_id_with_origin(
        self, project_slug: str, resume_session_id: str | None
    ) -> tuple[str | None, str | None, int]:
        """Snapshot the resume target and its reset generation in one transition."""
        if resume_session_id is not None and not isinstance(resume_session_id, str):
            raise ToolExecutionError({"error": "invalid_argument", "message": "resume_session_id must be a string"})
        cleaned = (resume_session_id or "").strip()
        self._ensure_dirs()
        with _lock_transition(self.state_dir):
            envelope, collection = self._session_data_locked()
            _, generations = _reset_metadata(envelope)
            generation = max(generations.get("*", 0), generations.get(project_slug, 0))
            if cleaned.lower() == "auto":
                _, candidate = self._lookup_session_in_collection(collection, project_slug)
                return candidate, candidate, generation
        if not cleaned or cleaned.lower() in SESSION_RESET_TOKENS:
            return None, None, generation
        if not gate.UUID_RE.fullmatch(cleaned):
            raise ToolExecutionError(
                {
                    "error": "invalid_argument",
                    "message": "resume_session_id must be 'auto', 'new'/'none'/'fresh'/'reset', or a valid UUID",
                }
            )
        return cleaned, None, generation

    def _resolve_session_id(self, project_slug: str, resume_session_id: str | None) -> str | None:
        resolved, _, _ = self._resolve_session_id_with_origin(project_slug, resume_session_id)
        return resolved

    @staticmethod
    def _normalize_sessions_map(target: Any, *, wrapped_or_list: bool = False) -> dict[str, Any]:
        """Convert dict or list session collections into a canonical project_slug -> record dict."""
        sessions_map: dict[str, Any] = {}
        if isinstance(target, dict):
            for slug, entry in target.items():
                if not isinstance(slug, str) or not slug:
                    continue
                if not wrapped_or_list:
                    if not gate.PROJECT_SLUG_RE.fullmatch(slug) or ".." in slug:
                        continue
                    raw_id = entry if isinstance(entry, str) else (
                        entry.get("session_id", entry.get("id")) if isinstance(entry, dict) else None
                    )
                    if not isinstance(raw_id, str) or not gate.UUID_RE.fullmatch(raw_id.strip()):
                        continue
                    sid = raw_id.strip()
                    if isinstance(entry, dict):
                        rec = dict(entry)
                        rec["session_id"] = sid
                        sessions_map[slug] = rec
                    else:
                        sessions_map[slug] = {"session_id": sid, "updated_at": ""}
                else:
                    if isinstance(entry, str) and entry.strip():
                        sessions_map[slug] = {"session_id": entry.strip(), "updated_at": ""}
                    elif isinstance(entry, dict):
                        raw_id = entry.get("session_id", entry.get("id"))
                        if isinstance(raw_id, str) and raw_id.strip():
                            rec = dict(entry)
                            rec["session_id"] = raw_id.strip()
                            sessions_map[slug] = rec
        elif isinstance(target, list):
            for item in target:
                if not isinstance(item, dict):
                    continue
                slug = item.get("slug")
                if not isinstance(slug, str) or not slug:
                    continue
                raw_id = item.get("session_id", item.get("id"))
                if not isinstance(raw_id, str) or not raw_id.strip():
                    continue
                rec = {k: v for k, v in item.items() if k != "slug"}
                rec["session_id"] = raw_id.strip()
                sessions_map[slug] = rec
        return sessions_map

    def _save_session_id(
        self,
        project_slug: str,
        session_id: str,
        *,
        resumed_from_id: str | None = None,
        resume_mode: str | None = None,
    ) -> None:
        if not gate.UUID_RE.fullmatch(session_id):
            return
        self._ensure_dirs()
        explicit_new = isinstance(resume_mode, str) and resume_mode.strip().lower() in SESSION_RESET_TOKENS
        try:
            with _lock_transition(self.state_dir):
                self._save_session_id_locked(project_slug, session_id, require_existing=(
                    resumed_from_id is not None and not explicit_new))
        except ToolExecutionError:
            return  # Compatibility helper leaves unreadable session stores untouched.

    def _save_session_id_locked(self, slug, session_id, *, seq=None, generation=0, require_existing=False):
        envelope, collection = self._session_data_locked()
        reset_seq, generations = _reset_metadata(envelope)
        if seq is not None and generation != max(generations.get("*", 0), generations.get(slug, 0)):
            return "reset"
        sessions = self._normalize_sessions_map(
            collection, wrapped_or_list="sessions" in envelope or isinstance(collection, list))
        if require_existing and slug not in sessions:
            return "reset"
        previous = _counter(sessions.get(slug, {}).get("completion_seq", 0))
        if seq is not None and previous >= seq:
            return "saved" if previous == seq else "skipped"
        record = {"session_id": session_id, "updated_at": _utc_iso()}
        if seq is not None:
            record["completion_seq"] = seq
        sessions[slug] = record
        envelope.update(schema_version=1, sessions=sessions, reset_seq=reset_seq, reset_generations=generations)
        _atomic_write_json(self.state_dir / "sessions.json", envelope)
        return "saved"

    @staticmethod
    def _validate_wait(wait_sec: int, minimum: int, maximum: int) -> None:
        if not _is_strict_int(wait_sec) or not minimum <= wait_sec <= maximum:
            raise ToolExecutionError({
                "error": "invalid_argument",
                "message": f"wait_sec must be an integer between {minimum} and {maximum}",
            })

    @staticmethod
    def _validate_job_id(job_id: str) -> None:
        if not isinstance(job_id, str) or not PRODUCED_JOB_ID.fullmatch(job_id):
            raise ToolExecutionError({"error": "invalid_argument", "message": "Invalid job_id."})

    def _check_quota(self, effort: str, allow_high_quota: bool) -> None:
        watermark = self.config["policy"]["quota_high_watermark_percent"]
        if not watermark or allow_high_quota or effort not in ("xhigh", "max"):
            return
        status = _read_json_safe(self.state_dir / "status.json")
        window = _dict_field(_extract_official_quota(status), "five_hour")
        if not window:
            return
        used = window.get("used_percent", window.get("used_percentage", window.get("utilization")))
        if type(used) not in (int, float) or not watermark <= used <= 100:
            return
        payload = {
            "error": "quota_high_watermark", "retryable": False,
            "five_hour_used_percent": used, "threshold_percent": watermark,
            "message": (f"Five-hour quota usage is {used}% (threshold {watermark}%). "
                        "Choose high or lower effort, wait for reset, or set allow_high_quota=true."),
        }
        if _parse_iso_utc(window.get("resets_at")) is not None:
            payload["five_hour_resets_at"] = window["resets_at"]
        raise ToolExecutionError(payload)

    def _wait_for_result(self, job_id: str, result_path: Path, wait_sec: int) -> tuple[dict | None, float]:
        deadline = time.monotonic() + wait_sec
        while True:
            result = _read_json_safe(result_path)
            if isinstance(result, dict):
                return result, wait_sec
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, wait_sec
            time.sleep(min(self.poll_interval, remaining))

    def _live_job(self, job_id: str, *, submitted: dict | None = None) -> dict | None:
        # A daemon claim moves the descriptor atomically from queued to running.
        queued = self.queued_dir / f"{job_id}.json"
        running = self.running_dir / f"{job_id}.json"
        is_queued = queued.is_file()
        is_running = running.is_file()
        status = _read_json_safe(self.state_dir / "status.json")
        owned = isinstance(status, dict) and status.get("active_job_id") == job_id
        progress = _read_json_safe(self.running_dir / f"{job_id}.progress.json")
        live_tracker = _read_json_safe(self.state_dir / "live_job.json")
        matching = (isinstance(live_tracker, dict) and live_tracker.get("job_id") == job_id
                    and (live_tracker.get("active") is True or is_running or owned))
        tracker = live_tracker if matching else {}
        heartbeat = _dict_field(status, "active_job_progress") if owned else None
        has_progress = isinstance(progress, dict) or heartbeat is not None or matching
        if not (is_queued or is_running or owned or submitted or has_progress):
            return None
        metadata = submitted or _read_json_safe(running if is_running else queued)
        if not isinstance(metadata, dict):
            metadata = {}
        guest = progress if isinstance(progress, dict) else {}
        merged = {**(heartbeat or {}), **tracker, **guest}
        partial = merged.get("partial_response_text")
        if not isinstance(partial, str):
            partial = ""
        session_id = merged.get("session_id")
        cancel_file_exists = (self.cancel_dir / f"{job_id}.json").is_file()
        merged["cancel_requested"] = cancel_file_exists or any(
            src.get("cancel_requested") is True for src in (tracker, heartbeat or {}, guest)
        )
        rich = _rich_progress(merged, partial)
        sources = (tracker, heartbeat or {}, metadata, guest)
        host = {"resolved_model": next((name for src in sources
                                       if (name := _resolved_model(src.get("resolved_model")))), None)}
        for key in ("mode", "project_slug", "model", "effort"):
            host[key] = next((src[key] for src in sources
                              if isinstance(src.get(key), str) and src[key]), None)
        running_now = is_running or owned or matching or not is_queued
        host["stage"] = (_progress_text(tracker.get("stage"), 32)
                         or _progress_text(status.get("active_job_stage") if owned else None, 32)
                         or _progress_text(merged.get("stage"), 32)
                         or ("running" if running_now else "queued"))
        # Keep legacy progress fields, but never echo the descriptor or remoting metadata.
        progress = None
        if has_progress:
            progress = {key: merged[key] for key in (
                "job_id", "pid", "state", "updated_at", "elapsed_ms", "elapsed_sec", "session_id",
                "turns_seen", "turn", "last_event_type", "last_tool", "partial_chars", "api_retry_count",
                "rate_limits", "partial_response_text", "workspace_file_count", "started_at",
            ) if key in merged}
            progress.update(host, **rich)
        return {
            "job_id": job_id, "state": "running" if running_now else "queued",
            **host, **rich,
            "progress": progress, "partial_response_text": partial, "response_text": "",
            "changed_files": [], "outputs_dir": str(self.completed_dir / job_id / "outputs"),
            "session_id": session_id,
            "resumable_session_id": (
                session_id if isinstance(session_id, str) and gate.UUID_RE.fullmatch(session_id) else None
            ),
            "official_quota": _extract_official_quota(status),
        }

    @staticmethod
    def _detach(live: dict) -> dict:
        return {
            **live, "detached": True,
            "message": "Job is running in the background inside the guest VM. "
                       "Call claude_job_wait or claude_job_status with job_id to follow progress, "
                       "or claude_job_cancel to stop and salvage partial output.",
        }

    def _job_snapshot(self, job_id: str) -> tuple[dict | None, dict | None]:
        self._validate_job_id(job_id)
        path = self.completed_dir / job_id / "result.json"
        result = _read_json_safe(path)
        if isinstance(result, dict):
            return result, None
        live = self._live_job(job_id)
        if live:
            return None, live
        # Publication precedes descriptor removal. Close the race with the first read.
        result = _read_json_safe(path)
        if isinstance(result, dict):
            return result, None
        raise ToolExecutionError({"error": "job_not_found", "job_id": job_id, "message": "Unknown job_id."})

    def claude_job_status(self, job_id: str) -> dict[str, Any]:
        result, live = self._job_snapshot(job_id)
        if live is not None:
            return live
        return self._terminal_result(job_id, result, inspect_only=True)

    def claude_job_wait(
        self, job_id: str, project_slug: str | None = None, wait_sec: int = 600
    ) -> dict[str, Any]:
        self._validate_wait(wait_sec, 1, 3600)
        if project_slug is not None and not _valid_slug(project_slug):
            raise ToolExecutionError({"error": "invalid_argument", "message": "Invalid project_slug."})
        result, live = self._job_snapshot(job_id)
        if result is None:
            payload = self._follow_job(job_id, wait_sec, project_slug=live.get("project_slug"))
            if payload.get("detached"):
                payload["state"] = "running"
            return payload
        return self._terminal_result(job_id, result)

    def claude_job_cancel(self, job_id: str, wait_sec: int = 30) -> dict[str, Any]:
        self._validate_wait(wait_sec, 0, 120)
        result, live = self._job_snapshot(job_id)
        if result is not None:
            return self._terminal_result(job_id, result, cancelling=True)

        # Only the privileged daemon publishes results. Use the same durable request
        # on both sides of the claim race, including when another client holds client.lock.
        path = self.cancel_dir / f"{job_id}.json"
        config_loader.reject_reparse_chain(path)
        request = {"job_id": job_id, "requested_at": _utc_iso()}
        _atomic_write_json(path, request)
        if live["state"] == "queued" or not self._evaluate_daemon_status(
            _read_json_safe(self.state_dir / "status.json")
        )[0]:
            self._kick_daemon()
        try:
            payload = self._follow_job(job_id, wait_sec, project_slug=live.get("project_slug"), cancelling=True)
        finally:
            # Completion may race publication of our request after daemon cleanup.
            if (self.completed_dir / job_id / "result.json").is_file():
                try:
                    observed = _observe_descriptor(path, 4096)
                    if json.loads(observed[1]) == request:
                        _unlink_observed_descriptor(path, observed, 4096)
                except (OSError, ValueError, RecursionError):
                    pass
        if payload.get("detached"):
            payload.update(cancel_requested=True, message="Cancellation requested. Use claude_job_status to follow progress.")
        return payload

    def _follow_job(
        self, job_id: str, wait_sec: int, *, project_slug: str | None = None,
        model: str | None = None, effort: str | None = None, resumed_from_id: str | None = None,
        resume_mode: str | None = None, cancelling: bool = False,
    ) -> dict:
        result, _ = self._wait_for_result(job_id, self.completed_dir / job_id / "result.json", wait_sec)
        if result is None:
            result, live = self._job_snapshot(job_id)
            if live is not None:
                # Only the submitter knows the slug when the descriptor has already disappeared.
                if not live["project_slug"]:
                    live["project_slug"] = project_slug
                live["model"] = model or live["model"]
                return self._detach(live)
        return self._terminal_result(
            job_id, result, project_slug=project_slug, model=model, effort=effort,
            resumed_from_id=resumed_from_id, resume_mode=resume_mode, cancelling=cancelling,
        )

    def _terminal_result(
        self, job_id: str, result_data: dict, *, project_slug: str | None = None,
        model: str | None = None, effort: str | None = None, resumed_from_id: str | None = None,
        resume_mode: str | None = None, cancelling: bool = False, inspect_only: bool = False,
    ) -> dict:
        if (result_data.get("job_id", job_id) != job_id
                or ("completion_seq" in result_data and "job_id" not in result_data)):
            raise _state_error()
        project_slug = result_data.get("project_slug")
        if not _valid_slug(project_slug):
            project_slug = None
        effort = effort or result_data.get("effort") or "auto"
        session_id = result_data.get("session_id")
        state, unsupported_effort = _normalize_terminal_state(result_data, effort)
        error_msg = result_data.get("error")
        meta = _dict_field(result_data, "raw_cli_meta") or {}
        usage = _model_usage(meta.get("modelUsage"))
        resolved_model = _resolved_model(result_data.get("resolved_model"))
        # Auxiliary calls can add other models. Never guess by JSON key order.
        if not resolved_model and len(usage) == 1:
            resolved_model = next(iter(usage))
        response_payload = {
            "job_id": job_id, "project_slug": project_slug, "progress": None,
            "state": state,
            "model": result_data.get("model", model),
            "resolved_model": resolved_model,
            "model_usage": usage,
            "session_id": session_id,
            "response_text": result_data.get("response_text", ""),
            "changed_files": result_data.get("changed_files") or [],
            "outputs_dir": str(self.completed_dir / job_id / "outputs"),
            "duration_ms": result_data.get("duration_ms"),
            "error": error_msg,
            "official_quota": (_extract_official_quota(result_data)
                               or _extract_official_quota(_read_json_safe(self.state_dir / "status.json"))),
            "rate_limits": result_data.get("rate_limits"),
            "partial_response_text": "",
            "resumable_session_id": None,
        }

        if "completion_seq" in result_data:
            seq = _counter(result_data["completion_seq"], positive=True)
            if not inspect_only or state in NON_RETRYABLE_STATES:
                self._reconcile_completions((seq, job_id), require_existing=resumed_from_id is not None)

        if state in ("policy_blocked", "account_restricted"):
            response_payload["response_text"] = ""
        elif state != "completed" or error_msg:
            response_payload["partial_response_text"] = response_payload["response_text"]
            if isinstance(session_id, str) and gate.UUID_RE.fullmatch(session_id):
                response_payload["resumable_session_id"] = session_id
        if inspect_only:
            live_tracker = _read_json_safe(self.state_dir / "live_job.json")
            if not isinstance(live_tracker, dict) or live_tracker.get("job_id") != job_id:
                live_tracker = {}
            response_payload.update(_rich_progress(live_tracker, response_payload["response_text"], terminal=state))
            response_payload["stage"] = "finished"
            return response_payload

        if unsupported_effort:
            message = "The guest Claude CLI or selected model does not support this thinking effort."
            response_payload.update(error=message, message=message, retryable=False)
            raise ToolExecutionError(response_payload)
        if cancelling and state == "cancelled":
            return response_payload

        # Historical responses describe the job, independent of the current breaker.
        if state in NON_RETRYABLE_STATES:
            response_payload["retryable"] = False
            if state == "rate_limited":
                response_payload["message"] = (
                    "Claude Pro rate limit reached inside the isolated guest VM. "
                    "Do NOT retry automatically."
                )
            elif state == "account_restricted":
                response_payload["message"] = (
                    "Anthropic account appears restricted/suspended (e.g. claude.ai/restricted). "
                    "Manual review required. Do NOT retry or create alt accounts."
                )
            elif state == "policy_blocked":
                response_payload["message"] = (
                    "Request triggered an Anthropic Usage Policy / safeguard block (e.g. cryptanalysis). "
                    "Manual review required. Do NOT reword or retry this prompt."
                )
            else:
                response_payload["message"] = (
                    "Claude Code inside the isolated guest VM requires login (auth_required). "
                    "Open the VM desktop and run 'Claude Code Login' shortcut once. Do NOT retry automatically."
                )
            response_payload["error"] = response_payload["message"]
            raise ToolExecutionError(response_payload)

        if state != "completed" or error_msg:
            response_payload["message"] = str(error_msg or f"Job finished with state={state}")
            raise ToolExecutionError(response_payload)

        return response_payload

    def _read_ledger(self):
        ledger = _strict_json(self.state_dir / "settled_jobs.json")
        if ledger is None:
            # last_call is the first effect. If the ledger was lost, verify and
            # resume that result only, never replay the entire retained history.
            last = _strict_json(self.state_dir / "last_call.json") or {}
            seq = _counter(last.get("completion_seq", 0))
            pending = None
            if seq:
                pending = {"completion_seq": seq, "job_id": _completion_id(last.get("last_job_id"))}
            return {"schema_version": 1, "settled_through_seq": max(0, seq - 1), "entries": [], "pending": pending}
        through = _counter(ledger.get("settled_through_seq"))
        entries = ledger.get("entries")
        if (_counter(ledger.get("schema_version")) != 1 or not isinstance(entries, list)
                or len(entries) > SETTLEMENT_LIMIT or "pending" not in ledger):
            raise _state_error()
        seen = set()
        for n, row in enumerate(entries, through - len(entries) + 1):
            if not isinstance(row, dict) or _counter(row.get("completion_seq"), positive=True) != n:
                raise _state_error()
            job = _completion_id(row.get("job_id"))
            if job in seen:
                raise _state_error()
            seen.add(job)
        pending = ledger["pending"]
        if pending is not None and (not isinstance(pending, dict)
                or _counter(pending.get("completion_seq")) != through + 1
                or _completion_id(pending.get("job_id")) in seen):
            raise _state_error()
        return ledger

    @staticmethod
    def _already_settled(ledger, seq, job_id):
        for row in ledger["entries"]:
            if (row["job_id"] == job_id) != (row["completion_seq"] == seq):
                raise _state_error()
        return seq <= ledger["settled_through_seq"]

    def _settle_terminal_locked(self, result, state, require_existing):
        job_id, seq = result["job_id"], result["completion_seq"]
        ledger = self._read_ledger()
        if self._already_settled(ledger, seq, job_id):
            return
        entries, pending = ledger["entries"], ledger["pending"]
        if (seq != ledger["settled_through_seq"] + 1
                or (entries and result.get("previous_job_id") != entries[-1]["job_id"])
                or (pending and (pending["job_id"] != job_id or pending.get("state", state) != state))):
            raise _state_error()

        path = self.state_dir / "settled_jobs.json"
        last = _strict_json(self.state_dir / "last_call.json") or {}
        last_seq = _counter(last.get("completion_seq", 0))
        if last_seq > seq or (last_seq == seq and last.get("last_job_id") != job_id):
            raise _state_error()
        slug, sid = result.get("project_slug"), result.get("session_id")
        clean = state == "completed" and not result.get("error")
        save = bool(clean and _valid_slug(slug) and isinstance(sid, str) and gate.UUID_RE.fullmatch(sid.strip()))
        trip = state in NON_RETRYABLE_STATES
        row = {"job_id": job_id, "completion_seq": seq, "state": state}
        if pending is None:
            ledger["pending"] = {**row, "update_last_call": True, "update_session": save,
                                 "update_breaker": trip, "require_existing": require_existing}
            _atomic_write_json(path, ledger)
        else:
            require_existing = pending.get("require_existing", require_existing)

        finished = _parse_iso_utc(result.get("finished_at"))
        now = _utc_now()
        if finished is None or finished > now:
            finished = now
        if last_seq < seq:
            _atomic_write_json(self.state_dir / "last_call.json", {
                "last_completed_at": finished.timestamp(), "last_job_id": job_id,
                "completion_seq": seq, "updated_at": _utc_iso(),
            })
        else:
            stamp = last.get("last_completed_at")
            if type(stamp) not in (int, float):
                raise _state_error()
            try:
                finished = dt.datetime.fromtimestamp(stamp, dt.timezone.utc)
            except (OSError, ValueError, OverflowError) as exc:
                raise _state_error() from exc
        if trip:
            self._trip_circuit_breaker(state, job_id, seq=seq, finished=finished)
        effect = "invalid" if clean else "skipped"
        if save:
            effect = self._save_session_id_locked(
                slug, sid.strip(), seq=seq,
                generation=0 if result.get("reset_generation") is None else result["reset_generation"],
                require_existing=require_existing)
        entries.append({**row, "session_effect": effect})
        ledger.update(entries=entries[-SETTLEMENT_LIMIT:], settled_through_seq=seq, pending=None)
        _atomic_write_json(path, ledger)

    def _reconcile_completions(self, target=None, *, require_existing=False, preflight=False):
        """Follow the protected predecessor chain outside the short transition lock."""
        safety_only = target is None and not preflight
        if target is None:
            target = _published_head(self.state_dir, preflight=preflight)
            if target is None:
                return
        seq, job_id = target
        ledger = self._read_ledger()
        pending = ledger["pending"]
        if preflight and seq < (pending["completion_seq"] if pending else ledger["settled_through_seq"]):
            raise _state_error()
        if pending and pending["completion_seq"] > seq:
            seq, job_id = pending["completion_seq"], pending["job_id"]
        if not seq or self._already_settled(ledger, seq, job_id):
            return
        chain = []
        seen = set()
        while seq > ledger["settled_through_seq"]:
            if len(chain) >= SETTLEMENT_LIMIT or _completion_id(job_id) in seen:
                raise _state_error()
            seen.add(job_id)
            path = self.completed_dir / job_id / "result.json"
            result = _strict_json(path)
            if (not result or result.get("job_id") != job_id
                    or _counter(result.get("completion_seq"), positive=True) != seq
                    or not isinstance(result.get("state"), str) or not result["state"]):
                raise _state_error()
            if result.get("reset_generation") is not None:
                _counter(result["reset_generation"])
            state, _ = _normalize_terminal_state(result)
            # Retain only settlement fields when catching up a chain of large results.
            record = {key: result[key] for key in (
                "job_id", "completion_seq", "previous_job_id", "project_slug", "session_id",
                "reset_generation", "finished_at",
            ) if key in result}
            record["error"] = bool(result.get("error"))
            chain.append((path, _file_identity(_plain_stat(path)), record, state))
            seq, job_id = seq - 1, result.get("previous_job_id")
        if not seq and job_id is not None:
            raise _state_error()
        # Inspection only settles through the latest safety failure or interrupted write.
        if safety_only:
            while chain and chain[0][3] not in NON_RETRYABLE_STATES and (
                not pending or chain[0][2]["job_id"] != pending["job_id"]
            ):
                chain.pop(0)
        for path, identity, result, state in reversed(chain):
            with _lock_transition(self.state_dir):
                started = time.monotonic()
                if _file_identity(_plain_stat(path)) != identity:
                    raise _state_error()
                self._settle_terminal_locked(result, state, require_existing and result["job_id"] == target[1])
            elapsed = time.monotonic() - started
            if elapsed >= 0.1:
                print(f"Bridge settlement took {elapsed:.3f}s", file=sys.stderr)

    def _check_preflight(self):
        self._reconcile_completions(preflight=True)
        self._check_circuit_breaker()
        self._check_call_budget()

    def _kick_daemon(self) -> tuple[bool, str]:
        """Try to trigger the configured bridge daemon scheduled task.

        Returns (task_ok_or_daemon_healthy, detail_message).
        """
        if not self.schtasks_enabled:
            return True, "schtasks disabled"

        creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        try:
            scheduler = "schtasks.exe"
            if os.name == "nt":
                system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
                scheduler = str(system_root / "System32" / scheduler)
            proc = subprocess.run(
                [scheduler, "/Run", "/TN", self._task_path],
                capture_output=True,
                timeout=10,
                creationflags=creationflags,
            )
            if proc.returncode == 0:
                return True, "scheduled task started"
            enc = locale.getpreferredencoding(False) or "utf-8"
            stdout_text = (proc.stdout or b"").decode(enc, errors="replace")
            stderr_text = (proc.stderr or b"").decode(enc, errors="replace")
            combined = (stdout_text + " " + stderr_text).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            combined = str(exc)

        # If schtasks returned non-zero (e.g. task already running, or not installed yet),
        # require daemon == "running" AND fresh heartbeat (<= heartbeat_max_age_sec).
        status_json = _read_json_safe(self.state_dir / "status.json")
        daemon_healthy, daemon_stale, heartbeat_age = self._evaluate_daemon_status(status_json)
        if daemon_healthy:
            return True, f"daemon healthy (heartbeat_age_sec={heartbeat_age}; {combined})"

        return False, f"daemon unhealthy/stale (stale={daemon_stale}, heartbeat_age_sec={heartbeat_age}; {combined})"

    def _effective_effort(self, effort):
        if effort is not _EFFORT_OMITTED:
            if effort not in EFFORT_LEVELS:
                raise ToolExecutionError({"error": "invalid_argument", "message": "Invalid thinking effort."})
            return effort
        try:
            config_loader.reject_reparse_chain(self._config_path)
            try:
                overrides = _retry_sharing(config_loader._read_object, self._config_path)
            except FileNotFoundError:
                if self._has_operator_config:
                    raise
                return self.config["policy"]["default_effort"]
            self._has_operator_config = True
            return config_loader.config_from_overrides(overrides)["policy"]["default_effort"]
        except (OSError, ValueError, RecursionError):
            raise ToolExecutionError({
                "error": "config_invalid", "message": "The Bridge effort configuration could not be read.",
            }) from None

    def _run_job(
        self,
        *,
        mode: str,
        prompt: str,
        project_slug: str = "default",
        files: list[str] | None = None,
        inline_files: list[dict[str, Any]] | None = None,
        target_root: str | None = None,
        allow_bash: bool = False,
        model: str | None = None,
        resume_session_id: str | None = None,
        max_turns: int = 25,
        timeout_sec: int = 0,
        effort: Any = _EFFORT_OMITTED,
        wait_sec: int = 600,
        async_job: bool = False,
        allow_high_quota: bool = False,
    ) -> dict[str, Any]:
        if model is None:
            model = self.default_model
        if not config_loader.is_valid_model(model):
            raise ToolExecutionError(
                {"error": "invalid_argument", "message": "Invalid model. " + MODEL_DESCRIPTION}
            )
        if not _is_strict_int(max_turns) or not 1 <= max_turns <= 500:
            raise ToolExecutionError({"error": "invalid_argument", "message": "max_turns must be an integer in 1..500"})
        if not _is_strict_int(timeout_sec) or (timeout_sec != 0 and not 30 <= timeout_sec <= 604800):
            raise ToolExecutionError({"error": "invalid_argument", "message": "timeout_sec must be 0 or an integer in 30..604800"})
        self._validate_wait(wait_sec, 0, 3600)
        if not isinstance(async_job, bool) or not isinstance(allow_high_quota, bool):
            raise ToolExecutionError({"error": "invalid_argument", "message": "async_job and allow_high_quota must be booleans"})
        if not isinstance(allow_bash, bool):
            raise ToolExecutionError({"error": "invalid_argument", "message": "allow_bash must be a boolean"})

        effort = self._effective_effort(effort)

        # 1. Collect files & run deterministic Zero-CN + Anthropic Usage Policy Airlock BEFORE touching queue or lock.
        collected = self._collect_files(
            files=files,
            inline_files=inline_files,
            target_root=target_root,
            prompt=prompt,
            project_slug=project_slug,
        )
        violations = gate.scan_payload(prompt=prompt, project_slug=project_slug, files=collected, config=self.config)
        if violations:
            policy_categories = gate.extract_policy_categories(violations)
            if policy_categories:
                raise ToolExecutionError(
                    {
                        "error": "policy_rejected",
                        "retryable": False,
                        "policy_categories": policy_categories,
                        "message": (
                            "Payload blocked by Anthropic Usage Policy pre-flight guard (updated 2026-12-08). "
                            "Do NOT disguise, reword, or encode prohibited tasks to bypass this check; "
                            "abort the delegation and inform the user."
                        ),
                        "violation_count": len(violations),
                        "violations": violations,
                    }
                )
            raise ToolExecutionError(
                {
                    "error": "airlock_rejected",
                    "message": (
                        "Payload blocked by Zero-CN Airlock. Rewrite all prompts, slugs, file paths, "
                        "and file contents into pure natural English ASCII (never use __ENT_ or [REDACTED] placeholders)."
                    ),
                    "violation_count": len(violations),
                    "violations": violations,
                }
            )

        # 2. Check circuit breaker & rolling call budgets BEFORE touching lock/queue.
        self._ensure_dirs()
        self._check_preflight()

        # Normalize staged relative paths (already verified clean by scan_payload).
        normalized_files: dict[str, bytes] = {}
        for rel_path, data in collected.items():
            norm, _ = gate.normalize_relative_path(rel_path)
            assert norm is not None
            normalized_files[norm] = data

        job_id = f"job-{_utc_now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"
        lock_path: Path | None = None
        job_staged_dir = self.staged_dir / job_id
        queued_path = self.queued_dir / f"{job_id}.json"

        staging_created = False
        queued_record = None
        detached = False
        try:
            # 3. Single-flight lock, post-lock circuit breaker / budget re-verification, and configured pacing.
            lock_path = self._acquire_lock(job_id)
            self._check_preflight()
            self._sweep_staging(job_id)
            self._enforce_cooldown()
            self._check_quota(effort, allow_high_quota)

            # 4. Resolve session_id ('auto', 'new'/'none'/'fresh'/'reset', or strict UUID).
            resolved_session, resumed_from_id, generation = self._resolve_session_id_with_origin(
                project_slug, resume_session_id
            )

            # 5. Stage clean ASCII files.
            job_staged_dir.mkdir()
            staging_created = True
            staged_rel_list: list[str] = []
            for norm_rel, raw in sorted(normalized_files.items()):
                dest = job_staged_dir / Path(*norm_rel.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
                staged_rel_list.append(norm_rel)

            # 6. Atomically write jobs/queued/<job_id>.json with exact cross-boundary schema.
            job_record = {
                "job_id": job_id,
                "created_at": _utc_iso(),
                "mode": mode,
                "project_slug": project_slug,
                "prompt": prompt,
                "model": model,
                "effort": effort,
                "resume_session_id": resolved_session,
                "reset_generation": generation,
                "max_turns": max_turns,
                "allow_bash": bool(allow_bash) if mode == "code" else False,
                "timeout_sec": timeout_sec,
                "staged_dir": str(job_staged_dir),
                "staged_files": staged_rel_list,
            }
            self._check_active_vm_jobs()
            # A forced stop may have both begun and ended during staging.
            with _lock_transition(self.state_dir):
                self._check_power_guard(self._owned_power_generation)
                _atomic_write_json(queued_path, job_record)
                queued_record = job_record

            # 7. Kick Scheduled Task (require healthy non-stale status if schtasks fails).
            daemon_ok, kick_detail = self._kick_daemon()
            if not daemon_ok:
                raise ToolExecutionError(
                    {
                        "error": "daemon_not_installed",
                        "message": (
                            f"Scheduled Task '{self.task_name}' is not running and daemon heartbeat at "
                            f"{self.state_dir / 'status.json'} is missing or stale. "
                            "Run bridge/admin/Install-Bridge.ps1 in an Administrator "
                            "PowerShell window once to install/restart the bridge daemon."
                        ),
                        "detail": kick_detail,
                    }
                )

            self._record_call_history(job_id, mode)

            if async_job or wait_sec == 0:
                detached = True
                return self._detach(self._live_job(job_id, submitted=job_record))

            payload = self._follow_job(
                job_id, wait_sec, project_slug=project_slug, model=model, effort=effort,
                resumed_from_id=resumed_from_id, resume_mode=resume_session_id,
            )
            detached = bool(payload.get("detached"))
            return payload
        except BaseException:
            if queued_record is not None and not detached:
                self._withdraw_queued_job(lock_path, job_id, queued_record)
            raise
        finally:
            try:
                if staging_created and not detached and self._owns_lock(lock_path, job_id):
                    self._remove_staging(job_id)
            except (OSError, ValueError):
                pass
            finally:
                self._release_lock(lock_path, job_id)

    def claude_ask(
        self,
        prompt: str,
        project_slug: str = "default",
        files: list[str] | None = None,
        inline_files: list[dict[str, Any]] | None = None,
        model: str | None = None,
        resume_session_id: str | None = None,
        max_turns: int = 25,
        timeout_sec: int = 0,
        effort: Any = _EFFORT_OMITTED,
        wait_sec: int = 600,
        async_job: bool = False,
        allow_high_quota: bool = False,
    ) -> dict[str, Any]:
        return self._run_job(
            mode="ask",
            prompt=prompt,
            project_slug=project_slug,
            files=files,
            inline_files=inline_files,
            target_root=None,
            allow_bash=False,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            max_turns=max_turns,
            timeout_sec=timeout_sec,
            wait_sec=wait_sec,
            async_job=async_job,
            allow_high_quota=allow_high_quota,
        )

    def claude_code(
        self,
        prompt: str,
        project_slug: str = "default",
        files: list[str] | None = None,
        inline_files: list[dict[str, Any]] | None = None,
        target_root: str | None = None,
        allow_bash: bool = False,
        model: str | None = None,
        resume_session_id: str | None = None,
        max_turns: int = 80,
        timeout_sec: int = 0,
        effort: Any = _EFFORT_OMITTED,
        wait_sec: int = 600,
        async_job: bool = False,
        allow_high_quota: bool = False,
    ) -> dict[str, Any]:
        return self._run_job(
            mode="code",
            prompt=prompt,
            project_slug=project_slug,
            files=files,
            inline_files=inline_files,
            target_root=target_root,
            allow_bash=allow_bash,
            model=model,
            effort=effort,
            resume_session_id=resume_session_id,
            max_turns=max_turns,
            timeout_sec=timeout_sec,
            wait_sec=wait_sec,
            async_job=async_job,
            allow_high_quota=allow_high_quota,
        )


def handle_request(server: ClaudeVMBridgeServer, request: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(request, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in request:
        # JSON-RPC notification (e.g. notifications/initialized) -> no response.
        return None

    req_id = request["id"]
    method = request.get("method")

    if method == "initialize":
        params = request.get("params") or {}
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        proto = req_ver if req_ver in SUPPORTED_PROTOCOLS else "2024-11-05"
        result: dict[str, Any] = {
            "protocolVersion": proto,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "claude-vm-bridge", "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        tools = []
        for name, (description, spec) in TOOL_DEFINITIONS.items():
            schema = deepcopy(spec)
            if "model" in schema["properties"]:
                schema["properties"]["model"]["default"] = server.default_model
            tools.append({"name": name, "description": description, "inputSchema": schema})
        result = {"tools": tools}
    elif method == "tools/call":
        try:
            params = request.get("params")
            if not isinstance(params, dict):
                raise ToolExecutionError({"error": "invalid_params", "message": "params must be an object"})
            name = params.get("name")
            if name not in TOOL_DEFINITIONS:
                raise ToolExecutionError({"error": "unknown_tool", "message": f"Unknown tool: {name!r}"})
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ToolExecutionError({"error": "invalid_params", "message": "arguments must be an object"})
            value = getattr(server, name)(**arguments)
            result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        except ToolExecutionError as exc:
            result = {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps(exc.payload, ensure_ascii=False)}],
            }
        except (OSError, ValueError, TypeError, KeyError) as exc:
            result = {
                "isError": True,
                "content": [
                    {"type": "text", "text": json.dumps({"error": "tool_exception", "message": str(exc)}, ensure_ascii=False)}
                ],
            }
    else:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def serve(server: ClaudeVMBridgeServer | None = None) -> None:
    srv = server or ClaudeVMBridgeServer()
    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            request = json.loads(stripped)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            print(json.dumps(resp, ensure_ascii=False), flush=True)
            continue

        resp = handle_request(srv, request)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve()
