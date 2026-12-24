"""Queue lifecycle tests. No VM, scheduled task or network access required."""

import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from uuid import uuid4


def load_server():
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("mcp_server", root / "mcp_server.py")
    module = importlib.util.module_from_spec(spec)
    # The standalone host scratch tree omits gate.py. Keep this test double
    # scoped to the private module import, never to production submissions.
    dependencies = {}
    if not (root / "gate.py").exists():
        dependencies["gate"] = types.SimpleNamespace(
            MAX_PAYLOAD_BYTES=4 * 1024 * 1024,
            UUID_RE=re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"),
            PROJECT_SLUG_RE=re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}"),
            is_reparse_or_symlink=lambda path: path.is_symlink(),
            has_reparse_in_hierarchy=lambda path: any(p.is_symlink() for p in (path, *path.parents)),
            scan_payload=lambda **kwargs: [],
            normalize_relative_path=lambda path: (path, None),
        )
    with patch.dict(sys.modules, dependencies), patch.object(sys, "path", [str(root), *sys.path]):
        spec.loader.exec_module(module)
    return module


bridge = load_server()
SESSION = "12acde78-a02b-4e34-8bed-e8a5f1b64aba"
GOOD = "12345678-aaaa-4321-8bed-e8a5f1b64aba"
QUOTA = {"five_hour": {"used_percent": 80}}
JOB_ID = "job-20261215-123456-deadbeef"
QUOTA_NOW = dt.datetime.fromisoformat("2026-12-15T22:53:33Z")


class JobLifecycleTests(unittest.TestCase):
    def setUp(self):
        # Inherit the sandbox temp directory ACL on Windows (mode 0700 can
        # exclude the sandbox token from its own TemporaryDirectory).
        self.root = Path(tempfile.gettempdir()) / f"bridge-test-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.server = bridge.ClaudeVMBridgeServer(
            bridge_root=self.root, config_path=self.root / "config.json",
            schtasks_enabled=False, cooldown_range=(0, 0), poll_interval=0.01,
        )
        self.server._ensure_dirs()

    def status(self, **fields):
        bridge._atomic_write_json(self.server.state_dir / "status.json", fields)

    def enqueue(self, **options):
        return self.server.claude_ask("Describe this file.", project_slug="demo", **options)

    def claim(self, job_id):
        path = self.server.running_dir / f"{job_id}.json"
        (self.server.queued_dir / path.name).rename(path)
        return path

    def finish(self, job_id, state="completed", **extra):
        data = {
            "job_id": job_id, "project_slug": "demo", "state": state, "model": "opus",
            "response_text": "saved text", "session_id": SESSION, "changed_files": ["out.txt"],
            **extra,
        }
        bridge._atomic_write_json(self.server.completed_dir / job_id / "result.json", data)
        for path in (self.server.queued_dir, self.server.running_dir, self.server.cancel_dir):
            (path / f"{job_id}.json").unlink(missing_ok=True)
        return data

    def publish(self, job_id, state="completed", **fields):
        counter = self.server.state_dir / "completion_seq.json"
        seq, previous = bridge._read_completion_state(self.server.state_dir) or (0, None)
        record = {"completion_seq": seq + 1, "previous_job_id": previous, "reset_generation": 0,
                  "finished_at": bridge._utc_iso(), **fields}
        result = self.finish(job_id, state, **record)
        bridge._atomic_write_json(counter, {"schema_version": 1, "completion_seq": seq + 1,
                                            "last_job_id": job_id, "pending": None})
        return result

    def guard(self, **changes):
        record = {"schema_version": 1, "generation": 1, "active": True,
                  "owner_pid": os.getpid(), "owner_token": uuid4().hex,
                  "process_creation_time_100ns": bridge._process_identity(os.getpid())[1],
                  "expires_at": int(bridge.time.time()) + 90}
        bridge._atomic_write_json(self.server.state_dir / "power_guard.json", {**record, **changes})

    def test_power_guard_fences_submission_and_recovers_stale_owners(self):
        self.guard()
        with self.assertRaises(bridge.ToolExecutionError) as busy:
            self.enqueue(wait_sec=0)
        self.assertEqual(busy.exception.payload["error"], "vm_job_in_progress")
        self.assertFalse((self.server.state_dir / "client.lock").exists())
        for changes in ({"expires_at": 1}, {"process_creation_time_100ns": 1}, {"active": False}):
            self.guard(**changes)
            self.finish(self.enqueue(wait_sec=0)["job_id"])
        self.guard()
        with patch.object(bridge, "_process_identity", return_value=(False, None)):
            self.assertFalse(bridge._read_power_guard(self.server.state_dir)["active"])
        (self.server.state_dir / "power_guard.json").write_text("{", encoding="ascii")
        with self.assertRaises(bridge.ToolExecutionError):
            self.server._acquire_lock(JOB_ID)

    def test_power_guard_rechecked_inside_lock_and_again_at_final_publish(self):
        initial = self.server._check_active_vm_jobs

        def race():
            initial()
            self.guard()

        with patch.object(self.server, "_check_active_vm_jobs", side_effect=race):
            with self.assertRaises(bridge.ToolExecutionError):
                self.server._acquire_lock(JOB_ID)
        self.assertFalse((self.server.state_dir / "client.lock").exists())
        for active in (True, False):
            self.guard(active=False, generation=2)
            with patch.object(self.server, "_enforce_cooldown", side_effect=lambda: self.guard(active=active, generation=3)):
                with self.assertRaises(bridge.ToolExecutionError):
                    self.enqueue(wait_sec=0)
            self.assertFalse((self.server.state_dir / "client.lock").exists())
            self.assertFalse(list(self.server.queued_dir.iterdir()))
            self.assertFalse(list(self.server.staged_dir.iterdir()))

    def test_defaults_config_and_schemas(self):
        self.assertTrue(self.server.cancel_dir.is_dir())
        self.assertEqual(list(bridge.TOOL_DEFINITIONS), [
            "claude_vm_status", "claude_ask", "claude_code",
            "claude_job_status", "claude_job_wait", "claude_job_cancel",
        ])
        loader = bridge.config_loader
        defaults = json.loads((loader.DEFAULT_BRIDGE_ROOT / "bridge.config.example.json").read_text())
        self.assertEqual(defaults, loader.DEFAULT_CONFIG)
        old = defaults["policy"]
        old.pop("quota_high_watermark_percent")
        old.pop("max_api_error_retries")
        self.assertEqual(loader.config_from_overrides(defaults)["policy"], loader.DEFAULT_CONFIG["policy"])
        for name, maximum in (("quota_high_watermark_percent", 100), ("max_api_error_retries", 10)):
            for value in (0, maximum):
                loader.config_from_overrides({"policy": {name: value}})
            for value in (-1, True, maximum + 1, 1.5):
                with self.assertRaises(ValueError):
                    loader.config_from_overrides({"policy": {name: value}})
        for name, turns in (("claude_ask", 25), ("claude_code", 80)):
            properties = bridge.TOOL_DEFINITIONS[name][1]["properties"]
            self.assertEqual(properties["max_turns"]["default"], turns)
            self.assertEqual(properties["timeout_sec"]["default"], 0)
            self.assertEqual(properties["wait_sec"]["default"], 600)
            result = getattr(self.server, name)("Check the file.", wait_sec=0)
            job_id = result["job_id"]
            record = bridge._read_json_safe(self.server.queued_dir / f"{job_id}.json")
            self.assertEqual(record["timeout_sec"], 0)
            self.assertEqual(record["max_turns"], turns)
            self.assertNotIn("wait_sec", record)
            self.finish(job_id)

    def test_model_routing_and_schema(self):
        valid = (
            "opus", "sonnet", "opus[1m]", "sonnet[1m]", "opus-5-6", "opus-4-5", "sonnet-4-6",
            "claude-opus-5-6", "claude-opus-5-6[1m]", "claude-opus-4-5-20251101", "claude-sonnet-4-6",
        )
        invalid = (
            "claude-opus", "claude-sonnet", "haiku", "claude-haiku-4-5", "default", "best", "fable",
            "OPUS", "-opus", "--dangerously-skip-permissions", "opus\n", "opus;calc", " opus", "opus ",
            "opus-5-\uff16", "opus-5-6[1M]", "opus'", "opus-3", "opus-5-6-20251301", "", [], False,
        )
        loader = bridge.config_loader
        for name in ("claude_ask", "claude_code"):
            schema = bridge.TOOL_DEFINITIONS[name][1]["properties"]["model"]
            self.assertNotIn("enum", schema)
            self.assertEqual(schema["pattern"], loader.VALID_MODEL_PATTERN)
            self.assertIn("claude-opus-5-6[1m]", schema["description"])
            for value in valid + invalid:
                if isinstance(value, str):
                    self.assertEqual(bool(re.fullmatch(schema["pattern"], value)), value in valid, value)
        for i, value in enumerate(valid):
            with self.subTest(model=value):
                self.assertTrue(loader.is_valid_model(value))
                loader.config_from_overrides({"policy": {"default_model": value}})
                launch = self.server.claude_code if i % 2 else self.server.claude_ask
                job = launch("Read the file.", model=value, async_job=True)
                self.assertIsNone(job["resolved_model"])
                path = self.server.queued_dir / (job["job_id"] + ".json")
                self.assertEqual(bridge._read_json_safe(path)["model"], value)
                self.finish(job["job_id"])
        for value in invalid:
            with self.subTest(model=value):
                self.assertFalse(loader.is_valid_model(value))
                with self.assertRaises(ValueError):
                    loader.config_from_overrides({"policy": {"default_model": value}})
                with self.assertRaises(bridge.ToolExecutionError) as error:
                    self.enqueue(model=value, wait_sec=0)
                self.assertEqual(error.exception.payload["error"], "invalid_argument")

    def test_model_status_and_progress_sources(self):
        actual = "claude-opus-5-6"
        self.server.default_model = "opus-5-6"
        self.status(default_model="opus", last_resolved_model=actual)
        status = self.server.claude_vm_status()
        self.assertEqual(status["default_model"], "opus-5-6")
        self.assertEqual(status["last_resolved_model"], actual)
        job = self.enqueue(async_job=True)
        job_id = job["job_id"]
        self.assertEqual(job["model"], "opus-5-6")
        self.assertIsNone(job["resolved_model"])
        descriptor = self.claim(job_id)
        tracker = self.server.state_dir / "live_job.json"
        guest = self.server.running_dir / f"{job_id}.progress.json"
        for source in ("tracker", "heartbeat", "metadata", "guest", None):
            with self.subTest(source=source):
                bridge._atomic_write_json(tracker, dict(job_id=job_id, active=True,
                                          resolved_model=actual if source == "tracker" else "bad\n"))
                self.status(active_job_id=job_id, last_resolved_model="x" * 121,
                            active_job_progress={"resolved_model": actual if source == "heartbeat" else []})
                bridge._atomic_write_json(descriptor, {"resolved_model": actual if source == "metadata" else None})
                bridge._atomic_write_json(guest, {"resolved_model": actual if source == "guest" else "bad model"})
                live = self.server.claude_job_status(job_id)
                for view in (live, live["progress"]):
                    self.assertEqual(view["resolved_model"], actual if source else None)
        status = self.server.claude_vm_status()
        self.assertIsNone(status["last_resolved_model"])
        self.assertIsNone(status["daemon_status"]["last_resolved_model"])
        self.assertIsNone(status["active_job_progress"]["resolved_model"])

    def test_terminal_model_and_filtered_usage(self):
        actual = "claude-opus-5-6"
        metrics = {"inputTokens": 12, "cacheReadInputTokens": 8, "outputTokens": 4, "costUSD": 0.25}
        usage = {
            actual: dict(metrics, prompt="omit", transcript=["omit"], maxOutputTokens=True,
                         webSearchRequests=-1, contextWindow=float("inf")),
            "bad\n": {}, "x" * 121: {}, "bad entry": "omit",
        }
        result = self.server._terminal_result(JOB_ID, {
            "state": "completed", "resolved_model": "bad;value", "raw_cli_meta": {"modelUsage": usage},
        }, inspect_only=True)
        self.assertEqual(result["resolved_model"], actual)
        self.assertEqual(result["model_usage"], {actual: metrics})
        self.assertNotIn("omit", str(result))
        other = "claude-sonnet-4-6"
        both = {actual: metrics, other: {"inputTokens": 1}}
        self.finish(JOB_ID, resolved_model=other, raw_cli_meta={"modelUsage": both})
        for result in (self.server.claude_job_status(JOB_ID), self.server._follow_job(JOB_ID, 0)):
            self.assertEqual(result["resolved_model"], other)
            self.assertEqual(result["model_usage"], both)
        for raw in (None, {"modelUsage": []}, {"modelUsage": both}):
            self.finish(JOB_ID, raw_cli_meta=raw)
            self.assertIsNone(self.server.claude_job_status(JOB_ID)["resolved_model"])

    def test_invalid_arguments_and_limits(self):
        for name, bad in {
            "timeout_sec": [-1, 1, 29, 604801, False, 30.0],
            "max_turns": [0, 501, True], "wait_sec": [-1, 3601, True],
            "async_job": [1], "allow_high_quota": ["yes"],
        }.items():
            for value in bad:
                with self.subTest(name=name, value=value), self.assertRaises(bridge.ToolExecutionError) as error:
                    self.enqueue(**{name: value})
                self.assertEqual(error.exception.payload["error"], "invalid_argument")
        for timeout, turns in ((0, 1), (30, 25), (604800, 500)):
            self.finish(self.enqueue(timeout_sec=timeout, max_turns=turns, async_job=True)["job_id"])
        for tool in ("claude_job_status", "claude_job_wait", "claude_job_cancel"):
            self.assertIn(tool, bridge.TOOL_DEFINITIONS)
            with self.assertRaises(bridge.ToolExecutionError):
                getattr(self.server, tool)("../other")
        for method, seconds in ((self.server.claude_job_wait, 0), (self.server.claude_job_wait, 3601),
                                (self.server.claude_job_cancel, 121), (self.server.claude_job_cancel, False)):
            with self.assertRaises(bridge.ToolExecutionError) as error:
                method(JOB_ID, wait_sec=seconds)
            self.assertEqual(error.exception.payload["error"], "invalid_argument")

    def test_locked_jobs_tree_allows_submission_without_cancel_dir(self):
        cancel = self.server.cancel_dir
        cancel.rmdir()
        mkdir = Path.mkdir

        def locked_mkdir(path, *args, **kwargs):
            if path == cancel:
                raise PermissionError("locked jobs tree")
            return mkdir(path, *args, **kwargs)

        with patch.object(Path, "mkdir", autospec=True, side_effect=locked_mkdir) as create:
            self.server._ensure_dirs()
            create.assert_called_once_with(cancel, parents=True, exist_ok=True)
            self.assertEqual(self.enqueue(async_job=True)["state"], "queued")
        self.assertFalse(cancel.exists())

    def test_cancel_path_validation_precedes_optional_creation(self):
        cancel = self.server.cancel_dir
        cancel.rmdir()
        with patch.object(bridge.config_loader, "reject_reparse_chain",
                          side_effect=ValueError("reparse point")) as reject:
            with self.assertRaisesRegex(ValueError, "reparse point"):
                self.server._ensure_dirs()
            reject.assert_called_once_with(cancel)
        self.assertFalse(cancel.exists())
        self.server.queued_dir.rmdir()
        with patch.object(Path, "mkdir", side_effect=PermissionError("locked queue")):
            with self.assertRaises(PermissionError):
                self.server._ensure_dirs()

    def test_immediate_detach_retains_queue_and_stage(self):
        with patch.object(self.server, "_wait_for_result", side_effect=AssertionError("unexpected wait")):
            result = self.enqueue(async_job=True, inline_files=[{"path": "in.txt", "content": "Hello"}])
        job_id = result["job_id"]
        self.assertTrue(result["detached"])
        self.assertEqual(result["state"], "queued")
        self.assertTrue((self.server.queued_dir / f"{job_id}.json").exists())
        self.assertEqual((self.server.staged_dir / job_id / "in.txt").read_text(), "Hello")
        self.assertFalse((self.server.state_dir / "client.lock").exists())
        with self.assertRaises(bridge.ToolExecutionError) as error:
            self.server.claude_code("Check this.", wait_sec=0)
        self.assertEqual(error.exception.payload["error"], "vm_job_in_progress")

    def test_status_merges_stream_and_tracker_across_claim_races(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        queued = self.server.claude_job_status(job_id)
        self.assertEqual(queued["state"], "queued")
        self.assertIsNone(queued["progress"])
        self.assertEqual(queued["phase"], "starting")
        self.assertFalse(queued["cancel_requested"])
        self.assertEqual(queued["workspace_files"], [])
        descriptor = self.claim(job_id)
        progress_path = self.server.running_dir / f"{job_id}.progress.json"
        tracker_path = self.server.state_dir / "live_job.json"
        stamp = "2026-12-15T12:34:56Z"
        rich = {
            "phase": "writing_file", "stream_frames_seen": 72, "last_stream_at": stamp,
            "thinking_blocks_seen": 2, "active_tool": "Write", "active_tool_target": "src/app.py",
            "tool_stream_bytes": 188, "live_preview_kind": "tool_write", "live_preview_text": "a\nb",
            "workspace_files": [{"path": "out.txt", "size_bytes": 8, "updated_at": stamp}],
            "recent_events": [{"at_ms": 77, "kind": "tool", "summary": "Write src/app.py"}],
        }

        def check_rich():
            result = self.server.claude_job_status(job_id)
            self.assertEqual(result["state"], "running")
            for source in (result, result["progress"]):
                for key, expected in rich.items():
                    self.assertEqual(source[key], expected, key)
            return result

        bridge._atomic_write_json(progress_path, dict(rich, partial_response_text="draft"))
        self.assertEqual(check_rich()["partial_response_text"], "draft")
        self.status(active_job_id=job_id, active_job_progress={"turn": 4, "stream_frames_seen": 1})
        tracker = dict(rich, job_id=job_id, active=True, stage="exporting", mode="code", model="sonnet",
                       project_slug="demo", effort="high", cancel_requested=True)
        bridge._atomic_write_json(tracker_path, dict(tracker, stream_frames_seen=30, phase="thinking"))
        merged = check_rich()
        self.assertEqual(merged["progress"]["turn"], 4)
        for key in ("stage", "mode", "project_slug", "model", "effort", "cancel_requested"):
            self.assertEqual(merged[key], tracker[key])
            self.assertEqual(merged["progress"][key], tracker[key])

        self.status()
        descriptor.unlink()
        progress_path.unlink()
        bridge._atomic_write_json(tracker_path, tracker)
        check_rich()
        self.finish(job_id)
        bridge._atomic_write_json(tracker_path, dict(tracker, active=False, phase="completed", stage="finished"))
        result = self.server.claude_job_status(job_id)
        for key in ("stream_frames_seen", "last_stream_at", "live_preview_kind", "live_preview_text",
                    "workspace_files", "recent_events"):
            self.assertEqual(result[key], rich[key])
        self.assertEqual((result["phase"], result["active_tool"], result["active_tool_target"],
                          result["tool_stream_bytes"]), ("completed", "", "", 0))
        bridge._atomic_write_json(tracker_path, dict(tracker, job_id="unrelated"))
        result = self.server.claude_job_status(job_id)
        self.assertEqual(result["stream_frames_seen"], 0)
        self.assertEqual(result["recent_events"], [])
        self.assertEqual(result["live_preview_text"], "saved text")

    def test_status_bounds_progress_and_redacts_restricted_previews(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        self.claim(job_id)
        bridge._atomic_write_json(self.server.cancel_dir / f"{job_id}.json", {})
        bridge._atomic_write_json(self.server.running_dir / f"{job_id}.progress.json", {
            "partial_response_text": "prefix" + "x" * 4000, "stream_frames_seen": -1,
            "tool_stream_bytes": True, "thinking_blocks_seen": "7", "active_tool_target": "y" * 201,
            "workspace_files": [{"path": str(i), "size_bytes": -4, "PSComputerName": "bad"} for i in range(40)],
            "recent_events": [{"kind": "tool", "at_ms": i, "summary": "a\n" * 100} for i in range(20)],
        })
        result = self.server.claude_job_status(job_id)
        for source in (result, result["progress"]):
            self.assertTrue(source["cancel_requested"])
            self.assertEqual(source["live_preview_text"], "x" * 4000)
            self.assertEqual(source["live_preview_kind"], "text")
            for key in ("stream_frames_seen", "tool_stream_bytes", "thinking_blocks_seen"):
                self.assertEqual(source[key], 0)
            self.assertEqual(len(source["active_tool_target"]), 200)
            self.assertEqual(len(source["workspace_files"]), 32)
            self.assertEqual(source["workspace_files"][0], {"path": "0", "size_bytes": 0, "updated_at": ""})
            self.assertEqual([e["at_ms"] for e in source["recent_events"]], list(range(8, 20)))
            self.assertEqual(source["recent_events"][0]["summary"], "a " * 80)
        bridge._atomic_write_json(self.server.state_dir / "live_job.json", {
            "job_id": job_id, "live_preview_kind": "tool_write", "live_preview_text": "secret",
        })
        for state in ("policy_blocked", "account_restricted", "error"):
            self.finish(job_id, state, error="usage policy" if state == "error" else "")
            result = self.server.claude_job_status(job_id)
            self.assertEqual(result["live_preview_text"], "")
            self.assertEqual(result["response_text"], "")
            self.assertEqual(result["phase"], "error")

    def test_wait_expiry_progress_and_single_flight(self):
        def claim_on_kick():
            job_id = next(self.server.queued_dir.glob("*.json")).stem
            self.claim(job_id)
            progress = {"session_id": SESSION, "turn": 2, "partial_response_text": "writing"}
            bridge._atomic_write_json(self.server.running_dir / f"{job_id}.progress.json", progress)
            self.status(active_job_id=job_id, official_quota=QUOTA, active_job_progress={"turn": 2})
            return True, "ok"

        with patch.object(self.server, "_kick_daemon", side_effect=claim_on_kick):
            result = self.enqueue(wait_sec=1, timeout_sec=604800)
        job_id = result["job_id"]
        self.assertTrue(result["detached"])
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["partial_response_text"], "writing")
        self.assertEqual(result["resumable_session_id"], SESSION)
        self.assertTrue((self.server.staged_dir / job_id).exists())
        self.assertFalse((self.server.state_dir / "client.lock").exists())
        status = self.server.claude_vm_status()
        self.assertEqual(status["queues"]["running"], 1)
        self.assertEqual(status["official_quota"], QUOTA)
        self.assertEqual(status["active_job_progress"]["turn"], 2)
        self.assertEqual(self.server.claude_job_status(job_id)["session_id"], SESSION)
        with self.assertRaises(bridge.ToolExecutionError):
            self.enqueue(wait_sec=0)
        with patch.object(self.server, "_wait_for_result", return_value=(None, 1)):
            self.assertTrue(self.server.claude_job_wait(job_id, wait_sec=1)["detached"])

    def test_abort_before_detach_withdraws(self):
        with patch.object(self.server, "_kick_daemon", return_value=(False, "missing")):
            with self.assertRaises(bridge.ToolExecutionError) as error:
                self.enqueue(async_job=True)
        self.assertEqual(error.exception.payload["error"], "daemon_not_installed")
        self.assertFalse(any(self.server.queued_dir.iterdir()))
        self.assertFalse(any(self.server.staged_dir.iterdir()))
        self.assertFalse((self.server.state_dir / "client.lock").exists())

    def test_heartbeat_only_during_detach(self):
        def wait(job_id, path, seconds):
            (self.server.queued_dir / f"{job_id}.json").unlink()
            self.status(daemon="running", updated_at=bridge._utc_iso(), active_job_id=job_id,
                        active_job_progress={"turn": 4})
            return None, seconds

        with patch.object(self.server, "_wait_for_result", side_effect=wait):
            result = self.enqueue(wait_sec=2)
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["project_slug"], "demo")
        self.assertEqual(result["model"], "opus")
        self.assertEqual(result["progress"]["turn"], 4)
        self.assertTrue((self.server.staged_dir / result["job_id"]).exists())
        with self.assertRaises(bridge.ToolExecutionError) as error:
            self.enqueue(wait_sec=0)
        self.assertEqual(error.exception.payload["error"], "vm_job_in_progress")

    def test_queued_wait_expiry_preserves_job(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        with patch.object(self.server, "_wait_for_result", return_value=(None, 1)):
            response = self.server.claude_job_wait(job_id, wait_sec=1)
        self.assertTrue(response["detached"])
        self.assertEqual(response["state"], "running")
        self.assertEqual(self.server.claude_job_status(job_id)["state"], "queued")
        self.assertTrue((self.server.staged_dir / job_id).is_dir())

    def test_cancel_race_with_completed_job(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        self.claim(job_id)
        original_write = bridge._atomic_write_json

        def publish(path, value):
            if path.parent == self.server.cancel_dir:
                self.finish(job_id)
            original_write(path, value)

        with patch.object(bridge, "_atomic_write_json", side_effect=publish):
            result = self.server.claude_job_cancel(job_id, wait_sec=0)
        self.assertEqual(result["state"], "completed")
        self.assertFalse((self.server.cancel_dir / f"{job_id}.json").exists())

    def test_legacy_quota_and_live_session_validation(self):
        self.status(official_usage=QUOTA)
        self.assertEqual(self.server.claude_vm_status()["official_quota"], QUOTA)
        with self.assertRaises(bridge.ToolExecutionError) as error:
            self.enqueue(effort="max", wait_sec=0)
        self.assertEqual(error.exception.payload["error"], "quota_high_watermark")
        job_id = self.enqueue(effort="high", wait_sec=0)["job_id"]
        self.claim(job_id)
        for value in (None, "bad", 42, SESSION):
            self.status(official_usage=QUOTA, active_job_id=job_id, active_job_progress={"session_id": value})
            live = self.server.claude_job_status(job_id)
            self.assertEqual(live["official_quota"], QUOTA)
            self.assertEqual(live["resumable_session_id"], SESSION if value == SESSION else None)
        self.finish(job_id)
        self.assertEqual(self.server.claude_job_status(job_id)["official_quota"], QUOTA)
        self.status(official_quota=None, official_usage=QUOTA)
        self.assertIsNone(self.server.claude_vm_status()["official_quota"])
        self.assertIsNone(self.server.claude_job_status(job_id)["official_quota"])

    def test_quota_guard(self):
        self.status(official_quota=QUOTA)
        for effort in ("xhigh", "max"):
            with self.assertRaises(bridge.ToolExecutionError) as error:
                self.enqueue(effort=effort, wait_sec=0)
            payload = error.exception.payload
            self.assertEqual(payload["error"], "quota_high_watermark")
            self.assertFalse(payload["retryable"])
            self.assertEqual(payload["five_hour_used_percent"], payload["threshold_percent"])
            self.assertFalse(any(self.server.queued_dir.iterdir()))
        for kwargs in ({"effort": "high"}, {"effort": "max", "allow_high_quota": True}):
            self.finish(self.enqueue(wait_sec=0, **kwargs)["job_id"])
        self.server.config["policy"]["quota_high_watermark_percent"] = 0
        self.assertTrue(self.enqueue(wait_sec=0, effort="xhigh")["detached"])

    @patch.object(bridge, "_utc_now", new=lambda: QUOTA_NOW)
    def test_quota_after_reset_allows_resume_without_refresh(self):
        reset = "2026-12-15T22:50:00Z"
        quota = {
            "sampled_at": "2026-12-15T22:31:19Z",
            "five_hour": {"used_percent": 100, "utilization": 100, "resets_at": reset},
            "seven_day": {"used_percent": 9, "resets_at": "2026-12-20T22:50:00Z"},
        }
        self.status(official_quota=quota, official_usage=quota)
        status = self.server.claude_vm_status()
        current = status["official_quota"]
        self.assertEqual(current["five_hour"], {
            "used_percent": None, "utilization": None, "resets_at": None,
            "window_expired": True, "previous_resets_at": reset,
        })
        self.assertEqual(current["seven_day"], quota["seven_day"])
        for key in ("official_quota", "official_usage"):
            self.assertEqual(status["daemon_status"][key], current)
        for effort in ("max", "xhigh"):
            job_id = self.enqueue(effort=effort, wait_sec=0)["job_id"]
            self.claim(job_id)
            self.assertEqual(self.server.claude_job_status(job_id)["official_quota"], current)
            self.finish(job_id)
            self.assertEqual(self.server.claude_job_status(job_id)["official_quota"], current)
        saved = bridge._read_json_safe(self.server.state_dir / "status.json")
        self.assertEqual(saved["official_quota"], quota)

    @patch.object(bridge, "_utc_now", new=lambda: QUOTA_NOW)
    def test_quota_sample_age_and_parent_fallback(self):
        stale = "2026-12-15T17:53:32Z"
        fresh = "2026-12-15T17:53:33Z"  # Exactly five hours old.
        for parent, fields in (
            (stale, {}),
            (fresh, {"sampled_at": stale, "resets_at": None}),
            (stale, {"sampled_at": "invalid", "resets_at": []}),
            (fresh, {"sampled_at": stale, "resets_at": "2026-12-16T00:00:00Z"}),
        ):
            with self.subTest(parent=parent, fields=fields):
                self.status(official_usage={"sampled_at": parent, "five_hour": {"used_percent": 95, **fields}})
                five = self.server.claude_vm_status()["official_quota"]["five_hour"]
                self.assertIsNone(five["used_percent"])
                self.assertTrue(five["window_expired"])
                self.assertIsNone(five["resets_at"])
                for effort in ("max", "xhigh"):
                    self.server._check_quota(effort, False)

        quota = {"sampled_at": stale, "five_hour": {"used_percent": 80, "sampled_at": fresh}}
        self.status(official_usage=quota)
        self.assertEqual(self.server.claude_vm_status()["official_quota"], quota)
        with self.assertRaises(bridge.ToolExecutionError):
            self.server._check_quota("xhigh", False)

    @patch.object(bridge, "_utc_now", new=lambda: QUOTA_NOW)
    def test_quota_active_reset_and_exact_boundary(self):
        future = "2026-12-15T14:53:34.0000000-08:00"
        for field in ("used_percent", "used_percentage", "utilization"):
            quota = {"five_hour": {field: 80, "resets_at": future}}
            self.status(official_quota=quota)
            self.assertEqual(self.server.claude_vm_status()["official_quota"], quota)
            for effort in ("xhigh", "max"):
                with self.subTest(field=field, effort=effort):
                    with self.assertRaises(bridge.ToolExecutionError) as caught:
                        self.server._check_quota(effort, False)
                    payload = caught.exception.payload
                    self.assertEqual(payload["error"], "quota_high_watermark")
                    self.assertEqual(payload["five_hour_resets_at"], future)
                    self.assertEqual(payload["five_hour_used_percent"], 80)

        self.status(official_quota={"five_hour": {"used_percentage": 99, "resets_at": QUOTA_NOW.isoformat()}})
        five = self.server.claude_vm_status()["official_quota"]["five_hour"]
        self.assertIsNone(five["used_percentage"])
        self.assertIsNone(five["used_percent"])
        self.server._check_quota("max", False)

    @patch.object(bridge, "_utc_now", new=lambda: QUOTA_NOW)
    def test_weekly_quota_expiry_and_independent_opus_reset(self):
        future = "2026-12-16T00:00:00Z"
        stale = "2026-12-08T22:53:32Z"
        for key, timing in (("seven_day", {"resets_at": "2026-12-15T22:50:00Z"}),
                            ("weekly", {"sampled_at": stale})):
            week = {"used_percent": 90, "opus_used_percent": 88, **timing}
            opus = {"utilization": 88}
            quota = {key: week, "seven_day_opus": opus}
            current = bridge._extract_official_quota({"official_usage": quota})
            self.assertIsNone(current[key]["used_percent"])
            self.assertIsNone(current[key]["opus_used_percent"])
            self.assertTrue(current["seven_day_opus"]["window_expired"])
            self.assertIsNone(current["seven_day_opus"]["utilization"])
            self.assertEqual(week["used_percent"], 90)
            self.assertEqual(opus["utilization"], 88)
            opus["resets_at"] = future
            current = bridge._extract_official_quota({"official_usage": quota})
            self.assertEqual(current["seven_day_opus"], opus)

        quota = {"seven_day": {"used_percent": 9}, "seven_day_opus": {"used_percent": 88, "sampled_at": stale}}
        current = bridge._extract_official_quota({"official_quota": quota})
        self.assertEqual(current["seven_day"], quota["seven_day"])
        self.assertIsNone(current["seven_day_opus"]["used_percent"])

    def test_completed_job_quota_expires_when_inspected_later(self):
        quota = {"five_hour": {"used_percent": 100, "resets_at": "2026-12-15T22:50:00Z"}}
        self.status(official_quota=QUOTA)
        for key in ("official_quota", "official_usage"):
            saved = self.finish(JOB_ID, **{key: quota})
            with patch.object(bridge, "_utc_now", return_value=QUOTA_NOW - dt.timedelta(minutes=5)):
                self.assertEqual(self.server.claude_job_status(JOB_ID)["official_quota"], quota)
            with patch.object(bridge, "_utc_now", return_value=QUOTA_NOW):
                current = self.server.claude_job_status(JOB_ID)["official_quota"]
                self.assertTrue(current["five_hour"]["window_expired"])
                self.assertIsNone(current["five_hour"]["used_percent"])
                self.assertEqual(self.server.claude_job_wait(JOB_ID)["official_quota"], current)
            self.assertEqual(bridge._read_json_safe(self.server.completed_dir / JOB_ID / "result.json"), saved)

    @patch.object(bridge, "_utc_now", new=lambda: QUOTA_NOW)
    def test_quota_source_precedence_and_expired_metadata(self):
        synced = {"source": "official_sync", "sampled_at": "2026-12-08T22:53:32Z", **QUOTA,
                  "seven_day": {"used_percent": 10}, "seven_day_opus": {"used_percent": 15}}
        current = bridge._extract_official_quota({"quota": synced, "official_usage": None})
        for key in ("five_hour", "seven_day", "seven_day_opus"):
            self.assertTrue(current[key]["window_expired"])
            self.assertIsNone(current[key]["used_percent"])
        self.assertEqual(bridge._extract_official_quota({"official_quota": current}), current)
        self.assertIsNone(bridge._extract_official_quota({"quota": QUOTA}))
        self.assertEqual(bridge._extract_official_quota({"official_usage": QUOTA, "quota": synced}), QUOTA)
        self.status(official_quota=None, official_usage=QUOTA, quota=synced)
        self.server._check_quota("max", False)

    def test_malformed_quota_does_not_invent_a_reset_or_usage(self):
        self.server.config["policy"]["quota_high_watermark_percent"] = 1  # True compares equal to 1.
        for value in (True, False, None, "100", {}, [], float("inf"), float("nan"), 101, -1):
            with self.subTest(value=value):
                self.status(official_quota={"five_hour": {"used_percent": value, "resets_at": {}}})
                self.server._check_quota("max", False)
        self.status(official_usage={"five_hour": {"used_percent": 92.5, "resets_at": "bad", "sampled_at": True}})
        with self.assertRaises(bridge.ToolExecutionError) as caught:
            self.server._check_quota("max", False)
        self.assertNotIn("five_hour_resets_at", caught.exception.payload)

    def test_status_and_wait_clean_completion(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        self.publish(job_id)
        self.server = bridge.ClaudeVMBridgeServer(
            bridge_root=self.root, config_path=self.root / "config.json", schtasks_enabled=False,
        )
        result = self.server.claude_job_status(job_id)
        self.assertEqual(result["response_text"], "saved text")
        self.assertFalse((self.server.state_dir / "sessions.json").exists())
        self.assertEqual(self.server.claude_job_wait(job_id)["state"], "completed")
        self.assertEqual(self.server._resolve_session_id("demo", "auto"), SESSION)
        self.finish(JOB_ID, project_slug=None)
        self.server.claude_job_wait(JOB_ID, project_slug="another")
        self.assertIsNone(self.server._resolve_session_id("another", "auto"))

    def test_single_settlement_and_authoritative_project(self):
        job = self.enqueue(wait_sec=0)["job_id"]
        self.publish(job)
        self.assertEqual(self.server.claude_job_wait(job, project_slug="other")["project_slug"], "demo")
        self.assertIsNone(self.server._resolve_session_id("other", "auto"))
        self.assertEqual(self.server._resolve_session_id("demo", "auto"), SESSION)
        with patch.object(bridge, "_atomic_write_json", side_effect=AssertionError("repeated write")):
            for call in (self.server.claude_job_wait, self.server.claude_job_cancel, self.server.claude_job_wait):
                self.assertEqual(call(job)["state"], "completed")
        self.assertEqual(self.server._get_call_budget_counts(), (1, 1))
        self.assertFalse((self.server.cancel_dir / f"{job}.json").exists())
        self.publish(JOB_ID, project_slug="../other")
        self.assertIsNone(self.server.claude_job_wait(JOB_ID, project_slug="other")["project_slug"])
        self.assertIsNone(self.server._resolve_session_id("other", "auto"))

    def test_reverse_wait_and_clock_skew(self):
        later = "job-20000101-000000-00000002"
        self.publish(JOB_ID, finished_at="2000-01-02T00:00:00Z")
        self.publish(later, session_id=GOOD, finished_at="2000-01-01T00:00:00Z")
        self.server.claude_job_wait(later)
        self.server.claude_job_cancel(JOB_ID)
        self.assertEqual(self.server._resolve_session_id("demo", "auto"), GOOD)
        last = bridge._strict_json(self.server.state_dir / "last_call.json")
        self.assertEqual((last["completion_seq"], last["last_completed_at"]), (2, 946684800))
        ledger = bridge._strict_json(self.server.state_dir / "settled_jobs.json")
        self.assertEqual([r["job_id"] for r in ledger["entries"]], [JOB_ID, later])
        self.assertNotIn(SESSION, str(ledger))
        self.assertNotIn("saved text", str(ledger))

    def test_legacy_is_read_only_and_bad_identity_or_sequence_fails_closed(self):
        self.finish(JOB_ID)
        with patch.object(bridge, "_atomic_write_json", side_effect=AssertionError("legacy write")):
            self.assertEqual(self.server.claude_job_wait(JOB_ID)["response_text"], "saved text")
        path = self.server.completed_dir / JOB_ID / "result.json"
        for extra in ({"completion_seq": x} for x in (True, -1, 0, 1.5, 2**63, "1", 2, 257)):
            with self.subTest(extra=extra), self.assertRaises(bridge.ToolExecutionError):
                self.finish(JOB_ID, **extra)
                self.server.claude_job_wait(JOB_ID)
        bridge._atomic_write_json(path, {"job_id": "other", "state": "completed", "completion_seq": 1})
        with self.assertRaises(bridge.ToolExecutionError):
            self.server.claude_job_wait(JOB_ID)
        self.assertFalse((self.server.state_dir / "last_call.json").exists())

    def test_detached_failures_settle_on_inspection_once(self):
        for index, state in enumerate(sorted(bridge.NON_RETRYABLE_STATES)):
            job = f"job-20000101-000000-{index:08x}"
            self.publish(job, state)
            self.assertEqual(self.server.claude_job_status(job)["state"], state)
            cb = bridge._strict_json(self.server.state_dir / "circuit_breaker.json")
            self.assertEqual((cb["reason"], cb["completion_seq"]), (state, index + 1))
            self.assertEqual(bridge._strict_json(self.server.state_dir / "last_call.json")["last_job_id"], job)
            bridge._atomic_write_json(self.server.state_dir / "circuit_breaker.json",
                                      bridge._cleared_breaker(index + 1, "manual_reset"))
            with patch.object(bridge, "_atomic_write_json", side_effect=AssertionError("repeated write")):
                self.server.claude_job_status(job)
                for call in (self.server.claude_job_wait, self.server.claude_job_cancel):
                    with self.assertRaises(bridge.ToolExecutionError):
                        call(job)

    def test_unobserved_failure_blocks_submission_even_before_head_commit(self):
        job = self.enqueue(wait_sec=0)["job_id"]
        self.finish(job, "error", completion_seq=1, raw_cli_meta={"diagnostic": "usage policy violation"})
        bridge._atomic_write_json(self.server.state_dir / "completion_seq.json", {
            "schema_version": 1, "completion_seq": 0, "last_job_id": None,
            "pending": {"job_id": job, "completion_seq": 1},
        })
        with self.assertRaises(bridge.ToolExecutionError) as caught:
            self.enqueue(wait_sec=0)
        self.assertEqual(caught.exception.payload["reason"], "policy_blocked")
        self.assertFalse(any(self.server.queued_dir.iterdir()))
        self.assertEqual(self.server._get_call_budget_counts(), (1, 1))

    def test_expired_rate_limit_and_vm_status_reconciliation(self):
        self.publish(JOB_ID, "rate_limited", finished_at="2000-01-01T00:00:00Z")
        self.assertFalse(self.server.claude_vm_status()["circuit_breaker"]["tripped"])
        self.assertEqual(bridge._strict_json(self.server.state_dir / "last_call.json")["last_completed_at"], 946684800)
        job = "job-20000101-000000-00000002"
        stamp = bridge._utc_now() - dt.timedelta(seconds=90)
        self.publish(job, "rate_limited", finished_at=stamp.isoformat())
        self.assertTrue(self.server.claude_vm_status()["circuit_breaker"]["tripped"])
        cb = bridge._strict_json(self.server.state_dir / "circuit_breaker.json")
        self.assertEqual(cb["blocked_until"], stamp.timestamp() + self.server.rate_limit_cooldown_sec)

    def test_pending_recovery_does_not_repeat_completed_writes(self):
        self.publish(JOB_ID, "rate_limited")
        write = bridge._atomic_write_json
        for stop in ("last_call.json", "circuit_breaker.json"):
            def interrupt(path, value):
                write(path, value)
                if path.name == stop:
                    raise OSError("interrupted")
            with patch.object(bridge, "_atomic_write_json", side_effect=interrupt), self.assertRaises(OSError):
                self.server.claude_job_status(JOB_ID)
        with patch.object(bridge, "_atomic_write_json", wraps=write) as writes:
            self.server.claude_job_status(JOB_ID)
        self.assertEqual([call.args[0].name for call in writes.call_args_list], ["settled_jobs.json"])
        self.assertIsNone(bridge._strict_json(self.server.state_dir / "settled_jobs.json")["pending"])

    def test_bounded_ledger_eviction_preserves_watermark(self):
        self.publish(JOB_ID)
        self.server.claude_job_wait(JOB_ID)
        # Seed the intervening contiguous records to avoid 256 synchronous disk flushes.
        ledger = self.server._read_ledger()
        for n in range(2, 257):
            ledger["entries"].append(dict(ledger["entries"][0], completion_seq=n,
                                          job_id=f"job-20000101-000000-{n:08x}"))
        ledger["settled_through_seq"] = 256
        bridge._atomic_write_json(self.server.state_dir / "settled_jobs.json", ledger)
        job = "job-20000101-000000-00000101"
        self.finish(job, completion_seq=257, previous_job_id=ledger["entries"][-1]["job_id"])
        self.server.claude_job_wait(job)
        saved = self.server._read_ledger()
        self.assertEqual((len(saved["entries"]), saved["settled_through_seq"]), (256, 257))
        self.assertEqual(saved["entries"][0]["completion_seq"], 2)
        with patch.object(bridge, "_atomic_write_json", side_effect=AssertionError("evicted replay")):
            self.server.claude_job_wait(JOB_ID)

    def test_null_reset_generation_saves_session_at_reset_seq_zero(self):
        self.publish(JOB_ID, reset_generation=None)
        self.server.claude_job_wait(JOB_ID)
        sessions = bridge._strict_json(self.server.state_dir / "sessions.json")
        self.assertIsNotNone(sessions)
        self.assertEqual(sessions["reset_seq"], 0)
        self.assertEqual(sessions["sessions"]["demo"]["session_id"], SESSION)

    def test_concurrent_waiters_commit_one_entry(self):
        self.publish(JOB_ID)
        module_dir = str(Path(bridge.__file__).resolve().parent)
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); import mcp_server; "
            "mcp_server.ClaudeVMBridgeServer(sys.argv[2], schtasks_enabled=False).claude_job_wait(sys.argv[3])"
        )
        processes = [subprocess.Popen([sys.executable, "-B", "-c", script, module_dir, str(self.root), JOB_ID],
                                      cwd=self.root) for _ in range(2)]
        self.assertEqual([proc.wait(timeout=10) for proc in processes], [0, 0])
        self.assertEqual(len(self.server._read_ledger()["entries"]), 1)
        self.assertEqual(self.server._resolve_session_id("demo", "auto"), SESSION)

    def test_partial_terminal_results_never_replace_sessions(self):
        self.server._save_session_id("demo", GOOD)
        self.status(official_quota=QUOTA)
        for state in ("timeout", "cancelled", "network_interrupted", "error"):
            def complete(job_id, path, seconds):
                return self.publish(job_id, state), seconds

            with patch.object(self.server, "_wait_for_result", side_effect=complete):
                with self.assertRaises(bridge.ToolExecutionError) as caught:
                    self.enqueue()
            job_id = caught.exception.payload["job_id"]
            with self.assertRaises(bridge.ToolExecutionError) as waited:
                self.server.claude_job_wait(job_id)
            for payload in (caught.exception.payload, waited.exception.payload, self.server.claude_job_status(job_id)):
                self.assertEqual(payload["state"], state)
                self.assertEqual(payload["response_text"], "saved text")
                self.assertEqual(payload["partial_response_text"], "saved text")
                self.assertEqual(payload["resumable_session_id"], SESSION)
                self.assertEqual(payload["changed_files"], ["out.txt"])
                self.assertEqual(Path(payload["outputs_dir"]), self.server.completed_dir / job_id / "outputs")
                self.assertEqual(payload["official_quota"], QUOTA)
            self.assertEqual(self.server._resolve_session_id("demo", "auto"), GOOD)
        self.finish(JOB_ID, "error", session_id="bad")
        self.assertIsNone(self.server.claude_job_status(JOB_ID)["resumable_session_id"])

    def test_cancel_durable_request_and_salvage(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        pending = self.server.claude_job_cancel(job_id, wait_sec=0)
        self.assertTrue(pending["cancel_requested"])
        self.assertTrue((self.server.cancel_dir / f"{job_id}.json").exists())
        self.claim(job_id)

        def cancel(job_id, path, seconds):
            self.assertEqual(seconds, 30)
            self.assertTrue((self.server.cancel_dir / f"{job_id}.json").exists())
            return self.finish(job_id, "cancelled"), seconds

        with patch.object(self.server, "_wait_for_result", side_effect=cancel):
            result = self.server.claude_job_cancel(job_id)
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["partial_response_text"], "saved text")
        self.assertEqual(result["resumable_session_id"], SESSION)
        self.assertEqual(self.server.claude_job_cancel(job_id)["state"], "cancelled")

    def test_wait_trips_breaker_and_redacts_policy_failures(self):
        self.publish(JOB_ID, "error", error="usage policy violation")
        self.assertEqual(self.server.claude_job_status(JOB_ID)["response_text"], "")
        with self.assertRaises(bridge.ToolExecutionError) as error:
            self.server.claude_job_wait(JOB_ID)
        self.assertEqual(error.exception.payload["partial_response_text"], "")
        self.assertEqual(error.exception.payload["state"], "policy_blocked")
        self.assertTrue(self.server.claude_vm_status()["circuit_breaker"]["tripped"])


@unittest.skipUnless(shutil.which("powershell.exe"), "Windows PowerShell 5.1 required")
class DaemonStrictModeTests(unittest.TestCase):
    def test_isolated_daemon_functions(self):
        daemon = Path(__file__).resolve().parents[1] / "admin" / "Host-VMBusDaemon.ps1"
        root = Path(tempfile.gettempdir()) / f"daemon-test-{uuid4().hex}"
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        # One child for all cases. Read the script as a unit so parse and assertion
        # errors fail the process even with Windows PowerShell's interactive stdin.
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference='Stop'; & ([scriptblock]::Create([Console]::In.ReadToEnd()))"],
            cwd=root, env={**os.environ, "TEST_DAEMON": str(daemon)},
            input=self.SCRIPT, capture_output=True, text=True, errors="replace", timeout=45,
        )
        if proc.returncode & 0xFFFFFFFF == 0xC0000142:
            self.skipTest("Sandbox blocked Windows PowerShell initialization")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("strict checks passed", proc.stdout)

    SCRIPT = r"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# The installer normally supplies this type. Only read and retire test fixtures.
class BridgeFileBoundary {
    static [object] Read([string]$path, [int]$limit) {
        $bytes = [IO.File]::ReadAllBytes($path)
        if ($bytes.Length -gt $limit) { throw 'Oversized test file' }
        return @{ Bytes = $bytes; Ticks = [IO.File]::GetLastWriteTimeUtc($path).Ticks }
    }
    static [bool] RemoveMatching([string]$path, [byte[]]$bytes, [long]$ticks) {
        if ([IO.File]::GetLastWriteTimeUtc($path).Ticks -ne $ticks) { throw 'Fixture changed' }
        [IO.File]::Delete($path)
        return $true
    }
}
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:TEST_DAEMON, [ref]$null, [ref]$errors)
if ($errors.Count) { throw ($errors -join [Environment]::NewLine) }
$createCancel = $ast.Find({
    param($n)
    $n -is [System.Management.Automation.Language.InvokeMemberExpressionAst] -and
        $n.Expression.Extent.Text -eq '[IO.Directory]' -and $n.Member.Value -eq 'CreateDirectory' -and
        $n.Arguments.Count -eq 2 -and $n.Arguments[0].Extent.Text -eq '$CancelDir'
}, $true)
if (-not $createCancel) { throw 'Missing cancel directory creation' }
$acl = $createCancel.Arguments[1]
if ($acl -isnot [System.Management.Automation.Language.InvokeMemberExpressionAst] -or
    $acl.Expression.Extent.Text -ne '[IO.Directory]' -or $acl.Member.Value -ne 'GetAccessControl' -or
    $acl.Arguments.Count -ne 2 -or $acl.Arguments[0].Extent.Text -ne '$QueuedDir' -or
    $acl.Arguments[1].Extent.Text -ne '[Security.AccessControl.AccessControlSections]::Access') {
    throw 'Cancel directory must copy only the queued DACL'
}
$poll = $ast.Find({
    param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-GuestRunProgress'
}, $true)
foreach ($access in @('$proc.StartTime', '$proc.Kill()')) {
    $uses = @($poll.Body.FindAll({
        param($n)
        $n -is [System.Management.Automation.Language.MemberExpressionAst] -and $n.Extent.Text -eq $access
    }, $true))
    if (-not $uses.Count) { throw "Missing $access" }
    foreach ($use in $uses) {
        $block = $use
        while ($block.Parent -and $block.Parent -isnot [System.Management.Automation.Language.TryStatementAst]) {
            $block = $block.Parent
        }
        $guard = $block.Parent
        if (-not $guard -or $guard.Body -ne $block -or -not $guard.CatchClauses.Count) {
            throw "Unguarded $access"
        }
        if ($access -eq '$proc.StartTime') { $inspection = $guard }
        elseif ($guard -eq $inspection) { throw 'Kill needs a separate catch before WaitForExit' }
    }
}
# Add-Type helpers are not loaded when parsing the daemon in isolation.
$allowedTypes = @('ordered', 'BridgeFileBoundary', 'ClaudeVMJobObject.NativeJob')
foreach ($node in $ast.FindAll({param($n) $n -is [System.Management.Automation.Language.StringConstantExpressionAst]}, $true)) {
    foreach ($declaration in [regex]::Matches($node.Value, '\bclass\s+([A-Za-z_]\w*)\b')) {
        $allowedTypes += $declaration.Groups[1].Value
    }
}
foreach ($literal in $ast.FindAll({param($n) $n -is [System.Management.Automation.Language.TypeExpressionAst]}, $true)) {
    if ($literal.TypeName.FullName -notin $allowedTypes -and -not $literal.TypeName.GetReflectionType()) {
        throw "Unresolved type $($literal.Extent.Text)"
    }
}
$functions = @{}
foreach ($node in $ast.EndBlock.Statements) {
    if ($node -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
        $functions[$node.Name] = [scriptblock]::Create($node.Extent.Text)
    }
}
$root = $PWD.Path
$PowerGuardPath = Join-Path $root 'power_guard.json'
$script:guardAt = $script:guardChecks = 0
function Test-PowerGuardActive {
    $script:guardChecks++
    return $script:guardAt -eq $script:guardChecks
}
$Utf8NoBom = [Text.UTF8Encoding]::new($false, $true)
$QueuedDir = Join-Path $root 'jobs\queued'
$RunningDir = Join-Path $root 'jobs\running'
$CompletedDir = Join-Path $root 'jobs\completed'
$CancelDir = Join-Path $root 'jobs\cancel'
$StatusPath = Join-Path $root 'status.json'
$LiveJobPath = Join-Path $root 'live_job.json'
$GuestControlRoot = Join-Path $root 'guest'
$GuestWorkspaceRoot = Join-Path $root 'work'
$GuestRunner = 'Guest-RunClaude.ps1'
$GuestEnrollment = @{ runner_script = $GuestRunner }
$GuestHelperBytes = $GuestProfileDir = $StreamCache = $CacheMutex = ''
$ExpectedExitIP = $ExpectedCountry = $TraceUrl = ''
$GatewayEnabled = $RequireRouteProof = $false
$VmId = [guid]::Empty
$MaxOutputBytes = 16MB
$DefaultModel = 'opus'
$config = @{ policy = @{ disable_nonessential_traffic = $true; max_api_error_retries = 2 } }
$ProducedJobIdPattern = $JobIdPattern = '^job-\d{8}-\d{6}-[a-f0-9]{8}$'
$devicePattern = '^CON$'
foreach ($dir in @($QueuedDir,$RunningDir,$CompletedDir,$CancelDir,"$GuestControlRoot\bin")) {
    $null = [IO.Directory]::CreateDirectory($dir)
}
[IO.File]::WriteAllText("$GuestControlRoot\bin\$GuestRunner", 'throw "unexpected runner execution"')

function Assert-NoReparsePath {}
function Assert-TrustedPath {}
function Write-DaemonLog { param($Message,$Level) Write-Host "$Level $Message" }
function Write-AtomicJson {
    param($Path,$Object,$Depth=10)
    [IO.File]::WriteAllText($Path, ($Object | ConvertTo-Json -Depth $Depth), $Utf8NoBom)
}
function Read-Json($path) { [IO.File]::ReadAllText($path) | ConvertFrom-Json }
function Get-BridgeVM { @{ State = 'Running' } }
function Get-GatewayPortStates { @{} }
function Read-RouteEvent { @{ Available = $true } }
function Get-VerifiedRoute {}

$script:LastResolvedModel = $null
. $functions['Get-SafeField']
. $functions['Get-ResolvedModel']
. $functions['Get-LastResolvedModel']
$StateDir = $root
$CompletionPath = Join-Path $root 'completion_seq.json'
foreach ($name in @('Read-CompletionJson','Test-CompletionNumber','Initialize-CompletionState',
                    'Reserve-CompletionSequence','Commit-CompletionSequence')) { . $functions[$name] }
Initialize-CompletionState
. $functions['Update-Heartbeat']
Update-Heartbeat
$status = Read-Json $StatusPath
if ($status.default_model -cne 'opus' -or $null -ne $status.last_resolved_model) { throw 'Cold model status' }
if ($null -ne $status.active_job_progress -or $null -ne $status.official_quota) { throw 'Cold heartbeat' }
. $functions['Test-QueueId']
. $functions['Write-JobResult']
. $functions['Recover-OrphanedRunningJobs']
$orphan = 'job-20261215-123456-deadbeef'
$stray = 'job-20261215-123456-deadbee1'
$preserved = 'job-20261215-123456-deadbee2'
$pending = 'job-20261215-123456-deadbee3'
[IO.File]::WriteAllText("$RunningDir\$orphan.json", '{"model":"sonnet"}')
foreach ($key in @($preserved, $pending)) {
    [IO.File]::WriteAllText("$RunningDir\$key.json", '{}')
    $null = [IO.Directory]::CreateDirectory("$CompletedDir\$key")
}
[IO.File]::WriteAllText("$CompletedDir\$preserved\result.json", '{"state":"completed"}')
[IO.File]::WriteAllText("$CompletedDir\$pending\result.json", '{}')
foreach ($key in @($orphan, $stray, $preserved, $pending, 'invalid id')) {
    [IO.File]::WriteAllText("$RunningDir\$key.progress.json", '{}')
}
Write-AtomicJson "$CompletedDir\$preserved\result.json" @{ state = 'completed'; resolved_model = 'claude-sonnet-4-6' }
Write-AtomicJson "$CompletedDir\$pending\result.json" @{ resolved_model = 'invalid model' }
if ((Get-LastResolvedModel) -cne 'claude-sonnet-4-6') { throw 'Seed from valid result' }
Write-AtomicJson $LiveJobPath @{ active = $true; job_id = $orphan; mode = 'code'; stream_frames_seen = 5 }
Recover-OrphanedRunningJobs
$tracked = Read-Json $LiveJobPath
if ($tracked.active -or $tracked.stage -ne 'finished' -or $tracked.terminal_state -ne 'error' -or
    $tracked.job_id -ne $orphan -or $tracked.stream_frames_seen -ne 5 -or -not $tracked.finished_at) {
    throw 'Orphan tracker recovery'
}
[IO.File]::WriteAllText("$RunningDir\$preserved.json", '{}')
Write-AtomicJson $LiveJobPath @{ active = $true; job_id = $preserved }
Recover-OrphanedRunningJobs
$tracked = Read-Json $LiveJobPath
if ($tracked.active -or $tracked.terminal_state -ne 'completed' -or $tracked.stage -ne 'finished' -or
    $tracked.job_id -ne $preserved -or -not $tracked.finished_at) { throw 'Preserved result tracker recovery' }
foreach ($key in @($orphan, $stray, $preserved)) {
    if ([IO.File]::Exists("$RunningDir\$key.progress.json")) { throw "Stale progress for $key" }
}
if ((Read-Json "$CompletedDir\$preserved\result.json").state -ne 'completed' -or
    [IO.File]::Exists("$RunningDir\$preserved.json") -or
    -not [IO.File]::Exists("$RunningDir\$pending.json") -or
    -not [IO.File]::Exists("$RunningDir\$pending.progress.json") -or
    -not [IO.File]::Exists("$RunningDir\invalid id.progress.json")) { throw 'Unsafe orphan cleanup' }
. $functions['Clear-StaleAtomicTemps']
$StatusTempDir = Join-Path $root 'temps'
$null = [IO.Directory]::CreateDirectory($StatusTempDir)
$now = [DateTime]::UtcNow
$stale = "$StatusTempDir\$orphan.progress.json.$([guid]::NewGuid().ToString('N')).tmp"
$fresh = "$StatusTempDir\$stray.progress.json.$([guid]::NewGuid().ToString('N')).tmp"
$oldStatus = "$StatusTempDir\status.json.$([guid]::NewGuid().ToString('N')).tmp"
$oldTracker = "$StatusTempDir\live_job.json.$([guid]::NewGuid().ToString('N')).tmp"
foreach ($path in @($stale, $oldStatus, $oldTracker)) {
    [IO.File]::WriteAllText($path, '{}')
    [IO.File]::SetLastWriteTimeUtc($path, $now.AddHours(-2))
}
[IO.File]::WriteAllText($fresh, '{}')
Clear-StaleAtomicTemps $now
if ([IO.File]::Exists($stale) -or [IO.File]::Exists($oldStatus) -or [IO.File]::Exists($oldTracker) -or
    -not [IO.File]::Exists($fresh)) { throw 'Progress temp cleanup' }
$record = Read-Json "$CompletedDir\$orphan\result.json"
if ($record.state -ne 'error' -or $record.model -ne 'sonnet' -or $null -ne $record.official_quota -or
    [IO.File]::Exists("$RunningDir\$orphan.json")) { throw 'Orphan recovery' }
$orphan = 'job-20261215-123456-deadbee4'
Write-JobResult -JobId $orphan -State 'error' -RateLimits @{ source = 'cli' }
$record = Read-Json "$CompletedDir\$orphan\result.json"
if ($record.rate_limits.source -ne 'cli' -or $null -ne $record.official_quota) { throw 'CLI limits without cache' }
if ((Read-Json $LiveJobPath).job_id -ne $preserved) { throw 'Unrelated result replaced tracker' }
$orphan = 'job-20261215-123456-deadbee5'
Write-AtomicJson $LiveJobPath @{ active = $true; job_id = $orphan; live_preview_text = 'draft' }
Write-JobResult -JobId $orphan -State 'error' -ResponseText 'draft' -RawCliMeta @{ diagnostic = 'usage policy' }
if ((Read-Json $LiveJobPath).live_preview_text -cne '') { throw 'Blocked preview' }
foreach ($info in @(@{}, [pscustomobject]@{}, @{ official_usage = @{ used = 7 } }, [pscustomobject]@{ official_usage = @{ used = 7 } })) {
    $script:CachedGuestInfo = $info
    Update-Heartbeat
    $status = Read-Json $StatusPath
    $orphan = 'job-20261215-123456-' + [guid]::NewGuid().ToString('N').Substring(0,8)
    Write-JobResult -JobId $orphan -State 'error' -RateLimits @{ source = 'cli' }
    $record = Read-Json "$CompletedDir\$orphan\result.json"
    $expected = Get-SafeField (Get-SafeField $info 'official_usage') 'used'
    foreach ($usage in @($status.official_quota, $status.official_usage, $record.official_quota)) {
        if ((Get-SafeField $usage 'used') -ne $expected) { throw 'Cached usage' }
    }
}

foreach ($name in @('Invoke-QueuedJob','Start-DetachedGuestRunner','Get-GuestRunProgress',
                    'Remove-CancelRequest','Get-GuestTransfer','Publish-GuestTransfer')) {
    . $functions[$name]
}
function New-ProtectedCapture { if ($case -eq 'early') { throw 'before verification' }; 'capture' }
function Remove-ProtectedCapture {}
function Get-VerifiedJob { [pscustomobject]@{ project_slug = 'demo'; prompt = 'Hello'; effort = 'high' } }
function Ensure-GatewayHealthy {}
function Ensure-VMRunningAndSession { [pscustomobject]@{ State = 'Opened' } }
function Open-DirectSession { $script:reconnects++; [pscustomobject]@{ State = 'Opened' } }
function Close-DirectSession {}
function Clear-GuestRun {
    if ($delayed -and -not [IO.File]::Exists("$run\result.json")) { $script:clearedEarly = $true }
}
function Probe-GuestHealth { [pscustomobject]@{ official_usage = @{ used = 9 } } }
$GuestProbeIntervalSec = $GuestUsageIntervalSec = 60
$credential = [pscredential]::new('test', [Security.SecureString]::new())
Update-Heartbeat -Credential $credential -ForceGuestProbe
if ((Read-Json $StatusPath).official_quota.used -ne 9) { throw 'Fresh usage' }
Update-Heartbeat -Credential $credential -RefreshRequest @{ Stamp = 'manual' }
if ((Read-Json $StatusPath).quota_refresh_ack.state -ne 'sampled') { throw 'Manual refresh' }

function Resolve-TransferPath($base,$relative) { Join-Path $base $relative }
function Send-GuestFile {
    param($Session,$Path,$Bytes,$OnWaitTick)
    $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Path))
    [IO.File]::WriteAllBytes($Path,$Bytes)
}
# Run the real remoting blocks locally. Only simulate the wrapper process and its files.
function Invoke-DirectCommand {
    param($Session,$TimeoutMs,$OnWaitTick,$ArgumentList,$ScriptBlock)
    & $ScriptBlock @ArgumentList
}
function Invoke-CimMethod {
    param($ClassName,$MethodName,$Arguments)
    if ($ClassName -ne 'Win32_Process' -or $MethodName -ne 'Create' -or
        $Arguments.CommandLine -notmatch '-EncodedCommand ') { throw 'Unexpected launch' }
    $script:launches++
    if ($case -eq 'empty') {
        Write-AtomicJson "$run\runner-wrapper.pid.json" @{ pid = 900001 }
    } elseif (-not $delayed) {
        Write-AtomicJson "$run\progress.json" $fixture
        [IO.File]::WriteAllText("$run\partial-response.txt", 'draft')
    }
    [pscustomobject]@{ ReturnValue = 0; ProcessId = 900001 }
}
function Get-Process {
    param($Id,$ErrorAction)
    if ($Id -ne 900001 -or -not $script:alive) { return }
    $proc = [pscustomobject]@{
        ProcessName = 'powershell'; StartTime = $startedAt; HasExited = $false; Handle = 1
    }
    # A confirmed launch that exits before the first poll has no startup grace.
    if ($case -eq 'empty') { $script:alive = $false }
    if ($case -eq 'nullStart' -and $script:polls -eq 0) { $proc.StartTime = $null }
    if ($case -eq 'inaccessible') {
        $proc | Add-Member ScriptProperty StartTime { throw 'Access denied' } -Force
    }
    if ($case -eq 'exitDuringKill') {
        $proc | Add-Member ScriptMethod Kill { $script:killed = $true; throw 'Already exited' }
        $proc | Add-Member ScriptMethod WaitForExit { $script:waited = $args[0]; return $true }
    }
    $proc | Add-Member ScriptMethod Dispose { $script:disposed = $true } -PassThru
}
function Start-Sleep {
    param($Seconds)
    if ($Seconds -eq 1) { return }
    $script:polls++
    if ($delayed -and $script:polls -eq 1) {
        if ($wrapperPid -ne 900001 -or $wrapperTicks -ne 0 -or $script:clearedEarly -or
            [IO.File]::Exists("$run\runner-wrapper.pid.json")) { throw 'Missing startup grace' }
        $script:alive = $true
        Write-AtomicJson "$run\runner-wrapper.pid.json" @{ pid = 900001; start_ticks = $startedAt.Ticks }
        Write-AtomicJson "$run\progress.json" $fixture
        [IO.File]::WriteAllText("$run\partial-response.txt", 'draft')
        return
    }
    if ($script:polls -gt (1 + [int]$delayed)) { throw 'Unexpected poll retry' }
    $live = Read-Json "$RunningDir\$id.progress.json"
    if ($live.partial_response_text -ne 'draft' -or $live.rate_limits.source -ne 'progress') { throw 'Live file' }
    $tracker = Read-Json $LiveJobPath
    $heartbeat = (Read-Json $StatusPath).active_job_progress
    if ((Read-Json $StatusPath).last_resolved_model -cne $fixture.resolved_model -or
        $tracker.resolved_model -cne $fixture.resolved_model -or
        $live.resolved_model -cne $fixture.resolved_model) { throw 'Running model' }
    if (-not $tracker.active -or $tracker.schema_version -ne 1 -or $tracker.stage -ne 'running' -or
        $tracker.job_id -ne $id -or $tracker.session_id -ne $fixture.session_id -or -not $tracker.started_at -or
        $tracker.cancel_requested -or $tracker.model -ne 'opus') { throw 'Active tracker' }
    foreach ($path in @($LiveJobPath, $StatusPath)) {
        if ([IO.File]::ReadAllText($path) -match 'PSComputerName|"prompt"|Hello') { throw 'Tracker leaked metadata' }
    }
    foreach ($sample in @($tracker, $live)) {
        foreach ($key in @('phase','stream_frames_seen','last_stream_at','thinking_blocks_seen','active_tool',
                           'active_tool_target','tool_stream_bytes','live_preview_kind','live_preview_text')) {
            if ($sample.$key -cne $fixture[$key]) { throw "Tracker stream field $key" }
        }
        if ($sample.workspace_files.Count -ne 1 -or $sample.workspace_files[0].path -ne 'out.txt' -or
            $sample.workspace_files[0].size_bytes -ne 9 -or $sample.recent_events.Count -ne 1 -or
            $sample.recent_events[0].summary -ne 'Write out.txt') { throw 'Tracker arrays' }
    }
    foreach ($key in @('phase','stream_frames_seen','last_stream_at','active_tool','active_tool_target',
                       'tool_stream_bytes','cancel_requested','mode','project_slug','effort')) {
        if ($heartbeat.$key -cne $tracker.$key) { throw "Heartbeat field $key" }
    }
    if ($heartbeat.mode -ne 'ask' -or $heartbeat.project_slug -ne 'demo' -or $heartbeat.effort -ne 'high' -or
        $heartbeat.workspace_file_count -ne 1 -or $heartbeat.PSObject.Properties['live_preview_text'] -or
        $heartbeat.PSObject.Properties['workspace_files']) { throw 'Heartbeat summary' }
    foreach ($key in $fixture.Keys) {
        if ($key -in @('rate_limits','workspace_files','recent_events','live_preview_kind','live_preview_text',
                       'thinking_blocks_seen')) { continue }
        if ($script:ActiveJobProgress[$key] -cne $fixture[$key]) { throw "Missing progress field $key" }
        if ($fixture[$key] -is [int] -and $script:ActiveJobProgress[$key] -isnot [long]) { throw "Non-long $key" }
    }
    if (-not $delayed) { $session.State = 'Broken' }
    if ($case -eq 'cancel') { [IO.File]::WriteAllText("$CancelDir\$id.json", '{}') }
    if ($case -eq 'salvage') {
        $script:alive = $false
        $workspace = Join-Path $GuestWorkspaceRoot 'demo'
        $null = [IO.Directory]::CreateDirectory($workspace)
        @{} | Export-Clixml -LiteralPath "$run\workspace-before.clixml"
        [IO.File]::WriteAllText("$workspace\saved.txt", 'saved')
    } else {
        $reply = @{ job_id = $id; state = 'completed'; response_text = 'done'; session_id = $fixture.session_id
                    raw_cli_meta = @{ rate_limits = @{ source = 'nested' } } }
        if ($case -eq 'cancel') { $reply = @{ job_id = $id; state = 'cancelled' } }
        if ($case -eq 'completed') { $reply.resolved_model = 'claude-opus-5-6' }
        if ($case -eq 'top') { $reply.resolved_model = 'invalid model'; $reply.rate_limits = @{ source = 'top' } }
        Write-AtomicJson "$run\result.json" $reply
    }
}

$startedAt = [DateTime]::UtcNow
$index = 0
foreach ($case in @('completed','top','cancel','salvage','empty','early','miss','nullStart','guard')) {
    $index++
    $id = "job-20261215-123456-abcde00$index"
    $run = Join-Path $GuestControlRoot "runs\$id"
    $fixture = @{
        job_id = $id; pid = 123; state = 'running'; updated_at = '2026-12-15T12:34:56Z'
        elapsed_ms = 3456; session_id = '12acde78-a02b-4e34-8bed-e8a5f1b64aba'; turns_seen = 2
        last_event_type = 'tool'; last_tool = 'Write'; partial_chars = 5; api_retry_count = 0
        phase = 'writing_file'; stream_frames_seen = 67; last_stream_at = '2026-12-15T12:34:56Z'
        thinking_blocks_seen = 1; active_tool = 'Write'; active_tool_target = 'out.txt'; tool_stream_bytes = 37
        live_preview_kind = 'tool_write'; live_preview_text = 'streamed'
        workspace_files = @(@{ path = 'out.txt'; size_bytes = 9; updated_at = '2026-12-15T12:34:56Z'; PSComputerName = 'vm' })
        recent_events = @(@{ kind = 'tool'; at_ms = 100; summary = 'Write out.txt'; PSComputerName = 'vm' })
        resolved_model = 'claude-opus-5-5'
        rate_limits = @{ source = 'progress' }
    }
    $script:polls = $script:reconnects = $script:launches = 0
    $delayed = $case -in @('miss','nullStart')
    $script:clearedEarly = $false
    $script:alive = $case -ne 'miss'
    [IO.File]::WriteAllText("$QueuedDir\$id.json", '{}')
    if ($case -eq 'guard') {
        $script:guardChecks = 0
        $script:guardAt = 1
        $null = Invoke-QueuedJob -QueuedFile (Get-Item -LiteralPath "$QueuedDir\$id.json")
        if (-not [IO.File]::Exists("$QueuedDir\$id.json")) { throw 'Claim during maintenance' }
        $script:guardChecks = 0
        $script:guardAt = 2
    }
    $null = Invoke-QueuedJob -QueuedFile (Get-Item -LiteralPath "$QueuedDir\$id.json")
    $result = Read-Json "$CompletedDir\$id\result.json"
    $finished = Read-Json $LiveJobPath
    if ($finished.active -or $finished.job_id -ne $id -or $finished.stage -ne 'finished' -or
        $finished.terminal_state -ne $result.state -or -not $finished.finished_at -or
        $finished.active_tool -or $finished.active_tool_target -or $finished.tool_stream_bytes -or
        $null -ne $script:LastLiveJobSnapshot) { throw "Terminal tracker for $case" }
    if ([IO.File]::Exists("$RunningDir\$id.json") -or [IO.File]::Exists("$RunningDir\$id.progress.json")) {
        throw "Running files left for $case"
    }
    if ($case -eq 'guard') {
        if ($result.state -ne 'cancelled' -or $script:launches) { throw 'Guarded claim launched runner' }
        continue
    }
    if ($case -eq 'early') {
        if ($result.state -ne 'error' -or $script:launches) { throw 'Early failure' }
        continue
    }
    if ($script:launches -ne 1) { throw "Launch count for $case" }
    if ($case -eq 'empty') {
        if ($result.error -notlike '*without result.json*') { throw 'Empty salvage' }
        continue
    }
    $expectedModel = if ($case -eq 'completed') { 'claude-opus-5-6' } else { $fixture.resolved_model }
    if ($finished.resolved_model -cne $expectedModel -or $result.resolved_model -cne $expectedModel -or
        $script:LastResolvedModel -cne $expectedModel) { throw "Terminal model for $case" }
    if ($delayed -and ($script:polls -ne 2 -or $script:clearedEarly)) { throw "Premature cleanup for $case" }
    if ($script:reconnects -ne [int](-not $delayed) -or $result.session_id -ne $fixture.session_id -or
        $result.official_quota.used -ne 9) { throw "Reconnect or result for $case" }
    $status = Read-Json $StatusPath
    if ($status.active_job_progress.turns_seen -ne 2) { throw 'Missing heartbeat progress' }
    if ($finished.stream_frames_seen -ne 67 -or $finished.recent_events[0].summary -ne 'Write out.txt' -or
        $finished.live_preview_kind -ne 'text' -or $finished.live_preview_text -ne $result.response_text -or
        $finished.cancel_requested -ne ($case -eq 'cancel') -or $finished.phase -ne $result.state) {
        throw "Terminal preview for $case"
    }
    if ($case -eq 'salvage' -and ($finished.workspace_files.Count -ne 1 -or
        $finished.workspace_files[0].path -ne 'saved.txt' -or $finished.workspace_files[0].size_bytes -ne 5 -or
        -not $finished.workspace_files[0].updated_at)) { throw 'Final exported metadata' }
    if ($case -in @('completed','top','miss','nullStart')) {
        $source = if ($case -eq 'top') { 'top' } else { 'nested' }
        if ($result.state -ne 'completed' -or $result.rate_limits.source -ne $source -or
            $result.response_text -ne 'done') { throw "Completed result for $case" }
    } else {
        if ($result.response_text -ne 'draft' -or $result.rate_limits.source -ne 'progress') { throw "Partial $case" }
        if ($case -eq 'cancel') {
            if ($result.state -ne 'cancelled' -or [IO.File]::ReadAllText("$run\cancel.request") -ne '1' -or
                [IO.File]::Exists("$CancelDir\$id.json")) { throw 'Cancel forwarding' }
        } elseif ($result.state -ne 'error' -or $result.error -notlike '*without result.json*' -or
                  $result.changed_files[0] -ne 'saved.txt' -or
                  [IO.File]::ReadAllText("$CompletedDir\$id\outputs\saved.txt") -ne 'saved') { throw 'Salvage' }
    }
}
foreach ($case in @('inaccessible','exitDuringKill')) {
    $script:alive = $true
    $script:disposed = $script:killed = $false
    $script:waited = 0
    $sample = Get-GuestRunProgress $null $GuestControlRoot 900001 $startedAt.Ticks -StopWrapper
    if ($sample.Ready -or $sample.Alive -or -not $script:disposed) { throw "Process inspection for $case" }
    if ($case -eq 'exitDuringKill' -and (-not $script:killed -or $script:waited -ne 3000)) {
        throw 'Failure to kill must still wait for exit'
    }
}
'strict checks passed'
"""


if __name__ == "__main__":
    unittest.main()
