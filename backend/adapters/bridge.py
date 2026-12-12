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

from ..common import (
    ROOT, BackendError, as_dict, atomic_json, count, is_unsafe_path_str, iso_utc, parse_time, read_json_bytes,
    is_sharing_error, read_json, read_telemetry, reject_reparse_chain, retry_sharing, timestamp_or_none,
)
from ..config_store import bridge_config_path, bridge_file, identifier, secret_key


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


def session_collection(raw):
    if isinstance(raw, dict) and isinstance(raw.get("sessions"), (dict, list)):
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


def safe_last_error(raw):
    if not raw:
        return ""
    if isinstance(raw, str):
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
        if raw.startswith("Job timed out after"):
            return "Last queued job timed out."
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


def bridge_snapshot(config, status=None, calls=None, breaker=None, sessions=None, *, now=None):
    return render_bridge(config, bridge_sample(status, calls, breaker, sessions), now=now)


def bridge_sample(status=None, calls=None, breaker=None, sessions=None):
    try:
        stamps = sorted(history_times(calls))
    except RecursionError:
        stamps = []
    return status, stamps, breaker, list(session_rows(sessions))


def render_bridge(config, sample, *, now=None, effort=None):
    now = time() if now is None else now
    status, calls, breaker, sessions = sample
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
    stale = age is None or age > 60 or status.get("daemon_stale") is True
    daemon_stopped = status.get("daemon") in ("stopped", "offline", "error")
    enabled = config["enabled"]
    until = parse_time(breaker.get("until"))
    tripped = breaker.get("tripped") is True and (until is None or until > now)
    queues = as_dict(status.get("queues"))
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
        "default_model": config["default_model"],
        **effort_fields,
        "guest_exit_ip": safe_ip(status.get("guest_exit_ip")),
        "last_error": safe_last_error(status.get("last_error")),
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
                "call_history.json", "client.lock", "client.transition.lock",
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
            except OSError as exc:
                if is_sharing_error(exc):
                    return previous_value
                value = None
            except (ValueError, RecursionError):
                value = None
            self._last_read[field] = binding, value
            return value

    def snapshot(self):
        self.cached_sample = bridge_sample(*(self._read_sample(field) for field in (
            "status_file", "call_history_file", "circuit_breaker_file", "sessions_file",
        ))) if self.config["enabled"] else bridge_sample()
        self.cached_effort = self._read_effort()
        return render_bridge(self.config, self.cached_sample, effort=self.cached_effort)

    def _state_path(self, field):
        path = self._path(field, strict=True)
        if not self.config["enabled"] or path is None:
            raise BackendError("CONFIG_INVALID", "Configure the bridge and its state file first.")
        self._writable(path)
        return path

    def refresh_quota(self, *, timeout_sec=2.5, poll_interval_sec=0.15, monotonic_fn=None, sleep_fn=None):
        status_path = self._state_path("status_file")
        request_path = status_path.parent / "quota_refresh_request.json"
        self._writable(request_path)

        before_sig = status_signature(status_path)
        self._write(request_path, {"requested_at": iso_utc()})

        clock = monotonic if monotonic_fn is None else monotonic_fn
        waiter = sleep if sleep_fn is None else sleep_fn
        if timeout_sec > 0:
            deadline = clock() + timeout_sec
            while (remaining := deadline - clock()) > 0:
                delay = min(poll_interval_sec, remaining)
                if delay > 0:
                    waiter(delay)
                if status_signature(status_path) != before_sig:
                    break
        return self.snapshot()

    def reset_breaker(self):
        path = self._state_path("circuit_breaker_file")
        self._write(path, {"tripped": False, "reason": "", "until": None})

    def reset_session(self, slug):
        path = self._state_path("sessions_file")
        raw = read_telemetry(path)
        collection, wrapper = session_collection(raw)
        if isinstance(collection, dict):
            if slug != "*" and slug not in collection:
                raise BackendError("NOT_FOUND", "The bridge session was not found.")
            remaining = {} if slug == "*" else {key: entry for key, entry in collection.items() if key != slug}
        else:
            remaining = [] if slug == "*" else [entry for entry in collection if as_dict(entry).get("slug") != slug]
            if slug != "*" and len(remaining) == len(collection):
                raise BackendError("NOT_FOUND", "The bridge session was not found.")
        self._write(path, {**raw, wrapper: remaining} if wrapper is not None else remaining)

    @staticmethod
    def _write(path, value):
        try:
            atomic_json(path, value)
        except (OSError, ValueError) as exc:
            raise BackendError("COMMAND_FAILED", "The bridge state could not be saved.") from exc
