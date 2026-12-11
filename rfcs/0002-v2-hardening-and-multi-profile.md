# RFC-0002 (v2 — Post-Red-Team Revised Draft)

**Status** Draft implementation plan  
**Target** Single-host Windows 11, Python 3.12, PowerShell 5.1, Hyper-V, WinForms/WebView2.

P0 secures the privileged bridge, bounds polling and disk use, and adds thinking effort. P1 adds opt-in profile catalogs, bounded RDP switching, an optional VM identity helper, and a click-only
isolation audit.
Studio binds one profile at a time. Each enabled bridge has its own daemon, queue and credentials. Switching Studio leaves independently running bridges and their clients on their installed roots.
The airlock transfers explicit staged files over PowerShell Direct. Drive mapping, host shares, timezone redirection and audio capture stay disabled. Clipboard remains a per-profile choice.

## P0.1 | Trusted installation and bounded sampling (PR-1)

### Privileged Windows boundary

- `Install-Bridge.ps1` and `Host-VMBusDaemon.ps1` use an absolute `host.python_exe`. `Find-Python` and `Get-PythonPath` accept only an eligible machine-wide installation or an administrator-staged
  embeddable runtime in `host.locked_dir`. Reject `.venv`, per-user installs and discovery via `PATH`.
- Run the elevated installer from an admin-verified release with a protected source chain. Stage runtime and approved scripts before execution.
- Before any launch or version probe, validate the executable, DLL/runtime directories and loadable files for zero reparse points and an effective NTFS DACL writable only by Administrators/SYSTEM.
  Check ownership, replacement rights on ancestors, and runtime import and DLL search paths. Launch from protected bin with a sanitized environment. Retain `-I -S -B` for the gate and validator.
- Before `Set-BridgeLockedAcl`, reject drive roots, `$env:SystemRoot`, `$env:ProgramData`, `$env:ProgramFiles` and `$env:USERPROFILE` (including aliases), and any ancestor/descendant overlap with
  `$sourceRoot` or `$bridgeRoot`. A dedicated protected child of a machine application-data directory is valid. Canonicalize case and short/long aliases and reject reparse points before ACL changes.
- Normalize `host.bridge_root` to an absolute, canonical, reparse-free local path in `locked_dir\bin\bridge.config.local.json`. The installed daemon rejects relative roots, mutable config or gate
  paths, and command-line overrides that bypass the pinned instance. Resolve relative operator paths once at install time.
- Share merged Bridge schema validation through trusted `bridge/config_loader.py`. Stage the validator and defaults in protected bin. The installer runs the protected copy before guest/task mutation
  and the daemon revalidates staged input. Isolated Python entry points load only explicit trusted peers. Enforce matching field names, types and ranges in Python and PowerShell.
- Pin `Import-SystemHyperVModule` in both scripts and the import in `backend/adapters/hyperv.py` to the Hyper-V manifest beneath `System32\WindowsPowerShell\v1.0\Modules`.
  `backend/adapters/windows.py::powershell()` passes a minimal Windows allowlist, fixed system `PSModulePath` and vetted per-call parameters. Exclude `CLAUDEVM_HTTP_TOKEN`, user module paths and
  arbitrary inherited environment variables.
- Validate Studio `network.gateway_task_name`, `bridge.daemon_task_name` and `vm.vm_name` and Bridge `gateway.task_name`, `host.daemon_task_name` and `vm.name`. Reject `*?[]` and malformed task paths.
  Canonical task keys have a leading backslash and compare case-insensitively. Split task path/leaf for exact scheduler calls and resolve VM by ID or exact local name.
- In `trace_url()`, reject whitespace and controls before parsing. Require HTTPS, a validated ASCII DNS name or allowed IP literal, and a path matching `^[A-Za-z0-9/._~-]*$`. Reject user info,
  query/fragment delimiters, invalid ports, shell metacharacters and alternate numeric host spellings. Keep existing unsafe destination checks and accept empty URLs.
- In `is_unsafe_path_str`, reject drive-relative paths such as `C:rel`, device/UNC namespaces, alternate data streams and reserved basenames including `CONIN$`, `CONOUT$`, `COM0` and `LPT0`, including
  extension aliases. In `reject_reparse_chain`, fail closed on unreadable components for write, pin and audit. A tolerant read-only config field can defer an access check, with the path unverified and
  deeper accessible components still checked.
- Reserve the strict `profile.id` validator in P0 as a precondition for the first catalog reader: ASCII full match `^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$` plus reserved device-name rejection. The
  existing `identifier()` stays scoped to its legacy callers.
- Make `gate.is_reparse_or_symlink` fail closed on `OSError`. Tighten `PROJECT_SLUG_RE` and the daemon's `$JobIdPattern` validation against device basenames and trailing dot/space. Current producers
  emit `^job-\d{8}-\d{6}-[0-9a-f]{8}$` with ASCII digits. Queue admission retains safe legacy ID shapes during upgrade. Cleanup uses only the strict producer shape.

### Stop, stage, verify and recover

1. Before any guest or live install mutation, pause submission for this instance, quiesce and drain the old daemon, then disable and stop it with a deadline. Recheck task and queue state. Abort a busy
   install without killing an active guest job or touching its staging.
2. Persist one ACL-protected recovery snapshot in `$lockedDir` before changing live files. Record prior staged bytes/absence, task registration and enabled/running state, credential pair, affected
   ACLs, guest scripts and original `settings.json` bytes/absence. Recover an interrupted install before starting another. Preserve unrelated settings when editing `statusLine`.
3. Apply host and guest changes, register/start the task, and verify fresh post-start heartbeat and refresh acknowledgement inside the rollback scope. On failure stop the new task, restore recorded
   state and resume the old task only if its runtime passes P0 checks. Keep failed recovery state protected and retryable. A third-party `statusLine` requires `-AdoptStatusLine`. Retain
   `-SkipGuestSetup` for host-only updates.
4. Bind machine-scope DPAPI entropy in `Save-MachineCredential`, `Get-InstalledCredential` and `Get-VMBusCredential` to a versioned, unambiguous encoding of resolved `VmId`, canonical `GuestUser` and
   a protected per-install random salt. Protect salt and blob as one recoverable pair. Upgrade legacy credentials via verified re-enrollment. Reject cross-VM/user swaps and failed decrypts. Runtime
   credential loading uses the protected blob.
5. Add `-StudioUserAccount` to grant the intended interactive SID only Read on `credential_xml` with traversal as needed. CLIXML decryption remains tied to its exporting Windows account. For
   over-the-shoulder UAC, use an elevated secure guest credential prompt for daemon provisioning if the elevated caller cannot decrypt that export. Studio reads its own export. Compare the credential
   principal before use.

### File ownership and output boundary

| Paths | Authority |
| --- | --- |
| `locked_dir`, executable config and daemon credential pair | Administrators/SYSTEM write. Studio receives only the explicit CLIXML read grant. |
| `jobs/completed`, daemon status/log files and their temporary locations | SYSTEM writes. Protect `jobs/completed` with Administrators/SYSTEM FullControl and interactive ReadAndExecute only. |
| `jobs/staged`, `state/client.lock`, `state/call_history.json` | User-mode MCP owns writes and staged cleanup. SYSTEM never deletes staged trees or writes call history. |
| `jobs/queued` and `jobs/running` | MCP publishes queued descriptors. The daemon claims queued to running atomically and owns active descriptors and terminal publication. |

- Secure daemon-owned directory entries against interactive replacement, including parent `DELETE_CHILD`, rename, owner and DACL rights. Grant user write access to required ingress/state locations
  only. Provision `state/status.json` first and use a protected same-volume temp directory so state ingress can retain AddFile without `DELETE_CHILD` over status. If a legacy checkout cannot protect
  the root from interactive replacement, install to a separate secured data root and keep the old queue intact until drained. Check trees on installation with the task stopped and revalidate on daemon
  startup. Refuse unsafe legacy trees and preserve them for repair.
- Require reparse-free paths in `Write-DaemonLog`, including rotation, `Write-AtomicJson`, including temps, and `Clear-StaleStatusTmpFiles`. Keep SYSTEM deletion inside protected namespaces or limited
  to validated protocol files. Privileged reads from user-controlled ingress use verified regular bounded handles. Derive staged paths from the claimed job ID and reject a mismatched `staged_dir`.
  Read and scan the same bounded staged bytes sent to the guest. User paths never choose privileged write destinations. Bound ACL repair to this instance.
- Before creating any directory or copying each guest `$relOut`, accept only printable ASCII relative paths. Reject empty/dot/parent segments, `:`, drive/UNC forms, devices, trailing dots/spaces and
  Windows-invalid characters. Canonicalize under the protected output directory, enforce strict descent and check zero reparse points on the host chain and destination. Reject case aliases and
  file/directory conflicts. Preserve transfer bounds and airlock checks.
- In `Guest-RunClaude.ps1`, use `Get-WorkspaceSnapshot` and the output copy path with explicit traversal that rejects `ReparsePoint` before opening files or descending into directories. Repeat validation on export. If the guest
  can mutate a path, verify the regular file and final-path containment from its Windows handle and read bounded bytes from that same handle. Apply the same checks to the guest result file. Publish
  host results only after validation.
- Windows Python 3.12 lacks `os.O_NOFOLLOW` and the required `dir_fd` support. Python `shutil.rmtree` and PowerShell 5.1 `Remove-Item -Recurse` are path-based. ACL ownership supplies the host boundary
  and reparse checks add defense in depth.

### Studio sampling and trace lifecycle

| Sampling keys | Visible | Hidden |
| --- | --- | --- |
| `sampling.fast_visible_sec` / `fast_hidden_sec` | 4 s | 20 s |
| `sampling.medium_visible_sec` / `medium_hidden_sec` | 15 s | 45 s |

- Run two daemon threads in `LiveBackend`. Keep the fast thread as `backend._worker` for Bridge JSON, local TCP ports and `gateway_status_path`, without jitter. Keep one `BridgeAdapter` per bound
  context for transient read recovery. The medium loop runs `HyperVAdapter.inspect()` and `ServiceAdapter.inspect()`. Read-only Hyper-V inspection stays outside `_blocks["vm"]` and avoids synchronous
  WinForms calls. Fence worker and action publication by captured config/profile generation.
- `set_visible(bool)` wakes both loops on visibility changes. Tray/form events set visibility. PR-2 adds non-blocking WebView notification. Close signals both loops, cancels trace sockets and joins
  within a bound. Both threads are daemon threads with no executor exit hook.
- Coalesce deep checks on live startup once and `socks` or `vm_relay` closed-to-open edges. Demo/example mode sends no probes. The medium loop services automatic deep requests before its next
  inspection. Network actions share one cancellable trace slot. `network_verify` requests one explicit check. Restart cancels active work, suppresses edges under `restart_in_progress`, and checks once
  after readiness. A route closure invalidates proof and cancels immediately. Capture a route generation even for action callers so a late cancelled check cannot publish.
- `sampling.deep_interval_sec` defaults to `0` (off). Explicit `300..3600` enables periodic checks with ±20% jitter. Prefer local gateway telemetry or a configured trace endpoint. Bind each result to
  its route generation, including restart, profile switch and shutdown.
- In `socks_connect` and `fetch_trace`, use a single monotonic deadline for connect, SOCKS, TLS, headers and bounded body reads. Register raw/TLS sockets before blocking and close them on
  cancellation. Use numeric or fixed loopback proxy addresses for tracing so local DNS cannot escape the deadline. Preserve `EgressAdapter.probe(cancelled=...)` and its use from `network_verify()` in
  `tests/test_live_backend.py`.
- With a configured trace URL, carry `deep_failed` and `deep_expired` through fast sampling as fallback blockers. `gateway_status` cannot turn either into `online`/ `exit_verified`. Track deep success
  time separately from fast refreshes. Evaluate freshness on publication using the bounded status age policy. Local status remains usable with no trace configured.

### PowerShell Direct sampling

- `guest_sampling.usage_interval_sec=300` and `guest_sampling.health_interval_sec=1200`. Remove the 60 s missing-exit shortcut. Skip scheduled and manual guest sampling unless `VM.State` is `Running`.
  Sampling never starts a VM. Keep the normal 15 s heartbeat.
- Bound `New-PSSession -VMId` and `Invoke-Command` in a child runspace using `[powershell]::Create()`, `BeginInvoke()` and `AsyncWaitHandle.WaitOne($timeoutMs)`. PS 5.1's VM parameter set has no
  `-Timeout`. Cancel asynchronously and remove the session within a finite abort budget. If the provider won't unwind, fail safely for task restart. Use a separate finite startup/job budget for queued
  work.
- Preserve the existing `Probe-GuestHealth -ExistingSession $session -SkipExitIpProbe` at result handling in `Invoke-QueuedJob`. Set `$postJobUsageProbed` when attempted on the existing session.
  `Update-Heartbeat` runs one fallback usage probe only if it did not run. Same-job `auth_required` wins over any post-job sample. Clear `AuthInvalidated` only on later independently verified
  re-authentication.
- Coalesce `quota_refresh_request.json` with a 5 s actual-probe debounce. If the VM is stopped, credentials are unavailable or debounce is active, leave the heartbeat schedule alone. Expire requests
  older than 30 s. Read bounded JSON and recheck both `requested_at` and `LastWriteTimeUtc.Ticks` before unlinking a consumed or expired request. Leave newer requests pending without a handoff lock.

## P0.2 | Section deltas and STA-safe visibility (PR-2)

Keep each existing snapshot section and metadata field. The revision map covers `mode`, `profile_name`, `vm`, `network`, `bridge`, `companion_services` and `config_summary`. Increment a section
revision for semantic changes only. Increment `snapshot_rev` once per committed change batch. Publish the values and stamp atomically under the state lock. Keep config/action generations distinct from
wire revisions.

| Entry point | Envelope `data` |
| --- | --- |
| `BackendAPI.get_snapshot()` / `get_snapshot({})` / `GET /api/v1/snapshot` | Flat `RevisionedSnapshot`, with all existing snapshot fields and `snapshot_epoch`, `snapshot_rev` and `revisions`. |
| `BackendAPI.get_snapshot_delta(cursor)` / `POST /api/v1/snapshot` | `{ full: false, snapshot_epoch, snapshot_rev, revisions, changed }`. A missing, incompatible or out-of-range cursor returns `{ full: true, snapshot }`. |

```ts
type SnapshotSection = keyof CockpitSnapshot;
type SnapshotCursor = {
  snapshot_epoch: string;
  snapshot_rev: number;
  revisions: Record<SnapshotSection, number>;
};
type RevisionedSnapshot = CockpitSnapshot & SnapshotCursor;
type SnapshotDelta =
  | ({ full: false; changed: Partial<CockpitSnapshot> } & SnapshotCursor)
  | { full: true; snapshot: RevisionedSnapshot };
```

- Add the POST route in `ApiHandler.do_POST` before generic action dispatch. Reuse existing envelope, origin/auth, JSON shape, maximum body and deadline checks. For a valid same-epoch cursor return
  whole values for sections with changed revisions and `changed: {}` if none. Check all known section keys, finite nonnegative safe integers and nonfuture revisions. Shape errors outside the cursor
  contract use the existing invalid-payload path.
- `bridge.ts` selects the transport and uses the first `getSnapshot()` response's cursor directly. In explicit HTTP mode that GET doubles as availability detection. Remove the redundant snapshot
  availability fetch and avoid preliminary browser mock when desktop readiness is pending. Deduplicate concurrent startup calls, including React StrictMode remount/effect runs. A new transport or
  server epoch requires one full refill.
- `App.tsx` coalesces `refresh()` into one active request and at most one pending pass. Each caller gets a Promise that settles after a pass started at or after its invocation. Action refreshes
  therefore include a post-action pass. Discard stale `(transport_gen, epoch)` responses, including reads of config after rebinding, and reject out-of-order revisions. Merge and commit the cursor with
  the snapshot.
- Keep `network.last_checked_at` tied to a verification or authoritative telemetry sample. Routine port polls do not update it.
- Keep wire numbers `vm.uptime_sec`, `bridge.heartbeat_age_sec` and `bridge.quota.local_guard.cooldown_remaining_sec` populated. Add UTC anchors `vm.uptime_started_at`, `bridge.heartbeat_at` and
  `bridge.quota.local_guard.cooldown_until`, with `null` for unknown anchors. Full GET computes compatibility numbers at read time. Changed sections include these numbers sampled with that response.
- Compute the uptime anchor from a monotonic midpoint sample projected to UTC. Reuse it while running unless a restart is observed, uptime regresses materially or drift exceeds 10 s. Clock-only number
  movement does not increment section revisions. Cooldown expiry, stale heartbeat and health flips are semantic transitions. Re-evaluate time transitions in `MockBackend.snapshot(cursor)`, the browser
  mock and the live read path using cached data and no I/O.
- Use a lightweight local ticker in `App.tsx` with `TopStatusBar.tsx`, `BridgeView.tsx`, `DesktopView.tsx` and `NetworkView.tsx`. Update display values from anchors even with empty deltas and fall
  back safely to numeric compatibility fields. Guard an empty or invalid `network.last_checked_at` and display a placeholder instead of constructing an invalid date.
- WinForms STA owns native UI. `StudioTray._restore_window` and `RdpDock._drain_ui` must never call blocking `window.evaluate_js()`: EdgeChrome's semaphore continuation needs the STA loop. Call
  `backend.set_visible(bool)` directly, and subscribe to `form.Resize` and `form.Activated` for taskbar minimize/restore. If WebView needs a visibility event, use `CoreWebView2.PostWebMessageAsJson`
  or fire-and-forget `ExecuteScriptAsync`. Unsubscribe on close and ignore late events.
- Update exact-set contract assertions in `tests/test_api_contract.py` and `tests/test_http_server.py`. Cover full legacy calls, one initial GET, empty and partial deltas, cursor recovery, clocks,
  post-action refresh and native tray restore.

## P0.3 | Bounded bridge state (PR-3)

```json
{
  "retention": {
    "max_completed_jobs": 100,
    "max_completed_age_days": 14,
    "max_completed_total_mb": 256,
    "stale_staged_age_hours": 24
  }
}
```

### User-mode job and call history ownership

- `bridge/mcp_server.py` alone writes `state/call_history.json`, inside its existing single-flight scope. In `_record_call_history` keep seven days (`604800` seconds) on append. Preserve rolling quota
  inputs, skip malformed timestamps and preserve the earliest reliable coverage across updates. Initialize `history_coverage_since_utc` from earliest known retained evidence or the first new call,
  never backfill time the file did not cover. Keep the same `calls` collection and publish atomically. Daily aggregates are outside this release.
- In `_get_call_budget_counts()` count only `0 <= age <= window`. Allow at most a small documented clock skew by clamping near-future timestamps to the observed time and reject timestamps beyond that
  tolerance. Apply the same rule to Studio's quota display. Prefer `HISTORY_COLLECTIONS` before `HISTORY_TIMES` in `history_times`. Keep `history_coverage_since_utc` outside the timestamp aliases and
  exclude metadata from legacy recursive parsing. No top-level key from `HISTORY_TIMES`.
- `state/client.lock` stores `(pid, process_creation_time_100ns)` from Win32 `GetProcessTimes` plus the current ownership token and a validated job ID. Use the same observation to compare and reap
  stale locks, then recheck ownership before unlink. Access denied is indeterminate. Keep a live legacy PID-only lock conservatively until the old writer exits. Only the MCP client reaps it and owns
  acquisition/release.
- Stop unconditionally deleting `jobs/staged/<id>` in `_run_job` finally. A client timeout only stops waiting for claimed work. It can withdraw only its own unclaimed queued descriptor. Preserve
  active staging even after `timeout_sec + poll_grace_sec` while gateway/VM startup is still running. While serialized with submission, check the exact queued path and then running path before
  cleanup. The daemon uses a gap-free atomic claim and removes the running descriptor only after its last staged read. Preserve staging after uncertain observations.
- Run a rate-limited stale-staged sweep in MCP user mode at startup/admission, with `stale_staged_age_hours=24`. Scan strict producer IDs only. Skip the client lock's ID and any queued/running match.
  Reject any staged symlink or junction rather than descending into it. Recheck layout and reparse attributes at removal. Keep immediate finished-job cleanup on the same ownership rules.

### Daemon-owned cleanup and sharing errors

- Run completed-job housekeeping hourly, checking the exact strict job ID, protected root and entries. Age from successful terminal publication and honor a 10-minute grace period. Skip queued/running
  IDs and the validated active `client.lock` ID. When activity is uncertain, skip the candidate. Prune by age, then oldest eligible jobs until both count and bytes are in bounds. Keep excess if protecting
  active/grace jobs takes precedence. Keep legacy or reparse entries untouched and summarize them.
- Remove only exact stale temporary filenames minted by the corresponding atomic writer, in its controlled directory. Skip live temporaries and reparse points. In `Invoke-QueuedJob` finally, clean the
  current guest `runs/<job_id>` using breadth-first enumeration with no descent into reparse entries and leaf-first non-recursive deletion. Validate the run ID/root and leave partial cleanup safe to
  retry. Guest workspaces have operator-managed lifetime.
- Retry `os.replace` in `mcp_server.py::_atomic_write_json` and `backend/common.py::atomic_json`, and relevant opens in `read_json`, only on WinError 5/32 with a small budget (up to five attempts,
  20–50 ms sleeps). Keep same-directory exclusive temporaries and flush then `fsync`. On exhausted transient sharing errors, `BridgeAdapter.snapshot()` keeps last-good per-file inputs and recomputes
  clocks. Invalid data and missing files use their normal error paths. Never carry caches between roots.
- `Write-AtomicJson` uses a unique `FileMode.CreateNew` temp and `Flush($true)`. On `IOException` or `UnauthorizedAccessException` retry within the same bound, revalidate both paths and branch on
  `File.Exists` anew (replace if present, move if absent). Publish complete files only and clean the writer's own temp on exit.

## P0.4 | Guest setup, route verification and thinking effort (PR-4)

### Guest roots and enrollment

- Replace Bridge `vm.guest_work_root` with `vm.guest_workspace_root` and `vm.guest_control_root`. Workspace defaults to `C:\Users\<guest_user>\Projects` from the actual configured guest profile.
  Control owns `bin/`, `runs/` and `state/` and is outside the workspace. Stop setting `GIT_CEILING_DIRECTORIES` to the control root. Map a legacy work root to its existing control/artifacts and
  preserve existing projects and resumable CWDs until explicitly relocated.
- First install generates independent cryptographically random per-install script, cache and mutex basenames under `guest_installation`. Persist them with the instance and reuse across repairs.
  Validate safe single Windows basenames, length, distinct roles and case-insensitive uniqueness. Reject legacy defaults, reserved names, and every RFC/template example literal. A legacy-to-enrolled
  upgrade removes only known obsolete guest script/cache files after successful replacement and a reparse check. Record touched files for rollback and retain workspaces.
- Deploy thin guest wrappers without repo headers. Move `ACCOUNT_RESTRICTED_RE` and `POLICY_BLOCK_RE` classification to the existing host MCP logic. Preserve sanitized signal and return contracts for
  policy blocks, account restrictions, auth and rate limits. Reuse the Job Object helper within a session or stage a trusted compiled helper at setup. Avoid per-job `Add-Type` compiler launches.
- Block `.mcp.json` in `gate.BLOCKED_BASENAMES` and in PowerShell defense in depth. Drop `--strict-mcp-config`, `--mcp-config` and the generated empty config together. Require the managed workspace
  ancestry to have no discovered MCP config and the dedicated guest user to have no unapproved MCP registrations. Keep the airlock behavior on staged payloads and reject unsafe pre-existing discovery
  inputs before running jobs.
- Remove `CLAUDE_VM_VERIFIED_EXIT_IP` from both guest scripts without a replacement public-IP variable. Remove `LANG`, `LC_ALL`, `PYTHONUTF8` and redundant `DISABLE_AUTOUPDATER`, `DISABLE_TELEMETRY`
  and `DISABLE_ERROR_REPORTING` assignments. Configure native guest `en-US`. Expose only the optional `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` behavior in `policy.disable_nonessential_traffic`,
  default off.
- Quote the absolute `C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe` command (derive the guest system path for alternate installs). Use native backslashes and a validated
  `guest_control_root` with no percent, dollar, ASCII backtick, quote or shell metacharacters. Drop `-StatePath` from `statusLine.command` and resolve the state/cache internally from the deployed script and
  enrolled settings. Recovery copies of guest settings live only under host `$lockedDir`.
- Set guest `HKLM\SYSTEM\CurrentControlSet\Control\Keyboard Layout\IgnoreRemoteKeyboardLayout` (DWORD) to `1` during setup and record the previous value for rollback. Keep audio capture disabled with
  playback left at the native/default or configured setting.
- In Studio `vm.rdp` add `dynamic_resize` default `true`. Dynamic mode uses native 1:1 sizing. Optional fixed modes allow `1920x1080` or `1600x900` with `SmartSizing` and no display-size updates after
  connect. Validate the fixed size when selected. Keep drive/timezone/capture policies locked for both modes.
- Clean example-linked fallback defaults in `frontend/src/services/bridge.ts` and document `vm.computer_name: ""` in `bridge/README.md`. Demo keys and reserved example values stay unusable as enrolled
  identity or runnable Bridge settings.

### One route check per event

- Add `gateway.expected_country` (default `"US"`, empty accepts any country) and `gateway.trace_url` (default empty) to `bridge/bridge.config.example.json` and its validator. Pass both to
  `Guest-RunClaude.ps1` along with the pinned exit IP and verified route result, using typed arguments. Match any configured IP and country using canonical IP parsing and uppercase country codes.
- Remove external tracing from the periodic guest health probe and both per-job paths. Keep local checks and usage/auth sampling in `Probe-GuestHealth`. Use fresh per-route gateway telemetry as
  pre-job proof. If configured, one bounded trace at startup or a route change can supply proof from the route being checked. Use one producer for a managed route, preferring protected gateway
  telemetry (`State`, `Time`, `ExitIP`, country and route binding) and sharing its fresh decision with the guest. The optional trace runs from the isolated guest at first route readiness or a
  route-generation change when local telemetry cannot supply proof. A configured but failed trace requires a new allowed trigger before retry. Neither the daemon nor guest falls back to direct host
  egress. A stale or mismatched result blocks jobs when verification is required. Missing proof does not trigger background external retry loops or a second per-job curl. Keep guest-side egress
  restrictions and gateway availability checks.
- Keep Studio periodic traces opt-in with idle default `0`. Prefer sufficiently fresh local gateway status with per-route attribution, or a private operator endpoint when a trace is needed. Local TCP
  success alone is reachability. The gateway's isolated route determines guest connectivity.
- Replace the hard 20–35 s uniform cooldown floor with configurable jittered pacing. Retain existing `policy.cooldown_min_sec` and `policy.cooldown_max_sec`, enforce nonnegative ordered bounds, and
  preserve explicit existing overrides. Default to zero minimum with an operator-configurable upper bound (default 35 s), sampled per call. Existing explicit lower/upper values keep their configured
  behavior. Budget and server-retry guards still apply.

### Thinking effort

```json
{
  "policy": { "default_effort": "auto" }
}
```

| Effective value | Guest invocation |
| --- | --- |
| `"auto"` or internal empty sentinel | Omit `--effort` so guest settings and the native default apply. |
| `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"` | Append exactly two argv entries, `--effort` and the value. Availability depends on the guest CLI/model. |

- Add the closed six-value enum to `policy.default_effort` in the Bridge example and `config_loader.py`. Both MCP tools, `claude_ask` and `claude_code`, take an optional `effort` with that enum in
  their input schemas and dispatch. Omitted input uses the Bridge default. Explicit `"auto"` overrides any configured fixed level. Reject invalid public values, including empty public strings, before
  collecting or staging files.
- Write effective `effort` into queued JSON. Extend `gate.check_job_file` and `Host-VMBusDaemon.ps1` to validate it independently. Older jobs with no key use the staged `policy.default_effort`. Pass
  the value as `-Effort`. Validate again in `Guest-RunClaude.ps1` and append argv entries without shell interpolation. Surface unsupported levels via a sanitized CLI result without a silent retry.
- Add optional `bridge.default_effort` (default `"auto"`) and `bridge.config_path` (empty until explicitly bound) to the Studio example and `ConfigStore`. Expose it from `backend/adapters/bridge.py`
  in the `bridge` snapshot, add the type in `frontend/src/types/api.ts`, and show it next to the default model in `BridgeView.tsx` with an enum selector in plan/Bridge settings.
- Bridge `policy.default_effort` is authoritative for MCP defaults. An enabled Bridge exposes the value from its explicitly bound local instance config. Use Studio `bridge.default_effort` as the
  offline/unbound fallback. The settings editor updates only `policy.default_effort` in the bound user-mode config via `bridge_update_plan_settings` and a validated, atomic stale-write-checked edit,
  or labels the Studio-only setting as a fallback when unbound. MCP re-reads the validated effort setting on admission without rebinding its installed instance and writes it explicitly into each new
  job. Until redeploy, the pinned daemon policy governs legacy jobs only. Reject unsafe paths and report save conflicts. Never grant Studio write access to protected daemon files.
- In `skills/claude-vm/SKILL.md`, document both tool arguments, inherited defaults and explicit `"auto"`. Recommend selecting higher levels only when warranted by task complexity and supported by the
  guest model.

### Independent bridge installation

- Add `-ConfigPath` and `-McpServerName` to `Install-Bridge.ps1`. Keep the current defaults for one instance. Honor the explicit config first and emit the existing `CLAUDE_VM_BRIDGE_CONFIG` and
  `CLAUDE_VM_BRIDGE_ROOT` environment selectors for that MCP entry. Validate distinct roots, locked directories, task registration and supplied client keys. Stage each resolved config in its own
  protected bin and leave other instance files and client registrations alone.

## P1.1 | Opt-in profile catalog and bounded switching (PR-5)

### Disk shape and migration

The 2.0 catalog uses shared `ui`, `sampling` and `companion_services` plus one active ID and a nonempty `profiles` list. Each profile contains `id`, `profile_name`, `account_label`, `vm`, `network`,
`bridge` and `identity`. Reuse the existing section validators. `vm.computer_name` remains the local Hyper-V host selector. Pins use `identity.vm_id`, `static_mac`, `guest_computer_name`,
`guest_username` and `expected_timezone_id`. `identity.vm_id` agrees with `vm.vm_id`. Enabled profiles pin the installed Bridge `host.locked_dir` via `bridge.locked_dir` and verify it against the
instance.

- `ConfigStore` reads 1.1 and 2.0 directly and preserves explicit path, repo-local and app-data discovery precedence. Freeze `V1_1_DEFAULTS` in `config_store.py` rather than reading/projecting the
  shipped example. Preserve `light`, `balanced` and `heavy` presets, companion services, unknown-to-migration but valid P0 fields, and the selected file's relative path base. Demo/mock stays in
  memory.
- Load, edit and start a single-profile 1.1 installation without migration. Convert only on an explicit second-profile create or explicit migrate. Move the effective 1.1 adapter settings into the
  first profile, keep shared settings and carry forward verified existing pins. Unknown pins remain empty for the migrated profile. Verify/enroll required pins before a second live profile is
  committed. Keep credentials as references and apply existing secret redaction.
- For all catalog writers use the store mutex plus a persistent, never-unlinked sibling `.lock` file with a bounded Windows advisory lock. Re-read source/destination bytes and compare the disk digest under
  lock on every `save()`. Detect changes and missing-to-present transitions. Reject stale candidates. A narrow topology action can reload and revalidate against the latest disk state when only
  nonstructural fields changed. The final CAS is still against those exact bytes.
- Before replacing 1.1, write its exact original bytes to an exclusive same-directory temp, flush and `fsync`, set a restricted Windows DACL and publish with atomic no-overwrite rename to
  `<source>.v1.1.<utc>.bak`. Choose a fresh timestamp if occupied, including after rollback/re-upgrade. Only then atomically replace the config. A crash leaves a valid 1.1 plus any complete backup, or
  a complete 2.0. Preserve partial-temp safety and never overwrite a recovery point. For an unsaved demo there are no legacy bytes to back up.
- `ConfigStore.current()` and `get_config()` still project the active 1.1-shaped adapter settings. Keep existing patch and validate shapes. For 2.0 `save_config`, require `expected_snapshot_epoch` on
  the request and strip it before validating the config fields. An epoch mismatch returns `PROFILE_CHANGED` before writing. Keep legacy 1.1 writes compatible. Persist `topology_revision` and return it
  as the catalog's `catalog_revision` token. Bump it for structural/binding edits, not theme, plan, clipboard or active selection.

### Collision rules

| Hard uniqueness, using canonical values | Allowed configurations and warnings |
| --- | --- |
| Resolved local `vm_id` and `vm_name`, `static_mac`, `guest_computer_name`, `guest_username` and `account_label`. | Multi-NIC VMs. Resolve a pinned static MAC to one intended adapter and inspect all relevant NICs for audit. |
| Non-empty `expected_exit_ip`, and non-overlapping `vm.rdp` and `socks` listener pairs separately. Normalize host aliases, mapped IPs and wildcard overlap. | Country-only dynamic IP (empty `expected_exit_ip`). Warn on shared IPv4 `/24` or IPv6 `/48`. Direct RFC1918 private-vSwitch RDP can omit `rdp_relay`. |
| Canonical `vm.credential_ref`. For enabled bridges only, canonical `bridge.root_dir`, normalized `daemon_task_name` and Bridge `host.locked_dir`. Reject parent/child overlap between protected directories across enabled instances. | RDP-only profiles (`bridge.enabled: false`). Shared or empty gateway task/status is valid. Warn that restarting a shared gateway affects its profiles. Distinct SOCKS listeners may share one host gateway service. |

- Apply the P0 `profile.id` rule in every catalog entry point. Canonicalize nonempty identity pins before comparing. Resolve VM name/GUID aliases using exact local inventory lookup and reject
  ambiguity.
- On profile create/update or deferred activation, verify enabled Bridge bindings against selected installed config: effective root, daemon task, VM/guest principal, locked dir and route selectors.
  Keep process-global overrides from selecting another instance. Shared gateway telemetry may contain multiple routes. Require a per-route match before treating it as selected profile proof.
- Reuse the action allowlist for `profile_list`, `profile_create`, `profile_update`, `profile_remove` and `switch_profile` in HTTP and pywebview. Return a sanitized catalog and structural token.
  Mutations take that token. Permit direct VM/identity pin edits on a disconnected profile with explicit UI confirmation and full validation, holding the action lock through the edit. Reject removing
  the active or last profile. A catalog delete removes its entry only.
- Use a compact selector in `GlassSidebar` plus create/edit/remove in `SettingsView`. Keep `frontend/src/utils/configAi.ts` and `NetworkView.tsx` on the active config projection. Accept IPv4 and IPv6
  exit literals, export the active profile, and keep `aiRawText` after a failed save. On epoch change clear `config` and re-read it, discard the old drafts and pass the captured epoch on 2.0 saves.

### Switch and native RDP

Under `_action_lock` capture `profile_gen` before side effects. Lock order is action, section, state. Hold no state lock during probes or WinForms waits. Epoch-fence layout and fullscreen, and bind
other profile-scoped work to the captured context. A quota request write takes the bridge fence. Its acknowledgement wait stays outside it. Stale results cannot publish.

| Phase | Success and failure behavior |
| --- | --- |
| Validate | Re-read catalog, validate bindings and build the candidate adapter context. Same ID is idempotent. This is the only failure stage allowed to reopen a temporarily closed old layout gate. |
| Quiesce | Lock the old gate hidden and invalidate callbacks. Leave fullscreen without animation, cancel active transition and require acknowledged native detach. On failure retain the old profile, keep its gate hidden/tainted, publish `rdp_state = "error"` and return `NATIVE_RDP_FAILED`. |
| Commit | Atomically persist the active ID. If persistence fails, retain the old profile disconnected and its gate closed until an explicit fresh connect. After persistence, replace the active context, clear prior route/quota/session/layout caches and publish a fresh disconnected snapshot with a new `snapshot_epoch`. Restart reconstructs the committed selection from disk. |
| Resume | Wake local sampling and return the full revisioned snapshot. A new desktop session requires explicit Connect. Suppress initial port baseline edges after selection. VM startup and external tracing follow their separate trigger rules. |

- In `RdpDock._on_ui`, replace the unbounded `pending.result()` fallback after `FutureTimeout` with immediate `NATIVE_RDP_FAILED` and a hidden tainted gate. Cancel queued work and generation-fence
  already-running completions. Allow recovery only after acknowledged hide/detach with a fresh control. Keep `_rdp_seq` monotonic and fence `_publish_rdp` by `(profile_gen, seq)`.
- Implement C# `NativeRdpHost.DetachAndDispose(int timeoutMs)` as a bounded asynchronous STA operation. Hide immediately, clear `ClearTextPassword`, signal `Disconnect()`, and await
  `HandleDisconnected` or `Connected == 0` without blocking STA event delivery. In `finally` remove the control from `Parent.Controls`, dispose `_ax` and the host, and clear Python `self._host`. A
  missed timeout is an error even when local disposal succeeds. Clear `ClearTextPassword` immediately after `Connect()` and on disconnect, including failure paths.
- Guard `window_fullscreen` with `_action_lock` and `expected_snapshot_epoch` for 2.0. Preserve legacy use. Use `animate=False` and `CancelActiveTransition` during quiesce and tray hide, so old
  TopMost overlays cannot linger. On a switch reset React `desktopFullscreen` and related pending flags. Await explicit native HWND hide acknowledgement before opening a `GlassPopover` over RDP. Restore with the latest matching layout generation when it closes.

## P1.2 | Optional identity helper (PR-6)

- Add admin-only `tools/New-IsolatedVmIdentity.ps1`, with dry-run default and explicit `-Apply`. Validate the resolved VM and operator-supplied MAC or generate a cryptographic locally administered
  unicast MAC. Require a VM in `Off` state for a static assignment and an unambiguous adapter selection. Check uniqueness in local Hyper-V inventory and catalog again at apply.
- Generate a hostname as `DESKTOP-` plus seven independently sampled upper-case base-36 characters, total 15. Check local inventory/catalog collisions. Keep hostname generation independent of enrolled
  guest basenames and mutex names.
- Optional explicitly requested guest rename/reboot uses PowerShell Direct and `Import-Clixml`. Read back the applied VM/adapter identity and hostname with bounded commands. Print a redacted
  `identity` JSON snippet for review. Use profile edit for binding. Keep credentials out of CLI arguments, JSON, logs and output.

## P1.3 | On-demand read-only isolation audit (PR-6)

Run `studio_run_audit({ profile_id, catalog_revision })` only on explicit click, including for a disconnected profile. Capture a validated config/topology snapshot and run outside `_action_lock`. Use
`Popen` subprocesses with cancellation and child-tree teardown (Windows Job Object with kill-on-close) and deadline-aware sockets. Enforce 30 s overall and 8 s per operation, including session open.
On cancel or switch close sockets and kill child trees. Discard stale generation/topology results. UI/plan/clipboard changes do not cancel an audit. Load credentials via `Import-Clixml` in PowerShell
itself and emit only allowlisted codes and sanitized summaries.

| Check | Single-host evidence and result |
| --- | --- |
| `rdp_locks` | Query the compiled `NativeRdpHost` policy without instantiating an ActiveX session and inspect host `vm.rdp` settings without a session. Optionally read guest `fDisableCdm=1`, `fEnableTimeZoneRedirection=0`, `fDisableAudioCapture=1` and `IgnoreRemoteKeyboardLayout=1` through PS Direct. Missing optional `fDisableCam`/`fDisablePNPRedir` on v1.1 guests warns. Audio playback stays configurable. |
| `profile_uniqueness` | Run catalog collision checks and include shared gateway and subnet warnings. |
| `placeholders` | Check reserved/example aliases in live config and validate enrolled `guest_installation`. Mark Bridge-specific evidence skipped for an RDP-only profile and warn for legacy instances awaiting enrollment. |
| `guest_locale` | Check `en-US` system/display/user settings, `Get-WinHomeLocation` and configured region (e.g. `GeoId` `244` for US), `Get-Culture`, `Get-WinUserLanguageList` and keyboard policy. Read known browser launchers/process arguments and extension policy for forced `--accept-lang`, UA wrappers and injected browser-control extensions. Uninspectable surfaces are unknown. |
| `guest_timezone` | Compare `Get-TimeZone` with `identity.expected_timezone_id` and verify timezone redirection is disabled. |
| `guest_clock` | Compare guest UTC with the bounded host sample and inspect `W32Time`/Hyper-V time sync. `RealTimeIsUniversal=1` is informational. |
| `egress_boundary` | Inspect all connected NICs, require an `Internal`/`Private` vSwitch for checked egress and flag `External`/`Default Switch`. Verify guest route table, DNS pointing at the isolated gateway/tunnel resolver, IPv6 disabled or tunnel-routed, and effective outbound firewall rules. Treat unverified routes/effective policy as unknown. |
| `proxied_egress` | Optional single bounded check through the configured profile route and compare expected IP/country. Offline or absent trace URL yields skip/warn. |
| `identity_drift` | Verify `Get-VM -Id` against the pinned ID, confirm the intended adapter's static MAC with dynamic MAC off, and compare the guest hostname to the pin. |

- Return per-check `pass`, `warn`, `fail` or `skip` with stable codes. Missing privilege, credentials, running guest or required evidence yields skip/warn, not fabricated success. Use the existing
  Windows client context for read access. Report a live binding's stale topology revision as `PROFILE_CHANGED` before work starts. One bounded PS Direct operation can collect several independent
  signals. A local policy read describes observed configuration.
- Display results in `SettingsView` with explicit run/cancel actions. Audits are advisory, never a promotion gate. Keep results in memory and redact identities, raw command output, secrets and machine
  paths.

## Non-goals and observability boundaries

- Scope is local isolation and minimizing unnecessary workspace, launch and network metadata. Remote services can observe route egress, account activity and whatever environment the guest client
  reports. A virtual NIC MAC is local/link-layer evidence.
- Stock Hyper-V exposes WMI, SMBIOS and CPUID signals. Software WebGL can reveal the basic render driver. RDP `CLIENTNAME` and PowerShell Direct's `wsmprovhost.exe` parent remain inherent to these
  transports. This RFC makes no invisibility or unlinkability claim.
- Excluded scope includes shared drives/folders, direct host editing, host or guest credential export, automated guest workspace TTL, dual-language locks, archive/compaction machinery,
  retention-driven admission, VM replacement lifecycle, external observer labs and promotion gates.

## Implementation sequence and regression suites

Land PRs in order. Each runs on its own with the prior PRs landed, keeps existing 1.1 installs usable and ships the implementation, fixtures and contract changes for its feature. Future file lists
describe implementation work. Existing entry points are documented in the [API contract](../docs/API_CONTRACT.md) and [Bridge guide](../bridge/README.md) .

**PR-1 | Privileged boundary and sampling.** Ship P0.1 for existing single-profile installs.

- Bridge: `bridge/admin/Install-Bridge.ps1`, `bridge/admin/Host-VMBusDaemon.ps1`, `bridge/admin/Guest-RunClaude.ps1`, `bridge/config_loader.py`, `bridge/bridge.config.example.json`, `bridge/gate.py`,
  `bridge/mcp_server.py`.
- Studio: `config.example.json`, `backend/config_store.py`, `backend/common.py`, `backend/live_backend.py`, `backend/state.py`, `backend/tray.py`, `backend/adapters/windows.py`,
  `backend/adapters/hyperv.py`, `backend/adapters/egress.py`, `backend/adapters/bridge.py`.
- Tests: `bridge/test_gate_and_mcp.py`, `tests/test_config_store.py`, `tests/test_live_backend.py`, `tests/test_native_and_adapters.py`, `tests/test_bridge_adapter.py`, `tests/test_tray.py`. Add
  `bridge/test_privileged_bridge.py` for installer rollback, protected paths and sampling. Verify a stalled inspect does not block VM disconnect, edge/restart coalescing, socket cancellation, no idle
  external trace by default, stopped-VM debounce, blocked junctions and running-job update refusal.

**PR-2 | Snapshot and desktop visibility.** Ship the additive flat stamp and delta read together, including the client and both mocks.

- Studio: `backend/state.py`, `backend/live_backend.py`, `backend/mock_backend.py`, `backend/adapters/hyperv.py`, `backend/adapters/bridge.py`, `backend/api.py`, `backend/http_server.py`,
  `backend/tray.py`, `backend/rdp_dock.py`, `backend/__main__.py`.
- UI/contract: `frontend/src/types/api.ts`, `frontend/src/services/bridge.ts`, `frontend/src/App.tsx`, `frontend/src/components/TopStatusBar.tsx`, `frontend/src/views/BridgeView.tsx`,
  `frontend/src/views/DesktopView.tsx`, `frontend/src/views/NetworkView.tsx`, `docs/API_CONTRACT.md`.
- Tests: `tests/test_api_contract.py`, `tests/test_http_server.py`, `tests/test_live_backend.py`, `tests/test_tray.py`, `tests/test_native_and_adapters.py`. Verify one startup snapshot on
  desktop/HTTP/mock, coalescing, epoch refill, ticking numbers, resized uptime sampling and native minimize/restore.

**PR-3 | Retention and sharing retries.** Ship P0.3 on the protected layout landed in PR-1.

- Bridge/Studio: `bridge/bridge.config.example.json`, `bridge/config_loader.py`, `bridge/mcp_server.py`, `bridge/admin/Host-VMBusDaemon.ps1`, `backend/common.py`, `backend/adapters/bridge.py`,
  `bridge/README.md`.
- Tests: `bridge/test_gate_and_mcp.py`, `bridge/test_privileged_bridge.py`, `tests/test_bridge_adapter.py`, `tests/test_live_backend.py`. Exercise PID reuse with identical PID/different creation time,
  staging timeout during claim, seven-day/future timestamp windows, active/grace skips and byte/count/age bounds. On Windows exercise open-reader sharing retries and last-good preservation.

**PR-4 | Guest enrollment, route checks and effort.** Ship both tool producers, daemon/guest consumers, Studio display/editor and multi-instance installer support in the same release.

- Bridge/skill: `bridge/bridge.config.example.json`, `bridge/config_loader.py`, `bridge/gate.py`, `bridge/mcp_server.py`, all four scripts under `bridge/admin/`, `bridge/README.md`,
  `skills/claude-vm/SKILL.md`.
- Studio/UI: `config.example.json`, `backend/config_store.py`, `backend/common.py`, `backend/api.py`, `backend/live_backend.py`, `backend/mock_backend.py`, `backend/adapters/bridge.py`,
  `backend/rdp_dock.py`, `native/NativeRdpHost.cs`, `frontend/src/App.tsx`, `frontend/src/types/api.ts`, `frontend/src/services/bridge.ts`, `frontend/src/views/BridgeView.tsx`,
  `frontend/src/utils/configAi.ts`, `docs/API_CONTRACT.md`.
- Tests: `bridge/test_gate_and_mcp.py`, `bridge/test_privileged_bridge.py`, `tests/test_config_store.py`, `tests/test_bridge_adapter.py`, `tests/test_api_contract.py`, `tests/test_http_server.py`,
  `tests/test_live_backend.py`, `tests/test_native_and_adapters.py`, `tests/test_native_build.py`. Cover all six effort choices, omitted legacy jobs, invalid input before staging, installed defaults
  and conflicts, final argv, non-US/any-country routes, legacy upgrade recovery and both RDP modes.

**PR-5 | Multi-profile.** Ship the schema, migration, store, profile controls and native teardown together. Use the PR-4 independent bridge installer.

- Studio/native: `config.example.json`, `backend/config_store.py`, `backend/adapters/hyperv.py`, `backend/adapters/egress.py`, `backend/live_backend.py`, `backend/mock_backend.py`, `backend/state.py`,
  `backend/api.py`, `backend/rdp_dock.py`, `backend/tray.py`, `native/NativeRdpHost.cs`, `docs/API_CONTRACT.md`.
- UI: `frontend/src/App.tsx`, `frontend/src/types/api.ts`, `frontend/src/services/bridge.ts`, `frontend/src/components/GlassSidebar.tsx`, `frontend/src/components/GlassPopover.tsx`,
  `frontend/src/views/DesktopView.tsx`, `frontend/src/views/SettingsView.tsx`, `frontend/src/views/NetworkView.tsx`, `frontend/src/utils/configAi.ts`, `frontend/src/styles/liquid-glass.css`.
- Tests: `tests/test_config_store.py`, `tests/test_live_backend.py`, `tests/test_native_and_adapters.py`, `tests/test_native_build.py`, `tests/test_api_contract.py`, `tests/test_http_server.py`,
  `tests/test_tray.py`. Cover byte-preserving backup, crash before/after publish, rollback then re-upgrade, two writers, actual collision and allowed sharing cases, timeout/detach error, stale
  layout/fullscreen/config requests and explicit reconnect.

**PR-6 | Identity helper and audit.** Ship operator tools on top of the existing profile APIs. Existing profile actions remain available during helper or audit failures.

- New `tools/New-IsolatedVmIdentity.ps1` and `backend/isolation_audit.py`. Update `backend/adapters/windows.py`, `backend/adapters/hyperv.py`, `backend/adapters/egress.py`, `backend/live_backend.py`,
  `backend/mock_backend.py`, `backend/api.py`, `native/NativeRdpHost.cs` for a read-only compiled policy query, `frontend/src/App.tsx`, `frontend/src/types/api.ts`, `frontend/src/services/bridge.ts`,
  `frontend/src/views/SettingsView.tsx` and `docs/API_CONTRACT.md`.
- Tests: add `tests/test_identity_provisioning.py` and `tests/test_isolation_audit.py`. Run `tests/test_config_store.py`, `tests/test_live_backend.py`, `tests/test_api_contract.py`,
  `tests/test_http_server.py`, `tests/test_native_and_adapters.py` and `tests/test_native_build.py`. Cover dry-run, adapter and MAC checks, readback, redaction, deadline/tree cancellation,
  disconnected RDP policy and audit survival across cosmetic edits.

## Verification gates

1. Run `python -B -m unittest discover -s tests -v`, `python -B -m unittest discover -s bridge -p "test_*.py" -v` and `npm run build` in `frontend/` for Studio/UI changes. Run the native build via
   [Build-NativeRdp.ps1](../native/Build-NativeRdp.ps1) when the C# control changes. Parse affected PowerShell scripts with the PS 5.1 parser.
2. On one Windows 11 host, rehearse clean install, upgrade failure during guest mutation and heartbeat verification, and recover from the protected snapshot. With synthetic data test user-writable
   runtime refusal, reparse rejection and completed-directory access from the interactive account. Verify an active job keeps its staged inputs past client timeout.
3. Observe one full snapshot then section deltas, including empty deltas with ticking clocks. Minimize to the taskbar and tray, restore and exit with native RDP attached. Block a Hyper-V read, cancel
   a deep trace and verify one post-restart egress check.
4. On a disposable guest verify effort argv, retained workspace sessions, route match/fail behavior, disabled drive/timezone/capture redirection and playback behavior. Validate rollback of changed
   guest settings.
5. With two local profiles, switch while probes and native callbacks are in flight. Verify epoch/generation fencing, manual reconnect, independent MCP roots and a read-only audit with bounded
   offline/permission results.

## Rollback

| PR | Recovery |
| --- | --- |
| 1 | Pause admission, drain and stop the instance. Restore the protected install recovery point (task, files, ACLs, credential pair and guest state) and relaunch only a runtime that passes the security checks. Preserve queues. |
| 2 | Roll back matched backend/frontend binaries. The flat GET contract and persisted state remain usable. |
| 3 | Stop the updated cleanup tasks and drain writers before reverting. Preserve seven-day history before a downgrade to the older writer. A removed completed artifact needs its own backup for recovery. |
| 4 | Drain affected instances and restore matched staged binaries, guest files/settings and instance configs from protected recovery. Keep workspaces. Finish or requeue new effort-bearing jobs under the matching version before reverting the consumer. |
| 5 | Close Studio and retain the 2.0 file for recovery. Restore a selected restricted `<source>.v1.1.<utc>.bak` atomically, or export one validated profile to 1.1. Verify the active VM and bridge root before use. |
| 6 | Revert the matched audit entry points and helper. Retain the validated catalog and configured controls. Correct any explicitly applied identity changes through normal VM/admin and profile edit paths. |
