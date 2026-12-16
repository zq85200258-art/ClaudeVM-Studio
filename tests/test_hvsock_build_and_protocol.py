"""Build + wire-protocol tests for the native AF_HYPERV workspace transport.

Builds native/HvSocketBridge.cs via native/Build-HvSocket.ps1 into a temporary directory (hermetic, so a
running agent from another suite never blocks the build), then drives ClaudeVMGuestAgent.exe in
``--loopback-test`` mode, which speaks exactly the AF_HYPERV framing (4-byte big-endian length + UTF-8 JSON)
over TCP 127.0.0.1. A Python mock of the Claude Code CLI exercises stream-json mapping, diffs, cancel and timeout.
"""

import base64
import ctypes
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "native"
SOURCE = NATIVE / "HvSocketBridge.cs"
BUILD_SCRIPT = NATIVE / "Build-HvSocket.ps1"
INSTALLER = ROOT / "bridge" / "admin" / "Install-WorkspaceAgent.ps1"
PROTOCOL_DOC = ROOT / "docs" / "WORKSPACE_PROTOCOL.md"
MAX_FRAME = 8 * 1024 * 1024
SESSION_ID = "11111111-2222-4333-8444-555555555555"
IS_WINDOWS = os.name == "nt"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")

MOCK_CLAUDE = textwrap.dedent(
    r'''
    import json, os, subprocess, sys, time

    def emit(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    prompt = sys.stdin.buffer.read().decode("utf-8")
    args = sys.argv[1:]
    sid = "11111111-2222-4333-8444-555555555555"
    emit({"type": "system", "subtype": "init", "session_id": sid, "model": "mock-model", "tools": ["Read", "Write"]})

    if "SLEEP" in prompt:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        with open("grandchild.pid", "w") as fh:
            fh.write(str(child.pid))
        emit({"type": "assistant", "session_id": sid, "message": {"content": [{"type": "text", "text": "sleeping"}]}})
        time.sleep(300)
        sys.exit(0)

    if "BIG" in prompt:
        for i in range(3):
            with open("big%d.bin" % i, "wb") as fh:
                fh.write(os.urandom(2 * 1024 * 1024))
        with open("huge.bin", "wb") as fh:
            fh.write(os.urandom(5 * 1024 * 1024))
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "big", "session_id": sid})
        sys.exit(0)

    if "MTIME_PRESERVE" in prompt:
        st = os.stat("same.txt")
        with open("same.txt", "r+b") as fh:
            fh.seek(0)
            fh.write(b"BBBB\n")
            fh.truncate()
        os.utime("same.txt", ns=(st.st_atime_ns, st.st_mtime_ns))
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "mtime", "session_id": sid})
        sys.exit(0)

    if "SURROGATE" in prompt:
        boundary_text = "a" * 15999 + "\U0001f600" * 20
        boundary_tool = "T" * 199 + "\U00020bb7" * 5
        emit({"type": "assistant", "session_id": sid, "message": {"content": [
            {"type": "text", "text": boundary_text},
            {"type": "tool_use", "id": "toolu_s", "name": boundary_tool, "input": {"k": "\U0001f680"}},
        ]}})
        sys.stdout.write(
            '{"type":"assistant","session_id":"' + sid +
            '","message":{"content":[{"type":"text","text":"lone=\\ud83d!\\udc00?"}]}}\n'
        )
        sys.stdout.flush()
        sys.stderr.write("e" * 3999 + "\U0001f600" * 10 + "\n")
        sys.stderr.write("z" * (4 * 1024 * 1024 - 1) + "\U0001f600" * 4 + "\n")
        sys.stderr.flush()
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "surrogate-ok", "session_id": sid})
        sys.exit(0)

    if "PARTIAL_DELTAS" in prompt:
        emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "msg_01", "session_id": sid}}})
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello "}}})
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "world! "}}})
        # Split UTF-16 surrogate pairs across consecutive text_delta frames + standalone 1-char surrogates + dangling high surrogate:
        sys.stdout.write('{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"split:\\ud83d"}}}\n')
        sys.stdout.write('{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"\\ude80:ok "}}}\n')
        sys.stdout.write('{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"\\ud842"}}}\n')
        sys.stdout.write('{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"\\udfb7 "}}}\n')
        sys.stdout.write('{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"bad:\\ud83d"}}}\n')
        sys.stdout.flush()
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
        # Oversized delta crossing the 16000 UTF-16 char event cap right inside an emoji:
        emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "d" * 15999 + "\U0001f600" * 4}}})
        emit({"type": "stream_event", "event": {"type": "message_stop"}})
        emit({"type": "assistant", "session_id": sid, "message": {"id": "msg_01", "content": [
            {"type": "text", "text": "Hello world! split:\U0001f680:ok \U00020bb7"},
        ]}})
        # Second turn WITHOUT text_delta chunks must NOT carry from_final:
        emit({"type": "assistant", "session_id": sid, "message": {"id": "msg_02", "content": [
            {"type": "text", "text": "ARGS=" + json.dumps(args)},
        ]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "deltas-ok", "session_id": sid})
        sys.exit(0)

    if "FAIL" in prompt:
        emit({"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "", "session_id": sid})
        sys.exit(1)

    emit({"type": "assistant", "session_id": sid, "message": {"content": [
        {"type": "thinking", "thinking": "planning"},
        {"type": "text", "text": "ARGS=" + json.dumps(args)},
        {"type": "text", "text": "PROMPT=" + prompt},
        {"type": "tool_use", "id": "toolu_1", "name": "Write", "input": {"file_path": "new.txt"}},
    ]}})
    with open("new.txt", "w", encoding="utf-8", newline="") as fh:
        fh.write("brand new\n")
    with open("mod.txt", "a", encoding="utf-8", newline="") as fh:
        fh.write("appended\n")
    os.remove("del.txt")
    os.makedirs("deep/er", exist_ok=True)
    with open("deep/er/x.py", "w", encoding="utf-8", newline="") as fh:
        fh.write("print('x')\n")
    # Forbidden outputs must never be reported back to the host.
    with open(".env", "w") as fh:
        fh.write("SECRET=1\n")
    with open(".mcp.json", "w") as fh:
        fh.write("{}\n")
    os.makedirs(".git", exist_ok=True)
    with open(".git/config", "w") as fh:
        fh.write("[core]\n")
    os.makedirs(".claude", exist_ok=True)
    with open(".claude/settings.local.json", "w") as fh:
        fh.write("{}\n")
    emit({"type": "user", "session_id": sid, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": False, "content": [{"type": "text", "text": "File written"}]},
    ]}})
    sys.stderr.write("mock warning on stderr\n")
    sys.stderr.flush()
    sys.stdout.write("this line is not json\n")
    sys.stdout.flush()
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "All done", "session_id": sid,
          "num_turns": 2, "duration_ms": 12, "total_cost_usd": 0.0})
    '''
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pid_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0x102  # WAIT_TIMEOUT => still running
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def wait_until(predicate, timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class FrameClient:
    """Pure-Python implementation of the wire framing (what backend/workspace_engine.py speaks)."""

    def __init__(self, port: int, timeout: float = 30.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.pending = []

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def send_raw(self, payload: bytes):
        self.sock.sendall(struct.pack(">I", len(payload)) + payload)

    def send(self, obj):
        self.send_raw(json.dumps(obj).encode("utf-8"))

    def _exact(self, n: int) -> bytes:
        chunks = []
        while n:
            chunk = self.sock.recv(min(n, 1 << 20))
            if not chunk:
                raise EOFError("agent closed the connection")
            chunks.append(chunk)
            n -= len(chunk)
        return b"".join(chunks)

    def recv(self, timeout: float = 30.0):
        if self.pending:
            return self.pending.pop(0)
        return self._recv_wire(timeout)

    def _recv_wire(self, timeout: float):
        self.sock.settimeout(timeout)
        (length,) = struct.unpack(">I", self._exact(4))
        if length > MAX_FRAME:
            raise AssertionError("agent sent an oversized frame")
        return json.loads(self._exact(length).decode("utf-8"))

    def recv_match(self, predicate, timeout: float = 30.0):
        for i, frame in enumerate(self.pending):
            if predicate(frame):
                return self.pending.pop(i)
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no matching frame")
            frame = self._recv_wire(left)
            if predicate(frame):
                return frame
            self.pending.append(frame)

    def request(self, obj, timeout: float = 30.0):
        self.send(obj)
        return self.recv_match(lambda f: f.get("id") == obj["id"] and f.get("type") != "run_event", timeout)


@unittest.skipUnless(IS_WINDOWS and POWERSHELL, "native AF_HYPERV transport builds only on Windows")
class HvSocketBuildAndProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cvm-hvsock-"))
        cls.out_dir = cls.tmp / "bin"
        cls.build = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(BUILD_SCRIPT),
             "-OutputDirectory", str(cls.out_dir)],
            capture_output=True, text=True, timeout=300,
        )
        if cls.build.returncode != 0:
            raise AssertionError("Build-HvSocket.ps1 failed:\n" + cls.build.stdout + cls.build.stderr)
        cls.agent_exe = cls.out_dir / "ClaudeVMGuestAgent.exe"
        cls.dll = cls.out_dir / "ClaudeVMHvSock.dll"
        cls.workspace = cls.tmp / "ws"
        cls.outside = cls.tmp / "outside"
        cls.outside.mkdir()
        cls.mock = cls.tmp / "mock_claude.py"
        cls.mock.write_text(MOCK_CLAUDE, encoding="utf-8")
        cls.agent_log = open(cls.tmp / "agent-stderr.log", "w+", encoding="utf-8", errors="replace")
        cls.agent = subprocess.Popen(
            [str(cls.agent_exe), "--loopback-test", "0", "--workspace-root", str(cls.workspace),
             "--mock-cli", str(cls.mock), "--mock-python", sys.executable],
            stdout=subprocess.PIPE, stderr=cls.agent_log, stdin=subprocess.DEVNULL, text=True,
        )
        line_holder = []
        reader = threading.Thread(target=lambda: line_holder.append(cls.agent.stdout.readline()), daemon=True)
        reader.start()
        reader.join(20)
        line = line_holder[0].strip() if line_holder else ""
        if not line.startswith("[agent] listening loopback 127.0.0.1:"):
            cls.agent.kill()
            raise AssertionError("agent did not start: %r" % line)
        cls.port = int(line.rsplit(":", 1)[1])

    @classmethod
    def tearDownClass(cls):
        agent = getattr(cls, "agent", None)
        if agent is not None:
            agent.kill()
            agent.wait(10)
            agent.stdout.close()
        log = getattr(cls, "agent_log", None)
        if log is not None:
            log.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.client = FrameClient(self.port)
        self.addCleanup(self.client.close)
        self._ids = 0

    def rid(self, prefix="r"):
        self._ids += 1
        return "%s-%s-%d" % (prefix, self._testMethodName[-12:], self._ids)

    def put(self, slug, path, data: bytes, client=None, digest=None):
        return (client or self.client).request({
            "type": "sync_put", "id": self.rid("put"), "slug": slug, "path": path,
            "content_b64": base64.b64encode(data).decode("ascii"), "sha256": digest or sha256(data),
        })

    def manifest(self, slug, files):
        return self.client.request({
            "type": "sync_manifest", "id": self.rid("man"), "slug": slug,
            "files": {p: {"sha256": sha256(d), "size": len(d)} for p, d in files.items()},
        })

    def run_to_done(self, slug, prompt, /, timeout=60, **extra):
        run_id = self.rid("run").replace(".", "-")
        msg = {"type": "run_start", "id": self.rid("start"), "run_id": run_id, "slug": slug, "prompt": prompt,
               "model": "sonnet", "effort": "auto", "allow_bash": False, "resume_session_id": "",
               "max_turns": 15, "timeout_sec": 0}
        msg.update(extra)
        if "timeout_sec" in extra and extra["timeout_sec"] is None:
            del msg["timeout_sec"]
        self.client.send(msg)
        events = []
        deadline = time.monotonic() + timeout
        while True:
            frame = self.client.recv(max(0.1, deadline - time.monotonic()))
            if frame.get("type") == "run_event":
                self.assertEqual(frame["run_id"], run_id)
                events.append(frame)
            elif frame.get("type") == "run_done":
                self.assertEqual(frame["run_id"], run_id)
                return events, frame
            else:
                self.fail("unexpected frame during run: %r" % frame)

    # ------------------------------------------------------------------ build & static checks
    def test_build_outputs_have_zero_diagnostics_and_are_gitignored(self):
        output = self.build.stdout + self.build.stderr
        self.assertIn("[OK]", output)
        self.assertNotRegex(output, r"\b(?:warning|error) CS\d{4}\b")
        build_text = BUILD_SCRIPT.read_text(encoding="utf-8-sig")
        self.assertIn("'/langversion:5', '/warn:4', '/warnaserror+'", build_text)
        self.assertIn("'/define:BUILD_AGENT'", build_text)
        self.assertTrue(self.agent_exe.stat().st_size > 10000)
        self.assertTrue(self.dll.stat().st_size > 5000)
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("native/ClaudeVMHvSock.dll", gitignore)
        self.assertIn("native/ClaudeVMGuestAgent.exe", gitignore)
        if shutil.which("git"):
            for rel in ("native/ClaudeVMHvSock.dll", "native/ClaudeVMGuestAgent.exe"):
                res = subprocess.run(["git", "check-ignore", "-q", rel], cwd=ROOT)
                self.assertEqual(res.returncode, 0, rel + " must be git-ignored")

    def test_source_declares_exact_af_hyperv_constants_and_api(self):
        code = SOURCE.read_text(encoding="utf-8")
        for needle in ("AF_HYPERV = 34", "SOCK_STREAM = 1", "HV_PROTOCOL_RAW = 1",
                       "a42e7cda-d03f-480c-9cc2-a4de20abb878", "a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80",
                       "public struct SOCKADDR_HV", "public ushort Family;", "public ushort Reserved;",
                       "public Guid VmId;", "public Guid ServiceId;", "namespace ClaudeVMNative.HvSocket",
                       "public void ConnectHv(string vmId, string serviceGuid, int timeoutMs)",
                       "public void ConnectLoopback(string host, int port, int timeoutMs)",
                       "public void SendFrame(string json)", "public string ReadFrame(int timeoutMs)",
                       "public void Close()", "public static string PingHv(string vmId, string serviceGuid, int timeoutMs)",
                       "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE", "CREATE_SUSPENDED", "PROC_THREAD_ATTRIBUTE_HANDLE_LIST",
                       "#if BUILD_AGENT"):
            self.assertIn(needle, code)
        # Prompt goes through stdin, never the command line; no shell is ever involved.
        self.assertNotIn("cmd.exe", code)
        self.assertNotIn("UseShellExecute = true", code)
        self.assertNotIn("argv.Add(r.Prompt)", code)

    def test_installer_parses_and_dry_run_makes_no_changes(self):
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertIn(r"Virtualization\GuestCommunicationServices", text)
        self.assertIn("Set-StrictMode -Version Latest", text)
        for switch in ("[switch]$Uninstall", "[switch]$SkipGuestDeploy", "[switch]$DryRun"):
            self.assertIn(switch, text)
        self.assertIn("Wait-Process -Id $procId -Timeout 10", text)
        self.assertIn("Invoke-GuestFileRetry", text)
        parse = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
             "$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$t,[ref]$e);"
             "exit $e.Count" % str(INSTALLER).replace("'", "''")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(parse.returncode, 0, parse.stdout + parse.stderr)
        for extra in ([], ["-Uninstall"]):
            res = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(INSTALLER),
                 "-VMName", "Claude-Sandbox-VM", "-GuestUser", r"WORKSTATION-01\ClaudeUser",
                 "-AgentPath", str(self.agent_exe), "-DryRun"] + extra,
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80", res.stdout)
            self.assertIn("No changes were made", res.stdout)

    def test_protocol_doc_covers_every_message(self):
        doc = PROTOCOL_DOC.read_text(encoding="utf-8")
        for needle in ("ping", "pong", "sync_manifest", "sync_plan", "sync_put", "sync_ack", "sync_delete",
                       "run_start", "run_event", "run_cancel", "cancel_ack", "run_done", "file_get", "file_data",
                       "8 MiB", "big-endian", "content_b64", "GuestCommunicationServices", "--loopback-test",
                       "--include-partial-messages", "text_delta", "from_final", "1–500"):
            self.assertIn(needle, doc)

    # ------------------------------------------------------------------ protocol
    def test_ping_reports_agent_capabilities(self):
        pong = self.client.request({"type": "ping", "id": "p1"})
        self.assertEqual(pong["type"], "pong")
        self.assertEqual(pong["id"], "p1")
        self.assertEqual(pong["agent_version"], "2.2.0")
        self.assertEqual(pong["protocol_version"], 1)
        self.assertEqual(Path(pong["workspace_root"]).resolve(), self.workspace.resolve())
        self.assertIs(pong["claude_found"], True)

    def test_cli_ping_loopback_and_hv_failure_is_clean(self):
        res = subprocess.run([str(self.agent_exe), "--ping-loopback", str(self.port)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["type"], "pong")
        bad = subprocess.run([str(self.agent_exe), "--ping-hv", "not-a-guid"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(bad.returncode, 3)
        self.assertIn("ping failed", bad.stderr)
        # No agent serves this service GUID on this host (Hyper-V may even be disabled): must fail, not hang.
        hv = subprocess.run([str(self.agent_exe), "--ping-hv", "parent", "--service-id", "00000000-1111-2222-3333-444444444444"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(hv.returncode, 3)
        self.assertIn("ping failed", hv.stderr)

    def test_incremental_sync_manifest_put_delete(self):
        slug = "sync-proj"
        files = {"a.txt": b"alpha\n", "sub/b.txt": b"beta\n", "sub/deeper/c.bin": bytes(range(256))}
        plan = self.manifest(slug, files)
        self.assertEqual(plan["type"], "sync_plan")
        self.assertEqual(sorted(plan["need"]), sorted(files))
        self.assertEqual(plan["extra"], [])
        for path, data in files.items():
            ack = self.put(slug, path, data)
            self.assertEqual(ack["type"], "sync_ack")
            self.assertTrue(ack["ok"], ack)
        slug_dir = self.workspace / slug
        self.assertEqual((slug_dir / "sub" / "deeper" / "c.bin").read_bytes(), bytes(range(256)))
        self.assertEqual(self.manifest(slug, files)["need"], [])

        files["a.txt"] = b"alpha v2\n"
        stale = dict(files)
        del stale["sub/b.txt"]
        plan = self.manifest(slug, stale)
        self.assertEqual(plan["need"], ["a.txt"])
        self.assertEqual(plan["extra"], ["sub/b.txt"])
        self.assertTrue(self.put(slug, "a.txt", files["a.txt"])["ok"])
        self.assertEqual((slug_dir / "a.txt").read_bytes(), b"alpha v2\n")

        bad = self.put(slug, "a.txt", b"tampered", digest=sha256(b"other"))
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "SHA_MISMATCH")
        self.assertEqual((slug_dir / "a.txt").read_bytes(), b"alpha v2\n")

        ack = self.client.request({"type": "sync_delete", "id": "del-1", "slug": slug, "paths": ["sub/b.txt", "missing.txt"]})
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["deleted"], ["sub/b.txt"])
        self.assertEqual(ack["missing"], ["missing.txt"])
        self.assertFalse((slug_dir / "sub" / "b.txt").exists())
        self.assertEqual(list(slug_dir.glob("**/.cvm-*.tmp")), [])

        # A single unsafe path rejects the whole batch without deleting anything.
        ack = self.client.request({"type": "sync_delete", "id": "del-2", "slug": slug, "paths": ["a.txt", "../a.txt"]})
        self.assertFalse(ack["ok"])
        self.assertTrue((slug_dir / "a.txt").exists())

        data = self.client.request({"type": "file_get", "id": "fg-1", "slug": slug, "path": "a.txt"})
        self.assertEqual(data["type"], "file_data")
        self.assertEqual(base64.b64decode(data["content_b64"]), b"alpha v2\n")
        self.assertEqual(data["sha256"], sha256(b"alpha v2\n"))

    def test_path_traversal_and_protected_paths_are_rejected(self):
        slug = "safety"
        bad_paths = {
            "../escape.txt": "PATH_REJECTED", "a/../../escape.txt": "PATH_REJECTED", "./x.txt": "PATH_REJECTED",
            "C:/Windows/x.txt": "PATH_REJECTED", "C:x.txt": "PATH_REJECTED", "/abs.txt": "PATH_REJECTED",
            "\\\\server\\share\\x.txt": "PATH_REJECTED", "file.txt:stream": "PATH_REJECTED", "CON": "PATH_REJECTED",
            "sub/aux.txt": "PATH_REJECTED", "COM1.log": "PATH_REJECTED", "trailing.": "PATH_REJECTED",
            "GIT~1/config": "PATH_REJECTED", "a//b.txt": "PATH_REJECTED", "": "PATH_REJECTED",
            ".git/config": "PATH_FORBIDDEN", "src/.git/HEAD": "PATH_FORBIDDEN", ".env": "PATH_FORBIDDEN",
            "cfg/.env.local": "PATH_FORBIDDEN", ".mcp.json": "PATH_FORBIDDEN", ".claude/settings.json": "PATH_FORBIDDEN",
        }
        for path, code in bad_paths.items():
            with self.subTest(path=path):
                ack = self.put(slug, path, b"x")
                self.assertFalse(ack["ok"], ack)
                self.assertEqual(ack["code"], code)
        self.assertFalse((self.workspace / "escape.txt").exists())
        self.assertFalse((self.tmp / "escape.txt").exists())
        plan = self.client.request({"type": "sync_manifest", "id": "m-bad", "slug": slug, "files": {
            "../x": {"sha256": sha256(b"x"), "size": 1}, ".env": {"sha256": sha256(b"x"), "size": 1},
            "ok.txt": {"sha256": sha256(b"x"), "size": 1}}})
        self.assertEqual(plan["need"], ["ok.txt"])
        self.assertEqual(sorted(plan["rejected"]), sorted(["../x", ".env"]))
        for bad_slug in ("..", "a/b", "", ".git", "CON", "-x"):
            with self.subTest(slug=bad_slug):
                ack = self.put(bad_slug, "x.txt", b"x")
                self.assertFalse(ack["ok"])
                self.assertEqual(ack["code"], "BAD_SLUG")

    def test_junction_and_symlink_ancestry_is_rejected(self):
        slug = "links"
        self.assertTrue(self.put(slug, "keep.txt", b"keep")["ok"])
        slug_dir = self.workspace / slug
        (self.outside / "secret.txt").write_bytes(b"outside")
        junction = slug_dir / "junc"
        res = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(self.outside)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        try:
            ack = self.put(slug, "junc/planted.txt", b"pwn")
            self.assertFalse(ack["ok"])
            self.assertEqual(ack["code"], "REPARSE_POINT")
            self.assertFalse((self.outside / "planted.txt").exists())
            ack = self.client.request({"type": "sync_delete", "id": "dj", "slug": slug, "paths": ["junc/secret.txt"]})
            self.assertFalse(ack["ok"])
            self.assertTrue((self.outside / "secret.txt").exists())
            plan = self.manifest(slug, {"keep.txt": b"keep"})
            self.assertEqual(plan["extra"], [], "junction contents must not be enumerated")
            fg = self.client.request({"type": "file_get", "id": "fgj", "slug": slug, "path": "junc/secret.txt"})
            self.assertFalse(fg["ok"])
            # A reparse point inside the workspace blocks a run before Claude is launched.
            _, done = self.run_to_done(slug, "EDIT")
            self.assertEqual(done["status"], "error")
            self.assertEqual(done["code"], "REPARSE_POINT")
        finally:
            os.rmdir(junction)
        link = slug_dir / "link.txt"
        try:
            os.symlink(self.outside / "secret.txt", link)
        except OSError:
            return  # symlink creation needs Developer Mode / SeCreateSymbolicLinkPrivilege
        try:
            ack = self.put(slug, "link.txt", b"overwrite")
            self.assertFalse(ack["ok"])
            self.assertEqual((self.outside / "secret.txt").read_bytes(), b"outside")
        finally:
            os.remove(link)

    def test_run_streams_events_and_returns_post_run_diff(self):
        slug = "runproj"
        seed = {"keep.txt": b"unchanged\n", "mod.txt": b"line1\n", "del.txt": b"bye\n"}
        for path, data in seed.items():
            self.assertTrue(self.put(slug, path, data)["ok"])
        prompt = "EDIT please -- unicode h\u00e9llo \u4e16\u754c; & | > \"quoted\""
        events, done = self.run_to_done(slug, prompt, model="sonnet", effort="high",
                                        resume_session_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", max_turns=7)
        self.assertEqual(done["status"], "ok", done)
        self.assertEqual(done["exit_code"], 0)
        self.assertEqual(done["session_id"], SESSION_ID)
        self.assertEqual(done["error"], "")

        seqs = [e["seq"] for e in events]
        self.assertEqual(seqs, list(range(1, len(events) + 1)))
        kinds = {e["kind"] for e in events}
        self.assertTrue({"status", "text", "tool_use", "tool_result", "stderr"} <= kinds, kinds)
        for e in events:
            self.assertRegex(e["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
            self.assertIsInstance(e["meta"], dict)
        texts = [e["text"] for e in events if e["kind"] == "text"]
        args = json.loads(next(t for t in texts if t.startswith("ARGS="))[5:])
        self.assertEqual(args[:10], ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                                     "--model", "sonnet", "--max-turns", "7", "--effort"])
        self.assertIn("high", args)
        self.assertEqual(args[args.index("--resume") + 1], "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
        self.assertEqual(args[args.index("--allowedTools") + 1], "Read,Grep,Glob,Edit,Write")
        self.assertFalse(any("EDIT" in a for a in args), "prompt must never be on the command line")
        self.assertIn("PROMPT=" + prompt, texts)
        tool_use = next(e for e in events if e["kind"] == "tool_use")
        self.assertEqual(tool_use["title"], "Write")
        self.assertEqual(tool_use["meta"]["tool_use_id"], "toolu_1")
        tool_result = next(e for e in events if e["kind"] == "tool_result")
        self.assertEqual(tool_result["text"], "File written")
        self.assertEqual(tool_result["meta"]["name"], "Write")
        self.assertIs(tool_result["meta"]["is_error"], False)
        stderr_texts = [e["text"] for e in events if e["kind"] == "stderr"]
        self.assertIn("mock warning on stderr", stderr_texts)
        self.assertIn("this line is not json", stderr_texts)
        init = next(e for e in events if e["title"] == "init")
        self.assertEqual(init["meta"]["session_id"], SESSION_ID)
        result = next(e for e in events if e["title"] == "result")
        self.assertEqual(result["text"], "All done")
        self.assertEqual(result["meta"]["num_turns"], 2)

        changed = {c["path"]: c for c in done["changed"]}
        self.assertEqual(sorted(changed), ["deep/er/x.py", "del.txt", "mod.txt", "new.txt"])
        self.assertEqual(changed["new.txt"]["op"], "added")
        self.assertEqual(base64.b64decode(changed["new.txt"]["content_b64"]), b"brand new\n")
        self.assertEqual(changed["new.txt"]["sha256"], sha256(b"brand new\n"))
        self.assertEqual(changed["new.txt"]["size"], len(b"brand new\n"))
        self.assertEqual(changed["mod.txt"]["op"], "modified")
        self.assertEqual(base64.b64decode(changed["mod.txt"]["content_b64"]), b"line1\nappended\n")
        self.assertEqual(changed["del.txt"]["op"], "deleted")
        self.assertEqual(changed["del.txt"]["content_b64"], "")
        self.assertEqual(changed["deep/er/x.py"]["op"], "added")

        # Forbidden outputs exist in the guest but never leave it; the next sync still works.
        self.assertTrue((self.workspace / slug / ".env").exists())
        plan = self.manifest(slug, {"keep.txt": seed["keep.txt"]})
        self.assertEqual(sorted(plan["extra"]), ["deep/er/x.py", "mod.txt", "new.txt"])

    def test_bash_flag_failed_result_and_validation_errors(self):
        slug = "flags"
        self.assertTrue(self.put(slug, "a.txt", b"a")["ok"])
        events, done = self.run_to_done(slug, "FAIL now", allow_bash=True, effort="auto")
        self.assertEqual(done["status"], "error")
        self.assertEqual(done["exit_code"], 1)
        self.assertIn("error_max_turns", done["error"])
        self.assertEqual(done["changed"], [])
        for bad in ({"model": "opus; rm -rf"}, {"effort": "ultra"}, {"max_turns": 0}, {"max_turns": 501},
                    {"max_turns": True}, {"timeout_sec": -1}, {"timeout_sec": 1}, {"timeout_sec": 29},
                    {"timeout_sec": 86401}, {"timeout_sec": False}, {"resume_session_id": "--dangerous"},
                    {"prompt": "   "}, {"slug": "../up"}):
            with self.subTest(bad=bad):
                _, done = self.run_to_done(slug, "EDIT", **bad)
                self.assertEqual(done["status"], "error")
                self.assertTrue(done["error"])

    def test_mid_run_cancel_kills_job_object_tree(self):
        slug = "cancelproj"
        self.assertTrue(self.put(slug, "a.txt", b"a")["ok"])
        run_id = "run-cancel-1"
        self.client.send({"type": "run_start", "id": "s1", "run_id": run_id, "slug": slug, "prompt": "SLEEP forever",
                          "model": "opus", "effort": "auto", "allow_bash": False, "resume_session_id": "",
                          "max_turns": 500, "timeout_sec": 0})
        self.client.recv_match(lambda f: f.get("type") == "run_event" and f.get("text") == "sleeping", timeout=30)
        pid_file = self.workspace / slug / "grandchild.pid"
        self.assertTrue(wait_until(pid_file.exists, 10))
        grandchild = int(pid_file.read_text())
        self.assertTrue(pid_alive(grandchild))

        # While the run is active: sync is locked and a second run is refused, but ping still works.
        busy = self.put(slug, "b.txt", b"b")
        self.assertFalse(busy["ok"])
        self.assertEqual(busy["code"], "RUN_ACTIVE")
        pong = self.client.request({"type": "ping", "id": "p-busy"})
        self.assertIs(pong["run_active"], True)
        other = FrameClient(self.port)
        try:
            other.send({"type": "run_start", "id": "s2", "run_id": "run-other", "slug": slug, "prompt": "EDIT"})
            refused = other.recv_match(lambda f: f.get("type") == "run_done", timeout=15)
            self.assertEqual(refused["status"], "error")
            self.assertEqual(refused["code"], "RUN_BUSY")
            nf = other.request({"type": "run_cancel", "id": "c0", "run_id": "nope"})
            self.assertFalse(nf["ok"])
        finally:
            other.close()

        started = time.monotonic()
        self.client.send({"type": "run_cancel", "id": "c1", "run_id": run_id})
        order = []
        while True:
            frame = self.client.recv(20)
            if frame["type"] in ("cancel_ack", "run_done"):
                order.append(frame)
            if frame["type"] == "run_done":
                break
        self.assertEqual([f["type"] for f in order], ["cancel_ack", "run_done"])
        self.assertTrue(order[0]["ok"])
        self.assertEqual(order[0]["id"], "c1")
        done = order[1]
        self.assertEqual(done["status"], "cancelled")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(done["session_id"], SESSION_ID)
        self.assertIn("grandchild.pid", [c["path"] for c in done["changed"]])
        self.assertTrue(wait_until(lambda: not pid_alive(grandchild), 10), "job object must kill the grandchild")
        self.assertTrue(self.put(slug, "b.txt", b"b")["ok"], "sync unlocks after the run")

    def test_timeout_and_connection_drop_terminate_runs(self):
        slug = "timeoutproj"
        self.assertTrue(self.put(slug, "a.txt", b"a")["ok"])
        started = time.monotonic()
        _, done = self.run_to_done(slug, "SLEEP", timeout=60, timeout_sec=30)
        self.assertEqual(done["status"], "timeout")
        self.assertGreaterEqual(time.monotonic() - started, 28)
        self.assertLess(time.monotonic() - started, 50)
        grandchild = int((self.workspace / slug / "grandchild.pid").read_text())
        self.assertTrue(wait_until(lambda: not pid_alive(grandchild), 10))

        (self.workspace / slug / "grandchild.pid").unlink()
        dropper = FrameClient(self.port)
        # Omitted timeout_sec defaults to 0 (unlimited), yet socket disconnect must still kill the job immediately.
        dropper.send({"type": "run_start", "id": "s", "run_id": "run-drop", "slug": slug, "prompt": "SLEEP"})
        dropper.recv_match(lambda f: f.get("text") == "sleeping", timeout=30)
        pid_file = self.workspace / slug / "grandchild.pid"
        self.assertTrue(wait_until(pid_file.exists, 10))
        grandchild = int(pid_file.read_text())
        dropper.close()
        self.assertTrue(wait_until(lambda: not pid_alive(grandchild), 15), "connection drop must cancel the run")
        self.assertTrue(wait_until(lambda: self.client.request({"type": "ping", "id": "pp"})["run_active"] is False, 15))

    def test_framing_errors(self):
        self.client.send_raw(b"{not json")
        err = self.client.recv()
        self.assertEqual((err["type"], err["code"]), ("error", "BAD_JSON"))
        self.client.send_raw(b"[1,2]")
        self.assertEqual(self.client.recv()["code"], "BAD_MESSAGE")
        err = self.client.request({"type": "teleport", "id": "u1"})
        self.assertEqual((err["type"], err["code"]), ("error", "UNKNOWN_TYPE"))
        # Framing violations cannot be resynchronised: FRAME_INVALID error frame, then the connection drops.
        self.client.send_raw(b"\xff\xfe\x00")
        self.assertEqual(self.client.recv(10)["code"], "FRAME_INVALID")
        with self.assertRaises((EOFError, ConnectionError)):
            self.client.recv(10)

        oversized = FrameClient(self.port)
        try:
            oversized.sock.sendall(struct.pack(">I", MAX_FRAME + 1))
            err = oversized.recv(10)
            self.assertEqual((err["type"], err["code"]), ("error", "FRAME_INVALID"))
            with self.assertRaises((EOFError, ConnectionError)):
                oversized.recv(10)
        finally:
            oversized.close()
        after = FrameClient(self.port)
        try:
            self.assertEqual(after.request({"type": "ping", "id": "after"})["type"], "pong")
        finally:
            after.close()

    def test_large_file_inline_budget_and_file_get(self):
        slug = "bigproj"
        self.assertTrue(self.put(slug, "seed.txt", b"s")["ok"])
        blob = os.urandom(3 * 1024 * 1024)
        big = FrameClient(self.port)
        try:
            ack = big.request({"type": "sync_put", "id": "big", "slug": slug, "path": "blob.bin",
                               "content_b64": base64.b64encode(blob).decode(), "sha256": sha256(blob)})
            self.assertTrue(ack["ok"], ack)
            too_big = os.urandom(4 * 1024 * 1024 + 1)
            ack = big.request({"type": "sync_put", "id": "big2", "slug": slug, "path": "huge.bin",
                               "content_b64": base64.b64encode(too_big).decode(), "sha256": sha256(too_big)})
            self.assertFalse(ack["ok"])
            self.assertEqual(ack["code"], "TOO_LARGE")
        finally:
            big.close()
        self.assertEqual((self.workspace / slug / "blob.bin").read_bytes(), blob)

        # run_done must fit one 8 MiB frame: ~5 MiB inline budget, the rest via file_get, >4 MiB never.
        _, done = self.run_to_done(slug, "BIG outputs")
        self.assertEqual(done["status"], "ok", done)
        changed = {c["path"]: c for c in done["changed"]}
        self.assertEqual(sorted(changed), ["big0.bin", "big1.bin", "big2.bin", "huge.bin"])
        self.assertIs(changed["huge.bin"]["too_large"], True)
        self.assertEqual(changed["huge.bin"]["content_b64"], "")
        inline = [c for c in changed.values() if c["content_b64"]]
        omitted = [c for c in changed.values() if c.get("content_omitted")]
        self.assertEqual(len(inline), 2)
        self.assertEqual(len(omitted), 1)
        for c in inline:
            self.assertEqual(sha256(base64.b64decode(c["content_b64"])), c["sha256"])
        fetched = self.client.request({"type": "file_get", "id": "fg-big", "slug": slug, "path": omitted[0]["path"]})
        self.assertTrue(fetched["ok"])
        self.assertEqual(sha256(base64.b64decode(fetched["content_b64"])), omitted[0]["sha256"])
        huge = self.client.request({"type": "file_get", "id": "fg-huge", "slug": slug, "path": "huge.bin"})
        self.assertFalse(huge["ok"])
        self.assertEqual(huge["code"], "TOO_LARGE")

    def test_same_length_mtime_preserving_edit_is_detected(self):
        slug = "mtimeproj"
        self.assertTrue(self.put(slug, "same.txt", b"AAAA\n")["ok"])
        # Warm _hashCache via sync_manifest before fast back-to-back puts and mtime-preserving run edit.
        self.assertEqual(self.manifest(slug, {"same.txt": b"AAAA\n"})["need"], [])
        self.assertTrue(self.put(slug, "same.txt", b"CCCC\n")["ok"])
        self.assertEqual(self.manifest(slug, {"same.txt": b"AAAA\n"})["need"], ["same.txt"])
        self.assertTrue(self.put(slug, "same.txt", b"AAAA\n")["ok"])
        self.assertEqual(self.manifest(slug, {"same.txt": b"AAAA\n"})["need"], [])

        _, done = self.run_to_done(slug, "MTIME_PRESERVE")
        self.assertEqual(done["status"], "ok", done)
        changed = {c["path"]: c for c in done["changed"]}
        self.assertIn("same.txt", changed)
        self.assertEqual(changed["same.txt"]["op"], "modified")
        self.assertEqual(changed["same.txt"]["sha256"], sha256(b"BBBB\n"))
        self.assertEqual(base64.b64decode(changed["same.txt"]["content_b64"]), b"BBBB\n")
        # Subsequent sync_manifest must also reflect the new disk hash even though mtime/ctime/size matched pre-run.
        self.assertEqual(self.manifest(slug, {"same.txt": b"AAAA\n"})["need"], ["same.txt"])
        self.assertEqual(self.manifest(slug, {"same.txt": b"BBBB\n"})["need"], [])

    def test_surrogate_pair_truncation_and_unpaired_surrogate_sanitization(self):
        slug = "utf16proj"
        self.assertTrue(self.put(slug, "a.txt", b"a")["ok"])
        # Also test id and unknown-type clipping across surrogate boundaries.
        long_id = "i" * 127 + "\U0001f600" * 3
        unknown_type = "t" * 39 + "\U0001f600" * 3
        self.client.send({"type": unknown_type, "id": long_id})
        err = self.client.recv(10)
        json.dumps(err, ensure_ascii=False).encode("utf-8")
        self.assertEqual(err["id"], "i" * 127)

        events, done = self.run_to_done(slug, "SURROGATE")
        self.assertEqual(done["status"], "ok", done)
        json.dumps(done, ensure_ascii=False).encode("utf-8")
        for ev in events:
            # Must never raise UnicodeEncodeError ('surrogates not allowed').
            json.dumps(ev, ensure_ascii=False).encode("utf-8")
        texts = [e["text"] for e in events if e["kind"] == "text"]
        truncated_text = next(t for t in texts if t.startswith("aaaa"))
        head = truncated_text.split("\n...[truncated ", 1)[0]
        self.assertEqual(len(head), 15999)
        lone_text = next(t for t in texts if t.startswith("lone="))
        self.assertEqual(lone_text, "lone=\ufffd!\ufffd?")
        tool_ev = next(e for e in events if e["kind"] == "tool_use")
        self.assertTrue(tool_ev["title"].startswith("T" * 199 + "\n...[truncated "))
        stderr_evs = [e["text"] for e in events if e["kind"] == "stderr"]
        self.assertTrue(any(s.startswith("e" * 3999 + "\n...[truncated ") for s in stderr_evs))
        self.assertTrue(any(s.startswith("z" * 3999) for s in stderr_evs))

    def test_v220_unlimited_timeout_max_turns_500_and_text_delta_streaming(self):
        slug = "v220proj"
        self.assertTrue(self.put(slug, "a.txt", b"a")["ok"])
        # Omit timeout_sec to verify wire default is 0 (unlimited) and max_turns=500 is accepted.
        events, done = self.run_to_done(slug, "PARTIAL_DELTAS", max_turns=500, timeout_sec=None)
        self.assertEqual(done["status"], "ok", done)
        self.assertEqual(done["session_id"], SESSION_ID)
        for ev in events:
            json.dumps(ev, ensure_ascii=False).encode("utf-8")

        accepted = next(e for e in events if e["kind"] == "status" and e["title"] == "accepted")
        self.assertEqual(accepted["meta"]["timeout_sec"], 0)
        self.assertEqual(accepted["meta"]["max_turns"], 500)

        deltas = [e for e in events if e["kind"] == "text_delta"]
        self.assertGreaterEqual(len(deltas), 7)
        for d in deltas:
            self.assertEqual(d["title"], "delta")
            self.assertEqual(d["meta"], {})
        # First 6 deltas (before the oversized "dddd..." chunk) must reassemble split surrogates & sanitize dangling high surrogate:
        prefix_stream = "".join(d["text"] for d in deltas if not d["text"].startswith("dddd"))
        self.assertEqual(prefix_stream, "Hello world! split:\U0001f680:ok \U00020bb7 bad:\ufffd")
        big_delta = next(d["text"] for d in deltas if d["text"].startswith("dddd"))
        self.assertEqual(len(big_delta.split("\n...[truncated ", 1)[0]), 15999)

        text_blocks = [e for e in events if e["kind"] == "text"]
        self.assertEqual(len(text_blocks), 2)
        self.assertEqual(text_blocks[0]["meta"], {"from_final": True})
        self.assertEqual(text_blocks[0]["text"], "Hello world! split:\U0001f680:ok \U00020bb7")
        # Second assistant turn had no text_delta events -> meta must NOT contain from_final.
        self.assertEqual(text_blocks[1]["meta"], {})
        args = json.loads(text_blocks[1]["text"][5:])
        self.assertIn("--include-partial-messages", args)
        self.assertEqual(args[args.index("--max-turns") + 1], "500")

    # ------------------------------------------------------------------ pythonnet client
    def test_pythonnet_hvsocket_client(self):
        try:
            import clr  # noqa: F401  (pythonnet)
        except Exception:
            self.skipTest("pythonnet (clr) is not installed")
        import clr as _clr
        _clr.AddReference(str(self.dll))
        from ClaudeVMNative.HvSocket import HvSocketClient  # type: ignore

        client = HvSocketClient()
        try:
            client.ConnectLoopback("127.0.0.1", self.port, 5000)
            self.assertEqual(client.Transport, "loopback")
            client.SendFrame(json.dumps({"type": "ping", "id": "net-1"}))
            pong = json.loads(client.ReadFrame(10000))
            self.assertEqual((pong["type"], pong["id"]), ("pong", "net-1"))
            self.assertIsNone(client.ReadFrame(200))
        finally:
            client.Close()
        self.assertEqual(json.loads(HvSocketClient.PingLoopback("127.0.0.1", self.port, 5000))["type"], "pong")
        with self.assertRaises(Exception):
            HvSocketClient.PingHv("parent", "00000000-1111-2222-3333-444444444444", 2000)


if __name__ == "__main__":
    unittest.main()
