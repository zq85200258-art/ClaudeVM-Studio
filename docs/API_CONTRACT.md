# ClaudeVM Studio — Backend-Frontend API Contract (`v2.2`)

This document is the single source of truth between the **React + TypeScript + Vite Frontend (`frontend/`)** and the **Python 3.12 Backend (`backend/`)**.

---

## 1. Transport & Envelope Rules

Every backend method MUST be exposed identically on BOTH transports:

1. **Production Desktop (`pywebview`)**: `window.pywebview.api.<method_name>(payload_dict)`
2. **Local HTTP Dev Server** (`python -m backend --mock --dev-http --port 18790`)
   - `GET /api/v1/snapshot` calls `get_snapshot()`.
   - `POST /api/v1/snapshot` calls `get_snapshot_delta(cursor)` with a JSON object. The same origin, authentication, body size, and deadline rules apply to both POST routes.
   - `GET /api/v1/config` calls `get_config()`.
   - `POST /api/v1/actions/<method_name>` calls `<method_name>(payload)`. Every action request requires `Content-Type: application/json`, including requests with an empty body.
   - HTTP binds to IPv4 loopback. Cross-origin browser access is allowed from `http://localhost:5173` and `http://127.0.0.1:5173`.
   - Live HTTP requires `--allow-live-http`. Supply `Authorization: Bearer <token>` on GET and POST. The launcher prints a new token once per live server launch unless you provide one with `--token` or `CLAUDEVM_HTTP_TOKEN`. Mock mode defaults to tokenless access and supports the same explicit token settings. OPTIONS preflight accepts the `Authorization` request header without a token.
   - Responses carry `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. The server accepts 16 concurrent requests and enforces a five-second total read deadline and a 1 MiB body limit.

### Standard Response Envelope

Every call MUST return a JSON-serializable object with this exact shape:

```json
{
  "ok": true,
  "data": { ... },
  "error": null,
  "timestamp": "2026-12-08T08:00:00Z"
}
```

On error (NEVER throw raw stack traces to JS, NEVER leak credentials/passwords):

```json
{
  "ok": false,
  "data": null,
  "error": {
    "code": "CONFIG_INVALID",
    "message": "Human-readable safe error message"
  },
  "timestamp": "2026-12-08T08:00:00Z"
}
```

### Error codes

| Scope | Codes |
| --- | --- |
| Request and response | `INVALID_PAYLOAD`, `INTERNAL_ERROR` |
| HTTP transport | `INVALID_REQUEST`, `INVALID_JSON`, `PAYLOAD_TOO_LARGE`, `PERMISSION_DENIED`, `UNAUTHORIZED`, `REQUEST_TIMEOUT`, `SERVER_BUSY` |
| Configuration and actions | `CONFIG_INVALID`, `CONFIG_WRITE_FAILED`, `NOT_FOUND`, `COMMAND_FAILED`, `ACTION_BUSY`, `VM_OFFLINE`, `VM_STATE_UNSUPPORTED`, `HOST_RESOURCES_INSUFFICIENT`, `GPU_REQUIRES_FIXED_MEMORY`, `GPU_STATE_UNKNOWN`, `COMPUTE_VERIFY_FAILED`, `COMPUTE_ROLLBACK_REQUIRED`, `GATEWAY_TIMEOUT`, `CONFIRM_RESTART_REQUIRED`, `CONFIRM_BINDING_REQUIRED`, `PROFILE_CHANGED`, `CONFIG_CONFLICT`, `PLATFORM_UNSUPPORTED` |
| Workspace Workbench | `WORKSPACE_GATE_BLOCKED`, `WORKSPACE_TRANSPORT_UNAVAILABLE`, `WORKSPACE_SYNC_FAILED` |
| Desktop RDP | `CREDENTIAL_UNAVAILABLE`, `NATIVE_RDP_NOT_BUILT`, `NATIVE_RDP_DESKTOP_REQUIRED`, `NATIVE_RDP_DEPENDENCY_MISSING`, `NATIVE_RDP_LOAD_FAILED`, `NATIVE_RDP_FAILED`, `WINDOW_FULLSCREEN_FAILED` |
| Launcher diagnostics | `DESKTOP_DEPENDENCY_MISSING`, `DESKTOP_START_FAILED`, `FRONTEND_NOT_BUILT`, `STARTUP_FAILED` |

Action errors use an HTTP 200 response with `ok: false`. Transport failures use the corresponding HTTP status, including 401 for authentication, 408 for a body read timeout, and 503 when all request slots are occupied. Launcher diagnostics appear on stderr.

---

## 2. Core Read Endpoints

### 2.1 `get_snapshot()` and `get_snapshot({})` (`GET /api/v1/snapshot`)

Returns the complete live cockpit snapshot in one fast call (target latency **< 150 ms** by caching slow probes in background worker threads — NEVER block the UI thread on `curl` or PowerShell!).

```json
{
  "mode": "live | mock",
  "profile_name": "Default Isolated Workspace",
  "snapshot_epoch": "4c886978139241aaaaab786c294e61ee",
  "snapshot_rev": 2,
  "revisions": {
    "mode": 0,
    "profile_name": 0,
    "vm": 1,
    "network": 1,
    "bridge": 1,
    "companion_services": 0,
    "config_summary": 0
  },
  "vm": {
    "name": "Example VM",
    "state": "Running | Off | Starting | Stopping | Saved | Paused | Unknown",
    "uptime_sec": 3600,
    "uptime_started_at": "2026-12-08T07:00:00Z",
    "cpu_count": 4,
    "dynamic_memory": true,
    "memory_startup_mb": 4096,
    "gpu_partition": { "state": "detached", "adapter_count": 0 },
    "memory_assigned_mb": 4096,
    "memory_demand_mb": 2375,
    "memory_min_mb": 4096,
    "memory_max_mb": 12288,
    "host_ram_free_mb": 16384,
    "host_ram_total_mb": 32768,
    "rdp_state": "disconnected | connecting | connected | error",
    "rdp_resolution": "1440x900",
    "rdp_status_text": "Connected · Auto-fit",
    "policies": {
      "clipboard_enabled": true,
      "drives_blocked": true,
      "timezone_redirection_blocked": true,
      "audio_capture_blocked": true
    }
  },
  "network": {
    "gateway_name": "VM-Gateway",
    "gateway_state": "online | degraded | offline | unknown",
    "expected_exit_ip": "203.0.113.10",
    "expected_country": "US",
    "actual_exit_ip": "203.0.113.10",
    "actual_country": "US",
    "colo": "LAX",
    "exit_verified": true,
    "latency_ms": 42,
    "last_checked_at": "2026-12-08T08:00:00Z",
    "ports": [
      { "id": "socks", "label": "Local Gateway SOCKS", "host": "127.0.0.1", "port": 1080, "open": true },
      { "id": "vm_relay", "label": "VM Isolated Relay", "host": "172.16.0.1", "port": 8080, "open": true },
      { "id": "rdp_relay", "label": "Local RDP Relay", "host": "127.0.0.1", "port": 13389, "open": true }
    ]
  },
  "bridge": {
    "enabled": true,
    "daemon_healthy": true,
    "daemon_stale": false,
    "heartbeat_age_sec": 4.2,
    "heartbeat_at": "2026-12-08T07:59:55.800Z",
    "guest_claude_installed": true,
    "guest_claude_logged_in": true,
    "default_model": "opus",
    "default_effort": "auto",
    "effort_source": "studio",
    "effort_revision": null,
    "guest_exit_ip": "203.0.113.10",
    "last_error": "",
    "queues": { "queued": 0, "running": 0, "completed": 6 },
    "quota": {
      "plan_label": "Claude Pro",
      "source": "official_sync",
      "sampled_at": "2026-12-08T08:30:00Z",
      "source_kind": "claude_local_cache",
      "five_hour": {
        "enabled": true,
        "used_percent": 28,
        "calls_count": 5,
        "resets_at": "2026-12-08T10:30:00Z"
      },
      "weekly": {
        "enabled": true,
        "used_percent": 16,
        "opus_enabled": false,
        "opus_used_percent": null,
        "calls_count": 24,
        "resets_at": "2026-12-12T00:00:00Z"
      },
      "local_guard": {
        "cooldown_min_sec": 0,
        "cooldown_max_sec": 35,
        "cooldown_remaining_sec": 0,
        "cooldown_until": null
      }
    },
    "circuit_breaker": {
      "tripped": false,
      "reason": "",
      "until": null
    },
    "sessions": [
      { "slug": "default", "session_id": "00000000-0000-4000-8000-000000000001", "updated_at": "2026-12-08T07:02:00Z" }
    ]
  },
  "companion_services": [
    {
      "id": "service-1",
      "name": "Companion Proxy Service",
      "description": "Fixed-egress companion service",
      "enabled": true,
      "running": true,
      "healthy": true,
      "summary": "Fixed · 203.0.113.10 (US)",
      "last_checked_at": "2026-12-08T08:00:00Z"
    }
  ],
  "config_summary": {
    "config_path": "config.local.json",
    "theme": "light",
    "language": "zh-CN",
    "poll_interval_ms": 5000,
    "cpu_presets": [4, 8, 12],
    "fixed_memory_presets_mb": [8192, 12288, 16384],
    "memory_presets_mb": [
      { "id": "light", "label": "Light (4-8 GB)", "min_mb": 4096, "startup_mb": 4096, "max_mb": 8192 },
      { "id": "balanced", "label": "Balanced (4-12 GB)", "min_mb": 4096, "startup_mb": 4096, "max_mb": 12288 },
      { "id": "heavy", "label": "Heavy (8-16 GB)", "min_mb": 8192, "startup_mb": 8192, "max_mb": 16384 }
    ]
  }
}
```

`timezone_redirection_blocked` describes the enforced policy. The client locks `redirect_timezone: false`, and the Windows guest must apply the Group Policy setting `fEnableTimeZoneRedirection=0` to enforce the block inside the VM.

#### Snapshot deltas via `get_snapshot_delta(cursor)` (`POST /api/v1/snapshot`)

Start with one full read. Send its `snapshot_epoch`, `snapshot_rev`, and `revisions` as the JSON object on the next poll. The revision map has exactly the seven keys shown above. Each value and the overall revision are nonnegative safe integers. The backend advances each changed section once and advances the overall revision once per committed batch.

A compatible cursor receives `{ full: false, snapshot_epoch, snapshot_rev, revisions, changed }`. Each key in `changed` carries the complete value for that section. An unchanged snapshot returns `changed: {}`. Commit the new cursor together with the merged sections. A missing, incompatible, or out-of-range cursor receives `{ full: true, snapshot }` with the full data and its new cursor. A non-object payload uses `INVALID_PAYLOAD`, and a malformed JSON body uses `INVALID_JSON`.

Full reads and changed sections always include `uptime_sec`, `heartbeat_age_sec`, and `cooldown_remaining_sec`. Use the UTC anchors to advance those displays locally and use the numeric fields when an anchor is `null`. Elapsed-time ticks keep the same revision. Transitions such as a stale heartbeat, an expired cooldown, and a health change advance the affected section. `network.last_checked_at` is the time of the most recent verification or authoritative telemetry sample and is empty while neither is available.

### 2.2 `get_config()` (`GET /api/v1/config`)
Returns the active workspace as a redacted, editable schema `1.1` projection matching `config.example.json`, including when the file on disk is a `2.0` catalog. The projection omits shared `sampling` settings from the editor response. Secret fields like plaintext passwords/tokens/private keys are NEVER included; only path references (e.g. `credential_ref`). The optional `ui` appearance keys (`color_style`: `apple | cool | warm | neutral`, `glass_opacity`: `18–94`, `blur_px`: `0–48`, `glow_intensity`: `0–100`, `rim_intensity`: `0–100`) are additive and may be passed through verbatim when saving `config.local.json`.

### 2.3 `save_config(payload)` (`POST /api/v1/actions/save_config`)
Validates schema `1.1`, rejects any payload containing suspicious plaintext secret keys (`password`, `secret`, `token`, `private_key`, `api_key`), and atomically writes `config.local.json` (never overwrites `config.example.json`). Accepts a partial patch or full 1.1-shaped config. For a 2.0 catalog, include `expected_snapshot_epoch` from the snapshot used to open the editor. A missing or mismatched epoch returns `PROFILE_CHANGED`. Plain 1.1 profiles retain the legacy request shape. A VM identity edit in a 2.0 catalog returns `CONFIRM_BINDING_REQUIRED` and must be submitted through the profile editor.

Add or change non-empty `companion_services[*].inspect_command`, `start_command`, or `stop_command` by editing `config.local.json` manually and restarting the backend. The API accepts identical command arrays for the same service ID, clears commands with `[]`, and allows edits to service metadata. Commands use local executables and argument arrays.

The credential reference accepts a local `.xml` path. Gateway status and the bridge root accept local absolute paths or paths relative to the profile. Bridge state files use relative paths within the bridge root. These paths exclude UNC, device, and reparse paths such as symlinks and junctions. The minimum UI poll interval is 1000 ms.

### 2.4 `validate_config(payload)` (`POST /api/v1/actions/validate_config`)
Dry-run validator used by the frontend Network AI-Assisted Import panel before saving. Returns `{ "valid": true|false, "errors": [...], "warnings": [...] }`.

### 2.4.1 `ui_set_appearance(payload)` (`POST /api/v1/actions/ui_set_appearance`)
Synchronizes live ephemeral UI appearance settings to the backend so native desktop chrome (such as the animated Liquid Glass system tray popup) matches the active Studio theme and glass sliders in real time without modifying `config.local.json` or `get_snapshot()`'s seven sections. Does not require `expected_snapshot_epoch` (optional if provided).
- Input (partial or full object):
  ```json
  {
    "theme": "light | dark",
    "color_style": "apple | cool | warm | neutral",
    "glass_opacity": 46,
    "blur_px": 28,
    "glow_intensity": 40,
    "rim_intensity": 48
  }
  ```
  `glass_opacity` accepts integers `18–94`, `blur_px` accepts `0–48`, and `glow_intensity`/`rim_intensity` accept `0–100`. Unknown keys, booleans, or out-of-range values return `INVALID_PAYLOAD`.
- Output: the normalized full 6-field appearance object.

### 2.5 Opt-in profile catalog

A saved 1.1 file loads and saves in place. The example remains a 1.1 template. Explicit migration or creation of a second profile promotes the saved file to 2.0. The catalog holds `schema_version`, `topology_revision`, `active_profile_id`, shared `ui`, `sampling` and `companion_services`, and a nonempty `profiles` array. Each profile has `id`, `profile_name`, `account_label`, `vm`, `network`, `bridge` and `identity`. The identity fields are `vm_id`, `static_mac`, `guest_computer_name`, `guest_username` and `expected_timezone_id`. The profile Bridge section adds `locked_dir` for the installed instance. Relative paths continue to use the configuration directory.

Before promotion Studio publishes a restricted, exact-byte backup named `<source>.v1.1.<utc>.bak`. Cooperative writers share a persistent sibling `<source>.lock` file and check the observed configuration bytes before publishing. A stale general edit receives `CONFIG_CONFLICT`. An unsaved example and the mocks maintain profile edits in memory. For rollback, close Studio, preserve the 2.0 file, and atomically restore the selected backup or export a validated active projection.

All catalog actions use the standard desktop API and `POST /api/v1/actions/<method>`. The list response has `schema_version`, `active_profile_id`, `catalog_revision`, `profiles` with `id`, `profile_name` and `account_label`, and `warnings`. Mutations supply the last observed `catalog_revision`. A mismatched revision returns `PROFILE_CHANGED`. The token changes for structural and binding edits. Theme, plan, clipboard and active selection retain the token.

| Method | Payload and result |
| --- | --- |
| `profile_list` | `{}` returns the catalog. Add `profile_id` to include the selected profile's redacted editable definition in `profile`. |
| `profile_create` | `{ catalog_revision, profile_id, profile }` creates a workspace from a partial profile definition. `{ catalog_revision, migrate: true }` promotes 1.1 in place. On direct creation from 1.1, optional `legacy_profile` enrolls the existing account label, identity and `bridge.locked_dir`. Returns the catalog. |
| `profile_update` | `{ catalog_revision, profile_id, profile, confirm_binding? }` applies a partial profile patch. Editing VM or identity pins requires explicit `confirm_binding: true` and a disconnected RDP session for that workspace. Returns the catalog. |
| `profile_remove` | `{ catalog_revision, profile_id }` removes an inactive catalog entry only. Returns the catalog. |
| `switch_profile` | `{ catalog_revision, profile_id }` selects a verified binding and returns the full revisioned snapshot. Re-selecting the current ID returns its current snapshot. |

IDs are lowercase ASCII letters, digits and hyphens, with alphanumeric ends and a maximum length of 64. Windows device names are reserved. Live Studio validates exact local Hyper-V identity, distinct RDP and SOCKS listeners, exit IPs, credential references and installed Bridge bindings. It accepts IPv4 and IPv6 exit literals and country-only routes. A shared gateway is permitted, with a catalog warning and per-route telemetry attribution.

Switching requires an acknowledged native detach before writing the active ID. A failed detach returns `NATIVE_RDP_FAILED` and keeps the old profile selected with the desktop hidden. A failed write keeps the old profile selected and disconnected. A successful switch starts a new snapshot epoch, clears the previous context, and resumes sampling. Use `vm_connect` explicitly to open the selected desktop. Independently installed Bridge instances keep their own queues and daemon state.

---

### On-demand isolation audit

| Method | Payload | Data |
| --- | --- | --- |
| `studio_run_audit` | `{ profile_id, catalog_revision, audit_id? }` | `{ audit_id?: string, checks: [{ check, status, code, summary }] }` |
| `studio_cancel_audit` | `{ audit_id? }` | `{ cancelled: boolean }` |

Use the desktop API or `POST /api/v1/actions/<method>`. Run only on explicit operator request. A profile can be inactive or have its RDP session disconnected. One audit can run at a time. Cancel concurrently through the separate action. `cancelled: true` acknowledges cancellation, and the pending run returns `AUDIT_CANCELLED`. A second run returns `AUDIT_BUSY` until the preceding worker exits. An unexpected audit failure returns `AUDIT_UNAVAILABLE`. A stale revision or a binding change returns `PROFILE_CHANGED`. Theme, plan and clipboard edits preserve the audit.

Each response contains eleven ordered checks beginning with `rdp_locks`, `profile_uniqueness`, `placeholders`, `guest_locale`, `guest_timezone`, `guest_clock`, `egress_boundary`, `proxied_egress`, `identity_drift`, `gpu_acceleration` and `memory_footprint`. Status is `pass`, `warn`, `fail` or `skip`. Codes are stable and summaries are fixed redacted text. An uncompleted check at the 30-second wall deadline returns `skip` with `DEADLINE`. Demo returns `skip` with `DEMO` for every check. Results are advisory and kept in memory.

| Check | pass | warn | fail | skip |
| --- | --- | --- | --- | --- |
| GPU acceleration | `GPU_DEVICE_READY` | `GPU_NOT_ATTACHED`, `GPU_DEVICE_MISSING`, `GPU_UNVERIFIED` | `GPU_DRIVER_ERROR` | `GUEST_OFF`, `GUEST_CREDENTIAL_MISSING` |
| Memory footprint | `MEMORY_FIXED` | `MEMORY_DYNAMIC`, `MEMORY_DYNAMIC_FRACTIONAL` | `GPU_MEMORY_CONFLICT` | `MEMORY_UNAVAILABLE` |

GPU readiness confirms guest device and driver recognition. Application acceleration needs a separate workload test. Fixed memory uses the startup size. Dynamic memory uses the current allocation, with a separate warning for fractional GiB. A GPU partition with dynamic memory takes precedence over allocation warnings.

The compiled RDP query runs without opening an ActiveX session. Guest evidence requires a running VM and an accessible PSCredential CLIXML in the current Windows context. The locale check compares the configured route country with the guest home region, and omits the region comparison when no country is configured. The boundary check uses the `vm_relay` literal as the approved gateway and resolver, with unverified routes or firewall policy reported as unknown. A configured HTTPS trace uses the selected SOCKS listener once. The trace observes that host route, while the boundary check measures guest evidence separately.

### Optional identity helper

Run [New-IsolatedVmIdentity.ps1](../tools/New-IsolatedVmIdentity.ps1) from elevated Windows PowerShell 5.1, selecting a local VM by exact `-VmName` or `-VmId`. Use `-AdapterName` when multiple adapters exist. The default dry run returns a proposed identity. Pass `-Apply` with the VM Off to assign the chosen static MAC. To retain a reviewed candidate, pass its `-MacAddress` and `-GuestComputerName` from the dry run. Use `-CatalogPath` when Studio uses a custom configuration path.

On a Running VM with the static MAC in place, use `-Apply -RenameGuest -GuestComputerName <reviewed-name> -CredentialFile <clixml-reference>` to stage and read back the guest rename. Add `-RebootGuest` to reboot and verify the active hostname. The JSON marks the hostname as `proposed`, `pending_reboot` or `verified`. Apply the verified pins through profile edit. Hostname collision checks cover catalog pins and the names observable through local inventory and Hyper-V guest data exchange. [Microsoft Hyper-V data exchange](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/integration-services-data-exchange)

## 3. VM & Embedded RDP Endpoints

For schema `2.0` catalogs, every mutating VM, network, companion-service, and bridge action (`vm_connect`, `vm_disconnect`, `vm_power`, `vm_apply_compute_preset`, `vm_apply_memory_preset`, `vm_toggle_clipboard`, `network_verify`, `network_restart_gateway`, `service_action`, `bridge_reset_breaker`, `bridge_reset_session`, `bridge_restart_daemon`, `bridge_update_plan_settings`, `bridge_refresh_quota`) requires `expected_snapshot_epoch` from the active snapshot and returns `PROFILE_CHANGED` when missing or mismatched. Plain `1.1` profiles accept the legacy payload when `expected_snapshot_epoch` is omitted and enforce it when supplied.

### 3.1 `vm_connect()`

`vm.rdp.dynamic_resize` defaults to `true` for native 1:1 sizing. With `false`, `vm.rdp.fixed_resolution` is `1920x1080` or `1600x900` and the control scales the fixed session to fit. Drive, timezone and audio capture policies apply in both modes.
Ensures VM is started + RDP relay port is reachable + queues credential consumption inside `NativeRdpHost` on the WinForms UI thread (credentials NEVER cross to JS).
- Returns: `{ "status": "connecting | connected | disconnected", "message": "..." }`

### 3.2 `vm_disconnect()`
Disconnects the embedded RDP session cleanly while keeping the VM running in the background.

### 3.3 `vm_power(payload)`
- Input: `{ "action": "start | stop | restart" }`
- `stop` performs a graceful guest shutdown with timeout; returns updated VM state.

### 3.4 `vm_apply_memory_preset(payload)`
- Input: `{ "preset_id": "light | balanced | heavy", "allow_restart": true }`
- Applies Hyper-V dynamic memory bounds (requires brief VM stop/start if running; returns error `CONFIRM_RESTART_REQUIRED` if `allow_restart` is false and VM is running).

### 3.4.1 `vm_apply_compute_preset(payload)`

Desktop and `POST /api/v1/actions/vm_apply_compute_preset` accept the same JSON object. A combined request can use the following fields.

```json
{ "cpu_count": 8, "fixed_memory_mb": 12288, "allow_restart": true, "expected_snapshot_epoch": "<current epoch>" }
```

Supply at least one size. Each size must be a JSON integer from the corresponding active `config_summary.cpu_presets` or `fixed_memory_presets_mb` list. Omitted sizes retain their current settings. Booleans, unknown sizes and unrecognized fields return `INVALID_PAYLOAD`. The epoch rule above applies. Success returns the updated VM block in `data` with `ok: true`.

The optional profile arrays default to the lists shown in the snapshot. Both require distinct positive integers and at least one entry. CPU counts range from 1 through 128. Fixed sizes are multiples of 1024 MiB. Preset edits preserve the active binding and snapshot epoch.

`memory_startup_mb` is the configured boot size. Fixed memory reports that size for both minimum and maximum. Off VMs retain configured sizes and report zero assigned memory. The read-only `gpu_partition` reports `detached` (0), `attached` (1), `conflict` (multiple or invalid), `unknown` (query failed) or `unavailable` (feature absent). An unavailable count is null.

Both preset actions accept Off and Running VMs. Other states return `VM_STATE_UNSUPPORTED`. Running requires explicit `allow_restart: true` or returns `CONFIRM_RESTART_REQUIRED`. Capacity checks can return `HOST_RESOURCES_INSUFFICIENT`. A busy Bridge returns `ACTION_BUSY` and a failed desktop detach returns `NATIVE_RDP_FAILED`. Dynamic presets reject attached or conflicting partitions with `GPU_REQUIRES_FIXED_MEMORY` and uncertain evidence with `GPU_STATE_UNKNOWN`. Readback mismatches return `COMPUTE_VERIFY_FAILED`. A failed restore returns `COMPUTE_ROLLBACK_REQUIRED` and leaves the VM off for manual review.

### 3.5 `vm_toggle_clipboard(payload)`
- Input: `{ "enabled": true | false }`
- Updates config + applies guest RDP clipboard policy (while keeping drives, timezone, audio capture locked).

### 3.6 `update_rdp_layout(payload)` (Desktop `pywebview` only; no-op returning mock state in HTTP/Mock mode)
- Input:
```json
{
  "visible": true,
  "hidden": false,
  "x": 244,
  "y": 80,
  "width": 1160,
  "height": 760,
  "viewport_width": 1420,
  "viewport_height": 860,
  "corner_radius": 20,
  "seq": 1,
  "epoch": 1735689600000
}
```
For schema 2.0, also send `expected_snapshot_epoch` from the active snapshot. For a popover, send `hidden: true` and `require_hidden_ack: true` and wait for `hidden_ack: true` before displaying the popover. Restore with a newer layout sequence from the same profile epoch.

The page sequence fields are optional. Use a positive integer `seq` that increases with each layout request on the page. Use a positive integer `epoch` up to `9007199254740991` that stays fixed for the lifetime of the page and increases on reload.

When both fields are present, the desktop backend accepts any valid `seq` from a newer `epoch`, ignores older epochs, and requires a strictly higher `seq` within the current epoch. Requests with `seq` alone must exceed the latest accepted sequence. Requests without `seq` apply in arrival order and leave the sequence and epoch unchanged.

- Output:
```json
{
  "attached": true,
  "connection_state": 1,
  "status_text": "Connected · Auto-fit",
  "resolution": "1160x760"
}
```

### 3.7 `window_fullscreen(payload)`
Switches the desktop host window into or out of borderless monitor fullscreen while preserving normal vs maximized restore state (no-op in HTTP/mock browser mode).
- Input: `{ "fullscreen": true | false, "dark"?: true | false, "animate"?: true | false }` (`dark` is optional and tints the native transition overlay. Set `animate: false` to cancel any transition and apply the window state immediately. For schema 2.0, include `expected_snapshot_epoch` from the active snapshot or the action returns `PROFILE_CHANGED`.)
- Output: `{ "fullscreen": true | false }`

---

## 4. Network & Companion Service Endpoints

### 4.1 `network_verify()`
Uses fresh, route-bound local gateway telemetry when available. Otherwise a configured HTTPS trace uses the selected SOCKS listener. With a configured trace and no SOCKS listener, the network reports `degraded` and `exit_verified: false`. A valid telemetry timestamp is at most 600 seconds old or 300 seconds ahead of the host clock. Shared telemetry identifies each route through `Route.ProbePorts`. TCP probes alone report listener reachability. Periodic tracing defaults to off.

### 4.2 `network_restart_gateway()`
Restarts the configured gateway scheduled task / service, waits for readiness (bounded timeout), and returns updated `network` block.

### 4.3 `service_action(payload)`
- Input: `{ "id": "service-1", "action": "inspect | start | stop" }`
- Executes only the allowlisted command array configured for that `id` in `config.local.json` (`shell=False`). Returns updated `companion_services` entry.

---

## 5. Claude Bridge Endpoints

### 5.1 `bridge_reset_breaker()`
Clears `circuit_breaker.json` cleanly so queued or subsequent MCP calls can resume.

### 5.2 `bridge_reset_session(payload)`
- Input: `{ "slug": "default" }` (or `"*"` to clear all saved session IDs).

### 5.3 `bridge_restart_daemon()`
Restarts the configured `daemon_task_name` (if set) when no MCP call or queued/running bridge job is active (returns `ACTION_BUSY` if the single-flight lock or job queue is busy), and returns updated `bridge` block.

### 5.4 `bridge_update_plan_settings(payload)`
- Input: `{ "plan_label": "Claude Max 5x", "has_five_hour_limit": false, "has_weekly_limit": true, "has_weekly_opus_limit": true }`
- The plan fields update `bridge.plan` in the Studio config. An effort-only request uses `{ "default_effort": "high" }` and leaves the plan settings intact. When `effort_source` is `"bridge"`, `default_effort` cannot be combined with Studio plan fields in a single request (`INVALID_PAYLOAD`).
- `default_effort` accepts `auto`, `low`, `medium`, `high`, `xhigh` and `max`. `effort_source` is `studio` for the local fallback, `bridge` for a validated user-mode instance binding, or `unavailable` for an inaccessible or unsafe binding.
- With `effort_source: "bridge"` include `effort_revision` from the snapshot. The backend validates the revision and atomically updates `policy.default_effort` alone in the bound file. A stale revision returns `CONFIG_CONFLICT`. A read-only or inaccessible file returns `CONFIG_WRITE_FAILED`. Protected daemon configuration requires the installer.
- Successful requests return the updated `bridge` block.

### 5.5 `bridge_refresh_quota()`

In live mode, atomically writes `quota_refresh_request.json` beside the configured bridge status file. The request contains a UTC `requested_at` timestamp. The backend waits up to 2.5 seconds for `quota_refresh_ack.requested_at` in `status.json` to match `requested_at`.

Returns the current `bridge` block as response data, including when the daemon is offline or the wait expires. In mock mode, it returns the current mock bridge block. The quota's `sampled_at` is the newest valid sample time from the active official windows, and `source_kind` is one of `claude_desktop_history`, `claude_code_stream`, `claude_code_statusline`, `claude_local_cache`, `oauth_api`, `mixed`, or `null`. When official quota data is unavailable, `source` is `local_counter` and both fields are `null`.

---

## 6. Workspace Workbench Endpoints (AF_HYPERV + Shadow Worktree)

All Workspace Workbench endpoints are exposed on both `window.pywebview.api.<method>` and `POST /api/v1/actions/<method>` using the standard response envelope.

For schema `2.0` catalogs, every mutating workspace action (`workspace_bind`, `workspace_update`, `workspace_unbind`, `workspace_scan`, `workspace_run`, `workspace_cancel`, `workspace_apply`, `workspace_discard`) requires `expected_snapshot_epoch` from the active snapshot and returns `PROFILE_CHANGED` when missing or mismatched. Plain `1.1` profiles accept requests without `expected_snapshot_epoch` and enforce it whenever supplied.

The seven core `get_snapshot()` sections remain unchanged. Workspace registry state is persisted atomically in `state/workspace_projects.json` in live mode and kept in memory in `--mock` mode.

### 6.1 `workspace_list({})`
Returns current transport mode, native guest agent build/reachability status, bound projects, and any active run:
```json
{
  "transport_mode": "af_hyperv | loopback | mock",
  "agent_built": true,
  "agent_reachable": false,
  "projects": [
    {
      "id": "ws_0123456789ab",
      "name": "my-app",
      "slug": "my-app",
      "host_path": "X:\\Projects\\my-app",
      "isolation_mode": "git_worktree | shadow_copy",
      "shadow_path": "X:\\ac-plugin\\ClaudeVM-Studio\\state\\workspace_shadows\\ws_0123456789ab\\worktree",
      "branch_name": "claudevm-shadow/my-app",
      "strict_ascii": true,
      "ignore_patterns": ["*.log"],
      "last_synced_at": null,
      "last_session_id": null,
      "pending_changes_count": 0
    }
  ],
  "active_run": null
}
```
Set `CLAUDEVM_HVSOCK_LOOPBACK=127.0.0.1:<port>` to route live mode over IPv4 loopback TCP speaking the identical 4-byte big-endian length-prefixed UTF-8 JSON wire protocol used by `AF_HYPERV`.

### 6.2 `workspace_browse_dir({})`
Opens a native Windows folder picker (`FolderBrowserDialog`) on a dedicated STA thread in Windows desktop mode without blocking the WinForms RDP dock. Returns `{ "path": null, "cancelled": true }` in HTTP/mock/non-Windows environments or when cancelled.

### 6.3 `workspace_bind(payload)`
- Input: `{ "host_path": "X:\\Projects\\my-app", "name"?: "My App", "slug"?: "my-app", "strict_ascii"?: true, "ignore_patterns"?: ["*.log"], "expected_snapshot_epoch"?: "..." }`
- Validates `host_path` as an existing local directory without UNC paths, device names, or reparse points (`reject_reparse_chain`), refusing drive roots (`C:\`, `X:\`), OS directories (`C:\Windows`, `C:\ProgramData`, `C:\Program Files`, `C:\Program Files (x86)`), user profile root, and internal state directories (`CONFIG_INVALID`).
- Automatically creates an isolated `git worktree` on branch `claudevm-shadow/<slug>` under `state/workspace_shadows/<id>/worktree` when `host_path` is a Git repository root with a valid `HEAD`, falling back cleanly to `shadow_copy` under `state/workspace_shadows/<id>/copy` for non-Git/empty directories or mock mode. The host primary checkout is never modified directly.
- Returns: `{ "project": WorkspaceProject, "projects": WorkspaceProject[] }`.

### 6.4 `workspace_update(payload)`
- Input: `{ "project_id": "ws_...", "strict_ascii"?: false, "ignore_patterns"?: [...], "name"?: "...", "expected_snapshot_epoch"?: "..." }`
- Updates mutable workspace rules/metadata and returns `{ "project": WorkspaceProject }`.

### 6.5 `workspace_unbind(payload)`
- Input: `{ "project_id": "ws_...", "expected_snapshot_epoch"?: "..." }`
- Refuses with `ACTION_BUSY` while a run is active on that project. Removes the isolated shadow worktree/copy and pending staging cleanly.
- Returns: `{ "removed": true, "projects": WorkspaceProject[] }`.

### 6.6 `workspace_scan(payload)`
- Input: `{ "project_id": "ws_...", "expected_snapshot_epoch"?: "..." }`
- Refreshes the filtered shadow from `host_path` and runs pre-sync airlock checks reusing `bridge/gate.py` rules.
- Always auto-ignores `.git/`, `.env`, `.env.*`, `*.pem`, `*.key`, `*.pfx`, `.vscode/`, `.idea/`, `.ssh/`, `.aws/`, `.claude/`, `.gemini/`, `.mcp.json`, `node_modules/`, `dist/`, `build/`, `target/`, `__pycache__/`, `.venv/`, `venv/`, binaries, reparse points, files `> 2 MiB`, and user `ignore_patterns`.
- Secrets/credentials, Anthropic Usage Policy (`aup_*`) matches, and host/VM/proxy identifiers (`host_vm_id`) ALWAYS report `severity: "block"`. Non-ASCII/CJK violations report `severity: "block"` when `strict_ascii: true` and `severity: "warn"` when `strict_ascii: false`.
- Returns:
```json
{
  "project_id": "ws_0123456789ab",
  "scanned_files": 24,
  "synced_candidates": 18,
  "ignored_files": 6,
  "total_bytes": 48210,
  "passed": true,
  "strict_ascii": true,
  "violations": [
    { "path": "src/app.py", "line": 12, "rule": "non_ascii", "severity": "warn", "message": "..." }
  ],
  "ignored_summary": { ".git": 1, ".env": 1, "node_modules": 1 }
}
```

### 6.7 `workspace_run(payload)`
- Input: `{ "project_id": "ws_...", "prompt": "...", "model"?: "opus | sonnet", "effort"?: "auto | low | medium | high | xhigh | max", "allow_bash"?: false, "resume_mode"?: "auto | new", "max_turns"?: 15, "timeout_sec"?: 0, "expected_snapshot_epoch"?: "..." }`
  - `max_turns`: integer in `1..500` (default `15`).
  - `timeout_sec`: `0` (default, unlimited — no wall-clock guillotine; manual `workspace_cancel` and transport disconnect still terminate immediately) or an explicit integer in `30..86400`.
- Enforces single active run (`ACTION_BUSY`), validates prompt and pre-sync files (including `project.slug`) through the airlock (returns `WORKSPACE_GATE_BLOCKED` on any `severity: "block"` violation without echoing secret values), starts a background worker thread performing incremental SHA-256 sync (`sync_manifest` -> `sync_put` / `sync_delete`) and streaming execution (`run_start` -> `run_event` including `--include-partial-messages` `text_delta` chunks -> `run_done`, fetching any `content_omitted` blobs via ID-matched, SHA-verified `file_get`), and stages returned file diffs under `state/workspace_staging/<run_id>/`.
- Returns: `{ "run": WorkspaceRunState }`.

### 6.8 `workspace_poll(payload)`
- Input: `{ "run_id": "run_...", "after_seq"?: 0 }`
- Returns `{ "run": WorkspaceRunState, "events": WorkspaceStreamEvent[] }` from the thread-safe per-run ring buffer.
  - `WorkspaceRunState`: `{ "run_id", "project_id", "status": "syncing|running|completed|failed|cancelled", "started_at", "finished_at", "model", "effort", "session_id", "synced_count", "error", "pending_diff_count" }`
  - `WorkspaceStreamEvent`: `{ "seq", "ts", "kind": "status|sync|text|text_delta|tool_use|tool_result|stderr|done", "title", "text", "meta"? }` (consecutive `text_delta` chunks stream incremental assistant tokens; a finalized `text` block following deltas carries `meta.from_final: true` so UIs avoid double-rendering)

### 6.9 `workspace_cancel(payload)`
- Input: `{ "run_id": "run_...", "expected_snapshot_epoch"?: "..." }`
- Sends a concurrent `run_cancel` frame over the active socket (or cancels mock run immediately) and returns `{ "run": WorkspaceRunState }`.

### 6.10 `workspace_diff(payload)`
- Input: `{ "project_id": "ws_...", "run_id"?: "run_..." }`
- Computes live conflict status by comparing current host file SHA-256 against `base_sha256` captured pre-run.
- Returns:
```json
{
  "project_id": "ws_0123456789ab",
  "run_id": "run_abcdef012345",
  "files": [
    {
      "path": "src/app.py",
      "op": "added | modified | deleted",
      "conflict": false,
      "conflict_reason": "",
      "stats": { "additions": 4, "deletions": 1 },
      "unified_diff": "--- a/src/app.py\n+++ b/src/app.py\n...",
      "base_sha256": "...",
      "new_sha256": "..."
    }
  ]
}
```

### 6.11 `workspace_apply(payload)`
- Input: `{ "project_id": "ws_...", "run_id"?: "run_...", "paths": ["src/app.py"], "force_conflicts"?: false, "expected_snapshot_epoch"?: "..." }`
- Strictly validates relative path containment (refuses `..`, reparse points, `.git/**`, `.env*`, `.vscode/**`, `.mcp.json`, private keys -> `INVALID_PAYLOAD`). Refuses while a run is active on the project (`ACTION_BUSY`).
- Checks current host SHA-256 against `base_sha256` unless `force_conflicts: true`, performs atomic same-volume replacement (`os.replace`) into `host_path`, and keeps the shadow synchronized.
- Returns: `{ "applied": string[], "skipped": string[], "conflicts": string[], "remaining_count": number }`.

### 6.12 `workspace_discard(payload)`
- Input: `{ "project_id": "ws_...", "run_id"?: "run_...", "paths"?: ["src/app.py"], "expected_snapshot_epoch"?: "..." }`
- Discards selected staged paths (or all remaining staged paths when `paths` is omitted) and cleans up empty staging directories.
- Returns: `{ "discarded": string[], "remaining_count": number }`.
