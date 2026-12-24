"""Read legacy profiles and commit opt-in catalogs with a disk compare-and-swap."""

import ipaddress
import json
import os
import re
import socket
import stat
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from threading import RLock
from time import monotonic, sleep
from uuid import UUID, uuid4

from bridge.config_loader import EFFORT_LEVELS, trace_url

from .common import (
    MAX_JSON_BYTES, ROOT, BackendError, atomic_json, is_device_name, is_unsafe_path_str, read_json_bytes,
    reject_reparse_chain, retry_sharing, scheduler_task_parts,
)


DEFAULT_MODEL = re.compile(
    r"\A(?:(?:opus|sonnet)|(?:claude-)?(?:opus|sonnet)-[4-9](?:-[0-9]{1,2})?"
    r"(?:-20[2-9][0-9](?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]))?)(?:\[1m\])?\Z",
    re.ASCII,
)


def valid_default_model(value):
    return isinstance(value, str) and DEFAULT_MODEL.fullmatch(value) is not None


SECRET_KEYS = (
    "password", "passwd", "secret", "token", "apikey", "privatekey", "passphrase",
    "bearer", "cookie", "authorization",
)
VM_IDENTITY = ("provider", "vm_id", "vm_name", "computer_name")
COMMAND_FIELDS = ("inspect_command", "start_command", "stop_command")
BRIDGE_FILES = ("status_file", "call_history_file", "circuit_breaker_file", "sessions_file")
PRIVATE_RDP_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
ID = re.compile(r"[\w.-]{1,100}", re.ASCII)
PROFILE_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", re.ASCII)
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
SENSITIVE_ARGUMENT = re.compile(
    r"://[^/\s@:]+:[^/\s@]*@"
    r"|^(?:[-/]+)?(?:[\w-]*[-_])?(?:password|passwd|secret|token|api[-_]?key|"
    r"private[-_]?key|passphrase|bearer|cookie|authorization)(?:[=:]|$)"
    r"|^--[\w-]*key="
    r"|^-[pkt](?!-)"
    r"|^[-/](?:e|ec|en|enc|encodedcommand)(?:[=:]|$)",
    re.IGNORECASE,
)


def secret_key(key) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return any(secret in normalized for secret in SECRET_KEYS)


def redact_secrets(value):
    if isinstance(value, dict):
        return {key: redact_secrets(item) for key, item in value.items() if not secret_key(key)}
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value


def contains_secrets(value) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if secret_key(key):
                    return True
                pending.append(child)
        elif isinstance(item, list):
            pending.extend(item)
    return False


def merge(base: dict, patch: dict) -> dict:
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def string(value):
    return isinstance(value, str) and not any(ord(char) < 32 for char in value)


def nonempty(value):
    return string(value) and bool(value.strip())


def identifier(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def profile_id(value):
    return (
        isinstance(value, str) and PROFILE_ID.fullmatch(value) is not None
        and not is_device_name(value)
    )


def task_name(value):
    if value == "":
        return True
    try:
        scheduler_task_parts(value)
    except ValueError:
        return False
    return True


def exact_vm_name(value):
    return string(value) and not re.search(r"[\x7f*?\[\]]", value) and value == value.strip()


def boolean(value):
    return type(value) is bool


def integer(minimum, maximum):
    return lambda value: type(value) is int and minimum <= value <= maximum


def choice(*values):
    return lambda value: string(value) and value in values


def ip_address(value):
    try:
        return value == "" or (string(value) and "%" not in value and bool(ipaddress.ip_address(value)))
    except ValueError:
        return False


def vm_id(value):
    try:
        return value == "" or (string(value) and bool(UUID(value)))
    except ValueError:
        return False


def local_path(value):
    return string(value) and not is_unsafe_path_str(value)


def bridge_config_path(value):
    if not local_path(value) or not value:
        return value == ""
    name = PureWindowsPath(value).name.casefold()
    return name.endswith(".json") and name not in {"bridge.config.example.json", "config.example.json", "config.local.json"}


def credential_path(value):
    return local_path(value) and (not value or value.lower().endswith(".xml"))


def bridge_file(value):
    if not local_path(value):
        return False
    path = PureWindowsPath(value)
    return not path.anchor and (not value or bool(path.parts)) and all(
        part and part == part.rstrip(" .") for part in path.parts
    )


def local_computer(value):
    return string(value) and value.casefold() in ("", ".", "localhost", socket.gethostname().casefold())


def rdp_host(value):
    if not nonempty(value):
        return False
    if canonical_host(value) == "127.0.0.1":
        return True
    try:
        address = ipaddress.ip_address(canonical_ip(value))
    except ValueError:
        return False
    return address.is_loopback or any(address in net for net in PRIVATE_RDP_NETWORKS)


def command(value):
    if not isinstance(value, list) or not all(string(arg) for arg in value):
        return False
    return not value or (
        nonempty(value[0])
        and not is_unsafe_path_str(value[0])
        and not value[0].rstrip(" .").lower().endswith((".bat", ".cmd", ".com", ".vbs"))
        and not any(SENSITIVE_ARGUMENT.search(arg) for arg in value[1:])
    )


PORT = integer(1, 65535)
MEMORY = integer(1, 1_048_576)
def listener_host(value):
    return nonempty(value) and value == value.strip() and "%" not in value


PORT_CONFIG = {"id": identifier, "label": nonempty, "host": listener_host, "port": PORT}
PRESET = {"id": identifier, "label": nonempty, "min_mb": MEMORY, "startup_mb": MEMORY, "max_mb": MEMORY}
SERVICE = {
    "id": identifier, "name": nonempty, "description": string, "enabled": boolean,
    "probe_host": string, "probe_port": integer(0, 65535),
    "inspect_command": command, "start_command": command, "stop_command": command,
}
OPTIONAL_UI = {
    "color_style", "glass_opacity", "blur_px", "glow_intensity", "rim_intensity",
}
SAMPLING_DEFAULTS = {
    "fast_visible_sec": 4,
    "fast_hidden_sec": 20,
    "medium_visible_sec": 15,
    "medium_hidden_sec": 45,
    "deep_interval_sec": 0,
}
PROFILE_DEFAULTS = {
    "sampling": SAMPLING_DEFAULTS,
    "vm": {
        "rdp": {"dynamic_resize": True, "fixed_resolution": "1920x1080"},
        "cpu_presets": [4, 8, 12],
        "fixed_memory_presets_mb": [8192, 12288, 16384, 24576],
        "gpu_vram_presets_pct": [25, 50, 75, 100],
    },
    "bridge": {"default_effort": "auto", "config_path": ""},
}
SCHEMA = {
    "schema_version": choice("1.1"),
    "profile_name": nonempty,
    "vm": {
        "provider": choice("hyperv"), "vm_name": exact_vm_name, "vm_id": vm_id,
        "computer_name": local_computer, "credential_ref": credential_path,
        "rdp": {
            "host": rdp_host, "port": PORT, "redirect_clipboard": boolean,
            "redirect_drives": boolean, "allowed_drive_letter": choice(""),
            "redirect_timezone": boolean, "redirect_audio_capture": boolean,
            "dynamic_resize": boolean, "fixed_resolution": choice("", "1920x1080", "1600x900"),
            "dpi_scale_percent": integer(100, 500),
        },
        "cpu_presets": [integer(1, 128)],
        "gpu_vram_presets_pct": [integer(1, 100)],
        "fixed_memory_presets_mb": [lambda n: type(n) is int and n > 0 and n % 1024 == 0],
        "memory_presets_mb": [PRESET],
    },
    "network": {
        "gateway_name": nonempty, "gateway_task_name": task_name, "gateway_status_path": local_path,
        "probe_ports": [PORT_CONFIG], "expected_exit_ip": ip_address,
        "expected_country": lambda value: isinstance(value, str) and (
            not value or re.fullmatch(r"[A-Za-z]{2}", value) is not None
        ),
        "trace_url": trace_url,
    },
    "bridge": {
        "enabled": boolean, "root_dir": local_path, "daemon_task_name": task_name,
        **dict.fromkeys(BRIDGE_FILES, bridge_file),
        "default_model": valid_default_model, "default_effort": choice(*EFFORT_LEVELS), "config_path": bridge_config_path,
        "plan": {
            "label": nonempty, "has_five_hour_limit": boolean, "has_weekly_limit": boolean,
            "has_weekly_opus_limit": boolean, "cooldown_sec": integer(0, 86400),
        },
    },
    "companion_services": [SERVICE],
    "sampling": {
        **{key: integer(1, 3600) for key in SAMPLING_DEFAULTS if key != "deep_interval_sec"},
        "deep_interval_sec": lambda value: type(value) is int and (value == 0 or 300 <= value <= 3600),
    },
    "ui": {
        "theme": choice("auto", "light", "dark"), "language": nonempty,
        "poll_interval_ms": integer(1000, 3_600_000),
        "color_style": choice("apple", "cool", "warm", "neutral"),
        "glass_opacity": integer(18, 94), "blur_px": integer(0, 48),
        "glow_intensity": integer(0, 100), "rim_intensity": integer(0, 100),
    },
}


def field_errors(value, schema, path="config"):
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            yield f"{path} must be an object."
            return
        if value.keys() - schema.keys():
            yield f"{path} contains unsupported fields."
        for field, rule in schema.items():
            if path == "config.ui" and field in OPTIONAL_UI and field not in value:
                continue
            yield from field_errors(value.get(field), rule, f"{path}.{field}")
    elif isinstance(schema, list):
        if not isinstance(value, list):
            yield f"{path} must be an array."
            return
        for index, item in enumerate(value):
            yield from field_errors(item, schema[0], f"{path}[{index}]")
    elif not schema(value):
        yield f"{path} has an invalid or missing value."


def validate_profile(value: dict, base: Path | None = None) -> list[str]:
    if contains_secrets(value):
        return ["Plaintext secret fields are forbidden. Use credential_ref for RDP credentials."]
    value = merge(PROFILE_DEFAULTS, value)
    errors = list(field_errors(value, SCHEMA))
    if errors:
        return errors
    for key in ("cpu_presets", "fixed_memory_presets_mb", "gpu_vram_presets_pct"):
        presets = value["vm"][key]
        if not presets or len(set(presets)) != len(presets):
            errors.append(f"vm.{key} must contain one or more distinct values.")
    for path, entries in (
        ("vm.memory_presets_mb", value["vm"]["memory_presets_mb"]),
        ("network.probe_ports", value["network"]["probe_ports"]),
        ("companion_services", value["companion_services"]),
    ):
        if len({entry["id"] for entry in entries}) != len(entries):
            errors.append(f"{path} contains duplicate ids.")
    if any(not p["min_mb"] <= p["startup_mb"] <= p["max_mb"] for p in value["vm"]["memory_presets_mb"]):
        errors.append("Memory presets must satisfy min_mb <= startup_mb <= max_mb.")
    rdp = value["vm"]["rdp"]
    if not rdp["dynamic_resize"] and not rdp["fixed_resolution"]:
        errors.append("Select a supported fixed RDP resolution.")
    if any(rdp[key] for key in ("redirect_drives", "redirect_timezone", "redirect_audio_capture")):
        errors.append("Drive, timezone and audio capture redirection must stay disabled.")
    if base is not None:
        bridge = value["bridge"]
        locations = [
            ("vm.credential_ref", base, value["vm"]["credential_ref"]),
            ("network.gateway_status_path", base, value["network"]["gateway_status_path"]),
            ("bridge.root_dir", base, bridge["root_dir"]),
            ("bridge.config_path", base, bridge["config_path"]),
        ]
        if bridge["root_dir"]:
            locations.extend((f"bridge.{key}", base / bridge["root_dir"], bridge[key]) for key in BRIDGE_FILES)
        for field, directory, location in locations:
            if location:
                try:
                    reject_reparse_chain((directory / location).absolute(), allow_unreadable=True)
                except (OSError, ValueError):
                    errors.append(f"config.{field} must use a safe local path without reparse points.")
    return errors


V1_1_DEFAULTS = json.loads(r"""{
  "schema_version": "1.1",
  "profile_name": "Default Isolated Workspace",
  "vm": {
    "provider": "hyperv",
    "vm_name": "Example VM",
    "vm_id": "",
    "computer_name": "",
    "credential_ref": "",
    "rdp": {
      "host": "127.0.0.1",
      "port": 13389,
      "redirect_clipboard": true,
      "redirect_drives": false,
      "allowed_drive_letter": "",
      "redirect_timezone": false,
      "redirect_audio_capture": false,
      "dynamic_resize": true,
      "fixed_resolution": "1920x1080",
      "dpi_scale_percent": 100
    },
    "cpu_presets": [4, 8, 12],
    "fixed_memory_presets_mb": [8192, 12288, 16384, 24576],
    "gpu_vram_presets_pct": [25, 50, 75, 100],
    "memory_presets_mb": [
      { "id": "light", "label": "轻量 (4–8 GB)", "min_mb": 4096, "startup_mb": 4096, "max_mb": 8192 },
      { "id": "balanced", "label": "均衡 (4–12 GB)", "min_mb": 4096, "startup_mb": 4096, "max_mb": 12288 },
      { "id": "heavy", "label": "高配 (8–16 GB)", "min_mb": 8192, "startup_mb": 8192, "max_mb": 16384 }
    ]
  },
  "network": {
    "gateway_name": "VM-Gateway",
    "gateway_task_name": "",
    "gateway_status_path": "",
    "probe_ports": [
      { "id": "socks", "label": "本地网关 SOCKS", "host": "127.0.0.1", "port": 1080 },
      { "id": "vm_relay", "label": "虚拟机隔离转发", "host": "172.16.0.1", "port": 8080 },
      { "id": "rdp_relay", "label": "本地 RDP 转发", "host": "127.0.0.1", "port": 13389 }
    ],
    "expected_exit_ip": "",
    "expected_country": "US",
    "trace_url": ""
  },
  "bridge": {
    "enabled": true,
    "root_dir": "",
    "status_file": "state/status.json",
    "call_history_file": "state/call_history.json",
    "circuit_breaker_file": "state/circuit_breaker.json",
    "sessions_file": "state/sessions.json",
    "daemon_task_name": "",
    "default_model": "opus",
    "default_effort": "auto",
    "config_path": "",
    "plan": {
      "label": "Claude Pro",
      "has_five_hour_limit": true,
      "has_weekly_limit": true,
      "has_weekly_opus_limit": false,
      "cooldown_sec": 25
    }
  },
  "companion_services": [
    {
      "id": "example-service",
      "name": "Companion Proxy Service",
      "description": "Optional user-defined local service slot (configure in config.local.json)",
      "enabled": false,
      "probe_host": "127.0.0.1",
      "probe_port": 0,
      "inspect_command": [],
      "start_command": [],
      "stop_command": []
    }
  ],
  "sampling": {
    "fast_visible_sec": 4,
    "fast_hidden_sec": 20,
    "medium_visible_sec": 15,
    "medium_hidden_sec": 45,
    "deep_interval_sec": 0
  },
  "ui": {
    "theme": "light",
    "color_style": "apple",
    "glass_opacity": 46,
    "blur_px": 28,
    "glow_intensity": 40,
    "rim_intensity": 48,
    "language": "zh-CN",
    "poll_interval_ms": 5000
  }
}""")



SHARED_FIELDS = ("ui", "sampling", "companion_services")
PROFILE_FIELDS = ("profile_name", "vm", "network", "bridge")
IDENTITY_DEFAULTS = dict.fromkeys(
    ("vm_id", "static_mac", "guest_computer_name", "guest_username", "expected_timezone_id"), ""
)
MAX_REVISION = (1 << 53) - 1


def canonical_ip(value):
    if not value:
        return ""
    if "%" in value:
        raise ValueError("Scoped addresses are forbidden.")
    address = ipaddress.ip_address(value)
    return str(getattr(address, "ipv4_mapped", None) or address)


def canonical_host(value):
    host = value.strip().removeprefix("[").removesuffix("]").removesuffix(".").casefold()
    if host == "localhost":
        return "127.0.0.1"
    try:
        return canonical_ip(host)
    except ValueError:
        return host


def canonical_task(value):
    return "\\" + value.lstrip("\\").casefold() if value else ""


def canonical_path(value, base):
    if not value:
        return ""
    return str((base / value).resolve()).replace("\\", "/").rstrip("/").casefold()


def canonical_mac(value):
    if not value:
        return ""
    if not re.fullmatch(r"(?:[0-9a-fA-F]{12}|(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}|(?:[0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2})", value):
        raise ValueError("Invalid MAC")
    mac = re.sub(r"[:-]", "", value).upper()
    if mac == "000000000000" or int(mac[:2], 16) & 1:
        raise ValueError("Invalid unicast MAC")
    return mac


def _guid(value):
    return str(UUID(value)) if value else ""


def _profile_projection(catalog, profile):
    value = {"schema_version": "1.1", **{key: catalog[key] for key in SHARED_FIELDS}}
    value.update({key: profile[key] for key in PROFILE_FIELDS})
    value["bridge"] = {key: item for key, item in profile["bridge"].items() if key != "locked_dir"}
    return merge(PROFILE_DEFAULTS, value)


def _active(catalog):
    return next(profile for profile in catalog["profiles"] if profile["id"] == catalog["active_profile_id"])


def _promote(config):
    profile = {key: deepcopy(config[key]) for key in PROFILE_FIELDS}
    profile.update(id="default", account_label="", identity={**IDENTITY_DEFAULTS, "vm_id": _guid(config["vm"]["vm_id"])})
    profile["bridge"]["locked_dir"] = ""
    return {"schema_version": "2.0", "topology_revision": 1, "active_profile_id": "default",
            "profiles": [profile], **{key: deepcopy(config[key]) for key in SHARED_FIELDS}}


def _new_profile(key):
    profile = _active(_promote(V1_1_DEFAULTS))
    profile.update(id=key, profile_name=key)
    profile["vm"].update(vm_name="")
    profile["bridge"].update(enabled=False)
    return profile


def _topology(profile):
    vm, network, bridge = (deepcopy(profile[key]) for key in ("vm", "network", "bridge"))
    for field in ("memory_presets_mb", "cpu_presets", "fixed_memory_presets_mb", "gpu_vram_presets_pct"):
        vm.pop(field, None)
    for key in ("redirect_clipboard", "dynamic_resize", "fixed_resolution", "dpi_scale_percent"):
        vm["rdp"].pop(key)
    network.pop("gateway_name")
    for port in network["probe_ports"]:
        port.pop("label")
    for key in ("plan", "default_model", "default_effort"):
        bridge.pop(key)
    return vm, network, bridge, profile["identity"], profile["account_label"]


def _catalog_error(message):
    raise BackendError("CONFIG_INVALID", message)


def _normalized_profile(catalog, raw, base):
    fields = {"id", "account_label", "identity", *PROFILE_FIELDS}
    if not isinstance(raw, dict) or raw.keys() != fields or not profile_id(raw["id"]):
        _catalog_error("Each profile needs a unique valid ID and the supported profile fields.")
    identity = raw["identity"]
    if (not string(raw["account_label"]) or not isinstance(identity, dict)
            or identity.keys() - IDENTITY_DEFAULTS.keys() or not all(string(v) for v in identity.values())
            or not isinstance(raw["bridge"], dict) or not local_path(raw["bridge"].get("locked_dir", ""))):
        _catalog_error("Profile identity or Bridge binding is invalid.")
    try:
        value = _profile_projection(catalog, raw)
        errors = validate_profile(value, base)
    except (KeyError, TypeError):
        _catalog_error("Profile settings are incomplete.")
    if errors:
        _catalog_error(errors[0])
    normalized = {**raw, **{key: value[key] for key in PROFILE_FIELDS}}
    locked = raw["bridge"].get("locked_dir", "")
    normalized["bridge"]["locked_dir"] = locked
    pins = merge(IDENTITY_DEFAULTS, identity)
    try:
        pins = {key: item.strip() for key, item in pins.items()}
        pins["vm_id"] = _guid(pins["vm_id"])
        pins["static_mac"] = canonical_mac(pins["static_mac"])
        configured = _guid(normalized["vm"]["vm_id"])
        if pins["vm_id"] and configured and pins["vm_id"] != configured:
            raise ValueError
        normalized["vm"]["vm_id"] = pins["vm_id"] = pins["vm_id"] or configured
        normalized["network"]["expected_exit_ip"] = canonical_ip(normalized["network"]["expected_exit_ip"])
        if locked:
            reject_reparse_chain((base / locked).absolute())
    except (OSError, ValueError):
        _catalog_error("Profile identity pins or Bridge protected directory are invalid.")
    normalized["identity"] = pins
    normalized["account_label"] = raw["account_label"].strip()
    return normalized


def _listeners_overlap(first, second):
    if first[1] != second[1]:
        return False
    a, b = first[0], second[0]
    if a == b or "::" in (a, b):
        return True
    if "localhost" in (a, b):
        return a in {"localhost", "127.0.0.1", "::1", "0.0.0.0"} and b in {
            "localhost", "127.0.0.1", "::1", "0.0.0.0",
        }
    return "0.0.0.0" in (a, b) and not any(":" in value for value in (a, b))


def _catalog_collisions(profiles, base, resolved=None):
    seen, listeners, protected, subnets, gateways = {}, {}, [], set(), set()
    warnings = set()

    def unique(field, value):
        if not value:
            return
        values = seen.setdefault(field, set())
        if value in values:
            _catalog_error(f"Profiles share the same {field}.")
        values.add(value)

    for profile in profiles:
        vm, network, bridge, identity = (profile[key] for key in ("vm", "network", "bridge", "identity"))
        binding = (resolved or {}).get(profile["id"], vm)
        unique("profile ID", profile["id"])
        unique("VM ID", _guid(binding["vm_id"]))
        unique("VM name", binding["vm_name"].casefold())
        unique("static MAC", identity["static_mac"])
        unique("guest computer name", identity["guest_computer_name"].casefold())
        unique("guest username", identity["guest_username"].casefold())
        unique("account label", profile["account_label"].casefold())
        unique("credential reference", canonical_path(vm["credential_ref"], base))
        address = network["expected_exit_ip"]
        unique("expected exit IP", address)
        if address:
            bits = 48 if ":" in address else 24
            subnet = ipaddress.ip_network(f"{address}/{bits}", strict=False)
            if subnet in subnets:
                warnings.add("Profiles share an expected exit subnet.")
            subnets.add(subnet)
        for kind, listener in (
            ("RDP", vm["rdp"]),
            ("SOCKS", next((port for port in network["probe_ports"] if port["id"] == "socks"), None)),
        ):
            if listener:
                host = listener["host"]
                endpoint = ("localhost" if host.casefold().removesuffix(".") == "localhost" else canonical_host(host),
                            listener["port"])
                endpoints = listeners.setdefault(kind, [])
                if any(_listeners_overlap(endpoint, other) for other in endpoints):
                    _catalog_error(f"Profiles have overlapping {kind} listeners.")
                endpoints.append(endpoint)
        gateway_keys = (
            ("task", canonical_task(network["gateway_task_name"])),
            ("status", canonical_path(network["gateway_status_path"], base)),
        )
        for key in gateway_keys:
            if key[1]:
                if key in gateways:
                    warnings.add("Restarting a shared gateway affects its profiles.")
                gateways.add(key)
        if bridge["enabled"]:
            unique("Bridge root", canonical_path(bridge["root_dir"], base))
            unique("Bridge daemon task", canonical_task(bridge["daemon_task_name"]))
            locked = canonical_path(bridge["locked_dir"], base)
            if locked:
                if any(locked == other or locked.startswith(other + "/") or other.startswith(locked + "/")
                       for other in protected):
                    _catalog_error("Profiles have overlapping Bridge protected directories.")
                protected.append(locked)
    return sorted(warnings)


def _normalize_catalog(value, base):
    if (not isinstance(value, dict) or value.keys() != {
        "schema_version", "topology_revision", "active_profile_id", "profiles", *SHARED_FIELDS,
    } or value["schema_version"] != "2.0" or not integer(0, MAX_REVISION)(value["topology_revision"])
        or not profile_id(value["active_profile_id"]) or not isinstance(value["profiles"], list)
        or not value["profiles"]):
        _catalog_error("The profile catalog is invalid.")
    value = {**value, "profiles": [_normalized_profile(value, p, base) for p in value["profiles"]]}
    _catalog_collisions(value["profiles"], base)
    if not any(p["id"] == value["active_profile_id"] for p in value["profiles"]):
        _catalog_error("The catalog active profile does not exist.")
    return value


def _read_optional(path):
    try:
        return read_json_bytes(path)
    except FileNotFoundError:
        return None


@contextmanager
def _disk_lock(destination):
    lock = destination.with_name(destination.name + ".lock")
    reject_reparse_chain(lock)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi
        import msvcrt

        handle = _winapi.CreateFile(str(lock), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                                    0x3, 0, 4, 0x00300000, 0)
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
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Unsafe configuration lock.")
        deadline = monotonic() + 1.5
        while True:
            try:
                acquire()
                break
            except OSError:
                if monotonic() >= deadline:
                    raise BackendError("CONFIG_CONFLICT", "Another writer holds the configuration lock.") from None
                sleep(0.025)
        try:
            yield
        finally:
            release()
    finally:
        os.close(fd)


def _restrict_backup(handle):
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor, acl = ctypes.c_void_p(), ctypes.c_void_p()
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    if not convert("D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        get_dacl = advapi.GetSecurityDescriptorDacl
        get_dacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                             ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
        present, defaulted = wintypes.BOOL(), wintypes.BOOL()
        if not get_dacl(descriptor, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        set_security = advapi.SetSecurityInfo
        set_security.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, *([ctypes.c_void_p] * 4)]
        set_security.restype = wintypes.DWORD
        error = set_security(handle, 1, 0x80000004, None, None, acl, None)
        if error:
            raise ctypes.WinError(error)
    finally:
        free(descriptor)


def _backup_legacy(path, raw):
    temp = path.with_name(f".studio-backup-{uuid4().hex}.tmp")
    created = False
    try:
        if os.name == "nt":
            import _winapi
            import msvcrt

            handle = _winapi.CreateFile(
                str(temp), _winapi.GENERIC_WRITE | 0x00040000, 0, 0, 1, 0x00300000, 0,
            )
            created = True
            try:
                _restrict_backup(handle)
                fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            except BaseException:
                _winapi.CloseHandle(handle)
                raise
        else:
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            created = True
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        while True:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = path.with_name(f"{path.name}.v1.1.{timestamp}.bak")
            try:
                if os.name == "nt":
                    retry_sharing(os.rename, temp, backup)
                else:
                    os.link(temp, backup)
                return
            except FileExistsError:
                sleep(0.001)
    finally:
        if created:
            temp.unlink(missing_ok=True)


def resolve_config_target(path: Path | None = None, *, root: Path = ROOT) -> tuple[Path, Path, Path]:
    example = (root / "config.example.json").absolute()
    local = root / "config.local.json"
    appdata = os.getenv("APPDATA")
    profile = Path(appdata) / "ClaudeVM-Studio" / "config.json" if appdata else local
    requested = Path(path) if path is not None else local if local.exists(follow_symlinks=False) else profile
    if path is None and not requested.exists(follow_symlinks=False):
        requested = local
    reject_reparse_chain(requested.absolute())
    requested = requested.resolve()
    destination = local.absolute() if requested == example or requested == example.resolve() else requested
    return destination, requested, example


class ConfigStore:
    def __init__(self, path: Path | None = None, *, mock=False, root=ROOT):
        self._lock = RLock()
        self._mock = mock
        self._example = (root / "config.example.json").absolute()
        try:
            self._destination, requested, self._example = resolve_config_target(path, root=root)
            self._disk_bytes = _read_optional(self._destination)
            self._source = requested if self._disk_bytes is not None and requested != self._example else self._example
            self._document = self._decode(self._disk_bytes if self._source != self._example else None)
        except (OSError, ValueError, RecursionError, BackendError):
            raise BackendError("CONFIG_INVALID", "The configuration file could not be loaded or is invalid.") from None

    def _decode(self, raw):
        value = redact_secrets(json.loads(raw.decode("utf-8-sig"))) if raw is not None else {}
        if not isinstance(value, dict):
            _catalog_error("The configuration must be an object.")
        if value.get("schema_version") == "2.0":
            return _normalize_catalog(value, self._destination.parent)
        config = merge(V1_1_DEFAULTS, value)
        if validate_profile(config, self._destination.parent if raw is not None else self._example.parent):
            _catalog_error("The legacy configuration is invalid.")
        return config

    @property
    def write_base(self):
        return self._destination.parent

    @property
    def is_catalog(self):
        with self._lock:
            return self._document["schema_version"] == "2.0"

    @staticmethod
    def _project(document):
        return _profile_projection(document, _active(document)) if document["schema_version"] == "2.0" else document

    def current(self, *, include_sampling=True):
        with self._lock:
            config = deepcopy(self._project(self._document))
            if not include_sampling:
                del config["sampling"]
            return config, self._source, self._source == self._example

    def active_profile(self):
        with self._lock:
            return deepcopy(_active(self._document)) if self.is_catalog else None

    def gateway_telemetry_scope(self):
        with self._lock:
            if not self.is_catalog:
                return False, False
            selected = _active(self._document)
            network = selected["network"]
            base = self._source.parent
            path = canonical_path(network["gateway_status_path"], base)
            if not path:
                return False, False

            def selectors(config):
                return {(canonical_host(port["host"]), port["port"]) for port in config["probe_ports"]
                        if port["id"] in ("socks", "vm_relay")}

            others = [p["network"] for p in self._document["profiles"]
                      if p["id"] != selected["id"] and canonical_path(p["network"]["gateway_status_path"], base) == path]
            return bool(others), any(selectors(other) == selectors(network) for other in others)

    def verify_active(self, verify):
        with self._lock:
            if self.is_catalog:
                document = deepcopy(self._document)
                active = _active(document)
                if len(document["profiles"]) > 1 or active["bridge"]["locked_dir"]:
                    verify(document, active, enforce_pins=len(document["profiles"]) > 1)

    def profile_list(self, profile_key=None):
        with self._lock:
            catalog = self._document if self.is_catalog else _promote(self._document)
            result = {
                "schema_version": self._document["schema_version"],
                "active_profile_id": catalog["active_profile_id"],
                "catalog_revision": catalog["topology_revision"] if self.is_catalog else 0,
                "profiles": [{key: p[key] for key in ("id", "profile_name", "account_label")} for p in catalog["profiles"]],
                "warnings": _catalog_collisions(catalog["profiles"], self._source.parent),
            }
            if profile_key is not None:
                result["profile"] = redact_secrets(self._find(catalog, profile_key))
            return result

    @staticmethod
    def _find(catalog, key):
        if not profile_id(key):
            raise BackendError("INVALID_PAYLOAD", "The profile ID is invalid.")
        for profile in catalog["profiles"]:
            if profile["id"] == key:
                return profile
        raise BackendError("NOT_FOUND", "The profile was not found.")

    def validate(self, payload):
        with self._lock:
            legacy = self._project(self._document)
            candidate = merge(legacy, payload)
            errors = validate_profile(candidate, self._destination.parent)
            if not errors and "companion_services" in payload:
                current = {service["id"]: service for service in legacy["companion_services"]}
                if any(
                    service[field] and service[field] != current.get(service["id"], {}).get(field)
                    for service in candidate["companion_services"] for field in COMMAND_FIELDS
                ):
                    errors.append("Executable commands must be edited manually in config.local.json.")
            warnings = []
            if not errors and self.is_catalog:
                try:
                    prepared = _normalize_catalog(self._patched_catalog(candidate), self._destination.parent)
                    warnings = _catalog_collisions(prepared["profiles"], self._destination.parent)
                except BackendError as exc:
                    errors.append(exc.message)
            return {"valid": not errors, "errors": errors, "warnings": warnings}

    def _patched_catalog(self, projection):
        document = deepcopy(self._document)
        profile = _active(document)
        locked = profile["bridge"]["locked_dir"]
        for key in SHARED_FIELDS:
            document[key] = projection[key]
        for key in PROFILE_FIELDS:
            profile[key] = deepcopy(projection[key])
        profile["bridge"]["locked_dir"] = locked
        return document

    def _observe_disk(self, *, memory=False):
        if self._mock or memory:
            return self._disk_bytes
        try:
            return _read_optional(self._destination)
        except (ImportError, OSError, ValueError, RecursionError):
            raise BackendError("CONFIG_WRITE_FAILED", "The configuration could not be read.") from None

    @staticmethod
    def _conflict():
        raise BackendError("CONFIG_CONFLICT", "The configuration changed on disk. Reload before saving.")

    def _persist(self, candidate, observed, *, memory=False):
        if not self._mock and not memory:
            path = self._destination

            def check():
                if path.resolve() == self._example or _read_optional(path) != observed:
                    self._conflict()

            serialized = json.dumps(candidate, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            raw = serialized.replace("\n", os.linesep).encode("utf-8")
            if len(raw) > MAX_JSON_BYTES:
                _catalog_error("The configuration exceeds the file size limit.")
            try:
                with _disk_lock(path):
                    # Comparing exact bytes also detects a missing file becoming present.
                    check()
                    if (observed is not None and candidate["schema_version"] == "2.0"
                            and json.loads(observed.decode("utf-8-sig")).get("schema_version", "1.1") == "1.1"):
                        _backup_legacy(path, observed)
                    atomic_json(path, candidate, before_replace=check)
            except (ImportError, OSError, ValueError, RecursionError):
                raise BackendError("CONFIG_WRITE_FAILED", "The configuration could not be saved.") from None
            self._disk_bytes = raw
            self._source = path
        self._document = candidate

    def save(self, patch, *, include_sampling=True, verify=None, before_commit=None):
        with self._lock:
            observed = self._observe_disk()
            if observed != self._disk_bytes:
                self._conflict()
            proposed_vm = patch.get("vm")
            if self.is_catalog and isinstance(proposed_vm, dict):
                current_vm = _active(self._document)["vm"]
                if any(key in proposed_vm and proposed_vm[key] != current_vm[key] for key in VM_IDENTITY):
                    raise BackendError("CONFIRM_BINDING_REQUIRED", "Edit VM identity from the profile editor.")
            result = self.validate(patch)
            if not result["valid"]:
                _catalog_error(result["errors"][0])
            candidate = merge(self._project(self._document), patch)
            if self.is_catalog:
                next_catalog = _normalize_catalog(self._patched_catalog(candidate), self._destination.parent)
                previous, profile = _active(self._document), _active(next_catalog)
                topology_changed = _topology(previous) != _topology(profile)
                enforce_pins = len(next_catalog["profiles"]) > 1
                cosmetic_only = bool(patch) and set(patch).issubset({"ui", "sampling", "polling"})
                if verify is not None and (
                    (enforce_pins and not (cosmetic_only and self._source != self._example))
                    or topology_changed
                    or self._source == self._example
                ):
                    verify(next_catalog, profile, enforce_pins=enforce_pins)
                if topology_changed:
                    if next_catalog["topology_revision"] >= MAX_REVISION:
                        _catalog_error("The catalog revision is exhausted.")
                    next_catalog["topology_revision"] += 1
                    if before_commit is not None:
                        before_commit(profile, previous)
                candidate = next_catalog
            self._persist(candidate, observed)
            return self.current(include_sampling=include_sampling)[0]

    def catalog_edit(self, operation, revision, *, key=None, patch=None, confirm_binding=False,
                     verify=None, before_commit=None, legacy_patch=None):
        with self._lock:
            memory = self._source == self._example
            observed = self._observe_disk(memory=memory)
            disk = self._document
            if observed != self._disk_bytes:
                if observed is None:
                    self._conflict()
                try:
                    disk = self._decode(observed)
                except (BackendError, ValueError, RecursionError):
                    self._conflict()
                if not self.is_catalog or disk["schema_version"] != "2.0":
                    self._conflict()
                if disk["topology_revision"] != self._document["topology_revision"]:
                    raise BackendError("PROFILE_CHANGED", "The disk catalog changed. Reopen Studio.")
                if (disk["active_profile_id"] != self._document["active_profile_id"]
                        or [(p["id"], _topology(p)) for p in disk["profiles"]] !=
                           [(p["id"], _topology(p)) for p in self._document["profiles"]]):
                    self._conflict()
            legacy = disk["schema_version"] == "1.1"
            actual_revision = 0 if legacy else disk["topology_revision"]
            if type(revision) is not int or revision != actual_revision:
                raise BackendError("PROFILE_CHANGED", "The profile catalog changed. Refresh and try again.")
            catalog = _promote(disk) if legacy else deepcopy(disk)
            if legacy_patch is not None:
                if (not legacy or operation != "create" or not isinstance(legacy_patch, dict)
                        or legacy_patch.keys() - {"account_label", "identity", "bridge"}
                        or not isinstance(legacy_patch.get("bridge", {}), dict)
                        or legacy_patch.get("bridge", {}).keys() - {"locked_dir"}
                        or contains_secrets(legacy_patch)):
                    _catalog_error("Legacy enrollment accepts account, identity and protected directory pins.")
                catalog["profiles"][0] = merge(_active(catalog), legacy_patch)
            previous = deepcopy(_active(catalog))
            profile = None
            changed = True
            if operation == "migrate":
                if not legacy:
                    return False
                profile = _active(catalog)
            elif operation == "create":
                if not profile_id(key) or not isinstance(patch, dict) or contains_secrets(patch):
                    _catalog_error("The new profile is invalid.")
                if any(p["id"] == key for p in catalog["profiles"]):
                    _catalog_error("The profile ID already exists.")
                profile = merge(_new_profile(key), patch)
                if profile["id"] != key:
                    _catalog_error("A profile ID cannot be changed.")
                catalog["profiles"].append(profile)
            else:
                profile = self._find(catalog, key)
                if operation == "switch":
                    if key == catalog["active_profile_id"]:
                        return False
                    catalog["active_profile_id"] = key
                    changed = False
                elif operation == "remove":
                    if legacy or len(catalog["profiles"]) == 1 or key == catalog["active_profile_id"]:
                        _catalog_error("The active or last profile cannot be removed.")
                    catalog["profiles"].remove(profile)
                    profile = None
                elif operation == "update":
                    if legacy or not isinstance(patch, dict) or contains_secrets(patch):
                        _catalog_error("Migrate to a catalog before editing profile bindings.")
                    original = profile
                    profile = merge(original, patch)
                    id_fields = [section for section in ("identity", "vm")
                                 if isinstance(patch.get(section), dict) and "vm_id" in patch[section]]
                    if len(id_fields) == 1:
                        section = id_fields[0]
                        other = "identity" if section == "vm" else "vm"
                        if isinstance(profile[other], dict):
                            profile[other]["vm_id"] = profile[section]["vm_id"]
                    if key != profile["id"]:
                        _catalog_error("A profile ID cannot be changed.")
                    if any(profile[field] != original[field] for field in ("identity", "vm")):
                        proposed_vm = profile["vm"]
                        if (profile["identity"] != original["identity"] or not isinstance(proposed_vm, dict)
                                or any(proposed_vm.get(f) != original["vm"][f]
                                       for f in ("provider", "vm_id", "vm_name", "computer_name"))):
                            if not confirm_binding:
                                raise BackendError("CONFIRM_BINDING_REQUIRED", "Confirm the VM identity edit.")
                    catalog["profiles"][catalog["profiles"].index(original)] = profile
                    changed = False
                else:
                    raise ValueError("Unknown catalog operation")
            base = self._destination.parent
            catalog = _normalize_catalog(catalog, base)
            if profile is not None:
                profile = self._find(catalog, profile["id"])
            enforce_pins = len(catalog["profiles"]) > 1
            if verify is not None and (profile is not None or enforce_pins):
                verify(catalog, profile or _active(catalog), enforce_pins=enforce_pins)
            if operation == "update":
                changed = _topology(original) != _topology(profile)
            catalog["topology_revision"] = actual_revision + int(changed)
            catalog = _normalize_catalog(catalog, base)
            if before_commit is not None and (legacy or operation == "switch" or
                    (operation == "update" and changed and key == catalog["active_profile_id"])):
                before_commit(_active(catalog), previous)
            self._persist(catalog, observed, memory=memory)
            return True
