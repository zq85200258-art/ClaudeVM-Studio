# Experimental Proposals (`rfcs/`)

> [!WARNING]
> Everything in `rfcs/` is **design exploration only (not implemented)**.
> Production `ClaudeVM Studio` v1.x stays strictly air-gapped at the host filesystem boundary (`fDisableCdm=1`, zero shared folders, explicit staged VMBus jobs through `bridge/gate.py`).

This directory indexes architecture proposals, engineering implementation plans, and threat models. See [the architecture documentation](../docs/ARCHITECTURE.md) for the implemented v1.x design.

## Index

| RFC | Title | Status | Risk Profile | Summary |
| :--- | :--- | :--- | :--- | :--- |
| [RFC-0001](0001-host-direct-edit.md) | **Host Direct Edit** | Draft / Not Implemented | **High** (Indirect Host RCE & Airlock Bypass) | Evaluates 5 architectures for allowing Claude inside the Hyper-V guest VM to directly read/edit host project files (from scoped `AF_HYPERV` MCP and shadow worktree brokers down to why SMB/SFTP and RDP `\\tsclient\` are rejected), with a full threat model and mandatory guardrails. |
| [RFC-0002](0002-v2-hardening-and-multi-profile.md) | **V2 Hardening and Multi-Profile Isolation** | Draft Implementation Plan / Approved for Implementation | **Isolation and migration** | Specifies SYSTEM privilege hardening, bounded bridge retention, section deltas, thinking effort, opt-in VM profiles, and an on-demand isolation audit. |
| [RFC-0003](0003-l3-wireguard-snat-tcp-alignment.md) | **L3 WireGuard SNAT TCP Stack Alignment** | Draft / Concept Only (Not Implemented) | **Network architecture** | Architectural reserve using an end-to-end L3 WireGuard tunnel and pure exit-side L3 SNAT/`MASQUERADE` (zero TCP termination) to eliminate Linux-exit L4 TCP (`TTL`/`JA4T`) vs. Windows 11 L7 mismatches if ever enforced. |
