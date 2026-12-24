"""Resolve local bridge settings using only the Python standard library."""

from __future__ import annotations

from collections.abc import Mapping
import ntpath
from copy import deepcopy
import ipaddress
import json
import re
import stat
import sys
import os
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

DEFAULT_BRIDGE_ROOT = Path(__file__).resolve().parent
LOCAL_CONFIG_NAME = "bridge.config.local.json"
EFFORT_LEVELS = ("auto", "low", "medium", "high", "xhigh", "max")
VALID_MODEL_PATTERN = r"^(?:(?:opus|sonnet)|(?:claude-)?(?:opus|sonnet)-[4-9](?:-[0-9]{1,2})?(?:-20[2-9][0-9](?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]))?)(?:\[1m\])?$"
VALID_MODEL_RE = re.compile(
    r"\A(?:(?:opus|sonnet)|(?:claude-)?(?:opus|sonnet)-[4-9](?:-[0-9]{1,2})?(?:-20[2-9][0-9](?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]))?)(?:\[1m\])?\Z",
    re.ASCII,
)


def is_valid_model(value: Any) -> bool:
    return isinstance(value, str) and VALID_MODEL_RE.fullmatch(value) is not None


DEFAULT_CONFIG: dict[str, Any] = {
    "vm": {
        "name": "Claude-Sandbox-VM",
        "id": "",
        "guest_computer_name": "WORKSTATION-01",
        "guest_username": "ClaudeUser",
        "guest_profile_dir": r"C:\Users\ClaudeUser",
        "guest_workspace_root": "",
        "guest_control_root": "",
    },
    "host": {
        "bridge_root": "",
        "locked_dir": r"C:\ProgramData\ClaudeVM-Bridge",
        "credential_xml": r"C:\ProgramData\ClaudeVM-Bridge\guest-cred.xml",
        "daemon_task_name": "ClaudeVM-Bridge",
        "mcp_server_name": "claude-vm",
        "operator_config_path": "",
        "python_exe": "",
    },
    "gateway": {
        "enabled": False,
        "task_name": "VM-Gateway-Task",
        "status_file": r"C:\ProgramData\ClaudeVM-Network\status.json",
        "paused_file": r"C:\ProgramData\ClaudeVM-Network\paused",
        "expected_exit_ip": "",
        "expected_country": "US",
        "trace_url": "",
        "probe_ports": [
            {"host": "127.0.0.1", "port": 1080},
            {"host": "172.16.0.1", "port": 8080},
        ],
    },
    "guest_installation": {
        "runner_script": "", "statusline_script": "",
        "stream_cache": "", "statusline_cache": "", "cache_mutex": "",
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
        "default_effort": "auto",
        "disable_nonessential_traffic": False,
        "cooldown_min_sec": 0,
        "cooldown_max_sec": 35,
        "budget_1h_max": 12,
        "budget_5h_max": 30,
        "quota_high_watermark_percent": 80,
        "max_api_error_retries": 2,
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


def trace_url(value):
    if value == "":
        return True
    if not isinstance(value, str) or not re.fullmatch(
        r"https://(?:\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::[0-9]+)?(?:/[A-Za-z0-9/._~-]*)?",
        value, re.ASCII | re.I,
    ):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname.removesuffix(".")
        if url.port == 0 or host == "localhost" or host.endswith((".local", ".localhost")):
            return False
        try:
            address = ipaddress.ip_address(url.hostname)
        except ValueError:
            return "." in host and len(host) <= 253 and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
            ) and not re.fullmatch(r"(?:(?:0x[0-9a-f]+|[0-9]+)\.)*(?:0x[0-9a-f]+|[0-9]+)", host)
        if address.version == 6:
            if address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            elif address.is_reserved or address in ipaddress.IPv6Network("2001:db8::/32"):
                return False
        return address.is_global and not address.is_multicast and not address.is_reserved
    except ValueError:
        return False


def _guest_root(value):
    return (
        safe_path(value, absolute=True) and len(PureWindowsPath(value).parts) > 1
        and not any(char in value for char in "%$" + chr(96) + "'&;()!^,{}[]/#")
        and all(part not in (".", "..") for part in value.split("\\"))
    )


def _validate_guest_installation(installation):
    if not any(installation.values()):
        return
    suffixes = (".ps1", ".ps1", ".json", ".json", "")
    names = []
    for key, suffix in zip(DEFAULT_CONFIG["guest_installation"], suffixes):
        value = installation[key]
        stem = value.removesuffix(suffix)
        if not re.fullmatch(r"[0-9a-f]{32}", stem) or value != stem + suffix or len(set(stem)) == 1:
            raise ValueError(f"Invalid enrolled basename at guest_installation.{key}")
        names.append(stem.casefold())
    if len(set(names)) != len(names):
        raise ValueError("Enrolled basenames must be distinct")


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


def validate_config(config, *, installed=False, other_locked_dirs=()):
    _validate_types(config, DEFAULT_CONFIG)
    vm, host, gateway = (config[key] for key in ("vm", "host", "gateway"))
    task_parts(host["daemon_task_name"])
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", host["mcp_server_name"]):
        raise ValueError("Invalid MCP server name")
    if gateway["task_name"] or gateway["enabled"]:
        task_parts(gateway["task_name"])
    if vm["name"] != vm["name"].strip() or re.search(r"[*?\[\]]", vm["name"]) or not (vm["name"] or vm["id"]):
        raise ValueError("Expected a VM ID or exact name")
    if vm["id"] and not UUID(vm["id"]).int:
        raise ValueError("Expected a nonzero VM ID")
    if installed and (vm["name"].casefold() in {"claude-sandbox-vm", "example vm"}
                      or vm["guest_username"].casefold() == "claudeuser"):
        raise ValueError("Replace the example VM name and guest username")
    for key in ("guest_computer_name", "guest_username"):
        if installed and key == "guest_computer_name" and vm[key].casefold() == "workstation-01":
            raise ValueError("Replace the example guest computer name")
        if not vm[key].strip() or vm[key] != vm[key].strip() or re.search(r"[/\\]", vm[key]):
            raise ValueError(f"Invalid guest principal field {key}")
    for key in ("guest_profile_dir", "guest_workspace_root", "guest_control_root"):
        if (vm[key] or key == "guest_profile_dir" or installed) and not _guest_root(vm[key]):
            raise ValueError(f"Invalid guest path {key}")
    if vm["guest_workspace_root"] and vm["guest_control_root"]:
        workspace, control = (PureWindowsPath(vm[key]) for key in ("guest_workspace_root", "guest_control_root"))
        if control.is_relative_to(workspace) or (
            workspace.is_relative_to(control) and workspace != control / "workspace"
        ):
            raise ValueError("Guest control and workspace roots overlap")
    _validate_guest_installation(config["guest_installation"])
    for key in ("bridge_root", "locked_dir", "credential_xml", "python_exe"):
        if not safe_path(host[key], absolute=(installed or key == "locked_dir")):
            raise ValueError(f"Invalid host path {key}")
    credential = PureWindowsPath(host["credential_xml"])
    if credential.suffix.casefold() != ".xml" or credential.name.casefold() in {
        "vm-cred.dpapi", "entropy.bin", "install-recovery.json", "recovery.dpapi", "recovery.salt",
    }:
        raise ValueError("host.credential_xml must name a guest credential XML export")
    credential = PureWindowsPath(ntpath.normpath(credential))
    for directory in other_locked_dirs:
        if credential.is_relative_to(PureWindowsPath(ntpath.normpath(directory))):
            raise ValueError("The credential export belongs to another Bridge locked directory")
    if not safe_path(host["operator_config_path"], absolute=bool(host["operator_config_path"])):
        raise ValueError("Invalid operator configuration path")
    for key in ("status_file", "paused_file"):
        if not safe_path(gateway[key]):
            raise ValueError(f"Invalid gateway path {key}")
    if gateway["expected_exit_ip"]:
        address = ipaddress.ip_address(gateway["expected_exit_ip"])
        if "%" in gateway["expected_exit_ip"]:
            raise ValueError("Scoped exit IPs are forbidden")
        if installed and address.version == 6 and address in ipaddress.IPv6Network("2001:db8::/32"):
            raise ValueError("Replace the example exit IP")
        if installed and address.version == 4 and any(
            address in ipaddress.ip_network(block) for block in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
        ):
            raise ValueError("Replace the example exit IP")
    if (gateway["expected_country"] and not re.fullmatch(r"[A-Za-z]{2}", gateway["expected_country"])) or not trace_url(gateway["trace_url"]):
        raise ValueError("Invalid gateway route configuration")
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
    if policy["default_effort"] not in EFFORT_LEVELS or not is_valid_model(policy["default_model"]) or not (
        0 <= policy["cooldown_min_sec"] <= policy["cooldown_max_sec"] <= 86400
        and 1 <= policy["budget_1h_max"] <= 10000 and 1 <= policy["budget_5h_max"] <= 10000
        and 0 <= policy["quota_high_watermark_percent"] <= 100
        and 0 <= policy["max_api_error_retries"] <= 10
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


def config_from_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    config = _merge(DEFAULT_CONFIG, overrides)
    vm = config["vm"]
    if "guest_work_root" in vm:
        legacy = vm.pop("guest_work_root")
        if not _guest_root(legacy):
            raise ValueError("Invalid legacy guest work root")
        vm["guest_control_root"] = vm["guest_control_root"] or legacy
        vm["guest_workspace_root"] = vm["guest_workspace_root"] or str(PureWindowsPath(legacy) / "workspace")
    if "guest_profile_dir" not in overrides.get("vm", {}) and isinstance(vm["guest_username"], str):
        vm["guest_profile_dir"] = str(PureWindowsPath(r"C:\Users") / vm["guest_username"])
    validate_config(config)
    profile = PureWindowsPath(vm["guest_profile_dir"])
    vm["guest_workspace_root"] = vm["guest_workspace_root"] or str(profile / "Projects")
    vm["guest_control_root"] = vm["guest_control_root"] or str(profile / "AppData" / "Local" / "ClaudeVMBridge")
    for key in ("guest_profile_dir", "guest_workspace_root", "guest_control_root"):
        vm[key] = str(PureWindowsPath(vm[key]))
    config["gateway"]["expected_country"] = config["gateway"]["expected_country"].upper()
    validate_config(config)
    return config


def config_location(config_path=None, *, bridge_root=None, env=None):
    env = os.environ if env is None else env
    env_root = env.get("CLAUDE_VM_BRIDGE_ROOT", "").strip()
    lookup_root = Path(env_root or bridge_root or DEFAULT_BRIDGE_ROOT).expanduser().absolute()
    selected = config_path or env.get("CLAUDE_VM_BRIDGE_CONFIG", "").strip()
    path = Path(selected).expanduser().absolute() if selected else lookup_root / LOCAL_CONFIG_NAME
    return path, lookup_root, env_root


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
    path, lookup_root, env_root = config_location(config_path, bridge_root=bridge_root, env=env)
    reject_reparse_chain(path)

    try:
        overrides = _read_object(path)
        found = True
    except FileNotFoundError:
        overrides = {}
        found = False

    config = config_from_overrides(overrides)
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


def installed_config(path: Path, *, other_locked_dirs=()) -> dict[str, Any]:
    defaults_path = path.with_name("bridge.config.example.json")
    for candidate in (path, defaults_path):
        reject_reparse_chain(candidate)
    defaults = _read_object(defaults_path)
    validate_config(defaults)
    if defaults != DEFAULT_CONFIG:
        raise ValueError("Staged defaults differ from the validator")
    config = config_from_overrides(_read_object(path))
    validate_config(config, installed=True, other_locked_dirs=other_locked_dirs)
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
