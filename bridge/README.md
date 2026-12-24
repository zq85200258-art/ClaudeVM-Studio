# Claude VM MCP bridge

Run Claude Code in a Windows Hyper-V guest from a host MCP client. The client uses stdio, and the host worker transfers jobs over PowerShell Direct on VMBus. You can use the bridge on its own or connect it to ClaudeVM Studio.

## 1. Prepare the Hyper-V guest

1. Enable Hyper-V on the Windows 11 Pro host and install Python 3.12 or later for all users. Create a Windows 11 Pro guest with the en-US language and region, your target time zone, and a dedicated Windows account. Sign in once to initialize its profile and run guest setup with a credential eligible for PowerShell Direct. [PowerShell Direct requirements](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/powershell-direct)
2. In the guest, install Claude Code for that account using the native Windows installer. Open a fresh PowerShell window, run `claude`, and sign in once. The bridge expects the native binary at `%USERPROFILE%\.local\bin\claude.exe`. Install Git for Windows in the guest if you want to allow Bash on coding jobs. [Claude Code setup](https://code.claude.com/docs/en/setup)
3. For Studio RDP, enable Remote Desktop in the guest and use a guest endpoint reachable from the host. Set these guest Group Policy values under `HKLM\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services`. Apply the policy and reconnect any open RDP session. [Remote Desktop Services policies](https://learn.microsoft.com/en-us/windows/client-management/mdm/policy-csp-admx-terminalserver)

| DWORD | Value | Effect |
| --- | ---: | --- |
| `fDisableCdm` | 1 | Block drive redirection |
| `fEnableTimeZoneRedirection` | 0 | Keep the guest time zone |
| `fDisableAudioCapture` | 1 | Block microphone redirection |
| `fDisableClip` | 0 | Allow clipboard redirection |

## 2. Export the guest credential

In an elevated Windows PowerShell 5.1 window on the **host**, use the same Windows account that will run Studio. Enter the guest Windows credentials when prompted.

```powershell
New-Item -ItemType Directory -Force C:\ProgramData\ClaudeVM-Bridge | Out-Null
Get-Credential | Export-Clixml C:\ProgramData\ClaudeVM-Bridge\guest-cred.xml
```

Studio RDP reads this user-scoped XML. The installer uses it to create a machine-scoped DPAPI copy for the SYSTEM task. Keep both outside version control. If you set `host.credential_xml` to a different path, export to that path and use it for Studio too.

## 3. Configure and install

From the repository root in the elevated host window, create your local configuration.

```powershell
Copy-Item .\bridge\bridge.config.example.json .\bridge\bridge.config.local.json
```

- Set `vm.name` to the Hyper-V VM name. A valid non-empty `vm.id` takes precedence. Fill in the actual guest computer name, username and profile directory. A fresh enrollment defaults the workspace to `Projects` in that profile and the control root to `AppData\Local\ClaudeVMBridge`. Set `vm.guest_workspace_root` and `vm.guest_control_root` for custom local paths. An upgrade maps the old `guest_work_root\workspace` to the workspace root so existing projects and sessions keep their original paths.
- Leave `host.bridge_root` blank to keep the queue, state, and logs under `bridge/`. For a separate runtime directory, give the host MCP user write access to it. Keep the runtime directory writable only by trusted bridge operators. Set `host.python_exe` to the canonical path of a machine-wide Python 3.12+ installation or an administrator-staged Python runtime under `host.locked_dir`. An upgrade can reuse its installed runtime when that path still passes validation.
- Set `gateway.enabled` to `true` for a managed gateway and configure its task, probe endpoints, optional pause marker, and protected status file. Configure `expected_exit_ip` to pin an IPv4 or IPv6 address. `expected_country` defaults to `US`. Use `""` to accept any country.
- Gateway telemetry uses `State`, `Time` (UTC), `ExitIP`, `Country`, `Generation`, and `Route.ProbePorts` (the route's exact host/port pairs). A shared file can contain a `Routes` array of these records. `Route.VmId` can also pin the daemon's VM. The gateway writer advances `Generation` on route replacement or restart. Bridge accepts Online proof up to 180 seconds old from a matching route in a file writable by Administrators and SYSTEM. An unshared legacy single-route file can publish only `State`, `Time`, `ExitIP` and `Country`.
- Leave `gateway.trace_url` empty when the gateway supplies proof. When an isolated guest needs a fallback, configure an operator HTTPS endpoint returning `ip=<address>` and `loc=<country>` on separate lines. At a readiness or route-generation event the daemon can request one bounded trace from the guest. A successful trace is reused for the continuous readiness and generation session, with a fresh host timestamp on each job attestation. A failed trace is retried at the next readiness or generation change.
- Add environment-specific names and IPs to `airlock.extra_forbidden_terms` and `airlock.extra_forbidden_ips`. For checks under both the host user and SYSTEM, list any host user identifiers you want protected in both contexts. Set your model, thinking effort, cooldown and call budgets under `policy`. Cooldown is sampled per call between the configured bounds (0–35 seconds by default). Set `disable_nonessential_traffic` to opt in to Claude Code’s optional traffic setting.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-Bridge.ps1
```

Run the installer from an administrator-verified release on a protected source path. If you cloned the repository under a user-writable directory or non-system data volume, stage `bridge/` into an Administrator/SYSTEM-owned folder (such as `C:\ProgramData\ClaudeVM-Bridge-release`, with inheritance disabled) and pass `-ConfigPath` pointing to your user-mode `bridge.config.local.json`. The installer limits staged binaries, DPAPI files and recovery data to Administrators and SYSTEM. The selected Studio account can traverse the installed directories and read the two installed JSON configurations. Guest setup enrolls per-instance wrapper, cache and mutex names, sets native en-US culture and `IgnoreRemoteKeyboardLayout=1`, and keeps the other Claude settings. Apply a pending Windows system locale change with a guest restart. Use `-AdoptStatusLine` to replace a third-party status line and `-SkipGuestSetup` for a host-only update.

The dedicated guest user and the managed workspace need to be free of unapproved MCP registrations. The runner checks discovery inputs, including workspace ancestry and user settings, before starting Claude. The airlock blocks staged `.mcp.json` files.

For a second independent bridge, pass `-ConfigPath <path to bridge.config.local.json>` and `-McpServerName <unique-client-key>`. Choose separate data roots, protected directories, scheduled task registrations and credential export paths. The installer prints the root and the named MCP entry after the new task acknowledges the quota refresh. Merge that entry into your client configuration. Rerun the installer for changes to the pinned daemon config or guest setup.

## 4. Connect an MCP client

Merge the printed `mcpServers` entry into your client's configuration and reload the client.

- **Antigravity** — Open **MCP Servers → Manage MCP Servers → View raw config** and update `mcp_config.json`. [Antigravity MCP docs](https://antigravity.google/docs/mcp/)
- **Cursor** — Open the MCP settings or use the workspace's `.cursor/mcp.json`.
- **Claude Desktop** — Open **Settings → Developer → Edit Config** and update `%APPDATA%\Claude\claude_desktop_config.json`. Fully restart Claude Desktop. [Local MCP server setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers)

Install [the repository's Claude VM skill](../skills/claude-vm/) in a client that supports Agent Skills. For example, copy the `claude-vm` folder to `.agents/skills/claude-vm/` in an Antigravity workspace. [Antigravity skill locations](https://antigravity.google/docs/skills/)

Call `claude_vm_status` and check `daemon_healthy`. A setup with the gateway disabled returns `gateway_enabled: false` and an empty `gateway_ports` object. Then call `claude_ask` with an ASCII prompt such as `Summarize a basic retry strategy in one sentence.`

## 5. Connect ClaudeVM Studio

In the repository's `config.local.json`, merge these settings into the existing sections. Set `vm.rdp.host` and `vm.rdp.port` to your host-reachable guest endpoint.

```json
{
  "vm": {
    "vm_name": "Claude-Sandbox-VM",
    "computer_name": "",
    "credential_ref": "C:\\ProgramData\\ClaudeVM-Bridge\\guest-cred.xml"
  },
  "bridge": {
    "enabled": true,
    "root_dir": "bridge",
    "daemon_task_name": "ClaudeVM-Bridge",
    "default_model": "opus",
    "default_effort": "auto",
    "config_path": "bridge/bridge.config.local.json"
  }
}
```

Leave `vm.computer_name` empty for the local Hyper-V host. Match `bridge.root_dir`, `bridge.daemon_task_name` and `bridge.config_path` to the installer output. Bind only the user-mode Bridge config. A bound config supplies the MCP default and Studio editor, and a read-only binding displays that default. With no binding, Studio displays and saves its own fallback. Studio’s `vm.rdp.dynamic_resize` defaults to native 1:1 sizing. Set it to `false` and choose `vm.rdp.fixed_resolution` of `1920x1080` or `1600x900` for a scaled fixed desktop. Both modes preserve the guest drive, timezone and microphone policies.

Studio reads `state/status.json` and requests quota updates through `state/quota_refresh_request.json`. Quota sync uses local Claude Code and Claude Desktop telemetry. A window appears after Claude emits a usable sample.

### Thinking effort

Both `claude_ask` and `claude_code` accept `effort` as `auto`, `low`, `medium`, `high`, `xhigh` or `max`. An omitted value uses `policy.default_effort` in the user-mode Bridge configuration. An explicit `auto` leaves the choice to the guest CLI. Use a fixed value supported by the guest CLI and model.

### Terminal publication and recovery

Upgrade the installer, daemon, MCP client and Studio together. Drain the queue and check the last detached result with the previous client before switching. Resolve any outstanding restrictions first. Historical results without a sequence remain read-only. Keep the existing state directory across upgrades.

1. The single daemon reserves a positive 64-bit sequence in protected `state/completion_seq.json`, atomically publishes `jobs/completed/<job_id>/result.json`, then commits the head and clears the reservation. Results include `completion_seq`, `previous_job_id`, `finished_at`, the verified `project_slug` and the submission's `reset_generation`. The generation stays on the host. Terminal live state includes the sequence. Heartbeats report `last_completion_seq`, `completion_seq` and `last_completed_job_id`.
2. At startup the daemon checks retained results for a missing or stale counter. It commits an already published reservation or reuses it for the interrupted running descriptor. Existing terminal results keep their original bytes. The latest result is exempt from retention.
3. MCP checks the protected head directly before and after taking the single-flight lock. Under `client.transition.lock` it records pending work, applies each effect by sequence and commits `state/settled_jobs.json`. This client-owned ledger keeps 256 metadata entries and a permanent contiguous watermark. On interruption, already applied effects are skipped. Missing predecessors, conflicting identities, invalid state or a gap beyond 256 records stop submission. Preserve the state files and running descriptors, verify the daemon version and repair the chain before retrying.

`claude_job_wait`, cancellation of a completed job and preflight settle each result once. Only the result's project can receive its session. Studio resets invalidate older submissions even when the user requested a new session. A successful `claude_job_status` inspection alone leaves session state unchanged.

For `rate_limited`, `auth_required`, `policy_blocked` and `account_restricted`, the first job inspection, VM status reconciliation or submission preflight applies the breaker even without a wait. Rate limits run from completion time. Authentication requires a newer healthy logged-in heartbeat. Use Studio to clear hard restrictions after review. The clear boundary prevents older results from reopening the breaker.

### Bridge retention

- The MCP client keeps seven days of call history in `state/call_history.json`. `history_coverage_since_utc` marks the earliest time covered by the retained history. Rolling quotas count calls up to five seconds ahead of the local clock as current and exclude calls farther ahead.
- A client timeout ends the wait for a result. The daemon can finish a claimed job and publish its result. The MCP client can withdraw a descriptor it still owns in the queue. At admission it checks for stale staging at most once an hour per process, using `retention.stale_staged_age_hours` (24 by default). Active jobs and paths with uncertain ownership stay in place.
- The daemon checks completed jobs hourly. It uses the publication time of `result.json` and gives jobs a ten-minute grace period. It prunes expired jobs first, then the oldest eligible jobs until the count and size fit `retention.max_completed_jobs` (100) and `retention.max_completed_total_mb` (256 MiB). `retention.max_completed_age_days` defaults to 14. Active jobs and jobs within the grace period take precedence over the limits. Legacy and reparse entries stay in place.
- The daemon removes stale JSON writer temporaries from its protected directory and cleans the current guest run after processing. Guest workspaces have an operator-managed lifetime. Studio keeps the last successful read of each state file during exhausted Windows sharing retries and continues to age the displayed telemetry.

### Check a deployment

Review `logs/daemon.log` and `state/status.json` in the bridge runtime directory if the heartbeat or guest check fails. Run the bridge tests from the repository root.

```powershell
python -B -m unittest discover -s bridge -p "test_*.py" -v
```

[Repository license](../LICENSE)
