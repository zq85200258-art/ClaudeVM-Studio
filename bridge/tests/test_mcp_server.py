"""Queue lifecycle tests. No VM, scheduled task or network access required."""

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

    def test_status_and_wait_clean_completion(self):
        job_id = self.enqueue(wait_sec=0)["job_id"]
        self.finish(job_id)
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
        self.assertEqual(self.server._resolve_session_id("another", "auto"), SESSION)

    def test_partial_terminal_results_never_replace_sessions(self):
        self.server._save_session_id("demo", GOOD)
        self.status(official_quota=QUOTA)
        for state in ("timeout", "cancelled", "network_interrupted", "error"):
            def complete(job_id, path, seconds):
                return self.finish(job_id, state), seconds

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
        self.finish(JOB_ID, "error", error="usage policy violation")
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
$Utf8NoBom = [Text.UTF8Encoding]::new($false, $true)
$QueuedDir = Join-Path $root 'jobs\queued'
$RunningDir = Join-Path $root 'jobs\running'
$CompletedDir = Join-Path $root 'jobs\completed'
$CancelDir = Join-Path $root 'jobs\cancel'
$StatusPath = Join-Path $root 'status.json'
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

. $functions['Update-Heartbeat']
Update-Heartbeat
$status = Read-Json $StatusPath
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
Recover-OrphanedRunningJobs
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
foreach ($path in @($stale, $oldStatus)) {
    [IO.File]::WriteAllText($path, '{}')
    [IO.File]::SetLastWriteTimeUtc($path, $now.AddHours(-2))
}
[IO.File]::WriteAllText($fresh, '{}')
Clear-StaleAtomicTemps $now
if ([IO.File]::Exists($stale) -or [IO.File]::Exists($oldStatus) -or
    -not [IO.File]::Exists($fresh)) { throw 'Progress temp cleanup' }
$record = Read-Json "$CompletedDir\$orphan\result.json"
if ($record.state -ne 'error' -or $record.model -ne 'sonnet' -or $null -ne $record.official_quota -or
    [IO.File]::Exists("$RunningDir\$orphan.json")) { throw 'Orphan recovery' }
Write-JobResult -JobId $orphan -State 'error' -RateLimits @{ source = 'cli' }
$record = Read-Json "$CompletedDir\$orphan\result.json"
if ($record.rate_limits.source -ne 'cli' -or $null -ne $record.official_quota) { throw 'CLI limits without cache' }
. $functions['Get-SafeField']
foreach ($info in @(@{}, [pscustomobject]@{}, @{ official_usage = @{ used = 7 } }, [pscustomobject]@{ official_usage = @{ used = 7 } })) {
    $script:CachedGuestInfo = $info
    Update-Heartbeat
    $status = Read-Json $StatusPath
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
    foreach ($key in $fixture.Keys) {
        if ($key -eq 'rate_limits') { continue }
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
        if ($case -eq 'top') { $reply.rate_limits = @{ source = 'top' } }
        Write-AtomicJson "$run\result.json" $reply
    }
}

$startedAt = [DateTime]::UtcNow
$index = 0
foreach ($case in @('completed','top','cancel','salvage','empty','early','miss','nullStart')) {
    $index++
    $id = "job-20261215-123456-abcde00$index"
    $run = Join-Path $GuestControlRoot "runs\$id"
    $fixture = @{
        job_id = $id; pid = 123; state = 'running'; updated_at = '2026-12-15T12:34:56Z'
        elapsed_ms = 3456; session_id = '12acde78-a02b-4e34-8bed-e8a5f1b64aba'; turns_seen = 2
        last_event_type = 'tool'; last_tool = 'Read'; partial_chars = 5; api_retry_count = 0
        rate_limits = @{ source = 'progress' }
    }
    $script:polls = $script:reconnects = $script:launches = 0
    $delayed = $case -in @('miss','nullStart')
    $script:clearedEarly = $false
    $script:alive = $case -ne 'miss'
    [IO.File]::WriteAllText("$QueuedDir\$id.json", '{}')
    $null = Invoke-QueuedJob -QueuedFile (Get-Item -LiteralPath "$QueuedDir\$id.json")
    $result = Read-Json "$CompletedDir\$id\result.json"
    if ([IO.File]::Exists("$RunningDir\$id.json") -or [IO.File]::Exists("$RunningDir\$id.progress.json")) {
        throw "Running files left for $case"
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
    if ($delayed -and ($script:polls -ne 2 -or $script:clearedEarly)) { throw "Premature cleanup for $case" }
    if ($script:reconnects -ne [int](-not $delayed) -or $result.session_id -ne $fixture.session_id -or
        $result.official_quota.used -ne 9) { throw "Reconnect or result for $case" }
    $status = Read-Json $StatusPath
    if ($status.active_job_progress.turns_seen -ne 2) { throw 'Missing heartbeat progress' }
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
