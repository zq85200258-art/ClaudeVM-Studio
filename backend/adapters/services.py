"""Inspect or control individually configured companion services."""

import subprocess

from ..common import BackendError, iso_utc
from .egress import tcp_open


def service_snapshot(config, *, running=False, healthy=False, summary="Not yet checked", checked=""):
    return {
        "id": config["id"],
        "name": config["name"],
        "description": config["description"],
        "enabled": config["enabled"],
        "running": running,
        "healthy": healthy,
        "summary": summary if config["enabled"] else "Disabled",
        "last_checked_at": checked,
    }


class ServiceAdapter:
    def __init__(self, config, base):
        self.config = config
        self.base = base

    def _run(self, action):
        argv = self.config[f"{action}_command"]
        try:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
            result = subprocess.run(
                argv, shell=False, timeout=15 if action != "inspect" else 4, cwd=self.base,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options,
            )
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise BackendError("COMMAND_FAILED", "The companion service command could not complete.") from exc
        return result.returncode == 0

    def inspect(self, *, running_hint=False, strict=False):
        cfg = self.config
        checked = iso_utc()
        if not cfg["enabled"]:
            return service_snapshot(cfg, checked=checked)
        has_command = bool(cfg["inspect_command"])
        has_port = bool(cfg["probe_host"] and cfg["probe_port"])
        try:
            command_ok = self._run("inspect") if has_command else False
        except BackendError:
            if strict:
                raise
            command_ok = False
        port_ok = tcp_open(cfg["probe_host"], cfg["probe_port"]) if has_port else False
        running = port_ok or command_ok or (running_hint and not (has_port or has_command))
        healthy = command_ok if has_command else port_ok
        if has_port:
            healthy = healthy and port_ok
        if healthy:
            summary = "Healthy"
        elif running:
            summary = "Running"
        else:
            summary = "Unavailable" if has_command or has_port else "No health probe configured"
        return service_snapshot(cfg, running=running, healthy=healthy, summary=summary, checked=checked)

    def action(self, action):
        if action == "inspect":
            return self.inspect(strict=True)
        if not self.config["enabled"] or not self.config[f"{action}_command"]:
            raise BackendError("CONFIG_INVALID", "Enable this service and configure the requested command first.")
        if not self._run(action):
            raise BackendError("COMMAND_FAILED", "The companion service command failed.")
        return self.inspect(running_hint=action == "start")
