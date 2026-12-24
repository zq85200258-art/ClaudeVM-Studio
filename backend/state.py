"""Shared snapshot shape for live and mock backends."""

from copy import deepcopy
from uuid import uuid4

from .adapters.bridge import bridge_snapshot
from .adapters.egress import network_snapshot
from .adapters.hyperv import vm_snapshot
from .adapters.services import service_snapshot
from .common import BackendError, parse_time


SECTIONS = ("mode", "profile_name", "vm", "network", "bridge", "companion_services", "config_summary")
CURSOR_KEYS = {"snapshot_epoch", "snapshot_rev", "revisions"}
MAX_SAFE_INTEGER = (1 << 53) - 1


def _safe_revision(value):
    return type(value) in (int, float) and 0 <= value <= MAX_SAFE_INTEGER and int(value) == value


def _semantic(section, value):
    if section == "vm":
        return {**value, "uptime_sec": 0}
    if section == "bridge":
        quota = value["quota"]
        guard = quota["local_guard"]
        return {
            **value, "heartbeat_age_sec": 0,
            "quota": {
                **quota,
                "local_guard": {**guard, "cooldown_remaining_sec": guard["cooldown_remaining_sec"] > 0},
            },
        }
    return value


class SnapshotState:
    """Publish snapshot sections and their stamps under the owning backend's lock."""

    def __init__(self, values):
        self.values = values
        self.epoch = uuid4().hex
        self.rev = 0
        self.revisions = dict.fromkeys(SECTIONS, 0)

    def require_epoch(self, expected):
        if expected != self.epoch:
            raise BackendError("PROFILE_CHANGED", "The active profile changed. Refresh and try again.")

    def commit(self, **values):
        changed = False
        for section, value in values.items():
            if _semantic(section, self.values[section]) != _semantic(section, value):
                self.revisions[section] += 1
                changed = True
        self.values.update(values)
        if changed:
            self.rev += 1

    def _compatible(self, cursor):
        if not isinstance(cursor, dict) or cursor.keys() != CURSOR_KEYS or cursor["snapshot_epoch"] != self.epoch:
            return False
        rev, sections = cursor["snapshot_rev"], cursor["revisions"]
        if not _safe_revision(rev) or rev > self.rev or not isinstance(sections, dict) or sections.keys() != self.revisions.keys():
            return False
        if any(not _safe_revision(value) or value > self.revisions[key] for key, value in sections.items()):
            return False
        elapsed = self.rev - rev
        differences = [self.revisions[key] - sections[key] for key in SECTIONS]
        return max(sections.values()) <= rev <= sum(sections.values()) and max(differences) <= elapsed <= sum(differences)

    def read(self, cursor, *, now):
        stamp = {"snapshot_epoch": self.epoch, "snapshot_rev": self.rev, "revisions": self.revisions.copy()}
        delta = cursor is not None and self._compatible(cursor)
        sections = (key for key in SECTIONS if not delta or cursor["revisions"][key] != self.revisions[key])
        values = {key: deepcopy(self.values[key]) for key in sections}
        if "vm" in values:
            vm = values["vm"]
            start = parse_time(vm["uptime_started_at"])
            if vm["state"] == "Running" and start is not None:
                vm["uptime_sec"] = max(0, int(now - start))
        if delta:
            return {"full": False, **stamp, "changed": values}
        full = {**values, **stamp}
        return full if cursor is None else {"full": True, "snapshot": full}


def validate_compute(vm, cpu_count, fixed_memory_mb, gpu_vram_percent=None):
    if cpu_count is None and fixed_memory_mb is None and gpu_vram_percent is None:
        raise BackendError("INVALID_PAYLOAD", "Select at least one compute preset.")
    for value, key in ((cpu_count, "cpu_presets"), (fixed_memory_mb, "fixed_memory_presets_mb"),
                       (gpu_vram_percent, "gpu_vram_presets_pct")):
        if value is not None and (type(value) is not int or value not in vm[key]):
            raise BackendError("INVALID_PAYLOAD", "Select a preset from the active profile.")


def snapshot_for(config, path, mode):
    ui = config["ui"]
    return {
        "mode": mode,
        "profile_name": config["profile_name"],
        "vm": vm_snapshot(config["vm"]),
        "network": network_snapshot(config["network"]),
        "bridge": bridge_snapshot(config["bridge"]),
        "companion_services": [service_snapshot(service) for service in config["companion_services"]],
        "config_summary": {
            "config_path": str(path),
            "theme": ui["theme"],
            "language": ui["language"],
            "poll_interval_ms": ui["poll_interval_ms"],
            "gpu_vram_presets_pct": config["vm"]["gpu_vram_presets_pct"],
            "cpu_presets": config["vm"]["cpu_presets"],
            "fixed_memory_presets_mb": config["vm"]["fixed_memory_presets_mb"],
            "memory_presets_mb": config["vm"]["memory_presets_mb"],
        },
    }


def with_rdp(vm, status):
    state = {0: "disconnected", 1: "connected", 2: "connecting"}.get(status["connection_state"], "error")
    return {
        **vm,
        "rdp_state": state,
        "rdp_resolution": status["resolution"],
        "rdp_status_text": status["status_text"],
    }


def connect_result(status):
    connected = status["connection_state"] == 1
    return {
        "status": "connected" if connected else "connecting",
        "message": "Remote Desktop connected." if connected else "Connecting to Remote Desktop.",
    }
