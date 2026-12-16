"""Stateful in-memory backend with no external probes."""

from copy import deepcopy
from threading import RLock
from time import time

from .adapters.bridge import bridge_snapshot
from .adapters.services import service_snapshot
from .common import BackendError, iso_utc
from .config_store import VM_IDENTITY
from .isolation_audit import AuditBinding, report
from .rdp_dock import RdpDock, disconnected_layout
from .state import SnapshotState, connect_result, snapshot_for, validate_compute, with_rdp
from .tray import appearance_from_config, validate_appearance_patch
from .workspace_engine import WorkspaceEngine


class MockBackend:
    def __init__(self, store):
        self.store = store
        self._lock = RLock()
        self._writes = RLock()
        self._config, self._path, _ = store.current()
        self._catalog_bound = store.is_catalog
        self._active_profile = store.active_profile()
        self._switching = False
        self._rdp = disconnected_layout()
        self._rdp["resolution"] = "1440x900"
        self._started = time() - 120
        self._cpu_count = 4
        self._memory = None
        self._service_states = {}
        self._breaker = {"tripped": True, "reason": "", "until": None}
        self._sessions = {"default": {"session_id": "00000000-0000-4000-8000-000000000001", "updated_at": iso_utc()}}
        self._checked = iso_utc()
        self._service_checked = self._checked
        self._heartbeat = time() - 2
        self._call_history = [time() - age for age in (120, 600, 3600, 21600, 86400)]
        self.dock = RdpDock()
        self._layout_epoch = None
        self._layout_seq = 0
        self._state = None
        self._ui_appearance = appearance_from_config(self._config.get("ui"))
        self._workspace = WorkspaceEngine(
            mock=True,
            desktop=False,
            config_provider=self.get_config,
            profile_scope_provider=self._workspace_profile_scope,
        )

    def _workspace_profile_scope(self):
        with self._lock:
            vm = self._config["vm"]
            vm_id = (vm.get("vm_id") or "").strip().casefold()
            vm_name = (vm.get("vm_name") or "").strip().casefold()
            if self._active_profile is not None:
                pid = str(self._active_profile["id"]).strip().casefold()
                pin_vm_id = (self._active_profile.get("identity", {}).get("vm_id") or "").strip().casefold()
                return f"p:{pid}:{pin_vm_id or vm_id or vm_name}"
            return f"v1:{vm_id or vm_name or str(self._config.get('profile_name') or '').strip().casefold()}"

    def close(self):
        self._workspace.close()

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
            gpu_partition={"state": "detached", "adapter_count": 0},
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
        result["bridge"] = bridge_snapshot(
            {**config["bridge"], "config_path": ""},
            {
                "heartbeat_at": self._heartbeat,
                "guest_claude_installed": True,
                "guest_claude_logged_in": True,
                "guest_exit_ip": network["actual_exit_ip"],
                "queues": {"queued": 0, "running": 0, "completed": len(self._call_history)},
            } if config["bridge"]["enabled"] else {},
            self._call_history, self._breaker, self._sessions, now=now,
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
                        self._active_profile = self.store.active_profile()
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
        self._workspace.quiesce("Active profile changed.")
        self.dock.quiesce()

    def _reset_binding(self):
        self._rdp = disconnected_layout()
        self._layout_epoch = None
        self._layout_seq = 0
        self._cpu_count = 4
        self._memory = None
        self._started = self._heartbeat = None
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
                self._active_profile = self.store.active_profile()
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

    def vm_power(self, action, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            if action != "start":
                self._disconnect_rdp()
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

    def vm_apply_compute_preset(self, cpu_count=None, fixed_memory_mb=None, allow_restart=False, *,
                                expected_snapshot_epoch=None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            validate_compute(self._config["vm"], cpu_count, fixed_memory_mb)
            self._restart_for_preset(allow_restart)
            if cpu_count is not None:
                self._cpu_count = cpu_count
            if fixed_memory_mb is not None:
                self._memory = dict.fromkeys(("min_mb", "startup_mb", "max_mb"), fixed_memory_mb)
            return self.snapshot()["vm"]

    def vm_apply_memory_preset(self, preset_id, allow_restart, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            config = self._config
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

    def bridge_refresh_quota(self, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
            return self.snapshot()["bridge"]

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

    def workspace_list(self):
        return self._workspace.list_workspaces()

    def workspace_browse_dir(self):
        return self._workspace.browse_dir()

    def workspace_bind(
        self,
        host_path,
        *,
        name=None,
        slug=None,
        strict_ascii=True,
        ignore_patterns=None,
        expected_snapshot_epoch: str | None = None,
    ):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.bind_project(
            host_path,
            name=name,
            slug=slug,
            strict_ascii=strict_ascii,
            ignore_patterns=ignore_patterns,
        )

    def workspace_update(
        self,
        project_id,
        *,
        strict_ascii=None,
        ignore_patterns=None,
        name=None,
        expected_snapshot_epoch: str | None = None,
    ):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.update_project(
            project_id,
            strict_ascii=strict_ascii,
            ignore_patterns=ignore_patterns,
            name=name,
        )

    def workspace_unbind(self, project_id, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.unbind_project(project_id)

    def workspace_scan(self, project_id, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.scan_project(project_id)

    def workspace_run(
        self,
        project_id,
        prompt,
        *,
        model="opus",
        effort="auto",
        allow_bash=False,
        resume_mode="auto",
        max_turns=15,
        timeout_sec=0,
        expected_snapshot_epoch: str | None = None,
    ):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.start_run(
            project_id,
            prompt,
            model=model,
            effort=effort,
            allow_bash=allow_bash,
            resume_mode=resume_mode,
            max_turns=max_turns,
            timeout_sec=timeout_sec,
        )

    def workspace_poll(self, run_id, *, after_seq=0):
        return self._workspace.poll_run(run_id, after_seq=after_seq)

    def workspace_cancel(self, run_id, *, expected_snapshot_epoch: str | None = None):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.cancel_run(run_id)

    def workspace_diff(self, project_id, *, run_id=None):
        return self._workspace.get_diff(project_id, run_id=run_id)

    def workspace_apply(
        self,
        project_id,
        paths,
        *,
        run_id=None,
        force_conflicts=False,
        expected_snapshot_epoch: str | None = None,
    ):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.apply_changes(
            project_id,
            paths,
            run_id=run_id,
            force_conflicts=force_conflicts,
        )

    def workspace_discard(
        self,
        project_id,
        *,
        run_id=None,
        paths=None,
        expected_snapshot_epoch: str | None = None,
    ):
        with self._lock:
            self._require_action_epoch(expected_snapshot_epoch)
        return self._workspace.discard_changes(
            project_id,
            run_id=run_id,
            paths=paths,
        )
