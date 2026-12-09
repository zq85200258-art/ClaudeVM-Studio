# ClaudeVM Studio

> A lightweight, iOS 27 Liquid Glass desktop cockpit for running Claude Code & Claude Desktop inside an isolated Windows Hyper-V VM — with native embedded RDP, egress verification, passive MCP bridge quota telemetry, and zero-leak profile controls.

## Features

- **Native Embedded RDP Stage**: Seamless auto-resizing Hyper-V guest desktop inside a rounded Liquid Glass viewport with native borderless fullscreen transitions (compiled locally from auditable C# source `native/NativeRdpHost.cs` — zero prebuilt binary blobs in git).
- **Windows System Tray**: Close the window to hide it in the tray, left-click to restore it, or right-click for live VM, network, bridge, quota, and desktop status or to exit the launcher.
- **Live Network & Egress Inspector**: Real-time port probes, expected exit IP/country verification, gateway restart controls, and pluggable **Companion Service** cards (`*_command` arrays are edited manually in `config.local.json` and cannot be injected via the UI/HTTP API).
- **Claude MCP Bridge Cockpit**: Live daemon heartbeat, guest auth state, active model badge (`opus`), rolling **5-hour / weekly** (and optional weekly Opus) quota gauges from passive local telemetry, on-demand cache refresh (`bridge_refresh_quota`), circuit breaker reset, and session overview.
- **VM Resource & Privacy Controls**: Hyper-V dynamic memory telemetry & quick presets, plus RDP redirection locks (drives, printers, ports, smartcards, USB/PnP, audio capture locked off; timezone isolation paired with guest GPO `fEnableTimeZoneRedirection=0`; clipboard toggleable).
- **Turnkey MCP Bridge Kit (`bridge/`)**: Complete config-driven host-to-guest VMBus MCP server (`mcp_server.py`), fail-closed Zero-CN & Usage Policy airlock (`gate.py`), passive native quota telemetry scripts (`Host-VMBusDaemon.ps1`, `Guest-RunClaude.ps1`, `Guest-StatusLine.ps1`), and one-command Admin installer (`Install-Bridge.ps1`) — see [bridge/README.md](bridge/README.md).
- **Companion Agent Skill (`skills/claude-vm/`)**: Included [claude-vm/SKILL.md](skills/claude-vm/SKILL.md) defining the Zero-CN ASCII airlock workflow, Anthropic Usage Policy & Consumer ToS pre-flight checklist, standing `opus` model policy, and session/quota/circuit-breaker discipline for MCP callers.
- **100% Config-Driven & Open-Source Safe**: Zero hardcoded real IPs, credentials, or vendor names. Built-in `--mock` mode lets anyone preview or contribute to the UI without Hyper-V.

## Architecture

- **Frontend (`frontend/`)**: React 19 + TypeScript + Vite + Motion (iOS 27 Liquid Glass design system).
- **Native Control (`native/`)**: Auditable C# 5 WinForms RDP host (`ImportRdp.cs`, `NativeRdpHost.cs`, `Build-NativeRdp.ps1`).
- **Backend (`backend/`)**: Pure Python 3.12 stdlib core implementing [docs/API_CONTRACT.md](docs/API_CONTRACT.md) (optional `pywebview` + `pythonnet` for the Windows desktop shell; `--dev-http` defaults to `--mock` only unless `--allow-live-http` with an ephemeral Bearer token is explicitly passed).
- **MCP Bridge (`bridge/`)**: Pure Python 3.12 stdlib MCP server (`mcp_server.py`, `gate.py`, `config_loader.py`) + Windows PowerShell 5.1 VMBus daemon & guest runners (`bridge/admin/*.ps1`) with one-command deployment (`Install-Bridge.ps1`) — see [bridge/README.md](bridge/README.md).
- **Agent Skill (`skills/claude-vm/`)**: Reusable [SKILL.md](skills/claude-vm/SKILL.md) instructions for AI coding agents calling the `claude-vm` MCP bridge (`claude_vm_status`, `claude_ask`, `claude_code`).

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
4. Copy `skills/claude-vm/` into your agent's skills directory (for example, `~/.gemini/config/skills/claude-vm/` or `.agents/skills/claude-vm/`).

```powershell
# Run the bridge airlock & MCP test suite offline
python -B -m unittest discover -s bridge -p "test_*.py" -v
```

## Documentation

- [System Architecture](docs/ARCHITECTURE.md)
- [Host Direct Edit RFC](docs/RFC_HOST_DIRECT_EDIT.md) (**Draft RFC — Not Implemented**)
- [Backend Guide](backend/README.md)
- [iOS 27 Liquid Glass Design System](docs/DESIGN_SYSTEM_IOS27.md)
- [Backend-Frontend API Contract](docs/API_CONTRACT.md)
- [Turnkey MCP Bridge Setup Guide](bridge/README.md)
- [Companion `claude-vm` Agent Skill](skills/claude-vm/SKILL.md)

## License

MIT
