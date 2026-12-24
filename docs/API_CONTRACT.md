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
| Configuration and actions | `CONFIG_INVALID`, `CONFIG_WRITE_FAILED`, `NOT_FOUND`, `COMMAND_FAILED`, `VM_OFFLINE`, `GATEWAY_TIMEOUT`, `CONFIRM_RESTART_REQUIRED`, `CONFIRM_BINDING_REQUIRED`, `PROFILE_CHANGED`, `CONFIG_CONFLICT`, `PLATFORM_UNSUPPORTED` |
| Bridge jobs and restart | `ACTION_BUSY`, `NO_ACTIVE_JOB`, `CANCEL_FAILED` |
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
    "gpu_partition": {
      "state": "detached",
      "adapter_count": 0,
      "gpu_name": null,
      "host_vram_mb": null,
      "quota_mode": "none",
      "vram_quota_pct": null,
      "vram_quota_mb": null,
      "shared_pool_note": null,
      "driver_sync": {
        "synced": false,
        "guest_driver_version": null,
        "host_driver_version": null,
        "needs_resync": false,
        "last_stage": null
      },
      "probe": null
    },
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
      { "id": "vm_relay", "label": "VM Isolated Relay", "host": "192.0.2.2", "port": 8080, "open": true },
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
    "active_job_id": "job-20261208-075925-a1b2c3d4",
    "active_job_stage": "running",
    "live_job": {
      "active": true,
      "job_id": "job-20261208-075925-a1b2c3d4",
      "stage": "running",
      "mode": "code",
      "project_slug": "default",
      "model": "opus",
      "resolved_model": "claude-opus-5-6",
      "effort": "high",
      "started_at": "2026-12-08T07:59:25.000Z",
      "updated_at": "2026-12-08T07:59:55.800Z",
      "finished_at": null,
      "elapsed_ms": 30800,
      "session_id": "00000000-0000-4000-8000-000000000001",
      "phase": "writing_file",
      "turns_seen": 2,
      "stream_frames_seen": 148,
      "last_stream_at": "2026-12-08T07:59:55.800Z",
      "thinking_blocks_seen": 2,
      "active_tool": "Write",
      "active_tool_target": "docs/architecture.md",
      "tool_stream_bytes": 4096,
      "partial_chars": 612,
      "api_retry_count": 0,
      "cancel_requested": false,
      "live_preview_kind": "tool_write",
      "live_preview_text": "# Architecture\n\nStudio reads job status from the bridge.",
      "workspace_files": [
        { "path": "docs/architecture.md", "size_bytes": 4096, "updated_at": "2026-12-08T07:59:55.800Z" }
      ],
      "recent_events": [
        { "at_ms": 30600, "kind": "write", "summary": "Writing docs/architecture.md" }
      ],
      "terminal_state": "",
      "error": ""
    },
    "queues": { "queued": 0, "running": 1, "completed": 6 },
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
    "fixed_memory_presets_mb": [8192, 12288, 16384, 24576],
    "gpu_vram_presets_pct": [25, 50, 75, 100],
    "memory_presets_mb": [
      { "id": "light", "label": "Light (4-8 GB)", "min_mb": 4096, "startup_mb": 4096, "max_mb": 8192 },
      { "id": "balanced", "label": "Balanced (4-12 GB)", "min_mb": 4096, "startup_mb": 4096, "max_mb": 12288 },
      { "id": "heavy", "label": "Heavy (8-16 GB)", "min_mb": 8192, "startup_mb": 8192, "max_mb": 16384 }
    ]
  }
}
```

`timezone_redirection_blocked` describes the enforced policy. The client locks `redirect_timezone: false`, and the Windows guest must apply the Group Policy setting `fEnableTimeZoneRedirection=0` to enforce the block inside the VM.

#### GPU and memory telemetry

`vm.gpu_partition` describes the current Hyper-V partition. Clients should distinguish unavailable data (`null`) from a measured zero.

| Fields | Meaning |
| --- | --- |
| `state`, `adapter_count` | `detached` (0), `attached` (1), `conflict` (multiple adapters or inconsistent evidence), `unknown` (query failed) or `unavailable` (feature absent). The count can be `null`. |
| `gpu_name`, `host_vram_mb` | Sanitized display model and physical video memory in MiB, each nullable. |
| `quota_mode`, `vram_quota_pct` | `default_shared` exposes the default 100% ceiling. `capped` reports an explicit limit, including an explicit 100%, with a nullable percentage when the scale is unknown. Other states report `none` and `null`. |
| `vram_quota_mb`, `shared_pool_note` | Rounded `host_vram_mb × vram_quota_pct / 100` when both are known, otherwise `null`. The note explains that the guest shares physical VRAM with the host up to this ceiling. It is `null` without an attached adapter. |
| `driver_sync` | `guest_driver_version` and `host_driver_version` are nullable version strings. `synced` requires matching versions and `last_stage: "drivers"`. `needs_resync` signals two known, different versions. `last_stage` is `none`, `snapshot`, `adapter_added`, `configured`, `drivers`, `removed` or `null`. |
| `probe` | Latest capability report from `vm_probe_gpu` (§3.4.2), or `null` before detection or after invalidation. Refreshing a snapshot does not start a probe. |

`vm.memory_startup_mb` is the configured boot size. Fixed memory reports that size for both minimum and maximum. Off VMs retain configured sizes and report zero assigned memory. For preset capacity checks the host can use `host_ram_free_mb` plus the current `memory_assigned_mb` only when Running.

#### Bridge job telemetry

`bridge.live_job.model` is the requested model. `bridge.live_job.resolved_model` is the actual model identifier reported by the job, for example `claude-opus-5-6` for `opus`. Missing or invalid values become `null`. Older producers may omit the field. Display the requested and resolved values together when different, and show a matching identifier only once. A floating alias alone gives no version information.

Frontend mock validation of `bridge.default_model` accepts `opus`, `sonnet`, short versioned aliases such as `opus-5-6`, and full IDs such as `claude-opus-4-5-20251101`, each with optional `[1m]`. The current Python configuration validator requires the `claude-` prefix for versioned settings.

`active_job_id` and `active_job_stage` preserve nonempty status strings, including legacy identifiers, or return `null`. The `live_job` key is always present. It holds the current or most recent valid job, or `null` when the bridge is disabled or no valid job is available. Its complete field set appears above.

Studio reads `state/live_job.json` beside the configured status file. When this record is absent, invalid or belongs to another job, a valid `status.json` active ID selects the legacy fallback. Studio takes only mode, project slug, model, effort and creation time from `jobs/running/<id>.json`, then applies matching status progress and finally `jobs/running/<id>.progress.json`. Each probe reads job files afresh. Studio excludes job `prompt` fields from telemetry, caches and responses.

- `job_id` follows the ASCII pattern in §5.6. The stage is `preparing`, `running`, `exporting` or `finished`. Mode is `ask`, `code` or empty. Project and model are ASCII identifiers or empty. Effort uses the levels in §5.4 or an empty string. An unavailable session ID is `null`.
- All timestamps use UTC or `null`. Elapsed milliseconds, turn, frame, thinking block and retry counts, tool bytes and partial characters are nonnegative integers.
- Phase is `starting`, `thinking`, `streaming_text`, `writing_file`, `running_tool`, `completed`, `cancelled` or `error`. The tool name is limited to 64 characters and its target to 200, with absolute path roots removed.
- Preview kind is `text`, `tool_write` or `thinking`. Preview text retains the last 4,000 characters with tabs and normalized line breaks. Up to 32 workspace files have safe relative paths, byte sizes and update times. The last 12 events carry millisecond offsets, kinds up to 32 characters and summaries up to 160 characters.
- A stale heartbeat (missing or over 90 seconds old), an explicit stale flag or a stopped, offline or failed daemon forces `active` to `false`, including on cached snapshots. While active, `terminal_state` is empty. Otherwise it is `completed`, `cancelled`, `network_interrupted`, `timeout` or `error`. The error string is empty or a safe diagnostic. An active job reflects a matching cancellation marker immediately in `cancel_requested`.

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

For schema `2.0` catalogs, every mutating VM, network, companion-service, and bridge action (`vm_connect`, `vm_disconnect`, `vm_power`, `vm_apply_compute_preset`, `vm_apply_memory_preset`, `vm_toggle_clipboard`, `network_verify`, `network_restart_gateway`, `service_action`, `bridge_reset_breaker`, `bridge_reset_session`, `bridge_restart_daemon`, `bridge_update_plan_settings`, `bridge_refresh_quota`, `bridge_cancel_job`) requires `expected_snapshot_epoch` from the active snapshot and returns `PROFILE_CHANGED` when missing or mismatched. Plain `1.1` profiles accept the legacy payload when `expected_snapshot_epoch` is omitted and enforce it when supplied.

### 3.1 `vm_connect()`

`vm.rdp.dynamic_resize` defaults to `true` for native 1:1 sizing. With `false`, `vm.rdp.fixed_resolution` is `1920x1080` or `1600x900` and the control scales the fixed session to fit. Drive, timezone and audio capture policies apply in both modes.
Ensures VM is started + RDP relay port is reachable + queues credential consumption inside `NativeRdpHost` on the WinForms UI thread (credentials NEVER cross to JS).
- Returns: `{ "status": "connecting | connected | disconnected", "message": "..." }`

### 3.2 `vm_disconnect()`
Disconnects the embedded RDP session cleanly while keeping the VM running in the background.

### 3.3 `vm_power(payload)`

- Send `{ "action": "stop", "force": false, "expected_snapshot_epoch": "<current-epoch>" }`. Actions are `start`, `stop` and `restart`. The epoch rules in §3 apply even with force enabled. The optional `force` field defaults to `false`. Non-boolean values and `start` with `force: true` return `INVALID_PAYLOAD`.
- With Bridge enabled, ordinary stop and restart check for a live client, queued or running work, unresolved progress and active job or heartbeat evidence. Busy or unverifiable state returns `ACTION_BUSY` before changing the desktop, GPU probe or VM state. Save the draft with 「Claude 桥接」 → 「停止并保稿」 and retry after the job finishes.
- Explicit `force: true` allows interruption of existing jobs. Studio requests cancellation for queued jobs and attempts cancellation for running jobs without waiting for completion. Both modes use graceful guest shutdown. Neither cuts power. Startup and profiles with Bridge disabled skip the job check.
- Studio registers a bounded power guard under the Bridge transition lock, releases the lock before power commands, then clears its own guard in cleanup. MCP publishes under that lock only if the generation is unchanged. Daemons defer claims and automatic starts while the guard is active. The guard expires on owner exit, PID reuse or after at most 300 seconds. Unreadable or malformed guards block admission. Existing power guards also block forced requests.
- The 45-second command timeout includes waiting for startup or shutdown in progress. A paused guest resumes for shutdown. Saved and unknown states reject shutdown. Success returns the updated VM state, `Off` for stop or `Running` for restart.
- Tray exit binds the confirmed snapshot epoch. Only explicit confirmation of the active-job warning enables force. A job arriving after an ordinary prompt leaves Studio and the desktop available for a new confirmation. Studio disconnects the desktop after the power command and exits only on a verified `Off` response. Closing the main window still minimizes it to the tray.

### 3.4 `vm_apply_memory_preset(payload)`
- Input: `{ "preset_id": "light | balanced | heavy", "allow_restart": true }`
- Applies Hyper-V dynamic memory bounds (requires brief VM stop/start if running; returns error `CONFIRM_RESTART_REQUIRED` if `allow_restart` is false and VM is running).

### 3.4.1 `vm_apply_compute_preset(payload)`

Desktop and `POST /api/v1/actions/vm_apply_compute_preset` accept the same JSON object. A combined request can use the following fields.

```json
{ "cpu_count": 8, "fixed_memory_mb": 12288, "gpu_vram_percent": 50, "allow_restart": true, "expected_snapshot_epoch": "<current epoch>" }
```

Supply at least one of `cpu_count`, `fixed_memory_mb` or `gpu_vram_percent`. Each must be a JSON integer from the corresponding active `config_summary.cpu_presets`, `config_summary.fixed_memory_presets_mb` or `config_summary.gpu_vram_presets_pct` list. Omitted settings retain their values. Booleans in numeric fields, unknown tiers and unrecognized fields return `INVALID_PAYLOAD`. The epoch rule above applies. Success returns the updated VM block in `data` with `ok: true`.

The optional profile arrays default to the lists shown in the snapshot. Each requires distinct positive integers and at least one entry. CPU counts range from 1 through 128. Fixed sizes are multiples of 1024 MiB. `vm.gpu_vram_presets_pct` accepts percentages from 1 through 100. Preset edits preserve the active binding and snapshot epoch.

`gpu_vram_percent` requires `vm.gpu_partition.state = "attached"` both before the change and at offline recheck, otherwise the action returns `GPU_NOT_ATTACHED`. The live adapter applies the selected percentage to the maximum and optimal VRAM, decode, compute and encode limits, with zero minimums. CPU, fixed RAM and GPU changes share one restart confirmation and rollback path.

Both preset actions accept Off and Running VMs. Other states return `VM_STATE_UNSUPPORTED`. Running requires explicit `allow_restart: true` or returns `CONFIRM_RESTART_REQUIRED`. Capacity checks can return `HOST_RESOURCES_INSUFFICIENT`. A busy Bridge returns `ACTION_BUSY` and a failed desktop detach returns `NATIVE_RDP_FAILED`. Dynamic presets reject attached or conflicting partitions with `GPU_REQUIRES_FIXED_MEMORY` and uncertain evidence with `GPU_STATE_UNKNOWN`. Readback mismatches return `COMPUTE_VERIFY_FAILED`. A failed restore returns `COMPUTE_ROLLBACK_REQUIRED` and leaves the VM off for manual review.

### 3.4.2 `vm_probe_gpu(payload)`

Desktop and `POST /api/v1/actions/vm_probe_gpu` accept only `{ "expected_snapshot_epoch": "<current epoch>" }`. Schema 1.1 also accepts `{}`. Schema 2.0 requires the current epoch. A stale epoch returns `PROFILE_CHANGED` and unexpected fields return `INVALID_PAYLOAD`. The action returns the following object directly in `data` and publishes it to `vm.gpu_partition.probe`.

```json
{
  "probed_at": "2026-12-08T07:10:00Z",
  "summary_code": "SESSION0_PARTIAL",
  "checks": {
    "pnp": "pass", "dx12": "pass", "cuda": "pass",
    "nvenc": "pass", "vulkan": "warn", "opengl": "skip"
  }
}
```

`probed_at` is a UTC timestamp. Every check is `pass`, `warn`, `fail` or `skip`. Only a Running VM with an attached partition runs guest checks. Other states return `VM_OFF` or `UNATTACHED` with skipped checks in a successful envelope. `READY` means the core device, DX12 and CUDA checks passed. `DRIVER_ERROR` indicates a core failure. `SESSION0_PARTIAL` indicates background graphics limitations with DX12 and CUDA passing. Retest Vulkan and OpenGL in the interactive desktop. `UNPROBED` indicates insufficient evidence.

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
Closes the breaker under the Bridge state lock. The stored `cleared_at_seq` (also `cleared_through_seq`) covers all results published at reset time, including a reserved sequence whose matching result already exists. A reservation alone stays outside the boundary. Older failures cannot reopen the breaker. Later failures still apply. If the publication state cannot be verified, Studio preserves the existing breaker and returns `CONFIG_CONFLICT`. Call budgets and cooldown timestamps are unchanged.

### 5.2 `bridge_reset_session(payload)`
- Input: `{ "slug": "default" }` (or `"*"` to clear all saved session IDs).

A successful reset increments `reset_seq` and records the generation under the project slug or `*` in `reset_generations`. A global reset supersedes all project generations. A missing single project returns `NOT_FOUND`. Studio reads legacy session maps, lists and wrappers and writes a `schema_version: 1` envelope. Unreadable state returns `CONFIG_CONFLICT`.

Each submission captures the greater of the project and global generations, with zero as the legacy default. Only a clean success with a matching generation, valid session ID and newer completion sequence can save a session. This includes fresh and explicit resume requests. A delayed wait after reset still returns the result.

#### MCP terminal results

The host result owns `project_slug`. A different valid slug supplied to `claude_job_wait` is ignored. Missing or invalid ownership skips session storage. An identity mismatch or conflicting completion chain stops settlement with `settlement_conflict`. Results without `completion_seq` remain readable without changing state.

Repeated waits and cancellation of finished jobs leave sessions, cooldown, breaker and budgets unchanged after settlement. Inspecting a successful job alone leaves its session unsaved. Inspecting a restricted failure settles its protection once. VM status and submission preflight also reconcile detached failures. The daemon's sequence orders updates even when timestamps coincide or move backwards. The rate-limit interval starts at `finished_at`.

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

The returned `quota_refresh_state` is `sampled` for a fresh sample, `deferred` for a postponed attempt, `failed` for a failed attempt or `timeout` when acknowledgement does not arrive in time. The last three retain cached quota data. The mock returns `sampled`.

Tray verification and quota refresh run independently per snapshot epoch. The tray limits repeat quota requests to one per five seconds per active profile. Only this local limit or an explicit cooldown code indicates cooldown. The tray maps results and known errors to fixed Chinese notifications, tooltip and menu summaries. Profile changes discard old feedback.

### 5.6 `bridge_cancel_job(payload)`

Send a JSON object containing only optional `job_id` and `expected_snapshot_epoch`. Schema `2.0` catalogs require the current epoch as described in §3. An explicit job ID must match `^job-\d{8}-\d{6}-[0-9a-f]{8}$` in ASCII.

With an omitted or null ID, Studio selects the active job reported by the daemon, then a single running job, then the sole eligible job. An explicit ID can select a running or queued job. When the daemon is stale, stopped, offline or in error, only queued jobs qualify.

In live mode Studio atomically writes `jobs/cancel/<job_id>.json` with the selected ID, a UTC request time and the source shown below.

```json
{ "job_id": "job-20261208-075925-a1b2c3d4", "requested_at": "2026-12-08T08:00:00.000Z", "source": "studio_ui" }
```

Response `data` is the updated `BridgeSnapshot` from §2.1. A matching active job immediately shows `cancel_requested: true`. The daemon reports completion of cancellation later through `terminal_state: "cancelled"`. Mock mode updates the in-memory sample.

| Error | Cause |
| --- | --- |
| `INVALID_PAYLOAD` | Unknown fields, malformed job ID or invalid epoch format |
| `NO_ACTIVE_JOB` | No eligible job, ambiguous selection or unknown target |
| `CONFIG_INVALID` | Disabled or unconfigured bridge, unsafe path or reparse point |
| `CANCEL_FAILED` | The request file could not be written |
