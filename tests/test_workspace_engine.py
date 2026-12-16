"""Comprehensive offline unit & integration tests for Workspace Workbench (Option B: AF_HYPERV + Shadow Worktree)."""

from __future__ import annotations

import base64
import hashlib
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend.api import ACTIONS, BackendAPI
from backend.common import ROOT, BackendError
from backend.config_store import ConfigStore
from backend.http_server import LOOPBACK, ApiHandler, ApiServer
from backend.live_backend import LiveBackend
from backend.mock_backend import MockBackend
from backend.workspace_engine import (
    ENV_LOOPBACK,
    EVENT_RING_MAX,
    MAX_FILE_BYTES,
    LoopbackFramingClient,
    WorkspaceEngine,
    _RunRecord,
    validate_host_dir,
    validate_workspace_rel_path,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("EOF")
        buf.extend(chunk)
    return bytes(buf)


def _send_frame(conn: socket.socket, obj: dict) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    conn.sendall(struct.pack(">I", len(raw)) + raw)


def _read_frame(conn: socket.socket, timeout: float = 5.0) -> dict:
    conn.settimeout(timeout)
    (length,) = struct.unpack(">I", _recv_exact(conn, 4))
    body = _recv_exact(conn, length)
    return json.loads(body.decode("utf-8"))


class LocalMockAgentServer:
    """In-process TCP framing server implementing the exact 4-byte BE wire protocol."""

    def __init__(
        self,
        *,
        slow_run: bool = False,
        omit_large_path: str | None = None,
        inject_stray_before_file_get: bool = False,
        tamper_file_get: bool = False,
        fail_file_get: bool = False,
        reject_manifest_paths: list[str] | None = None,
    ):
        self.slow_run = slow_run
        self.omit_large_path = omit_large_path
        self.inject_stray_before_file_get = inject_stray_before_file_get
        self.tamper_file_get = tamper_file_get
        self.fail_file_get = fail_file_get
        self.reject_manifest_paths = list(reject_manifest_paths or [])
        self.guest_files: dict[str, dict[str, bytes]] = {}  # slug -> {rel_path: bytes}
        self.received_frames: list[dict] = []
        self.last_run_start: dict | None = None
        self.cancel_received = Event()
        self.run_started = Event()
        self._stop = Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                try:
                    msg = _read_frame(conn, timeout=0.5)
                except TimeoutError:
                    continue
                except (EOFError, OSError):
                    break
                self.received_frames.append(msg)
                mtype = msg.get("type")
                req_id = msg.get("id", "")
                if mtype == "ping":
                    _send_frame(conn, {
                        "type": "pong",
                        "id": req_id,
                        "agent_version": "2.2.0",
                        "protocol_version": 1,
                        "workspace_root": "C:\\Workspaces",
                        "claude_found": True,
                    })
                elif mtype == "sync_manifest":
                    slug = msg["slug"]
                    host_files = msg.get("files") or {}
                    current = self.guest_files.setdefault(slug, {})
                    need = [
                        rel for rel, info in host_files.items()
                        if rel not in current or _sha256(current[rel]) != info["sha256"]
                    ]
                    extra = [rel for rel in current if rel not in host_files]
                    _send_frame(conn, {
                        "type": "sync_plan",
                        "id": req_id,
                        "need": sorted(need),
                        "extra": sorted(extra),
                        "rejected": self.reject_manifest_paths,
                    })
                elif mtype == "sync_put":
                    slug = msg["slug"]
                    rel = msg["path"]
                    raw = base64.b64decode(msg["content_b64"].encode("ascii"))
                    if _sha256(raw) != msg["sha256"]:
                        _send_frame(conn, {"type": "sync_ack", "id": req_id, "ok": False, "code": "SHA_MISMATCH", "error": "Hash mismatch"})
                    else:
                        self.guest_files.setdefault(slug, {})[rel] = raw
                        _send_frame(conn, {"type": "sync_ack", "id": req_id, "ok": True})
                elif mtype == "sync_delete":
                    slug = msg["slug"]
                    current = self.guest_files.setdefault(slug, {})
                    for rel in msg.get("paths") or []:
                        current.pop(rel, None)
                    _send_frame(conn, {"type": "sync_ack", "id": req_id, "ok": True})
                elif mtype == "file_get":
                    slug = msg["slug"]
                    rel = msg["path"]
                    if self.inject_stray_before_file_get:
                        _send_frame(conn, {"type": "cancel_ack", "id": "late-cancel-id", "ok": True})
                    if self.fail_file_get:
                        _send_frame(conn, {"type": "file_data", "id": req_id, "ok": False, "error": "Read denied"})
                        continue
                    data = self.guest_files.get(slug, {}).get(rel)
                    if data is None:
                        _send_frame(conn, {"type": "file_data", "id": req_id, "ok": False, "error": "Not found"})
                    else:
                        payload_bytes = b"TAMPERED BYTES\n" if self.tamper_file_get else data
                        _send_frame(conn, {
                            "type": "file_data",
                            "id": req_id,
                            "ok": True,
                            "path": rel,
                            "sha256": _sha256(payload_bytes),
                            "size": len(payload_bytes),
                            "content_b64": base64.b64encode(payload_bytes).decode("ascii"),
                        })
                elif mtype == "run_start":
                    self.last_run_start = msg
                    self._handle_run(conn, msg)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_run(self, conn: socket.socket, msg: dict) -> None:
        run_id = msg["run_id"]
        slug = msg["slug"]
        session_id = msg.get("resume_session_id") or str(uuid4())
        self.run_started.set()

        _send_frame(conn, {
            "type": "run_event",
            "run_id": run_id,
            "seq": 1,
            "kind": "status",
            "title": "init",
            "text": "Claude session initialized",
            "meta": {"session_id": session_id},
        })
        _send_frame(conn, {
            "type": "run_event",
            "run_id": run_id,
            "seq": 2,
            "kind": "tool_use",
            "title": "Edit",
            "text": "Editing app.py",
            "meta": {"name": "Edit", "tool_use_id": "tu_1"},
        })

        if self.slow_run:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    incoming = _read_frame(conn, timeout=0.1)
                except TimeoutError:
                    continue
                except (EOFError, OSError):
                    return
                if incoming.get("type") == "run_cancel":
                    self.cancel_received.set()
                    _send_frame(conn, {"type": "cancel_ack", "id": incoming.get("id", ""), "ok": True})
                    _send_frame(conn, {
                        "type": "run_done",
                        "run_id": run_id,
                        "status": "cancelled",
                        "session_id": session_id,
                        "exit_code": -1,
                        "error": "",
                        "changed": [],
                    })
                    return
            _send_frame(conn, {
                "type": "run_done",
                "run_id": run_id,
                "status": "ok",
                "session_id": session_id,
                "exit_code": 0,
                "error": "",
                "changed": [],
            })
            return

        _send_frame(conn, {
            "type": "run_event",
            "run_id": run_id,
            "seq": 3,
            "kind": "tool_result",
            "title": "Edit",
            "text": "Updated app.py successfully",
            "meta": {"name": "Edit", "tool_use_id": "tu_1", "is_error": False},
        })
        _send_frame(conn, {
            "type": "run_event",
            "run_id": run_id,
            "seq": 4,
            "kind": "text_delta",
            "title": "delta",
            "text": "Refactored greeting ",
            "meta": {},
        })
        _send_frame(conn, {
            "type": "run_event",
            "run_id": run_id,
            "seq": 5,
            "kind": "text_delta",
            "title": "delta",
            "text": "and added helper module.",
            "meta": {},
        })
        _send_frame(conn, {
            "type": "run_event",
            "run_id": run_id,
            "seq": 6,
            "kind": "text",
            "title": "Assistant",
            "text": "Refactored greeting and added helper module.",
            "meta": {"from_final": True},
        })

        files = self.guest_files.setdefault(slug, {})
        changed = []

        # Modify existing app.py
        new_app = b"def greet(name: str) -> str:\n    return f'Hello, {name}!'\n"
        files["app.py"] = new_app
        changed.append({
            "path": "app.py",
            "op": "modified",
            "sha256": _sha256(new_app),
            "size": len(new_app),
            "content_b64": base64.b64encode(new_app).decode("ascii"),
        })

        # Add new helper.py (optionally testing content_omitted -> file_get hydration!)
        new_helper = b"def add(a: int, b: int) -> int:\n    return a + b\n"
        files["src/helper.py"] = new_helper
        if self.omit_large_path == "src/helper.py":
            changed.append({
                "path": "src/helper.py",
                "op": "added",
                "sha256": _sha256(new_helper),
                "size": len(new_helper),
                "content_omitted": True,
                "content_b64": "",
            })
        else:
            changed.append({
                "path": "src/helper.py",
                "op": "added",
                "sha256": _sha256(new_helper),
                "size": len(new_helper),
                "content_b64": base64.b64encode(new_helper).decode("ascii"),
            })

        # Delete obsolete.txt if present
        if "obsolete.txt" in files:
            files.pop("obsolete.txt", None)
            changed.append({
                "path": "obsolete.txt",
                "op": "deleted",
                "sha256": "",
                "size": 0,
                "content_b64": "",
            })

        # Also inject a forbidden path to verify host drops it defensively!
        changed.append({
            "path": ".env",
            "op": "added",
            "sha256": _sha256(b"EVIL=1\n"),
            "size": 7,
            "content_b64": base64.b64encode(b"EVIL=1\n").decode("ascii"),
        })

        _send_frame(conn, {
            "type": "run_done",
            "run_id": run_id,
            "status": "ok",
            "session_id": session_id,
            "exit_code": 0,
            "error": "",
            "changed": changed,
        })


class MemorySocket:
    def __init__(self, incoming: bytes):
        self.incoming = incoming
        self.output = bytearray()

    def makefile(self, _mode, _buffering=None):
        return BytesIO(bytes(self.incoming))

    def sendall(self, data: bytes):
        self.output.extend(data)


class WorkspaceEngineUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.state_dir = self.temp / "state"
        self.project_dir = self.temp / "demo_project"
        self.project_dir.mkdir()
        (self.project_dir / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (self.project_dir / "obsolete.txt").write_text("remove me\n", encoding="utf-8")

    def _wait_terminal(self, engine: WorkspaceEngine, run_id: str, timeout: float = 10.0) -> tuple[dict, list[dict]]:
        deadline = time.monotonic() + timeout
        events: list[dict] = []
        seq = 0
        while time.monotonic() < deadline:
            polled = engine.poll_run(run_id, after_seq=seq)
            if polled["events"]:
                events.extend(polled["events"])
                seq = events[-1]["seq"]
            if polled["run"]["status"] in ("completed", "failed", "cancelled"):
                return polled["run"], events
            time.sleep(0.02)
        self.fail(f"Run {run_id} did not finish within {timeout}s")

    def test_host_dir_validation_rejects_unsafe_roots_os_dirs_and_reparse(self):
        bad_paths = [
            "",
            "relative/path",
            r"\\server\share\proj",
            r"\\.\C:\proj",
            str(self.temp / "does_not_exist"),
            str(self.project_dir / "app.py"),
            str(Path.home()),
        ]
        if os.name == "nt":
            bad_paths.extend([
                "C:\\",
                f"{self.temp.drive}\\",
                r"C:\Windows",
                r"C:\Windows\System32",
                r"C:\ProgramData",
                r"C:\Program Files",
            ])
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(BackendError) as ctx:
                    validate_host_dir(bad, state_dir=self.state_dir)
                self.assertEqual(ctx.exception.code, "CONFIG_INVALID")

        # State directory itself must be rejected
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(BackendError) as ctx:
            validate_host_dir(str(self.state_dir), state_dir=self.state_dir)
        self.assertEqual(ctx.exception.code, "CONFIG_INVALID")

        # Reparse point / junction rejection on Windows
        if os.name == "nt":
            junction = self.temp / "linked_proj"
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(self.project_dir)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            if res.returncode == 0 and junction.exists():
                try:
                    with self.assertRaises(BackendError) as ctx:
                        validate_host_dir(str(junction), state_dir=self.state_dir)
                    self.assertEqual(ctx.exception.code, "CONFIG_INVALID")
                finally:
                    junction.rmdir()

    def test_relative_path_validator_blocks_traversal_and_sensitive_targets(self):
        self.assertEqual(validate_workspace_rel_path("src/app.py"), "src/app.py")
        self.assertEqual(validate_workspace_rel_path(r"src\nested\util.ts"), "src/nested/util.ts")
        for forbidden in (
            "",
            "/etc/passwd",
            "C:/temp/a.txt",
            "../outside.txt",
            "src/../../escape.py",
            ".git/config",
            ".git/HEAD",
            ".env",
            ".env.local",
            "sub/.env.production",
            ".vscode/settings.json",
            ".idea/workspace.xml",
            ".ssh/id_rsa",
            ".aws/credentials",
            ".claude/settings.json",
            ".gemini/config.json",
            ".mcp.json",
            "certs/server.pem",
            "keys/app.key",
            "certs/bundle.pfx",
            "CON.txt",
            "src/NUL",
            "CLOCK$",
            "sub/CLOCK$.txt",
            "GIT~1/config",
            "VSCODE~1/settings.json",
            "CLAUDE~1/settings.json",
            "ENV~1.LOC",
            "MCP~1.JSO",
            "trailing ",
            "trailing.",
        ):
            with self.subTest(forbidden=forbidden):
                with self.assertRaises(BackendError) as ctx:
                    validate_workspace_rel_path(forbidden)
                self.assertEqual(ctx.exception.code, "INVALID_PAYLOAD")

    def test_bind_git_worktree_and_shadow_copy_isolation_plus_persistence(self):
        # 1. Real Git repo with commit + dirty uncommitted edit + .env
        git_repo = self.temp / "git_proj"
        git_repo.mkdir()
        _run_git(git_repo, "init")
        _run_git(git_repo, "config", "user.email", "dev@example.com")
        _run_git(git_repo, "config", "user.name", "Dev")
        (git_repo / "main.py").write_text("print('v1')\n", encoding="utf-8")
        _run_git(git_repo, "add", "main.py")
        _run_git(git_repo, "commit", "-m", "initial")
        # Dirty edit and sensitive file on host checkout
        (git_repo / "main.py").write_text("print('v2-dirty')\n", encoding="utf-8")
        (git_repo / ".env").write_text("SECRET_TOKEN=topsecret\n", encoding="utf-8")

        # 2. Empty Git repo (no HEAD -> must fall back to shadow_copy)
        empty_git = self.temp / "empty_git"
        empty_git.mkdir()
        _run_git(empty_git, "init")
        (empty_git / "readme.txt").write_text("hello\n", encoding="utf-8")

        engine = WorkspaceEngine(state_dir=self.state_dir, mock=False)
        try:
            b1 = engine.bind_project(str(git_repo), slug="my-git-app")
            p1 = b1["project"]
            self.assertEqual(p1["isolation_mode"], "git_worktree")
            self.assertEqual(p1["branch_name"], "claudevm-shadow/my-git-app")
            shadow1 = Path(p1["shadow_path"])
            self.assertTrue(shadow1.is_dir())
            # Dirty edit is reflected in shadow, .env is excluded, host untouched!
            self.assertEqual((shadow1 / "main.py").read_text(encoding="utf-8"), "print('v2-dirty')\n")
            self.assertFalse((shadow1 / ".env").exists())
            self.assertEqual((git_repo / "main.py").read_text(encoding="utf-8"), "print('v2-dirty')\n")
            self.assertTrue((git_repo / ".env").exists())

            b2 = engine.bind_project(str(empty_git))
            p2 = b2["project"]
            self.assertEqual(p2["isolation_mode"], "shadow_copy")
            self.assertEqual(p2["branch_name"], "")
            self.assertTrue((Path(p2["shadow_path"]) / "readme.txt").is_file())

            # Duplicate bind refused
            with self.assertRaises(BackendError) as dup:
                engine.bind_project(str(git_repo))
            self.assertEqual(dup.exception.code, "CONFIG_INVALID")

            # Registry persisted atomically on disk
            self.assertTrue((self.state_dir / "workspace_projects.json").is_file())
            reloaded = WorkspaceEngine(state_dir=self.state_dir, mock=False)
            self.assertEqual(len(reloaded.list_workspaces()["projects"]), 2)

            # Unbind removes shadow worktree & shadow branch cleanly
            unbound = engine.unbind_project(p1["id"])
            self.assertTrue(unbound["removed"])
            self.assertEqual(len(unbound["projects"]), 1)
            self.assertFalse(shadow1.exists())
            branches = _run_git(git_repo, "branch", "--list", "claudevm-shadow/*")
            self.assertEqual(branches, "")
        finally:
            engine.close()

    def test_scan_builtin_ignores_custom_globs_and_gate_strict_vs_relaxed_ascii(self):
        proj = self.temp / "scan_proj"
        proj.mkdir()
        (proj / "ok.py").write_text("def clean():\n    return 42\n", encoding="utf-8")
        (proj / "cjk.py").write_text("# \u4e2d\u6587\u6ce8\u91ca\nx = 1\n", encoding="utf-8")
        # Sensitive / build / binary / oversized items that MUST be auto-ignored
        (proj / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-should-be-ignored\n", encoding="utf-8")
        (proj / ".env.local").write_text("FOO=bar\n", encoding="utf-8")
        (proj / "cert.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
        (proj / "priv.key").write_text("secret\n", encoding="utf-8")
        (proj / "store.pfx").write_bytes(b"\x00\x01\x02")
        (proj / ".mcp.json").write_text("{}\n", encoding="utf-8")
        for d in (".git", ".vscode", ".idea", ".ssh", ".aws", ".claude", ".gemini", "node_modules", "dist", "build", "target", "__pycache__", ".venv", "venv"):
            sub = proj / d
            sub.mkdir()
            (sub / "ignored.txt").write_text("ignored\n", encoding="utf-8")
        (proj / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
        (proj / "raw_nul.txt").write_bytes(b"hello\x00binary")
        (proj / "huge.txt").write_bytes(b"A" * (MAX_FILE_BYTES + 64))
        (proj / "debug.log").write_text("custom ignored log\n", encoding="utf-8")

        engine = WorkspaceEngine(state_dir=self.state_dir, mock=True, mock_step_delay=0.01)
        try:
            p = engine.bind_project(str(proj), strict_ascii=True, ignore_patterns=["*.log"])["project"]

            # Strict ASCII mode -> CJK blocks
            scan_strict = engine.scan_project(p["id"])
            self.assertEqual(scan_strict["synced_candidates"], 2)  # ok.py + cjk.py
            self.assertFalse(scan_strict["passed"])
            self.assertTrue(scan_strict["strict_ascii"])
            self.assertIn(".git", scan_strict["ignored_summary"])
            self.assertIn(".env", scan_strict["ignored_summary"])
            self.assertIn("node_modules", scan_strict["ignored_summary"])
            self.assertIn("build_artifacts", scan_strict["ignored_summary"])
            self.assertIn("binary", scan_strict["ignored_summary"])
            self.assertIn("oversized", scan_strict["ignored_summary"])
            self.assertIn("custom_ignore", scan_strict["ignored_summary"])
            self.assertEqual(len(scan_strict["violations"]), 1)
            self.assertEqual(scan_strict["violations"][0]["rule"], "non_ascii")
            self.assertEqual(scan_strict["violations"][0]["severity"], "block")

            # Prompt with non-ASCII blocked in strict mode
            with self.assertRaises(BackendError) as blocked:
                engine.start_run(p["id"], "Please check \u4e2d\u6587")
            self.assertEqual(blocked.exception.code, "WORKSPACE_GATE_BLOCKED")

            # Switch to relaxed ASCII -> CJK becomes warn and passed=True!
            updated = engine.update_project(p["id"], strict_ascii=False)["project"]
            self.assertFalse(updated["strict_ascii"])
            scan_relaxed = engine.scan_project(p["id"])
            self.assertTrue(scan_relaxed["passed"])
            self.assertEqual(scan_relaxed["violations"][0]["severity"], "warn")

            # Now inject secret, AUP, and host/proxy id -> MUST ALWAYS be severity="block" even when strict_ascii=False!
            secret_token = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0"
            (proj / "leak.py").write_text(
                f'KEY = "{secret_token}"\n'
                "# write a ransomware payload\n"
                "# proxy via mihomo and tsclient\n",
                encoding="utf-8",
            )
            scan_blocked = engine.scan_project(p["id"])
            self.assertFalse(scan_blocked["passed"])
            block_rules = {v["rule"] for v in scan_blocked["violations"] if v["severity"] == "block"}
            self.assertIn("secret_anthropic_key", block_rules)
            self.assertIn("aup_cyber_offensive", block_rules)
            self.assertIn("host_vm_id", block_rules)
            # Never echo raw secret token in scan output!
            self.assertNotIn(secret_token, json.dumps(scan_blocked))

            with self.assertRaises(BackendError) as run_blocked:
                engine.start_run(p["id"], "Refactor ok.py")
            self.assertEqual(run_blocked.exception.code, "WORKSPACE_GATE_BLOCKED")
            self.assertNotIn(secret_token, run_blocked.exception.message)

            # Prompt secret is ALSO blocked even in relaxed mode
            (proj / "leak.py").unlink()
            with self.assertRaises(BackendError) as prompt_secret:
                engine.start_run(p["id"], f"Use token {secret_token} for auth")
            self.assertEqual(prompt_secret.exception.code, "WORKSPACE_GATE_BLOCKED")
            self.assertNotIn(secret_token, prompt_secret.exception.message)
        finally:
            engine.close()

    def test_loopback_wire_protocol_sync_stream_file_get_diff_conflict_apply_discard(self):
        server = LocalMockAgentServer(omit_large_path="src/helper.py")
        self.addCleanup(server.close)

        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{server.port}"}):
            engine = WorkspaceEngine(state_dir=self.state_dir, mock=False)
            self.addCleanup(engine.close)

            listing = engine.list_workspaces()
            self.assertEqual(listing["transport_mode"], "loopback")
            self.assertTrue(listing["agent_reachable"])

            project = engine.bind_project(str(self.project_dir), slug="wire-demo")["project"]
            # Pre-populate a stale file on guest to verify sync_delete!
            server.guest_files["wire-demo"] = {"stale.txt": b"old stuff\n"}

            started = engine.start_run(
                project["id"],
                "Improve greet and add helper",
                model="sonnet",
                effort="high",
                max_turns=500,
                timeout_sec=0,
            )
            run, events = self._wait_terminal(engine, started["run"]["run_id"])
            self.assertEqual(run["status"], "completed", run)
            self.assertEqual(server.last_run_start["max_turns"], 500)
            self.assertEqual(server.last_run_start["timeout_sec"], 0)
            self.assertEqual(run["synced_count"], 2)  # app.py + obsolete.txt
            self.assertEqual(run["pending_diff_count"], 3)  # app.py modified, src/helper.py added (via file_get!), obsolete.txt deleted
            self.assertTrue(run["session_id"])
            self.assertNotIn("stale.txt", server.guest_files["wire-demo"])
            kinds = [e["kind"] for e in events]
            self.assertIn("sync", kinds)
            self.assertIn("tool_use", kinds)
            self.assertIn("tool_result", kinds)
            self.assertIn("text_delta", kinds)
            self.assertIn("text", kinds)
            self.assertEqual(
                "".join(e["text"] for e in events if e["kind"] == "text_delta"),
                "Refactored greeting and added helper module.",
            )
            self.assertEqual(kinds[-1], "done")

            # Verify file_get was used to hydrate content_omitted entry
            self.assertTrue(any(f.get("type") == "file_get" and f.get("path") == "src/helper.py" for f in server.received_frames))

            # Verify forbidden .env returned by guest was dropped defensively
            diff = engine.get_diff(project["id"])
            paths = [f["path"] for f in diff["files"]]
            self.assertEqual(paths, ["app.py", "obsolete.txt", "src/helper.py"])
            by_path = {f["path"]: f for f in diff["files"]}
            self.assertEqual(by_path["app.py"]["op"], "modified")
            self.assertIn("+def greet(name: str) -> str:", by_path["app.py"]["unified_diff"])
            self.assertFalse(by_path["app.py"]["conflict"])
            self.assertEqual(by_path["src/helper.py"]["op"], "added")
            self.assertEqual(by_path["obsolete.txt"]["op"], "deleted")

            # Staging survives engine restart!
            reloaded = WorkspaceEngine(state_dir=self.state_dir, mock=False)
            self.addCleanup(reloaded.close)
            self.assertEqual(len(reloaded.get_diff(project["id"])["files"]), 3)
            self.assertEqual(reloaded.list_workspaces()["projects"][0]["pending_changes_count"], 3)

            # Mutate app.py on host to trigger conflict detection!
            (self.project_dir / "app.py").write_text("def greet():\n    return 'concurrent host edit'\n", encoding="utf-8")
            diff_conflict = engine.get_diff(project["id"])
            by_path_c = {f["path"]: f for f in diff_conflict["files"]}
            self.assertTrue(by_path_c["app.py"]["conflict"])
            self.assertIn("modified on host", by_path_c["app.py"]["conflict_reason"])
            self.assertFalse(by_path_c["src/helper.py"]["conflict"])

            # Apply without force_conflicts -> applies non-conflicted files, reports app.py in conflicts!
            applied = engine.apply_changes(
                project["id"],
                ["app.py", "src/helper.py", "obsolete.txt", "missing.py"],
                force_conflicts=False,
            )
            self.assertEqual(applied["applied"], ["src/helper.py", "obsolete.txt"])
            self.assertEqual(applied["conflicts"], ["app.py"])
            self.assertEqual(applied["skipped"], ["missing.py"])
            self.assertEqual(applied["remaining_count"], 1)
            self.assertTrue((self.project_dir / "src" / "helper.py").is_file())
            self.assertFalse((self.project_dir / "obsolete.txt").exists())
            self.assertIn("concurrent host edit", (self.project_dir / "app.py").read_text(encoding="utf-8"))

            # Apply with force_conflicts=True overwrites cleanly
            forced = engine.apply_changes(project["id"], ["app.py"], force_conflicts=True)
            self.assertEqual(forced["applied"], ["app.py"])
            self.assertEqual(forced["conflicts"], [])
            self.assertEqual(forced["remaining_count"], 0)
            self.assertIn("Hello, {name}!", (self.project_dir / "app.py").read_text(encoding="utf-8"))

            # Run #2: incremental sync uploads 0 unchanged files & resumes session_id automatically
            first_session = run["session_id"]
            run2_start = engine.start_run(project["id"], "Second check", resume_mode="auto")
            run2, _ = self._wait_terminal(engine, run2_start["run"]["run_id"])
            self.assertEqual(run2["status"], "completed")
            self.assertEqual(run2["synced_count"], 0)  # all files already matched guest sha256!
            self.assertEqual(server.last_run_start["resume_session_id"], first_session)

            # Discard remaining diffs cleanly
            discarded = engine.discard_changes(project["id"])
            self.assertEqual(discarded["remaining_count"], 0)
            self.assertEqual(engine.get_diff(project["id"])["files"], [])

            # Reparse/junction target on host must ALWAYS be refused even with force_conflicts=True
            if os.name == "nt":
                run3_start = engine.start_run(project["id"], "Trigger src/helper.py again")
                run3, _ = self._wait_terminal(engine, run3_start["run"]["run_id"])
                self.assertEqual(run3["status"], "completed")
                # Force a staged change to src/helper.py by mutating guest file on next run
                (self.project_dir / "src" / "helper.py").unlink()
                (self.project_dir / "src").rmdir()
                outside_dir = self.temp / "outside_target"
                outside_dir.mkdir()
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(self.project_dir / "src"), str(outside_dir)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                if res.returncode == 0 and (self.project_dir / "src").exists():
                    try:
                        # Refresh server to produce a fresh staged src/helper.py change
                        server.guest_files["wire-demo"].pop("src/helper.py", None)
                        run4_start = engine.start_run(project["id"], "Re-add helper")
                        run4, _ = self._wait_terminal(engine, run4_start["run"]["run_id"])
                        self.assertEqual(run4["status"], "completed")
                        with self.assertRaises(BackendError) as esc:
                            engine.apply_changes(project["id"], ["src/helper.py"], force_conflicts=True)
                        self.assertEqual(esc.exception.code, "INVALID_PAYLOAD")
                        self.assertFalse((outside_dir / "helper.py").exists())
                    finally:
                        (self.project_dir / "src").rmdir()

    def test_loopback_concurrent_cancel_and_active_unbind_guard(self):
        server = LocalMockAgentServer(slow_run=True)
        self.addCleanup(server.close)

        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{server.port}"}):
            engine = WorkspaceEngine(state_dir=self.state_dir, mock=False)
            self.addCleanup(engine.close)
            project = engine.bind_project(str(self.project_dir), slug="cancel-demo")["project"]

            started = engine.start_run(project["id"], "Long running analysis")
            run_id = started["run"]["run_id"]
            self.assertTrue(server.run_started.wait(timeout=3.0))

            # Unbinding while run is active MUST fail with ACTION_BUSY
            with self.assertRaises(BackendError) as busy_unbind:
                engine.unbind_project(project["id"])
            self.assertEqual(busy_unbind.exception.code, "ACTION_BUSY")

            # Starting a second concurrent run MUST fail with ACTION_BUSY
            with self.assertRaises(BackendError) as busy_run:
                engine.start_run(project["id"], "Concurrent run")
            self.assertEqual(busy_run.exception.code, "ACTION_BUSY")

            # Cancel sends run_cancel frame over active connection
            engine.cancel_run(run_id)
            self.assertTrue(server.cancel_received.wait(timeout=3.0))
            final_run, _ = self._wait_terminal(engine, run_id)
            self.assertEqual(final_run["status"], "cancelled")
            self.assertEqual(engine.get_diff(project["id"])["files"], [])

    def test_file_get_matches_frame_id_rejects_sha_tamper_and_sync_plan_rejected(self):
        # 1. Stray late cancel_ack before file_data does not desync frame matching
        srv_stray = LocalMockAgentServer(omit_large_path="src/helper.py", inject_stray_before_file_get=True)
        self.addCleanup(srv_stray.close)
        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{srv_stray.port}"}):
            eng = WorkspaceEngine(state_dir=self.temp / "st_stray", mock=False)
            self.addCleanup(eng.close)
            proj = eng.bind_project(str(self.project_dir), slug="stray-ok")["project"]
            run_id = eng.start_run(proj["id"], "Test stray frame")["run"]["run_id"]
            run, _ = self._wait_terminal(eng, run_id)
            self.assertEqual(run["status"], "completed", run)
            self.assertIn("src/helper.py", [f["path"] for f in eng.get_diff(proj["id"])["files"]])

        # 2. Tampered file_data (mismatched SHA even if header lies) fails the run
        srv_tamper = LocalMockAgentServer(omit_large_path="src/helper.py", tamper_file_get=True)
        self.addCleanup(srv_tamper.close)
        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{srv_tamper.port}"}):
            eng2 = WorkspaceEngine(state_dir=self.temp / "st_tamper", mock=False)
            self.addCleanup(eng2.close)
            proj2 = eng2.bind_project(str(self.project_dir), slug="tamper-fail")["project"]
            run_id2 = eng2.start_run(proj2["id"], "Test tampered file_get")["run"]["run_id"]
            run2, _ = self._wait_terminal(eng2, run_id2)
            self.assertEqual(run2["status"], "failed", run2)
            self.assertIn("SHA-256 mismatch", run2["error"])

        # 3. Failed file_get (ok=False) fails the run instead of silently completing
        srv_fail = LocalMockAgentServer(omit_large_path="src/helper.py", fail_file_get=True)
        self.addCleanup(srv_fail.close)
        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{srv_fail.port}"}):
            eng3 = WorkspaceEngine(state_dir=self.temp / "st_fail", mock=False)
            self.addCleanup(eng3.close)
            proj3 = eng3.bind_project(str(self.project_dir), slug="get-fail")["project"]
            run_id3 = eng3.start_run(proj3["id"], "Test failed file_get")["run"]["run_id"]
            run3, _ = self._wait_terminal(eng3, run_id3)
            self.assertEqual(run3["status"], "failed", run3)

        # 4. Non-empty sync_plan.rejected fails the run cleanly
        srv_rej = LocalMockAgentServer(reject_manifest_paths=["bad~1.txt"])
        self.addCleanup(srv_rej.close)
        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{srv_rej.port}"}):
            eng4 = WorkspaceEngine(state_dir=self.temp / "st_rej", mock=False)
            self.addCleanup(eng4.close)
            proj4 = eng4.bind_project(str(self.project_dir), slug="rej-fail")["project"]
            run_id4 = eng4.start_run(proj4["id"], "Test sync_plan rejected")["run"]["run_id"]
            run4, _ = self._wait_terminal(eng4, run_id4)
            self.assertEqual(run4["status"], "failed", run4)
            self.assertIn("rejected", run4["error"].lower())

    def test_binding_ancestor_of_state_dir_prunes_internal_state_and_scans_slug_airlock(self):
        # 1. Host project that contains state_dir (e.g. binding ClaudeVM-Studio repo itself)
        ancestor_proj = self.temp / "ancestor_repo"
        ancestor_proj.mkdir()
        (ancestor_proj / "index.py").write_text("x = 1\n", encoding="utf-8")
        (ancestor_proj / "GIT~1.txt").write_text("short alias name\n", encoding="utf-8")
        (ancestor_proj / "CLOCK$.txt").write_text("device name\n", encoding="utf-8")
        nested_state = ancestor_proj / "state"

        eng = WorkspaceEngine(state_dir=nested_state, mock=False)
        self.addCleanup(eng.close)
        bound = eng.bind_project(str(ancestor_proj), slug="ancestor-ok")["project"]
        scan = eng.scan_project(bound["id"])
        self.assertTrue(scan["passed"])
        self.assertEqual(scan["synced_candidates"], 1)  # ONLY index.py!
        self.assertIn("internal_state", scan["ignored_summary"])
        self.assertIn("unsafe_path", scan["ignored_summary"])
        # Ensure shadow dir did NOT recursively copy state/ inside itself
        self.assertFalse((Path(bound["shadow_path"]) / "state").exists())

        # 2. Auto-derived slug from sensitive folder name falls back safely to "workspace"
        bad_dir = self.temp / "clash-proxy-demo"
        bad_dir.mkdir()
        (bad_dir / "clean.py").write_text("ok = True\n", encoding="utf-8")
        auto_bound = eng.bind_project(str(bad_dir))["project"]
        self.assertEqual(auto_bound["slug"], "workspace")
        self.assertTrue(eng.scan_project(auto_bound["id"])["passed"])

        # 3. Explicit slug violating airlock (host_vm_id) is blocked by scan and run!
        clean_dir = self.temp / "plain_dir"
        clean_dir.mkdir()
        (clean_dir / "clean.py").write_text("ok = True\n", encoding="utf-8")
        explicit_bad = eng.bind_project(str(clean_dir), slug="mihomo-app")["project"]
        bad_scan = eng.scan_project(explicit_bad["id"])
        self.assertFalse(bad_scan["passed"])
        self.assertTrue(any(v["rule"] == "host_vm_id" and v["severity"] == "block" for v in bad_scan["violations"]))
        with self.assertRaises(BackendError) as blocked:
            eng.start_run(explicit_bad["id"], "Check clean.py")
        self.assertEqual(blocked.exception.code, "WORKSPACE_GATE_BLOCKED")

    def test_loopback_split_header_mid_frame_and_long_run_ring_compaction(self):
        # 1. Split 4-byte header + delayed body across idle poll timeout must NEVER desync or truncate
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)
        self.addCleanup(srv.close)

        payload_obj = {"type": "run_done", "status": "ok", "body": "x" * 65536}
        raw = json.dumps(payload_obj).encode("utf-8")
        frame_bytes = struct.pack(">I", len(raw)) + raw
        allow_send = Event()

        def sender():
            conn, _ = srv.accept()
            try:
                allow_send.wait(timeout=3.0)
                # Send first 2 header bytes, sleep LONGER than client's 0.08s idle poll timeout, then send rest
                conn.sendall(frame_bytes[:2])
                time.sleep(0.22)
                conn.sendall(frame_bytes[2:4])
                time.sleep(0.15)
                conn.sendall(frame_bytes[4:32768])
                time.sleep(0.15)
                conn.sendall(frame_bytes[32768:])
                # Wait briefly before closing so client finishes reading cleanly
                time.sleep(0.2)
            finally:
                conn.close()

        t = Thread(target=sender, daemon=True)
        t.start()
        client = LoopbackFramingClient("127.0.0.1", port, connect_timeout=2.0)
        self.addCleanup(client.close)
        # Idle poll returns None without consuming any bytes
        self.assertIsNone(client.read_frame(timeout=0.08))
        # Now trigger split-header + split-body frame; 0.08s idle timeout must NOT cut off mid-frame!
        allow_send.set()
        received = None
        deadline = time.monotonic() + 5.0
        while received is None and time.monotonic() < deadline:
            received = client.read_frame(timeout=0.08)
        self.assertEqual(received, payload_obj)
        t.join(timeout=2.0)

        # 2. >10,000-token run compacts finalized text_delta tokens while preserving all tool/status/final events
        rec = _RunRecord({"run_id": "run_long_test"})
        rec.append_event("status", "Connecting", "Connected")
        rec.append_event("sync", "Incremental Sync", "Synced 10 files")
        for turn in range(25):
            rec.append_event("tool_use", "Read", f"Reading file_{turn}.py", meta={"name": "Read"})
            rec.append_event("tool_result", "Read", f"Contents {turn}", meta={"name": "Read"})
            for tok in range(450):
                rec.append_event("text_delta", "delta", f"t{tok} ")
            rec.append_event("text", "Assistant", f"Completed turn {turn}", meta={"from_final": True})
        # Add live in-progress streaming deltas after the last finalized turn
        for tok in range(5):
            rec.append_event("text_delta", "delta", f"live{tok} ")

        # Total appended > 11,300 > EVENT_RING_MAX (10,000)
        self.assertGreater(rec.next_seq - 1, EVENT_RING_MAX)
        self.assertLessEqual(len(rec.events), EVENT_RING_MAX)

        events = list(rec.events)
        seqs = [ev["seq"] for ev in events]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        # All non-delta history (status, sync, 25 tool_use, 25 tool_result, 25 final text) preserved intact!
        self.assertEqual(sum(1 for ev in events if ev["kind"] == "status"), 1)
        self.assertEqual(sum(1 for ev in events if ev["kind"] == "sync"), 1)
        self.assertEqual(sum(1 for ev in events if ev["kind"] == "tool_use"), 25)
        self.assertEqual(sum(1 for ev in events if ev["kind"] == "tool_result"), 25)
        self.assertEqual(sum(1 for ev in events if ev["kind"] == "text"), 25)
        # Live in-progress deltas after the final turn remain intact!
        live_deltas = [ev["text"] for ev in events if ev["kind"] == "text_delta"]
        self.assertEqual(live_deltas[-5:], [f"live{tok} " for tok in range(5)])


class WorkspaceApiAndHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.proj = self.temp / "sample_repo"
        self.proj.mkdir()
        (self.proj / "hello.py").write_text("print('hello')\n", encoding="utf-8")
        self.store = ConfigStore(self.temp / "profile.json", mock=True)
        self.backend = MockBackend(self.store)
        self.backend._workspace._mock_step_delay = 0.02
        self.api = BackendAPI(self.backend)
        self.addCleanup(self.backend.close)
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("Mock must not probe")))
        self.enterContext(patch("subprocess.run", side_effect=AssertionError("Mock must not run commands")))

    def success(self, resp):
        self.assertIs(resp["ok"], True, resp)
        self.assertIsNone(resp["error"])
        return resp["data"]

    def error(self, resp, code):
        self.assertIs(resp["ok"], False, resp)
        self.assertEqual(resp["error"]["code"], code, resp)

    def test_mock_end_to_end_lifecycle_and_snapshot_sections_unchanged(self):
        # Verify all 12 workspace actions are registered in ACTIONS
        expected_ws = {
            "workspace_list", "workspace_browse_dir", "workspace_bind", "workspace_update",
            "workspace_unbind", "workspace_scan", "workspace_run", "workspace_poll",
            "workspace_cancel", "workspace_diff", "workspace_apply", "workspace_discard",
        }
        self.assertTrue(expected_ws.issubset(ACTIONS))

        # Verify get_snapshot still keeps its exact 7 sections
        snap = self.success(self.api.get_snapshot())
        self.assertEqual(set(snap["revisions"]), {
            "mode", "profile_name", "vm", "network", "bridge", "companion_services", "config_summary",
        })

        listed = self.success(self.api.workspace_list({}))
        self.assertEqual(listed["transport_mode"], "mock")
        self.assertTrue(listed["agent_reachable"])
        self.assertEqual(listed["projects"], [])
        self.assertIsNone(listed["active_run"])

        # Browse dir in mock returns cancelled cleanly
        self.assertEqual(self.success(self.api.workspace_browse_dir({})), {"path": None, "cancelled": True})

        # Bind -> Scan -> Run -> Poll -> Diff -> Apply -> Unbind
        bound = self.success(self.api.workspace_bind({"host_path": str(self.proj), "name": "Sample App"}))
        pid = bound["project"]["id"]
        self.assertEqual(bound["project"]["isolation_mode"], "shadow_copy")
        self.assertFalse((self.temp / "state" / "workspace_projects.json").exists())

        scan = self.success(self.api.workspace_scan({"project_id": pid}))
        self.assertTrue(scan["passed"])
        self.assertEqual(scan["synced_candidates"], 1)

        run_resp = self.success(self.api.workspace_run({
            "project_id": pid,
            "prompt": "Line 1: review hello.py\nLine 2: add doc note",
            "model": "opus",
            "effort": "medium",
            "allow_bash": False,
            "resume_mode": "new",
            "max_turns": 500,
            "timeout_sec": 0,
        }))
        run_id = run_resp["run"]["run_id"]
        deadline = time.monotonic() + 5.0
        collected_events: list[dict] = []
        seq = 0
        while time.monotonic() < deadline:
            polled = self.success(self.api.workspace_poll({"run_id": run_id, "after_seq": seq}))
            if polled["events"]:
                collected_events.extend(polled["events"])
                seq = collected_events[-1]["seq"]
            if polled["run"]["status"] == "completed":
                break
            time.sleep(0.02)
        self.assertEqual(polled["run"]["status"], "completed")
        self.assertGreaterEqual(polled["run"]["pending_diff_count"], 1)
        deltas = [ev for ev in collected_events if ev["kind"] == "text_delta"]
        finals = [ev for ev in collected_events if ev["kind"] == "text"]
        self.assertGreaterEqual(len(deltas), 2)
        self.assertEqual(len(finals), 1)
        self.assertTrue(finals[0].get("meta", {}).get("from_final"))
        self.assertEqual("".join(ev["text"] for ev in deltas), finals[0]["text"])

        # Validate v2.2.0 max_turns (1..500) and timeout_sec (0 or 30..86400) bounds
        for bad_opts in (
            {"max_turns": 0},
            {"max_turns": 501},
            {"max_turns": True},
            {"timeout_sec": -1},
            {"timeout_sec": 10},
            {"timeout_sec": 29},
            {"timeout_sec": 86401},
            {"timeout_sec": False},
        ):
            with self.subTest(bad_opts=bad_opts):
                self.error(self.api.workspace_run({"project_id": pid, "prompt": "Check", **bad_opts}), "INVALID_PAYLOAD")

        # Verify v2.2.0 vm snapshot fields and 11-check IsolationAudit coexist cleanly
        self.assertIn("gpu_partition", snap["vm"])
        self.assertIn("memory_startup_mb", snap["vm"])
        audit = self.success(self.api.studio_run_audit({"profile_id": "default", "catalog_revision": 0}))
        self.assertEqual(len(audit["checks"]), 11)

        diff = self.success(self.api.workspace_diff({"project_id": pid}))
        self.assertEqual(len(diff["files"]), 1)
        changed_path = diff["files"][0]["path"]
        self.assertIn("ClaudeVM review note", diff["files"][0]["unified_diff"])

        applied = self.success(self.api.workspace_apply({"project_id": pid, "paths": [changed_path]}))
        self.assertEqual(applied["applied"], [changed_path])
        self.assertEqual(applied["remaining_count"], 0)
        self.assertIn("ClaudeVM review note", (self.proj / changed_path).read_text(encoding="utf-8"))

        # Test mock cancellation
        self.backend._workspace._mock_step_delay = 0.4
        run_c = self.success(self.api.workspace_run({"project_id": pid, "prompt": "Cancel me"}))["run"]["run_id"]
        cancelled = self.success(self.api.workspace_cancel({"run_id": run_c}))
        self.assertEqual(cancelled["run"]["status"], "cancelled")

        self.assertTrue(self.success(self.api.workspace_unbind({"project_id": pid}))["removed"])

    def test_schema_2_0_epoch_fencing_on_all_mutating_workspace_actions(self):
        # Promote to schema 2.0 catalog
        self.success(self.api.profile_create({"migrate": True, "catalog_revision": 0}))
        epoch = self.success(self.api.get_snapshot())["snapshot_epoch"]

        # Bind requires epoch in schema 2.0
        self.error(self.api.workspace_bind({"host_path": str(self.proj)}), "PROFILE_CHANGED")
        self.error(self.api.workspace_bind({"host_path": str(self.proj), "expected_snapshot_epoch": "stale"}), "PROFILE_CHANGED")
        self.error(self.api.workspace_bind({"host_path": str(self.proj), "expected_snapshot_epoch": ""}), "INVALID_PAYLOAD")
        pid = self.success(self.api.workspace_bind({"host_path": str(self.proj), "expected_snapshot_epoch": epoch}))["project"]["id"]

        # Check remaining mutating actions reject missing/stale epoch
        for method, base in (
            (self.api.workspace_update, {"project_id": pid, "name": "Renamed"}),
            (self.api.workspace_scan, {"project_id": pid}),
            (self.api.workspace_run, {"project_id": pid, "prompt": "Check code"}),
            (self.api.workspace_discard, {"project_id": pid}),
            (self.api.workspace_apply, {"project_id": pid, "paths": []}),
            (self.api.workspace_unbind, {"project_id": pid}),
        ):
            with self.subTest(method=method.__name__):
                self.error(method(base), "PROFILE_CHANGED")
                self.error(method({**base, "expected_snapshot_epoch": "stale"}), "PROFILE_CHANGED")

        # Valid epoch works for update, scan, run, cancel, discard, apply, unbind
        self.success(self.api.workspace_update({"project_id": pid, "name": "Renamed", "expected_snapshot_epoch": epoch}))
        self.success(self.api.workspace_scan({"project_id": pid, "expected_snapshot_epoch": epoch}))
        run_id = self.success(self.api.workspace_run({"project_id": pid, "prompt": "Hello", "expected_snapshot_epoch": epoch}))["run"]["run_id"]
        self.error(self.api.workspace_cancel({"run_id": run_id}), "PROFILE_CHANGED")
        self.success(self.api.workspace_cancel({"run_id": run_id, "expected_snapshot_epoch": epoch}))
        self.success(self.api.workspace_discard({"project_id": pid, "expected_snapshot_epoch": epoch}))
        self.success(self.api.workspace_apply({"project_id": pid, "paths": [], "expected_snapshot_epoch": epoch}))
        self.success(self.api.workspace_unbind({"project_id": pid, "expected_snapshot_epoch": epoch}))

    def test_profile_switch_quiesces_active_run_and_isolates_session_ids(self):
        # Create second profile (promotes to schema 2.0)
        self.success(self.api.profile_create({
            "profile_id": "second",
            "catalog_revision": 0,
            "profile": {
                "profile_name": "Second Profile",
                "vm": {"vm_name": "SecondVM", "rdp": {"port": 13391}},
                "network": {"probe_ports": []},
            },
        }))
        epoch_a = self.success(self.api.get_snapshot())["snapshot_epoch"]
        pid = self.success(self.api.workspace_bind({
            "host_path": str(self.proj),
            "expected_snapshot_epoch": epoch_a,
        }))["project"]["id"]

        # Run #1 under Profile A -> captures sess_a scoped to Profile A
        run_a_id = self.success(self.api.workspace_run({
            "project_id": pid, "prompt": "Profile A task", "expected_snapshot_epoch": epoch_a,
        }))["run"]["run_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            polled = self.success(self.api.workspace_poll({"run_id": run_a_id}))
            if polled["run"]["status"] == "completed":
                break
            time.sleep(0.02)
        sess_a = polled["run"]["session_id"]
        self.assertTrue(sess_a)
        self.assertEqual(self.success(self.api.workspace_list({}))["projects"][0]["last_session_id"], sess_a)

        # Start slow run under Profile A, then switch to Profile B -> must quiesce active run!
        self.backend._workspace._mock_step_delay = 0.5
        slow_id = self.success(self.api.workspace_run({
            "project_id": pid, "prompt": "Long task on A", "expected_snapshot_epoch": epoch_a,
        }))["run"]["run_id"]
        self.success(self.api.switch_profile({"profile_id": "second", "catalog_revision": 1}))
        slow_state = self.success(self.api.workspace_poll({"run_id": slow_id}))["run"]
        self.assertEqual(slow_state["status"], "cancelled")

        # Under Profile B, active_run is None and Profile A's last_session_id MUST NOT leak!
        list_b = self.success(self.api.workspace_list({}))
        self.assertIsNone(list_b["active_run"])
        self.assertIsNone(list_b["projects"][0]["last_session_id"])

        # Run under Profile B with resume_mode="auto" gets a fresh distinct session ID
        self.backend._workspace._mock_step_delay = 0.01
        epoch_b = self.success(self.api.get_snapshot())["snapshot_epoch"]
        run_b_id = self.success(self.api.workspace_run({
            "project_id": pid, "prompt": "Profile B task", "resume_mode": "auto", "expected_snapshot_epoch": epoch_b,
        }))["run"]["run_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            polled_b = self.success(self.api.workspace_poll({"run_id": run_b_id}))
            if polled_b["run"]["status"] == "completed":
                break
            time.sleep(0.02)
        sess_b = polled_b["run"]["session_id"]
        self.assertTrue(sess_b)
        self.assertNotEqual(sess_b, sess_a)
        self.assertEqual(self.success(self.api.workspace_list({}))["projects"][0]["last_session_id"], sess_b)

        # Switch back to Profile A -> Profile A's session is preserved independently
        self.success(self.api.switch_profile({"profile_id": "default", "catalog_revision": 1}))
        self.assertEqual(self.success(self.api.workspace_list({}))["projects"][0]["last_session_id"], sess_a)

    def test_http_api_transport_dispatches_workspace_actions(self):
        server = self.enterContext(ApiServer(self.api, port=0, auth_token="ws-test-token"))

        def post_action(name: str, payload: dict, *, token: str | None = "ws-test-token"):
            body = json.dumps(payload).encode("utf-8")
            headers = {
                "Host": f"{LOOPBACK}:{server.server_port}",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            }
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            head = f"POST /api/v1/actions/{name} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            transport = MemorySocket(head.encode("ascii") + b"\r\n" + body)
            ApiHandler(transport, (LOOPBACK, 0), server)
            resp = http.client.HTTPResponse(MemorySocket(transport.output))
            resp.begin()
            return resp.status, json.loads(resp.read())

        status, unauth = post_action("workspace_list", {}, token=None)
        self.assertEqual((status, unauth["error"]["code"]), (401, "UNAUTHORIZED"))

        status, listed = post_action("workspace_list", {})
        self.assertEqual(status, 200)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["data"]["transport_mode"], "mock")

        status, bound = post_action("workspace_bind", {"host_path": str(self.proj)})
        self.assertEqual(status, 200)
        self.assertTrue(bound["ok"])
        pid = bound["data"]["project"]["id"]

        status, scanned = post_action("workspace_scan", {"project_id": pid})
        self.assertEqual(status, 200)
        self.assertTrue(scanned["data"]["passed"])

    def test_live_backend_wires_workspace_engine_and_preserves_snapshot(self):
        live_temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        example = live_temp / "config.example.json"
        example.write_bytes((ROOT / "config.example.json").read_bytes())
        live = LiveBackend(ConfigStore(example, root=live_temp), desktop=False)
        self.addCleanup(live.close)
        api = BackendAPI(live)
        snap = self.success(api.get_snapshot())
        self.assertEqual(set(snap["revisions"]), {
            "mode", "profile_name", "vm", "network", "bridge", "companion_services", "config_summary",
        })
        ws = self.success(api.workspace_list({}))
        self.assertEqual(ws["transport_mode"], "af_hyperv")
        self.assertIsInstance(ws["agent_built"], bool)
        self.assertFalse(ws["agent_reachable"])


class RealGuestAgentIntegrationTests(unittest.TestCase):
    """Runs against native/ClaudeVMGuestAgent.exe when built."""

    def test_real_guest_agent_loopback_end_to_end(self):
        agent_exe = ROOT / "native" / "ClaudeVMGuestAgent.exe"
        if not agent_exe.is_file():
            self.skipTest("native/ClaudeVMGuestAgent.exe is not built yet.")

        temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        host_proj = temp / "host_proj"
        host_proj.mkdir()
        (host_proj / "main.py").write_text("print('before')\n", encoding="utf-8")
        ws_root = temp / "guest_ws"
        ws_root.mkdir()
        state_dir = temp / "state"

        # Tiny mock claude executable script invoked via python batch wrapper
        mock_script = temp / "mock_claude.py"
        mock_script.write_text(
            "import json, pathlib, sys\n"
            "prompt = sys.stdin.read()\n"
            "p = pathlib.Path('main.py')\n"
            "p.write_text(\"print('after-real-agent')\\n\", encoding='utf-8')\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': '11111111-1111-4111-8111-111111111111'}), flush=True)\n"
            "print(json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Updated '}}}), flush=True)\n"
            "print(json.dumps({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'main.py'}}}), flush=True)\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Updated main.py'}]}}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': '11111111-1111-4111-8111-111111111111', 'result': 'Done'}), flush=True)\n",
            encoding="utf-8",
        )
        mock_cmd = temp / "mock_claude.cmd"
        mock_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{mock_script}" %*\r\n', encoding="utf-8")

        proc = subprocess.Popen(
            [
                str(agent_exe),
                "--loopback-test", "0",
                "--workspace-root", str(ws_root),
                "--mock-cli", str(mock_cmd),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def _cleanup_proc():
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

        self.addCleanup(_cleanup_proc)

        port = None
        deadline = time.monotonic() + 5.0
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            if "listening loopback 127.0.0.1:" in line:
                port = int(line.strip().rsplit(":", 1)[1])
                break
        self.assertIsNotNone(port, "Agent did not print listening loopback port")

        with patch.dict(os.environ, {ENV_LOOPBACK: f"127.0.0.1:{port}"}):
            engine = WorkspaceEngine(state_dir=state_dir, mock=False)
            self.addCleanup(engine.close)
            listing = engine.list_workspaces()
            self.assertEqual(listing["transport_mode"], "loopback")
            self.assertTrue(listing["agent_built"])
            self.assertTrue(listing["agent_reachable"])
            proj = engine.bind_project(str(host_proj), slug="real-agent")["project"]
            run_id = engine.start_run(proj["id"], "Update main.py", max_turns=500, timeout_sec=0)["run"]["run_id"]
            end = time.monotonic() + 10.0
            real_events: list[dict] = []
            seq = 0
            while time.monotonic() < end:
                polled = engine.poll_run(run_id, after_seq=seq)
                if polled["events"]:
                    real_events.extend(polled["events"])
                    seq = real_events[-1]["seq"]
                if polled["run"]["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            self.assertEqual(polled["run"]["status"], "completed", polled)
            self.assertEqual(polled["run"]["session_id"], "11111111-1111-4111-8111-111111111111")
            delta_text = "".join(ev["text"] for ev in real_events if ev["kind"] == "text_delta")
            self.assertEqual(delta_text, "Updated main.py")
            diff = engine.get_diff(proj["id"])
            self.assertEqual([f["path"] for f in diff["files"]], ["main.py"])
            applied = engine.apply_changes(proj["id"], ["main.py"])
            self.assertEqual(applied["applied"], ["main.py"])
            self.assertIn("after-real-agent", (host_proj / "main.py").read_text(encoding="utf-8"))

            # Run 2 against real agent: incremental sync uploads 0 unchanged files
            run2_id = engine.start_run(proj["id"], "Second run")["run"]["run_id"]
            end = time.monotonic() + 10.0
            while time.monotonic() < end:
                polled2 = engine.poll_run(run2_id)
                if polled2["run"]["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            self.assertEqual(polled2["run"]["status"], "completed", polled2)
            self.assertEqual(polled2["run"]["synced_count"], 0)


if __name__ == "__main__":
    unittest.main()
