"""Live state, with slow probes isolated from snapshot and layout calls."""

from copy import deepcopy
from threading import Event, Lock, RLock, Thread
from time import monotonic, sleep

from .adapters.bridge import BridgeAdapter
from .adapters.egress import EgressAdapter, tcp_open
from .adapters.hyperv import HyperVAdapter
from .adapters.services import ServiceAdapter
from .adapters.windows import restart_task
from .common import BackendError
from .rdp_dock import RdpDock
from .state import connect_result, snapshot_for, with_rdp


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
        self._config, self._path, self._demo = store.current()
        self._revisions = dict.fromkeys(self._blocks, 0)
        self._snapshot = snapshot_for(self._config, self._path.name, "live")
        self._rdp = None
        self._rdp_seq = 0
        self._worker = Thread(target=self._work, name="studio-refresh", daemon=True)
        self._worker.start()

    def close(self):
        self._stopped.set()
        self._wake.set()
        self._worker.join(timeout=2.0)

    def snapshot(self):
        with self._state_lock:
            current = self._snapshot.copy()
        return deepcopy(current)

    def _current(self, section=None, *, require_local=False):
        with self._state_lock:
            if require_local and self._demo:
                raise BackendError("CONFIG_INVALID", "Save a local profile before using live adapters.")
            return self._config, self._path.parent, self._revisions.get(section), self._demo

    def _publish(self, section, value, revision):
        value = deepcopy(value)
        with self._state_lock:
            if revision != self._revisions[section]:
                return
            if section == "vm" and self._rdp is not None:
                value = with_rdp(value, self._rdp)
            self._snapshot[section] = value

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
            self._snapshot["vm"] = vm
            return status.copy()

    def _work(self):
        refresh = (
            ("vm", self._refresh_vm),
            ("network", self._refresh_network),
            ("bridge", self._refresh_bridge),
            ("companion_services", self._refresh_services),
        )
        while not self._stopped.is_set():
            self._wake.clear()
            for section, operation in refresh:
                if self._stopped.is_set():
                    return
                if not self._blocks[section].acquire(blocking=False):
                    continue
                try:
                    config, base, revision, demo = self._current(section)
                    if not demo:
                        self._publish(section, operation(config, base), revision)
                except Exception:
                    # A failed probe must leave the last good snapshot available.
                    continue
                finally:
                    self._blocks[section].release()
            config, _, _, _ = self._current()
            self._wake.wait(config["ui"]["poll_interval_ms"] / 1000)

    def _refresh_vm(self, config, _base):
        vm = HyperVAdapter(config["vm"]).inspect()
        if self._desktop and not self._stopped.is_set():
            self._publish_rdp(self.dock.status())
        return vm

    def _refresh_network(self, config, base):
        return EgressAdapter(config["network"], base).probe(self._stopped.is_set)

    @staticmethod
    def _refresh_bridge(config, base):
        return BridgeAdapter(config["bridge"], base).snapshot()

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
                for section in self._blocks:
                    changed = config[section] != self._config[section]
                    if changed:
                        self._revisions[section] += 1
                    if not changed or (section == "bridge" and preserve_bridge):
                        fresh[section] = self._snapshot[section]
                if not vm_target_changed:
                    fresh["vm"] = {
                        **self._snapshot["vm"],
                        "policies": {
                            **self._snapshot["vm"]["policies"],
                            "clipboard_enabled": config["vm"]["rdp"]["redirect_clipboard"],
                        },
                    }
                if self._rdp is not None:
                    fresh["vm"] = with_rdp(fresh["vm"], self._rdp)
                self._config, self._path, self._demo = config, path, demo
                self._snapshot = fresh
            self._wake.set()
            return config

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

    def vm_power(self, action):
        with self._action_lock, self._blocks["vm"]:
            config, _, revision, _ = self._current("vm", require_local=True)
            adapter = HyperVAdapter(config["vm"])
            adapter.power(action)
            if action != "start":
                self._publish_rdp(self.dock.disconnect())
            self._publish("vm", adapter.inspect(), revision)
            return self.snapshot()["vm"]

    def vm_apply_memory_preset(self, preset_id, allow_restart):
        with self._action_lock, self._blocks["vm"]:
            config, _, revision, _ = self._current("vm", require_local=True)
            vm = config["vm"]
            preset = next((p for p in vm["memory_presets_mb"] if p["id"] == preset_id), None)
            if preset is None:
                raise BackendError("NOT_FOUND", "The memory preset was not found.")
            adapter = HyperVAdapter(vm)
            adapter.apply_preset(preset, allow_restart)
            self._publish_rdp(self.dock.disconnect())
            self._publish("vm", adapter.inspect(), revision)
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

    def network_verify(self):
        with self._blocks["network"]:
            config, base, revision, _ = self._current("network", require_local=True)
            result = self._refresh_network(config, base)
            self._publish("network", result, revision)
            return result

    def network_restart_gateway(self):
        with self._action_lock, self._blocks["network"]:
            config, base, revision, _ = self._current("network", require_local=True)
            adapter = EgressAdapter(config["network"], base)
            try:
                adapter.restart()
            finally:
                self._wake.set()
            result = adapter.probe(self._stopped.is_set)
            self._publish("network", result, revision)
            return result

    def service_action(self, service_id, action):
        with self._action_lock, self._blocks["companion_services"]:
            config, base, revision, _ = self._current("companion_services", require_local=True)
            service = next((s for s in config["companion_services"] if s["id"] == service_id), None)
            if service is None:
                raise BackendError("NOT_FOUND", "The companion service was not found.")
            result = ServiceAdapter(service, base).action(action)
            services = self.snapshot()["companion_services"]
            self._publish("companion_services", [result if s["id"] == service_id else s for s in services], revision)
            return result

    def _bridge_action(self, operation):
        with self._action_lock, self._blocks["bridge"]:
            config, base, revision, _ = self._current("bridge", require_local=True)
            adapter = BridgeAdapter(config["bridge"], base)
            operation(adapter)
            result = adapter.snapshot()
            self._publish("bridge", result, revision)
            return result

    def bridge_reset_breaker(self):
        return self._bridge_action(lambda adapter: adapter.reset_breaker())

    def bridge_reset_session(self, slug):
        return self._bridge_action(lambda adapter: adapter.reset_session(slug))

    def bridge_restart_daemon(self):
        return self._bridge_action(lambda adapter: restart_task(adapter.config["daemon_task_name"]))

    def bridge_refresh_quota(self):
        with self._blocks["bridge"]:
            config, base, revision, _ = self._current("bridge", require_local=True)
            result = BridgeAdapter(config["bridge"], base).refresh_quota()
            self._publish("bridge", result, revision)
            return result

    def bridge_update_plan_settings(self, plan):
        with self._action_lock, self._blocks["bridge"]:
            config = self._save_config({"bridge": {"plan": plan}}, preserve_bridge=True)
            _, base, revision, _ = self._current("bridge")
            result = self._refresh_bridge(config, base)
            self._publish("bridge", result, revision)
            return result
