"""Read bridge telemetry and safely update its local guard state."""

import ipaddress
import json
import math
import os
import re
import stat
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import monotonic, sleep, time
from uuid import uuid4

from bridge.config_loader import EFFORT_LEVELS, MAX_CONFIG_BYTES, config_from_overrides
from bridge.mcp_server import (
    ACCOUNT_RESTRICTED_RE, POLICY_BLOCK_RE, ToolExecutionError, _breaker_boundary, _cleared_breaker,
    POWER_GUARD_TTL, _counter, _published_head, _read_power_guard, _reset_metadata, _strict_json,
)

from ..common import (
    ROOT, BackendError, as_dict, atomic_json, count, is_unsafe_path_str, iso_utc, parse_time, read_json_bytes,
    is_sharing_error, read_json, read_telemetry, reject_reparse_chain, retry_sharing, timestamp_or_none,
)
from ..config_store import bridge_config_path, bridge_file, identifier, secret_key, valid_default_model


POWER_BUSY = "桥接任务正在进行，请先到「Claude 桥接」选择「停止并保稿」，完成后再试。"
JOB_ID_RE = re.compile(r"^job-\d{8}-\d{6}-[0-9a-f]{8}$", re.ASCII)
JOB_STAGES = ("preparing", "running", "exporting", "finished")
JOB_PHASES = ("starting", "thinking", "streaming_text", "writing_file", "running_tool", "completed", "cancelled", "error")
JOB_TERMINALS = ("completed", "cancelled", "network_interrupted", "timeout", "error")
RESTRICTED_STATES = ("policy_blocked", "account_restricted")
JOB_METADATA = ("mode", "project_slug", "model", "effort", "created_at")
JOB_FIELDS = JOB_METADATA + (
    "job_id", "active", "stage", "started_at", "updated_at", "finished_at", "elapsed_ms", "elapsed_sec",
    "session_id", "phase", "turns_seen", "turn", "stream_frames_seen", "last_stream_at", "thinking_blocks_seen",
    "active_tool", "active_tool_target", "last_tool", "last_event_type", "tool_stream_bytes", "partial_chars",
    "api_retry_count", "cancel_requested", "live_preview_kind", "live_preview_text", "partial_response_text",
    "terminal_state", "error",
)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
SPACE_CONTROL_RE = re.compile(r"[\t\n\x0b\x0c\r\x85]")
DEVICE_PREFIX = r"(?:[/\\]{2}[?.][/\\]|\\\?\?\\|\\?\?\\)"
DEVICE_UNC = rf"{DEVICE_PREFIX}(?i:UNC)[/\\]+"
DRIVE_ROOT = rf"(?:{DEVICE_PREFIX})?[A-Za-z]:[/\\]+"
EVENT_PATH_ROOT = rf"(?:{DRIVE_ROOT}|{DEVICE_UNC}|\\\\|//(?!/))"
RELATIVE_DRIVE = r"[A-Za-z]:(?![/\\]|\d+[/\\])"
QUOTED_ROOT_RE = re.compile(rf"{EVENT_PATH_ROOT}|{RELATIVE_DRIVE}(?=[^:]*[/\\])")
COMMAND_MARKER_RE = re.compile(rf"://|\s(?:-|{EVENT_PATH_ROOT}|{RELATIVE_DRIVE}(?=[^\s:]*[/\\]))")
EVENT_PATH_CHAR = r"""[^\s"`<>|:]"""
RELATIVE_PATH_START = rf"{RELATIVE_DRIVE}(?={EVENT_PATH_CHAR}+[/\\])"
NEXT_PATH_START = rf"(?:{EVENT_PATH_ROOT}|{RELATIVE_PATH_START})"
# Match a whole quoted token, or just the root of an unquoted path. Only
# short switches can bypass a drive's word boundary. Keep URL slashes intact.
EVENT_PATH_RE = re.compile(
    r"""(?<![^\s([={,:;+])(?P<quoted>"[^"\r\n]+"|'[^'\r\n]+'|`[^`\r\n]+`)"""
    r"""|(?P<switch>(?<![^\s"'(])(?:/|--?)(?!(?i:https?)://)[A-Za-z0-9]{1,4})"""
    rf"(?:{DRIVE_ROOT}|{DEVICE_UNC}|\\\\|//(?!/)(?=[A-Za-z0-9._-]+[/\\]))"
    rf"|(?<!\w)(?:{DRIVE_ROOT}|{DEVICE_UNC}|\\\\)"
    r"""|(?<![^\s([{'`"=+,;])//(?!/)"""
    rf"|(?<![\w/\\]){RELATIVE_PATH_START}"
)
PATH_TOKEN_RE = re.compile(rf"(?:(?![,;+]{NEXT_PATH_START}){EVENT_PATH_CHAR})*")
NEXT_ROOT_RE = re.compile(rf"(?P<sep>[,;+])(?P<root>{NEXT_PATH_START})")
FILE_EXT_RE = re.compile(r"\.(?:[A-Za-z][A-Za-z0-9]{0,9}|7z|3gp)$")
PATH_WORD_STOP_RE = re.compile(rf"""[-\s./\\+"'`]|[A-Za-z]:|{EVENT_PATH_ROOT}""")
NONSPACE_RE = re.compile(r"\S+")
SESSION_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
HISTORY_TIMES = ("timestamp", "called_at", "created_at", "started_at", "ts", "time", "at")
HISTORY_COLLECTIONS = ("calls", "history", "call_history", "entries", "timestamps", "records")
HISTORY_METADATA = frozenset({"history_coverage_since_utc", "updated_at", "version", "schema_version", "metadata"})
CALL_CLOCK_SKEW_SEC = 5
ALLOWED_SOURCE_KINDS = frozenset({
    "claude_desktop_history", "claude_code_stream", "claude_code_statusline",
    "claude_local_cache", "oauth_api", "mixed",
})


def history_times(raw):
    if isinstance(raw, list):
        for entry in raw:
            yield from history_times(entry)
        return
    if isinstance(raw, dict):
        for name in HISTORY_COLLECTIONS:
            if isinstance(raw.get(name), (dict, list)):
                yield from history_times(raw[name])
                return
        for name in HISTORY_TIMES:
            if name in raw:
                stamp = parse_time(raw[name])
                if stamp is not None:
                    yield stamp
                    return
        if any(name in raw for name in HISTORY_TIMES):
            return
        for key, entry in raw.items():
            if key in HISTORY_METADATA:
                continue
            stamp = parse_time(key)
            if stamp is not None and stamp >= 100_000_000:
                yield stamp
            elif isinstance(entry, (dict, list)):
                yield from history_times(entry)
            elif isinstance(entry, str) or (type(entry) in (int, float) and entry >= 100_000_000):
                stamp = parse_time(entry)
                if stamp is not None:
                    yield stamp
        return
    stamp = parse_time(raw)
    if stamp is not None:
        yield stamp


def _is_sessions_wrapper(raw) -> bool:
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
            and bool(SESSION_UUID.fullmatch(inner["session_id"].strip()))
            and set(inner.keys()) <= {"session_id", "updated_at", "timestamp", "model"}
        ):
            return False
        return True
    return False


def session_collection(raw):
    if _is_sessions_wrapper(raw):
        return raw["sessions"], "sessions"
    return raw if isinstance(raw, (dict, list)) else {}, None


def session_rows(raw):
    collection, wrapper = session_collection(raw)
    items = collection.items() if isinstance(collection, dict) else (
        (as_dict(entry).get("slug"), entry) for entry in collection
    )
    for slug, entry in items:
        record = as_dict(entry)
        session_id = entry if isinstance(entry, str) else record.get("session_id", record.get("id"))
        if isinstance(session_id, str):
            session_id = session_id.strip()
        if not identifier(slug) or secret_key(slug) or not identifier(session_id):
            continue
        if wrapper is not None or not isinstance(collection, dict) or SESSION_UUID.fullmatch(session_id):
            yield {
                "slug": slug,
                "session_id": session_id,
                "updated_at": timestamp_or_none(record.get("updated_at", record.get("timestamp"))) or "",
            }


def percent(value):
    if type(value) in (int, float) and 0 <= value <= 100 and math.isfinite(value):
        return value
    return None


def official_usage(status):
    official = as_dict(status.get("official_usage"))
    quota = as_dict(status.get("quota"))
    if not official and quota.get("source") == "official_sync":
        return quota
    return official


def window_sampled_at(window, fallback):
    timestamp = parse_time(window.get("sampled_at"))
    return fallback if timestamp is None else timestamp


def quota_snapshot(plan, status, calls, now, *, cooldown_bounds=None):
    official = official_usage(status)
    five = as_dict(official.get("five_hour"))
    week = as_dict(official.get("weekly", official.get("seven_day")))
    opus = as_dict(official.get("seven_day_opus"))
    five_percent = percent(five.get("used_percent", five.get("used_percentage", five.get("utilization"))))
    week_percent = percent(week.get("used_percent", week.get("used_percentage", week.get("utilization"))))
    opus_used = opus.get("used_percent", opus.get("used_percentage", opus.get("utilization")))
    opus_percent = percent(week.get("opus_used_percent", opus.get("opus_used_percent", opus_used)))

    sampled_ts = parse_time(official.get("sampled_at"))
    five_sampled_ts = window_sampled_at(five, sampled_ts)
    week_sampled_ts = window_sampled_at(week, sampled_ts)
    opus_sampled_ts = window_sampled_at(opus, sampled_ts)
    if five_sampled_ts is not None and now - five_sampled_ts > 5 * 3600:
        five_percent = None
    if week_sampled_ts is not None and now - week_sampled_ts > 7 * 86400:
        week_percent = None
    if opus_sampled_ts is not None and now - opus_sampled_ts > 7 * 86400:
        opus_percent = None

    five_resets_ts = parse_time(five.get("resets_at"))
    week_resets_ts = parse_time(week.get("resets_at"))
    opus_resets_ts = parse_time(opus.get("resets_at"))
    if five_resets_ts is not None and now > five_resets_ts:
        five_percent = five_resets_ts = None
    if week_resets_ts is not None and now > week_resets_ts:
        week_percent = week_resets_ts = None
        if opus_resets_ts is None or opus_resets_ts <= now:
            opus_percent = None
    if opus_resets_ts is not None and now > opus_resets_ts:
        opus_percent = None

    active_samples = (
        (five_percent, five_sampled_ts), (week_percent, week_sampled_ts), (opus_percent, opus_sampled_ts),
    )
    official_available = any(value is not None for value, _ in active_samples)
    newest_sample = max(
        (stamp for value, stamp in active_samples if value is not None and stamp is not None),
        default=sampled_ts,
    )
    raw_kind = official.get("source_kind")
    source_kind = None
    if official_available and isinstance(raw_kind, str) and raw_kind in ALLOWED_SOURCE_KINDS:
        source_kind = raw_kind

    five_enabled = plan["has_five_hour_limit"]
    week_enabled = plan["has_weekly_limit"]
    opus_enabled = plan["has_weekly_opus_limit"]
    cooldown = plan["cooldown_sec"]
    cooldown_min, cooldown_max = cooldown_bounds if cooldown_bounds is not None else (cooldown, cooldown)
    quota = as_dict(status.get("quota"))
    guard = as_dict(status.get("local_guard", quota.get("local_guard")))
    # A call up to five seconds ahead of this clock counts as occurring now.
    recent_end = bisect_right(calls, now + CALL_CLOCK_SKEW_SEC)
    until = parse_time(guard.get("cooldown_until"))
    estimated = False
    remaining = guard.get("cooldown_remaining_sec")
    if until is None and type(remaining) is not int and recent_end:
        until = calls[recent_end - 1] + cooldown
        estimated = True
    if until is not None:
        remaining = max(0, math.ceil(until - now))
        if estimated:
            remaining = min(remaining, cooldown)
    return {
        "plan_label": plan["label"],
        "source": "official_sync" if official_available else "local_counter",
        "sampled_at": iso_utc(newest_sample) if official_available and newest_sample is not None else None,
        "source_kind": source_kind,
        "five_hour": {
            "enabled": five_enabled,
            "used_percent": five_percent if five_enabled else None,
            "calls_count": recent_end - bisect_left(calls, now - 5 * 3600),
            "resets_at": (
                iso_utc(five_resets_ts) if five_enabled and official_available and five_resets_ts is not None else None
            ),
            "sampled_at": iso_utc(five_sampled_ts) if five_percent is not None and five_sampled_ts is not None else None,
        },
        "weekly": {
            "enabled": week_enabled,
            "used_percent": week_percent if week_enabled else None,
            "opus_enabled": opus_enabled,
            "opus_used_percent": opus_percent if opus_enabled else None,
            "calls_count": recent_end - bisect_left(calls, now - 7 * 86400),
            "resets_at": (
                iso_utc(week_resets_ts) if week_enabled and official_available and week_resets_ts is not None else None
            ),
            "sampled_at": iso_utc(week_sampled_ts) if week_percent is not None and week_sampled_ts is not None else None,
        },
        "local_guard": {
            "cooldown_min_sec": count(guard.get("cooldown_min_sec", cooldown_min)),
            "cooldown_max_sec": count(guard.get("cooldown_max_sec", cooldown_max)),
            "cooldown_remaining_sec": count(remaining),
            "cooldown_until": timestamp_or_none(until),
        },
    }


def safe_ip(value):
    try:
        return str(ipaddress.ip_address(value)) if isinstance(value, str) else ""
    except ValueError:
        return ""


SAFE_ERROR_MESSAGES = frozenset({
    "Guest health probe timed out.",
    "Guest health probe failed.",
    "Guest egress route verification failed.",
    "Gateway is manually paused.",
    "VMBus credential load failed.",
    "Last job was rejected by the security airlock.",
    "Last queued job failed.",
    "Last queued job timed out.",
    "API connection interrupted; partial output preserved.",
    "Job stopped by operator; partial output preserved.",
    "The bridge reported an error.",
})


def safe_last_error(raw):
    if not raw:
        return ""
    if isinstance(raw, str):
        if raw in SAFE_ERROR_MESSAGES:
            return raw
        if raw.startswith("Guest health probe failed:") and "exceeded its deadline" in raw:
            return "Guest health probe timed out."
        if raw.startswith("Guest health probe failed:"):
            return "Guest health probe failed."
        if "does not have current matching proof" in raw or "gateway route is unavailable" in raw:
            return "Guest egress route verification failed."
        if "gateway is manually paused" in raw:
            return "Gateway is manually paused."
        if raw.startswith("Credential load failed:"):
            return "VMBus credential load failed."
        if raw.startswith("Airlock rejected"):
            return "Last job was rejected by the security airlock."
        if "could not complete or validate the guest job" in raw or "Queued job processing failed" in raw:
            return "Last queued job failed."
        if raw.startswith("Job timed out after") or raw.startswith("claude.exe timed out after"):
            return "Last queued job timed out."
        if "consecutive API connection errors" in raw or "ECONNRESET" in raw:
            return "API connection interrupted; partial output preserved."
        if "cancelled" in raw.lower() or "canceled" in raw.lower():
            return "Job stopped by operator; partial output preserved."
    return "The bridge reported an error."


def status_signature(path):
    try:
        reject_reparse_chain(path.absolute())
        mtime_ns = path.lstat().st_mtime_ns
    except (OSError, ValueError):
        mtime_ns = None
    status = as_dict(read_telemetry(path))
    updated_at = status.get("updated_at")
    sampled_at = parse_time(official_usage(status).get("sampled_at"))
    return mtime_ns, updated_at if isinstance(updated_at, str) else None, sampled_at


def valid_job_id(value):
    return isinstance(value, str) and JOB_ID_RE.fullmatch(value) is not None


def _identifier(value):
    return value.strip() if isinstance(value, str) and identifier(value.strip()) else ""


def _summary(value):
    return CONTROL_RE.sub("", SPACE_CONTROL_RE.sub(" ", value)).strip() if isinstance(value, str) else ""


def _tool_target(value):
    target = _event_summary(value)
    if target.startswith("/") and not target.startswith("//"):
        target = target.rstrip("/").rsplit("/", 1)[-1]
        if target in (".", "..") or ":" in target:
            return ""
    return target[:200]


def _preview_text(text):
    if not isinstance(text, str):
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)[-4000:]


def _workspace_path(path):
    if not isinstance(path, str):
        return ""
    path = re.sub(r"^(?:\./)+", "", path.replace("\\", "/"))
    if (not path or path == "." or len(path) > 260 or path.startswith("/") or ":" in path
            or ".." in path.split("/") or CONTROL_RE.search(path) or is_unsafe_path_str(path)):
        return ""
    return path


def _workspace_files(items):
    files = []
    if not isinstance(items, list):
        return files
    for item in items:
        path = _workspace_path(as_dict(item).get("path"))
        if not path:
            continue
        files.append({
            "path": path, "size_bytes": count(item.get("size_bytes")),
            "updated_at": timestamp_or_none(item.get("updated_at")),
        })
        if len(files) == 32:
            break
    return files


def _path_leaf(path):
    # Remove the device namespace before counting UNC server/share components.
    path = re.sub(rf"^{DEVICE_UNC}", "//", path)
    path = re.sub(rf"^(?:{DEVICE_PREFIX})?[A-Za-z]:[/\\]*", "", path).replace("\\", "/")
    parts = [part for part in path.split("/") if part]
    if not parts or (path.startswith("//") and len(parts) < 3):
        return ""
    leaf = parts[-1].split(":", 1)[0]  # Discard a quoted NTFS stream name.
    return "" if leaf in (".", "..") else leaf


def _bare_path_leaf(token):
    # Keep balanced filename brackets and return sentence punctuation to the caller.
    excess = {end: token.count(end) - token.count(start) for start, end in ("()", "[]", "{}")}
    end = len(token)
    while end:
        char = token[end - 1]
        if excess.get(char, 0) > 0:
            excess[char] -= 1
        elif char not in ",;'":
            break
        end -= 1
    return _path_leaf(token[:end]) + token[end:]


def _can_extend_path(text, start, end):
    if end == start or not text.startswith(" ", end) or text[end - 1] in "/\\,;":
        return False
    token = text[start:end]
    if any(token.count(close) > token.count(opening) for opening, close in ("()", "[]", "{}")):
        return False
    return not FILE_EXT_RE.search(token.replace("\\", "/").rsplit("/", 1)[-1])


def _bare_path_end(text, start, root_end):
    end = PATH_TOKEN_RE.match(text, root_end).end()
    scan_end = end
    pending_words = 0
    # Only commit spaces in a directory name once a later segment confirms it.
    while _can_extend_path(text, start, scan_end):
        word_start = scan_end + 1
        if word_start >= len(text) or PATH_WORD_STOP_RE.match(text, word_start):
            break
        raw_word = NONSPACE_RE.match(text, word_start).group()
        colon = raw_word.find(":")
        if "://" in raw_word or (colon >= 0 and not re.fullmatch(r"(?::\d+)+[,;'\])}]*", raw_word[colon:])):
            break
        word_end = PATH_TOKEN_RE.match(text, word_start).end()
        if word_end == word_start:
            break
        if re.search(r"[/\\][^/\\]", text[word_start:word_end]):
            end = word_end
            pending_words = 0
        else:
            pending_words += 1
            if pending_words > 5:
                break
        if word_end < word_start + len(raw_word):
            break
        scan_end = word_end
    return end


def _in_non_file_url(text, pos):
    ws_start = text.rfind(" ", 0, pos) + 1
    prefix = text[ws_start:pos]
    return "://" in prefix and not prefix.lstrip("([{'\"`").lower().startswith("file://")


def _scrub_paths(text):
    chunks = []
    pos = 0
    while match := EVENT_PATH_RE.search(text, pos):
        chunks.append(text[pos:match.start()])
        quoted = match["quoted"]
        if quoted:
            body = quoted[1:-1]
            if QUOTED_ROOT_RE.match(body) and not COMMAND_MARKER_RE.search(body):
                chunks.append(_path_leaf(body))
            else:
                chunks.append(quoted[0] + _scrub_paths(body) + quoted[-1])
            pos = match.end()
        else:
            switch = match["switch"] or ""
            start = match.start() + len(switch)
            if (match[0] == "//" or match[0].endswith(":")) and _in_non_file_url(text, start):
                chunks.append(text[start])
                pos = start + 1
                continue
            chunks.append(switch)
            pos = _bare_path_end(text, start, match.end())
            chunks.append(_bare_path_leaf(text[start:pos]))
        while nxt := NEXT_ROOT_RE.match(text, pos):
            start = nxt.start("root")
            if (nxt["root"] == "//" or nxt["root"].endswith(":")) and _in_non_file_url(text, start):
                break
            pos = _bare_path_end(text, start, nxt.end())
            chunks.append(nxt["sep"] + _bare_path_leaf(text[start:pos]))
    chunks.append(text[pos:])
    return "".join(chunks)


def _event_summary(value):
    # Reduce paths before the display limit can truncate the final component.
    text = _summary(value)
    summary = _scrub_paths(text)
    return re.sub(r" {2,}", " ", summary).strip() if summary != text else summary


def _recent_events(items):
    events = []
    if not isinstance(items, list):
        return events
    for item in reversed(items):
        summary = _event_summary(as_dict(item).get("summary"))
        if not summary:
            continue
        events.append({
            "at_ms": count(item.get("at_ms")), "kind": _identifier(item.get("kind"))[:32] or "event",
            "summary": summary[:160],
        })
        if len(events) == 12:
            break
    return events[::-1]


def _scalars(raw, fields):
    result = {}
    for key in fields:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, (list, dict)):
            # Keep field presence and error truthiness without retaining nested content.
            value = bool(value) if key in ("error", "last_error") else None
        result[key] = value
    return result


def _terminal_state(state, failed):
    if state in (None, ""):
        return "error" if failed else "completed"
    if state == "canceled":
        return "cancelled"
    return state if state in JOB_TERMINALS else "error"


def _is_restricted(raw):
    if raw.get("state") in RESTRICTED_STATES or raw.get("terminal_state") in RESTRICTED_STATES:
        return True
    meta = as_dict(raw.get("raw_cli_meta"))
    for value in (
        raw.get("error"), raw.get("stderr"), raw.get("diagnostic"),
        meta.get("stderr"), meta.get("diagnostic"), meta.get("error"),
    ):
        if isinstance(value, str):
            diagnostic = value[:16384]
            if ACCOUNT_RESTRICTED_RE.search(diagnostic) or POLICY_BLOCK_RE.search(diagnostic):
                return True
    return False


def _redact_restricted(raw):
    if not _is_restricted(raw):
        return raw
    redacted = {**raw, "live_preview_text": "", "partial_response_text": "", "partial_chars": 0, "session_id": None}
    if raw.get("active") is not True:
        redacted["terminal_state"] = "error"
    return redacted


def _model_id(value):
    if (isinstance(value, str) and re.fullmatch(r"[a-z0-9._\-\[\]]{1,64}", value)
            and not re.search(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}|luid|pci[._-]|slot[0-9]", value)):
        return value
    return None


def _job_fields(raw):
    """Project untrusted input before it can enter either sample cache."""
    raw = as_dict(raw)
    if raw.get("job_id") not in (None, "") and not valid_job_id(raw["job_id"]):
        return {}
    redacted = _redact_restricted(raw)
    fields = _scalars(redacted, JOB_FIELDS)
    if "model" in fields:
        model = fields["model"]
        fields["model"] = _model_id(model.strip() if isinstance(model, str) else None) or ""
    resolved_model = _model_id(redacted.get("resolved_model"))
    if resolved_model:
        fields["resolved_model"] = resolved_model
    if "error" in fields:
        fields["error"] = safe_last_error(fields["error"])
    if isinstance(raw.get("terminal_state"), (list, dict)):
        fields["terminal_state"] = "error"
    for key in ("live_preview_text", "partial_response_text"):
        if isinstance(fields.get(key), str):
            fields[key] = _preview_text(fields[key])
    if "active_tool_target" in raw:
        fields["active_tool_target"] = _tool_target(raw["active_tool_target"])
    if "workspace_files" in raw:
        fields["workspace_files"] = _workspace_files(raw["workspace_files"])
    if "recent_events" in raw:
        fields["recent_events"] = _recent_events(raw["recent_events"])
    return fields


def _status_fields(raw):
    raw = as_dict(raw)
    status = _scalars(raw, (
        "heartbeat_at", "heartbeat", "updated_at", "heartbeat_age_sec", "daemon", "daemon_stale",
        "daemon_healthy", "guest_claude_installed", "guest_claude_logged_in", "guest_exit_ip",
        "last_error", "active_job_id", "active_job_stage",
    ))
    if "last_error" in status:
        status["last_error"] = safe_last_error(status["last_error"])
    for key in ("queues", "quota", "official_usage", "local_guard"):
        if key in raw:
            status[key] = raw[key]
    status["active_job_progress"] = _job_fields(raw.get("active_job_progress"))
    return status


def _matching_progress(raw, job_id):
    raw = as_dict(raw)
    return raw if raw.get("job_id") in (None, "", job_id) else {}


def _read_job(path, *, metadata=False, progress_for=None):
    try:
        reject_reparse_chain(path.absolute())
        raw = read_json(path)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    if progress_for is not None and raw.get("job_id") not in (None, "", progress_for):
        return None
    return _scalars(raw, JOB_METADATA) if metadata else _job_fields(raw)


def _running_record(directories, job_id, *, metadata=False):
    filename = f"{job_id}.json" if metadata else f"{job_id}.progress.json"
    for directory in directories:
        record = _read_job(directory / "running" / filename, metadata=metadata,
                           progress_for=None if metadata else job_id)
        if record is not None:
            return record
    return {}


def _regular_file(path):
    reject_reparse_chain(path.absolute())
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _completed_files(outputs, changed_files):
    files = []
    for rel in changed_files:
        clean_rel = _workspace_path(rel)
        if not clean_rel or not _tool_target(rel):
            continue
        path = outputs / clean_rel
        size = 0
        try:
            # _regular_file rejects reparse points throughout the chain before resolution.
            if _regular_file(path) and path.resolve(strict=True).is_relative_to(outputs.resolve(strict=True)):
                size = path.lstat().st_size
        except (OSError, ValueError, RuntimeError):
            pass
        files.append({"path": clean_rel, "size_bytes": size})
        if len(files) == 32:
            break
    return files


def _latest_completed_job(directories):
    candidates = []
    for directory in directories:
        completed = directory / "completed"
        try:
            reject_reparse_chain(completed.absolute())
            candidates.extend(entry for entry in completed.iterdir() if valid_job_id(entry.name))
        except (OSError, ValueError):
            continue

    for entry in sorted(candidates, key=lambda path: path.name, reverse=True):
        result = entry / "result.json"
        try:
            if not _regular_file(result):
                continue
            raw = read_json(result)
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(raw, dict):
            break
    else:
        return None

    raw_state = raw.get("state")
    terminal = _terminal_state(raw_state, raw.get("error"))
    changed_files = raw.get("changed_files")
    if not isinstance(changed_files, list):
        changed_files = []
    mode = raw.get("mode")
    if mode not in ("ask", "code"):
        mode = "code" if changed_files else ""
    meta = as_dict(raw.get("raw_cli_meta"))
    resp = raw.get("response_text") if isinstance(raw.get("response_text"), str) else ""
    session_id = raw.get("session_id")
    if _is_restricted(raw):
        resp = ""
        session_id = None
        if raw.get("active") is not True:
            terminal = "error"
    return _job_fields({
        "active": False, "job_id": entry.name, "stage": "finished", "terminal_state": terminal,
        "phase": terminal if terminal in ("completed", "cancelled") else "error",
        "mode": mode, "project_slug": raw.get("project_slug"), "model": raw.get("model"),
        "resolved_model": raw.get("resolved_model") or meta.get("resolved_model"),
        "effort": raw.get("effort"), "session_id": session_id,
        "finished_at": raw.get("finished_at"), "updated_at": raw.get("finished_at"),
        "elapsed_ms": raw.get("duration_ms", meta.get("duration_ms", 0)),
        "turns_seen": meta.get("turns_seen", meta.get("num_turns", 0)),
        "api_retry_count": meta.get("api_retry_count", 0),
        "partial_chars": len(resp), "live_preview_kind": "text", "live_preview_text": _preview_text(resp),
        "workspace_files": _completed_files(entry / "outputs", changed_files),
        "error": raw.get("error"),
    })


def _cancel_marker(path):
    try:
        return _regular_file(path)
    except (ValueError, OSError):
        return False


def _nonnegative(value):
    return (type(value) is int or type(value) is float and math.isfinite(value)) and value >= 0


def _synthesize_job(config, status, now, metadata=None, progress=None):
    job_id = status["active_job_id"]
    job = {"model": config.get("default_model", ""), "stage": status.get("active_job_stage") or "running"}
    if metadata:
        job.update(metadata)
        job["started_at"] = metadata.get("created_at")
    job.update(_job_fields(_matching_progress(status.get("active_job_progress"), job_id)))
    job.update(_job_fields(_matching_progress(progress, job_id)))
    job.update(active=True, job_id=job_id)
    if "elapsed_ms" not in job:
        seconds = job.get("elapsed_sec")
        if not _nonnegative(seconds):
            start = parse_time(job.get("started_at"))
            seconds = now - start if start is not None and now is not None and now >= start else 0
        ms = seconds * 1000
        job["elapsed_ms"] = round(ms) if _nonnegative(ms) else 0
    return job


def _job_phase(raw, terminal):
    phase = raw.get("phase")
    if phase in JOB_PHASES:
        return phase
    if raw.get("active") is not True:
        return terminal if terminal in ("completed", "cancelled") else "error"
    tool = raw.get("last_tool")
    if tool in ("Write", "Edit", "MultiEdit") and raw.get("last_event_type") == "content_block_delta":
        return "writing_file"
    if tool:
        return "running_tool"
    return "streaming_text" if count(raw.get("partial_chars")) else "thinking"


def _render_job(config, status, raw, now, daemon_inactive):
    if not config["enabled"]:
        return None
    raw = as_dict(raw)
    current = status.get("active_job_id")
    if valid_job_id(current) and raw.get("job_id") != current:
        raw = _synthesize_job(config, status, now)
    if not valid_job_id(raw.get("job_id")):
        return None
    raw_active = raw.get("active") is True
    active = raw_active and not daemon_inactive
    stage = raw.get("stage")
    if stage not in JOB_STAGES:
        stage = status.get("active_job_stage") if raw_active else "finished"
        if stage not in JOB_STAGES:
            stage = "running"
    raw = _redact_restricted(raw)
    raw_state = raw.get("terminal_state")
    terminal = "" if active else _terminal_state(raw_state, raw_active or raw.get("error"))
    phase = "error" if terminal == "error" and raw_state not in (None, "") else _job_phase(raw, terminal)
    tool = raw.get("active_tool")
    if not tool and raw_active and raw.get("phase") not in JOB_PHASES:
        tool = raw.get("last_tool")
    effort = raw.get("effort")
    elapsed = raw.get("elapsed_ms")
    preview = raw.get("live_preview_text")
    preview = _preview_text(preview if isinstance(preview, str) else raw.get("partial_response_text"))
    kind = raw.get("live_preview_kind")
    if kind not in ("text", "tool_write", "thinking"):
        kind = "text" if preview else "thinking"
    return {
        "active": active, "job_id": raw["job_id"], "stage": stage,
        "mode": raw.get("mode") if raw.get("mode") in ("ask", "code") else "",
        "project_slug": _identifier(raw.get("project_slug")), "model": _model_id(raw.get("model")) or "",
        "resolved_model": _model_id(raw.get("resolved_model")),
        "effort": effort.strip() if isinstance(effort, str) and effort.strip() in EFFORT_LEVELS else "",
        "started_at": timestamp_or_none(raw.get("started_at")),
        "updated_at": timestamp_or_none(raw.get("updated_at")),
        "finished_at": timestamp_or_none(raw.get("finished_at")),
        "elapsed_ms": int(elapsed) if _nonnegative(elapsed) else 0,
        "session_id": _identifier(raw.get("session_id")) or None,
        "phase": phase,
        "turns_seen": count(raw.get("turns_seen", raw.get("turn"))),
        "stream_frames_seen": count(raw.get("stream_frames_seen")),
        "last_stream_at": timestamp_or_none(raw.get("last_stream_at")),
        "thinking_blocks_seen": count(raw.get("thinking_blocks_seen")),
        "active_tool": tool.strip() if isinstance(tool, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", tool.strip()) else "",
        "active_tool_target": _tool_target(raw.get("active_tool_target")),
        "tool_stream_bytes": count(raw.get("tool_stream_bytes")), "partial_chars": count(raw.get("partial_chars")),
        "api_retry_count": count(raw.get("api_retry_count")),
        "cancel_requested": raw.get("cancel_requested") is True or (active and raw.get("_cancel_marker") is True),
        "live_preview_kind": kind, "live_preview_text": preview,
        "workspace_files": _workspace_files(raw.get("workspace_files")),
        "recent_events": _recent_events(raw.get("recent_events")),
        "terminal_state": terminal, "error": safe_last_error(raw.get("error")),
    }


def bridge_snapshot(config, status=None, calls=None, breaker=None, sessions=None, *, now=None, live_job=None):
    return render_bridge(config, bridge_sample(status, calls, breaker, sessions, live_job), now=now)


def bridge_sample(status=None, calls=None, breaker=None, sessions=None, live_job=None):
    try:
        stamps = sorted(history_times(calls))
    except RecursionError:
        stamps = []
    return _status_fields(status), stamps, breaker, list(session_rows(sessions)), _job_fields(live_job) or None


def render_bridge(config, sample, *, now=None, effort=None):
    now = time() if now is None else now
    status, calls, breaker, sessions = sample[:4]
    live_job = sample[4] if len(sample) > 4 else None
    status = as_dict(status)
    breaker = as_dict(breaker)
    heartbeat = parse_time(status.get("heartbeat_at", status.get("heartbeat", status.get("updated_at"))))
    reported_age = status.get("heartbeat_age_sec")
    if heartbeat is not None:
        age = max(0, now - heartbeat)
    elif type(reported_age) in (float, int) and 0 <= reported_age <= 2**31:
        age = reported_age
    else:
        age = None
    stale = age is None or age > 90 or status.get("daemon_stale") is True
    daemon_stopped = status.get("daemon") in ("stopped", "offline", "error")
    enabled = config["enabled"]
    until = parse_time(breaker.get("until"))
    if until is None:
        until = parse_time(breaker.get("blocked_until"))
    tripped = breaker.get("tripped") is True and (until is None or until > now)
    queues = as_dict(status.get("queues"))
    raw_job_id = status.get("active_job_id")
    raw_job_stage = status.get("active_job_stage")
    active_job_id = raw_job_id if isinstance(raw_job_id, str) and raw_job_id else None
    active_job_stage = raw_job_stage if isinstance(raw_job_stage, str) and raw_job_stage else None
    effort_fields = {
        "default_effort": effort["default_effort"],
        "effort_source": effort["effort_source"],
        "effort_revision": effort["effort_revision"],
    } if effort is not None else {
        "default_effort": config.get("default_effort", "auto"),
        "effort_source": "unavailable" if enabled and config.get("config_path") else "studio",
        "effort_revision": None,
    }
    cooldown_bounds = effort.get("cooldown_bounds") if effort is not None else None
    return {
        "enabled": enabled,
        "daemon_healthy": enabled and not stale and not daemon_stopped and status.get("daemon_healthy", True) is True,
        "daemon_stale": enabled and stale,
        "heartbeat_age_sec": round(age or 0, 1),
        "heartbeat_at": iso_utc(heartbeat) if heartbeat is not None else None,
        "guest_claude_installed": status.get("guest_claude_installed") is True,
        "guest_claude_logged_in": status.get("guest_claude_logged_in") is True,
        "default_model": config["default_model"] if valid_default_model(config["default_model"]) else "opus",
        **effort_fields,
        "guest_exit_ip": safe_ip(status.get("guest_exit_ip")),
        "last_error": safe_last_error(status.get("last_error")),
        "active_job_id": active_job_id,
        "active_job_stage": active_job_stage,
        "live_job": _render_job(config, status, live_job, now, stale or daemon_stopped),
        "queues": {key: count(queues.get(key)) for key in ("queued", "running", "completed")},
        "quota": quota_snapshot(config["plan"], status, calls, now, cooldown_bounds=cooldown_bounds),
        "circuit_breaker": {
            "tripped": tripped,
            "reason": "Local guard is paused." if tripped else "",
            "until": iso_utc(until) if until is not None and tripped else None,
        },
        "sessions": [row.copy() for row in sessions],
    }


class BridgeAdapter:
    def __init__(self, config: dict, base: Path):
        self.config = config
        self.base = base
        self.root = base / config["root_dir"] if config["root_dir"] else None
        self._last_read = {}
        self._read_lock = Lock()
        self.cached_sample = None
        self.cached_effort = None
        self._effort_observation = None
        self._effort_revision = None

    @property
    def effort_bound(self):
        return bool(self.config["enabled"] and self.config.get("config_path"))

    def _observe_effort(self):
        value = self.config["config_path"]
        if not bridge_config_path(value):
            raise ValueError("Invalid Bridge config path.")
        path = (self.base / value).absolute()
        reject_reparse_chain(path)
        path = path.resolve(strict=True)
        # Installed executable configs always live under their instance's protected bin.
        if path.parent.name.casefold() == "bin":
            raise ValueError("Protected Bridge configuration.")
        before = path.stat()
        raw = read_json_bytes(path, MAX_CONFIG_BYTES)
        after = path.stat()
        identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_mode)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_mode) != identity:
            raise BackendError("CONFIG_CONFLICT", "The Bridge configuration changed while it was being read.")
        overrides = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(overrides, dict):
            raise ValueError("Invalid Bridge configuration.")
        config = config_from_overrides(overrides)
        locked = Path(config["host"]["locked_dir"]).resolve()
        if path.is_relative_to(locked) or after.st_nlink != 1:
            raise ValueError("Protected Bridge configuration.")
        writable = bool(after.st_mode & stat.S_IWRITE)
        if writable and os.name == "nt":
            import _winapi

            try:
                handle = _winapi.CreateFile(str(path), 0x2, 7, 0, _winapi.OPEN_EXISTING, 0x00300000, 0)
            except PermissionError as exc:
                if getattr(exc, "winerror", None) != 5:
                    raise
                writable = False
            else:
                _winapi.CloseHandle(handle)
        return (path, identity, raw, writable), overrides, config["policy"]

    def _read_effort(self):
        if not self.effort_bound:
            return None
        try:
            observed, _, policy = self._observe_effort()
        except (OSError, ValueError, BackendError, RecursionError, RuntimeError):
            self._effort_observation = self._effort_revision = None
            return None
        if observed != self._effort_observation:
            self._effort_observation, self._effort_revision = observed, uuid4().hex
        return {
            "default_effort": policy["default_effort"],
            "effort_source": "bridge",
            "effort_revision": self._effort_revision if observed[3] else None,
            "cooldown_bounds": (policy["cooldown_min_sec"], policy["cooldown_max_sec"]),
        }

    @staticmethod
    @contextmanager
    def _lock_effort(path):
        lock = path.with_name(f".{path.name}.effort.lock")
        reject_reparse_chain(lock)
        if os.name == "nt":
            import _winapi

            # CREATE_NEW keeps the lock exclusive. Windows removes it when the handle closes.
            create_new, delete_on_close, open_reparse_point, delete_access = 1, 0x04000000, 0x00300000, 0x00010000
            handle = _winapi.CreateFile(
                str(lock), _winapi.GENERIC_WRITE | delete_access, 0, 0, create_new,
                delete_on_close | open_reparse_point, 0,
            )
            try:
                yield
            finally:
                _winapi.CloseHandle(handle)
        else:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                yield
            finally:
                os.close(fd)
                lock.unlink()

    def update_effort(self, value, revision):
        if value not in EFFORT_LEVELS:
            raise BackendError("CONFIG_INVALID", "Invalid thinking effort.")
        try:
            observed, overrides, policy = self._observe_effort()
            previous = policy["default_effort"]
            path = observed[0]
            if not observed[3]:
                raise PermissionError
            if not revision or revision != self._effort_revision or observed != self._effort_observation:
                raise BackendError("CONFIG_CONFLICT", "The Bridge configuration changed. Refresh and try again.")
            if value == previous:
                return
            overrides.setdefault("policy", {})["default_effort"] = value
            config_from_overrides(overrides)

            def check_before_replace():
                if self._observe_effort()[0] != observed:
                    raise BackendError("CONFIG_CONFLICT", "The Bridge configuration changed. Refresh and try again.")
                # Windows may allow directory-level replacement of a file whose own ACL denies edits.
                with path.open("r+b"):
                    pass

            try:
                with self._lock_effort(path):
                    atomic_json(path, overrides, before_replace=check_before_replace)
            except FileExistsError:
                raise BackendError("CONFIG_CONFLICT", "Another Studio instance is saving the Bridge configuration.") from None
        except (OSError, ValueError, RecursionError, RuntimeError):
            raise BackendError("CONFIG_WRITE_FAILED", "The bound Bridge configuration is unavailable or read-only.") from None

    def _path(self, field, *, strict=False, propagate_sharing=False):
        value = self.config[field]
        if self.root is None or not value:
            return None
        try:
            if not bridge_file(value) or is_unsafe_path_str(self.config["root_dir"]):
                raise ValueError
            root = self.root.absolute()
            candidate = root / value
            reject_reparse_chain(candidate)
            root_resolved = root.resolve(strict=False)
            resolved = candidate.resolve(strict=False)
            if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
                raise ValueError
            return candidate
        except (OSError, ValueError, RuntimeError) as exc:
            if propagate_sharing and isinstance(exc, OSError) and is_sharing_error(exc):
                raise
            if strict:
                raise BackendError("CONFIG_INVALID", "Use a safe relative bridge state path inside bridge.root_dir.") from None
            return None

    @staticmethod
    def _writable(path):
        try:
            reject_reparse_chain(path)
            resolved = path.resolve(strict=False)
            protected = ("backend", "native", "config.example.json", "config.local.json")
            client_owned = resolved.parent.name.casefold() == "state" and resolved.name.casefold() in {
                "call_history.json", "client.lock", "client.transition.lock", "completion_seq.json",
                "settled_jobs.json", "last_call.json", "live_job.json",
            }
            if client_owned or path.is_dir() or any(resolved.is_relative_to(ROOT / name) for name in protected):
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            raise BackendError("CONFIG_INVALID", "Choose a safe, writable bridge state file.") from None

    def _read_sample(self, field):
        binding = self.root, self.config["root_dir"], self.config[field]
        with self._read_lock:
            previous_binding, previous_value = self._last_read.get(field, (None, None))
            if previous_binding != binding:
                self._last_read.pop(field, None)
                previous_value = None
            try:
                path = retry_sharing(self._path, field, propagate_sharing=True)
                value = read_json(path) if path is not None else None
                if field == "status_file":
                    value = _status_fields(value)
            except OSError as exc:
                if is_sharing_error(exc):
                    return previous_value
                value = None
            except (ValueError, RecursionError):
                value = None
            self._last_read[field] = binding, value
            return value

    def _jobs_dirs(self, state_dir):
        root = self.root.absolute()
        parent = state_dir.parent
        if parent != root and parent.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
            return (parent / "jobs", root / "jobs")
        return (root / "jobs",)

    def _live_job(self, status):
        status_path = self._path("status_file")
        if status_path is None:
            return None
        state_dir = status_path.parent
        live = _read_job(state_dir / "live_job.json")
        if not valid_job_id(as_dict(live).get("job_id")):
            live = None
        current = status.get("active_job_id")
        try:
            directories = self._jobs_dirs(state_dir)
        except (OSError, ValueError, RuntimeError):
            directories = ()
        if not live and not valid_job_id(current):
            return _latest_completed_job(directories)
        if valid_job_id(current):
            if not live or live["job_id"] != current:
                metadata = _running_record(directories, current, metadata=True)
                progress = _running_record(directories, current)
                live = _synthesize_job(self.config, status, time(), metadata, progress)
            else:
                missing = [key for key in ("mode", "project_slug", "model", "effort", "started_at")
                           if live.get(key) in (None, "")]
                if missing:
                    metadata = _running_record(directories, current, metadata=True)
                    progress = _matching_progress(status.get("active_job_progress"), current)
                    for key in missing:
                        source = "created_at" if key == "started_at" else key
                        live[key] = progress.get(key) or metadata.get(source)
        if live and live.get("active") is True:
            live["_cancel_marker"] = any(
                _cancel_marker(directory / "cancel" / f"{live['job_id']}.json") for directory in directories
            )
        return live

    def snapshot(self):
        if self.config["enabled"]:
            sample = bridge_sample(*(self._read_sample(field) for field in (
                "status_file", "call_history_file", "circuit_breaker_file", "sessions_file",
            )))
            self.cached_sample = (*sample[:4], self._live_job(sample[0]))
        else:
            self.cached_sample = bridge_sample()
        self.cached_effort = self._read_effort()
        return render_bridge(self.config, self.cached_sample, effort=self.cached_effort)

    def _state_path(self, field):
        path = self._path(field, strict=True)
        if not self.config["enabled"] or path is None:
            raise BackendError("CONFIG_INVALID", "Configure the bridge and its state file first.")
        if path.name.casefold() == "power_guard.json":
            raise BackendError("CONFIG_INVALID", "桥接状态文件配置无效。")
        self._writable(path)
        return path

    @staticmethod
    def _job_ids(directories, queue):
        ids = set()
        for directory in directories:
            folder = directory / queue
            reject_reparse_chain(folder.absolute())
            try:
                for entry in folder.iterdir():
                    if entry.suffix.lower() == ".json" and valid_job_id(entry.stem) and _regular_file(entry):
                        ids.add(entry.stem)
            except FileNotFoundError:
                continue
        return ids

    def _cancel_target(self, directories, job_id):
        running = self._job_ids(directories, "running")
        queued = self._job_ids(directories, "queued")
        current = self.snapshot()
        status = as_dict(self.cached_sample[0]) if self.cached_sample else {}
        inactive = current["daemon_stale"] or status.get("daemon") in ("stopped", "offline", "error")
        target = None
        candidates = queued.copy()
        if not inactive:
            candidates.update(running)
            live = as_dict(current["live_job"])
            if valid_job_id(current["active_job_id"]):
                target = current["active_job_id"]
            elif live.get("active") is True:
                target = live["job_id"]
            if target:
                candidates.add(target)
            elif len(running) == 1:
                target = next(iter(running))
        if job_id is not None and candidates:
            if job_id not in candidates:
                raise BackendError("NO_ACTIVE_JOB", "该任务已结束或不存在。")
            return job_id
        if target is not None:
            return target
        if len(candidates) == 1:
            return next(iter(candidates))
        raise BackendError("NO_ACTIVE_JOB", "当前没有正在执行的桥接任务。")

    def _request_cancel(self, jobs, target):
        cancel_dir = jobs / "cancel"
        path = cancel_dir / f"{target}.json"
        reject_reparse_chain(jobs.absolute())
        reject_reparse_chain(cancel_dir.absolute())
        if cancel_dir.exists() and not cancel_dir.is_dir():
            raise NotADirectoryError
        reject_reparse_chain(path.absolute())
        if path.exists() and not _regular_file(path):
            raise OSError
        self._writable(path)
        cancel_dir.mkdir(parents=True, exist_ok=True)
        atomic_json(path, {"job_id": target, "requested_at": iso_utc(), "source": "studio_ui"})

    def cancel_job(self, job_id: str | None = None) -> dict:
        status_path = self._state_path("status_file")
        if job_id is not None and not valid_job_id(job_id):
            raise BackendError("INVALID_PAYLOAD", "The job_id field has an invalid value.")
        try:
            root = self.root.absolute().resolve(strict=False)
            directories = self._jobs_dirs(status_path.parent)
            for directory in directories:
                reject_reparse_chain(directory.absolute())
                if not directory.resolve(strict=False).is_relative_to(root):
                    raise ValueError
            jobs = directories[0] if directories[0].exists() else directories[-1]
            target = self._cancel_target(directories, job_id)
            self._request_cancel(jobs, target)
        except (ValueError, RuntimeError):
            raise BackendError("CONFIG_INVALID", "Choose a safe, writable bridge state file.") from None
        except OSError:
            raise BackendError("CANCEL_FAILED", "无法写入取消请求文件，请检查桥接目录权限。") from None
        return self.snapshot()

    @staticmethod
    @contextmanager
    def _lock_state_transition(state_dir: Path, *, timeout=0.0):
        lock = state_dir / "client.transition.lock"
        reject_reparse_chain(lock.absolute())
        state_dir.mkdir(parents=True, exist_ok=True)
        try:
            existing = lock.lstat()
        except FileNotFoundError:
            existing = None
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
                str(lock), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 3, 0, 4, 0x00300000, 0,
            )
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
            except OSError:
                _winapi.CloseHandle(handle)
                raise

            def acquire():
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

            def release():
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)

            def acquire():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(fd, fcntl.LOCK_UN)

        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("Unsafe Bridge transition lock.")
            deadline = monotonic() + timeout
            while True:
                try:
                    acquire()
                    break
                except OSError:
                    if monotonic() >= deadline:
                        raise BackendError("CONFIG_CONFLICT", "Another process holds the Bridge session lock.") from None
                    sleep(0.025)
            try:
                yield
            finally:
                release()
        finally:
            os.close(fd)

    @staticmethod
    def _quota_refresh_ack_state(status_path: Path, req_stamp: str, *, req_time: float | None = None) -> str | None:
        _ = req_time
        status = as_dict(read_telemetry(status_path))
        ack = as_dict(status.get("quota_refresh_ack"))
        if ack.get("requested_at") == req_stamp:
            state = ack.get("state")
            if isinstance(state, str) and state in ("sampled", "deferred", "failed"):
                return state
            return "failed"
        return None

    @staticmethod
    def _process_identity(pid: int) -> tuple[bool | None, int | None]:
        if os.name != "nt":
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False, None
            except OSError:
                return None, None
            return True, None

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
        handle = kernel.OpenProcess(0x101000, False, pid)
        if not handle:
            return (False if ctypes.get_last_error() == 87 else None), None
        try:
            created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, kernel_time, user_time))):
                return None, None
            wait = kernel.WaitForSingleObject(handle, 0)
            if wait != 258:
                return (False if wait == 0 else None), None
            return True, (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            kernel.CloseHandle(handle)

    @classmethod
    def _client_lock_active(cls, lock_path: Path) -> bool:
        try:
            reject_reparse_chain(lock_path)
            info = lock_path.lstat()
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
        try:
            raw = read_json_bytes(lock_path, 4096)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True
        if not raw:
            return time() - info.st_mtime_ns / 1e9 < 10.0
        try:
            record = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            return True
        if not isinstance(record, dict):
            return True
        pid = record.get("pid")
        if type(pid) is not int or not 0 < pid <= 2**31 - 1:
            return True
        live, creation = cls._process_identity(pid)
        if live is False:
            return False
        if live is None:
            return True
        recorded = record.get("process_creation_time_100ns")
        if creation is not None and type(recorded) is int and recorded > 0:
            return creation == recorded
        return True

    @staticmethod
    def _dir_has_json_fail_closed(directory: Path) -> bool:
        try:
            reject_reparse_chain(directory)
            info = directory.lstat()
        except FileNotFoundError:
            return False
        except (OSError, ValueError, RuntimeError):
            return True
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
        try:
            for entry in directory.iterdir():
                if entry.suffix.lower() == ".json":
                    if is_unsafe_path_str(entry.name):
                        return True
                    reject_reparse_chain(entry)
                    entry_info = entry.lstat()
                    if stat.S_ISREG(entry_info.st_mode):
                        return True
        except (OSError, ValueError, RuntimeError):
            return True
        return False

    def has_running_jobs(self) -> bool:
        if self.root is None or not self.config.get("enabled") or is_unsafe_path_str(self.config["root_dir"]):
            return False
        root = self.root.absolute()
        candidates = [root / "jobs" / "running", root / "running"]
        status_rel = self.config.get("status_file")
        if status_rel and bridge_file(status_rel):
            state_dir = (root / status_rel).parent
            candidates.extend((state_dir.parent / "jobs" / "running", state_dir / "running"))
        seen = set()
        for running_dir in candidates:
            key = str(running_dir)
            if key in seen:
                continue
            seen.add(key)
            if self._dir_has_json_fail_closed(running_dir):
                return True
        return False

    @staticmethod
    def _power_record(path):
        reject_reparse_chain(path)
        try:
            record = read_json(path)
        except FileNotFoundError:
            return {}
        if not isinstance(record, dict):
            raise ValueError
        return record

    def _has_terminal_result(self, directories, job_id):
        if not valid_job_id(job_id):
            return False
        for jobs in directories:
            result = self._power_record(jobs / "completed" / job_id / "result.json")
            if (result.get("job_id") == job_id and result.get("state") in
                    JOB_TERMINALS + RESTRICTED_STATES + ("rejected", "auth_required", "canceled")):
                return True
        return False

    def _assert_idle_for_power(self, status_path):
        # Inspect raw evidence, including detached jobs hidden by stale UI telemetry.
        state = status_path.parent
        busy = BackendError("ACTION_BUSY", POWER_BUSY)
        if self._client_lock_active(state / "client.lock"):
            raise busy
        directories = self._jobs_dirs(state)
        # A claim moves queued -> running atomically. Always scan the source first.
        for jobs in directories:
            if self._dir_has_json_fail_closed(jobs / "queued"):
                raise busy
        for jobs in directories:
            running = jobs / "running"
            reject_reparse_chain(running)
            try:
                entries = list(running.iterdir())
            except FileNotFoundError:
                continue
            for entry in entries:
                if entry.suffix.lower() != ".json":
                    continue
                if (not entry.name.endswith(".progress.json") or not _regular_file(entry)
                        or not self._has_terminal_result((jobs,), entry.name.removesuffix(".progress.json"))):
                    raise busy

        live = self._power_record(state / "live_job.json")
        if live.get("active") and not self._has_terminal_result(directories, live.get("job_id")):
            raise busy
        status = self._power_record(status_path)
        active = status.get("active_job_id")
        if active and not self._has_terminal_result(directories, active):
            raise busy
        heartbeat = parse_time(status.get("heartbeat_at", status.get("heartbeat", status.get("updated_at"))))
        age = time() - heartbeat if heartbeat is not None else status.get("heartbeat_age_sec")
        if type(age) in (int, float) and age <= 90 and status.get("daemon_stale") is not True:
            queues = status.get("queues", {})
            if not isinstance(queues, dict) or queues.get("queued") or queues.get("running"):
                raise busy

    def _cancel_for_power(self, state):
        # New submissions are fenced. Never wait for acknowledgement or remove client.lock.
        for jobs in self._jobs_dirs(state):
            for queue in ("queued", "running"):
                try:
                    targets = self._job_ids((jobs,), queue)
                    for target in targets:
                        self._request_cancel(jobs, target)
                except (OSError, ValueError, RuntimeError, BackendError):
                    if queue == "queued":
                        raise BackendError("CANCEL_FAILED", "无法取消排队任务，已暂停关机。") from None

    @contextmanager
    def hold_power_guard(self, action, *, force=False):
        if not self.config["enabled"]:
            raise BackendError("CONFIG_INVALID", "Configure the bridge and its state file first.")
        token = uuid4().hex
        busy = BackendError("ACTION_BUSY", "桥接状态正忙或无法核实，请稍后重试。")
        try:
            status = self._state_path("status_file")
            state = status.parent
            path = state / "power_guard.json"
            self._writable(path)
            if not force:
                self._assert_idle_for_power(status)
            with self._lock_state_transition(state):
                previous = _read_power_guard(state)
                if previous["active"] or previous["generation"] == 2**63 - 1:
                    raise busy
                if not force:
                    self._assert_idle_for_power(status)
                generation = previous["generation"] + 1
                pid = os.getpid()
                marker = {"schema_version": 1, "generation": generation, "active": True,
                          "action": action, "owner_token": token, "owner_pid": pid,
                          "process_creation_time_100ns": self._process_identity(pid)[1],
                          "expires_at": int(time()) + POWER_GUARD_TTL}
                atomic_json(path, marker)
        except BackendError as exc:
            if exc.code == "ACTION_BUSY":
                raise
            raise busy from None
        except (OSError, ValueError, RuntimeError):
            raise busy from None

        def recheck():
            try:
                if _read_power_guard(state) != marker:
                    raise busy
                if not force:
                    self._assert_idle_for_power(status)
            except (OSError, ValueError, RuntimeError):
                raise busy from None

        try:
            if force:
                self._cancel_for_power(state)
            yield recheck
        finally:
            # Keep the generation as a fence for submissions staged before this stop.
            with self._lock_state_transition(state, timeout=2.0):
                current = _read_power_guard(state)
                if current.get("owner_token") == token and current["generation"] == generation:
                    atomic_json(path, {"schema_version": 1, "generation": generation, "active": False})

    def hold_restart_guard(self):
        return self.hold_power_guard("restart")

    def _begin_quota_refresh(self):
        status_path = self._state_path("status_file")
        request_path = status_path.parent / "quota_refresh_request.json"
        self._writable(request_path)
        before_sig = status_signature(status_path)
        req_stamp = iso_utc()
        req_time = parse_time(req_stamp)
        self._write(request_path, {"requested_at": req_stamp})
        return status_path, before_sig, req_stamp, req_time

    def _wait_quota_refresh(
        self,
        status_path: Path,
        before_sig,
        req_stamp: str,
        *,
        req_time: float | None = None,
        timeout_sec=2.5,
        poll_interval_sec=0.15,
        monotonic_fn=None,
        sleep_fn=None,
        should_abort=None,
    ) -> str:
        _ = before_sig  # Preserved in signature for internal call parity.
        if req_time is None:
            req_time = parse_time(req_stamp)
        clock = monotonic if monotonic_fn is None else monotonic_fn
        waiter = sleep if sleep_fn is None else sleep_fn
        if timeout_sec <= 0:
            return self._quota_refresh_ack_state(status_path, req_stamp, req_time=req_time) or "timeout"
        deadline = clock() + timeout_sec
        while (remaining := deadline - clock()) > 0:
            delay = min(poll_interval_sec, remaining)
            if delay > 0:
                waiter(delay)
            if should_abort is not None:
                should_abort()
            ack_state = self._quota_refresh_ack_state(status_path, req_stamp, req_time=req_time)
            if ack_state is not None:
                return ack_state
        return self._quota_refresh_ack_state(status_path, req_stamp, req_time=req_time) or "timeout"

    def refresh_quota(
        self,
        *,
        timeout_sec=2.5,
        poll_interval_sec=0.15,
        monotonic_fn=None,
        sleep_fn=None,
        should_abort=None,
    ):
        status_path, before_sig, req_stamp, req_time = self._begin_quota_refresh()
        ack_state = self._wait_quota_refresh(
            status_path,
            before_sig,
            req_stamp,
            req_time=req_time,
            timeout_sec=timeout_sec,
            poll_interval_sec=poll_interval_sec,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
            should_abort=should_abort,
        )
        result = self.snapshot()
        result["quota_refresh_state"] = ack_state
        return result

    @contextmanager
    def _reset_state(self, field):
        path = self._state_path(field)
        try:
            with self._lock_state_transition(path.parent, timeout=2.0):
                raw = _strict_json(path, allow_list=field == "sessions_file")
                yield path, raw if raw is not None else {}
        except (ToolExecutionError, OSError, ValueError, RecursionError) as exc:
            raise BackendError("CONFIG_CONFLICT", "Bridge state could not be verified. Refresh and try again.") from exc

    def reset_breaker(self):
        with self._reset_state("circuit_breaker_file") as (path, breaker):
            head = _published_head(path.parent)
            boundary = max(_breaker_boundary(breaker), head[0] if head else 0)
            self._write(path, _cleared_breaker(boundary, "manual_reset"))

    def reset_session(self, slug):
        with self._reset_state("sessions_file") as (path, raw):
            collection, wrapper = session_collection(raw)
            envelope = dict(raw) if wrapper else {}
            if not wrapper and isinstance(raw, dict) and (
                type(raw.get("version")) is int or type(raw.get("schema_version")) is int
            ):
                raise BackendError("CONFIG_CONFLICT", "Invalid Bridge session state.")
            seq, generations = _reset_metadata(envelope)
            if isinstance(collection, dict):
                if slug != "*" and slug not in collection:
                    raise BackendError("NOT_FOUND", "The bridge session was not found.")
                remaining = {} if slug == "*" else {key: entry for key, entry in collection.items() if key != slug}
            else:
                remaining = [] if slug == "*" else [entry for entry in collection if as_dict(entry).get("slug") != slug]
                if slug != "*" and len(remaining) == len(collection):
                    raise BackendError("NOT_FOUND", "The bridge session was not found.")
            if not wrapper and isinstance(remaining, dict):
                # A flat map may include timestamps alongside its actual projects.
                entry = remaining.get("updated_at")
                sid = entry if isinstance(entry, str) else as_dict(entry).get("session_id", as_dict(entry).get("id"))
                if not (isinstance(sid, str) and SESSION_UUID.fullmatch(sid.strip())):
                    remaining.pop("updated_at", None)
            seq = _counter(seq + 1)
            generations = {} if slug == "*" else dict(generations)
            generations[slug] = seq
            envelope.update(schema_version=1, reset_seq=seq, reset_generations=generations, sessions=remaining)
            self._write(path, envelope)

    @staticmethod
    def _write(path, value):
        try:
            atomic_json(path, value)
        except (OSError, ValueError) as exc:
            raise BackendError("COMMAND_FAILED", "The bridge state could not be saved.") from exc
