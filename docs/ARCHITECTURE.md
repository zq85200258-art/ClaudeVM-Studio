# ClaudeVM Studio — System Architecture

## 1. High-Level Topology

```
+-------------------------------------------------------------------+
|  Windows Desktop Shell (pywebview / WinForms + Edge WebView2)     |
|                                                                   |
|  +---------------------------+  +------------------------------+  |
|  | React + TS + Vite UI      |  | NativeRdpHost (C# AxHost)    |  |
|  | (iOS 27 Liquid Glass)     |  | Native HWND clipped to       |  |
|  | - Floating Glass Sidebar  |  | rounded rect when Desktop    |  |
|  | - Top Status Pill Bar     |  | tab is active & unobstructed |  |
|  | - Network / Bridge / VM   |  +--------------+---------------+  |
|  +-------------+-------------+                 |                  |
|                | pywebview.api / HTTP          | RDP (127.0.0.1)  |
|  +-------------v-------------------------------v---------------+  |
|  | Python 3.12 Backend Service Layer (backend/)                |  |
|  | - ConfigStore (config.local.json + schema validation)       |  |
|  | - HyperVAdapter (VM state, dynamic RAM, start/stop/presets) |  |
|  | - EgressProbeAdapter (TCP ports, exit IP/country, gateway)  |  |
|  | - BridgeMonitorAdapter (status/quota/breaker/sessions)      |  |
|  | - CompanionServiceAdapter (user-configured service slots)   |  |
|  | - MockBackend (--mock mode for zero-Hyper-V UI preview)     |  |
|  +-------------------------------------------------------------+  |
+-------------------------------------------------------------------+
```

## 2. Critical Engineering Constraint: WinForms HWND Z-Order

In `pywebview` on Windows (WinForms + WebView2), `NativeRdpHost` is a native WinForms child control positioned **above** the WebView2 rendering surface.

- **Rule 1**: HTML elements (modals, dropdowns, popovers, toasts) **cannot** float over the native RDP HWND while `visible = true`.
- **Rule 2**: Whenever the user switches away from the `Desktop` tab, opens any modal/drawer/sheet, or minimizes the window, the frontend MUST call `update_rdp_layout({ visible: false, hidden: true, ... })` immediately. For popovers, set `require_hidden_ack: true` and wait for `hidden_ack: true` before showing the overlay. For a 2.0 catalog, include the current `expected_snapshot_epoch` on layout and fullscreen requests.
- **Rule 3**: On the `Desktop` view, the floating glass sidebar and top status capsule live strictly outside the RDP stage container rect; the RDP container's CSS border-radius (`21px`) is passed to `NativeRdpHost.RoundCorners(radius)` (scaled by DPI).

## 3. Open-Source Security & Privacy Boundaries

1. **Zero secrets in repo**: `config.example.json` contains placeholders only. Runtime profiles live in `config.local.json` (gitignored) or `%APPDATA%\ClaudeVM-Studio\config.json`.
2. **No shell injection**: Backend executes external tools strictly via `subprocess.run(argv, shell=False)` with allowlisted commands/arguments and strict timeouts.
3. **Credential redaction**: Passwords loaded from DPAPI/Windows Credential XML are passed directly in memory to `NativeRdpHost.Open(...)` and NEVER returned to JavaScript or logged to disk.
4. **Source-only native control**: `native/ImportRdp.cs` and `native/NativeRdpHost.cs` compile `MSTSCLib.dll` and `ClaudeVMNative.dll` locally from Windows' own `mstscax.dll` via `native/Build-NativeRdp.ps1`. No binary DLLs are committed to git.

## 4. Dual-Transport Frontend/Backend Decoupling

The frontend communicates through a single typed adapter (`frontend/src/services/bridge.ts`) that supports 3 modes automatically:

1. **Desktop mode**: `window.pywebview.api.<method>(payload)` (production app).
2. **HTTP dev mode**: `http://127.0.0.1:18790/api/v1/...` (Vite HMR frontend talking to the local Python backend directly during development).
3. **Built-in Mock mode**: Pure TypeScript realistic state simulator when neither `pywebview` nor local HTTP backend is running (instant browser preview & CI UI checks).
