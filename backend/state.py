"""Shared snapshot shape for live and mock backends."""

from .adapters.bridge import bridge_snapshot
from .adapters.egress import network_snapshot
from .adapters.hyperv import vm_snapshot
from .adapters.services import service_snapshot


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
