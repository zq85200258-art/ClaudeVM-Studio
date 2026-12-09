import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import perf_counter
from unittest.mock import Mock, patch

from backend.adapters.egress import network_snapshot
from backend.adapters.hyperv import vm_snapshot
from backend.adapters.services import service_snapshot
from backend.api import BackendAPI
from backend.common import atomic_json, iso_utc
from backend.config_store import ConfigStore
from backend.live_backend import LiveBackend
from backend.rdp_dock import RdpDock, disconnected_layout


class LiveBackendTests(unittest.TestCase):
    def setUp(self):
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
            self.assertTrue(backend._blocks["bridge"].locked())
            self.assertTrue(request_path.exists())
            atomic_json(status_path, {"official_usage": {
                "sampled_at": sampled_at,
                "source_kind": "claude_local_cache",
                "five_hour": {"used_percentage": 26},
            }})

        with (
            patch.object(backend, "_action_lock", None),
            patch("backend.adapters.bridge.monotonic", side_effect=(0, 0, 2.5)),
            patch("backend.adapters.bridge.sleep", side_effect=daemon_refresh) as wait,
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

    def test_bridge_actions_take_action_lock_before_bridge_lock(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        action_lock = Lock()
        config, _, _ = self.store.current()

        @contextmanager
        def bridge_lock():
            self.assertFalse(action_lock.acquire(blocking=False))
            yield

        operations = (
            backend.bridge_reset_breaker,
            lambda: backend.bridge_update_plan_settings(config["bridge"]["plan"]),
        )
        with (
            patch.object(backend, "_action_lock", action_lock),
            patch.object(backend, "_save_config", return_value=config),
        ):
            for operation in operations:
                with patch.dict(backend._blocks, bridge=bridge_lock()):
                    operation()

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
        self.assertEqual(backend._revisions["vm"], 1)
        self.assertEqual(backend._revisions["bridge"], 0)

    def test_delayed_layout_and_vm_reads_cannot_republish_connected_state(self):
        entered, release = Event(), Event()
        dock = Mock()
        connected = {**disconnected_layout(), "connection_state": 1, "attached": True, "_seq": 1}

        def layout(_payload):
            entered.set()
            release.wait(2)
            return connected

        dock.update_layout.side_effect = layout
        dock.disconnect.return_value = {**disconnected_layout(), "_seq": 2}
        dock.status.return_value = connected
        backend = LiveBackend(self.store, dock=dock)
        backend.close()
        api = BackendAPI(backend)
        results = []
        concurrent = Thread(target=lambda: results.append(api.update_rdp_layout()), daemon=True)
        concurrent.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertTrue(api.vm_disconnect()["ok"])
        finally:
            release.set()
            concurrent.join(2)
        self.assertEqual(results[0]["data"], disconnected_layout())
        backend._desktop = True
        backend._stopped.clear()
        try:
            backend._refresh_vm(backend._config, self.base)
        finally:
            backend._stopped.set()
        dock.status.assert_called_once()
        snapshot = api.get_snapshot()["data"]
        self.assertEqual(snapshot["vm"]["rdp_state"], "disconnected")
        self.assertNotIn("_seq", snapshot["vm"])

    def test_theme_save_preserves_inflight_quota_result(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        entered, release = Event(), Event()
        results = []

        def refresh(adapter):
            entered.set()
            release.wait(2)
            result = adapter.snapshot()
            result["quota"]["five_hour"]["used_percent"] = 27
            return result

        with patch("backend.live_backend.BridgeAdapter.refresh_quota", autospec=True, side_effect=refresh):
            concurrent = Thread(target=lambda: results.append(backend.bridge_refresh_quota()), daemon=True)
            concurrent.start()
            try:
                self.assertTrue(entered.wait(1))
                backend.save_config({"ui": {"theme": "dark"}})
                self.assertEqual(backend._revisions["bridge"], 0)
            finally:
                release.set()
                concurrent.join(2)
        self.assertEqual(backend.snapshot()["bridge"], results[0])
        self.assertEqual(results[0]["quota"]["five_hour"]["used_percent"], 27)

    def test_plan_update_retains_previous_bridge_snapshot_until_recomputed(self):
        backend = LiveBackend(self.store, dock=Mock())
        backend.close()
        config, _, _ = self.store.current()
        plan = config["bridge"]["plan"]
        previous = backend._refresh_bridge(config, self.base)
        previous["quota"]["five_hour"]["used_percent"] = 30
        backend._publish("bridge", previous, backend._revisions["bridge"])
        original = backend._refresh_bridge

        def recompute(updated, base):
            self.assertEqual(backend.snapshot()["bridge"], previous)
            return original(updated, base)

        with patch.object(backend, "_refresh_bridge", side_effect=recompute):
            result = backend.bridge_update_plan_settings({**plan, "label": "Updated plan"})
        self.assertEqual(result["quota"]["plan_label"], "Updated plan")
        self.assertEqual(backend.snapshot()["bridge"], result)
        self.assertEqual(backend._revisions["bridge"], 1)

    def test_close_uses_bounded_join_for_daemon_worker(self):
        backend = LiveBackend(self.store)
        backend.close()
        self.assertTrue(backend._worker.daemon)
        with patch.object(backend._worker, "join") as join:
            backend.close()
        join.assert_called_once_with(timeout=2.0)
