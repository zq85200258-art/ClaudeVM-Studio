import os
import unittest
from os import utime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from uuid import uuid4

from backend.adapters.bridge import BridgeAdapter, percent, safe_last_error
from backend.common import ROOT, BackendError, atomic_json, iso_utc, read_json


class BridgeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.config = read_json(ROOT / "config.example.json")["bridge"]
        self.config["root_dir"] = "bridge"
        self.config["plan"]["has_weekly_opus_limit"] = True
        self.adapter = BridgeAdapter(self.config, self.base)
        self.now = int(time())
        self.enterContext(patch("backend.adapters.bridge.time", return_value=self.now))

    def put(self, key, data):
        path = self.base / self.config["root_dir"] / self.config[key]
        atomic_json(path, data)
        return path

    @property
    def refresh_request(self):
        status_path = self.base / self.config["root_dir"] / self.config["status_file"]
        return status_path.parent / "quota_refresh_request.json"

    def refresh_with_poll(self, on_poll=None, *, timeout_sec=2.5):
        delays = []

        def sleep(delay):
            delays.append(delay)
            if on_poll is not None:
                on_poll()

        snapshot = self.adapter.refresh_quota(
            timeout_sec=timeout_sec, monotonic_fn=lambda: sum(delays), sleep_fn=sleep,
        )
        return snapshot, delays

    def test_bound_effort_updates_only_policy_and_fences_stale_writes(self):
        path = self.base / "bridge.config.local.json"
        self.config.update(enabled=True, config_path=path.name, default_effort="low")
        initial = {"policy": {"default_effort": "medium", "budget_1h_max": 18}, "gateway": {"expected_country": ""}}
        atomic_json(path, initial)
        snapshot = self.adapter.snapshot()
        self.assertEqual((snapshot["default_effort"], snapshot["effort_source"]), ("medium", "bridge"))
        self.adapter.update_effort("auto", snapshot["effort_revision"])
        expected = {**initial, "policy": {**initial["policy"], "default_effort": "auto"}}
        self.assertFalse(path.with_name(f".{path.name}.effort.lock").exists())
        self.assertEqual(read_json(path), expected)
        new = self.adapter.snapshot()
        self.assertNotEqual(new["effort_revision"], snapshot["effort_revision"])
        with self.assertRaisesRegex(BackendError, "changed"):
            self.adapter.update_effort("max", snapshot["effort_revision"])

        replace = atomic_json

        def competing_edit(destination, value, **options):
            replace(path, {**expected, "gateway": {"expected_country": "GB"}})
            return replace(destination, value, **options)

        with patch("backend.adapters.bridge.atomic_json", side_effect=competing_edit):
            with self.assertRaisesRegex(BackendError, "changed"):
                self.adapter.update_effort("max", new["effort_revision"])
        self.assertEqual(read_json(path)["policy"]["default_effort"], "auto")
        self.assertEqual(read_json(path)["gateway"]["expected_country"], "GB")

    def test_read_only_or_protected_effort_binding_is_safe(self):
        import stat

        self.config.update(enabled=True, config_path="bridge.config.local.json")
        path = self.base / self.config["config_path"]
        atomic_json(path, {"policy": {"default_effort": "xhigh"}})
        old = self.adapter.snapshot()
        path.chmod(stat.S_IREAD)
        self.addCleanup(lambda: path.chmod(stat.S_IREAD | stat.S_IWRITE))
        readonly = self.adapter.snapshot()
        self.assertEqual(readonly["default_effort"], "xhigh")
        self.assertIsNone(readonly["effort_revision"])
        with self.assertRaisesRegex(BackendError, "read-only"):
            self.adapter.update_effort("max", old["effort_revision"])
        self.assertEqual(read_json(path)["policy"]["default_effort"], "xhigh")

        self.config["config_path"] = "bin/bridge.config.local.json"
        protected = self.base / self.config["config_path"]
        atomic_json(protected, {"policy": {"default_effort": "high"}})
        self.assertEqual(self.adapter.snapshot()["effort_source"], "unavailable")
        with self.assertRaises(BackendError):
            self.adapter.update_effort("max", old["effort_revision"])
        self.assertEqual(read_json(protected)["policy"]["default_effort"], "high")

    def test_refresh_waits_for_matching_ack_and_ignores_ordinary_heartbeat_or_unacked_sampled_at(self):
        self.config["status_file"] = "daemon/status.json"
        req_stamp = iso_utc(self.now)

        # 1. Ordinary heartbeat OR newer sampled_at WITHOUT matching quota_refresh_ack must NOT return "sampled"!
        official = {"sampled_at": self.now + 10, "five_hour": {"used_percent": 12}}
        status = {"updated_at": iso_utc(self.now - 30), "official_usage": official}
        status_path = self.put("status_file", status)
        before = status_path.stat()

        def heartbeat_only():
            self.assertEqual(set(read_json(self.refresh_request)), {"requested_at"})
            status["updated_at"] = iso_utc(self.now)
            atomic_json(status_path, status)
            utime(status_path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))

        with patch("backend.adapters.bridge.iso_utc", return_value=req_stamp):
            snapshot, delays = self.refresh_with_poll(heartbeat_only, timeout_sec=0.4)
        self.assertEqual(len(delays), 3)
        self.assertEqual(snapshot["quota_refresh_state"], "timeout")

        # 2. Matching requested_at with missing/invalid state resolves to "failed", never defaulting to "sampled"!
        def invalid_ack_state():
            req = read_json(self.refresh_request)
            atomic_json(status_path, {
                "updated_at": iso_utc(self.now + 1),
                "quota_refresh_ack": {"requested_at": req["requested_at"], "state": "bogus"},
            })

        with patch("backend.adapters.bridge.iso_utc", return_value=req_stamp):
            snapshot, delays = self.refresh_with_poll(invalid_ack_state)
        self.assertEqual(delays, [0.15])
        self.assertEqual(snapshot["quota_refresh_state"], "failed")

    def test_refresh_waits_for_status_after_daemon_consumes_trigger(self):
        def update():
            if self.refresh_request.exists():
                request = read_json(self.refresh_request)
                self.assertEqual(request["requested_at"], iso_utc(self.now))
                self.refresh_request.unlink()
            else:
                self.put("status_file", {
                    "quota_refresh_ack": {"requested_at": iso_utc(self.now), "state": "sampled"},
                    "official_usage": {"five_hour": {"used_percent": 34}},
                })

        with patch("backend.adapters.bridge.iso_utc", return_value=iso_utc(self.now)):
            snapshot, delays = self.refresh_with_poll(update)
        self.assertEqual(delays, [0.15, 0.15])
        self.assertEqual(snapshot["quota_refresh_state"], "sampled")
        self.assertEqual(snapshot["quota"]["five_hour"]["used_percent"], 34)
        self.assertFalse(self.refresh_request.exists())

    def test_refresh_times_out_with_current_snapshot_when_daemon_is_offline(self):
        self.put("status_file", {"official_usage": {"five_hour": {"used_percent": 9}}})
        snapshot, delays = self.refresh_with_poll(
            lambda: self.refresh_request.unlink(missing_ok=True), timeout_sec=0.4,
        )
        self.assertEqual(len(delays), 3)
        self.assertAlmostEqual(delays[-1], 0.1)
        self.assertAlmostEqual(sum(delays), 0.4)
        self.assertTrue(snapshot["daemon_stale"])
        self.assertEqual(snapshot["quota_refresh_state"], "timeout")
        self.assertEqual({k: v for k, v in snapshot.items() if k != "quota_refresh_state"}, self.adapter.snapshot())
        self.assertEqual(snapshot["quota"]["five_hour"]["used_percent"], 9)
        self.assertFalse(self.refresh_request.exists())
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_refresh_signals_without_polling_at_zero_timeout(self):
        snapshot, delays = self.refresh_with_poll(timeout_sec=0)
        self.assertEqual(delays, [])
        self.assertTrue(self.refresh_request.exists())
        self.assertEqual(snapshot["quota_refresh_state"], "timeout")
        self.assertEqual({k: v for k, v in snapshot.items() if k != "quota_refresh_state"}, self.adapter.snapshot())

    def test_refresh_rejects_disabled_bridge(self):
        self.config["enabled"] = False
        with self.assertRaises(BackendError) as caught:
            self.adapter.refresh_quota(timeout_sec=0)
        self.assertEqual(caught.exception.code, "CONFIG_INVALID")
        self.assertFalse(self.refresh_request.exists())

    def test_refresh_rejects_directory_trigger(self):
        self.refresh_request.mkdir(parents=True)
        with self.assertRaises(BackendError) as caught:
            self.adapter.refresh_quota(timeout_sec=0)
        self.assertEqual(caught.exception.code, "CONFIG_INVALID")
        self.assertTrue(self.refresh_request.is_dir())

    def test_refresh_rejects_symlinked_trigger(self):
        request_path = self.refresh_request
        with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda path: path == request_path):
            with self.assertRaises(BackendError) as caught:
                self.adapter.refresh_quota(timeout_sec=0)
        self.assertEqual(caught.exception.code, "CONFIG_INVALID")
        self.assertEqual(caught.exception.code, "CONFIG_INVALID")
        self.assertFalse(request_path.exists())

    def test_call_history_windows_with_iso_and_epoch_timestamps(self):
        self.put("call_history_file", {"calls": [
            {"timestamp": iso_utc(self.now - 60)},
            self.now - 3600,
            {"called_at": self.now - 5 * 3600},
            {"ts": iso_utc(self.now - 6 * 3600)},
            self.now - 7 * 86400,
            self.now - 8 * 86400,
            self.now + 20,
            {"timestamp": "invalid"},
        ]})
        self.put("status_file", {"heartbeat_at": self.now - 5, "quota": {
            "source": "local_counter", "five_hour": {"used_percent": 70},
            "weekly": {"used_percent": 30, "opus_used_percent": 20},
        }})
        bridge = self.adapter.snapshot()
        quota = bridge["quota"]
        self.assertTrue(bridge["daemon_healthy"])
        self.assertEqual(quota["five_hour"]["calls_count"], 3)
        self.assertEqual(quota["weekly"]["calls_count"], 5)
        self.assertEqual(quota["source"], "local_counter")
        self.assertIsNone(quota["five_hour"]["used_percent"])
        self.assertIsNone(quota["weekly"]["used_percent"])
        self.assertIsNone(quota["weekly"]["opus_used_percent"])
        self.assertIsNone(quota["five_hour"]["resets_at"])

    def test_official_quota_and_local_cooldown_are_distinct(self):
        reset = self.now + 3600
        self.put("status_file", {
            "official_usage": {
                "five_hour": {"utilization": 34.5, "resets_at": reset},
                "seven_day": {"utilization": 16, "resets_at": iso_utc(reset)},
                "seven_day_opus": {"utilization": 12},
            },
            "local_guard": {"cooldown_until": self.now + 15, "cooldown_min_sec": 10, "cooldown_max_sec": 30},
        })
        quota = self.adapter.snapshot()["quota"]
        self.assertEqual(quota["source"], "official_sync")
        self.assertEqual(quota["five_hour"]["used_percent"], 34.5)
        self.assertEqual(quota["five_hour"]["resets_at"], iso_utc(reset))
        self.assertEqual(quota["weekly"]["used_percent"], 16)
        self.assertEqual(quota["weekly"]["opus_used_percent"], 12)
        self.assertEqual(quota["local_guard"]["cooldown_remaining_sec"], 15)
        self.config["plan"]["has_five_hour_limit"] = False
        self.assertIsNone(self.adapter.snapshot()["quota"]["five_hour"]["used_percent"])

    def test_official_quota_zero_percent_and_sampled_at_expiry(self):
        self.put("status_file", {
            "heartbeat_at": self.now - 3,
            "official_usage": {
                "sampled_at": iso_utc(self.now - 120),
                "five_hour": {"used_percent": 0, "resets_at": None},
                "seven_day": {"used_percent": 2, "resets_at": None},
                "seven_day_opus": {"used_percent": 1},
            },
        })
        fresh = self.adapter.snapshot()["quota"]
        self.assertEqual(fresh["source"], "official_sync")
        self.assertEqual(fresh["five_hour"]["used_percent"], 0)
        self.assertEqual(fresh["weekly"]["used_percent"], 2)
        self.assertEqual(fresh["weekly"]["opus_used_percent"], 1)
        self.assertEqual(fresh["sampled_at"], iso_utc(self.now - 120))

        self.put("status_file", {
            "heartbeat_at": self.now - 3,
            "official_usage": {
                "sampled_at": iso_utc(self.now - 6 * 3600),
                "five_hour": {"used_percent": 40, "resets_at": None},
                "seven_day": {"used_percent": 12, "resets_at": None},
            },
        })
        partial = self.adapter.snapshot()["quota"]
        self.assertEqual(partial["source"], "official_sync")
        self.assertIsNone(partial["five_hour"]["used_percent"])
        self.assertEqual(partial["weekly"]["used_percent"], 12)

        self.put("status_file", {
            "heartbeat_at": self.now - 3,
            "official_usage": {
                "sampled_at": iso_utc(self.now - 8 * 86400),
                "five_hour": {"used_percent": 40},
                "seven_day": {"used_percent": 12},
            },
        })
        expired = self.adapter.snapshot()["quota"]
        self.assertEqual(expired["source"], "local_counter")
        self.assertIsNone(expired["weekly"]["used_percent"])
        self.assertIsNone(expired["sampled_at"])

    def test_percentage_aliases_preserve_zero_and_precedence(self):
        for week_key in ("weekly", "seven_day"):
            with self.subTest(week_key=week_key):
                official = {
                    "five_hour": {"used_percentage": 0, "utilization": 99},
                    week_key: {"used_percentage": 0.0, "utilization": 99},
                    "seven_day_opus": {"used_percentage": 0, "utilization": 99},
                }
                self.put("status_file", {"official_usage": official})
                quota = self.adapter.snapshot()["quota"]
                self.assertEqual(quota["source"], "official_sync")
                self.assertEqual(quota["five_hour"]["used_percent"], 0)
                self.assertEqual(quota["weekly"]["used_percent"], 0.0)
                self.assertEqual(quota["weekly"]["opus_used_percent"], 0)

                official["five_hour"]["used_percent"] = 12
                official["seven_day_opus"]["opus_used_percent"] = 13
                self.put("status_file", {"official_usage": official})
                quota = self.adapter.snapshot()["quota"]
                self.assertEqual(quota["five_hour"]["used_percent"], 12)
                self.assertEqual(quota["weekly"]["opus_used_percent"], 13)

                official[week_key]["opus_used_percent"] = 0
                self.put("status_file", {"official_usage": official})
                self.assertEqual(self.adapter.snapshot()["quota"]["weekly"]["opus_used_percent"], 0)

    def test_percent_rejects_invalid_values(self):
        for value in (True, False, float("nan"), float("inf"), -float("inf"), -1, 101, "25", None, 10**400):
            with self.subTest(value=value):
                self.assertIsNone(percent(value))
        for value in (0, 0.0, 33.5, 100):
            with self.subTest(value=value):
                self.assertIs(percent(value), value)

    def test_rollover_clears_expired_windows_and_preserves_independent_opus(self):
        past = self.now - 1
        future = self.now + 3600
        for opus_reset, opus_percent in ((None, None), ("invalid", None), (past, None), (future, 12)):
            with self.subTest(opus_reset=opus_reset):
                opus = {"used_percent": 12}
                if opus_reset is not None:
                    opus["resets_at"] = opus_reset
                self.put("status_file", {"official_usage": {
                    "five_hour": {"used_percent": 20, "resets_at": past},
                    "weekly": {"used_percent": 18, "resets_at": iso_utc(past)},
                    "seven_day_opus": opus,
                }})
                quota = self.adapter.snapshot()["quota"]
                self.assertIsNone(quota["five_hour"]["used_percent"])
                self.assertIsNone(quota["five_hour"]["resets_at"])
                self.assertIsNone(quota["weekly"]["used_percent"])
                self.assertIsNone(quota["weekly"]["resets_at"])
                self.assertEqual(quota["weekly"]["opus_used_percent"], opus_percent)
                self.assertEqual(quota["source"], "local_counter" if opus_percent is None else "official_sync")

        self.put("status_file", {"official_usage": {
            "five_hour": {"used_percent": 20, "resets_at": future},
            "weekly": {"used_percent": 18, "resets_at": iso_utc(future)},
            "seven_day_opus": {"used_percent": 12, "resets_at": past},
        }})
        quota = self.adapter.snapshot()["quota"]
        self.assertEqual(quota["five_hour"]["used_percent"], 20)
        self.assertEqual(quota["five_hour"]["resets_at"], iso_utc(future))
        self.assertEqual(quota["weekly"]["used_percent"], 18)
        self.assertEqual(quota["weekly"]["resets_at"], iso_utc(future))
        self.assertIsNone(quota["weekly"]["opus_used_percent"])

    def test_per_window_sample_age_and_newest_active_timestamp(self):
        official = {
            "sampled_at": self.now - 8 * 86400,
            "five_hour": {"used_percent": 20, "sampled_at": self.now - 6 * 3600},
            "weekly": {"used_percent": 18, "sampled_at": self.now - 60},
            "seven_day_opus": {"used_percent": 12, "sampled_at": iso_utc(self.now - 10)},
        }
        self.put("status_file", {"official_usage": official})
        quota = self.adapter.snapshot()["quota"]
        self.assertIsNone(quota["five_hour"]["used_percent"])
        self.assertEqual(quota["weekly"]["used_percent"], 18)
        self.assertEqual(quota["weekly"]["opus_used_percent"], 12)
        self.assertEqual(quota["sampled_at"], iso_utc(self.now - 10))

        official["weekly"].pop("sampled_at")
        official["seven_day_opus"]["sampled_at"] = self.now - 9 * 86400
        self.put("status_file", {"official_usage": official})
        quota = self.adapter.snapshot()["quota"]
        self.assertIsNone(quota["weekly"]["used_percent"])
        self.assertIsNone(quota["weekly"]["opus_used_percent"])
        self.assertIsNone(quota["sampled_at"])

        official["sampled_at"] = self.now - 120
        official["five_hour"]["sampled_at"] = "invalid"
        official["seven_day_opus"].update(sampled_at=self.now - 2, resets_at=self.now - 1)
        self.put("status_file", {"official_usage": official})
        quota = self.adapter.snapshot()["quota"]
        self.assertEqual(quota["five_hour"]["used_percent"], 20)
        self.assertEqual(quota["weekly"]["used_percent"], 18)
        self.assertIsNone(quota["weekly"]["opus_used_percent"])
        self.assertEqual(quota["sampled_at"], iso_utc(self.now - 120))

    def test_source_kind_only_returns_allowlisted_official_values(self):
        official = {"five_hour": {"used_percent": 0}, "sampled_at": self.now - 60}
        allowed = (
            "claude_desktop_history", "claude_code_stream", "claude_code_statusline",
            "claude_local_cache", "oauth_api", "mixed",
        )
        for raw_kind in (*allowed, "unexpected source", ["mixed"]):
            expected = raw_kind if raw_kind in allowed else None
            with self.subTest(raw_kind=raw_kind):
                self.put("status_file", {"quota": {**official, "source": "official_sync", "source_kind": raw_kind}})
                quota = self.adapter.snapshot()["quota"]
                self.assertEqual(quota["source"], "official_sync")
                self.assertEqual(quota["source_kind"], expected)

        self.put("status_file", {"official_usage": {"source_kind": "mixed", "sampled_at": self.now}})
        quota = self.adapter.snapshot()["quota"]
        self.assertEqual(quota["source"], "local_counter")
        self.assertIsNone(quota["source_kind"])
        self.assertIsNone(quota["sampled_at"])

    def test_call_history_prefers_collection_and_limits_future_clock_skew(self):
        path = self.put("call_history_file", {
            "ts": self.now,
            "history_coverage_since_utc": iso_utc(self.now - 86400),
            "updated_at": iso_utc(self.now),
            "calls": [
                {"ts": self.now - 604800}, {"ts": self.now - 604801},
                {"ts": self.now - 18000}, {"ts": self.now + 5}, {"ts": self.now + 6},
                {"ts": "invalid", "extra": iso_utc(self.now)},
            ],
        })
        quota = self.adapter.snapshot()["quota"]
        self.assertEqual(quota["five_hour"]["calls_count"], 2)
        self.assertEqual(quota["weekly"]["calls_count"], 3)
        self.assertEqual(quota["local_guard"]["cooldown_remaining_sec"], self.config["plan"]["cooldown_sec"])
        atomic_json(path, {"history_coverage_since_utc": iso_utc(self.now), "updated_at": self.now,
                           "metadata": {"timestamp": self.now}})
        self.assertEqual(self.adapter.snapshot()["quota"]["weekly"]["calls_count"], 0)

    @unittest.skipUnless(os.name == "nt", "Requires Windows file sharing")
    def test_real_sharing_retries_write_and_keeps_only_last_good_input_on_read(self):
        import _winapi

        heartbeat = iso_utc(self.now - 85)
        status = self.put("status_file", {"heartbeat_at": heartbeat, "queues": {"queued": 2}})
        self.put("call_history_file", {"calls": [{"ts": self.now - 30}]})
        self.assertTrue(self.adapter.snapshot()["daemon_healthy"])
        with status.open("rb") as reader:
            with patch("backend.common.sleep", side_effect=lambda _: reader.close()) as delay:
                atomic_json(status, {"heartbeat_at": heartbeat, "queues": {"queued": 3}})
            delay.assert_called_once_with(0.02)
        self.assertEqual(self.adapter.snapshot()["queues"]["queued"], 3)

        handle = _winapi.CreateFile(str(status), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            self.put("call_history_file", {"calls": [{"ts": self.now + 1}, {"ts": self.now + 2}]})
            with patch("backend.common.sleep") as delay, patch("backend.adapters.bridge.time", return_value=self.now + 6):
                snapshot = self.adapter.snapshot()
            self.assertEqual([call.args[0] for call in delay.call_args_list], [0.02, 0.03, 0.04, 0.05])
            self.assertTrue(snapshot["daemon_stale"])
            self.assertEqual(snapshot["heartbeat_age_sec"], 91)
            self.assertEqual(snapshot["queues"]["queued"], 3)
            self.assertEqual(snapshot["quota"]["five_hour"]["calls_count"], 2)
        finally:
            _winapi.CloseHandle(handle)

    def test_transient_sharing_violation_reuses_last_sample_only_for_same_binding(self):
        status = self.put("status_file", {"official_usage": {"five_hour": {"used_percent": 27}}})
        before = self.adapter.snapshot()
        sharing = PermissionError("fixture sharing violation")
        sharing.winerror = 32

        def read(path):
            if path == status:
                raise sharing
            return read_json(path)

        with patch("backend.adapters.bridge.read_json", side_effect=read):
            self.assertEqual(self.adapter.snapshot(), before)
            independent = BridgeAdapter(self.config, self.base)
            self.assertIsNone(independent.snapshot()["quota"]["five_hour"]["used_percent"])
        status.write_bytes(b"{")
        self.assertIsNone(self.adapter.snapshot()["quota"]["five_hour"]["used_percent"])
        with patch("backend.adapters.bridge.read_json", side_effect=read):
            self.assertIsNone(self.adapter.snapshot()["quota"]["five_hour"]["used_percent"])

    def test_corrupt_and_missing_state_is_safe(self):
        path = self.put("call_history_file", [])
        path.write_bytes(b"{")
        self.put("sessions_file", [None, {"slug": "../invalid", "session_id": "demo"}])
        self.put("status_file", {"last_error": uuid4().hex, "queues": {"queued": -10}})
        snapshot = self.adapter.snapshot()
        self.assertTrue(snapshot["daemon_stale"])
        self.assertEqual(snapshot["sessions"], [])
        self.assertEqual(snapshot["queues"]["queued"], 0)
        self.assertEqual(snapshot["quota"]["weekly"]["calls_count"], 0)
        self.assertEqual(snapshot["last_error"], "The bridge reported an error.")

    def test_dict_history_and_wrapped_sessions(self):
        self.put("call_history_file", {"first": self.now - 600, "second": {"timestamp": self.now - 200}})
        path = self.put("sessions_file", {
            "version": 1, "sessions": {"one": "demo-one", "two": {"session_id": "demo-two", "updated_at": self.now}},
        })
        snapshot = self.adapter.snapshot()
        self.assertEqual(snapshot["quota"]["five_hour"]["calls_count"], 2)
        self.assertEqual([s["slug"] for s in snapshot["sessions"]], ["one", "two"])
        self.adapter.reset_session("one")
        self.assertEqual(set(read_json(path)["sessions"]), {"two"})
        self.adapter.reset_session("*")
        self.assertEqual(read_json(path), {"version": 1, "sessions": {}})

    def test_breaker_reset_and_list_session_reset(self):
        breaker_file = self.put("circuit_breaker_file", {"tripped": True, "until": self.now + 10})
        self.assertTrue(self.adapter.snapshot()["circuit_breaker"]["tripped"])
        self.adapter.reset_breaker()
        self.assertEqual(read_json(breaker_file), {"tripped": False, "reason": "", "until": None})
        sessions_file = self.put("sessions_file", [{"slug": "one", "session_id": "demo-one"}])
        self.adapter.reset_session("one")
        self.assertEqual(read_json(sessions_file), [])
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_flat_sessions_require_uuid_and_all_shapes_skip_secret_keys(self):
        session_id = "00000000-0000-4000-8000-000000000001"
        self.put("sessions_file", {
            "ordinary": "fixture-marker", "default": session_id,
            "API_Key": session_id, "auth-token": {"id": session_id},
        })
        self.assertEqual(self.adapter.snapshot()["sessions"], [
            {"slug": "default", "session_id": session_id, "updated_at": ""},
        ])
        self.put("sessions_file", {"sessions": {"one": "demo-one", "access-token": "fixture-marker"}})
        self.assertEqual([row["session_id"] for row in self.adapter.snapshot()["sessions"]], ["demo-one"])

    def test_all_bridge_operations_reject_unsafe_paths_and_reparse_chains(self):
        operations = (
            ("status_file", lambda: self.adapter.refresh_quota(timeout_sec=0)),
            ("circuit_breaker_file", self.adapter.reset_breaker),
            ("sessions_file", lambda: self.adapter.reset_session("*")),
        )
        for field, operation in operations:
            previous = self.config[field]
            for unsafe in ("../outside.json", r"..\outside.json", str(self.base / "outside.json"), r"\\.\NUL"):
                with self.subTest(field=field, unsafe=unsafe), patch.dict(self.config, {field: unsafe}):
                    with self.assertRaises(BackendError) as raised:
                        operation()
                    self.assertEqual(raised.exception.code, "CONFIG_INVALID")
            root = self.base / self.config["root_dir"]
            for point in (root, (root / previous).parent, root / previous):
                with (
                    self.subTest(field=field, component=point.name),
                    patch.object(Path, "is_junction", autospec=True, side_effect=lambda path: path == point),
                ):
                    with self.assertRaises(BackendError) as raised:
                        operation()
                    self.assertEqual(raised.exception.code, "CONFIG_INVALID")
        self.assertFalse((self.base / "outside.json").exists())

    def test_studio_actions_preserve_mcp_owned_history_and_lock(self):
        for name in ("call_history.json", "client.lock"):
            path = self.adapter.root / "state" / name
            atomic_json(path, {"fixture": True})
            for field, action in (("circuit_breaker_file", self.adapter.reset_breaker),
                                  ("sessions_file", lambda: self.adapter.reset_session("*"))):
                self.config[field] = f"state/{name}"
                with self.subTest(field=field, name=name), self.assertRaises(BackendError):
                    action()
                self.assertEqual(read_json(path), {"fixture": True})

    def test_bridge_cannot_write_project_code_or_config(self):
        targets = ("backend/state.json", "native/state.json", "config.example.json", "config.local.json")
        with patch("backend.adapters.bridge.ROOT", self.base), patch("backend.adapters.bridge.atomic_json") as write:
            for field in ("status_file", "circuit_breaker_file", "sessions_file"):
                for target in targets:
                    with self.subTest(field=field, target=target):
                        adapter = BridgeAdapter({**self.config, "root_dir": str(self.base), field: target}, self.base)
                        operations = {
                            "status_file": lambda: adapter.refresh_quota(timeout_sec=0),
                            "circuit_breaker_file": adapter.reset_breaker,
                            "sessions_file": lambda: adapter.reset_session("*"),
                        }
                        with self.assertRaises(BackendError) as raised:
                            operations[field]()
                        self.assertEqual(raised.exception.code, "CONFIG_INVALID")
            write.assert_not_called()

    def test_safe_last_error_allowlists_known_diagnostics_and_redacts_unknown(self):
        cases = (
            (None, ""),
            ("", ""),
            ("Guest health probe failed: Invoke-Command exceeded its deadline of 15s.", "Guest health probe timed out."),
            ("Guest health probe failed: transport unavailable.", "Guest health probe failed."),
            ("Guest route does not have current matching proof.", "Guest egress route verification failed."),
            ("Configured gateway route is unavailable.", "Guest egress route verification failed."),
            ("Bridge blocked because gateway is manually paused.", "Gateway is manually paused."),
            ("Credential load failed: access denied on C:\\demo\\secret.xml", "VMBus credential load failed."),
            ("Airlock rejected prompt containing restricted token.", "Last job was rejected by the security airlock."),
            ("Runner could not complete or validate the guest job.", "Last queued job failed."),
            ("Queued job processing failed: exit 1", "Last queued job failed."),
            ("Job timed out after 300 seconds.", "Last queued job timed out."),
            (f"C:\\secret\\{uuid4().hex}", "The bridge reported an error."),
            ({"unexpected": "object"}, "The bridge reported an error."),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(safe_last_error(raw), expected)
                self.put("status_file", {"heartbeat_at": self.now - 2, "last_error": raw})
                self.assertEqual(self.adapter.snapshot()["last_error"], expected)

    def test_daemon_stopped_state_marks_daemon_unhealthy_with_fresh_heartbeat(self):
        for stopped_state in ("stopped", "offline", "error"):
            with self.subTest(daemon=stopped_state):
                self.put("status_file", {"daemon": stopped_state, "heartbeat_at": self.now - 2})
                snapshot = self.adapter.snapshot()
                self.assertFalse(snapshot["daemon_healthy"])
                self.assertFalse(snapshot["daemon_stale"])
        self.put("status_file", {"daemon": "running", "heartbeat_at": self.now - 2})
        running = self.adapter.snapshot()
        self.assertTrue(running["daemon_healthy"])
        self.assertFalse(running["daemon_stale"])

    def test_bound_bridge_policy_populates_local_guard_cooldown_bounds(self):
        unbound = self.adapter.snapshot()["quota"]["local_guard"]
        default_cd = self.config["plan"]["cooldown_sec"]
        self.assertEqual(
            (unbound["cooldown_min_sec"], unbound["cooldown_max_sec"]),
            (default_cd, default_cd),
        )

        path = self.base / "bridge.config.local.json"
        self.config.update(enabled=True, config_path=path.name)
        atomic_json(path, {"policy": {"cooldown_min_sec": 0, "cooldown_max_sec": 35}})
        bound = self.adapter.snapshot()["quota"]["local_guard"]
        self.assertEqual((bound["cooldown_min_sec"], bound["cooldown_max_sec"]), (0, 35))

        self.put("status_file", {"local_guard": {"cooldown_min_sec": 5, "cooldown_max_sec": 20}})
        explicit = self.adapter.snapshot()["quota"]["local_guard"]
        self.assertEqual((explicit["cooldown_min_sec"], explicit["cooldown_max_sec"]), (5, 20))

    def test_heartbeat_stale_at_90s_and_active_job_fields_and_blocked_until_fallback(self):
        self.put("status_file", {
            "heartbeat_at": self.now - 75,
            "active_job_id": "job-123",
            "active_job_stage": "running",
        })
        self.put("circuit_breaker_file", {"tripped": True, "blocked_until": self.now + 120})
        snap = self.adapter.snapshot()
        self.assertFalse(snap["daemon_stale"])
        self.assertTrue(snap["daemon_healthy"])
        self.assertEqual(snap["active_job_id"], "job-123")
        self.assertEqual(snap["active_job_stage"], "running")
        self.assertTrue(snap["circuit_breaker"]["tripped"])
        self.assertEqual(snap["circuit_breaker"]["until"], iso_utc(self.now + 120))

        self.put("status_file", {"heartbeat_at": self.now - 91, "active_job_id": 123, "active_job_stage": ""})
        stale = self.adapter.snapshot()
        self.assertTrue(stale["daemon_stale"])
        self.assertIsNone(stale["active_job_id"])
        self.assertIsNone(stale["active_job_stage"])

    def test_project_slug_named_sessions_is_not_swallowed_as_wrapper_and_reset_uses_transition_lock(self):
        sid_sessions = "00000000-0000-4000-8000-000000000011"
        sid_other = "00000000-0000-4000-8000-000000000022"
        path = self.put("sessions_file", {
            "sessions": {"session_id": sid_sessions, "updated_at": iso_utc(self.now)},
            "other": {"session_id": sid_other, "updated_at": iso_utc(self.now)},
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"sessions": sid_sessions, "other": sid_other})

        lock_path = path.parent / "client.transition.lock"
        self.adapter.reset_session("sessions")
        self.assertTrue(lock_path.is_file())
        self.assertEqual(set(read_json(path)), {"other"})

        # B09: In a schema_version wrapper containing BOTH project "id" (a dict!) and project "sessions",
        # checking UUID value rather than `"id" in raw["sessions"]` keeps raw as a wrapper and returns both rows!
        sid_id = "00000000-0000-4000-8000-000000000033"
        path = self.put("sessions_file", {
            "schema_version": 1,
            "sessions": {
                "id": {"session_id": sid_id, "updated_at": iso_utc(self.now)},
                "sessions": {"session_id": sid_sessions, "updated_at": iso_utc(self.now)},
            },
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"id": sid_id, "sessions": sid_sessions})

        # Even without schema_version, a wrapper holding project "id": {"session_id": uuid} or bare UUID is NOT mistaken for flat!
        path = self.put("sessions_file", {
            "sessions": {"id": sid_id},
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"id": sid_id})
        self.adapter.reset_session("id")
        self.assertEqual(read_json(path), {"schema_version": 1, "sessions": {}})

        # Flat map containing project slugs literally named "schema_version" (a dict!) and "sessions" (a dict!):
        sid_schema = "00000000-0000-4000-8000-000000000044"
        path = self.put("sessions_file", {
            "schema_version": {"session_id": sid_schema, "updated_at": iso_utc(self.now)},
            "sessions": {"session_id": sid_sessions, "updated_at": iso_utc(self.now)},
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"schema_version": sid_schema, "sessions": sid_sessions})

        # Single flat project literally named "sessions" with no siblings:
        path = self.put("sessions_file", {
            "sessions": {"session_id": sid_sessions, "updated_at": iso_utc(self.now)},
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"sessions": sid_sessions})

        # Flat map containing project slug literally named "version" (a dict, NOT int!) alongside "sessions":
        sid_ver = "00000000-0000-4000-8000-000000000055"
        path = self.put("sessions_file", {
            "version": {"session_id": sid_ver, "updated_at": iso_utc(self.now)},
            "sessions": {"session_id": sid_sessions, "updated_at": iso_utc(self.now)},
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"version": sid_ver, "sessions": sid_sessions})

        # Deleting a sibling from flat {"sessions": {"session_id": uuid1, "id": uuid1}, "other": {"session_id": uuid2}, "updated_at": ...}
        # upgrades to canonical {"schema_version": 1, "sessions": ...} while dropping non-session "updated_at"!
        path = self.put("sessions_file", {
            "sessions": {"session_id": f"  {sid_sessions}  ", "id": sid_sessions, "updated_at": iso_utc(self.now)},
            "other": {"session_id": sid_other, "updated_at": iso_utc(self.now)},
            "updated_at": iso_utc(self.now),
        })
        self.adapter.reset_session("other")
        saved = read_json(path)
        self.assertEqual(saved["schema_version"], 1)
        self.assertNotIn("updated_at", saved["sessions"])
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"sessions": sid_sessions})
        self.adapter.reset_session("sessions")
        self.assertEqual(read_json(path), {"schema_version": 1, "sessions": {}})

        # Whitespace-padded UUID session_ids match mcp_server.py: snapshot() strips session_id and
        # reset_session("other") preserves "padded" untouched!
        sid_padded = "00000000-0000-4000-8000-000000000088"
        path = self.put("sessions_file", {
            "padded": {"session_id": f"  {sid_padded}  ", "updated_at": iso_utc(self.now)},
            "other": {"session_id": sid_other, "updated_at": iso_utc(self.now)},
        })
        rows = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows, {"padded": sid_padded, "other": sid_other})
        self.adapter.reset_session("other")
        disk_padded = read_json(path)
        self.assertIn("padded", disk_padded)
        self.assertNotIn("other", disk_padded)
        rows_after = {row["slug"]: row["session_id"] for row in self.adapter.snapshot()["sessions"]}
        self.assertEqual(rows_after, {"padded": sid_padded})

        # Valid sibling project slugs like "tokenizer" or "cookie-parser" MUST remain intact on disk
        # when resetting another project in a flat map (and during wrapper upgrade)!
        sid_tok = "00000000-0000-4000-8000-000000000066"
        sid_cookie = "00000000-0000-4000-8000-000000000077"
        path = self.put("sessions_file", {
            "tokenizer": {"session_id": sid_tok, "updated_at": iso_utc(self.now)},
            "cookie-parser": {"session_id": sid_cookie, "updated_at": iso_utc(self.now)},
            "other": {"session_id": sid_other, "updated_at": iso_utc(self.now)},
        })
        self.adapter.reset_session("other")
        disk_after = read_json(path)
        self.assertEqual(set(disk_after), {"tokenizer", "cookie-parser"})
        self.assertEqual(disk_after["tokenizer"]["session_id"], sid_tok)
        self.assertEqual(disk_after["cookie-parser"]["session_id"], sid_cookie)

    def test_hold_restart_guard_maps_lock_contention_and_permission_error_to_action_busy(self):
        self.put("status_file", {"heartbeat_at": self.now - 200, "queues": {"queued": 0, "running": 0, "completed": 0}})
        state_dir = (self.base / self.config["root_dir"] / self.config["status_file"]).parent

        # 1. Lock contention inside `with lock_cm:` (__enter__ raising BackendError("CONFIG_CONFLICT")) -> ACTION_BUSY
        with self.adapter._lock_state_transition(state_dir):
            with patch("backend.adapters.bridge.monotonic", side_effect=(0.0, 3.0)):
                with self.assertRaises(BackendError) as busy_lock:
                    with self.adapter.hold_restart_guard():
                        pass
        self.assertEqual(busy_lock.exception.code, "ACTION_BUSY")

        # 2. PermissionError during lock entry -> ACTION_BUSY (never INTERNAL_ERROR)
        from contextlib import contextmanager

        @contextmanager
        def denied_lock(_dir):
            raise PermissionError("lock file access denied")
            yield

        with patch.object(self.adapter, "_lock_state_transition", side_effect=denied_lock):
            with self.assertRaises(BackendError) as busy_perm:
                with self.adapter.hold_restart_guard():
                    pass
        self.assertEqual(busy_perm.exception.code, "ACTION_BUSY")

        # 2b. PermissionError from Path.lstat on state_dir inside _state_path("status_file") -> ACTION_BUSY (never CONFIG_INVALID)
        orig_lstat = Path.lstat
        with patch.object(
            Path, "lstat", autospec=True,
            side_effect=lambda p: (_ for _ in ()).throw(PermissionError("Access denied")) if p == state_dir else orig_lstat(p),
        ):
            with self.assertRaises(BackendError) as busy_lstat:
                with self.adapter.hold_restart_guard():
                    pass
        self.assertEqual(busy_lstat.exception.code, "ACTION_BUSY")

        # 2c. Disabled bridge still raises CONFIG_INVALID before entering try
        with patch.dict(self.config, {"enabled": False}):
            with self.assertRaises(BackendError) as disabled_err:
                with self.adapter.hold_restart_guard():
                    pass
        self.assertEqual(disabled_err.exception.code, "CONFIG_INVALID")

        # 3. Exception raised by caller body inside `yield` (e.g. restart_task COMMAND_FAILED) is NOT swallowed as ACTION_BUSY!
        with self.assertRaises(BackendError) as cmd_err:
            with self.adapter.hold_restart_guard() as recheck:
                recheck()
                raise BackendError("COMMAND_FAILED", "Task scheduler failure")
        self.assertEqual(cmd_err.exception.code, "COMMAND_FAILED")

    def test_per_window_sampled_at_and_quota_refresh_ack_matching(self):
        five_ts = self.now - 900
        week_ts = self.now - 30
        self.put("status_file", {
            "official_usage": {
                "sampled_at": week_ts,
                "five_hour": {"used_percent": 42, "sampled_at": five_ts},
                "weekly": {"used_percent": 15, "sampled_at": week_ts},
            },
        })
        quota = self.adapter.snapshot()["quota"]
        self.assertEqual(quota["five_hour"]["sampled_at"], iso_utc(five_ts))
        self.assertEqual(quota["weekly"]["sampled_at"], iso_utc(week_ts))

        for ack_state in ("sampled", "deferred", "failed"):
            with self.subTest(ack_state=ack_state):
                req_time = iso_utc(self.now)

                def write_ack():
                    req = read_json(self.refresh_request)
                    self.put("status_file", {
                        "updated_at": iso_utc(self.now),
                        "quota_refresh_ack": {"requested_at": req["requested_at"], "state": ack_state},
                    })

                with patch("backend.adapters.bridge.iso_utc", return_value=req_time):
                    result, _ = self.refresh_with_poll(write_ack)
                self.assertEqual(result["quota_refresh_state"], ack_state)
