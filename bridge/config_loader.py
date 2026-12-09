"""Resolve local bridge settings using only the Python standard library."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_BRIDGE_ROOT = Path(__file__).resolve().parent
LOCAL_CONFIG_NAME = "bridge.config.local.json"
DEFAULT_CONFIG: dict[str, Any] = {
    "vm": {
        "name": "Claude-Sandbox-VM",
        "id": "",
        "guest_computer_name": "WORKSTATION-01",
        "guest_username": "ClaudeUser",
        "guest_profile_dir": r"C:\Users\ClaudeUser",
        "guest_work_root": r"C:\CCWork",
    },
    "host": {
        "bridge_root": "",
        "locked_dir": r"C:\ProgramData\ClaudeVM-Bridge",
        "credential_xml": r"C:\ProgramData\ClaudeVM-Bridge\guest-cred.xml",
        "daemon_task_name": "ClaudeVM-Bridge",
        "python_exe": "",
    },
    "gateway": {
        "enabled": False,
        "task_name": "VM-Gateway-Task",
        "status_file": r"C:\ProgramData\ClaudeVM-Network\status.json",
        "paused_file": r"C:\ProgramData\ClaudeVM-Network\paused",
        "expected_exit_ip": "",
        "probe_ports": [
            {"host": "127.0.0.1", "port": 1080},
            {"host": "172.16.0.1", "port": 8080},
        ],
    },
    "airlock": {
        "extra_forbidden_terms": [],
        "extra_forbidden_ips": [],
        "auto_protect_host_env": True,
    },
    "policy": {
        "default_model": "opus",
        "cooldown_min_sec": 20,
        "cooldown_max_sec": 35,
        "budget_1h_max": 12,
        "budget_5h_max": 30,
    },
}


def _merge(defaults: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    merged = deepcopy(dict(defaults))
    for key, value in overrides.items():
        if isinstance(defaults.get(key), Mapping):
            if not isinstance(value, Mapping):
                raise ValueError(f"Configuration section {key!r} must be an object")
            merged[key] = _merge(defaults[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def load_config(
    config_path: Path | str | None = None,
    *,
    bridge_root: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load local overrides and return settings with an absolute host.bridge_root.

    Relative host.bridge_root values are relative to the selected config file.
    A missing config uses defaults. Invalid JSON and unreadable files raise.
    """
    env = os.environ if env is None else env
    env_root = env.get("CLAUDE_VM_BRIDGE_ROOT", "").strip()
    lookup_root = Path(env_root or bridge_root or DEFAULT_BRIDGE_ROOT).expanduser().resolve()
    selected = config_path or env.get("CLAUDE_VM_BRIDGE_CONFIG", "").strip()
    path = Path(selected).expanduser().absolute() if selected else lookup_root / LOCAL_CONFIG_NAME

    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raw = None
    overrides = {} if raw is None else json.loads(raw)
    if not isinstance(overrides, dict):
        raise ValueError(f"Bridge configuration must be a JSON object: {path}")

    config = _merge(DEFAULT_CONFIG, overrides)
    configured_root = config["host"]["bridge_root"]
    if not isinstance(configured_root, str):
        raise ValueError("host.bridge_root must be a string")
    root = lookup_root
    if not env_root:
        if configured_root.strip():
            root = path.parent / Path(configured_root.strip()).expanduser()
        elif raw is not None:
            root = path.parent
    config["host"]["bridge_root"] = str(root.resolve())
    return config
