# ClaudeVM Studio

[简体中文](README.zh-CN.md)

> A lightweight, iOS 27 Liquid Glass desktop cockpit for running Claude Code & Claude Desktop inside an isolated Windows Hyper-V VM — with native embedded RDP, egress verification, passive MCP bridge quota telemetry, and zero-leak profile controls.

## Long jobs and recovery

Use a bridge that advertises all six [MCP tools](skills/claude-vm/SKILL.md#6-mcp-tool-reference). Check `claude_vm_status()` for quota and daemon health before starting.

1. Launch `claude_ask` or `claude_code` once. `timeout_sec=0` defaults to unlimited runtime. The turn cap still applies (25 for review, 80 for edits, up to 500). For multi-hour work, ask `claude_code` to write each section to disk as it finishes.
2. Set `async_job=True` to detach immediately. Otherwise, after `wait_sec=600` seconds a running job returns `state="running"`, `detached=True` and a `job_id`. The guest continues. Use `claude_job_status(job_id)` for progress, `claude_job_wait(job_id, wait_sec=600)` for another window or `claude_job_cancel(job_id)` for a clean stop with partial recovery.
3. The runner saves incremental text via `--include-partial-messages`. Two consecutive `ECONNRESET` API disconnects end the job as `network_interrupted` to prevent retry storms. After interruption, timeout or cancellation, inspect `partial_response_text`, `outputs_dir`, `changed_files`, `resumable_session_id` and five-hour quota before resuming. Never retry blindly.

### TCP keep-alive for silent thinking phases

In elevated Windows PowerShell 5.1, use the active Studio profile in `config.local.json` (`vm.vm_id` or `vm.vm_name`, plus `vm.credential_ref` for the local credential XML).

```powershell
.\tools\Enable-LongStreamKeepAlive.ps1
# Optional host settings, gateway YAML and explicit task restart
.\tools\Enable-LongStreamKeepAlive.ps1 -IncludeHost -MihomoConfigPath $yamlPath -GatewayScheduledTaskName $taskName -RestartGateway
```

[Enable-LongStreamKeepAlive.ps1](tools/Enable-LongStreamKeepAlive.ps1) uses VMBus for the guest. On sockets using [Windows TCP keep-alive defaults](https://learn.microsoft.com/en-us/windows/win32/winsock/sio-keepalive-vals), probes start after 45 idle seconds and retry after 10 seconds without an ACK. The application must enable keep-alive. This helps the local HTTP CONNECT leg during 10–30 minutes of silence. The optional mihomo update sets `keep-alive-interval: 30` and `keep-alive-idle: 60` in a single UTF-8 block mapping. Restart the gateway only during a maintenance window.

## v2.2.0 · Workstation Upgrade

- In Settings, choose 4, 8 or 12 vCPUs and 8, 12 or 16 GB of fixed memory. Review changes before restarting a running VM. Powered-off VMs stay off. Apply dynamic memory presets separately.
- For experimental GPU-PV, use fixed memory, sync the partition with `tools/Sync-VmGpuPartition.ps1` and check the device inside the guest with `tools/Test-GuestGpu.ps1`. The 11-point audit includes GPU and memory readiness.
- Use `tools/Export-VmArtifact.ps1` to export guest artifacts into quarantine for review.

## Features

- **Native Embedded RDP Stage**: Seamless auto-resizing Hyper-V guest desktop inside a rounded Liquid Glass viewport with native borderless fullscreen transitions (compiled locally from auditable C# source `native/NativeRdpHost.cs` — zero prebuilt binary blobs in git).
- **AF_HYPERV Workspace Workbench (`工作台`)**: Bind local host projects directly in Studio with automatic `git worktree` / shadow-copy isolation (never mutating your dirty primary checkout directly), built-in `.git`/`.env`/`node_modules`/`.vscode` & binary filters, visual `gate.py` pre-sync airlock diagnostics (secrets/AUP/host-ID always blocked; `strict_ascii` toggleable per project), zero-TCP `AF_HYPERV` incremental SHA-256 sync into guest local NTFS, live `--include-partial-messages` (`text_delta`) streaming with unlimited long-job support (`timeout_sec=0`, `max_turns` up to `500`, instant Job Object cancellation), and colored Unified Diff review with base-hash conflict detection & atomic apply/discard.
- **Windows System Tray & Single-Instance Wakeup**: Close the window to hide it in the tray, left-click or re-launch the shortcut to bring the existing window to the foreground, or right-click for an animated, rounded iOS 27 Liquid Glass popup card (`native/NativeTrayMenu.cs`, synced live to the active light/dark theme, color preset, and glass sliders) showing VM, network, bridge, quota, and desktop status.
- **Live Network & Egress Inspector**: Real-time port probes, expected exit IP/country verification, gateway restart controls, and pluggable **Companion Service** cards (`*_command` arrays are edited manually in `config.local.json` and cannot be injected via the UI/HTTP API).
- **Claude MCP Bridge Cockpit**: Live daemon heartbeat, guest auth state, active model badge (`opus`), rolling **5-hour / weekly** (and optional weekly Opus) quota gauges from passive local telemetry, on-demand cache refresh (`bridge_refresh_quota`), circuit breaker reset, and session overview.
- **VM Resource & Privacy Controls**: Hyper-V dynamic memory telemetry & quick presets, plus RDP redirection locks (drives, printers, ports, smartcards, USB/PnP, audio capture locked off; timezone isolation paired with guest GPO `fEnableTimeZoneRedirection=0`; clipboard toggleable).
- **Turnkey MCP Bridge Kit (`bridge/`)**: Complete config-driven host-to-guest VMBus MCP server (`mcp_server.py`), fail-closed Zero-CN & Usage Policy airlock (`gate.py`), passive native quota telemetry scripts (`Host-VMBusDaemon.ps1`, `Guest-RunClaude.ps1`, `Guest-StatusLine.ps1`), and one-command Admin installer (`Install-Bridge.ps1`) — see [bridge/README.md](bridge/README.md).
- **Companion Agent Skill (`skills/claude-vm/`)**: Included [claude-vm/SKILL.md](skills/claude-vm/SKILL.md) defining the Zero-CN ASCII airlock workflow, Anthropic Usage Policy & Consumer ToS pre-flight checklist, standing `opus` model policy, and session/quota/circuit-breaker discipline for MCP callers.
- **100% Config-Driven & Open-Source Safe**: Zero hardcoded real IPs, credentials, or vendor names. Built-in `--mock` mode lets anyone preview or contribute to the UI without Hyper-V.

## v2 & v2.1 (`v2.1.2`)

RFC-0002 is implemented through PR-1 to PR-6. Bridge installs run a protected SYSTEM daemon and use per-instance credentials, queues and retention. Studio publishes section-level snapshot deltas and can edit the Bridge thinking effort when its operator configuration is writable. The opt-in 2.0 catalog pins VM identities, checks for overlapping bindings, and detaches the current RDP session before switching. The read-only isolation audit runs on demand. Existing 1.1 files keep their format until explicit promotion. [RFC-0002](rfcs/0002-v2-hardening-and-multi-profile.md)

`v2.1.0` hardens workspace `expected_snapshot_epoch` fencing across all mutating VM/network/bridge actions, pins Win32 process handles + `start_ticks` for targeted guest timeout cleanup (never killing unrelated interactive `claude.exe` sessions), adds continuous 10s daemon heartbeats (`90s` stale threshold) with `ACTION_BUSY` restart protection and `< 4 MiB` bounded result recovery, supports stateless `PlannedBytes` installer rollback on stock Windows 11 (`TrustedInstaller` `csc.exe`), precompiles `BridgeFileBoundary.dll` for ~3s daemon cold-starts, and speeds up `gate.py` airlock pre-screening (~11x).

## Architecture

- **Frontend (`frontend/`)**: React 19 + TypeScript + Vite + Motion (iOS 27 Liquid Glass design system).
- **Native Control (`native/`)**: Auditable C# 5 WinForms RDP host (`ImportRdp.cs`, `NativeRdpHost.cs`), per-pixel alpha animated Liquid Glass tray menu (`NativeTrayMenu.cs`, compiled together via `Build-NativeRdp.ps1`), and zero-dependency `AF_HYPERV` host library + guest agent (`HvSocketBridge.cs`, `Build-HvSocket.ps1`, compiled locally via `.NET Framework 4.x csc.exe` with `--loopback-test` offline verification).
- **Backend (`backend/`)**: Pure Python 3.12 stdlib core implementing [docs/API_CONTRACT.md](docs/API_CONTRACT.md), including the Shadow Worktree filtered sync & diff/apply engine (`workspace_engine.py`) and optional `pywebview` + `pythonnet` Windows desktop shell (`--dev-http` defaults to `--mock` only unless `--allow-live-http` with an ephemeral Bearer token is explicitly passed).
- **MCP Bridge (`bridge/`)**: Pure Python 3.12 stdlib MCP server (`mcp_server.py`, `gate.py`, `config_loader.py`) + Windows PowerShell 5.1 VMBus daemon & guest runners (`bridge/admin/*.ps1`) with one-command deployment (`Install-Bridge.ps1`) — see [bridge/README.md](bridge/README.md).
- **Agent Skill (`skills/claude-vm/`)**: Reusable [SKILL.md](skills/claude-vm/SKILL.md) instructions for AI coding agents calling the `claude-vm` MCP bridge (status, launch, monitor, wait and cancel).

## Quick Start

### 1. Frontend Preview (Built-In Mock, No Hyper-V Required)

```bash
cd frontend
npm install
npm run dev
```

### 2. Full Windows Desktop App (Live Hyper-V + Embedded RDP)

```powershell
# 1) Create your private local config (gitignored; never commit real IPs/paths)
Copy-Item config.example.json config.local.json
# Edit config.local.json with your VM name, local DPAPI credential XML path, and ports.

# 2) Build frontend production bundle
cd frontend
npm install
npm run build
cd ..

# 3) Compile native RDP host DLLs locally from Windows mstscax.dll
powershell -ExecutionPolicy Bypass -File .\native\Build-NativeRdp.ps1

# 4) Install optional Python desktop dependencies & launch (Run as Admin for Hyper-V)
python -m venv .venv
.\.venv\Scripts\pip install -r backend\requirements.txt
.\.venv\Scripts\python -B -m backend
```

### 3. Mock Desktop Window / Backend Unit Tests

```powershell
python -B -m backend --mock
python -B -m unittest discover -s tests -v
```

See [backend/README.md](backend/README.md) for `--dev-http` and flag details.

### 4. Deploy the Turnkey MCP Bridge + Companion Skill (Optional)

Follow [bridge/README.md](bridge/README.md) to deploy the isolated VMBus MCP bridge in 4 steps:

1. Export the guest credential once (`Get-Credential | Export-Clixml C:\ProgramData\ClaudeVM-Bridge\guest-cred.xml` — reused by both Studio RDP and the bridge).
2. Copy `bridge/bridge.config.example.json` to `bridge/bridge.config.local.json` and set your Hyper-V VM name and guest username (`gateway.enabled` defaults to `false` so no separate gateway service is required).
3. Run `powershell -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-Bridge.ps1` as Administrator — installs the SYSTEM VMBus task, configures Claude Code's native `statusLine`, and prints a ready-to-paste `mcpServers` config.
4. Copy only `skills/claude-vm/SKILL.md` into your agent's skills directory (for example, `~/.gemini/config/skills/claude-vm/` or `.agents/skills/claude-vm/`).

```powershell
# Run the bridge airlock & MCP test suite offline
python -B -m unittest discover -s bridge -p "test_*.py" -v
```

### 5. Deploy the `AF_HYPERV` Workspace Workbench Agent (Optional)

To run local host projects directly from Studio's **Workspace (`工作台`)** tab over zero-TCP `AF_HYPERV` sockets (without SMB/WebDAV/RDP drive mapping):

```powershell
# 1) Compile native/ClaudeVMHvSock.dll and native/ClaudeVMGuestAgent.exe locally
powershell -ExecutionPolicy Bypass -File .\native\Build-HvSocket.ps1

# 2) Preview deployment, then run as Administrator to register the AF_HYPERV GUID
#    and deploy the ~70 KB zero-dependency agent into the guest over PowerShell Direct
powershell -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-WorkspaceAgent.ps1 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File .\bridge\admin\Install-WorkspaceAgent.ps1

# 3) Run offline native loopback & workspace engine tests (no Hyper-V required)
python -B -m unittest tests/test_hvsock_build_and_protocol.py tests/test_workspace_engine.py -v
```

See [docs/WORKSPACE_PROTOCOL.md](docs/WORKSPACE_PROTOCOL.md) for framing, security/anti-detection guarantees, and `-SkipGuestDeploy` / `-Uninstall` flags.

## RFCs

[RFC-0001](rfcs/0001-host-direct-edit.md) and [RFC-0003](rfcs/0003-l3-wireguard-snat-tcp-alignment.md) remain design RFCs. The default MCP bridge uses staged VMBus jobs with RDP drive redirection (`fDisableCdm=1`) disabled; the opt-in **Workspace Workbench** (`backend/workspace_engine.py` + `native/HvSocketBridge.cs`) implements an isolated `AF_HYPERV` shadow-sync + diff-approval workflow without SMB/WebDAV or guest OS mounts.

### [RFC-0001: Direct Host File Editing from Inside the VM](rfcs/0001-host-direct-edit.md)

Explores aggressive designs for letting Claude Code / Claude Desktop inside the isolated Hyper-V guest directly read and edit host project files — without hiding the security and isolation trade-offs:

| Approach | Transport | `gate.py` Airlock | Verdict |
| :--- | :--- | :--- | :--- |
| **Current Baseline (v2)** | VMBus / PowerShell Direct | Double preflight on staged jobs | **Keep as default** |
| **Option 3: Scoped Filesystem MCP/RPC Broker** | `AF_HYPERV` (no TCP/IP) | Per-call read/write filtering | **First prototype candidate** (no guest OS mount; host `git worktree` + diff approval; shell forbidden) |
| **Option 1: NTFS Shadow + Atomic Patch Broker** | `AF_HYPERV` | Inline on sync & apply | Consider only if native guest IDE/test tools are required |
| **Option 2: Sanitizing Virtual Mount (WinFsp / 9P)** | `AF_HYPERV` | Per-operation policy & metadata strip | Heavy driver/oplock/cache complexity; IDE-in-VM only |
| **Option 4: Internal-vSwitch SMB3 / SFTP Share** | Internal vSwitch TCP | **Bypassed** | **Reject** (lateral surface + raw host metadata/secret leak) |
| **Option 5: RDP Drive Redirection (`\\tsclient\`) / Raw VHDX** | RDP channel / block device | **Bypassed** | **Reject** (broad drive exposure, instant pivot, NTFS corruption risk) |

**Key Risks Documented in RFC-0001**:
- **Indirect Host RCE from File-Edit-Only Access**: Even without a host shell, guest writes to `.git/hooks/*`, `.git/config`, `.vscode/tasks.json`, `package.json`, `Makefile`, `pyproject.toml`/`conftest.py`, or `.ps1`/`.lnk` execute code on the host the next time Git, an IDE, or tests run; symlinks, NTFS junctions, hardlinks, ADS, and TOCTOU races require handle-anchored root containment.
- **Airlock Bypass & Host Identity Leakage**: Direct shares leak non-ASCII comments/filenames, real host paths/usernames, `.env` secrets, `git log` timezone offsets, NTFS owner SIDs, and `Zone.Identifier` ADS into guest Claude sessions.
- **Data Loss & Concurrency**: Requires a dedicated throwaway `git worktree` (never the dirty primary checkout), explicit host diff approval, sharing-violation conflict handling, and a non-admin broker (never reusing the privileged `SYSTEM` job daemon).

Read the full specification, threat model, and mandatory prototype guardrails in [rfcs/0001-host-direct-edit.md](rfcs/0001-host-direct-edit.md), review the v2 hardening/multi-profile engineering plan in [rfcs/0002-v2-hardening-and-multi-profile.md](rfcs/0002-v2-hardening-and-multi-profile.md), or read the deferred L3 WireGuard SNAT TCP-alignment concept in [rfcs/0003-l3-wireguard-snat-tcp-alignment.md](rfcs/0003-l3-wireguard-snat-tcp-alignment.md) (all indexed in [rfcs/README.md](rfcs/README.md)).

## Documentation

- [AF_HYPERV Workspace Protocol](docs/WORKSPACE_PROTOCOL.md)
- [Experimental Hyper-V GPU-PV Guide](docs/GPU_PV.md)
- [Quarantined Guest Artifact Export](docs/ARTIFACT_EXPORT.md)
- [System Architecture](docs/ARCHITECTURE.md)
- [Backend Guide](backend/README.md)
- [iOS 27 Liquid Glass Design System](docs/DESIGN_SYSTEM_IOS27.md)
- [Backend-Frontend API Contract](docs/API_CONTRACT.md)
- [Turnkey MCP Bridge Setup Guide](bridge/README.md)
- [Companion `claude-vm` Agent Skill](skills/claude-vm/SKILL.md)
- [RFC index](rfcs/README.md)

## License

MIT
