"""Stateful in-memory backend with no external probes."""

from copy import deepcopy
from threading import RLock
from time import time

from .adapters.bridge import POWER_BUSY, bridge_snapshot
from .adapters.hyperv import CHECKS, gpu_partition, gpu_probe
from .adapters.services import service_snapshot
from .common import BackendError, iso_utc
from .config_store import VM_IDENTITY
from .isolation_audit import AuditBinding, report
from .rdp_dock import RdpDock, disconnected_layout
from .state import SnapshotState, connect_result, snapshot_for, validate_compute, with_rdp
from .tray import appearance_from_config, validate_appearance_patch


class MockBackend:
    def __init__(self, store):
        self.store = store
        self._lock = RLock()
        self._writes = RLock()
        self._config, self._path, _ = store.current()
        self._catalog_bound = store.is_catalog
        self._switching = False
        self._rdp = disconnected_layout()
        self._rdp["resolution"] = "1440x900"
        self._started = time() - 120
        self._cpu_count = 4
        self._memory = None
        self._gpu = gpu_partition({"state": "detached", "adapter_count": 0})
        self._service_states = {}
        self._breaker = {"tripped": True, "reason": "", "until": None}
        self._sessions = {"default": {"session_id": "00000000-0000-4000-8000-000000000001", "updated_at": iso_utc()}}
        self._checked = iso_utc()
        self._service_checked = self._checked
        now = time()
        self._heartbeat = now - 2
        self._call_history = [now - age for age in (120, 600, 3600, 21600, 86400)]
        self._live_job = {
            "active": True, "job_id": "job-20261216-020000-a1b2c3d4", "stage": "running",
            "mode": "code", "project_slug": "default", "model": "opus", "resolved_model": "claude-opus-5-6", "effort": "high",
            "started_at": iso_utc(now - 32), "updated_at": self._checked, "finished_at": None,
            "elapsed_ms": 32000, "session_id": self._sessions["default"]["session_id"],
            "phase": "writing_file", "turns_seen": 2, "stream_frames_seen": 148,
            "last_stream_at": self._checked, "thinking_blocks_seen": 2,
            "active_tool": "Write", "active_tool_target": "docs/architecture.md",
            "tool_stream_bytes": 4096, "partial_chars": 612, "api_retry_count": 0,
            "cancel_requested": False, "live_preview_kind": "tool_write",
            "live_preview_text": "# Architecture\n\nStudio reads the latest job status from the bridge.\n",
            "workspace_files": [{"path": "docs/architecture.md", "size_bytes": 4096, "updated_at": self._checked}],
            "recent_events": [
                {"at_ms": 1200, "kind": "read", "summary": "Read README.md"},
                {"at_ms": 30600, "kind": "write", "summary": "Writing docs/architecture.md"},
            ],
            "terminal_state": "", "error": "",
        }
        self.dock = RdpDock()
        self._layout_epoch = None
        self._layout_seq = 0
        self._state = None
        self._ui_appearance = appearance_from_config(self._config.get("ui"))

    def snapshot(self, cursor=None):
        with self._lock:
            now = time()
            values = self._values(now)
            if self._state is None:
                self._state = SnapshotState(values)
            else:
                self._state.commit(**values)
            return self._state.read(cursor, now=now)

    def _values(self, now):
        config = self._config
        result = snapshot_for(config, self._path.name, "mock")
        vm = result["vm"]
        presets = config["vm"]["memory_presets_mb"]
        memory = self._memory or next((p for p in presets if p["id"] == "balanced"), None)
        memory = memory or (presets[0] if presets else None)
        running = self._started is not None
        vm.update(
            state="Running" if running else "Off",
            uptime_sec=max(0, int(now - self._started)) if running else 0,
            uptime_started_at=iso_utc(self._started) if running else None,
            cpu_count=self._cpu_count, dynamic_memory=bool(memory and "id" in memory),
            gpu_partition=deepcopy(self._gpu),
            memory_startup_mb=memory["startup_mb"] if memory else 0,
            memory_assigned_mb=memory["startup_mb"] if running and memory else 0,
            memory_demand_mb=2048 if running else 0,
            memory_min_mb=memory["min_mb"] if memory else 0,
            memory_max_mb=memory["max_mb"] if memory else 0,
            host_ram_free_mb=16384, host_ram_total_mb=32768,
        )
        result["vm"] = with_rdp(vm, self._rdp)
        network = result["network"]
        if self._checked:
            network.update(
                gateway_state="online", actual_exit_ip=network["expected_exit_ip"],
                actual_country=network["expected_country"], exit_verified=bool(network["expected_exit_ip"]),
                latency_ms=36, last_checked_at=self._checked,
            )
            for port in network["ports"]:
                port["open"] = True
        active_job = self._live_job if self._live_job and self._live_job.get("active") is True else {}
        result["bridge"] = bridge_snapshot(
            {**config["bridge"], "config_path": ""},
            {
                "heartbeat_at": self._heartbeat,
                "guest_claude_installed": True,
                "guest_claude_logged_in": True,
                "guest_exit_ip": network["actual_exit_ip"],
                "active_job_id": active_job.get("job_id"),
                "active_job_stage": active_job.get("stage"),
                "queues": {"queued": 0, "running": int(bool(active_job)), "completed": len(self._call_history)},
            } if config["bridge"]["enabled"] else {},
            self._call_history, self._breaker, self._sessions, now=now, live_job=self._live_job,
        )
        result["companion_services"] = [self._service(service) for service in config["companion_services"]]
        return result

    def _service(self, config):
        running, checked = self._service_states.get(config["id"], (config["enabled"], self._service_checked))
        running = running and config["enabled"]
        return service_snapshot(
            config, running=running, healthy=running,
            summary="Healthy" if running else "Stopped", checked=checked,
        )

    def get_config(self):
        with self._lock:
            return deepcopy({key: value for key, value in self._config.items() if key != "sampling"})

    def get_ui_appearance(self):
        with self._lock:
            return dict(self._ui_appearance)

    def set_ui_appearance(self, payload):
        patch = validate_appearance_patch(payload)
        with self._lock:
            self._ui_appearance = {**self._ui_appearance, **patch}
            return dict(self._ui_appearance)

    def _require_epoch(self, expected, *, always=False):
        if self._switching:
            raise BackendError("PROFILE_CHANGED", "The active profile is changing.")
        if self._catalog_bound or (always and expected is not None):
            self.snapshot()
            self._state.require_epoch(expected)

    def _require_action_epoch(self, expected):
        if self._switching:
            raise BackendError("PROFILE_CHANGED", "The active profile is changing.")
        if self._catalog_bound or expected is not None:
            self.snapshot()
            self._state.require_epoch(expected)

    def catalog_action(self, operation, revision, **options):
        with self._writes:
            def before_commit(candidate, previous):
                with self._lock:
                    if (operation == "update" and self._rdp["connection_state"] in (1, 2)
                            and (candidate["identity"] != previous["identity"]
                                 or any(candidate["vm"][field] != previous["vm"][field] for field in VM_IDENTITY))):
                        raise BackendError("CONFIG_INVALID", "Disconnect the desktop before changing its VM identity.")
                self._quiesce_binding()

            try:
                edited = self.store.catalog_edit(operation, revision, before_commit=before_commit, **options)
                if edited:
                    with self._lock:
                        self._config, self._path, _ = self.store.current()
                        self._catalog_bound = self.store.is_catalog
                        if self._switching:
                            self._reset_binding()
            finally:
                with self._lock:
                    self._switching = False
            return self.snapshot() if operation == "switch" else self.store.profile_list()

    def studio_run_audit(self, profile_id, catalog_revision, *, audit_id=None):
        AuditBinding.from_store(self.store).select(profile_id, catalog_revision)
        return report(audit_id=audit_id)

    def studio_cancel_audit(self, *, expected_audit_id=None):
        with self._lock:
            if self._catalog_bound and not expected_audit_id:
                raise BackendError("CONFIG_INVALID", "An active audit_id is required to cancel a catalog audit.")
        return {"cancelled": False}

    def _quiesce_binding(self):
        with self._lock:
            self._switching = True
        self.dock.quiesce()

    def _reset_binding(self):
        self._rdp = disconnected_layout()
        self._layout_epoch = None
        self._layout_seq = 0
        self._cpu_count = 4
        self._memory = None
        self._gpu = gpu_partition({"state": "detached", "adapter_count": 0})
        self._started = self._heartbeat = None
        self._live_job = None
        self._checked = ""
        self._sessions = {}
        self._breaker = {"tripped": False, "reason": "", "until": None}
        self._call_history = []
        self._state = None

    def save_config(self, patch):
        with self._writes:
            patch = dict(patch)
            with self._lock:
                self._require_epoch(patch.pop("expected_snapshot_epoch", None))
            return self._save_config(patch)

    def _save_config(self, patch):
        try:
            config = self.store.save(patch, include_sampling=False, before_commit=lambda *_: self._quiesce_binding())
            with self._lock:
                previous_services = {s["id"]: s for s in self._config["companion_services"]}
                self._config, self._path, _ = self.store.current()
                self._service_states = {
                    s["id"]: self._service_states[s["id"]]
                    for s in config["companion_services"]
                    if s["id"] in self._service_states and s == previous_services.get(s["id"])
                }
                if self._switching:
                    self._reset_binding()
                self.snapshot()
            return config
        finally:
            with self._lock:
                self._switching = False

    def vm_connect(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            if self._started is None:
                self._started = time()
            self._rdp.update(attached=True, connection_state=1, status_text="Connected · Auto-fit")
            self.snapshot()
            return connect_result(self._rdp)

    def vm_disconnect(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            self._disconnect_rdp()
            self.snapshot()
            return {"status": "disconnected"}

    def _disconnect_rdp(self):
        self._rdp.update(attached=False, connection_state=0, status_text="Disconnected")

    def vm_power(self, action, *, force: bool = False, expected_snapshot_epoch: str | None = None):
        if type(force) is not bool or action not in ("start", "stop", "restart") or (force and action == "start"):
            raise BackendError("INVALID_PAYLOAD", "电源操作参数无效。")
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            if action != "start" and self._config["bridge"]["enabled"]:
                bridge = self.snapshot()["bridge"]
                if not force and ((self._live_job or {}).get("active") or bridge["active_job_id"]
                                  or bridge["queues"]["queued"] or bridge["queues"]["running"]):
                    raise BackendError("ACTION_BUSY", POWER_BUSY)
                if force and (self._live_job or {}).get("active"):
                    self._live_job.update(active=False, cancel_requested=True, terminal_state="cancelled",
                                          finished_at=iso_utc(), stage="finished", phase="cancelled")
            if action != "start":
                self._disconnect_rdp()
            if action != "start" or self._started is None:
                self._gpu["probe"] = None
            if action == "stop":
                self._started = None
            elif action == "restart" or self._started is None:
                self._started = time()
            return self.snapshot()["vm"]

    def _restart_for_preset(self, allow_restart):
        if self._started is not None:
            if allow_restart is not True:
                raise BackendError("CONFIRM_RESTART_REQUIRED", "Applying this preset requires restarting the VM.")
            self._disconnect_rdp()
            self._started = time()
            self._gpu["probe"] = None

    def vm_probe_gpu(self, expected_snapshot_epoch=None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            result = gpu_probe(self.snapshot()["vm"], {"checks": {k: {"status": "pass"} for k in CHECKS}})
            self._gpu["probe"] = result
            self.snapshot()
            return deepcopy(result)

    def vm_apply_compute_preset(self, cpu_count=None, fixed_memory_mb=None, allow_restart=False, *,
                                gpu_vram_percent: int | None = None,
                                expected_snapshot_epoch=None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            validate_compute(self._config["vm"], cpu_count, fixed_memory_mb, gpu_vram_percent)
            if gpu_vram_percent is not None and self._gpu["state"] != "attached":
                raise BackendError("GPU_NOT_ATTACHED", "请先开启显卡直通。")
            self._restart_for_preset(allow_restart)
            if gpu_vram_percent is not None:
                mb = self._gpu.get("host_vram_mb")
                self._gpu.update(quota_mode="capped", vram_quota_pct=gpu_vram_percent,
                                 vram_quota_mb=round(mb * gpu_vram_percent / 100) if mb else None)
            if cpu_count is not None:
                self._cpu_count = cpu_count
            if fixed_memory_mb is not None:
                self._memory = dict.fromkeys(("min_mb", "startup_mb", "max_mb"), fixed_memory_mb)
            return self.snapshot()["vm"]

    def vm_apply_memory_preset(self, preset_id, allow_restart, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            config = self._config
            if self._gpu["state"] in ("attached", "conflict"):
                raise BackendError("GPU_REQUIRES_FIXED_MEMORY", "显卡直通需要固定内存。")
            if self._gpu["state"] == "unknown":
                raise BackendError("GPU_STATE_UNKNOWN", "暂时无法确认显卡状态。")
            preset = next((p for p in config["vm"]["memory_presets_mb"] if p["id"] == preset_id), None)
            if preset is None:
                raise BackendError("NOT_FOUND", "The memory preset was not found.")
            self._restart_for_preset(allow_restart)
            self._memory = preset
            return self.snapshot()["vm"]

    def vm_toggle_clipboard(self, enabled, *, expected_snapshot_epoch: str | None = None):
        with self._writes:
            with self._lock:
                self._require_action_epoch(expected_snapshot_epoch)
            self._save_config({"vm": {"rdp": {"redirect_clipboard": enabled}}})
            return self.snapshot()["vm"]["policies"]

    def update_rdp_layout(self, layout):
        with self._lock:
            self._require_epoch(layout.get("expected_snapshot_epoch"))
            seq = layout.get("seq")
            if seq is not None:
                epoch = layout.get("epoch")
                newer = epoch is not None and (self._layout_epoch is None or epoch > self._layout_epoch)
                older = epoch is not None and self._layout_epoch is not None and epoch < self._layout_epoch
                if older or (not newer and seq <= self._layout_seq):
                    if layout.get("require_hidden_ack"):
                        raise BackendError("NATIVE_RDP_FAILED", "The native hide request is stale.")
                    return self._rdp.copy()
                if newer:
                    self._layout_epoch = epoch
                self._layout_seq = seq
            visible = self._rdp["attached"] and layout["visible"] and not layout["hidden"]
            if visible and layout["width"] and layout["height"]:
                self._rdp["resolution"] = f'{round(layout["width"])}x{round(layout["height"])}'
            self.snapshot()
            status = self._rdp.copy()
            state = self._state
            if isinstance(self.dock, RdpDock):
                layout = {**layout, "_generation": self.dock.layout_generation}
        native = self.dock.update_layout(layout)
        with self._lock:
            if self._switching or self._state is not state:
                raise BackendError("PROFILE_CHANGED", "The active profile changed. Refresh and try again.")
        if layout.get("require_hidden_ack"):
            if not native.get("hidden_ack"):
                raise BackendError("NATIVE_RDP_FAILED", "The native desktop did not acknowledge the hide.")
            status["hidden_ack"] = True
        return status

    def set_visible(self, _visible):
        pass

    def window_fullscreen(self, enabled, *, dark=False, animate=True, expected_snapshot_epoch=None):
        with self._lock:
            self._require_epoch(expected_snapshot_epoch)
        return self.dock.set_fullscreen(enabled, dark=dark, animate=animate)

    def network_verify(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            self._checked = iso_utc()
            return self.snapshot()["network"]

    def network_restart_gateway(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            self._checked = iso_utc()
            return self.snapshot()["network"]

    def service_action(self, service_id, action, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            config = self._config
            service = next((s for s in config["companion_services"] if s["id"] == service_id), None)
            if service is None:
                raise BackendError("NOT_FOUND", "The companion service was not found.")
            if action != "inspect" and not service["enabled"]:
                raise BackendError("CONFIG_INVALID", "Enable the companion service first.")
            running = self._service(service)["running"] if action == "inspect" else action == "start"
            self._service_states[service_id] = (running, iso_utc())
            return next(row for row in self.snapshot()["companion_services"] if row["id"] == service_id)

    def bridge_reset_breaker(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            self._breaker["tripped"] = False
            return self.snapshot()["bridge"]

    def bridge_reset_session(self, slug, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            if slug == "*":
                self._sessions.clear()
            elif self._sessions.pop(slug, None) is None:
                raise BackendError("NOT_FOUND", "The bridge session was not found.")
            return self.snapshot()["bridge"]

    def bridge_restart_daemon(self, *, force: bool = False, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            self._heartbeat = time()
            return self.snapshot()["bridge"]

    def bridge_cancel_job(self, job_id: str | None = None, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            if not self._config["bridge"]["enabled"]:
                raise BackendError("CONFIG_INVALID", "Configure the bridge and its state file first.")
            if (not self._live_job or self._live_job.get("active") is not True
                    or self._heartbeat is None or time() - self._heartbeat > 90):
                raise BackendError("NO_ACTIVE_JOB", "当前没有正在执行的桥接任务。")
            if job_id is not None and job_id != self._live_job["job_id"]:
                raise BackendError("NO_ACTIVE_JOB", "该任务已结束或不存在。")
            self._live_job = {**self._live_job, "cancel_requested": True, "updated_at": iso_utc()}
            return self.snapshot()["bridge"]

    def bridge_refresh_quota(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            return {**self.snapshot()["bridge"], "quota_refresh_state": "sampled"}

    def bridge_update_plan_settings(
        self, plan, *, effort=None, effort_revision=None, expected_snapshot_epoch: str | None = None,
    ):
        with self._writes:
            with self._lock:
                self._require_action_epoch(expected_snapshot_epoch)
            patch = {"plan": plan} if plan else {}
            if effort is not None:
                patch["default_effort"] = effort
            self._save_config({"bridge": patch})
            return self.snapshot()["bridge"]

    def tray_summary(self):
        full = self.snapshot()
        return {"snapshot_epoch": full["snapshot_epoch"], **{key: full[key] for key in ("vm", "network", "bridge")}}
