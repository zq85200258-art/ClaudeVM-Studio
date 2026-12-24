import multiprocessing
import os
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, current_thread
from time import perf_counter, time
from unittest.mock import Mock, patch

from bridge.mcp_server import ClaudeVMBridgeServer, _lock_transition, _read_power_guard

from backend.adapters.egress import STATUS_MAX_AGE_SEC, EgressAdapter, TraceCancellation, network_snapshot
from backend.adapters.hyperv import STOP, gpu_partition, gpu_probe, vm_snapshot
from backend.adapters.services import service_snapshot
from backend.api import BackendAPI
from backend.common import BackendError, atomic_json, iso_utc, read_json
from backend.config_store import ConfigStore
from backend.live_backend import LiveBackend
from backend.rdp_dock import RdpDock, disconnected_layout


POWER_JOB = "job-20000101-000000-abcdef01"


def power_lock_worker(root, ready, proceed, released):
    server = ClaudeVMBridgeServer(bridge_root=root, config_path=root / "config.json", schtasks_enabled=False)
    lock = server._acquire_lock(POWER_JOB)
    with _lock_transition(server.state_dir):
        ready.set()
        if not proceed.wait(10):
            return
    if not released.wait(10):
        return
    server._release_lock(lock, POWER_JOB)
    if server._unreleased_lock or lock.exists() or not _read_power_guard(server.state_dir)["active"]:
        raise AssertionError("MCP cleanup could not finish during power maintenance")


class LiveBackendTests(unittest.TestCase):
    def setUp(self):
        try:
            __import__("ctypes")
        except ImportError:
            # mxc blocks the native extension. Exercise real DACL application on the Windows host.
            self.enterContext(patch("backend.config_store._restrict_backup"))
        self.base = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        profile = self.base / "profile.json"
        atomic_json(profile, {
            "bridge": {"root_dir": "bridge"},
            "ui": {"poll_interval_ms": 10000},
            "network": {"probe_ports": [], "trace_url": ""},
        })
        self.store = ConfigStore(profile)
        self.vm_probe = self.enterContext(patch("backend.live_backend.HyperVAdapter.inspect", autospec=True))
        self.vm_probe.side_effect = lambda adapter: vm_snapshot(adapter.config)

    def _compute_fixture(self, state="Running"):
        events = []
        dock = Mock()
        dock.quiesce.side_effect = lambda: events.append("detach")
        with patch.object(LiveBackend, "_work"), patch.object(LiveBackend, "_work_medium"):
            backend = LiveBackend(self.store, desktop=True, dock=dock)
        self.addCleanup(backend.close)
        vm = vm_snapshot(self.store.current()[0]["vm"])
        vm.update(state=state, cpu_count=4, dynamic_memory=True, memory_startup_mb=4096,
                  memory_min_mb=4096, memory_max_mb=12288, host_ram_free_mb=8192,
                  memory_assigned_mb=4096 if state == "Running" else 0,
                  gpu_partition={"state": "detached", "adapter_count": 0})
        adapter = self.enterContext(patch("backend.live_backend.HyperVAdapter")).return_value
        adapter.inspect.side_effect = lambda: dict(vm)
        adapter.host_logical_cpus.return_value = 8

        def power(action):
            events.append(action)
            vm.update(state="Off" if action == "stop" else "Running",
                      memory_assigned_mb=0 if action == "stop" else vm["memory_startup_mb"])

        def cpu(value):
            self.assertEqual(vm["state"], "Off")
            events.append(("cpu", value))
            vm["cpu_count"] = value

        def memory(values):
            self.assertEqual(vm["state"], "Off")
            events.append("memory")
            vm.update({key: value for key, value in values.items() if key != "cpu_count"})

        @contextmanager
        def guard():
            events.append("guard")
            try:
                yield lambda: None
            finally:
                events.append("release")

        backend._bridge_adapter.hold_restart_guard = guard
        adapter.power.side_effect = power
        adapter.set_cpu.side_effect = cpu
        adapter.set_memory.side_effect = memory
        self.backend, self.adapter, self.events, self.vm = backend, adapter, events, vm
        self.api = BackendAPI(backend)

    def test_gpu_probe_publishes_checks_only_for_running_attached_vm(self):
        self._compute_fixture()
        self.assertEqual(self.api.vm_probe_gpu({"extra": True})["error"]["code"], "INVALID_PAYLOAD")
        self.assertEqual(self.api.vm_probe_gpu()["data"]["summary_code"], "UNATTACHED")
        self.vm["gpu_partition"] = gpu_partition({"state": "attached", "adapter_count": 1})
        self.vm["state"] = "Off"
        self.assertEqual(self.api.vm_probe_gpu()["data"]["summary_code"], "VM_OFF")
        self.adapter.probe_gpu.assert_not_called()
        self.vm["state"] = "Running"
        self.adapter.probe_gpu.return_value = gpu_probe(self.vm, {"checks": {
            "dx12": {"status": "pass"}, "cuda": {"status": "pass"}, "Vulkan": {"status": "warn"},
        }})
        epoch = self.backend.snapshot()["snapshot_epoch"]
        result = self.api.vm_probe_gpu({"expected_snapshot_epoch": epoch})["data"]
        self.assertEqual(result["summary_code"], "SESSION0_PARTIAL")
        self.assertEqual(result["checks"]["vulkan"], "warn")
        self.assertEqual(self.backend.snapshot()["vm"]["gpu_partition"]["probe"], result)
        self.adapter.probe_gpu.assert_called_once()

    def test_gpu_quota_combines_with_cpu_and_memory_in_one_restart(self):
        self._compute_fixture()
        apply = self.api.vm_apply_compute_preset
        for invalid in (True, 12.5, 37, 101):
            self.assertEqual(apply({"gpu_vram_percent": invalid})["error"]["code"], "INVALID_PAYLOAD")
        request = {"gpu_vram_percent": 50, "cpu_count": 8, "fixed_memory_mb": 8192}
        self.assertEqual(apply(request)["error"]["code"], "GPU_NOT_ATTACHED")
        self.vm.update(dynamic_memory=False, memory_max_mb=4096,
                       gpu_partition=gpu_partition({"state": "attached", "adapter_count": 1, "host_vram_mb": 16384}))
        self.assertEqual(apply(request)["error"]["code"], "CONFIRM_RESTART_REQUIRED")
        self.adapter.read_gpu_quota.assert_not_called()
        totals = dict.fromkeys(("VRAM", "Decode", "Compute", "Encode"), "100")
        previous = {limit + "Partition" + resource: "0" if limit == "Min" else "100"
                    for resource in totals for limit in ("Min", "Max", "Optimal")}
        self.adapter.read_gpu_quota.return_value = totals, previous

        def write_quota(scales, limits, *, expected):
            self.assertEqual(self.vm["state"], "Off")
            self.assertEqual((scales, expected), (totals, previous))
            self.assertEqual(limits, {key: "0" if key.startswith("Min") else "50" for key in previous})
            self.vm["gpu_partition"].update(quota_mode="capped", vram_quota_pct=50, vram_quota_mb=8192)

        self.adapter.set_gpu_quota.side_effect = write_quota
        result = apply({**request, "allow_restart": True})
        self.assertTrue(result["ok"], result["error"])
        vm = result["data"]
        self.assertEqual((vm["cpu_count"], vm["memory_startup_mb"], vm["gpu_partition"]["vram_quota_mb"]),
                         (8, 8192, 8192))
        self.adapter.set_gpu_quota.assert_called_once()
        self.assertEqual((self.events.count("stop"), self.events.count("start")), (1, 1))

    def test_gpu_blocks_legacy_dynamic_preset(self):
        self._compute_fixture()
        for state, error in (("attached", "GPU_REQUIRES_FIXED_MEMORY"), ("conflict", "GPU_REQUIRES_FIXED_MEMORY"),
                             ("unknown", "GPU_STATE_UNKNOWN")):
            self.vm["gpu_partition"]["state"] = state
            result = self.api.vm_apply_memory_preset({"preset_id": "light", "allow_restart": True})
            self.assertEqual(result["error"]["code"], error)
        self.assertEqual(self.events, [])

    def test_compute_offline_stays_off(self):
        self._compute_fixture("Off")
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "fixed_memory_mb": 8192})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["state"], "Off")
        self.assertEqual(result["data"]["memory_assigned_mb"], 0)
        self.assertEqual(self.events, [("cpu", 8), "memory"])

    def test_compute_requires_restart_confirmation(self):
        self._compute_fixture()
        result = self.api.vm_apply_compute_preset({"cpu_count": 8})
        self.assertEqual(result["error"]["code"], "CONFIRM_RESTART_REQUIRED")
        self.assertEqual(self.events, [])

    def test_compute_capacity_and_unsupported_states(self):
        self._compute_fixture()
        for request in ({"cpu_count": 12}, {"fixed_memory_mb": 16384}):
            result = self.api.vm_apply_compute_preset({**request, "allow_restart": True})
            self.assertEqual(result["error"]["code"], "HOST_RESOURCES_INSUFFICIENT")
        for state in ("Saved", "Paused", "Starting", "Stopping", "Unknown"):
            self.vm["state"] = state
            result = self.api.vm_apply_compute_preset({"cpu_count": 8, "allow_restart": True})
            self.assertEqual(result["error"]["code"], "VM_STATE_UNSUPPORTED")
        self.assertEqual(self.events, [])

    def test_rdp_detaches_before_vm_mutation(self):
        self._compute_fixture()
        result = self.api.vm_apply_compute_preset({"fixed_memory_mb": 12288, "allow_restart": True})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.events, ["guard", "detach", "stop", "memory", "start", "release"])
        self.assertFalse(result["data"]["dynamic_memory"])
        self.assertEqual(result["data"]["memory_assigned_mb"], 12288)
        self.events.clear()
        result = self.api.vm_apply_memory_preset({"preset_id": "light", "allow_restart": True})
        self.assertTrue(result["data"]["dynamic_memory"])
        self.assertEqual(self.events, ["guard", "detach", "stop", "memory", "start", "release"])

    def test_failed_detach_prevents_vm_mutation(self):
        self._compute_fixture()
        self.backend.dock.quiesce.side_effect = RuntimeError
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "allow_restart": True})
        self.assertEqual(result["error"]["code"], "NATIVE_RDP_FAILED")
        self.assertEqual(self.events, ["guard", "release"])

    def test_busy_bridge_blocks_restart(self):
        self._compute_fixture()
        self.backend._bridge_adapter.hold_restart_guard = Mock(side_effect=BackendError("ACTION_BUSY", "busy"))
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "allow_restart": True})
        self.assertEqual(result["error"]["code"], "ACTION_BUSY")
        self.assertEqual(self.events, [])

    def test_legacy_target_change_rejects_previous_epoch(self):
        self._compute_fixture()
        epoch = self.backend.snapshot()["snapshot_epoch"]
        self.backend.dock.disconnect.return_value = disconnected_layout()
        self.backend.save_config({"vm": {"vm_name": "another-vm"}})
        self.assertNotEqual(self.backend.snapshot()["snapshot_epoch"], epoch)
        result = self.api.vm_apply_memory_preset({"preset_id": "light", "allow_restart": True,
                                                  "expected_snapshot_epoch": epoch})
        self.assertEqual(result["error"]["code"], "PROFILE_CHANGED")
        self.assertEqual(self.events, [])

    def test_start_error_after_boot_restores_running_settings(self):
        self._compute_fixture()
        power = self.adapter.power.side_effect

        def timeout(action):
            power(action)
            if action == "start" and self.vm["cpu_count"] == 8:
                raise BackendError("COMMAND_FAILED", "timeout")

        self.adapter.power.side_effect = timeout
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "fixed_memory_mb": 8192, "allow_restart": True})
        self.assertEqual(result["error"]["code"], "COMMAND_FAILED")
        self.assertEqual(self.events[-6:], ["start", "stop", "memory", ("cpu", 4), "start", "release"])
        self.assertEqual(self.vm["state"], "Running")
        self.assertTrue(self.vm["dynamic_memory"])

    def test_start_readback_and_recovery_readback(self):
        self._compute_fixture()
        power = self.adapter.power.side_effect
        for recover, code in [(True, "COMPUTE_VERIFY_FAILED"), (False, "COMPUTE_ROLLBACK_REQUIRED")]:
            def start(action):
                if action == "stop" or (recover and self.vm["cpu_count"] == 4):
                    power(action)

            self.adapter.power.side_effect = start
            result = self.api.vm_apply_compute_preset({"cpu_count": 8, "allow_restart": True})
            self.assertEqual(result["error"]["code"], code)
            self.assertEqual(self.vm["cpu_count"], 4)
            self.assertEqual(self.vm["state"], "Running" if recover else "Off")

    def test_dynamic_readback_checks_gpu(self):
        for state, code in [("attached", "GPU_REQUIRES_FIXED_MEMORY"), ("conflict", "GPU_REQUIRES_FIXED_MEMORY"),
                            ("unknown", "GPU_STATE_UNKNOWN")]:
            with self.assertRaises(BackendError) as error:
                LiveBackend._verify_compute({"state": "Off", "dynamic_memory": True, "gpu_partition": {"state": state}},
                                            {"dynamic_memory": True})
            self.assertEqual(error.exception.code, code)

    def test_partial_compute_failure_rolls_back(self):
        self._compute_fixture()
        self.adapter.set_memory.side_effect = BackendError("COMMAND_FAILED", "failed")
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "fixed_memory_mb": 8192, "allow_restart": True})
        self.assertEqual(result["error"]["code"], "COMMAND_FAILED")
        self.assertEqual(self.events, ["guard", "detach", "stop", ("cpu", 8), ("cpu", 4), "start", "release"])
        self.assertEqual(self.backend.snapshot()["vm"]["cpu_count"], 4)

    def test_memory_timeout_after_commit_restores_dynamic_bounds(self):
        self._compute_fixture()
        set_memory = self.adapter.set_memory.side_effect

        def fail_after_write(values):
            set_memory(values)
            if not values["dynamic_memory"]:
                raise BackendError("COMMAND_FAILED", "timeout")

        self.adapter.set_memory.side_effect = fail_after_write
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "fixed_memory_mb": 8192, "allow_restart": True})
        self.assertEqual(result["error"]["code"], "COMMAND_FAILED")
        self.assertTrue(self.vm["dynamic_memory"])
        self.assertEqual(self.vm["memory_max_mb"], 12288)
        self.assertEqual(self.events[-4:], ["memory", ("cpu", 4), "start", "release"])

    def test_compute_verification_and_failed_rollback(self):
        self._compute_fixture()
        self.adapter.set_cpu.side_effect = lambda n: self.vm.update(cpu_count=6)
        result = self.api.vm_apply_compute_preset({"cpu_count": 8, "allow_restart": True})
        self.assertEqual(result["error"]["code"], "COMPUTE_ROLLBACK_REQUIRED")
        self.assertEqual(self.backend.snapshot()["vm"]["state"], "Off")
        self.assertNotIn("start", self.events)
        self.adapter.set_cpu.side_effect = None
        result = self.api.vm_apply_compute_preset({"cpu_count": 8})
        self.assertEqual(result["error"]["code"], "COMPUTE_VERIFY_FAILED")

    def test_catalog_switch_validates_detach_commit_and_requires_explicit_connect(self):
        first_id = "00000000-0000-4000-8000-000000000001"
        second_id = "00000000-0000-4000-8000-000000000002"
        self.store.save({
            "vm": {"vm_id": first_id, "credential_ref": "first.xml"},
            "bridge": {"enabled": False},
        })
        self.store.catalog_edit("migrate", 0)
        self.store.catalog_edit("update", 1, key="default", confirm_binding=True, patch={
            "account_label": "First account", "identity": {
                "static_mac": "020000000001", "guest_computer_name": "Desktop-AAAAAAA", "guest_username": "UserOne",
            },
        })
        self.store.catalog_edit("create", 2, key="other", patch={
            "account_label": "Second account", "profile_name": "Other",
            "vm": {"vm_id": second_id, "vm_name": "Other VM", "credential_ref": "second.xml", "rdp": {"port": 13390}},
            "identity": {"static_mac": "020000000002", "guest_computer_name": "Desktop-BBBBBBB", "guest_username": "UserTwo"},
            "network": {"probe_ports": []},
        })
        dock = Mock()
        dock.connect.return_value = {**disconnected_layout(), "connection_state": 1, "attached": True, "_seq": 6}
        self.enterContext(patch("backend.live_backend.HyperVAdapter.inventory", return_value=[
            {"vm_id": first_id, "vm_name": "Example VM", "static_macs": ["020000000001"]},
            {"vm_id": second_id, "vm_name": "Other VM", "static_macs": ["020000000002"]},
        ]))
        with patch.object(LiveBackend, "_work"), patch.object(LiveBackend, "_work_medium"):
            backend = LiveBackend(self.store, desktop=True, dock=dock)
        self.addCleanup(backend.close)
        api = BackendAPI(backend)
        initial = backend.snapshot()
        old_epoch = initial["snapshot_epoch"]
        backend._publish_rdp({**disconnected_layout(), "connection_state": 1, "_seq": 5})
        request = {"profile_id": "other", "catalog_revision": 3}
        dock.quiesce.side_effect = BackendError("NATIVE_RDP_FAILED", "test timeout")
        self.assertEqual(api.switch_profile(request)["error"]["code"], "NATIVE_RDP_FAILED")
        self.assertEqual(backend.snapshot()["vm"]["rdp_state"], "error")
        self.assertEqual(self.store.profile_list()["active_profile_id"], "default")
        dock.quiesce.side_effect = None
        with patch("backend.config_store.atomic_json", side_effect=OSError("commit unavailable")):
            self.assertEqual(api.switch_profile(request)["error"]["code"], "CONFIG_WRITE_FAILED")
        self.assertEqual(backend.snapshot()["vm"]["rdp_state"], "disconnected")
        self.assertEqual(backend.snapshot()["snapshot_epoch"], old_epoch)
        self.assertEqual(read_json(self.base / "profile.json")["active_profile_id"], "default")

        started = Event()
        responses = []

        def inspect(_binding, audited, operation, _installed):
            self.assertEqual(audited["id"], "other")
            started.set()
            operation.done.wait(2)

        old_gen = backend._profile_gen
        with patch("backend.live_backend.inspect_isolation", side_effect=inspect):
            worker = Thread(target=lambda: responses.append(api.studio_run_audit(request)), daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            result = api.switch_profile(request)
            worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(responses[0]["error"]["code"], "PROFILE_CHANGED")
        self.assertTrue(result["ok"], result)
        fresh = result["data"]
        self.assertNotEqual(fresh["snapshot_epoch"], old_epoch)
        self.assertEqual(fresh["profile_name"], "Other")
        self.assertEqual(fresh["vm"]["rdp_state"], "disconnected")
        self.assertEqual(self.store.profile_list()["catalog_revision"], 3)
        self.assertEqual(ConfigStore(self.base / "profile.json").profile_list()["active_profile_id"], "other")
        dock.connect.assert_not_called()
        backend._publish_rdp({**disconnected_layout(), "connection_state": 1, "_seq": 100}, profile_gen=old_gen)
        self.assertEqual(backend.snapshot()["vm"]["rdp_state"], "disconnected")
        for method, payload in (
            (api.save_config, {"ui": {"theme": "dark"}}),
            (api.window_fullscreen, {"fullscreen": True}),
            (api.update_rdp_layout, {"visible": True}),
            (api.vm_connect, {}),
            (api.network_verify, {}),
        ):
            self.assertEqual(method({**payload, "expected_snapshot_epoch": old_epoch})["error"]["code"], "PROFILE_CHANGED")
            self.assertEqual(method(payload)["error"]["code"], "PROFILE_CHANGED")
        with patch("backend.live_backend.HyperVAdapter.power") as power, patch("backend.live_backend.tcp_open", return_value=True):
            self.assertTrue(api.vm_connect({"expected_snapshot_epoch": fresh["snapshot_epoch"]})["ok"])
        power.assert_called_once_with("start")
        self.assertEqual(dock.connect.call_args.args[0]["vm_id"], second_id)
        self.assertEqual(backend.snapshot()["vm"]["rdp_state"], "connected")

    def test_audit_is_click_only_and_cosmetic_actions_keep_the_run(self):
        started, release = Event(), Event()
        responses = []

        def inspect(_binding, _profile, token, _installed):
            started.set()
            release.wait(3)
            token.record("rdp_locks", "RDP_GUEST_UNKNOWN")

        with patch.object(LiveBackend, "_work"), patch.object(LiveBackend, "_work_medium"):
            backend = LiveBackend(self.store)
        self.addCleanup(backend.close)
        self.addCleanup(release.set)
        api = BackendAPI(backend)
        request = {"profile_id": "default", "catalog_revision": 0}
        with patch("backend.live_backend.inspect_isolation", side_effect=inspect) as probe:
            self.assertEqual(backend.snapshot()["vm"]["rdp_state"], "disconnected")
            self.assertEqual(api.studio_run_audit({**request, "catalog_revision": 1})["error"]["code"], "PROFILE_CHANGED")
            probe.assert_not_called()
            with backend._action_lock:
                worker = Thread(target=lambda: responses.append(api.studio_run_audit(request)), daemon=True)
                worker.start()
                self.assertTrue(started.wait(1))
            self.assertEqual(api.studio_run_audit(request)["error"]["code"], "AUDIT_BUSY")
            self.assertTrue(api.save_config({"ui": {"theme": "dark"}})["ok"])
            self.assertTrue(api.save_config({"bridge": {"plan": {"label": "Fixture"}}})["ok"])
            self.assertTrue(api.vm_toggle_clipboard({"enabled": False})["ok"])
            self.assertTrue(api.vm_disconnect()["ok"])
            self.assertTrue(worker.is_alive())
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(responses[0]["ok"], responses[0])
        self.assertEqual(responses[0]["data"]["checks"][0]["code"], "RDP_GUEST_UNKNOWN")
        self.assertEqual(api.studio_cancel_audit()["data"], {"cancelled": False})

    def test_audit_cancel_and_probe_failure_leave_profile_actions_usable(self):
        started, release = Event(), Event()
        responses = []

        def inspect(_binding, _profile, operation, _installed):
            started.set()
            release.wait(2)
            operation.record("rdp_locks", "RDP_LOCKED")

        with patch.object(LiveBackend, "_work"), patch.object(LiveBackend, "_work_medium"):
            backend = LiveBackend(self.store)
        self.addCleanup(backend.close)
        self.addCleanup(release.set)
        api = BackendAPI(backend)
        request = {"profile_id": "default", "catalog_revision": 0}
        with patch("backend.live_backend.inspect_isolation", side_effect=inspect):
            worker = Thread(target=lambda: responses.append(api.studio_run_audit(request)), daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            unwinding = backend._audit_operation.worker
            self.assertEqual(api.studio_cancel_audit()["data"], {"cancelled": True})
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(responses[0]["error"]["code"], "AUDIT_CANCELLED")
            self.assertEqual(api.studio_run_audit(request)["error"]["code"], "AUDIT_BUSY")
            self.assertTrue(api.profile_list()["ok"])
            self.assertTrue(api.vm_disconnect()["ok"])
            release.set()
            unwinding.join(1)
        self.assertFalse(unwinding.is_alive())
        with patch("backend.live_backend.inspect_isolation", side_effect=RuntimeError("private diagnostics")):
            error = api.studio_run_audit(request)["error"]
            self.assertEqual(error["code"], "AUDIT_UNAVAILABLE")
            self.assertNotIn("private", error["message"])
        self.assertTrue(api.profile_list()["ok"])
        self.assertTrue(api.vm_disconnect()["ok"])

    def test_installed_bridge_is_selected_by_profile_pin_and_rejects_route_mismatch(self):
        self.store.catalog_edit("migrate", 0)
        profile = self.store.active_profile()
        profile["bridge"].update(root_dir="bridge", daemon_task_name="FixtureDaemon", locked_dir="locked")
        profile["network"].update(
            gateway_task_name="FixtureGateway", gateway_status_path="gateway.json",
            expected_exit_ip="203.0.113.42", probe_ports=[
                {"id": "socks", "label": "SOCKS", "host": "localhost", "port": 1080},
            ],
        )
        installed = {
            "host": {
                "locked_dir": str(self.base / "locked"),
                "bridge_root": str(self.base / "bridge"),
                "daemon_task_name": "\\fixturedaemon",
            },
            "gateway": {
                "enabled": True, "task_name": "\\fixturegateway", "status_file": str(self.base / "gateway.json"),
                "expected_exit_ip": "203.0.113.42", "expected_country": "US", "trace_url": "",
                "probe_ports": [{"host": "::ffff:127.0.0.1", "port": 1080}],
            },
        }
        with patch("backend.live_backend.installed_config", return_value=installed) as read:
            self.assertIs(LiveBackend._read_selected_bridge(profile, self.base, strict=True, enroll=False), installed)
            read.assert_called_once_with(self.base / "locked" / "bin" / "bridge.config.local.json")
            profile["network"]["probe_ports"][0]["port"] = 1081
            with self.assertRaises(BackendError):
                LiveBackend._read_selected_bridge(profile, self.base, strict=True, enroll=False)

    def test_snapshot_stays_fast_while_background_probe_blocks(self):
        entered, release = Event(), Event()

        def slow(adapter):
            entered.set()
            release.wait(2)
            return vm_snapshot(adapter.config)

        self.vm_probe.side_effect = slow
        backend = LiveBackend(self.store)
        try:
            self.assertTrue(entered.wait(1))
            api = BackendAPI(backend)
            start = perf_counter()
            first = api.get_snapshot()
            elapsed = perf_counter() - start
            self.assertTrue(first["ok"])
            self.assertLess(elapsed, 0.150)
            self.assertFalse(release.is_set())
            first["data"]["vm"]["state"] = "Off"
            self.assertEqual(api.get_snapshot()["data"]["vm"]["state"], "Unknown")
        finally:
            release.set()
            backend.close()
        self.assertFalse(backend._worker.is_alive())

    def test_force_refresh_network_and_companion_service_updates_cache(self):
        def probe(adapter, cancelled):
            return {**network_snapshot(adapter.config), "last_checked_at": iso_utc(), "gateway_state": "online"}

        network = self.enterContext(patch("backend.live_backend.EgressAdapter.probe", autospec=True, side_effect=probe))
        service = self.enterContext(patch("backend.live_backend.ServiceAdapter.action", autospec=True))
        service.side_effect = lambda adapter, action: service_snapshot(adapter.config, checked=iso_utc())
        backend = LiveBackend(self.store)
        self.addCleanup(backend.close)
        api = BackendAPI(backend)
        self.assertTrue(api.network_verify()["ok"])
        self.assertGreaterEqual(network.call_count, 1)
        self.assertEqual(api.get_snapshot()["data"]["network"]["gateway_state"], "online")
        service_id = api.get_config()["data"]["companion_services"][0]["id"]
        result = api.service_action({"id": service_id, "action": "inspect"})
        self.assertTrue(result["ok"])
        self.assertEqual(service.call_args.args[1], "inspect")
        self.assertEqual(api.get_snapshot()["data"]["companion_services"][0], result["data"])

    def test_refresh_quota_publishes_bridge_without_action_lock(self):
        backend = LiveBackend(self.store, dock=Mock())
        self.addCleanup(backend.close)
        bridge_config, _, _ = self.store.current()
        bridge_config = bridge_config["bridge"]
        status_path = self.base / bridge_config["root_dir"] / bridge_config["status_file"]
        request_path = status_path.parent / "quota_refresh_request.json"
        sampled_at = iso_utc()

        def daemon_refresh(_delay):
            self.assertFalse(backend._blocks["bridge"].locked())
            self.assertTrue(request_path.exists())
            req = read_json(request_path)
            atomic_json(status_path, {
                "quota_refresh_ack": {"requested_at": req["requested_at"], "state": "sampled"},
                "official_usage": {
                    "sampled_at": sampled_at,
                    "source_kind": "claude_local_cache",
                    "five_hour": {"used_percentage": 26},
                },
            })

        with (
            patch.object(backend, "_action_lock", None),
            patch("backend.live_backend.monotonic", side_effect=(0, 0, 2.5)),
            patch("backend.live_backend.sleep", side_effect=daemon_refresh) as wait,
        ):
            response = BackendAPI(backend).bridge_refresh_quota()

        self.assertTrue(response["ok"], response)
        wait.assert_called_once_with(0.15)
        bridge = response["data"]
        self.assertEqual(bridge["quota"]["five_hour"]["used_percent"], 26)
        self.assertEqual(bridge["quota"]["sampled_at"], sampled_at)
        self.assertEqual(backend.snapshot()["bridge"], bridge)
        bridge["quota"]["five_hour"]["used_percent"] = 99
        self.assertEqual(backend.snapshot()["bridge"]["quota"]["five_hour"]["used_percent"], 26)

    def test_bridge_lock_acquired_before_action_lock_in_plan_settings(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        action_lock = Lock()
        config, _, _ = self.store.current()
        entered = []

        @contextmanager
        def bridge_lock(expect_action_lock_free=True):
            if expect_action_lock_free:
                self.assertFalse(action_lock.locked())
            entered.append(action_lock.locked())
            yield

        with (
            patch.object(backend, "_action_lock", action_lock),
            patch.object(backend, "_save_config", side_effect=lambda *_a, **_kw: (
                self.assertTrue(action_lock.locked()), config,
            )[1]),
        ):
            with action_lock, patch.dict(backend._blocks, bridge=bridge_lock(expect_action_lock_free=False)):
                backend.bridge_reset_breaker()
            with patch.dict(backend._blocks, bridge=bridge_lock()):
                backend.bridge_reset_breaker()
            with patch.dict(backend._blocks, bridge=bridge_lock()):
                backend.bridge_update_plan_settings(config["bridge"]["plan"])
        self.assertEqual(entered, [True, False, False])

    def test_no_live_probes_in_example_fallback(self):
        no_local = ConfigStore(self.base / "absent.json")
        backend = LiveBackend(no_local)
        self.addCleanup(backend.close)
        result = BackendAPI(backend).network_verify()
        self.assertEqual(result["error"]["code"], "CONFIG_INVALID")
        quota_refresh = BackendAPI(backend).bridge_refresh_quota()
        self.assertEqual(quota_refresh["error"]["code"], "CONFIG_INVALID")
        self.vm_probe.assert_not_called()

    def test_missing_native_binary_has_a_clean_domain_error(self):
        backend = LiveBackend(self.store, dock=RdpDock(native_dir=self.base))
        self.addCleanup(backend.close)
        result = BackendAPI(backend).vm_connect()
        self.assertEqual(result["error"]["code"], "NATIVE_RDP_NOT_BUILT")
        self.assertIsNone(result["data"])

    def test_layout_does_not_wait_for_vm_probe(self):
        dock = Mock()
        dock.update_layout.return_value = {
            "attached": True, "connection_state": 1, "status_text": "Connected", "resolution": "960x680",
        }
        entered, release = Event(), Event()

        def slow(adapter):
            entered.set()
            release.wait(2)
            return vm_snapshot(adapter.config)

        self.vm_probe.side_effect = slow
        backend = LiveBackend(self.store, dock=dock)
        try:
            self.assertTrue(entered.wait(1))
            start = perf_counter()
            result = BackendAPI(backend).update_rdp_layout({"visible": False, "hidden": True})
            self.assertLess(perf_counter() - start, 0.150)
            self.assertTrue(result["ok"])
            self.assertTrue(dock.update_layout.call_args.args[0]["hidden"])
        finally:
            release.set()
            backend.close()

    def test_save_disconnect_holds_action_and_vm_locks(self):
        dock = Mock()
        dock.status.return_value = {**disconnected_layout(), "_seq": 1}
        backend = LiveBackend(self.store, desktop=True, dock=dock)
        backend.close()

        def disconnect():
            self.assertTrue(backend._blocks["vm"].locked())
            self.assertFalse(backend._action_lock.acquire(blocking=False))
            return {**disconnected_layout(), "_seq": 2}

        with patch.object(backend, "_action_lock", Lock()):
            dock.disconnect.side_effect = disconnect
            backend.save_config({"vm": {"rdp": {"port": 13390}}})
        dock.disconnect.assert_called_once()
        self.assertEqual(backend._generations["vm"], 1)
        self.assertEqual(backend._generations["bridge"], 0)

    def test_delayed_layout_and_vm_reads_cannot_republish_connected_state(self):
        layout_entered, vm_entered, release, published, disconnected = (Event() for _ in range(5))
        dock = Mock()
        connected = {**disconnected_layout(), "connection_state": 1, "attached": True, "_seq": 1}

        def layout(_payload):
            layout_entered.set()
            release.wait(3)
            return connected

        def inspect(adapter):
            vm_entered.set()
            release.wait(3)
            return {**vm_snapshot(adapter.config), "state": "Running", "rdp_state": "connected"}

        dock.update_layout.side_effect = layout
        dock.disconnect.return_value = {**disconnected_layout(), "_seq": 2}
        self.vm_probe.side_effect = inspect
        backend = LiveBackend(self.store, desktop=True, dock=dock)
        self.addCleanup(backend.close)
        api = BackendAPI(backend)
        results, disconnect_results = [], []
        original_publish = backend._publish

        def publish(section, value, revision, **kwargs):
            original_publish(section, value, revision, **kwargs)
            if section == "vm":
                published.set()

        def disconnect():
            disconnect_results.append(api.vm_disconnect())
            disconnected.set()

        layout_thread = Thread(target=lambda: results.append(api.update_rdp_layout()), daemon=True)
        disconnect_thread = Thread(target=disconnect, daemon=True)
        with patch.object(backend, "_publish", side_effect=publish):
            layout_thread.start()
            try:
                self.assertTrue(layout_entered.wait(1))
                self.assertTrue(vm_entered.wait(1))
                disconnect_thread.start()
                self.assertTrue(disconnected.wait(1), "VM disconnect waited for a read")
                self.assertTrue(disconnect_results[0]["ok"])
            finally:
                release.set()
                layout_thread.join(2)
                if disconnect_thread.ident is not None:
                    disconnect_thread.join(2)
            self.assertTrue(published.wait(1))
        self.assertEqual(results[0]["data"], disconnected_layout())
        dock.status.assert_not_called()
        snapshot = api.get_snapshot()["data"]
        self.assertEqual(snapshot["vm"]["state"], "Running")
        self.assertEqual(snapshot["vm"]["rdp_state"], "disconnected")
        self.assertNotIn("_seq", snapshot["vm"])

    def test_stalled_background_vm_inspect_leaves_vm_actions_available(self):
        entered, release, finished = Event(), Event(), Event()

        def inspect(adapter):
            if current_thread().name == "studio-inspect":
                entered.set()
                release.wait(3)
            return {**vm_snapshot(adapter.config), "state": "Running"}

        self.vm_probe.side_effect = inspect
        with patch("backend.live_backend.HyperVAdapter.power", autospec=True) as power:
            backend = LiveBackend(self.store, dock=Mock())
            results = []

            def start():
                results.append(BackendAPI(backend).vm_power({"action": "start"}))
                finished.set()

            action = Thread(target=start, daemon=True)
            try:
                self.assertTrue(entered.wait(1))
                action.start()
                self.assertTrue(finished.wait(1), "VM power waited for the background inspect")
                self.assertTrue(results[0]["ok"])
                self.assertEqual(power.call_args.args[1], "start")
            finally:
                release.set()
                if action.ident is not None:
                    action.join(2)
                backend.close()

    def backend_with_manual_sampling(self, *, trace=False):
        if trace:
            self.store.save({"network": {
                "trace_url": "https://trace.example.invalid/",
                "gateway_status_path": "gateway.json",
                "expected_exit_ip": "203.0.113.42", "expected_country": "GB",
                "probe_ports": [
                    {"id": "socks", "label": "SOCKS", "host": "192.168.0.1", "port": 1080},
                    {"id": "vm_relay", "label": "Relay", "host": "192.168.0.2", "port": 13389},
                ],
            }})
        with (
            patch.object(LiveBackend, "_work"),
            patch.object(LiveBackend, "_work_medium"),
        ):
            backend = LiveBackend(self.store, dock=Mock())
        self.addCleanup(backend.close)
        return backend

    def test_visibility_wakes_both_daemon_loops_without_waiting_for_the_state_lock(self):
        backend = self.backend_with_manual_sampling()
        self.assertTrue(backend._worker.daemon)
        self.assertTrue(backend._medium_worker.daemon)
        finished = Event()

        def hide():
            backend.set_visible(False)
            finished.set()

        notifier = Thread(target=hide, daemon=True)
        try:
            with backend._state_lock:
                notifier.start()
                self.assertTrue(finished.wait(1))
                self.assertTrue(backend._wake.is_set())
                self.assertTrue(backend._medium_wake.is_set())
        finally:
            notifier.join(2)
        self.assertEqual((backend._sampling_delay("fast"), backend._sampling_delay("medium")), (20, 45))
        backend._wake.clear()
        backend._medium_wake.clear()
        backend.set_visible(False)
        self.assertFalse(backend._wake.is_set())
        self.assertFalse(backend._medium_wake.is_set())
        backend.set_visible(True)
        self.assertTrue(backend._wake.is_set() and backend._medium_wake.is_set())
        self.assertEqual((backend._sampling_delay("fast"), backend._sampling_delay("medium")), (4, 15))

    def sample_network(self, backend, adapter):
        backend._sample_network(adapter, backend._route_generation, backend._generations["network"])

    def test_startup_edges_and_gateway_restart_coalesce_with_no_idle_trace(self):
        backend = self.backend_with_manual_sampling(trace=True)
        adapter = EgressAdapter(backend._config["network"], self.base)
        opened = set()
        clock = [100.0]

        def restart(_adapter):
            opened.update((1080, 13389))
            self.sample_network(backend, adapter)
            self.assertIsNone(backend._run_trace(automatic=True))

        with (
            patch("backend.live_backend.monotonic", side_effect=lambda: clock[0]),
            patch("backend.adapters.egress.tcp_open", side_effect=lambda _host, port: port in opened),
            patch("backend.adapters.egress.fetch_trace", return_value={"ip": "203.0.113.42", "loc": "GB"}) as fetch,
            patch("backend.adapters.egress.EgressAdapter.probe", autospec=True, side_effect=EgressAdapter.probe) as probe,
            patch("backend.adapters.egress.EgressAdapter.restart", autospec=True, side_effect=restart),
        ):
            self.sample_network(backend, adapter)
            backend._run_trace(automatic=True)
            self.assertEqual(probe.call_count, 1)
            opened.add(1080)
            self.sample_network(backend, adapter)
            opened.add(13389)
            self.sample_network(backend, adapter)
            self.assertTrue(backend._run_trace(automatic=True)["exit_verified"])
            self.assertEqual(probe.call_count, 2)
            fetch.assert_called_once()

            clock[0] += 3600
            self.sample_network(backend, adapter)
            self.assertIsNone(backend._run_trace(automatic=True))
            self.assertIsNone(backend._trace_due)
            self.assertEqual(probe.call_count, 2)

            opened.clear()
            self.sample_network(backend, adapter)
            opened.add(1080)
            self.sample_network(backend, adapter)
            self.assertTrue(backend.network_restart_gateway()["exit_verified"])
            self.sample_network(backend, adapter)
            self.assertIsNone(backend._run_trace(automatic=True))
            self.assertEqual(probe.call_count, 3)
            self.assertEqual(fetch.call_count, 2)

    def test_route_closure_cancels_explicit_check_and_fences_late_probe_result(self):
        backend = self.backend_with_manual_sampling(trace=True)
        adapter = EgressAdapter(backend._config["network"], self.base)
        entered, cancelled, release = Event(), Event(), Event()
        results = []
        is_open = [True]
        original_cancel = TraceCancellation.cancel

        def probe(prober, *, cancelled):
            entered.set()
            self.assertTrue(release.wait(3))
            self.assertTrue(cancelled())
            return {**network_snapshot(prober.config), "gateway_state": "online",
                    "actual_exit_ip": "203.0.113.42", "exit_verified": True}

        def cancel_trace(token):
            original_cancel(token)
            cancelled.set()

        with (
            patch("backend.adapters.egress.EgressAdapter.probe", autospec=True, side_effect=probe),
            patch("backend.adapters.egress.tcp_open", side_effect=lambda *_args: is_open[0]),
            patch.object(TraceCancellation, "cancel", autospec=True, side_effect=cancel_trace),
        ):
            self.sample_network(backend, adapter)
            worker = Thread(target=lambda: results.append(backend.network_verify()), daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                is_open[0] = False
                self.sample_network(backend, adapter)
                self.assertTrue(cancelled.is_set())
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(results[0]["exit_verified"])
        self.assertEqual(backend.snapshot()["network"]["gateway_state"], "offline")

    def test_route_bound_telemetry_takes_precedence_over_configured_trace(self):
        backend = self.backend_with_manual_sampling(trace=True)
        adapter = EgressAdapter(backend._config["network"], self.base)
        endpoints = [
            {"host": port["host"], "port": port["port"]}
            for port in adapter.config["probe_ports"] if port["id"] in ("socks", "vm_relay")
        ]
        proof = {
            "State": "Online", "ExitIP": "203.0.113.42", "Country": "gb", "Time": iso_utc(),
            "Generation": 1, "Route": {"ProbePorts": endpoints},
        }
        unrelated = {**proof, "ExitIP": "198.51.100.9", "Route": {"ProbePorts": [{"host": "127.0.0.1", "port": 9999}]}}
        path = self.base / "gateway.json"
        atomic_json(path, {"Routes": [unrelated, proof]})
        with patch("backend.adapters.egress.tcp_open", return_value=True), patch(
            "backend.adapters.egress.fetch_trace"
        ) as fetch:
            snapshot = backend._run_trace(automatic=True)
            self.assertTrue(snapshot["exit_verified"])
            self.assertEqual(snapshot["actual_country"], "GB")
            self.assertEqual(snapshot["actual_exit_ip"], proof["ExitIP"])
            self.sample_network(backend, adapter)
            proof.update(Country="CA", Generation=2)
            atomic_json(path, {"Routes": [unrelated, proof]})
            self.sample_network(backend, adapter)
            self.assertFalse(backend.snapshot()["network"]["exit_verified"])
            self.assertFalse(backend._run_trace(automatic=True)["exit_verified"])
            fetch.assert_not_called()
            adapter.config["trace_url"] = ""
            atomic_json(path, unrelated)
            self.sample_network(backend, adapter)
            sample = backend.snapshot()["network"]
            self.assertFalse(sample["exit_verified"])
            self.assertEqual(sample["actual_exit_ip"], "")

    def test_telemetry_cannot_revive_failed_or_expired_trace_proof(self):
        backend = self.backend_with_manual_sampling(trace=True)
        adapter = EgressAdapter(backend._config["network"], self.base)
        atomic_json(self.base / "gateway.json", {
            "State": "Online", "ExitIP": "203.0.113.42", "Time": iso_utc(),
        })
        clock = [100.0]
        with (
            patch("backend.live_backend.monotonic", side_effect=lambda: clock[0]),
            patch("backend.adapters.egress.tcp_open", return_value=True),
            patch("backend.adapters.egress.fetch_trace", side_effect=[{}, {"ip": "203.0.113.42", "loc": "GB"}]),
        ):
            self.assertFalse(backend.network_verify()["exit_verified"])
            self.sample_network(backend, adapter)
            self.assertEqual(backend._trace_status, "deep_failed")
            self.assertEqual(backend.snapshot()["network"]["gateway_state"], "degraded")
            self.assertFalse(backend.snapshot()["network"]["exit_verified"])

            self.assertTrue(backend.network_verify()["exit_verified"])
            clock[0] += STATUS_MAX_AGE_SEC + 1
            self.assertFalse(backend.snapshot()["network"]["exit_verified"])
            self.assertEqual(backend._trace_status, "deep_expired")
            self.sample_network(backend, adapter)
            result = backend.snapshot()["network"]
            self.assertEqual(result["gateway_state"], "degraded")
            self.assertFalse(result["exit_verified"])

    def test_theme_save_preserves_inflight_quota_result(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        entered, release = Event(), Event()
        results = []

        def acknowledge(_delay):
            entered.set()
            release.wait(2)
            adapter = backend._bridge_adapter
            status = adapter.root / adapter.config["status_file"]
            req = read_json(status.parent / "quota_refresh_request.json")
            atomic_json(status, {
                "quota_refresh_ack": {"requested_at": req["requested_at"], "state": "sampled"},
                "official_usage": {"sampled_at": iso_utc(), "five_hour": {"used_percent": 27}},
            })

        with patch("backend.live_backend.sleep", side_effect=acknowledge):
            concurrent = Thread(target=lambda: results.append(backend.bridge_refresh_quota()), daemon=True)
            concurrent.start()
            try:
                self.assertTrue(entered.wait(1))
                backend.save_config({"ui": {"theme": "dark"}})
                self.assertEqual(backend._generations["bridge"], 0)
            finally:
                release.set()
                concurrent.join(2)
        self.assertEqual(backend.snapshot()["bridge"], results[0])
        self.assertEqual(results[0]["quota"]["five_hour"]["used_percent"], 27)

    def test_bound_effort_action_updates_bridge_without_saving_studio_config(self):
        path = self.base / "bridge.config.local.json"
        atomic_json(path, {"policy": {"default_effort": "medium", "budget_1h_max": 7}})
        self.store.save({"bridge": {"enabled": True, "config_path": path.name, "default_effort": "low"}})
        _, studio_path, _ = self.store.current()
        before = studio_path.read_bytes()
        backend = self.backend_with_manual_sampling()
        cursor = backend._refresh_bridge(backend._config, self.base)
        self.assertEqual(cursor["default_effort"], "medium")
        api = BackendAPI(backend)
        request = {"default_effort": "high", "effort_revision": cursor["effort_revision"]}
        response = api.bridge_update_plan_settings(request)
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["data"]["default_effort"], "high")
        self.assertEqual(studio_path.read_bytes(), before)
        self.assertEqual(backend.snapshot()["bridge"]["default_effort"], "high")
        response = api.bridge_update_plan_settings({**request, "default_effort": "max"})
        self.assertEqual(response["error"]["code"], "CONFIG_CONFLICT")

    def test_plan_update_retains_previous_bridge_snapshot_until_recomputed(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        config, _, _ = self.store.current()
        plan = config["bridge"]["plan"]
        previous = backend._refresh_bridge(config, self.base)
        previous["quota"]["five_hour"]["used_percent"] = 30
        backend._publish("bridge", previous, backend._generations["bridge"])
        original = backend._refresh_bridge

        def recompute(updated, base):
            self.assertEqual(backend.snapshot()["bridge"], previous)
            return original(updated, base)

        with patch.object(backend, "_refresh_bridge", side_effect=recompute):
            result = backend.bridge_update_plan_settings({**plan, "label": "Updated plan"})
        self.assertEqual(result["quota"]["plan_label"], "Updated plan")
        self.assertEqual(backend.snapshot()["bridge"], result)
        self.assertEqual(backend._generations["bridge"], 1)

    def test_bridge_sharing_fallback_ages_samples_and_is_cleared_on_rebind(self):
        backend = self.backend_with_manual_sampling()
        adapter = backend._bridge_adapter
        now = int(time())
        status = adapter.root / adapter.config["status_file"]
        atomic_json(status, {
            "heartbeat_at": iso_utc(now - 85), "queues": {"queued": 3},
            "local_guard": {"cooldown_until": iso_utc(now + 4)},
        })
        backend._bridge_action(lambda _: None)
        with patch("backend.live_backend.time", return_value=now):
            self.assertEqual(backend.snapshot()["bridge"]["queues"]["queued"], 3)
        denied = PermissionError("fixture sharing conflict")
        denied.winerror = 5
        with (
            patch("backend.adapters.bridge.read_json", side_effect=denied),
            patch("backend.adapters.bridge.time", return_value=now + 6),
            patch("backend.live_backend.time", return_value=now + 6),
        ):
            result = backend._bridge_action(lambda _: None)
            self.assertEqual(result["queues"]["queued"], 3)
            self.assertTrue(result["daemon_stale"])
            self.assertEqual(result["quota"]["local_guard"]["cooldown_remaining_sec"], 0)

            backend.save_config({"bridge": {"root_dir": "other-bridge"}})
            backend._bridge_action(lambda _: None)
            self.assertEqual(backend.snapshot()["bridge"]["queues"]["queued"], 0)
            self.assertIsNone(backend.snapshot()["bridge"]["heartbeat_at"])

    def test_live_reads_age_cached_bridge_and_reuse_running_vm_anchor(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        now = time()
        config = backend._config
        adapter = backend._bridge_adapter
        atomic_json(adapter.root / adapter.config["status_file"], {
            "heartbeat_at": iso_utc(now - 84),
            "local_guard": {"cooldown_until": iso_utc(now + 5)},
        })
        backend._publish("bridge", adapter.snapshot(), 0, bridge_adapter=adapter)
        vm = {**vm_snapshot(config["vm"]), "state": "Running", "uptime_sec": 40,
              "uptime_started_at": iso_utc(now - 40)}
        backend._publish("vm", vm, 0)
        with (
            patch.object(adapter, "_read_sample", side_effect=AssertionError("Snapshot read must use cached data")),
            patch("backend.live_backend.time", side_effect=(now + 0.1, now + 2.1, now + 7.1, now + 8.1)),
        ):
            first = backend.snapshot()
            cursor = {key: first[key] for key in ("snapshot_epoch", "snapshot_rev", "revisions")}
            backend._publish("vm", {**vm, "uptime_sec": 41, "uptime_started_at": iso_utc(now - 39)}, 0)
            self.assertEqual(backend.snapshot(cursor)["changed"], {})
            delta = backend.snapshot(cursor)
            self.assertEqual(set(delta["changed"]), {"bridge"})
            self.assertTrue(delta["changed"]["bridge"]["daemon_stale"])
            self.assertEqual(delta["changed"]["bridge"]["quota"]["local_guard"]["cooldown_remaining_sec"], 0)
            backend._publish("vm", {**vm, "uptime_sec": 1, "uptime_started_at": iso_utc(now + 6)}, 0, restarted=True)
            full = backend.snapshot()
            self.assertEqual(full["vm"]["uptime_started_at"], iso_utc(now + 6))
            self.assertEqual(full["vm"]["uptime_sec"], 2)
            self.assertEqual(full["revisions"]["vm"], cursor["revisions"]["vm"] + 1)

    def test_routine_port_polls_retain_last_verification_time_and_ignore_latency_noise(self):
        backend = self.backend_with_manual_sampling()
        adapter = EgressAdapter(backend._config["network"], self.base)
        sample = network_snapshot(adapter.config)
        for port in sample["ports"]:
            port["open"] = True
        sample["gateway_state"] = "online"
        with patch.object(adapter, "sample_local", side_effect=[
            {**sample, "latency_ms": 10},
            {**sample, "latency_ms": 12},
        ]):
            self.sample_network(backend, adapter)
            first = backend.snapshot()
            self.sample_network(backend, adapter)
        self.assertEqual(first["network"]["last_checked_at"], "")
        cursor = {key: first[key] for key in ("snapshot_epoch", "snapshot_rev", "revisions")}
        self.assertEqual(backend.snapshot(cursor)["changed"], {})

    def test_close_uses_bounded_join_for_daemon_worker(self):
        backend = LiveBackend(self.store)
        backend.close()
        self.assertTrue(backend._worker.daemon)
        with (
            patch.object(backend._worker, "join") as fast_join,
            patch.object(backend._medium_worker, "join") as medium_join,
        ):
            backend.close()
        fast_join.assert_called_once_with(timeout=2.0)
        medium_join.assert_called_once()
        self.assertLessEqual(medium_join.call_args.kwargs["timeout"], 2.0)

    def test_profile_create_strictly_verifies_enabled_bridge_on_existing_profiles(self):
        first_id = "00000000-0000-4000-8000-000000000001"
        second_id = "00000000-0000-4000-8000-000000000002"
        self.store.save({
            "vm": {"vm_id": first_id, "vm_name": "First VM", "credential_ref": "first.xml"},
            "bridge": {"enabled": True, "root_dir": "bridge", "daemon_task_name": "FirstDaemon"},
        })
        inventory = [
            {"vm_id": first_id, "vm_name": "First VM", "static_macs": ["020000000001"]},
            {"vm_id": second_id, "vm_name": "Second VM", "static_macs": ["020000000002"]},
        ]
        legacy_pins = {
            "account_label": "First account",
            "identity": {
                "vm_id": first_id, "static_mac": "020000000001",
                "guest_computer_name": "DESKTOP-AAAAAAA", "guest_username": "UserOne",
            },
        }
        second_profile = {
            "account_label": "Second account", "profile_name": "Second",
            "vm": {"vm_id": second_id, "vm_name": "Second VM", "credential_ref": "second.xml", "rdp": {"port": 13390}},
            "identity": {
                "vm_id": second_id, "static_mac": "020000000002",
                "guest_computer_name": "DESKTOP-BBBBBBB", "guest_username": "UserTwo",
            },
            "network": {"probe_ports": []},
            "bridge": {"enabled": False},
        }
        valid_installed = {
            "host": {
                "locked_dir": str(self.base / "locked-first"),
                "bridge_root": str(self.base / "bridge"),
                "daemon_task_name": "\\firstdaemon",
                "credential_xml": str(self.base / "first.xml"),
                "operator_config_path": "",
            },
            "vm": {
                "id": first_id, "name": "First VM",
                "guest_computer_name": "DESKTOP-AAAAAAA", "guest_username": "UserOne",
            },
            "gateway": {"enabled": False},
        }
        self.enterContext(patch("backend.live_backend.HyperVAdapter.inventory", return_value=inventory))
        backend = self.backend_with_manual_sampling()
        api = BackendAPI(backend)

        # Direct 1.1 -> 2-profile creation (enroll=True, enforce_pins=True) must reject unpinned enabled bridge.
        unpinned = api.profile_create({
            "profile_id": "second", "catalog_revision": 0,
            "legacy_profile": legacy_pins, "profile": second_profile,
        })
        self.assertEqual(unpinned["error"]["code"], "CONFIG_INVALID")
        self.assertIn("Bridge binding", unpinned["error"]["message"])
        self.assertFalse(self.store.is_catalog)

        # Even in an existing 1-profile v2.0 catalog, adding a 2nd profile verifies the non-target existing profile.
        self.assertTrue(api.profile_create({"migrate": True, "catalog_revision": 0})["ok"])
        self.assertTrue(api.profile_update({
            "profile_id": "default", "catalog_revision": 1, "confirm_binding": True,
            "profile": legacy_pins,
        })["ok"])
        rev = self.store.profile_list()["catalog_revision"]
        still_unpinned = api.profile_create({
            "profile_id": "second", "catalog_revision": rev, "profile": second_profile,
        })
        self.assertEqual(still_unpinned["error"]["code"], "CONFIG_INVALID")

        with patch("backend.live_backend.installed_config", return_value=valid_installed):
            self.assertTrue(api.profile_update({
                "profile_id": "default", "catalog_revision": rev, "confirm_binding": True,
                "profile": {"bridge": {"locked_dir": "locked-first"}},
            })["ok"])
        rev = self.store.profile_list()["catalog_revision"]
        mismatched = {
            **valid_installed,
            "host": {**valid_installed["host"], "daemon_task_name": "\\otherdaemon"},
        }
        with patch("backend.live_backend.installed_config", return_value=mismatched):
            rejected = api.profile_create({
                "profile_id": "second", "catalog_revision": rev, "profile": second_profile,
            })
        self.assertEqual(rejected["error"]["code"], "CONFIG_INVALID")
        self.assertEqual(len(self.store.profile_list()["profiles"]), 1)

        with patch("backend.live_backend.installed_config", return_value=valid_installed):
            created = api.profile_create({
                "profile_id": "second", "catalog_revision": rev, "profile": second_profile,
            })
        self.assertTrue(created["ok"], created)
        self.assertEqual([p["id"] for p in created["data"]["profiles"]], ["default", "second"])

    def test_expected_snapshot_epoch_fencing_and_forbid_mixed_bound_effort_and_plan_save(self):
        path = self.base / "bridge.config.local.json"
        atomic_json(path, {"policy": {"default_effort": "low"}})
        self.store.save({"bridge": {"enabled": True, "config_path": path.name, "daemon_task_name": "FixtureDaemon"}})
        backend = self.backend_with_manual_sampling()
        api = BackendAPI(backend)
        epoch = api.get_snapshot()["data"]["snapshot_epoch"]

        # Stale epoch rejected before calling any external adapter
        with (
            patch("backend.live_backend.HyperVAdapter.power", side_effect=AssertionError("Must not run")),
            patch("backend.live_backend.restart_task", side_effect=AssertionError("Must not run")),
            patch("backend.live_backend.EgressAdapter.probe", side_effect=AssertionError("Must not run")),
        ):
            for method, payload in (
                (api.vm_connect, {}),
                (api.vm_disconnect, {}),
                (api.vm_power, {"action": "start"}),
                (api.vm_apply_compute_preset, {"cpu_count": 8, "allow_restart": True}),
                (api.vm_apply_memory_preset, {"preset_id": "balanced", "allow_restart": True}),
                (api.vm_toggle_clipboard, {"enabled": False}),
                (api.network_verify, {}),
                (api.network_restart_gateway, {}),
                (api.service_action, {"id": "example-service", "action": "inspect"}),
                (api.bridge_reset_breaker, {}),
                (api.bridge_reset_session, {"slug": "*"}),
                (api.bridge_restart_daemon, {}),
                (api.bridge_refresh_quota, {}),
                (api.bridge_cancel_job, {}),
                (api.bridge_update_plan_settings, {"default_effort": "high", "effort_revision": "rev"}),
            ):
                with self.subTest(method=method.__name__):
                    res = method({**payload, "expected_snapshot_epoch": "stale"})
                    self.assertEqual(res["error"]["code"], "PROFILE_CHANGED")

        # A05: Mixed bound-effort + Studio plan save in one call is explicitly forbidden (CONFIG_INVALID)
        cursor = backend._refresh_bridge(backend._config, self.base)
        _, studio_path, _ = self.store.current()
        before_studio = studio_path.read_bytes()
        failed = api.bridge_update_plan_settings({
            "plan_label": "New Plan",
            "has_five_hour_limit": True,
            "has_weekly_limit": True,
            "has_weekly_opus_limit": False,
            "default_effort": "high",
            "effort_revision": cursor["effort_revision"],
            "expected_snapshot_epoch": epoch,
        })
        self.assertEqual(failed["error"]["code"], "CONFIG_INVALID")
        self.assertEqual(read_json(path)["policy"]["default_effort"], "low")
        self.assertEqual(studio_path.read_bytes(), before_studio)

    def test_live_job_cancel_publishes_delta_and_cached_heartbeat_expires(self):
        backend = self.backend_with_manual_sampling()
        api = BackendAPI(backend)
        adapter = backend._bridge_adapter
        status = adapter.root / adapter.config["status_file"]
        job_id = "job-20261216-020000-a1b2c3d4"
        now = int(time())
        atomic_json(status, {"heartbeat_at": now, "active_job_id": job_id})
        atomic_json(status.with_name("live_job.json"), {
            "job_id": job_id, "active": True, "phase": "writing_file", "live_preview_text": "Example",
        })
        with patch("backend.live_backend.time", return_value=now), patch("backend.adapters.bridge.time", return_value=now):
            self.assertTrue(api.bridge_reset_breaker()["ok"])
            first = api.get_snapshot()["data"]
            cursor = {key: first[key] for key in ("snapshot_epoch", "snapshot_rev", "revisions")}
            self.assertFalse(first["bridge"]["live_job"]["cancel_requested"])
            tray_bridge = backend.tray_summary()["bridge"]
            self.assertEqual(set(tray_bridge), {
                "enabled", "default_model", "guest_claude_logged_in", "daemon_healthy",
                "circuit_breaker", "active_job_id", "queues", "live_job", "quota",
            })
            self.assertEqual(tray_bridge["live_job"], {"active": True})
            result = api.bridge_cancel_job({"job_id": job_id, "expected_snapshot_epoch": first["snapshot_epoch"]})
            self.assertTrue(result["ok"], result)
            job = result["data"]["live_job"]
            self.assertTrue(job["active"])
            self.assertTrue(job["cancel_requested"])
            self.assertEqual(job["live_preview_text"], "Example")
            self.assertEqual(backend.snapshot()["bridge"]["live_job"], job)
            delta = api.get_snapshot_delta(cursor)["data"]
            self.assertEqual(set(delta["changed"]), {"bridge"})
            self.assertEqual(delta["changed"]["bridge"]["live_job"], job)
            self.assertGreater(delta["revisions"]["bridge"], cursor["revisions"]["bridge"])
        with patch("backend.adapters.bridge.read_json", side_effect=AssertionError("Unexpected probe")):
            with patch("backend.live_backend.time", return_value=now + 90):
                self.assertTrue(backend.snapshot()["bridge"]["live_job"]["active"])
            with patch("backend.live_backend.time", return_value=now + 91):
                aged = backend.snapshot()["bridge"]
                self.assertTrue(aged["daemon_stale"])
                self.assertFalse(aged["live_job"]["active"])
                self.assertEqual(aged["live_job"]["terminal_state"], "error")

    def test_bridge_restart_daemon_rejects_busy_running_job_or_running_dir_descriptor_unless_forced(self):
        self.store.save({"bridge": {"enabled": True, "daemon_task_name": "FixtureDaemon"}})
        backend = self.backend_with_manual_sampling()
        api = BackendAPI(backend)
        status_path = backend._bridge_adapter.root / backend._bridge_adapter.config["status_file"]
        atomic_json(status_path, {
            "heartbeat_at": iso_utc(),
            "active_job_id": "job-42",
            "active_job_stage": "running",
            "queues": {"queued": 0, "running": 1, "completed": 0},
        })
        with patch("backend.live_backend.restart_task") as restart:
            busy = api.bridge_restart_daemon({})
            self.assertEqual(busy["error"]["code"], "ACTION_BUSY")
            restart.assert_not_called()

            # Even when heartbeat is >90s stale and status.json shows 0 running, an active
            # jobs/running/*.json descriptor on disk MUST block unforced restart!
            atomic_json(status_path, {
                "heartbeat_at": iso_utc(time() - 300),
                "queues": {"queued": 0, "running": 0, "completed": 0},
            })
            running_job = backend._bridge_adapter.root / "jobs" / "running" / "job-coldboot.json"
            atomic_json(running_job, {"job_id": "job-coldboot"})
            busy_stale = api.bridge_restart_daemon({})
            self.assertEqual(busy_stale["error"]["code"], "ACTION_BUSY")
            restart.assert_not_called()

            forced = api.bridge_restart_daemon({"force": True})
            self.assertTrue(forced["ok"], forced)
            restart.assert_called_once_with("FixtureDaemon")

            running_job.unlink()

            # B05: Active client.lock owned by a live PID, jobs/queued/*.json, or OSError on running dir
            # must all fail closed with ACTION_BUSY while holding client.transition.lock!
            queued_job = backend._bridge_adapter.root / "jobs" / "queued" / "job-queued.json"
            atomic_json(queued_job, {"job_id": "job-queued"})
            self.assertEqual(api.bridge_restart_daemon({})["error"]["code"], "ACTION_BUSY")
            queued_job.unlink()

            import os as _os
            client_lock = status_path.parent / "client.lock"
            atomic_json(client_lock, {"pid": _os.getpid()})
            self.assertEqual(api.bridge_restart_daemon({})["error"]["code"], "ACTION_BUSY")
            client_lock.unlink()

            running_dir = backend._bridge_adapter.root / "jobs" / "running"
            orig_iterdir = Path.iterdir
            with patch.object(
                Path, "iterdir", autospec=True,
                side_effect=lambda p: (_ for _ in ()).throw(PermissionError("denied")) if p == running_dir else orig_iterdir(p),
            ):
                self.assertEqual(api.bridge_restart_daemon({})["error"]["code"], "ACTION_BUSY")

            # Verify lock contention / PermissionError via BackendAPI also returns ACTION_BUSY (never CONFIG_CONFLICT or INTERNAL_ERROR)
            with backend._bridge_adapter._lock_state_transition(status_path.parent):
                with patch("backend.adapters.bridge.monotonic", side_effect=(0.0, 3.0)):
                    self.assertEqual(api.bridge_restart_daemon({})["error"]["code"], "ACTION_BUSY")

            # Restart is fenced by the marker. The transition lock remains free for settlement.
            lock_observed_free = []

            def assert_transition_lock_free(_task_name):
                with _lock_transition(status_path.parent):
                    self.assertTrue(_read_power_guard(status_path.parent)["active"])
                    lock_observed_free.append(True)

            restart.reset_mock()
            restart.side_effect = assert_transition_lock_free
            idle_stale = api.bridge_restart_daemon({})
            self.assertTrue(idle_stale["ok"], idle_stale)
            self.assertEqual(lock_observed_free, [True])
            self.assertFalse(_read_power_guard(status_path.parent)["active"])
            restart.assert_called_once_with("FixtureDaemon")

    def power_fixture(self):
        self.store.save({"bridge": {"enabled": True}})
        backend = self.backend_with_manual_sampling()
        adapter = backend._bridge_adapter
        status = adapter.root / adapter.config["status_file"]
        atomic_json(status, {})
        backend.dock.disconnect.return_value = disconnected_layout()
        self.vm_probe.side_effect = lambda vm: {**vm_snapshot(vm.config), "state": "Off"}
        return backend, adapter, status

    def test_power_busy_evidence_precedes_lock_generation_and_desktop(self):
        backend, adapter, status = self.power_fixture()
        jobs = adapter.root / "jobs"
        generation = backend._generations["vm"]
        for path, data in (
            (jobs / "queued" / f"{POWER_JOB}.json", {}),
            (jobs / "running" / f"{POWER_JOB}.json", {}),
            (jobs / "running" / f"{POWER_JOB}.progress.json", {}),
            (status.parent / "client.lock", {"pid": os.getpid()}),
            (status.parent / "live_job.json", {"job_id": POWER_JOB, "active": True}),
            (status, {"heartbeat_at": iso_utc(), "queues": {"queued": 1}}),
            (status, {"active_job_id": POWER_JOB}),
        ):
            atomic_json(path, data)
            with self.subTest(signal=path.name), patch.object(adapter, "_lock_state_transition") as transition, \
                    patch("backend.live_backend.HyperVAdapter.power") as power:
                for action in ("stop", "restart"):
                    error = BackendAPI(backend).vm_power({"action": action})["error"]
                    self.assertEqual(error["code"], "ACTION_BUSY")
                    self.assertIn("停止并保稿", error["message"])
                transition.assert_not_called()
                power.assert_not_called()
                backend.dock.disconnect.assert_not_called()
                self.assertEqual(backend._generations["vm"], generation)
            path.unlink()

    def test_power_rechecks_after_claim_and_allows_only_verified_history(self):
        backend, adapter, status = self.power_fixture()
        jobs = adapter.root / "jobs"
        queued = jobs / "queued" / f"{POWER_JOB}.json"
        running = jobs / "running" / queued.name
        running.parent.mkdir(parents=True)
        check = adapter._assert_idle_for_power

        def submit_between_checks(path):
            check(path)
            atomic_json(queued, {})

        with patch.object(adapter, "_assert_idle_for_power", side_effect=submit_between_checks), \
                patch("backend.live_backend.HyperVAdapter.power") as power:
            self.assertEqual(BackendAPI(backend).vm_power({"action": "stop"})["error"]["code"], "ACTION_BUSY")
            power.assert_not_called()
        queued.rename(running)
        self.assertEqual(BackendAPI(backend).vm_power({"action": "restart"})["error"]["code"], "ACTION_BUSY")
        running.unlink()
        atomic_json(status, {"heartbeat_at": iso_utc(time() - 300), "queues": {"running": 1}})
        atomic_json(status.parent / "client.lock", {"pid": os.getpid(), "process_creation_time_100ns": 1})
        atomic_json(status.parent / "live_job.json", {"job_id": POWER_JOB, "active": True})
        atomic_json(running.with_suffix(".progress.json"), {})
        result = jobs / "completed" / POWER_JOB / "result.json"
        atomic_json(result, {"job_id": POWER_JOB, "state": "running"})
        self.assertEqual(BackendAPI(backend).vm_power({"action": "stop"})["error"]["code"], "ACTION_BUSY")
        atomic_json(result, {"job_id": POWER_JOB, "state": "completed"})
        with patch.object(adapter, "_process_identity", return_value=(True, 2)), \
                patch("backend.live_backend.HyperVAdapter.power") as power:
            self.assertEqual(backend.vm_power("stop")["state"], "Off")
            power.assert_called_once_with("stop")
        self.assertFalse(_read_power_guard(status.parent)["active"])

    def test_forced_power_cancels_without_waiting_and_releases_only_own_marker(self):
        backend, adapter, status = self.power_fixture()
        marker = status.parent / "power_guard.json"
        client = status.parent / "client.lock"
        atomic_json(client, {"pid": os.getpid()})
        jobs = adapter.root / "jobs"
        for queue, suffix in (("queued", "1"), ("running", "2")):
            atomic_json(jobs / queue / (POWER_JOB[:-1] + suffix + ".json"), {})

        def failed(action):
            with _lock_transition(status.parent):
                self.assertEqual(_read_power_guard(status.parent)["action"], action)
                self.assertTrue(client.exists())
                self.assertEqual(len(list((jobs / "cancel").glob("*.json"))), 2)
            raise BackendError("COMMAND_FAILED", "fixture")

        with patch("backend.live_backend.HyperVAdapter.power", side_effect=failed):
            result = BackendAPI(backend).vm_power({"action": "restart", "force": True})
            self.assertEqual(result["error"]["code"], "COMMAND_FAILED")
        self.assertFalse(read_json(marker)["active"])
        with adapter.hold_power_guard("stop", force=True):
            self.assertEqual(BackendAPI(backend).vm_power({"action": "stop", "force": True})["error"]["code"],
                             "ACTION_BUSY")
            other = {**read_json(marker), "owner_token": "other"}
            atomic_json(marker, other)
        self.assertEqual(read_json(marker), other)

    def test_process_contention_and_mcp_release_during_slow_power(self):
        backend, adapter, status = self.power_fixture()
        ctx = multiprocessing.get_context("spawn")
        ready, proceed, released = (ctx.Event() for _ in range(3))
        child = ctx.Process(target=power_lock_worker, args=(adapter.root, ready, proceed, released))
        child.start()
        try:
            self.assertTrue(ready.wait(8))
            start = perf_counter()
            for force in (False, True):
                result = BackendAPI(backend).vm_power({"action": "stop", "force": force})
                self.assertEqual(result["error"]["code"], "ACTION_BUSY")
            self.assertLess(perf_counter() - start, 1.5)
            proceed.set()
            with _lock_transition(status.parent):
                pass

            def slow_stop(action):
                released.set()
                child.join(4)
                self.assertEqual(child.exitcode, 0)
                # Simulate a command longer than the MCP transition timeout.
                Event().wait(2.05)
                with _lock_transition(status.parent):
                    self.assertFalse((status.parent / "client.lock").exists())
                self.assertTrue(_read_power_guard(status.parent)["active"])

            with patch("backend.live_backend.HyperVAdapter.power", side_effect=slow_stop):
                backend.vm_power("stop", force=True)
            self.assertFalse(_read_power_guard(status.parent)["active"])
        finally:
            proceed.set()
            released.set()
            child.join(5)
            if child.is_alive():
                child.terminate()
                child.join()

    @unittest.skipUnless(os.name == "nt", "Requires Windows PowerShell")
    def test_safe_power_transitions_without_hyperv(self):
        # Execute only the adapter fragment with stub commands and synthetic states.
        script = r"""
$ErrorActionPreference = 'Stop'
function Start-Sleep {}
function Stop-VM { $script:commands += 'S' }
function Resume-VM { $script:commands += 'R' }
function Get-VM {
    if (-not $script:states.Count) { throw 'Unexpected poll' }
    return @{ Id = 1; State = $script:states.Dequeue() }
}
function Test-Stop([string]$initial, [string[]]$next, [string]$expected) {
    $script:commands = ''
    $script:states = [Collections.Queue]::new()
    foreach ($state in $next) { $script:states.Enqueue($state) }
    $vm = @{ Id = 1; State = $initial }
    try {
""" + STOP + r"""
    } catch {
        if ($expected -eq 'blocked' -and -not $script:commands) { return }
        throw
    }
    if ($script:commands -ne $expected -or $vm.State -ne 'Off') { throw 'Unexpected shutdown behavior' }
}
Test-Stop 'Paused' @('Resuming','Running','Stopping','Off') 'RS'
Test-Stop 'Starting' @('Running','Off') 'S'
Test-Stop 'Stopping' @('Stopping','Off') ''
Test-Stop 'Off' @() ''
Test-Stop 'Saved' @() 'blocked'
Test-Stop 'Unknown' @() 'blocked'
"""
        self.assertNotIn("-Force", STOP)
        self.assertNotIn("-TurnOff", STOP)
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_power_disabled_start_and_restart_verification(self):
        backend, adapter, status = self.power_fixture()
        self.vm_probe.side_effect = lambda vm: {**vm_snapshot(vm.config), "state": "Running"}
        with patch("backend.live_backend.HyperVAdapter.power") as power:
            self.assertEqual(backend.vm_power("restart")["state"], "Running")
            self.assertFalse(_read_power_guard(status.parent)["active"])
            with patch.object(adapter, "hold_power_guard", side_effect=AssertionError):
                backend.vm_power("start")
                with patch.dict(backend._config["bridge"], enabled=False):
                    backend.vm_power("restart")
            self.assertEqual(power.call_count, 3)
            self.assertEqual(BackendAPI(backend).vm_power({"action": "stop"})["error"]["code"], "COMMAND_FAILED")
            self.assertFalse(_read_power_guard(status.parent)["active"])

    def test_gateway_telemetry_enforces_route_vm_id_guid_match(self):
        vm_one = "00000000-0000-4000-8000-000000000001"
        vm_two = "00000000-0000-4000-8000-000000000002"
        self.store.save({"vm": {"vm_id": vm_one}})
        backend = self.backend_with_manual_sampling(trace=True)
        adapter = EgressAdapter(backend._config["network"], self.base)
        endpoints = [
            {"host": port["host"], "port": port["port"]}
            for port in adapter.config["probe_ports"] if port["id"] in ("socks", "vm_relay")
        ]
        path = self.base / "gateway.json"
        atomic_json(path, {
            "State": "Online", "ExitIP": "203.0.113.42", "Country": "GB", "Time": iso_utc(),
            "Generation": 1, "Route": {"VmId": f"{{{vm_two.upper()}}}", "ProbePorts": endpoints},
        })
        with patch("backend.adapters.egress.tcp_open", return_value=True), patch(
            "backend.adapters.egress.fetch_trace", return_value={},
        ):
            self.sample_network(backend, adapter)
            self.assertFalse(backend.snapshot()["network"]["exit_verified"])

            atomic_json(path, {
                "State": "Online", "ExitIP": "203.0.113.42", "Country": "GB", "Time": iso_utc(),
                "Generation": 2, "Route": {"VmId": f"{{{vm_one.upper()}}}", "ProbePorts": endpoints},
            })
            self.sample_network(backend, adapter)
            self.assertTrue(backend.snapshot()["network"]["exit_verified"])

    def test_audit_cancel_fences_audit_id_and_cosmetic_ui_save_skips_inventory_and_tray_summary_skips_sessions(self):
        first_id = "00000000-0000-4000-8000-000000000001"
        second_id = "00000000-0000-4000-8000-000000000002"
        self.store.save({"vm": {"vm_id": first_id, "credential_ref": "first.xml"}, "bridge": {"enabled": True}})
        self.store.catalog_edit("migrate", 0)
        self.store.catalog_edit("update", 1, key="default", confirm_binding=True, patch={
            "account_label": "First",
            "bridge": {"enabled": False},
            "identity": {"static_mac": "020000000001", "guest_computer_name": "DESKTOP-AAAAAAA", "guest_username": "UserA"},
        })
        self.store.catalog_edit("create", 2, key="second", patch={
            "account_label": "Second", "profile_name": "Second",
            "vm": {"vm_id": second_id, "vm_name": "Second VM", "credential_ref": "second.xml", "rdp": {"port": 13390}},
            "identity": {"static_mac": "020000000002", "guest_computer_name": "DESKTOP-BBBBBBB", "guest_username": "UserB"},
            "network": {"probe_ports": []},
            "bridge": {"enabled": False},
        })
        inventory = [
            {"vm_id": first_id, "vm_name": "Example VM", "static_macs": ["020000000001"]},
            {"vm_id": second_id, "vm_name": "Second VM", "static_macs": ["020000000002"]},
        ]
        with patch("backend.live_backend.HyperVAdapter.inventory", return_value=inventory) as inv_mock:
            backend = self.backend_with_manual_sampling()
            self.assertEqual(inv_mock.call_count, 1)
            api = BackendAPI(backend)
            epoch = api.get_snapshot()["data"]["snapshot_epoch"]
            saved = api.save_config({
                "ui": {"theme": "dark"}, "sampling": {"fast_visible_sec": 5}, "expected_snapshot_epoch": epoch,
            })
            self.assertTrue(saved["ok"], saved)
            # P06: UI / sampling saves must NOT re-run 6s HyperVAdapter.inventory()
            self.assertEqual(inv_mock.call_count, 1)

        # P08: tray_summary returns lightweight fields without sessions list
        backend._bridge_sample = (
            {**backend._config["bridge"], "enabled": True},
            ({"heartbeat_at": iso_utc(), "guest_claude_logged_in": True}, [], {}, [{"slug": "s1", "session_id": "id1", "updated_at": ""}]),
            None,
        )
        summary = backend.tray_summary()
        self.assertNotIn("sessions", summary["bridge"])
        self.assertTrue(summary["bridge"]["guest_claude_logged_in"])

        # L01: Client-supplied audit_id + catalog cancel requires non-empty matching audit_id
        started, release = Event(), Event()
        responses = []

        def slow_inspect(_binding, _profile, op, _installed):
            started.set()
            release.wait(2)
            op.record("rdp_locks", "RDP_LOCKED")

        client_audit_id = "audit_client_supplied_001"
        req = {
            "profile_id": "default",
            "catalog_revision": self.store.profile_list()["catalog_revision"],
            "audit_id": client_audit_id,
        }
        self.assertEqual(api.studio_run_audit({**req, "audit_id": "short"})["error"]["code"], "INVALID_PAYLOAD")
        with patch("backend.live_backend.inspect_isolation", side_effect=slow_inspect):
            worker = Thread(target=lambda: responses.append(api.studio_run_audit(req)), daemon=True)
            worker.start()
            self.assertTrue(started.wait(1))
            self.assertEqual(backend._audit_operation.audit_id, client_audit_id)
            # In catalog mode, empty / omitted audit_id on cancel is rejected with CONFIG_INVALID!
            self.assertEqual(api.studio_cancel_audit({})["error"]["code"], "CONFIG_INVALID")
            self.assertEqual(api.studio_cancel_audit({"audit_id": "wrong_audit_id"})["data"], {"cancelled": False})
            self.assertIsNone(backend._audit_operation.reason)
            self.assertEqual(api.studio_cancel_audit({"audit_id": client_audit_id})["data"], {"cancelled": True})
            release.set()
            worker.join(1)
        self.assertEqual(responses[0]["error"]["code"], "AUDIT_CANCELLED")
