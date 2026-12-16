# Workspace Workbench — AF_HYPERV wire protocol

ClaudeVM Studio's Workspace Workbench (Option B: **AF_HYPERV + Shadow Worktree filtered sync**) moves files and
Claude Code runs between the host and the sandbox VM over a **Hyper-V socket** (VMBus). The guest needs no network
interface, no SMB share and no listening TCP port for it.

| Piece | File | Role |
| --- | --- | --- |
| Transport + agent source | `native/HvSocketBridge.cs` | One C# 5 source file, two build outputs |
| Host client library | `native/ClaudeVMHvSock.dll` | `ClaudeVMNative.HvSocket.HvSocketClient` (pythonnet / CLI) |
| Guest agent | `native/ClaudeVMGuestAgent.exe` | AF_HYPERV listener, sync, Claude Code runs (`/define:BUILD_AGENT`) |
| Build | `native/Build-HvSocket.ps1` | .NET Framework 4.x `csc.exe /langversion:5 /warn:4 /warnaserror+` |
| Installer | `bridge/admin/Install-WorkspaceAgent.ps1` | Host registry registration + guest deployment over PowerShell Direct |
| Tests | `tests/test_hvsock_build_and_protocol.py` | Build + full protocol tests over `--loopback-test` |

Both binaries are build outputs and are git-ignored. Never commit them.

## 1. Transport

| Constant | Value |
| --- | --- |
| `AF_HYPERV` | `34` |
| `SOCK_STREAM` | `1` |
| `HV_PROTOCOL_RAW` | `1` |
| `SOCKADDR_HV` | `{ USHORT Family; USHORT Reserved; GUID VmId; GUID ServiceId; }` (36 bytes) |
| `HV_GUID_PARENT` | `a42e7cda-d03f-480c-9cc2-a4de20abb878` |
| `HV_GUID_WILDCARD` | `00000000-0000-0000-0000-000000000000` |
| Default service GUID | `a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80` |

* **Guest** binds `SOCKADDR_HV{VmId = HV_GUID_WILDCARD, ServiceId = <service>}` and accepts connections. Inside a VM,
  only the parent partition can reach that listener.
* **Host** connects to `SOCKADDR_HV{VmId = <VM GUID>, ServiceId = <service>}`. Hyper-V allows this only after the
  service GUID is registered under
  `HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Virtualization\GuestCommunicationServices\<GUID>`
  (with an `ElementName` string value). The installer creates this key.
* Implementation: `System.Net.Sockets.Socket((AddressFamily)34, SocketType.Stream, (ProtocolType)1)` plus an
  `HvSocketEndPoint : EndPoint` that marshals `SOCKADDR_HV`. Connect timeouts use a worker thread plus
  `HVSOCKET_CONNECT_TIMEOUT` (`BeginConnect` cannot be used, because it binds an IP endpoint first).
* **Loopback test mode**: `ClaudeVMGuestAgent.exe --loopback-test <port>` listens on TCP `127.0.0.1:<port>` only
  (`0` picks a free port). It prints `[agent] listening loopback 127.0.0.1:<port>` on stdout and uses exactly the
  same framing and handlers. Use it for offline development and for the backend's `CLAUDEVM_HVSOCK_LOOPBACK`.

## 2. Framing

```
+----------------------------+-------------------------------+
| uint32 length (big-endian) | UTF-8 JSON object (length B)  |
+----------------------------+-------------------------------+
```

* The length covers only the payload. **Maximum frame: 8 MiB** (8 388 608 bytes).
* Each payload must be exactly one JSON object in strict UTF-8 with no duplicate keys. The agent writes ASCII-only
  JSON, escaping every non-ASCII character as `\uXXXX`.
* File bytes travel as base64 in `content_b64`. **Maximum file: 4 MiB** decoded.
* A frame header over 8 MiB, or a payload that is not valid UTF-8, cannot be resynchronised. The agent replies
  `{"type":"error","id":"","code":"FRAME_INVALID",...}` and then closes the connection.
* A JSON error, a non-object payload or an unknown `type` gets an `error` frame (`BAD_JSON`, `BAD_MESSAGE`,
  `UNKNOWN_TYPE`), and the connection stays open.
* Each frame has a 60 s timeout once its first byte arrives. Idle connections never time out.
* Replies echo the request `id`. When a request/ack pair fails, the reply has the normal reply type with
  `"ok":false,"code":"...","error":"..."`.

## 3. Messages

### ping → pong
```json
{"type":"ping","id":"p1"}
{"type":"pong","id":"p1","agent_version":"2.2.0","protocol_version":1,"workspace_root":"C:\\Users\\ClaudeUser\\Workspaces",
 "claude_found":true,"transport":"af_hyperv","run_active":false}
```

### sync_manifest → sync_plan
```json
{"type":"sync_manifest","id":"m1","slug":"my-app","files":{"src/main.py":{"sha256":"<64 hex>","size":123}}}
{"type":"sync_plan","id":"m1","ok":true,"need":["src/main.py"],"extra":["old/file.txt"],"rejected":[]}
```
* The agent hashes every regular file under `<workspace_root>\<slug>` (the directory is created if missing). It
  skips reparse points, protected paths and its own `.cvm-*.tmp` files, and caches hashes by mtime and size.
* `need` lists files that are missing or differ by SHA-256 or size. `extra` lists guest files that are absent from
  the manifest. `rejected` lists manifest keys that are unsafe or protected, or whose hash or size is invalid.
* Slugs match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`. They may not be a device name, end in `.`, or be a protected name.

### sync_put → sync_ack
```json
{"type":"sync_put","id":"u1","slug":"my-app","path":"src/main.py","content_b64":"...","sha256":"<64 hex>"}
{"type":"sync_ack","id":"u1","ok":true,"path":"src/main.py","sha256":"<64 hex>","size":123}
```
1. Path validation. The path is relative, separated by `/` or `\`, with no empty, `.` or `..` segments, and no
   `:` (blocks drives and alternate data streams). Leading `/` (rooted or UNC) is rejected, as are wildcards and
   control characters. Segments may not end in `.` or space, may not be a reserved device name (`CON`, `PRN`,
   `AUX`, `NUL`, `COM0-9`, `LPT0-9`, `CONIN$`, `CONOUT$`, `CLOCK$`, also with an extension), and may not be an
   8.3 alias such as `GIT~1`. Failures return `PATH_REJECTED`.
2. Protected paths. Any segment equal to `.git`, `.claude` or `.mcp.json`, or starting with `.env`, returns
   `PATH_FORBIDDEN`.
3. Containment. The full path must stay inside `<workspace_root>\<slug>`. No reparse point (symlink or junction)
   may appear anywhere from the workspace root down to the target. Failures return `PATH_REJECTED` or
   `REPARSE_POINT`.
4. The decoded size must be ≤ 4 MiB (`TOO_LARGE`), and the SHA-256 must match (`SHA_MISMATCH`).
5. Atomic write. Missing directories are created one at a time and re-checked. The bytes go to a
   `.cvm-<guid>.tmp` file in the same directory (write-through), which then replaces the target with
   `File.Replace`, or `File.Move` when the target does not exist.

### sync_delete → sync_ack
```json
{"type":"sync_delete","id":"d1","slug":"my-app","paths":["old/file.txt"]}
{"type":"sync_ack","id":"d1","ok":true,"deleted":["old/file.txt"],"missing":[]}
```
All paths are validated first. If any path is bad, the reply is `ok:false` with a `rejected` list, and **nothing**
is deleted. Only regular files are removed (not directories or reparse points). Directories left empty are then
pruned, up to the slug root.

`sync_*` requests are refused with `RUN_ACTIVE` while a run is in progress.

### file_get → file_data (agent extension)
```json
{"type":"file_get","id":"g1","slug":"my-app","path":"dist/bundle.js"}
{"type":"file_data","id":"g1","ok":true,"path":"dist/bundle.js","sha256":"...","size":4567,"content_b64":"..."}
```
This fetches changed files that `run_done` could not inline (`content_omitted:true`). It uses the same path rules
and the same 4 MiB limit as `sync_put`.

### run_start → run_event* → run_done
```json
{"type":"run_start","id":"s1","run_id":"r-123","slug":"my-app","prompt":"...","model":"opus","effort":"auto",
 "allow_bash":false,"resume_session_id":"","max_turns":15,"timeout_sec":0}
```
* Validation: `run_id` is 1–64 characters from `[A-Za-z0-9._-]`. `model` is `opus`, `sonnet`, `haiku` or a
  `claude-*` token. `effort` is one of `auto|low|medium|high|xhigh|max`. `resume_session_id` is empty or a UUID.
  `max_turns` is an integer 1–500 (default `15`), and `timeout_sec` is an integer `0` (unlimited / no wall-clock
  guillotine, default `0` when omitted) or 30–86400.
* The agent runs one active run at a time. A second `run_start` gets `run_done` with status `error` and code
  `RUN_BUSY`.
* **Every `run_start` produces exactly one `run_done`.** Validation failures produce it immediately.
* Run steps:
  1. **Pre-run snapshot.** Records path → SHA-256 for every regular file under `<workspace_root>\<slug>`. If the
     workspace contains any reparse point, the run fails with `REPARSE_POINT` before Claude is launched.
  2. **Launch.** Starts the unmodified official `%USERPROFILE%\.local\bin\claude.exe` (or `--mock-cli` in loopback
     tests) with `CreateProcessW`. Process setup:
     * `CREATE_SUSPENDED` → `AssignProcessToJobObject` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) → `ResumeThread`, so
       no descendant can escape the job.
     * `CREATE_NO_WINDOW`, working directory `<workspace_root>\<slug>`.
     * Only the three stdio pipe handles are inheritable (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`).
     * Arguments: `-p --output-format stream-json --verbose --include-partial-messages --model <model> --max-turns <N>`,
       plus `--effort <e>` when not `auto`, plus `--resume <uuid>` when set, plus
       `--allowedTools Read,Grep,Glob,Edit,Write[,Bash]`.
     * The **prompt goes through stdin as UTF-8**. It never appears on the command line, and no shell is involved.
  3. **Streaming.** Each stdout NDJSON line becomes zero or more `run_event` frames:
     ```json
     {"type":"run_event","run_id":"r-123","seq":1,"ts":"2026-12-15T04:57:19.123Z","kind":"text_delta","title":"delta","text":"...","meta":{}}
     ```
     | Claude stream-json | kind | title | meta |
     | --- | --- | --- | --- |
     | `system/init` | `status` | `init` | `session_id`, `model`, `tools` |
     | `stream_event` `content_block_delta` (`delta.type == "text_delta"`) | `text_delta` | `delta` | `{}` (trailing high surrogates buffered across delta boundaries) |
     | assistant `text` block | `text` | `assistant` | `{"from_final":true}` when preceded by `text_delta` chunks for that block, else `{}` |
     | assistant `thinking` block | `status` | `thinking` | |
     | assistant `tool_use` block | `tool_use` | tool name | `tool_use_id`, `name` (text = JSON input) |
     | user `tool_result` block | `tool_result` | tool name | `tool_use_id`, `is_error`, `name` |
     | `result` | `status` | `result` | `subtype`, `is_error`, `session_id`, `num_turns`, `duration_ms`, `total_cost_usd` |
     | stderr line | `stderr` | `stderr` | |
     | non-JSON stdout | `stderr` | `stdout` | |

     The agent also emits `status` events titled `accepted`, `snapshot`, `launch` (`pid`, `allowed_tools`) and
     `diff`. `seq` starts at 1 and increases by one per event within the run. Event text is capped at 16 000
     UTF-16 code units (never splitting a surrogate pair; unpaired surrogates become `\ufffd`), stdout lines at
     4 MiB, and stderr at 2 000 events.
  4. **Cancel.** `{"type":"run_cancel","id":"c1","run_id":"r-123"}` is read on the same connection while the run
     streams, or on any other connection. The agent calls `TerminateJobObject` immediately and replies
     `{"type":"cancel_ack","id":"c1","ok":true,"run_id":"r-123"}`. That ack is always written **before** the run's
     `run_done`. An unknown `run_id` gets `ok:false`, `RUN_NOT_FOUND`.
  5. **Timeout & disconnect.** When `timeout_sec == 0` (the default), no wall-clock timer is enforced; once an
     explicit `timeout_sec` (30–86400) passes, the job object is killed and the status is `timeout`. Regardless of
     `timeout_sec`, if the client connection drops (or sends `run_cancel`), the job object is immediately killed.
     Normal exits also terminate the job, which reaps any leftover background processes.
  6. **Post-run diff.** Compares the workspace with the pre-run snapshot. Reparse points and protected paths
     (`.git/**`, `.claude/**`, `.env*`, `.mcp.json`) are skipped.

```json
{"type":"run_done","run_id":"r-123","status":"ok|error|cancelled|timeout","session_id":"<uuid>","exit_code":0,"error":"",
 "changed":[{"path":"src/a.py","op":"added|modified|deleted","sha256":"...","size":123,"content_b64":"..."}]}
```
* `changed` is sorted by path and capped at 10 000 entries (`changed_truncated:true` when exceeded).
* Deleted entries have `sha256:""`, `size:0`, `content_b64:""`, and `base_sha256` set to the pre-run hash.
* `run_done` must fit in one 8 MiB frame. Content is inlined until about **5 MiB of raw bytes** have been used.
  Later entries get `content_omitted:true` and can be fetched with `file_get`. Files over 4 MiB, or past the
  **16 MiB total cap**, get `too_large:true` and are never transferred.
* `code` is present when the agent itself rejected or failed the run (`REPARSE_POINT`, `CLAUDE_NOT_FOUND`,
  `RUN_BUSY`, `BAD_REQUEST`, `BAD_SLUG`, `INTERNAL`). `status` is `ok` only when Claude exits with 0 and the
  `result` event does not report an error.

### Error codes
`BAD_JSON`, `BAD_MESSAGE`, `UNKNOWN_TYPE`, `FRAME_INVALID`, `BAD_REQUEST`, `BAD_SLUG`, `BAD_CONTENT`, `PATH_REJECTED`,
`PATH_FORBIDDEN`, `REPARSE_POINT`, `SHA_MISMATCH`, `TOO_LARGE`, `NOT_FOUND`, `RUN_ACTIVE`, `RUN_BUSY`, `RUN_NOT_FOUND`,
`CLAUDE_NOT_FOUND`, `WORKSPACE_TOO_LARGE`, `WORKSPACE_TOO_DEEP`, `ACCESS_DENIED`, `IO_ERROR`, `INTERNAL`.

## 4. Host API (`ClaudeVMHvSock.dll`)

```python
import clr, json
clr.AddReference(r"X:\ac-plugin\ClaudeVM-Studio\native\ClaudeVMHvSock.dll")
from ClaudeVMNative.HvSocket import HvSocketClient

c = HvSocketClient()
c.ConnectHv("<vm guid>", "a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80", 5000)   # or c.ConnectLoopback("127.0.0.1", port, 5000)
c.SendFrame(json.dumps({"type": "ping", "id": "1"}))
print(c.ReadFrame(10000))        # JSON string, or None when no frame starts within the timeout
c.Close()
HvSocketClient.PingHv("<vm guid>", "", 5000)   # one-shot ping; "" = default service GUID
```

* `ConnectHv(vmId, serviceGuid, timeoutMs)`: `vmId` is a VM GUID, `parent` or `loopback`.
* `ConnectLoopback(host, port, timeoutMs)`: loopback addresses only.
* `SendFrame(json)`: the JSON must be an object.
* `ReadFrame(timeoutMs)`: a negative timeout waits indefinitely.
* `Request(json, timeoutMs)`: returns the first reply with the same `id`.
* `Close()`, plus the `Transport` and `IsConnected` properties.
* Static helpers: `PingHv`, `PingLoopback`.

CLI: `ClaudeVMGuestAgent.exe --ping-hv <vmid|parent> [--service-id <guid>]` and `--ping-loopback <port>` print the
`pong` JSON (exit code 0), or exit with code 3 and a message on stderr.

## 5. Security and anti-detection guarantees

* **Claude Code is unmodified and unwrapped.** The agent starts the official `claude.exe` as an ordinary child
  process of the dedicated guest user, with that user's normal environment. Specifically, it does not:
  * inject environment variables, hooks, MCP servers, or settings files;
  * patch any binary or use DLL injection;
  * pass extra CLI flags beyond the documented ones above.
* **No network footprint.** VMBus traffic is not IP traffic. The guest opens no TCP or UDP listener (the loopback
  test mode binds only to 127.0.0.1 and is meant for development). Nothing is exposed on the guest NIC, and the
  egress gateway or proxy topology is unchanged.
* **Host secrets stay on the host.** The guest never receives `.git`, `.env*`, `.mcp.json` or `.claude`. Anything
  Claude writes to those paths stays in the guest and is never diffed back. The backend gate (`bridge/gate.py`
  rules) scans and filters files before sync. The agent enforces the same protected-path rules independently, as
  defence in depth.
* **Filesystem containment.** Path handling enforces the strict relative-path grammar, reparse-point ancestry
  checks, device-name and 8.3-alias rejection, and SHA-256-verified atomic writes. Deletes touch regular files
  only, and nothing outside `<workspace_root>\<slug>` is touched.
* **Process containment.** A Win32 Job Object with kill-on-close holds the whole process tree; there is no
  breakaway, and the child is suspended until it has been assigned to the job. Cancel, timeout and disconnect all
  kill the full tree. Only the stdio pipe handles are inherited, so no sockets leak into the child.
* **Bounded resources.** Frames are capped at 8 MiB, files at 4 MiB, the run-output content budget at 16 MiB,
  manifests at 200 000 entries, nesting at 64 levels, and connections at 8 at once.
* **Footprint.** Agent logs go to stderr only, and nothing is written outside the install and workspace
  directories. It is built as a windowless `winexe`, and its single-instance mutex is per service GUID.

## 6. Installation

1. Build on the host:
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File native\Build-HvSocket.ps1
   ```
2. Enable Hyper-V, start the sandbox VM and sign in as the dedicated guest user (for example
   `WORKSTATION-01\ClaudeUser`).
3. Register the service and deploy the agent. Run elevated:
   ```powershell
   bridge\admin\Install-WorkspaceAgent.ps1 -VMName Claude-Sandbox-VM -GuestUser WORKSTATION-01\ClaudeUser
   # or reuse the bridge config:
   bridge\admin\Install-WorkspaceAgent.ps1 -ConfigPath C:\ProgramData\ClaudeVM-Bridge\bridge.config.json
   ```
   The installer:
   * creates `HKLM\...\GuestCommunicationServices\a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80` with `ElementName`
     `ClaudeVM Workspace Agent`, and refuses to overwrite a GUID owned by something else;
   * opens a PowerShell Direct session (`New-PSSession -VMId ... -Credential ...`) as the guest user;
   * sends the agent bytes, verifies SHA-256 in the guest, and writes them to
     `%LOCALAPPDATA%\ClaudeVM\WorkspaceAgent\ClaudeVMGuestAgent.exe` via temp file + atomic replace (reparse
     points are rejected);
   * registers the hidden at-logon task `\ClaudeVM\ClaudeVM-WorkspaceAgent`: Interactive, Limited run level,
     restart on failure, no time limit. It runs
     `--workspace-root %USERPROFILE%\Workspaces --service-id <GUID>`;
   * pings the agent over AF_HYPERV to verify.
4. Useful switches:
   * `-DryRun`: prints every planned action and changes nothing; works without elevation.
   * `-SkipGuestDeploy`: registry only, or re-verify later.
   * `-Uninstall`: stops and removes the guest task and binary, then deletes the registry key, but only if the
     key's `ElementName` is ours.
   * Other options: `-ServiceId`, `-GuestInstallDir`, `-GuestWorkspaceRoot`, `-Credential`, `-SkipVerify`.
5. The backend uses `transport_mode = af_hyperv` (pythonnet + `ClaudeVMHvSock.dll`). For offline development, run
   `ClaudeVMGuestAgent.exe --loopback-test 0 --workspace-root <dir> [--mock-cli <mock.py> --mock-python <python.exe>]`
   and point the backend at it with `CLAUDEVM_HVSOCK_LOOPBACK=127.0.0.1:<port>`.

## 7. Verification

```powershell
python -B -m unittest tests/test_hvsock_build_and_protocol.py -v
```

The suite covers:
* the build: zero `warning CS`/`error CS`, and the binaries are git-ignored;
* `ping` and both CLI pings;
* incremental `sync_manifest`/`sync_put`/`sync_delete`/`file_get`;
* rejection of traversal, drive, UNC, ADS, device-name, 8.3-alias, `.git`, `.env`, `.mcp.json` and `.claude`
  paths, plus junctions and symlinks;
* streaming stream-json mapping, with argv checked and the prompt confirmed to arrive via stdin;
* `run_done` diffs (added, modified, deleted), with protected outputs filtered out;
* the inline budget, `content_omitted` + `file_get`, and `too_large`;
* mid-run `run_cancel` killing a grandchild process through the job object, plus timeouts and disconnects;
* framing errors and the installer `-DryRun`;
* `HvSocketClient` via pythonnet, when `clr` is installed.
