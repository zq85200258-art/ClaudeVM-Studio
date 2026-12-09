# ClaudeVM Studio

> A lightweight, iOS 27 Liquid Glass desktop cockpit for running Claude Code & Claude Desktop inside an isolated Windows Hyper-V VM — with native embedded RDP, egress verification, passive MCP bridge quota telemetry, and zero-leak profile controls.

## Features

- **Native Embedded RDP Stage**: Seamless auto-resizing Hyper-V guest desktop inside a rounded Liquid Glass viewport with native borderless fullscreen transitions (compiled locally from auditable C# source `native/NativeRdpHost.cs` — zero prebuilt binary blobs in git).
- **Windows System Tray**: Close the window to hide it in the tray, left-click to restore it, or right-click for live VM, network, bridge, quota, and desktop status or to exit the launcher.
- **Live Network & Egress Inspector**: Real-time port probes, expected exit IP/country verification, gateway restart controls, and pluggable **Companion Service** cards (`*_command` arrays are edited manually in `config.local.json` and cannot be injected via the UI/HTTP API).
- **Claude MCP Bridge Cockpit**: Live daemon heartbeat, guest auth state, active model badge (`opus`), rolling **5-hour / weekly** (and optional weekly Opus) quota gauges from passive local telemetry, on-demand cache refresh (`bridge_refresh_quota`), circuit breaker reset, and session overview.
- **VM Resource & Privacy Controls**: Hyper-V dynamic memory telemetry & quick presets, plus RDP redirection locks (drives, printers, ports, smartcards, USB/PnP, audio capture locked off; timezone isolation paired with guest GPO `fEnableTimeZoneRedirection=0`; clipboard toggleable).
- **Companion Agent Skill (`skills/claude-vm/`)**: Included [claude-vm/SKILL.md](skills/claude-vm/SKILL.md) defining the Zero-CN ASCII airlock workflow, Anthropic Usage Policy & Consumer ToS pre-flight checklist, standing `opus` model policy, and session/quota/circuit-breaker discipline for MCP callers.
- **100% Config-Driven & Open-Source Safe**: Zero hardcoded real IPs, credentials, or vendor names. Built-in `--mock` mode lets anyone preview or contribute to the UI without Hyper-V.

## Architecture

- **Frontend (`frontend/`)**: React 19 + TypeScript + Vite + Motion (iOS 27 Liquid Glass design system).
- **Native Control (`native/`)**: Auditable C# 5 WinForms RDP host (`ImportRdp.cs`, `NativeRdpHost.cs`, `Build-NativeRdp.ps1`).
- **Backend (`backend/`)**: Pure Python 3.12 stdlib core implementing [docs/API_CONTRACT.md](docs/API_CONTRACT.md) (optional `pywebview` + `pythonnet` for the Windows desktop shell; `--dev-http` defaults to `--mock` only unless `--allow-live-http` with an ephemeral Bearer token is explicitly passed).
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

### 4. Install the Companion `claude-vm` Agent Skill (Optional)

Copy `skills/claude-vm/` into your agent's skills directory (for example, `~/.gemini/config/skills/claude-vm/` for Antigravity, or your MCP client's skills folder) so your host agent enforces the ASCII airlock, Usage Policy pre-flight gate, `opus` model policy, and circuit-breaker rules automatically.

## Documentation

- [System Architecture](docs/ARCHITECTURE.md)
- [Backend Guide](backend/README.md)
- [iOS 27 Liquid Glass Design System](docs/DESIGN_SYSTEM_IOS27.md)
- [Backend-Frontend API Contract](docs/API_CONTRACT.md)
- [Companion `claude-vm` Agent Skill](skills/claude-vm/SKILL.md)

## License

MIT
