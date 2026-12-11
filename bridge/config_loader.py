"""Resolve local bridge settings using only the Python standard library."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import ipaddress
import json
import re
import stat
import sys
import os
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import UUID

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
    "guest_sampling": {"usage_interval_sec": 300, "health_interval_sec": 1200},
    "retention": {
        "max_completed_jobs": 100,
        "max_completed_age_days": 14,
        "max_completed_total_mb": 256,
        "stale_staged_age_hours": 24,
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


MAX_CONFIG_BYTES = 256 * 1024
DEVICE_NAME = r"(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³])"


def task_parts(name: str) -> tuple[str, str]:
    if not isinstance(name, str):
        raise ValueError("Expected an exact task path")
    parts = name.removeprefix("\\").split("\\")
    if any(
        not part or part != part.strip() or part.endswith(".")
        or re.search(r'[\x00-\x1f\x7f/*?\[\]:"<>|]', part)
        for part in parts
    ):
        raise ValueError("Expected an exact task path")
    return "\\".join(("", *parts[:-1], "")), parts[-1]


def safe_path(value, *, absolute=False):
    if not isinstance(value, str) or re.search(r'[\x00-\x1f\x7f*?"<>|]', value):
        return False
    path = PureWindowsPath(value)
    if path.drive and not re.fullmatch(r"[A-Za-z]:", path.drive):
        return False
    if path.drive and not path.root or value.startswith(("\\\\", "//")):
        return False
    if absolute and not path.is_absolute():
        return False
    tail = value[2:] if path.drive else value
    return ":" not in tail and all(
        part in ("", ".", "..") or (
            not part.endswith((" ", ".")) and not re.fullmatch(DEVICE_NAME, part.split(".")[0].rstrip(), re.I)
        )
        for part in re.split(r"[/\\]", tail)
    )


def reject_reparse_chain(path: Path) -> None:
    for section in reversed((path, *path.parents)):
        try:
            info = section.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x0400:
            raise ValueError("Reparse points are forbidden")


def _validate_types(config, schema, location=""):
    if not isinstance(config, dict) or config.keys() != schema.keys():
        raise ValueError(f"Invalid Bridge fields at {location or 'root'}")
    for field, example in schema.items():
        name = f"{location}.{field}" if location else field
        value = config[field]
        if type(value) is not type(example):
            raise ValueError(f"Invalid Bridge value at {name}")
        if isinstance(example, dict):
            _validate_types(value, example, name)
        elif isinstance(value, str) and re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError(f"Invalid Bridge string at {name}")


def validate_config(config, *, installed=False):
    _validate_types(config, DEFAULT_CONFIG)
    vm, host, gateway = (config[key] for key in ("vm", "host", "gateway"))
    task_parts(host["daemon_task_name"])
    if gateway["task_name"] or gateway["enabled"]:
        task_parts(gateway["task_name"])
    if vm["name"] != vm["name"].strip() or re.search(r"[*?\[\]]", vm["name"]) or not (vm["name"] or vm["id"]):
        raise ValueError("Expected a VM ID or exact name")
    if vm["id"] and not UUID(vm["id"]).int:
        raise ValueError("Expected a nonzero VM ID")
    for key in ("guest_computer_name", "guest_username"):
        if not vm[key].strip() or vm[key] != vm[key].strip() or re.search(r"[/\\]", vm[key]):
            raise ValueError(f"Invalid guest principal field {key}")
    for key in ("guest_profile_dir", "guest_work_root"):
        if not safe_path(vm[key], absolute=True):
            raise ValueError(f"Invalid guest path {key}")
    for key in ("bridge_root", "locked_dir", "credential_xml", "python_exe"):
        if not safe_path(host[key], absolute=(installed or key == "locked_dir")):
            raise ValueError(f"Invalid host path {key}")
    for key in ("status_file", "paused_file"):
        if not safe_path(gateway[key]):
            raise ValueError(f"Invalid gateway path {key}")
    if gateway["expected_exit_ip"]:
        ipaddress.ip_address(gateway["expected_exit_ip"])
    for port in gateway["probe_ports"]:
        if not isinstance(port, dict) or port.keys() != {"host", "port"} or not (
            isinstance(port["host"], str) and re.fullmatch(r"[A-Za-z0-9.:%_-]{1,253}", port["host"])
            and type(port["port"]) is int and 1 <= port["port"] <= 65535
        ):
            raise ValueError("Invalid gateway probe port")
    for key in ("extra_forbidden_terms", "extra_forbidden_ips"):
        if not all(isinstance(item, str) for item in config["airlock"][key]):
            raise ValueError(f"Invalid airlock list {key}")
    policy = config["policy"]
    if policy["default_model"] not in ("opus", "sonnet") or not (
        0 <= policy["cooldown_min_sec"] <= policy["cooldown_max_sec"] <= 86400
        and 1 <= policy["budget_1h_max"] <= 10000 and 1 <= policy["budget_5h_max"] <= 10000
    ):
        raise ValueError("Invalid Bridge policy bounds")
    for interval in config["guest_sampling"].values():
        if not 15 <= interval <= 86400:
            raise ValueError("Invalid guest sampling interval")
    for key, value in config["retention"].items():
        if not 0 <= value <= 2**31 - 1:
            raise ValueError(f"Invalid Bridge retention bound {key}")


def _read_object(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError("Bridge configuration exceeds its size limit")
    value = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Bridge configuration must be an object")
    return value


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
    lookup_root = Path(env_root or bridge_root or DEFAULT_BRIDGE_ROOT).expanduser().absolute()
    selected = config_path or env.get("CLAUDE_VM_BRIDGE_CONFIG", "").strip()
    path = Path(selected).expanduser().absolute() if selected else lookup_root / LOCAL_CONFIG_NAME

    try:
        overrides = _read_object(path)
        found = True
    except FileNotFoundError:
        overrides = {}
        found = False

    config = _merge(DEFAULT_CONFIG, overrides)
    validate_config(config)
    configured_root = config["host"]["bridge_root"]
    root = lookup_root
    if not env_root:
        if configured_root:
            root = path.parent / Path(configured_root).expanduser()
        elif found:
            root = path.parent
    root = root.absolute()
    reject_reparse_chain(root)
    config["host"]["bridge_root"] = str(root.resolve())
    return config


def installed_config(path: Path) -> dict[str, Any]:
    defaults_path = path.with_name("bridge.config.example.json")
    for candidate in (path, defaults_path):
        reject_reparse_chain(candidate)
    defaults = _read_object(defaults_path)
    validate_config(defaults)
    if defaults != DEFAULT_CONFIG:
        raise ValueError("Staged defaults differ from the validator")
    config = _merge(defaults, _read_object(path))
    validate_config(config, installed=True)
    for key in ("bridge_root", "locked_dir", "python_exe"):
        candidate = Path(config["host"][key])
        reject_reparse_chain(candidate)
        if candidate.resolve() != candidate:
            raise ValueError(f"Expected canonical host.{key}")
    return config


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Expected the staged config path")
    print(json.dumps(installed_config(Path(sys.argv[1])), ensure_ascii=True))
