"""Exercise the real guest runner with an isolated, offline streaming CLI."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid


RUNNER = Path(__file__).resolve().parents[1] / "admin" / "Guest-RunClaude.ps1"

# Load the runner's own job object code as the guest installer would. Only
# the file reader supplied by the installer needs a stand-in for these tests.
BOOTSTRAP = r"""
param([string]$Runner, [int]$TimeoutSec)
$ErrorActionPreference = 'Stop'
$source = [IO.File]::ReadAllText($Runner)
$helper = [regex]::Match($source, '(?s)BEGIN_GUEST_JOB_HELPER(.*?)END_GUEST_JOB_HELPER')
if (-not $helper.Success) { throw 'Missing guest job helper' }
Add-Type -TypeDefinition ($helper.Groups[1].Value + @'
public static class BridgeFileBoundary {
    public static object Read(string path, long limit) {
        byte[] bytes = System.IO.File.ReadAllBytes(path);
        if (bytes.Length > limit) throw new System.IO.IOException("Output too large");
        return new { Bytes = bytes };
    }
}
'@)

# The runner requires a native claude.exe. Forward its inherited pipes and
# the test's simple CLI arguments to claude.cmd in the guest bin directory.
$exe = Join-Path $PSScriptRoot 'profile\.local\bin\claude.exe'
Add-Type -OutputAssembly $exe -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.Diagnostics;
class Launcher {
    static int Main(string[] options) {
        string cmd = AppDomain.CurrentDomain.BaseDirectory + "claude.cmd";
        System.IO.File.WriteAllLines(AppDomain.CurrentDomain.BaseDirectory + "options.txt", options);
        string line = "/d /s /c \"\"" + cmd + "\" " + String.Join(" ", options) + "\"";
        var info = new ProcessStartInfo(Environment.GetEnvironmentVariable("ComSpec"), line);
        info.UseShellExecute = false;
        using (var child = Process.Start(info)) {
            child.WaitForExit();
            return child.ExitCode;
        }
    }
}
'@

$options = @{
    JobId = 'test'
    Mode = 'code'
    PromptFile = Join-Path $PSScriptRoot 'prompt.txt'
    GuestProfileDir = Join-Path $PSScriptRoot 'profile'
    GuestWorkspaceRoot = Join-Path $PSScriptRoot 'workspace'
    GuestControlRoot = Join-Path $PSScriptRoot 'control'
    StreamCache = 'cli-rate-limits.json'
    CacheMutex = [guid]::NewGuid().ToString('N')
    TimeoutSec = $TimeoutSec
}
if ($env:TEST_CASE -eq 'disabled') {
    $options.MaxTurns = 500
    $options.MaxApiErrorRetries = 0
}
if ($env:TEST_CASE -eq 'complete') {
    $options.Remove('TimeoutSec')
    $options.Model = 'claude-opus-5-6[1m]'
}
if ($env:TEST_CASE -eq 'write') {
    # Exercise the transcript parser without the runner's globals or factory.
    & {
        Set-StrictMode -Version Latest
        $ast = [scriptblock]::Create($source).Ast
        foreach ($node in $ast.EndBlock.Statements) {
            if ($node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
                $node.Name -in @('Get-QuotaField','Read-ClaudeOutput')) {
                . ([scriptblock]::Create($node.Extent.Text))
            }
        }
        foreach ($invalid in @("opus`n", "opus;calc", ('a' * 121), @('opus'), 4)) {
            $frame = @{ type = 'system'; subtype = 'init'; model = $invalid }
            $bad = Read-ClaudeOutput -Text ($frame | ConvertTo-Json -Compress)
            if ($null -ne $bad.resolved_model) { throw 'Unsafe model telemetry' }
        }
        $state = Read-ClaudeOutput -Text '{"type":"system","subtype":"init","model":"opus"}'
        if ($state.resolved_model -cne 'opus') { throw 'Init model' }
        Read-ClaudeOutput -State $state -Text '{"type":"message_start","message":{"model":"claude-opus-5-5"}}'
        if ($state.resolved_model -cne 'claude-opus-5-5') { throw 'Message model' }
        Read-ClaudeOutput -State $state -Text '{"type":"stream_event","event":{"type":"message_start","message":{"model":"claude-opus-5-6"}}}'
        if ($state.resolved_model -cne 'claude-opus-5-6') { throw 'Stream model' }
        $start = '{"type":"tool_use","name":"MultiEdit","input":{"file_path":"lib/a.py"}}'
        Read-ClaudeOutput -State $state -Text ('{"type":"stream_event","event":{"type":"content_block_start","content_block":' + $start + '}}')
        $fragment = '{"edits":[{"old_string":"skip","new_string":"first"},{"new_string":"last'
        $frame = @{ type = 'stream_event'; event = @{ type = 'content_block_delta'
            delta = @{ type = 'input_json_delta'; partial_json = $fragment } } }
        Read-ClaudeOutput -State $state -Text ($frame | ConvertTo-Json -Compress -Depth 5)
        if ($state.active_tool_target -ne 'lib/a.py' -or $state.live_preview_text -ne 'last') { throw 'MultiEdit delta' }
        Read-ClaudeOutput -State $state -Text '{"type":"user"}'
        if ($state.phase -ne 'thinking' -or $state.active_tool -or $state.tool_stream_bytes -or
            $state.live_preview_text -ne 'last' -or $state.live_preview_kind -ne 'tool_write') { throw 'Tool result hold' }
        Read-ClaudeOutput -State $state -Text '{"type":"stream_event","event":{"type":"message_start"}}'
        if ($state.live_preview_text -or $state.live_preview_kind -ne 'thinking') { throw 'Turn preview reset' }
    }
}
& $Runner @options | Out-Null
"""

MOCK_CMD = r"""@echo off
powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0claude.ps1" %*
"""

MOCK_PS1 = r"""
$ErrorActionPreference = 'Stop'

function Read-LiveFile([string]$Path) {
    for ($attempt = 0; $attempt -le 20; $attempt++) {
        if ($attempt -gt 0) { Start-Sleep -Milliseconds 25 }
        try {
            # ReadAllText also raises IOException if the file is not there yet.
            $text = [IO.File]::ReadAllText($Path)
            if ($text.Length) { return $text }
        } catch [System.IO.IOException] {
            if ($attempt -eq 20) { throw }
        }
    }
    throw "Live file is still empty: $Path"
}

# Leave the prompt pipe unread when the CLI rejects the request at startup.
$scenario = if ($env:TEST_CASE -eq 'early_auth') { 'early_auth' } else { [Console]::In.ReadToEnd().Trim() }
$initial = Read-LiveFile "$env:TEST_RUN\progress.json" | ConvertFrom-Json
if ($initial.partial_chars -ne 0 -or $initial.state -ne 'running') { throw 'Missing initial progress' }
if ($null -ne $initial.session_id) { throw 'Expected a null initial session ID' }
if ($initial.phase -ne 'starting' -or $initial.stream_frames_seen -or $initial.last_stream_at -or
    $initial.live_preview_kind -ne 'thinking') { throw 'Invalid initial telemetry' }
[IO.File]::WriteAllText("$PWD\notes.txt", 'Edited during run')
'{"type":"rate_limit_event","rate_limit_info":{"rateLimitType":"five_hour","utilization":0.25,"status":"allowed"}}'
'{"type":"system","rate_limits":{"seven_day":{"used_percent":12}}}'
if ($scenario -eq 'error') {
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Earlier"}]}}'
    @{type='stream_event'; event=@{type='message_start'}; session_id=$env:TEST_SESSION} | ConvertTo-Json -Compress
} else {
    @{type='system'; subtype='init'; model='claude-opus-5-5'; session_id=$env:TEST_SESSION} | ConvertTo-Json -Compress
    if ($scenario -eq 'snapshots') {
        '{"type":"stream_event","event":{"type":"message_start","message":{"id":"msg_1"}}}'
        '{"type":"assistant","message":{"id":"msg_1","content":[{"type":"text","text":"Hello world"}]}}'
        '{"type":"assistant","message":{"id":"msg_1","content":[{"type":"tool_use","name":"Edit"}]}}'
        '{"type":"result","subtype":"success","is_error":false}'
        exit 0
    }
    '{"type":"stream_event","event":{"type":"message_start"}}'
}
if ($scenario -eq 'write') {
    function Send-JsonDelta([string]$Fragment) {
        @{ type = 'stream_event'; event = @{ type = 'content_block_delta'
            delta = @{ type = 'input_json_delta'; partial_json = $Fragment } } } | ConvertTo-Json -Compress -Depth 5
    }
    function Capture-Write([string]$Name, [int]$Bytes, [bool]$WaitForFile) {
        for ($i = 0; $i -lt 160; $i++) {
            Start-Sleep -Milliseconds 50
            $raw = Read-LiveFile "$env:TEST_RUN\progress.json"
            $sample = $raw | ConvertFrom-Json
            if ($sample.tool_stream_bytes -lt $Bytes -or ($WaitForFile -and -not $sample.workspace_files.Count)) {
                continue
            }
            [IO.File]::WriteAllText("$env:TEST_RUN\$Name.json", $raw)
            [IO.File]::WriteAllText("$env:TEST_RUN\$Name.txt", (Read-LiveFile "$env:TEST_RUN\partial-response.txt"))
            return
        }
        throw "Missing streamed Write progress for $Name"
    }
    '{"type":"stream_event","event":{"type":"content_block_start","content_block":{"type":"thinking"}}}'
    '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello "}}}'
    '{"type":"stream_event","event":{"type":"content_block_start","content_block":{"type":"tool_use","name":"Write","input":{}}}}'
    $target = $PWD.Path.ToUpperInvariant().Replace('\','/') + '\src\app.py'
    $first = '{"file_path":' + (ConvertTo-Json -InputObject $target -Compress) + ',"content":"line\n\t\"quoted\"\\tail\'
    Send-JsonDelta $first
    Capture-Write 'first' ([Text.Encoding]::UTF8.GetByteCount($first)) $false
    $second = 'n{\"content\": \"nested\", \"file_path\": \"fake\"}\u12'
    Send-JsonDelta $second
    Capture-Write 'second' ([Text.Encoding]::UTF8.GetByteCount($first + $second)) $true
    Send-JsonDelta '34\/ok\r\b\f"}'
    '{"type":"stream_event","event":{"type":"content_block_stop"}}'
    Capture-Write 'closed' ([Text.Encoding]::UTF8.GetByteCount($first + $second) + 1) $false
    '{"type":"user","message":{"content":[{"type":"tool_result"}]}}'
    '{"type":"stream_event","event":{"type":"content_block_start","content_block":{"type":"tool_use","name":"Edit"}}}'
    '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"world"}}}'
    '{"type":"result","subtype":"success","is_error":false}'
    exit 0
}
'{"type":"stream_event","event":{"type":"content_block_start","content_block":{"type":"tool_use","name":"Edit"}}}'

if ($scenario -eq 'early_auth') {
    '{"type":"result","is_error":true,"result":"Not logged in. Please run /login"}'
    exit 1
}
if ($scenario -eq 'burst') {
    [Console]::Error.WriteLine('E' * 80000)
    $text = 'X' * 80000
    '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"' + $text + '"}}}'
    '{"type":"assistant","message":{"content":[{"type":"text","text":"' + $text + '"}]}}'
    '{"type":"result","subtype":"success","is_error":false}'
    exit 0
}

if ($scenario -eq 'network') {
    '{"type":"assistant","message":{"content":[{"type":"text","text":"Prior turn"}]}}'
    '{"type":"stream_event","event":{"type":"message_start"}}'
    $reset = '{"type":"system","subtype":"api_error","error":{"code":"ECONNRESET"}}'
    $reset
    # Ensure the first error alone does not stop the job.
    do {
        Start-Sleep -Milliseconds 50
        $progress = Read-LiveFile "$env:TEST_RUN\progress.json" | ConvertFrom-Json
    } until ($progress.api_retry_count -eq 1)
    $reset
} else {
    $dropped = '{"type":"error","message":"connection dropped"}'
    if ($scenario -eq 'recover') { $dropped }
    '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello "}}}'
    '{"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"world"}}}'
    if ($scenario -eq 'error') {
        '{"type":"assistant","error":"unknown","message":{"content":[{"type":"text","text":"API error"}]}}'
        '{"type":"result","session_id":"bad","is_error":true,"result":"CLI failure"}'
        exit 1
    }
    if ($scenario -eq 'missing') { exit 0 }
    if ($scenario -eq 'disabled') {
        $dropped
        $dropped
        '{"type":"result","subtype":"success","is_error":false}'
        exit 0
    }
    if ($scenario -in 'complete', 'recover') {
        if ($scenario -eq 'recover') { $dropped }
        '{"type":"assistant","message":{"model":"claude-opus-5-6","content":[{"type":"text","text":"Hello world"}]}}'
        if ($scenario -eq 'recover') { $dropped }
        # No result text to mask a duplicated stream buffer.
        '{"type":"result","subtype":"success","is_error":false,"modelUsage":{"claude-opus-5-6":{"inputTokens":20,"costUSD":0.25,"prompt":"omit"},"bad key":{"inputTokens":9}}}'
        exit 0
    }
    if ($scenario -eq 'cancel') {
        do {
            Start-Sleep -Milliseconds 50
            $live = Read-LiveFile "$env:TEST_RUN\progress.json" | ConvertFrom-Json
        } until ($live.partial_chars -eq 11)
        if ((Read-LiveFile "$env:TEST_RUN\partial-response.txt") -ne 'Hello world') {
            throw 'Missing live text'
        }
        [IO.File]::WriteAllText("$env:TEST_RUN\cancel.request", '')
    }
}
# Longer than the harness deadline. An interrupted job must stop the live CLI.
Start-Sleep -Seconds 60
"""


@unittest.skipUnless(os.name == "nt", "Requires Windows PowerShell and job objects")
class LongJobRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "control" / "runs" / "test"
        self.bin_dir = self.root / "profile" / ".local" / "bin"
        self.bin_dir.mkdir(parents=True)
        self.workspace = self.root / "workspace" / "default"
        self.workspace.mkdir(parents=True)
        self.session = str(uuid.uuid4())
        (self.root / "run.ps1").write_text(BOOTSTRAP, encoding="ascii")
        (self.bin_dir / "claude.cmd").write_text(MOCK_CMD, encoding="ascii")
        (self.bin_dir / "claude.ps1").write_text(MOCK_PS1, encoding="ascii")

    def run_job(self, scenario, timeout_sec=0, *, prompt=None):
        (self.root / "prompt.txt").write_text(scenario if prompt is None else prompt, encoding="ascii")
        env = dict(
            os.environ, TEST_SESSION=self.session, TEST_RUN=str(self.run_dir), TEST_CASE=scenario,
            TEMP=str(self.root), TMP=str(self.root),
        )
        env.pop("CLAUDE_CONFIG_DIR", None)
        proc = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                "Bypass", "-File", "run.ps1", "-Runner", str(RUNNER),
                "-TimeoutSec", str(timeout_sec),
            ],
            cwd=self.root, env=env, capture_output=True, timeout=25,
            encoding="utf-8", errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        result = json.loads((self.run_dir / "result.json").read_text(encoding="utf-8"))
        options = (self.bin_dir / "options.txt").read_text().splitlines()
        self.assertIn("--include-partial-messages", options)
        if scenario == "complete":
            self.assertEqual(options[options.index("--model") + 1], "claude-opus-5-6[1m]")
        expected_turns = "500" if scenario == "disabled" else "50"
        self.assertEqual(options[options.index("--max-turns") + 1], expected_turns)
        self.assertEqual(result["changed_files"], ["notes.txt"], result)
        self.assertEqual((self.run_dir / "outputs" / "notes.txt").read_bytes(), b"Edited during run")
        cache_path = self.root / "control" / "state" / "cli-rate-limits.json"
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self.progress = json.loads((self.run_dir / "progress.json").read_text(encoding="utf-8"))
        pid_meta = json.loads((self.run_dir / "claude-runner.pid.json").read_text(encoding="utf-8"))
        self.assertGreater(self.progress["pid"], 0)
        self.assertEqual(self.progress["pid"], pid_meta["pid"])
        self.assertEqual(self.progress["session_id"], self.session)
        for rates in (cache, self.progress["rate_limits"], result["raw_cli_meta"]["rate_limits"]):
            self.assertEqual(rates["five_hour"]["used_percent"], 25)
            self.assertEqual(rates["seven_day"]["used_percent"], 12)
        self.assertEqual(self.progress["last_tool"], "Edit")
        return result

    def assert_response(self, result, state, text):
        meta = result["raw_cli_meta"]
        if state != "completed":
            self.assertIs(meta["partial"], True)
        self.assertEqual(meta["turns_seen"], self.progress["turns_seen"])
        self.assertEqual(meta["api_retry_count"], self.progress["api_retry_count"])
        partial = (self.run_dir / "partial-response.txt").read_text(encoding="utf-8")
        self.assertEqual(partial, text, result)
        self.assertEqual(
            (result["state"], result["response_text"], result["session_id"]),
            (state, text, self.session),
        )

    def test_live_write_preview_across_unfinished_strings_and_escapes(self):
        self.assert_response(self.run_job("write"), "completed", "Hello world")
        first, second, closed = [
            json.loads((self.run_dir / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("first", "second", "closed")
        ]
        for name, sample in (("first", first), ("second", second), ("closed", closed)):
            self.assertEqual(sample["phase"], "writing_file")
            self.assertEqual(sample["active_tool"], "Write")
            self.assertEqual(sample["active_tool_target"], "src/app.py")
            self.assertEqual(sample["live_preview_kind"], "tool_write")
            self.assertGreater(sample["stream_frames_seen"], 0)
            self.assertRegex(sample["last_stream_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertGreaterEqual(sample["thinking_blocks_seen"], 1)
            self.assertEqual((self.run_dir / f"{name}.txt").read_text(encoding="utf-8"), "Hello ")
            self.assertEqual(sample["partial_chars"], 6)
        self.assertGreater(second["tool_stream_bytes"], first["tool_stream_bytes"])
        self.assertGreater(closed["tool_stream_bytes"], second["tool_stream_bytes"])
        self.assertEqual(first["live_preview_text"], 'line\n\t"quoted"\\tail')
        self.assertEqual(second["live_preview_text"],
                         first["live_preview_text"] + '\n{"content": "nested", "file_path": "fake"}')
        self.assertEqual(closed["live_preview_text"], second["live_preview_text"] + '\u1234/ok\r\b\f')
        file, = second["workspace_files"]
        self.assertEqual((file["path"], file["size_bytes"]), ("notes.txt", len(b"Edited during run")))
        self.assertRegex(file["updated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual([(e["kind"], e["summary"]) for e in second["recent_events"]], [
            ("turn", "Turn 1 started"), ("thinking", "Thinking"), ("tool", "Write src/app.py"),
        ])
        self.assertEqual(self.progress["live_preview_kind"], "text")
        self.assertEqual(self.progress["live_preview_text"], "Hello world")
        self.assertEqual(self.progress["phase"], "streaming_text")
        self.assertEqual(self.progress["active_tool"], "")
        self.assertEqual(self.progress["active_tool_target"], "")
        self.assertEqual(self.progress["tool_stream_bytes"], 0)

    def test_deltas_and_assistant_describe_one_turn(self):
        result = self.run_job("complete")
        self.assertEqual(self.progress["resolved_model"], "claude-opus-5-6")
        self.assertEqual(result["resolved_model"], "claude-opus-5-6")
        self.assertEqual(result["raw_cli_meta"]["modelUsage"], {
            "claude-opus-5-6": {"inputTokens": 20, "costUSD": 0.25},
        })
        self.assert_response(result, "completed", "Hello world")
        self.assertEqual(self.progress["turns_seen"], 1)

    def test_tool_snapshot_keeps_text_and_turn_count_for_same_message(self):
        result = self.run_job("snapshots")
        self.assert_response(result, "completed", "Hello world")
        self.assertEqual(self.progress["turns_seen"], 1)

    def test_cancel_without_timeout_preserves_partial_and_workspace_edit(self):
        (self.workspace / "notes.txt").write_bytes(b"Original")
        result = self.run_job("cancel", timeout_sec=0)
        self.assertTrue((self.run_dir / "cancel.request").exists(), result)
        self.assertEqual(self.progress["last_event_type"], "content_block_delta")
        self.assert_response(result, "cancelled", "Hello world")

    def test_timeout_preserves_deltas_and_session(self):
        result = self.run_job("timeout", timeout_sec=4)
        self.assert_response(result, "timeout", "Hello world")

    def test_two_connection_resets_cut_off_stream_and_preserve_prior_turn(self):
        result = self.run_job("network")
        self.assertEqual(self.progress["api_retry_count"], 2, result)
        self.assertEqual(result["error"], "Aborted after 2 consecutive API connection errors "
                         "(ECONNRESET) to prevent silent retry quota burn")
        self.assert_response(result, "network_interrupted", "Prior turn")

    def test_content_resets_consecutive_errors(self):
        result = self.run_job("recover", timeout_sec=-1)
        self.assert_response(result, "completed", "Hello world")
        self.assertEqual(self.progress["api_retry_count"], 1)

    def test_upper_bounds_and_disabled_retry_cutoff(self):
        result = self.run_job("disabled", timeout_sec=604800)
        self.assert_response(result, "completed", "Hello world")
        self.assertEqual(self.progress["api_retry_count"], 2)

    def test_cli_error_keeps_current_turn_and_valid_session(self):
        result = self.run_job("error")
        self.assert_response(result, "error", "Hello world")
        self.assertIn("CLI failure", result["error"])
        self.assertEqual(self.progress["turns_seen"], 2)

    def test_large_prompt_early_auth_error_not_masked_by_broken_stdin(self):
        result = self.run_job("early_auth", prompt="X" * 131072)
        self.assertEqual(result["state"], "auth_required")
        self.assertIn("Not logged in", result["error"])

    def test_large_stdout_and_stderr_burst_completes_without_deadlock(self):
        result = self.run_job("burst")
        self.assertEqual(result["state"], "completed")
        self.assertEqual(len(result["response_text"]), 80000)
        self.assertEqual(result["raw_cli_meta"]["stderr"], "E" * 32768)

    def test_missing_terminal_frame_keeps_partial(self):
        self.assert_response(self.run_job("missing"), "error", "Hello world")


if __name__ == "__main__":
    unittest.main()
