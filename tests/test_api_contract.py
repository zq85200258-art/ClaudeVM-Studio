import inspect
import unittest
from datetime import datetime
from time import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.api import ACTIONS, BackendAPI
from backend.config_store import ConfigStore
from backend.mock_backend import MockBackend


class MockApiTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.path = Path(folder) / "profile.json"
        self.api = BackendAPI(MockBackend(ConfigStore(self.path, mock=True)))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("Mock must not probe")))
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("Mock must not run commands")))

    def success(self, result):
        self.assertEqual(set(result), {"ok", "data", "error", "timestamp"})
        self.assertIs(result["ok"], True, result)
        self.assertIsNone(result["error"])
        self.assertTrue(result["timestamp"].endswith("Z"))
        self.assertEqual(datetime.fromisoformat(result["timestamp"]).utcoffset().total_seconds(), 0)
        return result["data"]

    def error(self, result, code):
        self.assertFalse(result["ok"])
        self.assertIsNone(result["data"])
        self.assertEqual(result["error"]["code"], code)
        self.assertTrue(result["timestamp"].endswith("Z"))

    def test_profile_actions_keep_config_projection_and_fence_old_snapshot(self):
        initial = self.success(self.api.get_snapshot())
        first = self.success(self.api.profile_list())
        self.assertEqual(first["schema_version"], "1.1")
        self.assertEqual(first["catalog_revision"], 0)
        self.assertEqual(self.api.profile_create({"profile_id": "con", "catalog_revision": 0, "profile": {}})
                         ["error"]["code"], "INVALID_PAYLOAD")
        catalog = self.success(self.api.profile_create({
            "profile_id": "second", "catalog_revision": 0,
            "profile": {"profile_name": "Second", "vm": {"rdp": {"port": 13390}}, "network": {"probe_ports": []}},
        }))
        self.assertEqual(catalog["schema_version"], "2.0")
        self.assertEqual(set(catalog["profiles"][0]), {"id", "profile_name", "account_label"})
        epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
        self.assertNotEqual(initial["snapshot_epoch"], epoch)
        self.assertEqual(self.api.vm_connect()["error"]["code"], "PROFILE_CHANGED")
        self.assertTrue(self.api.vm_connect({"expected_snapshot_epoch": epoch})["ok"])
        switched = self.success(self.api.switch_profile({"profile_id": "second", "catalog_revision": 1}))
        self.assertEqual(switched["vm"]["rdp_state"], "disconnected")
        self.assertEqual(self.success(self.api.get_config())["schema_version"], "1.1")
        self.assertEqual(self.api.save_config({"expected_snapshot_epoch": epoch})["error"]["code"], "PROFILE_CHANGED")
        self.assertEqual(self.api.window_fullscreen({"fullscreen": True})["error"]["code"], "PROFILE_CHANGED")
        self.assertTrue(self.api.window_fullscreen({"fullscreen": True, "expected_snapshot_epoch": switched["snapshot_epoch"]})["ok"])
        self.assertEqual(self.api.profile_remove({"profile_id": "second", "catalog_revision": 1})["error"]["code"], "CONFIG_INVALID")
        self.assertTrue(self.api.profile_remove({"profile_id": "default", "catalog_revision": 1})["ok"])

    def test_preset_edit_preserves_topology(self):
        self.success(self.api.profile_create({"migrate": True, "catalog_revision": 0}))
        epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
        self.success(self.api.vm_connect({"expected_snapshot_epoch": epoch}))
        self.success(self.api.save_config({"expected_snapshot_epoch": epoch, "vm": {
            "cpu_presets": [6], "fixed_memory_presets_mb": [6144],
        }}))
        after = self.success(self.api.get_snapshot())
        self.assertEqual(after["snapshot_epoch"], epoch)
        self.assertEqual(after["vm"]["rdp_state"], "connected")
        self.assertEqual(after["config_summary"]["cpu_presets"], [6])
        self.assertEqual(after["config_summary"]["fixed_memory_presets_mb"], [6144])
        self.assertEqual(self.success(self.api.profile_list())["catalog_revision"], 1)
        self.error(self.api.vm_apply_compute_preset({"cpu_count": 8, "expected_snapshot_epoch": epoch}),
                   "INVALID_PAYLOAD")

    def test_compute_requires_current_epoch(self):
        old = self.success(self.api.get_snapshot())["snapshot_epoch"]
        self.success(self.api.profile_create({"migrate": True, "catalog_revision": 0}))
        apply = self.api.vm_apply_compute_preset
        self.error(apply({"cpu_count": 8}), "PROFILE_CHANGED")
        self.error(apply({"cpu_count": 8, "expected_snapshot_epoch": old}), "PROFILE_CHANGED")
        epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
        self.assertEqual(self.success(apply({"cpu_count": 8, "expected_snapshot_epoch": epoch}))["cpu_count"], 8)

    def test_compute_rejects_unknown_preset(self):
        for payload in ({}, {"cpu_count": True}, {"fixed_memory_mb": False}, {"cpu_count": 5},
                        {"fixed_memory_mb": 1024}, {"cpu_count": 8, "allow_restart": 1},
                        {"cpu_count": 8, "fixed_memory_mb": None}, {"cpu_count": 8.0}):
            self.error(self.api.vm_apply_compute_preset(payload), "INVALID_PAYLOAD")

    def test_compute_delta_changes_vm_only(self):
        self.success(self.api.vm_power({"action": "stop", "force": True}))
        cursor = self.cursor(self.success(self.api.get_snapshot()))
        vm = self.success(self.api.vm_apply_compute_preset({"cpu_count": 8, "fixed_memory_mb": 12288}))
        gpu = vm["gpu_partition"]
        self.assertEqual((gpu["state"], gpu["adapter_count"], gpu["quota_mode"]), ("detached", 0, "none"))
        self.assertIsNone(gpu["probe"])
        self.assertEqual(vm["memory_assigned_mb"], 0)
        self.assertFalse(vm["dynamic_memory"])
        for key in ("memory_startup_mb", "memory_min_mb", "memory_max_mb"):
            self.assertEqual(vm[key], 12288)
        self.assertEqual(self.success(self.api.get_snapshot_delta(cursor))["changed"], {"vm": vm})
        self.assertEqual(self.success(self.api.vm_power({"action": "start"}))["memory_assigned_mb"], 12288)

    def test_public_api_and_payload_signatures(self):
        public = {name for name in dir(self.api) if not name.startswith("_")}
        self.assertEqual(public, ACTIONS | {"get_snapshot", "get_snapshot_delta", "get_config"})
        for name in public:
            payload, = inspect.signature(getattr(self.api, name)).parameters.values()
            self.assertEqual(payload.name, "payload")
            self.assertIsNone(payload.default)
            self.error(getattr(self.api, name)([]), "INVALID_PAYLOAD")

    def test_isolation_audit_envelopes_validate_target_and_demo_evidence(self):
        from backend.isolation_audit import CHECKS

        self.error(self.api.studio_run_audit(), "INVALID_PAYLOAD")
        self.error(self.api.studio_run_audit({"profile_id": "default", "catalog_revision": True}), "INVALID_PAYLOAD")
        self.error(self.api.studio_run_audit({"profile_id": "default", "catalog_revision": 1}), "PROFILE_CHANGED")
        self.error(self.api.studio_run_audit({"profile_id": "missing", "catalog_revision": 0}), "NOT_FOUND")
        result = self.success(self.api.studio_run_audit({"profile_id": "default", "catalog_revision": 0}))
        self.assertEqual(set(result), {"audit_id", "checks"})
        self.assertIsInstance(result["audit_id"], str)
        self.assertTrue(result["audit_id"])
        self.assertEqual([row["check"] for row in result["checks"]], list(CHECKS))
        for row in result["checks"]:
            self.assertEqual(set(row), {"check", "status", "code", "summary"})
            self.assertEqual((row["status"], row["code"]), ("skip", "DEMO"))
        self.assertEqual(self.success(self.api.studio_cancel_audit()), {"cancelled": False})

    def test_snapshot_and_config_schema(self):
        snapshot = self.success(self.api.get_snapshot())
        config = self.success(self.api.get_config())
        self.assertEqual(set(snapshot), {
            "mode", "profile_name", "vm", "network", "bridge", "companion_services", "config_summary",
            "snapshot_epoch", "snapshot_rev", "revisions",
        })
        self.assertEqual(set(config), {
            "schema_version", "profile_name", "vm", "network", "bridge", "companion_services", "ui",
        })
        self.assertEqual(snapshot["mode"], "mock")
        self.assertEqual(config["schema_version"], "1.1")
        self.assertEqual(set(snapshot["vm"]), {
            "name", "state", "uptime_sec", "uptime_started_at", "cpu_count", "dynamic_memory", "memory_assigned_mb",
            "memory_startup_mb", "gpu_partition", "memory_demand_mb", "memory_min_mb", "memory_max_mb", "host_ram_free_mb", "host_ram_total_mb",
            "rdp_state", "rdp_resolution", "rdp_status_text", "policies",
        })
        self.assertEqual(set(snapshot["network"]), {
            "gateway_name", "gateway_state", "expected_exit_ip", "expected_country", "actual_exit_ip",
            "actual_country", "colo", "exit_verified", "latency_ms", "last_checked_at", "ports",
        })
        self.assertEqual(set(snapshot["bridge"]), {
            "enabled", "daemon_healthy", "daemon_stale", "heartbeat_age_sec", "heartbeat_at", "guest_claude_installed",
            "guest_claude_logged_in", "default_model", "guest_exit_ip", "last_error", "active_job_id", "active_job_stage",
            "live_job", "queues", "quota", "circuit_breaker", "sessions", "default_effort", "effort_source", "effort_revision",
        })
        job = snapshot["bridge"]["live_job"]
        self.assertTrue(job["active"])
        self.assertEqual(snapshot["bridge"]["active_job_id"], job["job_id"])
        self.assertEqual(set(job), {
            "active", "job_id", "stage", "mode", "project_slug", "model", "resolved_model", "effort", "started_at",
            "updated_at", "finished_at", "elapsed_ms", "session_id", "phase", "turns_seen",
            "stream_frames_seen", "last_stream_at", "thinking_blocks_seen", "active_tool", "active_tool_target",
            "tool_stream_bytes", "partial_chars", "api_retry_count", "cancel_requested", "live_preview_kind",
            "live_preview_text", "workspace_files", "recent_events", "terminal_state", "error",
        })
        self.assertEqual(set(snapshot["config_summary"]), {
            "cpu_presets", "fixed_memory_presets_mb", "gpu_vram_presets_pct", "config_path", "theme", "language", "poll_interval_ms", "memory_presets_mb",
        })

    @staticmethod
    def cursor(snapshot):
        return {key: snapshot[key] for key in ("snapshot_epoch", "snapshot_rev", "revisions")}

    def test_deltas_stamp_atomic_config_batch_and_recover_invalid_cursors(self):
        first = self.success(self.api.get_snapshot())
        cursor = self.cursor(first)
        legacy = self.success(self.api.get_snapshot({}))
        self.assertEqual(self.cursor(legacy), cursor)
        self.assertEqual(set(cursor["revisions"]), set(first) - set(cursor))
        self.assertEqual(self.success(self.api.get_snapshot_delta(cursor)), {**cursor, "full": False, "changed": {}})

        self.success(self.api.save_config({"profile_name": "Example profile", "ui": {"language": "en-US"}}))
        delta = self.success(self.api.get_snapshot_delta(cursor))
        self.assertEqual(set(delta["changed"]), {"profile_name", "config_summary"})
        self.assertEqual(delta["snapshot_rev"], cursor["snapshot_rev"] + 1)
        self.assertEqual(delta["revisions"]["profile_name"], cursor["revisions"]["profile_name"] + 1)
        self.assertEqual(delta["revisions"]["config_summary"], cursor["revisions"]["config_summary"] + 1)

        wrong_section = {**cursor["revisions"], "extra": 0}
        wrong_type = {**cursor["revisions"], "vm": True}
        for invalid in (
            None, {}, {**cursor, "snapshot_epoch": "incompatible"},
            {**cursor, "snapshot_rev": float("inf")}, {**cursor, "snapshot_rev": 1 << 53},
            {**cursor, "snapshot_rev": delta["snapshot_rev"] + 1},
            {**cursor, "snapshot_rev": delta["snapshot_rev"]},
            {**cursor, "revisions": wrong_section}, {**cursor, "revisions": wrong_type},
            {**cursor, "revisions": {**cursor["revisions"], "vm": 1}},
            {**cursor, "revisions": {key: value for key, value in cursor["revisions"].items() if key != "vm"}},
        ):
            with self.subTest(invalid=invalid):
                refill = self.success(self.api.get_snapshot_delta(invalid))
                self.assertEqual(set(refill), {"full", "snapshot"})
                self.assertIs(refill["full"], True)
                self.assertEqual(self.cursor(refill["snapshot"]), self.cursor(delta))

    def test_mock_clock_numbers_tick_and_expiry_publishes_bridge_only(self):
        now = time()
        backend = self.api._backend
        backend._heartbeat = now - 84
        backend._call_history = [now - 20]
        with patch("backend.mock_backend.time", side_effect=(now, now + 2, now + 2, now + 7)):
            first = self.success(self.api.get_snapshot())
            self.assertTrue(first["bridge"]["daemon_healthy"])
            cursor = self.cursor(first)
            self.assertEqual(self.success(self.api.get_snapshot_delta(cursor))["changed"], {})
            tick = self.success(self.api.get_snapshot())
            self.assertEqual(tick["vm"]["uptime_sec"], first["vm"]["uptime_sec"] + 2)
            self.assertEqual(tick["bridge"]["heartbeat_age_sec"], first["bridge"]["heartbeat_age_sec"] + 2)
            guard = tick["bridge"]["quota"]["local_guard"]
            self.assertTrue(guard["cooldown_until"].endswith("Z"))
            self.assertEqual(guard["cooldown_remaining_sec"], 3)
            delta = self.success(self.api.get_snapshot_delta(cursor))
        self.assertEqual(set(delta["changed"]), {"bridge"})
        bridge = delta["changed"]["bridge"]
        self.assertTrue(bridge["daemon_stale"])
        self.assertFalse(bridge["daemon_healthy"])
        self.assertEqual(bridge["heartbeat_age_sec"], 91)
        self.assertEqual(bridge["quota"]["local_guard"]["cooldown_remaining_sec"], 0)
        self.assertEqual(delta["snapshot_rev"], cursor["snapshot_rev"] + 1)

    def test_validate_and_save_partial_config_in_memory(self):
        patch_data = {"profile_name": "Example profile", "ui": {"glass_opacity": 74, "blur_px": 10}}
        before = self.success(self.api.get_config())
        self.assertTrue(self.success(self.api.validate_config(patch_data))["valid"])
        self.assertEqual(self.success(self.api.get_config()), before)
        updated = self.success(self.api.save_config(patch_data))
        self.assertEqual(updated["profile_name"], patch_data["profile_name"])
        self.assertEqual(updated["ui"], {**before["ui"], **patch_data["ui"]})
        self.assertEqual(self.success(self.api.get_snapshot())["profile_name"], patch_data["profile_name"])
        self.assertFalse(self.path.exists())

    def test_power_strict_force_epoch_and_busy_preserve_mock_state(self):
        self.success(self.api.vm_connect())
        self.success(self.api.vm_probe_gpu())
        before = self.success(self.api.get_snapshot())
        for action in ("stop", "restart"):
            for value in (0, 1, None, "true", [], {}):
                self.error(self.api.vm_power({"action": action, "force": value}), "INVALID_PAYLOAD")
            self.error(self.api.vm_power({"action": action, "force": True,
                                          "expected_snapshot_epoch": "stale"}), "PROFILE_CHANGED")
            for extra in ({}, {"force": False}):
                self.error(self.api.vm_power({"action": action, **extra}), "ACTION_BUSY")
        self.error(self.api.vm_power({"action": "start", "force": True}), "INVALID_PAYLOAD")
        after = self.success(self.api.get_snapshot())
        for field in ("rdp_state", "uptime_started_at", "gpu_partition", "state"):
            self.assertEqual(before["vm"][field], after["vm"][field])
        self.success(self.api.vm_power({"action": "start"}))
        restart = self.success(self.api.vm_power({"action": "restart", "force": True,
                                                  "expected_snapshot_epoch": before["snapshot_epoch"]}))
        self.assertEqual(restart["state"], "Running")
        self.assertEqual(self.success(self.api.vm_power({"action": "stop"}))["state"], "Off")

    def test_power_preserves_legacy_backend_signature(self):
        calls = []

        def legacy(action, *, expected_snapshot_epoch=None):
            calls.append((action, expected_snapshot_epoch))
            return {}

        with patch.object(self.api._backend, "vm_power", legacy):
            self.success(self.api.vm_power({"action": "stop"}))
            self.success(self.api.vm_power({"action": "restart", "force": False, "expected_snapshot_epoch": "first"}))
        self.assertEqual(calls, [("stop", None), ("restart", "first")])

    def test_power_connect_disconnect_and_layout(self):
        stopped = self.success(self.api.vm_power({"action": "stop", "force": True}))
        self.assertEqual(stopped["state"], "Off")
        self.assertEqual(stopped["memory_assigned_mb"], 0)
        self.assertEqual(self.success(self.api.vm_connect())["status"], "connected")
        self.assertEqual(self.success(self.api.get_snapshot())["vm"]["state"], "Running")
        layout = {
            "visible": True, "hidden": False, "x": 11, "y": 20, "width": 960, "height": 680,
            "viewport_width": 1100, "viewport_height": 800, "corner_radius": 20,
        }
        result = self.success(self.api.update_rdp_layout(layout))
        self.assertEqual(set(result), {"attached", "connection_state", "status_text", "resolution"})
        self.assertEqual(result["resolution"], "960x680")
        self.assertTrue(self.success(self.api.update_rdp_layout({**layout, "hidden": True}))["attached"])
        self.assertEqual(self.success(self.api.vm_disconnect())["status"], "disconnected")
        self.assertEqual(self.success(self.api.vm_power({"action": "restart"}))["rdp_state"], "disconnected")
        self.assertEqual(self.success(self.api.vm_power({"action": "start"}))["state"], "Running")
        self.assertEqual(self.success(self.api.window_fullscreen({"fullscreen": True})), {"fullscreen": True})
        self.assertEqual(self.success(self.api.window_fullscreen({"fullscreen": False})), {"fullscreen": False})

    def test_memory_preset_confirmation_and_offline_apply(self):
        self.error(self.api.vm_apply_memory_preset({"preset_id": "heavy"}), "CONFIRM_RESTART_REQUIRED")
        vm = self.success(self.api.vm_apply_memory_preset({"preset_id": "heavy", "allow_restart": True}))
        self.assertEqual(vm["memory_assigned_mb"], 8192)
        self.api.vm_power({"action": "stop", "force": True})
        self.assertEqual(self.success(self.api.vm_apply_memory_preset({"preset_id": "light"}))["memory_assigned_mb"], 0)
        self.assertEqual(self.success(self.api.vm_power({"action": "start"}))["memory_max_mb"], 8192)

    def test_clipboard_leaves_other_redirects_locked(self):
        policies = self.success(self.api.vm_toggle_clipboard({"enabled": False}))
        self.assertEqual(policies, {
            "clipboard_enabled": False, "drives_blocked": True,
            "timezone_redirection_blocked": True, "audio_capture_blocked": True,
        })
        self.assertFalse(self.success(self.api.get_config())["vm"]["rdp"]["redirect_clipboard"])
        self.assertTrue(self.success(self.api.vm_toggle_clipboard({"enabled": True}))["clipboard_enabled"])

    def test_network_refresh_and_restart(self):
        self.api.save_config({"network": {"expected_exit_ip": "203.0.113.8", "expected_country": "US"}})
        for operation in (self.api.network_verify, self.api.network_restart_gateway):
            network = self.success(operation())
            self.assertTrue(network["exit_verified"])
            self.assertEqual(network["actual_exit_ip"], "203.0.113.8")
            self.assertTrue(network["last_checked_at"].endswith("Z"))

    def test_service_start_stop_and_inspect_state(self):
        service = self.success(self.api.get_config())["companion_services"][0]
        service["enabled"] = True
        self.api.save_config({"companion_services": [service]})
        for action, running in (("stop", False), ("inspect", False), ("start", True), ("inspect", True)):
            result = self.success(self.api.service_action({"id": service["id"], "action": action}))
            self.assertIs(result["running"], running)
            self.assertIs(result["healthy"], running)

    def test_bridge_resets_restart_and_plan_settings(self):
        bridge = self.success(self.api.get_snapshot())["bridge"]
        self.assertTrue(bridge["circuit_breaker"]["tripped"])
        self.assertFalse(self.success(self.api.bridge_reset_breaker())["circuit_breaker"]["tripped"])
        slug = bridge["sessions"][0]["slug"]
        self.assertEqual(self.success(self.api.bridge_reset_session({"slug": slug}))["sessions"], [])
        self.assertEqual(self.success(self.api.bridge_reset_session({"slug": "*"}))["sessions"], [])
        self.assertTrue(self.success(self.api.bridge_restart_daemon())["daemon_healthy"])
        data = self.success(self.api.bridge_update_plan_settings({
            "plan_label": "Example plan", "has_five_hour_limit": False,
            "has_weekly_limit": True, "has_weekly_opus_limit": True,
        }))
        quota = data["quota"]
        self.assertEqual(quota["plan_label"], "Example plan")
        self.assertEqual(quota["source"], "local_counter")
        self.assertFalse(quota["five_hour"]["enabled"])
        self.assertTrue(quota["weekly"]["opus_enabled"])
        self.assertEqual(set(quota["local_guard"]), {
            "cooldown_min_sec", "cooldown_max_sec", "cooldown_remaining_sec", "cooldown_until",
        })

    def test_effort_only_settings_preserve_quota_plan(self):
        initial = self.success(self.api.get_snapshot())["bridge"]
        for effort in ("auto", "low", "medium", "high", "xhigh", "max"):
            updated = self.success(self.api.bridge_update_plan_settings({"default_effort": effort}))
            self.assertEqual(updated["default_effort"], effort)
            self.assertEqual(updated["effort_source"], "studio")
            self.assertEqual(updated["quota"]["plan_label"], initial["quota"]["plan_label"])
        result = self.api.bridge_update_plan_settings({"default_effort": ""})
        self.assertEqual(result["error"]["code"], "INVALID_PAYLOAD")

    def test_bridge_cancel_job_validates_payload_and_updates_mock(self):
        self.assertIn("bridge_cancel_job", ACTIONS)
        cancel = self.api.bridge_cancel_job
        before = self.success(self.api.get_snapshot())
        job = before["bridge"]["live_job"]
        for bad in ("", "../job", 3, True, [], "job-123", job["job_id"].upper(), job["job_id"] + "\n",
                    "job-２０２６１２１６-020000-a1b2c3d4"):
            with self.subTest(bad=bad):
                self.error(cancel({"job_id": bad}), "INVALID_PAYLOAD")
        self.error(cancel({"force": True}), "INVALID_PAYLOAD")
        self.error(cancel({"job_id": "job-20261216-020000-ffffffff"}), "NO_ACTIVE_JOB")
        self.assertFalse(self.success(self.api.get_snapshot())["bridge"]["live_job"]["cancel_requested"])
        for payload in ({"job_id": job["job_id"]}, {}, {"job_id": None}):
            result = self.success(cancel(payload))
            self.assertEqual(set(result), set(before["bridge"]))
            self.assertTrue(result["live_job"]["cancel_requested"])
        self.assertFalse(job["cancel_requested"])
        backend = self.api._backend
        with patch("backend.mock_backend.time", return_value=backend._heartbeat + 91):
            self.error(cancel({}), "NO_ACTIVE_JOB")
        backend._live_job["active"] = False
        self.error(cancel({}), "NO_ACTIVE_JOB")
        backend._config["bridge"]["enabled"] = False
        self.error(cancel({}), "CONFIG_INVALID")
        self.assertIsNone(self.success(self.api.get_snapshot())["bridge"]["live_job"])

    def test_bridge_refresh_quota_returns_independent_mock_bridge_block(self):
        self.assertIn("bridge_refresh_quota", ACTIONS)
        bridge = self.success(self.api.bridge_refresh_quota())
        quota = bridge["quota"]
        self.assertEqual(quota["source"], "local_counter")
        self.assertIsNone(quota["sampled_at"])
        self.assertIsNone(quota["source_kind"])
        self.assertEqual(quota, self.success(self.api.get_snapshot())["bridge"]["quota"])
        quota["five_hour"]["used_percent"] = 50
        self.assertIsNone(self.success(self.api.bridge_refresh_quota({}))["quota"]["five_hour"]["used_percent"])

    def test_invalid_actions_have_domain_envelopes(self):
        self.error(self.api.vm_power({"action": "invalid"}), "INVALID_PAYLOAD")
        self.error(self.api.vm_toggle_clipboard({"enabled": 1}), "INVALID_PAYLOAD")
        self.error(self.api.window_fullscreen({"fullscreen": "yes"}), "INVALID_PAYLOAD")
        self.error(self.api.update_rdp_layout({"width": float("nan")}), "INVALID_PAYLOAD")
        self.error(self.api.bridge_reset_session({"slug": "../state"}), "INVALID_PAYLOAD")
        self.error(self.api.vm_apply_memory_preset({"preset_id": "absent"}), "NOT_FOUND")
        self.error(self.api.service_action({"id": "absent", "action": "start"}), "NOT_FOUND")

    def test_layout_sequence_is_positive_integer_and_drops_old_layout(self):
        self.assertTrue(self.api.vm_connect()["ok"])
        for seq in (0, -1, True, 1.5, "2", None):
            with self.subTest(seq=seq):
                self.assertEqual(self.api.update_rdp_layout({"seq": seq})["error"]["code"], "INVALID_PAYLOAD")
        current = self.api.update_rdp_layout({"seq": 2, "visible": True, "width": 800, "height": 600})
        stale = self.api.update_rdp_layout({"seq": 1, "visible": True, "width": 1600, "height": 1200})
        self.assertEqual(current["data"]["resolution"], "800x600")
        self.assertEqual(stale["data"], current["data"])

    def test_layout_epoch_accepts_and_forwards_safe_integer_boundaries(self):
        backend = self.api._backend
        with patch.object(backend, "update_rdp_layout", wraps=backend.update_rdp_layout) as update:
            for seq, epoch in enumerate((1, (1 << 53) - 1), start=1):
                with self.subTest(epoch=epoch):
                    self.success(self.api.update_rdp_layout({"seq": seq, "epoch": epoch}))
                    self.assertEqual(update.call_args.args[0]["epoch"], epoch)

    def test_layout_epoch_rejects_invalid_values(self):
        for epoch in (True, False, 0, -1, 1.0, "1", None, 1 << 53):
            with self.subTest(epoch=epoch):
                self.error(self.api.update_rdp_layout({"seq": 1, "epoch": epoch}), "INVALID_PAYLOAD")

    def test_dock_calls_release_backend_lock_for_concurrent_sta_snapshots(self):
        from threading import Thread

        backend = self.api._backend
        observed = []

        def assert_sta_snapshot_unblocked(hook_name):
            results = []
            sta = Thread(target=lambda: results.append(self.api.get_snapshot()), daemon=True)
            sta.start()
            sta.join(1.0)
            self.assertFalse(sta.is_alive(), f"STA snapshot deadlocked on MockBackend._lock during {hook_name}")
            self.assertTrue(results[0]["ok"])
            observed.append(hook_name)

        original_update = backend.dock.update_layout
        original_fullscreen = backend.dock.set_fullscreen
        original_quiesce = backend.dock.quiesce

        with (
            patch.object(backend.dock, "update_layout", side_effect=lambda layout: (
                assert_sta_snapshot_unblocked("update_layout"), original_update(layout),
            )[1]),
            patch.object(backend.dock, "set_fullscreen", side_effect=lambda *args, **kwargs: (
                assert_sta_snapshot_unblocked("set_fullscreen"), original_fullscreen(*args, **kwargs),
            )[1]),
            patch.object(backend.dock, "quiesce", side_effect=lambda: (
                assert_sta_snapshot_unblocked("quiesce"), original_quiesce(),
            )[1]),
        ):
            hidden = self.success(self.api.update_rdp_layout({
                "hidden": True, "visible": False, "require_hidden_ack": True,
            }))
            self.assertTrue(hidden["hidden_ack"])
            self.assertEqual(self.success(self.api.window_fullscreen({"fullscreen": True})), {"fullscreen": True})
            self.assertEqual(
                self.success(self.api.profile_create({"migrate": True, "catalog_revision": 0}))["catalog_revision"], 1,
            )
            epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
            saved = self.success(self.api.save_config({
                "vm": {"rdp": {"port": 13395}}, "expected_snapshot_epoch": epoch,
            }))
            self.assertEqual(saved["vm"]["rdp"]["port"], 13395)
        self.assertEqual(observed, ["update_layout", "set_fullscreen", "quiesce", "quiesce"])

    def test_all_workspace_actions_enforce_expected_snapshot_epoch_when_supplied(self):
        epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
        service_id = self.success(self.api.get_config())["companion_services"][0]["id"]
        calls = (
            (self.api.vm_connect, {}),
            (self.api.vm_disconnect, {}),
            (self.api.vm_power, {"action": "start"}),
            (self.api.vm_apply_compute_preset, {"cpu_count": 8, "allow_restart": True}),
            (self.api.vm_apply_memory_preset, {"preset_id": "balanced", "allow_restart": True}),
            (self.api.vm_toggle_clipboard, {"enabled": True}),
            (self.api.network_restart_gateway, {}),
            (self.api.service_action, {"id": service_id, "action": "inspect"}),
            (self.api.bridge_reset_breaker, {}),
            (self.api.bridge_reset_session, {"slug": "*"}),
            (self.api.bridge_restart_daemon, {}),
            (self.api.bridge_refresh_quota, {}),
            (self.api.bridge_cancel_job, {}),
            (self.api.bridge_update_plan_settings, {"default_effort": "medium"}),
        )
        for method, base_payload in calls:
            with self.subTest(method=method.__name__):
                self.error(method({**base_payload, "expected_snapshot_epoch": "stale-epoch"}), "PROFILE_CHANGED")
                self.error(method({**base_payload, "expected_snapshot_epoch": ""}), "INVALID_PAYLOAD")
                self.error(method({**base_payload, "expected_snapshot_epoch": 123}), "INVALID_PAYLOAD")
        current_epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
        self.assertEqual(current_epoch, epoch)
        for method, base_payload in calls:
            with self.subTest(valid=method.__name__):
                self.success(method({**base_payload, "expected_snapshot_epoch": current_epoch}))
                current_epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]
        self.error(self.api.studio_cancel_audit({"audit_id": "../bad"}), "INVALID_PAYLOAD")
        self.assertEqual(self.success(self.api.studio_cancel_audit({"audit_id": "0123456789abcdef"})), {"cancelled": False})

    def test_ui_set_appearance_contract_and_snapshot_isolation(self):
        self.assertIn("ui_set_appearance", ACTIONS)
        before_config = self.success(self.api.get_config())
        before_snap = self.success(self.api.get_snapshot())
        updated = self.success(self.api.ui_set_appearance({
            "theme": "dark",
            "color_style": "warm",
            "glass_opacity": 60,
            "blur_px": 24,
            "glow_intensity": 50,
            "rim_intensity": 55,
        }))
        self.assertEqual(updated, {
            "theme": "dark",
            "color_style": "warm",
            "glass_opacity": 60,
            "blur_px": 24,
            "glow_intensity": 50,
            "rim_intensity": 55,
        })
        after_snap = self.success(self.api.get_snapshot())
        self.assertEqual(set(after_snap["revisions"]), set(before_snap["revisions"]))
        self.assertEqual(self.success(self.api.get_config()), before_config)
        self.assertFalse(self.path.exists())
        self.assertEqual(after_snap["bridge"]["live_job"], before_snap["bridge"]["live_job"])
        self.error(self.api.ui_set_appearance({"glass_opacity": 10}), "INVALID_PAYLOAD")
        self.assertEqual(self.success(self.api.ui_set_appearance({})), updated)
