# Experimental Proposals (`rfcs/`)

> [!WARNING]
> Everything in `rfcs/` is **design exploration only (not implemented)**.
> Production `ClaudeVM Studio` v1.x stays strictly air-gapped at the host filesystem boundary (`fDisableCdm=1`, zero shared folders, explicit staged VMBus jobs through `bridge/gate.py`).

This directory keeps aggressive architectural explorations, trade-off analyses, and threat models separated from the implemented v1.x documentation in [docs/](../docs/ARCHITECTURE.md).

## Index

| RFC | Title | Status | Risk Profile | Summary |
| :--- | :--- | :--- | :--- | :--- |
| [RFC-0001](0001-host-direct-edit.md) | **Host Direct Edit** | Draft / Not Implemented | **High** (Indirect Host RCE & Airlock Bypass) | Evaluates 5 architectures for allowing Claude inside the Hyper-V guest VM to directly read/edit host project files (from scoped `AF_HYPERV` MCP and shadow worktree brokers down to why SMB/SFTP and RDP `\\tsclient\` are rejected), with a full threat model and mandatory guardrails. |
