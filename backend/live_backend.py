"""Live state, with slow probes isolated from snapshot and layout calls."""

from copy import deepcopy
from random import uniform
from threading import Event, Lock, RLock, Thread
from time import monotonic, sleep, time

from .adapters.bridge import BridgeAdapter, render_bridge
from .adapters.egress import STATUS_MAX_AGE_SEC, EgressAdapter, TraceCancellation, network_snapshot, tcp_open
from .adapters.hyperv import HyperVAdapter
from .adapters.services import ServiceAdapter
from .adapters.windows import restart_task
from .common import BackendError, as_dict, iso_utc, parse_time, read_telemetry
from .rdp_dock import RdpDock
from .state import SnapshotState, connect_result, snapshot_for, with_rdp


VM_IDENTITY = ("provider", "vm_id", "vm_name", "computer_name")


class LiveBackend:
    def __init__(self, store, *, desktop=False, dock=None):
        self.store = store
        self.dock = dock if dock is not None else RdpDock()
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
        self._deep_pending = not self._demo and bool(self._config["network"]["trace_url"])
        self._bridge_adapter = BridgeAdapter(self._config["bridge"], self._path.parent)
        self._generations = dict.fromkeys(self._blocks, 0)
        self._state = SnapshotState(snapshot_for(self._config, self._path.name, "live"))
        self._snapshot = self._state.values
        self._bridge_sample = None
        self._rdp = None
        self._rdp_seq = 0
        self._worker = Thread(target=self._work, name="studio-refresh", daemon=True)
        self._medium_worker = Thread(target=self._work_medium, name="studio-inspect", daemon=True)
        self._worker.start()
        self._medium_worker.start()

    def close(self):
        with self._state_lock:
            self._stopped.set()
            self._invalidate_route()
        self._wake.set()
        self._medium_wake.set()
        deadline = monotonic() + 2
        self._worker.join(timeout=2.0)
        self._medium_worker.join(timeout=max(0, deadline - monotonic()))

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
                updates["bridge"] = render_bridge(config, sample, now=now, effort=effort)
            network = self._snapshot["network"]
            if self._expire_trace():
                updates["network"] = self._unverified(network)
            elif self._trace_result is None and self._config["network"]["gateway_status_path"]:
                checked = parse_time(network["last_checked_at"])
                if checked is not None and now - checked > STATUS_MAX_AGE_SEC and network["actual_exit_ip"]:
                    updates["network"] = self._unverified(network)
            self._state.commit(**updates)
            return self._state.read(cursor, now=now)

    def _current(self, section=None, *, require_local=False):
        with self._state_lock:
            if require_local and self._demo:
                raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
            return self._config, self._path.parent, self._generations.get(section), self._demo

    def _publish(self, section, value, section_generation, *, bridge_adapter=None, restarted=False):
        value = deepcopy(value)
        with self._state_lock:
            if section_generation != self._generations[section]:
                return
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

    def _publish_rdp(self, status, seq=None):
        status = dict(status)
        stamped = status.pop("_seq", None)
        if seq is None:
            seq = stamped
        with self._state_lock:
            if seq is not None and self._rdp is not None and seq <= self._rdp_seq:
                return self._rdp.copy()
            vm = with_rdp(self._snapshot["vm"], status)
            if seq is not None:
                self._rdp_seq = seq
            self._rdp = status
            self._state.commit(vm=vm)
            return status.copy()

    def _work(self):
        while not self._stopped.is_set():
            self._wake.clear()
            with self._state_lock:
                config, base, demo = self._config, self._path.parent, self._demo
                generations = self._generations.copy()
                route = self._route_generation
                adapter = self._bridge_adapter
            if not demo:
                if self._blocks["bridge"].acquire(blocking=False):
                    try:
                        result = adapter.snapshot()
                        if not self._stopped.is_set():
                            self._publish("bridge", result, generations["bridge"], bridge_adapter=adapter)
                    except Exception:
                        pass
                    finally:
                        self._blocks["bridge"].release()
                try:
                    self._sample_network(EgressAdapter(config["network"], base), route, generations["network"])
                except Exception:
                    pass
            self._wake.wait(self._sampling_delay("fast"))

    def _work_medium(self):
        while not self._stopped.is_set():
            self._medium_wake.clear()
            with self._state_lock:
                config, base, demo = self._config, self._path.parent, self._demo
                generations = self._generations.copy()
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
                            self._publish(section, result, generations[section])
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

    def save_config(self, patch):
        return self._save_config(patch)

    def _save_config(self, patch, *, preserve_bridge=False):
        with self._action_lock:
            config = self.store.save(patch)
            _, path, demo = self.store.current()
            vm_target_changed = any(config["vm"][field] != self._config["vm"][field] for field in VM_IDENTITY)
            rdp_config_changed = any(config["vm"][field] != self._config["vm"][field] for field in ("credential_ref", "rdp"))
            if self._desktop and (vm_target_changed or rdp_config_changed):
                with self._blocks["vm"]:
                    try:
                        self._publish_rdp(self.dock.disconnect())
                    except BackendError:
                        self._publish_rdp({"connection_state": -1, "status_text": "RDP disconnect failed", "resolution": ""})
            fresh = snapshot_for(config, path.name, "live")
            with self._state_lock:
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
                route_changed = binding_changed or config["network"] != self._config["network"]
                schedule_changed = config["sampling"] != self._config["sampling"]
                self._config, self._path, self._demo = config, path, demo
                if route_changed:
                    self._invalidate_route()
                    self._route_ports = None
                    self._telemetry_generation = None
                    self._deep_pending = not demo and bool(config["network"]["trace_url"])
                elif schedule_changed and config["network"]["trace_url"]:
                    self._schedule_trace()
                self._state.commit(**fresh)
            self._wake.set()
            self._medium_wake.set()
            return {key: value for key, value in config.items() if key != "sampling"}

    def vm_connect(self):
        with self._action_lock, self._blocks["vm"]:
            self.dock.ensure_available()
            config, base, _, _ = self._current(require_local=True)
            vm_config = config["vm"]
            adapter = HyperVAdapter(vm_config)
            adapter.power("start")
            rdp = vm_config["rdp"]
            deadline = monotonic() + 8
            while not tcp_open(rdp["host"], rdp["port"]):
                if monotonic() >= deadline:
                    self._wake.set()
                    raise BackendError("VM_OFFLINE", "The VM's RDP relay did not become reachable.")
                sleep(0.25)
            status = self.dock.connect(vm_config, base)
            status = self._publish_rdp(status)
            self._wake.set()
            if status["connection_state"] == 0:
                return {"status": "disconnected", "message": "The desktop RDP session is unavailable."}
            return connect_result(status)

    def vm_disconnect(self):
        with self._action_lock, self._blocks["vm"]:
            self._publish_rdp(self.dock.disconnect())
            return {"status": "disconnected"}

    def _begin_vm_action(self):
        with self._state_lock:
            self._generations["vm"] += 1
            return self._generations["vm"]

    def vm_power(self, action):
        with self._action_lock, self._blocks["vm"]:
            config, _, _, _ = self._current(require_local=True)
            section_generation = self._begin_vm_action()
            adapter = HyperVAdapter(config["vm"])
            adapter.power(action)
            if action != "start":
                self._publish_rdp(self.dock.disconnect())
            self._publish("vm", adapter.inspect(), section_generation, restarted=action == "restart")
            return self.snapshot()["vm"]

    def vm_apply_memory_preset(self, preset_id, allow_restart):
        with self._action_lock, self._blocks["vm"]:
            config, _, _, _ = self._current(require_local=True)
            vm = config["vm"]
            preset = next((p for p in vm["memory_presets_mb"] if p["id"] == preset_id), None)
            if preset is None:
                raise BackendError("NOT_FOUND", "The memory preset was not found.")
            adapter = HyperVAdapter(vm)
            section_generation = self._begin_vm_action()
            adapter.apply_preset(preset, allow_restart)
            self._publish_rdp(self.dock.disconnect())
            self._publish("vm", adapter.inspect(), section_generation, restarted=True)
            return self.snapshot()["vm"]

    def vm_toggle_clipboard(self, enabled):
        with self._action_lock:
            current = self.snapshot()["vm"]
            if current["policies"]["clipboard_enabled"] != enabled:
                reconnect = current["rdp_state"] in ("connected", "connecting")
                self.save_config({"vm": {"rdp": {"redirect_clipboard": enabled}}})
                if reconnect:
                    with self._blocks["vm"]:
                        config, base, _, _ = self._current(require_local=True)
                        self._publish_rdp(self.dock.connect(config["vm"], base))
            return self.snapshot()["vm"]["policies"]

    def update_rdp_layout(self, layout):
        return self._publish_rdp(self.dock.update_layout(layout))

    def window_fullscreen(self, enabled, *, dark=False):
        return self.dock.set_fullscreen(enabled, dark=dark)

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
    def _gateway_telemetry(adapter):
        path = adapter.config["gateway_status_path"]
        if not path:
            return None, None, False
        status = as_dict(read_telemetry(adapter.base / path))
        attributed = "Routes" in status or "Route" in status
        routes = status.get("Routes", [status])
        if not isinstance(routes, list):
            return None, None, attributed
        endpoints = {
            (item["host"].casefold(), item["port"]) for item in adapter.config["probe_ports"]
            if item["id"] in ("socks", "vm_relay")
        }
        if not endpoints:
            return None, None, attributed
        matches = []
        for item in routes:
            record = as_dict(item)
            ports = as_dict(record.get("Route")).get("ProbePorts")
            if not isinstance(ports, list) or not all(
                isinstance(port, dict) and isinstance(port.get("host"), str) and type(port.get("port")) is int
                for port in ports
            ):
                continue
            if len(ports) == len(endpoints) and {(port["host"].casefold(), port["port"]) for port in ports} == endpoints:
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
            reachable and sample["actual_exit_ip"]
            and (not expected_ip or adapter._same_ip(sample["actual_exit_ip"], expected_ip))
            and (not expected_country or sample["actual_country"] == expected_country)
        )
        sample["gateway_state"] = (
            "online" if sample["exit_verified"] and all(port["open"] for port in sample["ports"])
            else "degraded" if any(port["open"] for port in sample["ports"]) else "offline"
        )
        return sample

    @staticmethod
    def _probe_adapter(adapter, attributed):
        if attributed and not adapter.config["trace_url"]:
            # Apply only the selected record when the gateway publishes route bindings.
            return EgressAdapter({**adapter.config, "gateway_status_path": ""}, adapter.base)
        return adapter

    def _sample_network(self, adapter, generation, section_generation):
        telemetry, telemetry_generation, attributed = self._gateway_telemetry(adapter)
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
                if self._trace is None or self._trace():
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

    def _run_trace(self, *, automatic=False, after_restart=False):
        acquired = self._trace_slot.acquire(False) if automatic else self._trace_slot.acquire(timeout=6)
        if not acquired:
            if automatic:
                return None
            raise BackendError("GATEWAY_TIMEOUT", "The previous gateway check is still stopping.")
        try:
            with self._state_lock:
                if automatic and not (
                    self._deep_pending or (self._trace_due is not None and monotonic() >= self._trace_due)
                ):
                    return None
                if self._demo:
                    raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
                if self._stopped.is_set() or (self._restarting and not after_restart):
                    return deepcopy(self._snapshot["network"])
                adapter = EgressAdapter(self._config["network"], self._path.parent)
                token = TraceCancellation()
                self._trace = token
                generation = self._route_generation
                self._deep_pending = False
                self._schedule_trace()
            telemetry, telemetry_generation, attributed = self._gateway_telemetry(adapter)
            prober = self._probe_adapter(adapter, attributed)
            if telemetry is not None:
                result = self._apply_gateway_telemetry(adapter, prober.sample_local(), telemetry)
            else:
                result = prober.probe(cancelled=token)
            with self._state_lock:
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

    def network_verify(self):
        return self._run_trace()

    def network_restart_gateway(self):
        with self._action_lock, self._blocks["network"]:
            config, base, _, _ = self._current("network", require_local=True)
            adapter = EgressAdapter(config["network"], base)
            with self._state_lock:
                self._restarting = True
                self._invalidate_route()
                self._route_ports = None
                self._state.commit(network=network_snapshot(adapter.config))
            try:
                adapter.restart()
                return self._run_trace(after_restart=True)
            finally:
                with self._state_lock:
                    self._restarting = False
                    self._route_generation += 1
                self._wake.set()

    def service_action(self, service_id, action):
        with self._action_lock, self._blocks["companion_services"]:
            config, base, section_generation, _ = self._current("companion_services", require_local=True)
            service = next((s for s in config["companion_services"] if s["id"] == service_id), None)
            if service is None:
                raise BackendError("NOT_FOUND", "The companion service was not found.")
            result = ServiceAdapter(service, base).action(action)
            services = self.snapshot()["companion_services"]
            self._publish("companion_services", [result if s["id"] == service_id else s for s in services], section_generation)
            return result

    def _bridge_action(self, operation):
        with self._action_lock, self._blocks["bridge"]:
            config, base, section_generation, _ = self._current("bridge", require_local=True)
            adapter = self._bridge_adapter
            operation(adapter)
            result = adapter.snapshot()
            self._publish("bridge", result, section_generation, bridge_adapter=adapter)
            return result

    def bridge_reset_breaker(self):
        return self._bridge_action(lambda adapter: adapter.reset_breaker())

    def bridge_reset_session(self, slug):
        return self._bridge_action(lambda adapter: adapter.reset_session(slug))

    def bridge_restart_daemon(self):
        return self._bridge_action(lambda adapter: restart_task(adapter.config["daemon_task_name"]))

    def bridge_refresh_quota(self):
        with self._blocks["bridge"]:
            with self._state_lock:
                if self._demo:
                    raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
                adapter, section_generation = self._bridge_adapter, self._generations["bridge"]
            result = adapter.refresh_quota()
            self._publish("bridge", result, section_generation, bridge_adapter=adapter)
            return result

    def bridge_update_plan_settings(self, plan, *, effort=None, effort_revision=None):
        with self._action_lock, self._blocks["bridge"]:
            patch = {"plan": plan} if plan else {}
            if effort is not None:
                if self._bridge_adapter.effort_bound:
                    if self._demo:
                        raise BackendError("CONFIG_INVALID", "Save a local profile before editing the Bridge configuration.")
                    self._bridge_adapter.update_effort(effort, effort_revision)
                else:
                    patch["default_effort"] = effort
            if patch:
                config = self._save_config({"bridge": patch}, preserve_bridge=True)
            else:
                config, _, _, _ = self._current("bridge")
            _, base, section_generation, _ = self._current("bridge")
            result = self._refresh_bridge(config, base)
            self._publish("bridge", result, section_generation, bridge_adapter=self._bridge_adapter)
            return result
