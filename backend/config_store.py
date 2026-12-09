"""Load and atomically update a schema 1.1 profile."""

import ipaddress
import os
import re
import socket
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from threading import RLock
from urllib.parse import urlsplit
from uuid import UUID

from .common import (
    ROOT, BackendError, atomic_json, is_unsafe_path_str, read_json, reject_reparse_chain,
)


SECRET_KEYS = (
    "password", "passwd", "secret", "token", "apikey", "privatekey", "passphrase",
    "bearer", "cookie", "authorization",
)
COMMAND_FIELDS = ("inspect_command", "start_command", "stop_command")
BRIDGE_FILES = ("status_file", "call_history_file", "circuit_breaker_file", "sessions_file")
PRIVATE_RDP_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
ID = re.compile(r"[\w.-]{1,100}", re.ASCII)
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


def boolean(value):
    return type(value) is bool


def integer(minimum, maximum):
    return lambda value: type(value) is int and minimum <= value <= maximum


def choice(*values):
    return lambda value: string(value) and value in values


def ip_address(value):
    try:
        return value == "" or (string(value) and bool(ipaddress.ip_address(value)))
    except ValueError:
        return False


def vm_id(value):
    try:
        return value == "" or (string(value) and bool(UUID(value)))
    except ValueError:
        return False


def local_path(value):
    return string(value) and not is_unsafe_path_str(value)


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
    if value.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return address.is_loopback or any(address in net for net in PRIVATE_RDP_NETWORKS)


def trace_url(value):
    try:
        if value == "":
            return True
        if not nonempty(value) or "\\" in value:
            return False
        url = urlsplit(value)
        if (
            url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or url.port == 0
        ):
            return False
        host = url.hostname.rstrip(".")
        if not host or host == "localhost" or host.endswith(".local") or "%" in host:
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Reject alternate numeric IPv4 spellings as well.
            return re.fullmatch(r"(?:(?:0x[0-9a-f]+|[0-9]+)\.)*(?:0x[0-9a-f]+|[0-9]+)", host) is None
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return address.is_global and not address.is_multicast
    except ValueError:
        return False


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
PORT_CONFIG = {"id": identifier, "label": nonempty, "host": nonempty, "port": PORT}
PRESET = {"id": identifier, "label": nonempty, "min_mb": MEMORY, "startup_mb": MEMORY, "max_mb": MEMORY}
SERVICE = {
    "id": identifier, "name": nonempty, "description": string, "enabled": boolean,
    "probe_host": string, "probe_port": integer(0, 65535),
    "inspect_command": command, "start_command": command, "stop_command": command,
}
OPTIONAL_UI = {
    "color_style", "glass_opacity", "blur_px", "glow_intensity", "rim_intensity",
}
SCHEMA = {
    "schema_version": choice("1.1"),
    "profile_name": nonempty,
    "vm": {
        "provider": choice("hyperv"), "vm_name": string, "vm_id": vm_id,
        "computer_name": local_computer, "credential_ref": credential_path,
        "rdp": {
            "host": rdp_host, "port": PORT, "redirect_clipboard": boolean,
            "redirect_drives": boolean, "allowed_drive_letter": choice(""),
            "redirect_timezone": boolean, "redirect_audio_capture": boolean,
            "dpi_scale_percent": integer(100, 500),
        },
        "memory_presets_mb": [PRESET],
    },
    "network": {
        "gateway_name": nonempty, "gateway_task_name": string, "gateway_status_path": local_path,
        "probe_ports": [PORT_CONFIG], "expected_exit_ip": ip_address,
        "expected_country": lambda value: isinstance(value, str) and (
            not value or re.fullmatch(r"[A-Za-z]{2}", value) is not None
        ),
        "trace_url": trace_url,
    },
    "bridge": {
        "enabled": boolean, "root_dir": local_path, "daemon_task_name": string,
        **dict.fromkeys(BRIDGE_FILES, bridge_file),
        "default_model": nonempty,
        "plan": {
            "label": nonempty, "has_five_hour_limit": boolean, "has_weekly_limit": boolean,
            "has_weekly_opus_limit": boolean, "cooldown_sec": integer(0, 86400),
        },
    },
    "companion_services": [SERVICE],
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
    errors = list(field_errors(value, SCHEMA))
    if errors:
        return errors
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
    if any(rdp[key] for key in ("redirect_drives", "redirect_timezone", "redirect_audio_capture")):
        errors.append("Drive, timezone and audio capture redirection must stay disabled.")
    if base is not None:
        bridge = value["bridge"]
        locations = [
            ("vm.credential_ref", base, value["vm"]["credential_ref"]),
            ("network.gateway_status_path", base, value["network"]["gateway_status_path"]),
            ("bridge.root_dir", base, bridge["root_dir"]),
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


class ConfigStore:
    def __init__(self, path: Path | None = None, *, mock=False, root=ROOT):
        self._lock = RLock()
        self._mock = mock
        self._example = (root / "config.example.json").absolute()
        local = root / "config.local.json"
        appdata = os.getenv("APPDATA")
        profile = Path(appdata) / "ClaudeVM-Studio" / "config.json" if appdata else local
        try:
            requested = Path(path) if path is not None else local if local.exists(follow_symlinks=False) else profile
            if path is None and not requested.exists(follow_symlinks=False):
                requested = local
            reject_reparse_chain(requested.absolute())
            requested = requested.resolve()
            self._source = requested if requested.exists() else self._example
            self._destination = local.absolute() if requested == self._example else requested
            defaults = read_json(self._example)
            override = {} if self._source == self._example else read_json(self._source)
            if not isinstance(defaults, dict) or not isinstance(override, dict):
                raise ValueError
            self._config = merge(defaults, redact_secrets(override))
            if validate_profile(self._config, self._source.parent):
                raise ValueError
        except (OSError, ValueError, RecursionError):
            raise BackendError("CONFIG_INVALID", "The configuration file could not be loaded or is invalid.") from None

    def current(self) -> tuple[dict, Path, bool]:
        with self._lock:
            return deepcopy(self._config), self._source, self._source == self._example

    def validate(self, payload: dict) -> dict:
        with self._lock:
            candidate = merge(self._config, payload)
            errors = validate_profile(candidate, self._destination.parent)
            if not errors and "companion_services" in payload:
                current = {service["id"]: service for service in self._config["companion_services"]}
                if any(
                    service[field] and service[field] != current.get(service["id"], {}).get(field)
                    for service in candidate["companion_services"] for field in COMMAND_FIELDS
                ):
                    errors.append("Executable commands must be edited manually in config.local.json.")
        return {"valid": not errors, "errors": errors, "warnings": []}

    def save(self, patch: dict) -> dict:
        with self._lock:
            result = self.validate(patch)
            if not result["valid"]:
                raise BackendError("CONFIG_INVALID", result["errors"][0])
            candidate = merge(self._config, patch)
            if not self._mock:
                destination = self._destination
                try:
                    reject_reparse_chain(destination)
                    if destination.resolve() == self._example:
                        raise OSError
                    atomic_json(destination, candidate)
                except (OSError, ValueError) as exc:
                    raise BackendError("CONFIG_WRITE_FAILED", "The configuration could not be saved.") from exc
                self._source = destination
            self._config = candidate
            return deepcopy(candidate)
