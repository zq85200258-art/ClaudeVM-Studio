import json
import os
import unittest
from os import utime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from uuid import uuid4

from backend.adapters.bridge import BridgeAdapter, _summary, bridge_snapshot, percent, render_bridge, safe_last_error
from bridge import mcp_server as mcp
from backend.common import ROOT, BackendError, atomic_json, iso_utc, read_json, reject_reparse_chain


JOB = "job-20261216-020000-a1b2c3d4"
OTHER = "job-20261216-020001-00000002"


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

    def test_live_job_projects_only_safe_fields_and_bounds_lists_and_preview(self):
        status = self.put("status_file", {"heartbeat_at": self.now, "prompt": "excluded-marker"})
        bad_paths = ("", ".", "..", "/x", "dir/../x", r"..\x", "C:/x", "x:y", "a\0b", "a\x85b",
                     "con.txt", "x" * 261, r"\\server\share\x", None)
        files = [{"path": path} for path in bad_paths]
        files += [{"path": rf".\docs\{i}.md", "size_bytes": True if not i else i,
                   "updated_at": self.now, "prompt": "excluded-marker"} for i in range(35)]
        events = [{"at_ms": i, "kind": "a" * 40, "summary": "check\n" + "x" * 200} for i in range(14)]
        events.extend([{"at_ms": -1, "kind": "bad/name", "summary": "\x00 done \x7f"}, {}, None])
        path = status.with_name("live_job.json")
        raw = {
            "active": True, "job_id": JOB, "stage": "exporting", "mode": "code",
            "project_slug": " tokenizer ", "model": " opus ", "resolved_model": "claude-opus-5-6", "effort": " xhigh ",
            "started_at": self.now - 10, "updated_at": self.now, "finished_at": "bad", "elapsed_ms": 123.75,
            "session_id": " session-1 ", "phase": "writing_file", "turns_seen": True,
            "stream_frames_seen": 45, "last_stream_at": self.now, "thinking_blocks_seen": -1,
            "active_tool": " Write ", "active_tool_target": "C:\\private\\docs\\guide.md\0",
            "tool_stream_bytes": 20, "partial_chars": 15, "api_retry_count": 2.5, "cancel_requested": 1,
            "live_preview_kind": "tool_write", "live_preview_text": "x" * 4100 + "\r\nA\rB\t\x00\x07\x1f\x7f\x85",
            "workspace_files": files, "recent_events": events, "terminal_state": "completed",
            "error": r"failure C:\private\info", "prompt": "excluded-marker", "extra": "excluded-marker",
        }
        atomic_json(path, raw)
        snap = self.adapter.snapshot()
        self.assertNotIn("excluded-marker", json.dumps(snap))
        self.assertNotIn("excluded-marker", json.dumps(self.adapter.cached_sample))
        self.assertNotIn("private", json.dumps(snap))
        self.assertNotIn("private", json.dumps(self.adapter.cached_sample))
        self.assertEqual(snap["live_job"], {
            "active": True, "job_id": JOB, "stage": "exporting", "mode": "code",
            "project_slug": "tokenizer", "model": "opus", "resolved_model": "claude-opus-5-6", "effort": "xhigh",
            "started_at": iso_utc(self.now - 10), "updated_at": iso_utc(self.now), "finished_at": None,
            "elapsed_ms": 123, "session_id": "session-1", "phase": "writing_file", "turns_seen": 0,
            "stream_frames_seen": 45, "last_stream_at": iso_utc(self.now), "thinking_blocks_seen": 0,
            "active_tool": "Write", "active_tool_target": "guide.md",
            "tool_stream_bytes": 20, "partial_chars": 15, "api_retry_count": 0, "cancel_requested": False,
            "live_preview_kind": "tool_write", "live_preview_text": "x" * 3995 + "\nA\nB\t",
            "workspace_files": [
                {"path": f"docs/{i}.md", "size_bytes": i, "updated_at": iso_utc(self.now)} for i in range(32)
            ],
            "recent_events": [
                {"at_ms": i, "kind": "a" * 32, "summary": "check " + "x" * 154} for i in range(3, 14)
            ] + [{"at_ms": 0, "kind": "event", "summary": "done"}],
            "terminal_state": "", "error": safe_last_error(raw["error"]),
        })
        atomic_json(path, {"job_id": JOB, "terminal_state": "cancelled", "active_tool_target": r"\\host\share\a.txt"})
        finished = self.adapter.snapshot()["live_job"]
        self.assertFalse(finished["active"])
        self.assertEqual(finished["stage"], "finished")
        self.assertEqual(finished["phase"], "cancelled")
        self.assertEqual(finished["terminal_state"], "cancelled")
        self.assertEqual(finished["active_tool_target"], "a.txt")
        path.unlink()
        self.assertIsNone(self.adapter.snapshot()["live_job"])

    def test_active_tool_targets_scrub_paths_before_display_and_caching(self):
        status = self.put("status_file", {"heartbeat_at": self.now})
        for target, expected in [
            (r"\\host", ""), (r"\\host\private-share", ""), ("//host/private-share", ""),
            (r"\\?\UNC\host\private-share", ""), (r"\\host\share\a.txt", "a.txt"),
            (r'cat "C:\Users\Alice\foo.txt"', "cat foo.txt"),
            ("C:\\private\\docs\\guide.md\0", "guide.md"), (r"\\?\C:\Users\Alice\guide.md", "guide.md"),
            ("C:/", ""), (r"C:\..", ""), ("C:/.", ""), ("\\\\?\\C:\\", ""),
            ("/x", "x"), ("/private/dir/guide.md", "guide.md"), ("/private/dir/", "dir"),
            ("/", ""), ("/.", ""), ("/..", ""), ("/private/dir/file:stream", ""),
            ("C:/private/" + "x" * 220, "x" * 200),
        ]:
            with self.subTest(target=target):
                atomic_json(status.with_name("live_job.json"), {
                    "job_id": JOB, "active": True, "active_tool_target": target,
                })
                job = self.adapter.snapshot()["live_job"]
                self.assertEqual(job["active_tool_target"], expected)
                self.assertEqual(self.adapter.cached_sample[4]["active_tool_target"], expected)

    def test_summary_separates_whitespace_and_removes_other_controls(self):
        for code in (*range(32), *range(127, 160)):
            char = chr(code)
            with self.subTest(code=code):
                self.assertEqual(_summary("a" + char + "b"), "a b" if char in "\t\n\v\f\r\x85" else "ab")
        self.assertEqual(_summary("check\n" + "x" * 200), "check " + "x" * 200)
        self.assertEqual(_summary("\x00 done \x7f"), "done")
        self.assert_event_summaries([("Read C:/Users/Alice\x00/private/a.md", "Read a.md")])

    def assert_event_summaries(self, cases):
        job = {
            "job_id": JOB, "active": True,
            "recent_events": [{"summary": source} for source, _ in cases],
        }
        status = self.put("status_file", {"heartbeat_at": self.now, "active_job_progress": job})
        atomic_json(status.with_name("live_job.json"), job)
        live = self.adapter.snapshot()["live_job"]
        cached = self.adapter.cached_sample
        expected = [summary for _, summary in cases if summary is not None]
        for source, record in (("snapshot", live), ("cached job", cached[4]),
                               ("cached progress", cached[0]["active_job_progress"])):
            with self.subTest(source=source):
                self.assertEqual([event["summary"] for event in record["recent_events"]], expected)

    def test_recent_events_reduce_guest_paths_before_truncation(self):
        self.assert_event_summaries([
            ("Glob C:/guest-work/workspace/demo-project", "Glob demo-project"),
            (r"Read C:\Users\Guest\secret\notes.md", "Read notes.md"),
            ("Glob C:/guest-work/demo-project/", "Glob demo-project"),
            (r"Write d:\guest-work/docs\guide.md", "Write guide.md"),
            ('Read "C:/Program Files/App/config.json"', "Read config.json"),
            (r"Write 'D:\Work Dir\out.md'", "Write out.md"),
            ("Read `C:/Work Dir/readme.md`", "Read readme.md"),
            (r"Read C:guest-work\docs\notes.md", "Read notes.md"),
            ("Read C:guest-work/notes.md", "Read notes.md"),
            (r"Read \\host\share\dir\a.txt", "Read a.txt"),
            (r'Copy "\\host\share\Work Dir\my file.md" to D:/out/b.md', "Copy my file.md to b.md"),
            ("Read C:/" + "guest-work/" * 20 + "end.txt", "Read end.txt"),
        ])

    def test_recent_events_scrub_device_drives_and_unc_namespaces(self):
        self.assert_event_summaries([
            (r"Read \\?\C:\Users\Alice\private\file.md", "Read file.md"),
            (r"Read \\.\C:\Users\Alice\private\file.md", "Read file.md"),
            ("Read //?/C:/Users/Alice/private/file.md", "Read file.md"),
            (r"Read \?\C:\Users\Alice\file.md", "Read file.md"),
            ("Read \\\\?\\C:\\", "Read"),
            (r"Read \\?\UNC\fileserver\share\dir\file.md", "Read file.md"),
            (r"Read \\?\UNC\host\private-share", "Read"),
            (r"Read \\.\unc\host", "Read"),
            (r"Read //?/UnC/fileserver\\share/dir\file.md", "Read file.md"),
            (r'Read "\\?/uNC/host\private-share/"', "Read"),
            (r"Read //./unc/fileserver//private-share/", "Read"),
            (r'Read "\\.\C:\Users\Alice Smith\file.md"', "Read file.md"),
        ])

    def test_recent_events_distinguish_quoted_paths_from_commands(self):
        self.assert_event_summaries([
            ('Read "C:\\Users\\O\'Brien\\private\\file.md"', "Read file.md"),
            ("""Read 'C:/Work "Dir"/foo,bar; (1).md:Zone.Identifier'""", "Read foo,bar; (1).md"),
            ("Read `C:/Work Dir/O'Brien/file.md`", "Read file.md"),
            ('Read path="C:/Program Files/App/config.json"', "Read path=config.json"),
            ('Read "C:Work Dir/file name.md"', "Read file name.md"),
            ('Read "C:/.."', "Read"),
            ('Bash "C:/bin/run.cmd --quiet"', 'Bash "run.cmd --quiet"'),
            (r"Bash 'C:/bin/run.cmd \\host\share\a.txt'", "Bash 'run.cmd a.txt'"),
            ('Bash `C:/bin/run.cmd http://example.test/a`', 'Bash `run.cmd http://example.test/a`'),
            ("Bash \"cat 'C:/Work Dir/a.txt' --verbose\"", 'Bash "cat a.txt --verbose"'),
        ])

    def test_recent_events_scrub_each_path_in_quoted_commands(self):
        self.assert_event_summaries([
            ('Bash "C:/Python312/python.exe C:/Users/Guest/build.py --url http://127.0.0.1:8000/api"',
             'Bash "python.exe build.py --url http://127.0.0.1:8000/api"'),
            ('Bash "C:/Python312/python.exe C:/Users/Guest/build.py --port 127.0.0.1:8000"',
             'Bash "python.exe build.py --port 127.0.0.1:8000"'),
        ])

    def test_recent_events_hide_unc_hosts_and_shares(self):
        self.assert_event_summaries([
            (r"Explore \\fileserver\private-share", "Explore"),
            (r"Ping \\fileserver", "Ping"),
            ("\\\\fileserver\\private-share\\", None),
            (r"Read \\host\share\a.txt", "Read a.txt"),
            ("Read //fileserver/share/docs/spec.md", "Read spec.md"),
            ('Read "//host/share/dir/a.txt"', "Read a.txt"),
            ("//host/share", None),
            ('Explore "//host/share/"', "Explore"),
            ("Read //fileserver/private-share", "Read"),
        ])

    def test_recent_events_handle_unquoted_directories_and_argument_boundaries(self):
        self.assert_event_summaries([
            (r"Read C:\Users\Alice Smith\secret\a.txt", "Read a.txt"),
            (r"Read C:\Users\Alice\foo,bar\secret\report.md", "Read report.md"),
            (r"Read C:\Users\Alice\foo;bar\secret\report.md", "Read report.md"),
            (r"Read C:\Users\O'Brien\secret\report.md", "Read report.md"),
            ("C:/Python312/python.exe C:/Users/Guest/build.py --port 127.0.0.1:8000",
             "python.exe build.py --port 127.0.0.1:8000"),
            ("C:/Python312/python.exe scripts/build.py", "python.exe scripts/build.py"),
            ("Copy C:/work/dir/a.txt to brief/era.md", "Copy a.txt to brief/era.md"),
            ("Read C:/work/a.txt --out=docs/b.md", "Read a.txt --out=docs/b.md"),
            ("Read C:/work/a.txt +docs/b.md", "Read a.txt +docs/b.md"),
            ("Read C:/work/a.txt http://example.test/a", "Read a.txt http://example.test/a"),
            ("Read C:/work/a.txt x:8000/a/b", "Read a.txt x:8000/a/b"),
            ("Read C:/work/a.txt //fileserver/share/b.md", "Read a.txt b.md"),
        ])
        self.assert_event_summaries([
            (f"C:/bin/run.{ext} scripts/build.py", f"run.{ext} scripts/build.py")
            for ext in ("EXE", "cmd", "bat", "com", "ps1", "sh", "py", "js", "mjs", "cjs")
        ])

    def test_recent_events_commit_only_confirmed_space_separated_directories(self):
        self.assert_event_summaries([
            ("Bash cp C:/work/a.txt ./docs/b.md", "Bash cp a.txt ./docs/b.md"),
            ("Bash cp C:/work/a.txt docs/b.md", "Bash cp a.txt docs/b.md"),
            ("Bash cl /IC:/Users/Alice/include /c main.c", "Bash cl /Iinclude /c main.c"),
            ("Read C:/Users/Alice Van Dyke/private/info.txt", "Read info.txt"),
            ("Read C:/Program Files (x86)/App/file.txt", "Read file.txt"),
            ("Read C:/Users/Alice Smith/private/a.txt:42", "Read a.txt:42"),
            ("Read C:/Users/Alice Van Dyke/My Documents/info.txt:42:7,", "Read info.txt:42:7,"),
            ("Read C:/Apps/Python 3.12/Lib/site.py", "Read site.py"),
        ])
        cached = json.dumps(self.adapter.cached_sample)
        for marker in ("Alice", "private", "Program Files", "C:/"):
            self.assertNotIn(marker, cached)

    def test_recent_events_stop_at_punctuation_and_preserve_url_queries(self):
        self.assert_event_summaries([
            ("Glob C:/Users/Alice, then read docs/a.md", "Glob Alice, then read docs/a.md"),
            ("Read (C:/Users/Alice) and docs/a.md", "Read (Alice) and docs/a.md"),
            ("Read C:/work/src/ then docs/a.md", "Read src then docs/a.md"),
            ("Read C:/work/src  docs/a.md", "Read src docs/a.md"),
            ("Read C:/work/src ./docs/b.md", "Read src ./docs/b.md"),
            ("Read C:/work/src log.txt docs/b.md", "Read src log.txt docs/b.md"),
            ("Read C:/work/src foo/bar:tag", "Read src foo/bar:tag"),
            ("Read C:/work/src https://example.test/a", "Read src https://example.test/a"),
            ("A: docs/file.txt", "A: docs/file.txt"),
            ("See https://example.test/search?q=a:b/c", "See https://example.test/search?q=a:b/c"),
            ("See https://example.test/path?q=C:/private/x", "See https://example.test/path?q=x"),
        ])

    def test_recent_events_scrub_adjacent_roots_and_unc_switches_on_first_pass(self):
        self.assert_event_summaries([
            ("Bash echo C:/a/x,D:/Users/Alice/secret/y", "Bash echo x,y"),
            ("Bash echo C:/a/x;D:/Users/Alice/secret/y", "Bash echo x;y"),
            ("Bash echo C:/a/x+D:Users/Alice/secret/y", "Bash echo x+y"),
            (r"Bash cl /I\\server\private\inc", "Bash cl /Iinc"),
            ("Bash cl /I//server/private/inc", "Bash cl /Iinc"),
            (r"Bash cl /I\\server\private-share", "Bash cl /I"),
            ('Bash copy "C:/a.txt"+//srv/private/b.txt', "Bash copy a.txt+b.txt"),
            ("Read path=//host/private-share/file.txt", "Read path=file.txt"),
            ("Read C:/a/x,//srv/private/y;//srv/private/z", "Read x,y;z"),
            (r"Read C:\Users\Alice\foo,bar\secret\report.md", "Read report.md"),
        ])
        cached = json.dumps(self.adapter.cached_sample)
        for marker in ("Alice", "secret", "private", "server", "srv"):
            self.assertNotIn(marker, cached)

    def test_recent_events_keep_switches_concatenation_and_balanced_brackets(self):
        self.assert_event_summaries([
            (r"cmd /IC:\Users\Alice\a.md", "cmd /Ia.md"),
            ("gcc -IC:/Users/Alice/include/foo.h", "gcc -Ifoo.h"),
            (r"cmd --out\\?\C:\Users\Alice\a.md", "cmd --outa.md"),
            (r"Read \??\C:\Users\Alice\a.md", "Read a.md"),
            (r"copy C:\one\x+D:\Users\Alice\y", "copy x+y"),
            (r"copy C:\one\x+\\?\D:\Users\Bob\y+//host/share/z", "copy x+y+z"),
            (r"Read C:\Users\Alice\c++\main.cpp", "Read main.cpp"),
            ("Read C:/dir/report(1)", "Read report(1)"),
            ("Read [C:/dir/report[1]];", "Read [report[1]];"),
            ("Read {C:/dir/report{1}},", "Read {report{1}},"),
            ("Read C:/dir/report.md';", "Read report.md';"),
        ])

    def test_recent_events_drop_empty_targets_and_preserve_punctuation(self):
        self.assert_event_summaries([
            ("Glob C:/", "Glob"),
            ("Glob C:\\", "Glob"),
            (r"Glob C:\\", "Glob"),
            ("Glob C:/..   then C:/. done", "Glob then done"),
            ("C:/", None),
            (r"C:\..", None),
            ('"C:/"', None),
            ("Read (C:/work/dir/main.py)", "Read (main.py)"),
            ("Glob (C:/work/demo(1)/[draft]/docs/)", "Glob (docs)"),
            ("Read C:/work/dir/main.py:42, C:/work/dir/main.py,", "Read main.py:42, main.py,"),
        ])

    def test_recent_events_preserve_relative_paths_urls_and_colons(self):
        summaries = [
            "Read brief/era_manifesto_and_lyrics.md",
            "Write docs/guide.md",
            "Glob src/**/*.tsx",
            "12:34 phase:running https://example.com/a/b",
            "a:b phase:running",
            "https://example.com/a/b",
            "http://127.0.0.1:8000/test",
            "See /https://example.test/path -http://example.test/path",
        ]
        self.assert_event_summaries([(summary, summary) for summary in summaries])

    def test_recent_events_preserve_colon_and_mid_token_double_slashes(self):
        summaries = [
            "Step A: 12:34", "Read ../doc/a: file", "GET http://x:8000/a/b", "curl x:8000/a/b",
            "See https://example.test/path?q=//cdn/images/x.png", "Read ./src///lib/test.ts",
            "Read ../doc/a:dir/file", r"Read docs\a:dir\file", "Read a//b/c/d", "Read .//src/foo/bar",
            "Read *//src/foo/bar", "Read ?//src/foo/bar",
        ]
        self.assert_event_summaries([(summary, summary) for summary in summaries])

    def test_idle_backfills_latest_completed_job_without_live_file(self):
        self.config["status_file"] = "instance/state/status.json"
        status = self.put("status_file", {"heartbeat_at": self.now})
        self.assertIsNone(self.adapter.snapshot()["live_job"])
        nested = status.parent.parent / "jobs" / "completed"
        latest = self.adapter.root / "jobs" / "completed" / OTHER
        output = latest / "outputs" / "docs" / "draft.md"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"draft")
        response = "x" * 4000 + "\r\nend"
        atomic_json(latest / "result.json", {
            "resolved_model": "claude-opus-5-6[1m]",
            "prompt": "excluded-marker", "response_text": response, "finished_at": self.now,
            "project_slug": "docs", "model": "opus", "effort": "high", "session_id": "session-1",
            "raw_cli_meta": {"duration_ms": 1234, "num_turns": 3, "api_retry_count": 1},
            "changed_files": [r"docs\draft.md", "../result.json", "missing.md", None],
        })
        atomic_json(nested / JOB / "result.json", {"response_text": "older"})
        atomic_json(nested / "job-invalid" / "result.json", {})
        (nested / "job-20261216-020002-00000003" / "result.json").mkdir(parents=True)

        snap = self.adapter.snapshot()
        job = snap["live_job"]
        self.assertFalse(status.with_name("live_job.json").exists())
        self.assertEqual(job["resolved_model"], "claude-opus-5-6[1m]")
        self.assertNotIn("excluded-marker", json.dumps(snap))
        self.assertNotIn("excluded-marker", json.dumps(self.adapter.cached_sample))
        self.assertEqual((job["job_id"], job["active"], job["stage"]), (OTHER, False, "finished"))
        self.assertEqual((job["terminal_state"], job["phase"], job["mode"]), ("completed", "completed", "code"))
        self.assertEqual((job["project_slug"], job["model"], job["effort"], job["session_id"]),
                         ("docs", "opus", "high", "session-1"))
        self.assertEqual(job["finished_at"], iso_utc(self.now))
        self.assertEqual(job["updated_at"], job["finished_at"])
        self.assertEqual((job["elapsed_ms"], job["turns_seen"], job["api_retry_count"]), (1234, 3, 1))
        self.assertEqual(job["partial_chars"], len(response))
        self.assertEqual(job["live_preview_kind"], "text")
        self.assertEqual(job["live_preview_text"], "x" * 3996 + "\nend")
        self.assertEqual(job["workspace_files"], [
            {"path": "docs/draft.md", "size_bytes": 5, "updated_at": None},
            {"path": "missing.md", "size_bytes": 0, "updated_at": None},
        ])

    def test_unknown_terminal_states_fail_and_restricted_jobs_hide_preview_and_session(self):
        status = self.put("status_file", {"heartbeat_at": self.now})
        result = self.adapter.root / "jobs" / "completed" / JOB / "result.json"
        session_id = str(uuid4())
        for path in (result, status.with_name("live_job.json")):
            for state in ("policy_blocked", "account_restricted", "rate_limited", "auth_required", "unknown"):
                with self.subTest(source=path.name, state=state):
                    raw = {"error": "", "session_id": session_id}
                    if path == result:
                        raw.update(state=state, response_text="draft")
                    else:
                        raw.update(job_id=JOB, active=False, terminal_state=state, phase="completed",
                                   live_preview_text="draft", partial_response_text="fallback", partial_chars=5)
                    atomic_json(path, raw)
                    job = self.adapter.snapshot()["live_job"]
                    self.assertEqual(job["terminal_state"], "error")
                    self.assertEqual(job["phase"], "error")
                    if state in ("policy_blocked", "account_restricted"):
                        self.assertEqual(job["live_preview_text"], "")
                        self.assertEqual(job["partial_chars"], 0)
                        self.assertIsNone(job["session_id"])
                        cached = json.dumps(self.adapter.cached_sample)
                        for marker in ("draft", "fallback", session_id):
                            self.assertNotIn(marker, cached)
                    else:
                        self.assertEqual(job["live_preview_text"], "draft")
                        self.assertEqual(job["partial_chars"], 5)
                        self.assertEqual(job["session_id"], session_id)

    def test_restricted_diagnostics_override_generic_errors_before_caching(self):
        status = self.put("status_file", {"heartbeat_at": self.now})
        result = self.adapter.root / "jobs" / "completed" / JOB / "result.json"
        session_id = str(uuid4())
        for path in (result, status.with_name("live_job.json")):
            for diagnostic in (
                {"error": "Usage Policy violation"},
                {"error": "claude.ai/restricted"},
                {"stderr": "account suspended"},
                {"diagnostic": "flagged for cryptanalysis"},
                {"raw_cli_meta": {"stderr": "claude.ai/restricted"}},
                {"raw_cli_meta": {"stderr": "flagged for cryptanalysis"}},
                {"raw_cli_meta": {"diagnostic": "flagged for cryptanalysis"}},
                {"raw_cli_meta": {"error": "Usage Policy violation"}},
            ):
                with self.subTest(source=path.name, diagnostic=diagnostic):
                    atomic_json(path, {
                        "job_id": JOB, "state": "error", "phase": "completed", "active": False,
                        "response_text": "draft", "live_preview_text": "draft", "partial_chars": 5,
                        "partial_response_text": "fallback", "session_id": session_id, **diagnostic,
                    })
                    job = self.adapter.snapshot()["live_job"]
                    self.assertEqual((job["terminal_state"], job["phase"]), ("error", "error"))
                    self.assertEqual((job["live_preview_text"], job["partial_chars"], job["session_id"]),
                                     ("", 0, None))
                    cached = json.dumps(self.adapter.cached_sample)
                    for marker in ("draft", "fallback", session_id):
                        self.assertNotIn(marker, cached)

    def test_render_restricted_job_from_unfiltered_sample_hides_fallback_text(self):
        for state in ("policy_blocked", "account_restricted"):
            with self.subTest(state=state):
                raw = {
                    "job_id": JOB, "terminal_state": state, "phase": "streaming_text",
                    "partial_response_text": "draft", "partial_chars": 5, "session_id": str(uuid4()),
                }
                job = render_bridge(self.config, ({}, [], {}, [], raw), now=self.now)["live_job"]
                self.assertEqual((job["terminal_state"], job["phase"]), ("error", "error"))
                self.assertEqual((job["live_preview_text"], job["partial_chars"], job["session_id"]), ("", 0, None))

    def test_legacy_empty_state_and_canceled_spelling_for_both_sources(self):
        status = self.put("status_file", {"heartbeat_at": self.now})
        result = self.adapter.root / "jobs" / "completed" / JOB / "result.json"
        for path, field in ((result, "state"), (status.with_name("live_job.json"), "terminal_state")):
            for state, error, expected in [
                (None, "", "completed"), ("", "", "completed"), (None, "failure", "error"),
                ("", "failure", "error"), ("canceled", "", "cancelled"),
            ]:
                with self.subTest(source=path.name, state=state, error=error):
                    atomic_json(path, {"job_id": JOB, field: state, "error": error})
                    job = self.adapter.snapshot()["live_job"]
                    self.assertEqual((job["terminal_state"], job["phase"]), (expected, expected))

    def test_idle_history_skips_reparse_points_and_yields_to_live_or_running_jobs(self):
        status = self.put("status_file", {"heartbeat_at": self.now})
        completed = self.adapter.root / "jobs" / "completed"
        outputs = completed / JOB / "outputs"
        outputs.mkdir(parents=True)
        (outputs / "draft.md").write_bytes(b"draft")
        atomic_json(completed / JOB / "result.json", {
            "state": "canceled", "mode": "ask", "changed_files": ["draft.md"],
        })
        atomic_json(completed / OTHER / "result.json", {"state": "timeout"})
        with patch("backend.common.is_reparse", side_effect=lambda path: path in (completed / OTHER, outputs)):
            job = self.adapter.snapshot()["live_job"]
        self.assertEqual((job["job_id"], job["terminal_state"], job["phase"]), (JOB, "cancelled", "cancelled"))
        self.assertEqual(job["mode"], "ask")
        self.assertEqual(job["workspace_files"][0]["size_bytes"], 0)

        job = self.adapter.snapshot()["live_job"]
        self.assertEqual((job["job_id"], job["terminal_state"], job["phase"]), (OTHER, "timeout", "error"))
        with patch("backend.adapters.bridge._latest_completed_job") as history:
            self.put("status_file", {"heartbeat_at": self.now, "active_job_id": JOB})
            self.assertTrue(self.adapter.snapshot()["live_job"]["active"])
            self.put("status_file", {"heartbeat_at": self.now})
            atomic_json(status.with_name("live_job.json"), {"job_id": JOB, "active": False})
            self.assertEqual(self.adapter.snapshot()["live_job"]["job_id"], JOB)
            history.assert_not_called()

    def test_progress_only_replaces_resolved_model_with_a_value(self):
        self.put("status_file", {
            "heartbeat_at": self.now, "active_job_id": JOB,
            "active_job_progress": {"resolved_model": "claude-opus-5-6"},
        })
        progress = self.adapter.root / "jobs" / "running" / f"{JOB}.progress.json"
        for model in (None, "", "claude-sonnet-4-6"):
            with self.subTest(model=model):
                atomic_json(progress, {"job_id": JOB, "resolved_model": model, "turn": 7})
                job = self.adapter.snapshot()["live_job"]
                self.assertEqual(job["resolved_model"], model or "claude-opus-5-6")
                self.assertEqual(job["turns_seen"], 7)

    def test_live_job_legacy_sources_precedence_phase_and_fresh_reads(self):
        status = self.put("status_file", {
            "heartbeat_at": self.now, "active_job_id": JOB, "active_job_stage": "preparing",
            "active_job_progress": {"turn": 3, "partial_chars": 4, "partial_response_text": "older",
                                    "error": r"C:\private\error", "prompt": "excluded-marker"},
            "prompt": "excluded-marker",
        })
        running = self.adapter.root / "jobs" / "running"
        atomic_json(running / f"{JOB}.json", {
            "mode": "ask", "project_slug": "cookie-parser", "model": "sonnet", "effort": "high",
            "created_at": self.now - 12, "prompt": "excluded-marker", "live_preview_text": "excluded-marker",
        })
        progress = running / f"{JOB}.progress.json"
        live = status.with_name("live_job.json")
        for tool, chars, phase in (("Write", 4, "writing_file"), ("Read", 4, "running_tool"),
                                   ("", 4, "streaming_text"), ("", 0, "thinking")):
            with self.subTest(phase=phase):
                atomic_json(progress, {
                    "job_id": JOB, "last_tool": tool, "last_event_type": "content_block_delta",
                    "partial_chars": chars, "partial_response_text": "new\r\ntext", "elapsed_sec": 1.2346,
                    "prompt": "excluded-marker", "active": False,
                })
                snap = self.adapter.snapshot()
                job = snap["live_job"]
                self.assertNotIn("excluded-marker", json.dumps(snap))
                self.assertNotIn("excluded-marker", json.dumps(self.adapter.cached_sample))
                self.assertNotIn("private", json.dumps(snap))
                self.assertTrue(job["active"])
                self.assertEqual(job["job_id"], JOB)
                self.assertEqual(job["stage"], "preparing")
                self.assertEqual(job["mode"], "ask")
                self.assertEqual(job["project_slug"], "cookie-parser")
                self.assertEqual(job["model"], "sonnet")
                self.assertEqual(job["effort"], "high")
                self.assertEqual(job["started_at"], iso_utc(self.now - 12))
                self.assertEqual(job["elapsed_ms"], 1235)
                self.assertEqual(job["turns_seen"], 3)
                self.assertEqual(job["active_tool"], tool)
                self.assertEqual(job["phase"], phase)
                self.assertEqual(job["live_preview_kind"], "text")
                self.assertEqual(job["live_preview_text"], "new\ntext")
                atomic_json(live, {"job_id": OTHER, "prompt": "excluded-marker", "partial_chars": 100})
        sharing = PermissionError("fixture sharing violation")
        sharing.winerror = 32

        def denied(path):
            if path in (progress, live):
                raise sharing
            return read_json(path)

        with patch("backend.adapters.bridge.read_json", side_effect=denied):
            self.assertEqual(self.adapter.snapshot()["live_job"]["live_preview_text"], "older")
        progress.unlink()
        job = self.adapter.snapshot()["live_job"]
        self.assertEqual(job["live_preview_text"], "older")
        self.assertEqual(job["elapsed_ms"], 12000)
        atomic_json(progress, {"job_id": OTHER, "partial_response_text": "wrong"})
        self.assertEqual(self.adapter.snapshot()["live_job"]["live_preview_text"], "older")
        atomic_json(live, {"job_id": JOB, "active": True, "model": "opus", "live_preview_text": "primary"})
        job = self.adapter.snapshot()["live_job"]
        self.assertEqual(job["model"], "opus")
        self.assertEqual(job["project_slug"], "cookie-parser")
        self.assertEqual(job["live_preview_text"], "primary")
        with patch("backend.adapters.bridge.read_json", side_effect=denied):
            self.assertEqual(self.adapter.snapshot()["live_job"]["live_preview_text"], "older")

    def test_live_job_invalid_primary_nested_running_and_root_fallback(self):
        self.config["status_file"] = "instance/state/status.json"
        status = self.put("status_file", {"heartbeat_at": self.now, "active_job_id": JOB})
        atomic_json(status.with_name("live_job.json"), {"job_id": "../invalid", "active": True})
        nested = status.parent.parent / "jobs"
        root = self.adapter.root / "jobs"
        atomic_json(nested / "running" / f"{JOB}.json", {"model": "opus"})
        atomic_json(root / "running" / f"{JOB}.json", {"model": "sonnet"})
        atomic_json(nested / "running" / f"{JOB}.progress.json", {"job_id": OTHER, "turn": 9})
        atomic_json(root / "running" / f"{JOB}.progress.json", {"turn": 2, "elapsed_sec": True})
        atomic_json(root / "cancel" / f"{JOB}.json", {})
        job = self.adapter.snapshot()["live_job"]
        self.assertEqual(job["model"], "opus")
        self.assertEqual(job["turns_seen"], 2)
        self.assertEqual(job["elapsed_ms"], 0)
        self.assertTrue(job["cancel_requested"])

    def test_live_job_terminal_and_preview_defaults(self):
        for terminal, phase in (("completed", "completed"), ("cancelled", "cancelled"),
                                ("network_interrupted", "error"), ("timeout", "error"), ("error", "error")):
            job = bridge_snapshot(self.config, live_job={
                "job_id": JOB, "terminal_state": terminal, "active": 1, "cancel_requested": True,
                "live_preview_text": "", "partial_response_text": "fallback", "live_preview_kind": "invalid",
            })["live_job"]
            self.assertEqual(job["terminal_state"], terminal)
            self.assertEqual(job["phase"], phase)
            self.assertFalse(job["active"])
            self.assertTrue(job["cancel_requested"])
            self.assertEqual(job["live_preview_text"], "")
            self.assertEqual(job["live_preview_kind"], "thinking")
        failed = bridge_snapshot(self.config, live_job={"job_id": JOB, "error": {"unexpected": 1}})["live_job"]
        self.assertEqual(failed["error"], "The bridge reported an error.")
        self.assertEqual(failed["terminal_state"], "error")

    def test_live_job_memory_fallback_and_daemon_clamping(self):
        status = {"heartbeat_at": self.now, "active_job_id": JOB, "active_job_progress": {
            "job_id": OTHER, "mode": "code", "last_tool": "Read",
        }}
        fallback = render_bridge(self.config, (status, [], {}, []), now=self.now)["live_job"]
        self.assertTrue(fallback["active"])
        self.assertEqual(fallback["phase"], "thinking")
        self.assertEqual(fallback["mode"], "")
        self.assertEqual(fallback["model"], self.config["default_model"])
        invalid = {"job_id": "job-123", "active": True}
        self.assertEqual(bridge_snapshot(self.config, status, now=self.now, live_job=invalid)["live_job"], fallback)
        self.assertIsNone(bridge_snapshot(self.config, live_job=invalid)["live_job"])
        raw = {"job_id": JOB, "active": True, "phase": "thinking", "elapsed_ms": float("inf"),
               "workspace_files": {}, "recent_events": 1, "effort": [], "stage": {}, "active_tool": "bad/tool"}
        for change in ({"heartbeat_at": self.now - 91}, {"daemon": "stopped"}, {"daemon": "offline"}, {"daemon": "error"}):
            job = bridge_snapshot(self.config, {**status, **change}, now=self.now, live_job=raw)["live_job"]
            self.assertFalse(job["active"])
            self.assertEqual(job["terminal_state"], "error")
            self.assertEqual(job["phase"], "thinking")
            self.assertEqual(job["elapsed_ms"], 0)
            self.assertEqual(job["active_tool"], "")
        self.config["enabled"] = False
        self.assertIsNone(bridge_snapshot(self.config, status, live_job=raw)["live_job"])
        self.assertIsNone(self.adapter.snapshot()["live_job"])

    def assert_cancel_error(self, code, job_id=None):
        with self.assertRaises(BackendError) as caught:
            self.adapter.cancel_job(job_id)
        self.assertEqual(caught.exception.code, code)

    def test_cancel_job_status_and_live_only_markers_are_immediate_and_atomic(self):
        status = self.put("status_file", {"heartbeat_at": self.now, "active_job_id": JOB})
        self.assert_cancel_error("INVALID_PAYLOAD", "../escape")
        self.assert_cancel_error("NO_ACTIVE_JOB", OTHER)
        self.assertFalse(self.adapter.snapshot()["live_job"]["cancel_requested"])
        cancelled = self.adapter.cancel_job()
        self.assertTrue(cancelled["live_job"]["cancel_requested"])
        marker = self.adapter.root / "jobs" / "cancel" / f"{JOB}.json"
        request = read_json(marker)
        self.assertEqual(request, {"job_id": JOB, "requested_at": request["requested_at"], "source": "studio_ui"})
        self.assertTrue(request["requested_at"].endswith("Z"))
        self.assertEqual(list(marker.parent.glob("*.tmp")), [])
        marker.unlink()
        self.assertFalse(self.adapter.snapshot()["live_job"]["cancel_requested"])
        atomic_json(status, {"heartbeat_at": self.now})
        live = status.with_name("live_job.json")
        atomic_json(live, {"job_id": JOB, "active": True})
        self.assertTrue(self.adapter.cancel_job(JOB)["live_job"]["cancel_requested"])
        atomic_json(live, {"job_id": JOB, "active": False})
        self.assertFalse(self.adapter.snapshot()["live_job"]["cancel_requested"])
        self.assert_cancel_error("NO_ACTIVE_JOB")

    def test_cancel_job_queue_selection_and_stale_daemon(self):
        self.config["status_file"] = "instance/state/status.json"
        status = self.put("status_file", {"heartbeat_at": self.now})
        jobs = status.parent.parent / "jobs"
        atomic_json(jobs / "running" / f"{JOB}.progress.json", {})
        self.assert_cancel_error("NO_ACTIVE_JOB")
        atomic_json(jobs / "running" / f"{JOB}.json", {})
        queued = self.adapter.root / "jobs" / "queued" / f"{OTHER}.json"
        atomic_json(queued, {})
        self.adapter.cancel_job()
        self.assertTrue((jobs / "cancel" / f"{JOB}.json").is_file())
        self.assertFalse((jobs / "cancel" / f"{OTHER}.json").exists())
        atomic_json(jobs / "running" / f"{OTHER}.json", {})
        self.assert_cancel_error("NO_ACTIVE_JOB")
        self.adapter.cancel_job(OTHER)
        marker = jobs / "cancel" / f"{OTHER}.json"
        self.assertEqual(read_json(marker)["job_id"], OTHER)
        marker.unlink()
        atomic_json(status, {"heartbeat_at": self.now - 91, "active_job_id": JOB})
        self.assert_cancel_error("NO_ACTIVE_JOB", JOB)
        self.adapter.cancel_job()
        self.assertTrue(marker.is_file())
        queued.unlink()
        self.assert_cancel_error("NO_ACTIVE_JOB")
        atomic_json(status, {"heartbeat_at": self.now, "daemon": "stopped", "active_job_id": JOB})
        self.assert_cancel_error("NO_ACTIVE_JOB")

    def test_cancel_job_rejects_unsafe_paths_and_maps_write_failures(self):
        self.config["status_file"] = "status.json"
        self.put("status_file", {"heartbeat_at": self.now, "active_job_id": JOB})
        outside = self.base / "jobs"
        outside.mkdir()
        cancel = self.adapter.root / "jobs" / "cancel"
        for exc in (PermissionError(), OSError()):
            with patch("backend.adapters.bridge.atomic_json", side_effect=exc):
                self.assert_cancel_error("CANCEL_FAILED")
        self.assertEqual(list(outside.iterdir()), [])

        def reject_cancel(path):
            if path == cancel:
                raise ValueError("reparse point")
            reject_reparse_chain(path)

        with patch("backend.adapters.bridge.reject_reparse_chain", side_effect=reject_cancel):
            self.assert_cancel_error("CONFIG_INVALID")
        (cancel / f"{JOB}.json").mkdir()
        self.assert_cancel_error("CANCEL_FAILED")
        self.config["status_file"] = "../status.json"
        self.assert_cancel_error("CONFIG_INVALID")
        self.config["enabled"] = False
        self.assert_cancel_error("CONFIG_INVALID")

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
        self.assertEqual(read_json(path), {"version": 1, "sessions": {}, "schema_version": 1,
                                           "reset_seq": 2, "reset_generations": {"*": 2}})

    def test_breaker_reset_and_list_session_reset(self):
        breaker_file = self.put("circuit_breaker_file", {"tripped": True, "until": self.now + 10})
        self.assertTrue(self.adapter.snapshot()["circuit_breaker"]["tripped"])
        self.adapter.reset_breaker()
        self.assertFalse(read_json(breaker_file)["tripped"])
        self.assertEqual(read_json(breaker_file)["cleared_at_seq"], 0)
        sessions_file = self.put("sessions_file", [{"slug": "one", "session_id": "demo-one"}])
        self.adapter.reset_session("one")
        self.assertEqual(read_json(sessions_file)["sessions"], [])
        self.assertEqual(read_json(sessions_file)["reset_generations"], {"one": 1})
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_reset_generation_blocks_delayed_results_in_all_resume_modes(self):
        server = mcp.ClaudeVMBridgeServer(self.adapter.root, cooldown_range=(0, 0), schtasks_enabled=False)
        server._ensure_dirs()
        sid = str(uuid4())
        path = server.state_dir / "sessions.json"
        counter = server.state_dir / "completion_seq.json"

        def complete(mode, reset):
            pending = server.claude_ask("Review the example.", project_slug="demo", wait_sec=0,
                                        resume_session_id=mode)
            job = pending["job_id"]
            descriptor = server.queued_dir / f"{job}.json"
            generation = read_json(descriptor)["reset_generation"]
            previous, last = mcp._read_completion_state(server.state_dir) or (0, None)
            if reset:
                self.adapter.reset_session(reset)
            atomic_json(server.completed_dir / job / "result.json", {
                "job_id": job, "completion_seq": previous + 1, "previous_job_id": last,
                "reset_generation": generation, "state": "completed", "project_slug": "demo",
                "session_id": sid, "finished_at": iso_utc(),
            })
            atomic_json(counter, {"schema_version": 1, "completion_seq": previous + 1,
                                  "last_job_id": job, "pending": None})
            descriptor.unlink()
            server.claude_job_wait(job)
            return generation

        for index, mode in enumerate(("auto", "new", sid, None)):
            with self.subTest(mode=mode):
                server._save_session_id("demo", sid)
                server._save_session_id("sibling", sid)
                self.assertEqual(complete(mode, "*" if mode == sid else "demo"), index)
                saved = read_json(path)
                self.assertNotIn("demo", saved["sessions"])
                self.assertEqual(saved["reset_seq"], index + 1)
                self.assertEqual("sibling" in saved["sessions"], mode != sid)
        self.assertEqual(complete("new", None), 4)
        self.assertEqual(read_json(path)["sessions"]["demo"]["session_id"], sid)
        self.assertEqual(read_json(path)["reset_generations"], {"*": 3, "demo": 4})

    def test_reset_after_interrupted_session_commit(self):
        server = mcp.ClaudeVMBridgeServer(self.adapter.root, schtasks_enabled=False)
        server._ensure_dirs()
        result = {"job_id": JOB, "state": "completed", "project_slug": "demo",
                  "session_id": str(uuid4()), "completion_seq": 1, "reset_generation": 0}
        atomic_json(server.completed_dir / JOB / "result.json", result)
        write = mcp._atomic_write_json

        def stop(path, data):
            if path.name == "settled_jobs.json" and data["pending"] is None:
                raise OSError("interrupted")
            write(path, data)

        with patch.object(mcp, "_atomic_write_json", side_effect=stop), self.assertRaises(OSError):
            server.claude_job_wait(JOB)
        self.adapter.reset_session("demo")
        server.claude_job_cancel(JOB)
        self.assertIsNone(server._resolve_session_id("demo", "auto"))
        self.assertEqual(server._read_ledger()["entries"][0]["session_effect"], "reset")

    def test_breaker_reset_counts_only_published_reservations(self):
        server = mcp.ClaudeVMBridgeServer(self.adapter.root, schtasks_enabled=False)
        server._ensure_dirs()
        cb = self.put("circuit_breaker_file", {"tripped": True})
        counter = server.state_dir / "completion_seq.json"
        head = {"schema_version": 1, "completion_seq": 0, "last_job_id": None,
                "pending": {"job_id": JOB, "completion_seq": 1}}
        atomic_json(counter, head)
        self.adapter.reset_breaker()
        self.assertEqual(read_json(cb)["cleared_at_seq"], 0)
        atomic_json(server.completed_dir / JOB / "result.json",
                    {"job_id": JOB, "state": "policy_blocked", "completion_seq": 1})
        self.adapter.reset_breaker()
        self.assertEqual(read_json(cb)["cleared_at_seq"], 1)
        server.claude_job_status(JOB)
        self.assertFalse(read_json(cb)["tripped"])
        atomic_json(server.completed_dir / OTHER / "result.json", {
            "job_id": OTHER, "state": "account_restricted", "completion_seq": 2, "previous_job_id": JOB,
        })
        atomic_json(counter, dict(head, completion_seq=2, last_job_id=OTHER, pending=None))
        server.claude_job_status(OTHER)
        self.assertTrue(read_json(cb)["tripped"])
        self.adapter.reset_breaker()
        with self.assertRaises(mcp.ToolExecutionError):
            server.claude_job_wait(OTHER)
        self.assertFalse(read_json(cb)["tripped"])
        self.assertEqual(read_json(cb)["cleared_through_seq"], 2)

    def test_invalid_reset_state_preserves_original_files(self):
        sessions = self.put("sessions_file", {"schema_version": 1, "sessions": {}, "reset_seq": True})
        breaker = self.put("circuit_breaker_file", {"tripped": True})
        atomic_json(breaker.parent / "completion_seq.json", {"schema_version": 1, "completion_seq": -1})
        for operation, path in ((lambda: self.adapter.reset_session("*"), sessions),
                                (self.adapter.reset_breaker, breaker)):
            before = path.read_bytes()
            with self.assertRaises(BackendError) as caught:
                operation()
            self.assertEqual(caught.exception.code, "CONFIG_CONFLICT")
            self.assertEqual(path.read_bytes(), before)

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
        for name in ("call_history.json", "client.lock", "completion_seq.json", "settled_jobs.json", "last_call.json"):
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
            ("Guest health probe failed: ECONNRESET", "Guest health probe failed."),
            ("Guest route does not have current matching proof.", "Guest egress route verification failed."),
            ("Configured gateway route is unavailable.", "Guest egress route verification failed."),
            ("Bridge blocked because gateway is manually paused.", "Gateway is manually paused."),
            ("Credential load failed: access denied on C:\\demo\\secret.xml", "VMBus credential load failed."),
            ("Airlock rejected prompt containing restricted token.", "Last job was rejected by the security airlock."),
            ("Airlock rejected cancelled job.", "Last job was rejected by the security airlock."),
            ("Runner could not complete or validate the guest job.", "Last queued job failed."),
            ("Queued job processing failed: exit 1", "Last queued job failed."),
            ("Job timed out after 300 seconds.", "Last queued job timed out."),
            ("claude.exe timed out after 1800s", "Last queued job timed out."),
            ("3 consecutive API connection errors", "API connection interrupted; partial output preserved."),
            ("read ECONNRESET", "API connection interrupted; partial output preserved."),
            ("Job CANCELLED by user", "Job stopped by operator; partial output preserved."),
            ("Job Canceled by user", "Job stopped by operator; partial output preserved."),
            (f"C:\\secret\\{uuid4().hex}", "The bridge reported an error."),
            ({"unexpected": "object"}, "The bridge reported an error."),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(safe_last_error(raw), expected)
                self.assertEqual(safe_last_error(safe_last_error(raw)), expected)
                live_job = bridge_snapshot(self.config, live_job={"job_id": JOB, "error": raw})["live_job"]
                self.assertEqual(live_job["error"], expected)
                status = self.put("status_file", {"heartbeat_at": self.now - 2, "last_error": raw})
                atomic_json(status.with_name("live_job.json"), {"job_id": JOB, "error": raw})
                snapshot = self.adapter.snapshot()
                self.assertEqual(snapshot["last_error"], expected)
                self.assertEqual(snapshot["live_job"]["error"], expected)
                self.assertEqual(self.adapter.cached_sample[0]["last_error"], expected)
                self.assertEqual(self.adapter.cached_sample[4]["error"], expected)
                self.assertNotIn("secret", json.dumps(self.adapter.cached_sample))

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
        self.assertIsNone(snap["live_job"])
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
        self.assertEqual(set(read_json(path)["sessions"]), {"other"})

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
        self.assertEqual(read_json(path)["sessions"], {})
        self.assertEqual(read_json(path)["schema_version"], 1)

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
        self.assertEqual(read_json(path)["sessions"], {})
        self.assertEqual(read_json(path)["schema_version"], 1)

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
        disk_padded = read_json(path)["sessions"]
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
        disk_after = read_json(path)["sessions"]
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
