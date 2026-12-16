"""Live state, with slow probes isolated from snapshot and layout calls."""

from contextlib import nullcontext, suppress
from copy import deepcopy
from random import uniform
from threading import Event, Lock, RLock, Thread
from time import monotonic, sleep, time
from uuid import UUID

from bridge.config_loader import config_from_overrides, installed_config

from .adapters.bridge import BridgeAdapter, render_bridge, status_signature
from .adapters.egress import STATUS_MAX_AGE_SEC, EgressAdapter, TraceCancellation, network_snapshot, tcp_open
from .adapters.hyperv import HyperVAdapter
from .adapters.services import ServiceAdapter
from .adapters.windows import restart_task
from .common import BackendError, as_dict, iso_utc, parse_time, read_json, read_telemetry
from .config_store import (
    VM_IDENTITY, _catalog_collisions, canonical_host, canonical_ip, canonical_mac, canonical_path, canonical_task,
)
from .isolation_audit import AuditBinding, AuditOperation, changed, inspect_isolation, report
from .rdp_dock import RdpDock, disconnected_layout
from .state import SnapshotState, connect_result, snapshot_for, validate_compute, with_rdp
from .tray import appearance_from_config, validate_appearance_patch
from .workspace_engine import WorkspaceEngine


class LiveBackend:
    def __init__(self, store, *, desktop=False, dock=None):
        self.store = store
        self.dock = dock if dock is not None else RdpDock(on_status_change=self._on_dock_status_change)
        if dock is not None and isinstance(self.dock, RdpDock) and self.dock._on_status_change is None:
            self.dock.set_status_callback(self._on_dock_status_change)
        self._desktop = desktop
        self._state_lock = Lock()
        self._action_lock = RLock()
        self._blocks = {key: Lock() for key in ("vm", "network", "bridge", "companion_services")}
        self._stopped = Event()
        self._wake = Event()
        self._medium_wake = Event()
        self._visible = True
        self._route_generation = 0
        self._route_ports = None
        self._telemetry_generation = None
        self._trace_slot = Lock()
        self._trace = None
        self._trace_status = ""
        self._trace_result = None
        self._trace_at = None
        self._trace_due = None
        self._restarting = False
        self._config, self._path, self._demo = store.current()
        self._catalog_bound = bool(store.is_catalog)
        self._audit_binding = AuditBinding.from_store(store)
        self._audit_operation = None
        self._active_profile = store.active_profile()
        self._telemetry_scope = store.gateway_telemetry_scope()
        self._profile_gen = 0
        self._switching = False
        self._candidate_bridge = None
        if self._catalog_bound and not self._demo:
            store.verify_active(self._verify_catalog)
        self._deep_pending = not self._demo and bool(self._config["network"]["trace_url"])
        self._bridge_adapter = BridgeAdapter(self._config["bridge"], self._path.parent)
        self._generations = dict.fromkeys(self._blocks, 0)
        self._state = SnapshotState(snapshot_for(self._config, self._path.name, "live"))
        self._snapshot = self._state.values
        self._bridge_sample = None
        self._rdp = None
        self._rdp_seq = 0
        self._ui_appearance = appearance_from_config(self._config.get("ui"))
        self._workspace = WorkspaceEngine(
            state_dir=self.store.write_base / "state",
            mock=False,
            desktop=self._desktop,
            dock=self.dock,
            vm_id_provider=self._workspace_vm_id,
            config_provider=self.get_config,
            profile_scope_provider=self._workspace_profile_scope,
        )
        self._worker = Thread(target=self._work, name="studio-refresh", daemon=True)
        self._medium_worker = Thread(target=self._work_medium, name="studio-inspect", daemon=True)
        self._worker.start()
        self._medium_worker.start()

    def _workspace_vm_id(self):
        with self._state_lock:
            return self._config["vm"].get("vm_id", "")

    def _workspace_profile_scope(self):
        with self._state_lock:
            vm = self._config["vm"]
            vm_id = (vm.get("vm_id") or "").strip().casefold()
            vm_name = (vm.get("vm_name") or "").strip().casefold()
            if self._active_profile is not None:
                pid = str(self._active_profile["id"]).strip().casefold()
                pin_vm_id = (self._active_profile.get("identity", {}).get("vm_id") or "").strip().casefold()
                return f"p:{pid}:{pin_vm_id or vm_id or vm_name}"
            return f"v1:{vm_id or vm_name or str(self._config.get('profile_name') or '').strip().casefold()}"

    def close(self):
        with self._state_lock:
            self._stopped.set()
            self._invalidate_route()
            if self._audit_operation is not None:
                self._audit_operation.cancel()
        self._wake.set()
        self._medium_wake.set()
        deadline = monotonic() + 2
        self._worker.join(timeout=2.0)
        self._medium_worker.join(timeout=max(0, deadline - monotonic()))
        self._workspace.close()

    def set_visible(self, visible):
        if self._visible != visible:
            self._visible = visible
            self._wake.set()
            self._medium_wake.set()

    def _sampling_delay(self, speed):
        config, _, _, _ = self._current()
        visibility = "visible" if self._visible else "hidden"
        return config["sampling"][f"{speed}_{visibility}_sec"]

    def snapshot(self, cursor=None):
        with self._state_lock:
            now = time()
            updates = {}
            if self._bridge_sample is not None:
                config, sample, effort = self._bridge_sample
                rendered = render_bridge(config, sample, now=now, effort=effort)
                prev_refresh_state = self._snapshot["bridge"].get("quota_refresh_state")
                if prev_refresh_state is not None:
                    rendered["quota_refresh_state"] = prev_refresh_state
                updates["bridge"] = rendered
            network = self._snapshot["network"]
            if self._expire_trace():
                updates["network"] = self._unverified(network)
            elif self._trace_result is None and self._config["network"]["gateway_status_path"]:
                checked = parse_time(network["last_checked_at"])
                if checked is not None and now - checked > STATUS_MAX_AGE_SEC and network["actual_exit_ip"]:
                    updates["network"] = self._unverified(network)
            self._state.commit(**updates)
            return self._state.read(cursor, now=now)

    def _on_dock_status_change(self, status):
        with self._state_lock:
            if self._switching or self._stopped.is_set():
                return
            generation = self._profile_gen
        self._publish_rdp(status, profile_gen=generation)
        self._wake.set()

    def tray_summary(self):
        with self._state_lock:
            now = time()
            updates = {}
            if self._bridge_sample is not None:
                config, sample, effort = self._bridge_sample
                status, calls, breaker, _sessions = sample
                bridge_view = render_bridge(config, (status, calls, breaker, ()), now=now, effort=effort)
            else:
                bridge_raw = self._snapshot["bridge"]
                bridge_view = {key: deepcopy(value) for key, value in bridge_raw.items() if key != "sessions"}
            network = self._snapshot["network"]
            if self._expire_trace():
                updates["network"] = self._unverified(network)
            elif self._trace_result is None and self._config["network"]["gateway_status_path"]:
                checked = parse_time(network["last_checked_at"])
                if checked is not None and now - checked > STATUS_MAX_AGE_SEC and network["actual_exit_ip"]:
                    updates["network"] = self._unverified(network)
            if updates:
                self._state.commit(**updates)
                network = self._snapshot["network"]
            vm = self._snapshot["vm"]
            quota = bridge_view.get("quota") or {}
            return {
                "snapshot_epoch": self._state.epoch,
                "vm": {
                    "name": vm.get("name"),
                    "state": vm.get("state"),
                    "memory_assigned_mb": vm.get("memory_assigned_mb"),
                    "memory_max_mb": vm.get("memory_max_mb"),
                    "rdp_state": vm.get("rdp_state"),
                    "rdp_resolution": vm.get("rdp_resolution"),
                },
                "network": {
                    "actual_country": network.get("actual_country"),
                    "actual_exit_ip": network.get("actual_exit_ip"),
                    "gateway_state": network.get("gateway_state"),
                    "exit_verified": network.get("exit_verified"),
                },
                "bridge": {
                    "enabled": bridge_view.get("enabled"),
                    "default_model": bridge_view.get("default_model"),
                    "guest_claude_logged_in": bridge_view.get("guest_claude_logged_in"),
                    "daemon_healthy": bridge_view.get("daemon_healthy"),
                    "circuit_breaker": dict(bridge_view.get("circuit_breaker") or {}),
                    "quota": {
                        "sampled_at": quota.get("sampled_at"),
                        "five_hour": dict(quota.get("five_hour") or {}),
                        "weekly": dict(quota.get("weekly") or {}),
                    },
                },
            }

    def _require_action_epoch_locked(self, expected_snapshot_epoch):
        if self._switching:
            raise BackendError("PROFILE_CHANGED", "The active profile is changing.")
        if self._catalog_bound or expected_snapshot_epoch is not None:
            self._state.require_epoch(expected_snapshot_epoch)

    def _current(self, section=None, *, require_local=False):
        with self._state_lock:
            if require_local and self._demo:
                raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
            return self._config, self._path.parent, self._generations.get(section), self._demo

    def _publish(self, section, value, section_generation, *, bridge_adapter=None, restarted=False, profile_gen=None):
        value = deepcopy(value)
        with self._state_lock:
            if (self._switching or section_generation != self._generations[section]
                    or profile_gen is not None and profile_gen != self._profile_gen):
                return False
            if section == "vm":
                previous = self._snapshot["vm"]
                start = parse_time(value["uptime_started_at"])
                old_start = parse_time(previous["uptime_started_at"])
                if (
                    not restarted and start is not None and old_start is not None
                    and value["uptime_sec"] >= previous["uptime_sec"] - 2
                    and abs(start - old_start) <= 10
                ):
                    value["uptime_started_at"] = previous["uptime_started_at"]
                if self._rdp is not None:
                    value = with_rdp(value, self._rdp)
            elif section == "bridge":
                self._bridge_sample = None
                if bridge_adapter is not None and bridge_adapter.cached_sample is not None:
                    self._bridge_sample = (bridge_adapter.config, bridge_adapter.cached_sample, bridge_adapter.cached_effort)
            self._state.commit(**{section: value})
            return True

    def _publish_rdp(self, status, seq=None, *, profile_gen=None, unchanged_since=None):
        status = dict(status)
        stamped = status.pop("_seq", None)
        if seq is None:
            seq = stamped
        with self._state_lock:
            if ((profile_gen is not None and profile_gen != self._profile_gen)
                    or (seq is not None and seq <= self._rdp_seq)
                    or (unchanged_since is not None and unchanged_since != self._rdp_seq)):
                return (self._rdp or disconnected_layout()).copy()
            vm = with_rdp(self._snapshot["vm"], status)
            if seq is not None:
                self._rdp_seq = seq
            elif unchanged_since is not None:
                self._rdp_seq += 1
            self._rdp = status
            self._state.commit(vm=vm)
            return status.copy()

    def _publish_rdp_failure(self, message, generation, previous_seq):
        tainted = isinstance(self.dock, RdpDock) and self.dock.tainted
        seq = self.dock._next_status_seq() if isinstance(self.dock, RdpDock) else None
        self._publish_rdp(
            {**disconnected_layout(), "connection_state": -1, "status_text": message},
            seq, profile_gen=generation, unchanged_since=None if tainted else previous_seq,
        )

    def _work(self):
        while not self._stopped.is_set():
            self._wake.clear()
            with self._state_lock:
                config, base, demo = self._config, self._path.parent, self._demo
                expected_vm_id = config["vm"].get("vm_id", "")
                generations = self._generations.copy()
                route = self._route_generation
                telemetry_scope = self._telemetry_scope
                adapter = self._bridge_adapter
                profile_gen = self._profile_gen
            if not demo:
                if self._blocks["bridge"].acquire(blocking=False):
                    try:
                        result = adapter.snapshot()
                        if not self._stopped.is_set():
                            self._publish("bridge", result, generations["bridge"], bridge_adapter=adapter, profile_gen=profile_gen)
                    except Exception:
                        pass
                    finally:
                        self._blocks["bridge"].release()
                try:
                    self._sample_network(EgressAdapter(config["network"], base), route, generations["network"],
                                         telemetry_scope=telemetry_scope, expected_vm_id=expected_vm_id)
                except Exception:
                    pass
            self._wake.wait(self._sampling_delay("fast"))

    def _work_medium(self):
        while not self._stopped.is_set():
            self._medium_wake.clear()
            with self._state_lock:
                config, base, demo = self._config, self._path.parent, self._demo
                generations = self._generations.copy()
                profile_gen = self._profile_gen
                auto = self._deep_pending or (self._trace_due is not None and monotonic() >= self._trace_due)
            if not demo:
                if auto:
                    try:
                        self._run_trace(automatic=True)
                    except Exception:
                        pass
                for section, inspect in (("vm", self._refresh_vm), ("companion_services", self._refresh_services)):
                    if self._stopped.is_set():
                        return
                    block = self._blocks[section]
                    if section == "vm":
                        if block.locked():
                            continue
                    elif not block.acquire(blocking=False):
                        continue
                    try:
                        result = inspect(config, base)
                        if not self._stopped.is_set() and (section != "vm" or not block.locked()):
                            self._publish(section, result, generations[section], profile_gen=profile_gen)
                    except Exception:
                        pass
                    finally:
                        if section != "vm":
                            block.release()
            delay = self._sampling_delay("medium")
            with self._state_lock:
                if self._trace_due is not None:
                    delay = min(delay, max(0, self._trace_due - monotonic()))
            self._medium_wake.wait(delay)

    def _refresh_vm(self, config, _base):
        return HyperVAdapter(config["vm"]).inspect()

    def _refresh_bridge(self, config, base):
        return self._bridge_adapter.snapshot()

    def _refresh_services(self, config, base):
        with self._state_lock:
            previous = {s["id"]: s["running"] for s in self._snapshot["companion_services"]}
        results = []
        for service in config["companion_services"]:
            if self._stopped.is_set():
                break
            results.append(ServiceAdapter(service, base).inspect(running_hint=previous.get(service["id"], False)))
        return results

    @staticmethod
    def _route_selectors(ports):
        return {(canonical_host(port["host"]), port["port"]) for port in ports}

    @staticmethod
    def _read_selected_bridge(profile, base, *, strict, enroll):
        bridge = profile["bridge"]
        if not bridge["enabled"]:
            return None
        locked = bridge["locked_dir"]
        try:
            if not locked and bridge["config_path"] and enroll:
                operator = config_from_overrides(read_json(base / bridge["config_path"]))
                locked = operator["host"]["locked_dir"]
            if not locked:
                if strict:
                    raise ValueError
                return None
            directory = (base / locked).resolve()
            selected = installed_config(directory / "bin" / "bridge.config.local.json")
            host = selected["host"]
            if (canonical_path(locked, base) != canonical_path(host["locked_dir"], base)
                    or not bridge["root_dir"] or not bridge["daemon_task_name"]
                    or canonical_path(bridge["root_dir"], base) != canonical_path(host["bridge_root"], base)
                    or canonical_task(bridge["daemon_task_name"]) != canonical_task(host["daemon_task_name"])):
                raise ValueError
            gateway, network = selected["gateway"], profile["network"]
            if gateway["enabled"] and (
                    canonical_task(network["gateway_task_name"]) != canonical_task(gateway["task_name"])
                    or canonical_path(network["gateway_status_path"], base) != canonical_path(gateway["status_file"], base)
                    or canonical_ip(network["expected_exit_ip"]) != canonical_ip(gateway["expected_exit_ip"])
                    or network["expected_country"].upper() != gateway["expected_country"].upper()
                    or network["trace_url"] != gateway["trace_url"]
                    or LiveBackend._route_selectors(port for port in network["probe_ports"]
                                                   if port["id"] in ("socks", "vm_relay"))
                    != LiveBackend._route_selectors(gateway["probe_ports"])):
                raise ValueError
            # Effort updates target the selected instance's operator configuration.
            if bridge["config_path"]:
                operator_path = host["operator_config_path"]
                if not operator_path or canonical_path(bridge["config_path"], base) != canonical_path(operator_path, base):
                    raise ValueError
            bridge["locked_dir"] = host["locked_dir"]
            return selected
        except (OSError, TypeError, KeyError, ValueError):
            raise BackendError("CONFIG_INVALID", "The enabled Bridge binding does not match its installed instance.") from None

    def _verify_catalog(self, catalog, profile, *, enforce_pins, enroll=False):
        if self._demo and not enforce_pins:
            return
        base = self.store.write_base
        resolved, credentials = {}, {}
        try:
            inventory = HyperVAdapter.inventory()
        except BackendError:
            if enforce_pins:
                raise BackendError("CONFIG_INVALID", "The local VM inventory could not be verified.") from None
            inventory = []
        for item in catalog["profiles"]:
            vm, pins = item["vm"], item["identity"]
            target = item["id"] == profile["id"]
            if not enforce_pins and not target:
                continue
            installed = None
            if target or enroll or enforce_pins:
                try:
                    installed = self._read_selected_bridge(item, base, strict=enforce_pins, enroll=enroll)
                except BackendError:
                    if enforce_pins or not enroll:
                        raise
            if not vm["vm_id"] and not vm["vm_name"] and not enforce_pins and enroll:
                continue
            try:
                binding = HyperVAdapter(vm).resolve(inventory)
                guid = str(UUID(binding["vm_id"]))
                macs = [canonical_mac(mac) for mac in binding["static_macs"] if mac]
            except (BackendError, KeyError, TypeError, ValueError):
                if not enforce_pins and (enroll or not any(pins.values()) and installed is None):
                    continue
                raise BackendError("CONFIG_INVALID", "The exact local VM binding could not be verified.") from None
            if pins["vm_id"] and pins["vm_id"] != guid:
                raise BackendError("CONFIG_INVALID", "The VM ID pin does not match local inventory.")
            if pins["static_mac"] and macs.count(pins["static_mac"]) != 1:
                raise BackendError("CONFIG_INVALID", "The static MAC pin must select exactly one VM adapter.")
            if installed is not None:
                guest = installed["vm"]
                if installed.get("host"):
                    credentials[item["id"]] = canonical_path(installed["host"]["credential_xml"], base)
                if (guest["id"] and str(UUID(guest["id"])) != guid
                        or guest["name"].casefold() != binding["vm_name"].casefold()):
                    raise BackendError("CONFIG_INVALID", "The Bridge VM does not match the selected VM.")
                for field in ("guest_computer_name", "guest_username"):
                    if pins[field] and pins[field].casefold() != guest[field].casefold():
                        raise BackendError("CONFIG_INVALID", "The Bridge guest principal does not match its pins.")
                    if enroll:
                        pins[field] = pins[field] or guest[field]
            if enroll:
                if not pins["static_mac"] and len(macs) == 1:
                    pins["static_mac"] = macs[0]
                pins["vm_id"] = vm["vm_id"] = guid
                vm["vm_name"] = binding["vm_name"]
            if enforce_pins and (not all(pins[field] for field in
                    ("vm_id", "static_mac", "guest_computer_name", "guest_username"))
                    or not vm["credential_ref"] or not item["account_label"]):
                raise BackendError("CONFIG_INVALID", "Enroll the VM, guest, credential reference and account pins before adding live profiles.")
            resolved[item["id"]] = binding
        for item in catalog["profiles"]:
            locked = canonical_path(item["bridge"]["locked_dir"], base)
            if item["bridge"]["enabled"] and locked and any(
                key != item["id"] and (path == locked or path.startswith(locked + "/"))
                for key, path in credentials.items()
            ):
                raise BackendError("CONFIG_INVALID", "A Bridge credential export is inside another locked directory.")
        _catalog_collisions(catalog["profiles"], base, resolved)

    def get_config(self):
        with self._state_lock:
            return deepcopy({key: value for key, value in self._config.items() if key != "sampling"})

    def get_ui_appearance(self):
        with self._state_lock:
            return dict(self._ui_appearance)

    def set_ui_appearance(self, payload):
        patch = validate_appearance_patch(payload)
        with self._state_lock:
            self._ui_appearance = {**self._ui_appearance, **patch}
            return dict(self._ui_appearance)

    def save_config(self, patch):
        with self._action_lock:
            patch = dict(patch)
            epoch = patch.pop("expected_snapshot_epoch", None)
            with self._state_lock:
                if self._catalog_bound:
                    self._state.require_epoch(epoch)
            return self._save_config(patch)

    def studio_run_audit(self, profile_id, catalog_revision, *, audit_id: str | None = None):
        with self._state_lock:
            binding = self._audit_binding
            profile = binding.select(profile_id, catalog_revision)
            if self._switching or self._stopped.is_set():
                raise changed()
            if binding.demo:
                return report(audit_id=audit_id)
            if self._audit_operation is not None and not self._audit_operation.retired:
                raise BackendError("AUDIT_BUSY", "An isolation audit is already running.")
            operation = self._audit_operation = AuditOperation(audit_id=audit_id)
            generation = self._profile_gen

        try:
            result = operation.run(lambda: inspect_isolation(binding, profile, operation, self._read_selected_bridge))
            with self._state_lock:
                if generation != self._profile_gen or not binding.same_topology(self._audit_binding):
                    raise changed()
                if operation.reason == "AUDIT_CANCELLED":
                    raise BackendError("AUDIT_CANCELLED", "The isolation audit was cancelled.")
                return result
        finally:
            with self._state_lock:
                operation.release()
                if operation.retired:
                    self._audit_operation = None

    def studio_cancel_audit(self, *, expected_audit_id: str | None = None):
        with self._state_lock:
            if self._catalog_bound and not expected_audit_id:
                raise BackendError("CONFIG_INVALID", "An active audit_id is required to cancel a catalog audit.")
            op = self._audit_operation
            if op is None or op.released or op.reason is not None:
                return {"cancelled": False}
            if expected_audit_id is not None and op.audit_id != expected_audit_id:
                return {"cancelled": False}
            op.cancel()
            return {"cancelled": True}

    def _set_audit_binding(self, binding):
        # Caller holds the state lock. Cosmetic edits keep the current operation.
        if self._audit_operation is not None and not binding.same_topology(self._audit_binding):
            self._audit_operation.cancel("PROFILE_CHANGED")
        self._audit_binding = binding

    def _quiesce_profile(self, candidate, _previous):
        projection = {key: value for key, value in candidate["bridge"].items() if key != "locked_dir"}
        self._candidate_bridge = BridgeAdapter(projection, self.store.write_base)
        with self._state_lock:
            self._switching = True
            self._profile_gen += 1
            self._restarting = False
            self._invalidate_route()
            generation, previous_seq = self._profile_gen, self._rdp_seq
            if self._audit_operation is not None:
                self._audit_operation.cancel("PROFILE_CHANGED")
        self._workspace.quiesce("Active profile changed.")
        try:
            if self._desktop:
                self.dock.quiesce()
        except Exception:
            self._publish_rdp_failure("RDP detach failed", generation, previous_seq)
            raise BackendError("NATIVE_RDP_FAILED", "The previous desktop did not acknowledge detachment.") from None
        self._publish_rdp(self.dock._disconnected() if isinstance(self.dock, RdpDock) else disconnected_layout())

    def _resume_profile(self):
        config, path, demo = self.store.current()
        active = self.store.active_profile()
        telemetry_scope = self.store.gateway_telemetry_scope()
        fresh = snapshot_for(config, path.name, "live")
        audit_binding = AuditBinding.from_store(self.store)
        adapter = self._candidate_bridge or BridgeAdapter(config["bridge"], path.parent)
        self._candidate_bridge = None
        with self._state_lock:
            for section in self._generations:
                self._generations[section] += 1
            self._config, self._path, self._demo = config, path, demo
            self._active_profile = active
            self._telemetry_scope = telemetry_scope
            self._catalog_bound = True
            self._set_audit_binding(audit_binding)
            self._state = SnapshotState(fresh)
            self._snapshot = self._state.values
            self._bridge_adapter = adapter
            self._bridge_sample = self._rdp = None
            self._rdp_seq = 0
            self._route_ports = self._telemetry_generation = None
            self._invalidate_route()
            self._switching = False
            if not demo and config["network"]["trace_url"]:
                self._deep_pending = True
                self._schedule_trace()
        self._wake.set()
        self._medium_wake.set()

    def _clear_pending_binding(self):
        self._candidate_bridge = None
        with self._state_lock:
            if self._switching:
                self._switching = False
                self._deep_pending = not self._demo and bool(self._config["network"]["trace_url"])
                self._wake.set()
                self._medium_wake.set()

    def catalog_action(self, operation, revision, **options):
        with self._action_lock:
            was_catalog = self._catalog_bound

            def verify(catalog, profile, *, enforce_pins):
                if self._demo:
                    return
                self._verify_catalog(catalog, profile, enforce_pins=enforce_pins,
                                     enroll=operation == "migrate" or not was_catalog)

            def before_commit(candidate, previous):
                if (operation == "update" and self.snapshot()["vm"]["rdp_state"] in ("connecting", "connected")
                        and (candidate["identity"] != previous["identity"] or any(
                            candidate["vm"][field] != previous["vm"][field] for field in VM_IDENTITY))):
                    raise BackendError("CONFIG_INVALID", "Disconnect the desktop before changing its VM identity.")
                self._quiesce_profile(candidate, previous)

            try:
                edited = self.store.catalog_edit(operation, revision, verify=verify,
                                                 before_commit=before_commit, **options)
                if edited and (self._switching or not was_catalog):
                    self._resume_profile()
                elif edited:
                    self._apply_saved_config(self.store.current()[0])
            finally:
                self._clear_pending_binding()
            return self.snapshot() if operation == "switch" else self.store.profile_list()

    def _save_config(self, patch, *, preserve_bridge=False):
        cosmetic_only = (
            bool(patch)
            and set(patch).issubset({"ui", "sampling", "polling"})
            and self._catalog_bound
            and not self._demo
        )
        try:
            config = self.store.save(
                patch, verify=None if cosmetic_only else self._verify_catalog,
                before_commit=self._quiesce_profile if self._catalog_bound else None,
            )
            if self._switching:
                self._resume_profile()
                return self.get_config()
            return self._apply_saved_config(config, preserve_bridge=preserve_bridge)
        finally:
            self._clear_pending_binding()

    def _apply_saved_config(self, config, *, preserve_bridge=False):
        _, path, demo = self.store.current()
        telemetry_scope = self.store.gateway_telemetry_scope()
        vm_target_changed = any(config["vm"][field] != self._config["vm"][field] for field in VM_IDENTITY)
        rdp_config_changed = any(config["vm"][field] != self._config["vm"][field] for field in ("credential_ref", "rdp"))
        if self._desktop and (vm_target_changed or rdp_config_changed):
            with self._blocks["vm"]:
                with self._state_lock:
                    generation, previous_seq = self._profile_gen, self._rdp_seq
                try:
                    self._publish_rdp(self.dock.disconnect(), profile_gen=generation)
                except BackendError:
                    self._publish_rdp_failure("RDP disconnect failed", generation, previous_seq)
        fresh = snapshot_for(config, path.name, "live")
        audit_binding = AuditBinding.from_store(self.store)
        with self._state_lock:
            self._set_audit_binding(audit_binding)
            binding_changed = demo != self._demo or path.parent != self._path.parent
            for section in self._blocks:
                changed = binding_changed or config[section] != self._config[section]
                if changed:
                    self._generations[section] += 1
                if not changed or (section == "bridge" and preserve_bridge):
                    fresh[section] = self._snapshot[section]
            if not vm_target_changed and not binding_changed:
                fresh["vm"] = {
                    **self._snapshot["vm"],
                    "policies": {
                        **self._snapshot["vm"]["policies"],
                        "clipboard_enabled": config["vm"]["rdp"]["redirect_clipboard"],
                    },
                }
            if self._rdp is not None:
                fresh["vm"] = with_rdp(fresh["vm"], self._rdp)
            if binding_changed or config["bridge"] != self._config["bridge"]:
                self._bridge_adapter = BridgeAdapter(config["bridge"], path.parent)
                if not preserve_bridge:
                    self._bridge_sample = None
            route_changed = (binding_changed or config["network"] != self._config["network"]
                             or telemetry_scope != self._telemetry_scope)
            self._telemetry_scope = telemetry_scope
            schedule_changed = config["sampling"] != self._config["sampling"]
            self._config, self._path, self._demo = config, path, demo
            if route_changed:
                self._restarting = False
                fresh["network"] = network_snapshot(config["network"])
                self._invalidate_route()
                self._route_ports = None
                self._telemetry_generation = None
                self._deep_pending = not demo and bool(config["network"]["trace_url"])
            elif schedule_changed and config["network"]["trace_url"]:
                self._schedule_trace()
            if vm_target_changed or binding_changed:
                self._state = SnapshotState(fresh)
                self._snapshot = self._state.values
            else:
                self._state.commit(**fresh)
        self._wake.set()
        self._medium_wake.set()
        return {key: value for key, value in config.items() if key != "sampling"}

    def vm_connect(self, *, expected_snapshot_epoch: str | None = None):
        with self._action_lock, self._blocks["vm"]:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
            self.dock.ensure_available()
            config, base, _, _ = self._current(require_local=True)
            vm_config = config["vm"]
            adapter = HyperVAdapter(vm_config)
            self._begin_vm_action()
            try:
                adapter.power("start")
            finally:
                self._wake.set()
                self._medium_wake.set()
            rdp = vm_config["rdp"]
            deadline = monotonic() + 8
            while not tcp_open(rdp["host"], rdp["port"]):
                if monotonic() >= deadline:
                    self._wake.set()
                    self._medium_wake.set()
                    raise BackendError("VM_OFFLINE", "The VM's RDP relay did not become reachable.")
                sleep(0.25)
            status = self._connect_dock(vm_config, base)
            status = self._publish_rdp(status)
            self._wake.set()
            self._medium_wake.set()
            if status["connection_state"] == 0:
                return {"status": "disconnected", "message": "The desktop RDP session is unavailable."}
            return connect_result(status)

    def _connect_dock(self, vm, base):
        profile = self._active_profile
        if profile is not None and isinstance(self.dock, RdpDock):
            return self.dock.connect(vm, base, expected_principal=profile["identity"])
        return self.dock.connect(vm, base)

    def vm_disconnect(self, *, expected_snapshot_epoch: str | None = None):
        with self._action_lock, self._blocks["vm"]:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
                generation = self._profile_gen
            self._publish_rdp(self.dock.disconnect(), profile_gen=generation)
            return {"status": "disconnected"}

    def _begin_vm_action(self):
        with self._state_lock:
            self._generations["vm"] += 1
            return self._generations["vm"]

    def vm_power(self, action, *, expected_snapshot_epoch: str | None = None):
        with self._action_lock, self._blocks["vm"]:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
            config, _, _, _ = self._current(require_local=True)
            section_generation = self._begin_vm_action()
            adapter = HyperVAdapter(config["vm"])
            adapter.power(action)
            if action != "start":
                self._publish_rdp(self.dock.disconnect())
            self._publish("vm", adapter.inspect(), section_generation, restarted=action == "restart")
            return self.snapshot()["vm"]

    def vm_apply_compute_preset(self, cpu_count=None, fixed_memory_mb=None, allow_restart=False, *,
                                expected_snapshot_epoch=None):
        with self._action_lock, self._blocks["vm"]:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
            config, _, _, _ = self._current(require_local=True)
            validate_compute(config["vm"], cpu_count, fixed_memory_mb)
            memory = None
            if fixed_memory_mb is not None:
                memory = {"dynamic_memory": False, "memory_startup_mb": fixed_memory_mb,
                          "memory_min_mb": fixed_memory_mb, "memory_max_mb": fixed_memory_mb}
            return self._apply_compute(config, cpu_count, memory, allow_restart)

    def vm_apply_memory_preset(self, preset_id, allow_restart, *, expected_snapshot_epoch: str | None = None):
        with self._action_lock, self._blocks["vm"]:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
            config, _, _, _ = self._current(require_local=True)
            preset = next((p for p in config["vm"]["memory_presets_mb"] if p["id"] == preset_id), None)
            if preset is None:
                raise BackendError("NOT_FOUND", "The memory preset was not found.")
            memory = {"dynamic_memory": True, "memory_startup_mb": preset["startup_mb"],
                      "memory_min_mb": preset["min_mb"], "memory_max_mb": preset["max_mb"]}
            return self._apply_compute(config, None, memory, allow_restart)

    @staticmethod
    def _check_dynamic_gpu(vm):
        state = (vm.get("gpu_partition") or {}).get("state")
        if state in ("attached", "conflict"):
            raise BackendError("GPU_REQUIRES_FIXED_MEMORY", "GPU partitions require fixed memory.")
        if state not in ("detached", "unavailable"):
            raise BackendError("GPU_STATE_UNKNOWN", "The GPU partition could not be verified.")

    def _apply_compute(self, config, cpu_count, memory, allow_restart):
        adapter = HyperVAdapter(config["vm"])
        before = adapter.inspect()
        if before["state"] not in ("Running", "Off"):
            raise BackendError("VM_STATE_UNSUPPORTED", "Apply presets only to a running or stopped VM.")
        running = before["state"] == "Running"
        if memory and memory["dynamic_memory"]:
            self._check_dynamic_gpu(before)
        if running and allow_restart is not True:
            raise BackendError("CONFIRM_RESTART_REQUIRED", "Applying this preset requires restarting the VM.")
        fields = ("cpu_count", "dynamic_memory", "memory_startup_mb", "memory_min_mb", "memory_max_mb")
        original = {key: before[key] for key in fields}
        if not (original["cpu_count"] > 0 and
                0 < original["memory_min_mb"] <= original["memory_startup_mb"] <= original["memory_max_mb"]):
            raise BackendError("COMPUTE_VERIFY_FAILED", "The original VM settings could not be verified.")
        target = {**original, **(memory or {}), "cpu_count": cpu_count or original["cpu_count"]}
        available = before["host_ram_free_mb"] + (before["memory_assigned_mb"] if running else 0)
        if target["cpu_count"] > adapter.host_logical_cpus() or target["memory_startup_mb"] > available:
            raise BackendError("HOST_RESOURCES_INSUFFICIENT", "Insufficient host processors or free memory.")

        guard = (self._bridge_adapter.hold_restart_guard()
                 if running and config["bridge"]["enabled"] else nullcontext())
        with guard as recheck:
            if running:
                if recheck:
                    recheck()
                try:
                    if self.dock.quiesce() is False:
                        raise RuntimeError
                except Exception:
                    raise BackendError("NATIVE_RDP_FAILED", "The desktop did not acknowledge detachment.") from None
                self._publish_rdp(disconnected_layout())
                if recheck:
                    recheck()
            generation = self._begin_vm_action()
            try:
                if running:
                    adapter.power("stop")
                self._write_compute(adapter, original, target, change_cpu=cpu_count is not None,
                                    change_memory=memory is not None, running=running)
            finally:
                self._publish("vm", adapter.inspect(), generation, restarted=running)
        return self.snapshot()["vm"]

    @staticmethod
    def _verify_compute(vm, expected):
        if vm["state"] != "Off" or any(vm.get(key) != value for key, value in expected.items()):
            raise BackendError("COMPUTE_VERIFY_FAILED", "Hyper-V settings differ from the expected values.")
        if expected.get("dynamic_memory") is True:
            LiveBackend._check_dynamic_gpu(vm)

    @staticmethod
    def _start_compute(adapter):
        adapter.power("start")
        if adapter.inspect()["state"] != "Running":
            raise BackendError("COMPUTE_VERIFY_FAILED", "The VM did not return to Running.")

    def _restore_compute(self, adapter, original, attempted_cpu, attempted_memory):
        # A timed-out setter may already have committed. Restore each changed
        # field independently and use readback as the final authority.
        current = adapter.inspect()
        if current["state"] == "Off":
            if attempted_memory and any(current[k] != original[k] for k in original if k != "cpu_count"):
                with suppress(BackendError):
                    if original["dynamic_memory"]:
                        self._check_dynamic_gpu(current)
                    adapter.set_memory(original)
            if attempted_cpu and current["cpu_count"] != original["cpu_count"]:
                with suppress(BackendError):
                    adapter.set_cpu(original["cpu_count"])
        self._verify_compute(adapter.inspect(), original)

    def _write_compute(self, adapter, original, target, *, change_cpu, change_memory, running):
        attempted_cpu = attempted_memory = False
        try:
            offline = adapter.inspect()
            self._verify_compute(offline, original)
            if change_memory and target["dynamic_memory"] and not original["dynamic_memory"]:
                self._check_dynamic_gpu(offline)
            if change_cpu:
                attempted_cpu = True
                adapter.set_cpu(target["cpu_count"])
            if change_memory:
                attempted_memory = True
                adapter.set_memory(target)
            self._verify_compute(adapter.inspect(), target)
            if running:
                self._start_compute(adapter)
        except Exception as exc:
            try:
                if running and adapter.inspect()["state"] != "Off":
                    adapter.power("stop")
                self._restore_compute(adapter, original, attempted_cpu, attempted_memory)
                if running:
                    self._start_compute(adapter)
            except Exception:
                raise BackendError("COMPUTE_ROLLBACK_REQUIRED", "Verify VM settings and power state manually.") from None
            if isinstance(exc, BackendError):
                raise
            raise BackendError("COMPUTE_VERIFY_FAILED", "The compute change could not be verified.") from exc

    def vm_toggle_clipboard(self, enabled, *, expected_snapshot_epoch: str | None = None):
        with self._action_lock:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
            current = self.snapshot()["vm"]
            if current["policies"]["clipboard_enabled"] != enabled:
                reconnect = current["rdp_state"] in ("connected", "connecting")
                self._save_config({"vm": {"rdp": {"redirect_clipboard": enabled}}})
                if reconnect:
                    with self._blocks["vm"]:
                        config, base, _, _ = self._current(require_local=True)
                        self._publish_rdp(self._connect_dock(config["vm"], base))
            return self.snapshot()["vm"]["policies"]

    def update_rdp_layout(self, layout):
        with self._state_lock:
            if self._catalog_bound:
                self._state.require_epoch(layout.get("expected_snapshot_epoch"))
            if self._switching:
                raise BackendError("PROFILE_CHANGED", "The active profile is changing.")
            generation, previous_seq = self._profile_gen, self._rdp_seq
            if isinstance(self.dock, RdpDock):
                layout = {**layout, "_generation": self.dock.layout_generation}
        try:
            status = self.dock.update_layout(layout)
        except BackendError as exc:
            if exc.code == "NATIVE_RDP_FAILED":
                self._publish_rdp_failure("RDP layout failed", generation, previous_seq)
            raise
        with self._state_lock:
            if generation != self._profile_gen:
                raise BackendError("PROFILE_CHANGED", "The active profile changed. Refresh and try again.")
        status = dict(status)
        acknowledged = status.pop("hidden_ack", False)
        result = self._publish_rdp(status, profile_gen=generation)
        if layout.get("require_hidden_ack"):
            if not acknowledged:
                raise BackendError("NATIVE_RDP_FAILED", "The native desktop did not acknowledge the hide.")
            result["hidden_ack"] = True
        return result

    def window_fullscreen(self, enabled, *, dark=False, animate=True, expected_snapshot_epoch=None):
        with self._action_lock:
            with self._state_lock:
                if self._catalog_bound:
                    self._state.require_epoch(expected_snapshot_epoch)
                if self._switching:
                    raise BackendError("PROFILE_CHANGED", "The active profile is changing.")
            return self.dock.set_fullscreen(enabled, dark=dark, animate=animate)

    def _invalidate_route(self):
        self._route_generation += 1
        if self._trace is not None:
            self._trace.cancel()
        self._trace_result = None
        self._trace_at = None
        self._trace_status = ""
        self._deep_pending = False
        self._trace_due = None

    @staticmethod
    def _route_state(sample):
        return {port["id"]: port["open"] for port in sample["ports"] if port["id"] in ("socks", "vm_relay")}

    def _schedule_trace(self):
        interval = self._config["sampling"]["deep_interval_sec"]
        self._trace_due = monotonic() + uniform(0.8, 1.2) * interval if interval else None

    def _expire_trace(self):
        if self._trace_result is None or monotonic() - self._trace_at <= STATUS_MAX_AGE_SEC:
            return False
        self._trace_status = "deep_expired"
        self._trace_result = None
        return True

    @staticmethod
    def _unverified(network):
        return {
            **network, "actual_exit_ip": "", "actual_country": "", "colo": "", "exit_verified": False,
            "gateway_state": "degraded" if network["gateway_state"] == "online" else network["gateway_state"],
        }

    @staticmethod
    def _parse_guid(value):
        if not isinstance(value, str):
            return None
        cleaned = value.strip().strip("{}")
        if not cleaned:
            return None
        try:
            return UUID(cleaned)
        except ValueError:
            return None

    @staticmethod
    def _gateway_telemetry(adapter, *, expected_vm_id=""):
        path = adapter.config["gateway_status_path"]
        if not path:
            return None, None, False
        status = as_dict(read_telemetry(adapter.base / path))
        attributed = "Routes" in status or "Route" in status
        routes = status.get("Routes", [status])
        if not isinstance(routes, list):
            return None, None, attributed
        endpoints = {
            (canonical_host(item["host"]), item["port"]) for item in adapter.config["probe_ports"]
            if item["id"] in ("socks", "vm_relay")
        }
        if not endpoints:
            return None, None, attributed
        cfg_guid = LiveBackend._parse_guid(expected_vm_id) if expected_vm_id else None
        matches = []
        for item in routes:
            record = as_dict(item)
            route_meta = as_dict(record.get("Route"))
            route_vm_id = route_meta.get("VmId", route_meta.get("vm_id"))
            if route_vm_id is not None and str(route_vm_id).strip():
                attributed = True
                if cfg_guid is not None:
                    route_guid = LiveBackend._parse_guid(str(route_vm_id))
                    if route_guid != cfg_guid:
                        continue
            ports = route_meta.get("ProbePorts")
            if not isinstance(ports, list) or not all(
                isinstance(port, dict) and isinstance(port.get("host"), str) and type(port.get("port")) is int
                for port in ports
            ):
                continue
            if len(ports) == len(endpoints) and {(canonical_host(port["host"]), port["port"]) for port in ports} == endpoints:
                matches.append(record)
        if len(matches) != 1:
            return None, None, attributed
        record = matches[0]
        stamp = parse_time(record.get("Time"))
        generation = record.get("Generation")
        return (
            (record, stamp) if stamp is not None and -300 <= time() - stamp <= STATUS_MAX_AGE_SEC else None,
            str(generation) if type(generation) in (int, str) else None,
            attributed,
        )

    @staticmethod
    def _apply_gateway_telemetry(adapter, sample, telemetry):
        record, stamp = telemetry
        sample = {**sample, "actual_exit_ip": "", "actual_country": "", "colo": "",
                  "last_checked_at": iso_utc(stamp), "exit_verified": False}
        state = record.get("State")
        if state == "Online":
            adapter._apply_exit_fields(sample, record)
        reachable = all(port["open"] for port in sample["ports"] if port["id"] in ("socks", "vm_relay"))
        expected_ip, expected_country = sample["expected_exit_ip"], sample["expected_country"]
        sample["exit_verified"] = bool(
            reachable and sample["actual_exit_ip"] and (expected_ip or expected_country)
            and (not expected_ip or adapter._same_ip(sample["actual_exit_ip"], expected_ip))
            and (not expected_country or sample["actual_country"] == expected_country)
        )
        sample["gateway_state"] = (
            "online" if sample["exit_verified"] and all(port["open"] for port in sample["ports"])
            else "degraded" if any(port["open"] for port in sample["ports"]) else "offline"
        )
        return sample

    def _read_route_telemetry(self, adapter, scope, *, expected_vm_id=""):
        shared, ambiguous = scope
        if ambiguous:
            return None, None, True
        telemetry, generation, attributed = self._gateway_telemetry(adapter, expected_vm_id=expected_vm_id)
        return telemetry, generation, attributed or shared

    @staticmethod
    def _probe_adapter(adapter, attributed):
        if attributed:
            # Apply only the selected record when the gateway publishes route bindings.
            return EgressAdapter({**adapter.config, "gateway_status_path": ""}, adapter.base)
        return adapter

    def _sample_network(self, adapter, generation, section_generation, *, telemetry_scope=(False, False), expected_vm_id=None):
        if expected_vm_id is None:
            with self._state_lock:
                expected_vm_id = self._config["vm"].get("vm_id", "")
        telemetry, telemetry_generation, attributed = self._read_route_telemetry(
            adapter, telemetry_scope, expected_vm_id=expected_vm_id,
        )
        sample = self._probe_adapter(adapter, attributed).sample_local()
        with self._state_lock:
            if (
                self._stopped.is_set() or self._restarting or generation != self._route_generation
                or section_generation != self._generations["network"]
            ):
                return
            ports = self._route_state(sample)
            before = self._route_ports
            self._route_ports = ports
            changed = before is not None and ports != before
            generation_changed = (
                telemetry_generation is not None and self._telemetry_generation is not None
                and telemetry_generation != self._telemetry_generation
            )
            if telemetry_generation is not None:
                self._telemetry_generation = telemetry_generation
            if generation_changed or (changed and any(before.get(key) and not state for key, state in ports.items())):
                self._invalidate_route()
            opened = changed and any(state and not before.get(key) for key, state in ports.items())
            if adapter.config["trace_url"] and (opened or generation_changed):
                self._deep_pending = True
                self._medium_wake.set()
            if telemetry is not None:
                sample = self._apply_gateway_telemetry(adapter, sample, telemetry)
                if self._trace_result is not None:
                    self._trace_result = None
                    self._trace_at = None
            elif not adapter.config["trace_url"]:
                current = self._snapshot["network"]
                if not sample["last_checked_at"] and not adapter.config["gateway_status_path"] and not changed:
                    if current["last_checked_at"] and current["ports"] == sample["ports"]:
                        sample = current
            else:
                self._expire_trace()
                proof = self._trace_result
                if proof is not None:
                    fields = ("actual_exit_ip", "actual_country", "colo", "last_checked_at", "latency_ms", "exit_verified")
                    sample.update({field: proof[field] for field in fields})
                    if sample["ports"] and not all(port["open"] for port in sample["ports"]):
                        sample["gateway_state"] = "degraded"
                    else:
                        sample["gateway_state"] = proof["gateway_state"]
                elif self._trace_status in ("deep_failed", "deep_expired"):
                    sample["exit_verified"] = False
                    if sample["gateway_state"] == "online":
                        sample["gateway_state"] = "degraded"
            current = self._snapshot["network"]
            if not sample["last_checked_at"] or sample["last_checked_at"] == current["last_checked_at"]:
                sample = {**sample, "last_checked_at": current["last_checked_at"], "latency_ms": current["latency_ms"]}
            self._state.commit(network=sample)

    def _run_trace(self, *, automatic=False, after_restart=False, profile_gen=None, section_generation=None):
        acquired = self._trace_slot.acquire(False) if automatic else self._trace_slot.acquire(timeout=6)
        if not acquired:
            if automatic:
                return None
            raise BackendError("GATEWAY_TIMEOUT", "The previous gateway check is still stopping.")
        try:
            with self._state_lock:
                if (profile_gen is not None and (profile_gen != self._profile_gen or self._switching)
                        or section_generation is not None and section_generation != self._generations["network"]):
                    raise BackendError("PROFILE_CHANGED", "The active profile changed. Refresh and try again.")
                if self._switching:
                    return None
                if automatic and not (
                    self._deep_pending or (self._trace_due is not None and monotonic() >= self._trace_due)
                ):
                    return None
                if self._demo:
                    raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
                if self._stopped.is_set() or (self._restarting and not after_restart):
                    return deepcopy(self._snapshot["network"])
                adapter = EgressAdapter(self._config["network"], self._path.parent)
                expected_vm_id = self._config["vm"].get("vm_id", "")
                telemetry_scope = self._telemetry_scope
                token = TraceCancellation()
                self._trace = token
                generation = self._route_generation
                self._deep_pending = False
                self._schedule_trace()
            telemetry, telemetry_generation, attributed = self._read_route_telemetry(
                adapter, telemetry_scope, expected_vm_id=expected_vm_id,
            )
            prober = self._probe_adapter(adapter, attributed)
            if telemetry is not None:
                result = self._apply_gateway_telemetry(adapter, prober.sample_local(), telemetry)
            else:
                result = prober.probe(cancelled=token)
            with self._state_lock:
                if (profile_gen is not None and (profile_gen != self._profile_gen or self._switching)
                        or section_generation is not None and section_generation != self._generations["network"]):
                    raise BackendError("PROFILE_CHANGED", "The active profile changed. Refresh and try again.")
                if token() or generation != self._route_generation:
                    return deepcopy(self._snapshot["network"])
                if adapter.config["trace_url"] and telemetry is None:
                    self._trace_status = "" if result["actual_exit_ip"] else "deep_failed"
                    self._trace_at = monotonic() if result["actual_exit_ip"] else None
                    self._trace_result = result if result["actual_exit_ip"] else None
                if telemetry_generation is not None:
                    self._telemetry_generation = telemetry_generation
                if telemetry is not None:
                    self._trace_status = ""
                    self._trace_at = self._trace_result = None
                if self._route_ports is None:
                    self._route_ports = self._route_state(result)
                self._state.commit(network=result)
                return deepcopy(result)
        finally:
            with self._state_lock:
                self._trace = None
                if self._deep_pending:
                    self._medium_wake.set()
            self._trace_slot.release()

    def network_verify(self, *, expected_snapshot_epoch: str | None = None):
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
            profile_gen = self._profile_gen
        return self._run_trace(profile_gen=profile_gen)

    def _section_binding(self, section, *, expected_snapshot_epoch: str | None = None):
        # Caller holds the state lock and this section's action lock.
        self._require_action_epoch_locked(expected_snapshot_epoch)
        if self._demo:
            raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
        return self._config[section], self._path.parent, self._generations[section], self._profile_gen

    def network_restart_gateway(self, *, expected_snapshot_epoch: str | None = None):
        with self._blocks["network"]:
            with self._state_lock:
                config, base, section_generation, profile_gen = self._section_binding(
                    "network", expected_snapshot_epoch=expected_snapshot_epoch,
                )
                adapter = EgressAdapter(config, base)
                self._restarting = True
                self._invalidate_route()
                self._route_ports = None
                self._state.commit(network=network_snapshot(adapter.config))
            try:
                adapter.restart()
                return self._run_trace(after_restart=True, profile_gen=profile_gen, section_generation=section_generation)
            finally:
                with self._state_lock:
                    if profile_gen == self._profile_gen and section_generation == self._generations["network"]:
                        self._restarting = False
                        self._route_generation += 1
                self._wake.set()
                self._medium_wake.set()

    def service_action(self, service_id, action, *, expected_snapshot_epoch: str | None = None):
        with self._blocks["companion_services"]:
            with self._state_lock:
                config, base, section_generation, profile_gen = self._section_binding(
                    "companion_services", expected_snapshot_epoch=expected_snapshot_epoch,
                )
                services = self._snapshot["companion_services"]
            service = next((s for s in config if s["id"] == service_id), None)
            if service is None:
                raise BackendError("NOT_FOUND", "The companion service was not found.")
            result = ServiceAdapter(service, base).action(action)
            if not self._publish("companion_services", [result if s["id"] == service_id else s for s in services],
                                 section_generation, profile_gen=profile_gen):
                raise BackendError("PROFILE_CHANGED", "The companion service binding changed during the action.")
            return result

    def _bridge_action(self, operation, *, expected_snapshot_epoch: str | None = None):
        with self._blocks["bridge"]:
            with self._state_lock:
                _, _, section_generation, profile_gen = self._section_binding(
                    "bridge", expected_snapshot_epoch=expected_snapshot_epoch,
                )
                adapter = self._bridge_adapter
            operation(adapter)
            result = adapter.snapshot()
            if not self._publish("bridge", result, section_generation, bridge_adapter=adapter, profile_gen=profile_gen):
                raise BackendError("PROFILE_CHANGED", "The Bridge binding changed during the action.")
            return result

    def bridge_reset_breaker(self, *, expected_snapshot_epoch: str | None = None):
        return self._bridge_action(
            lambda adapter: adapter.reset_breaker(), expected_snapshot_epoch=expected_snapshot_epoch,
        )

    def bridge_reset_session(self, slug, *, expected_snapshot_epoch: str | None = None):
        return self._bridge_action(
            lambda adapter: adapter.reset_session(slug), expected_snapshot_epoch=expected_snapshot_epoch,
        )

    def bridge_restart_daemon(self, *, force: bool = False, expected_snapshot_epoch: str | None = None):
        def restart_if_idle(adapter):
            if force:
                restart_task(adapter.config["daemon_task_name"])
                return
            with adapter.hold_restart_guard() as recheck_idle:
                recheck_idle()
                restart_task(adapter.config["daemon_task_name"])

        return self._bridge_action(restart_if_idle, expected_snapshot_epoch=expected_snapshot_epoch)

    def bridge_refresh_quota(self, *, expected_snapshot_epoch: str | None = None):
        with self._blocks["bridge"]:
            with self._state_lock:
                _, _, section_generation, profile_gen = self._section_binding(
                    "bridge", expected_snapshot_epoch=expected_snapshot_epoch,
                )
                adapter = self._bridge_adapter
            status_path, before, req_stamp, req_time = adapter._begin_quota_refresh()

        def check_binding():
            with self._state_lock:
                if profile_gen != self._profile_gen or section_generation != self._generations["bridge"]:
                    raise BackendError("PROFILE_CHANGED", "The Bridge binding changed during refresh.")

        ack_state = adapter._wait_quota_refresh(
            status_path,
            before,
            req_stamp,
            req_time=req_time,
            timeout_sec=2.5,
            poll_interval_sec=0.15,
            monotonic_fn=monotonic,
            sleep_fn=sleep,
            should_abort=check_binding,
        )
        with self._blocks["bridge"]:
            check_binding()
            result = adapter.snapshot()
            result["quota_refresh_state"] = ack_state
            if not self._publish("bridge", result, section_generation, bridge_adapter=adapter, profile_gen=profile_gen):
                raise BackendError("PROFILE_CHANGED", "The Bridge binding changed during refresh.")
            return result

    def bridge_update_plan_settings(
        self, plan, *, effort=None, effort_revision=None, expected_snapshot_epoch: str | None = None,
    ):
        with self._blocks["bridge"], self._action_lock:
            with self._state_lock:
                self._require_action_epoch_locked(expected_snapshot_epoch)
            patch = {"plan": plan} if plan else {}
            effort_bound = effort is not None and self._bridge_adapter.effort_bound
            if effort_bound and bool(plan):
                raise BackendError(
                    "CONFIG_INVALID", "Update bound Bridge effort and Studio plan settings in separate requests.",
                )
            if effort is not None and not effort_bound:
                patch["default_effort"] = effort
            if effort_bound and self._demo:
                raise BackendError("CONFIG_INVALID", "Save a local profile before editing the Bridge configuration.")
            if effort_bound:
                self._bridge_adapter.update_effort(effort, effort_revision)
            if patch:
                config = self._save_config({"bridge": patch}, preserve_bridge=True)
            else:
                config, _, _, _ = self._current("bridge")
            _, base, section_generation, _ = self._current("bridge")
            result = self._refresh_bridge(config, base)
            self._publish("bridge", result, section_generation, bridge_adapter=self._bridge_adapter)
            return result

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
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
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
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
        return self._workspace.update_project(
            project_id,
            strict_ascii=strict_ascii,
            ignore_patterns=ignore_patterns,
            name=name,
        )

    def workspace_unbind(self, project_id, *, expected_snapshot_epoch: str | None = None):
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
        return self._workspace.unbind_project(project_id)

    def workspace_scan(self, project_id, *, expected_snapshot_epoch: str | None = None):
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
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
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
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
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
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
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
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
        with self._state_lock:
            self._require_action_epoch_locked(expected_snapshot_epoch)
        return self._workspace.discard_changes(
            project_id,
            run_id=run_id,
            paths=paths,
        )
