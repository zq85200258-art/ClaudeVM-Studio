# Claude VM MCP bridge

Run Claude Code in a Windows Hyper-V guest from a host MCP client. The client uses stdio, and the host worker transfers jobs over PowerShell Direct on VMBus. You can use the bridge on its own or connect it to ClaudeVM Studio.

## 1. Prepare the Hyper-V guest

1. Enable Hyper-V on the Windows 11 Pro host and install Python 3.12 or later for all users. Create a Windows 11 Pro guest with the en-US language and region, your target time zone, and a dedicated Windows account such as `WORKSTATION-01\ClaudeUser`. Sign in once to initialize its profile. Give that account write access to `C:\CCWork` or the work directory you configure. [PowerShell Direct requirements](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/powershell-direct)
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

- Set `vm.name` to the Hyper-V VM name. A valid non-empty `vm.id` takes precedence. Fill in the guest computer name, username, profile directory, and work root to match the VM.
- Leave `host.bridge_root` blank to keep the queue, state, and logs under `bridge/`. For a separate runtime directory, give the host MCP user write access to it. Keep the runtime directory writable only by trusted bridge operators. Set `host.python_exe` if needed to select a trusted host Python executable for the SYSTEM task.
- Keep `gateway.enabled` at `false` to use the guest's existing internet connection. To use a managed gateway, set it to `true` and configure its task, probe endpoints, pause marker, and status file. The status JSON supplies `State` (`Online`), `Time` (a timestamp within 180 seconds), and `ExitIP` when a fixed IP is configured. A non-empty `expected_exit_ip` requires the guest runner to verify that IP and US egress.
- Add environment-specific names and IPs to `airlock.extra_forbidden_terms` and `airlock.extra_forbidden_ips`. For checks under both the host user and SYSTEM, list any host user identifiers you want protected in both contexts. Set your model, cooldown, and call budgets under `policy`.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-Bridge.ps1
```

The installer locks the host binaries and DPAPI files to Administrators and SYSTEM, configures the guest status line, starts the startup task, and verifies that the daemon acknowledges a quota refresh request. It then prints the MCP configuration. Rerun this command after changing the config or updating the bridge. Use `-SkipGuestSetup` for a host-only update. Guest setup saves an existing Claude settings file once as `settings.before-bridge.json` before updating its status line.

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
    "computer_name": "WORKSTATION-01",
    "credential_ref": "C:\\ProgramData\\ClaudeVM-Bridge\\guest-cred.xml"
  },
  "bridge": {
    "enabled": true,
    "root_dir": "bridge",
    "daemon_task_name": "ClaudeVM-Bridge",
    "default_model": "opus"
  }
}
```

Match `bridge.root_dir` to your bridge runtime directory if you changed it. Studio reads `state/status.json` and requests quota updates through `state/quota_refresh_request.json`. Quota sync uses local Claude Code and Claude Desktop telemetry. A window appears after Claude emits a usable sample.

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
