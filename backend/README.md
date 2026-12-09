# ClaudeVM Studio backend

Run these commands from the repository root with Python 3.12.

```sh
python -m backend --mock --dev-http --port 18790
python -m unittest discover -s tests -v
```

Open the Vite frontend with `?backend=http` in its URL to select the local HTTP transport. The development server binds to IPv4 loopback and accepts browser requests from the two Vite origins on port 5173. Use `--port 0` to choose a free port and `VITE_BACKEND_URL` to point Vite at that port. Mock changes live in memory for the lifetime of the process.

Live HTTP requires `python -m backend --dev-http --allow-live-http`. Include `Authorization: Bearer <token>` in each GET and POST. The launcher prints a new token for each live session unless you supply one with `--token` or `CLAUDEVM_HTTP_TOKEN`. Mock mode runs without a token by default. Send `Content-Type: application/json` with every action request, including an empty POST.

## Windows desktop

Build the frontend with `npm run build` from `frontend/`, build the native control with `native/Build-NativeRdp.ps1`, and install the optional desktop requirements. Launch the app with a local profile.

```sh
python -m pip install -r backend/requirements.txt
python -m backend --config config.local.json
```

Without `--config`, the backend looks for the repository's `config.local.json` and then `%APPDATA%\ClaudeVM-Studio\config.json`. The example profile is available for preview before a live profile is saved. Live saves atomically replace the active local profile. Relative credential and gateway paths are resolved beside the profile. Bridge state paths must be relative to `bridge.root_dir`. Set `credential_ref` to a PowerShell `PSCredential` XML exported with `Export-Clixml` by the account running the app. The clipboard setting is applied when the embedded RDP session opens. Changing it through the clipboard action reconnects an active session.

## Backend layout

- `api.py` exposes the same envelope and actions through pywebview and `http_server.py`.
- `live_backend.py` refreshes a thread-safe snapshot on a daemon thread. Network verification and service actions perform fresh checks.
- `adapters/` contains the Hyper-V, scheduled task, egress, bridge, and service integrations. A probe port with ID `socks` routes exit verification through that SOCKS5 listener. Companion commands are local executable argument arrays. Edit non-empty command arrays directly in `config.local.json` and restart the backend to load them. The API can keep an existing command unchanged or clear it.
- `rdp_dock.py` marshals native control operations to the WinForms UI thread and loads the protected credential in memory during connection.
- Bridge quota accepts official telemetry from `status.json` via `official_usage` or a `quota` block tagged `official_sync`. Local call counts and cooldown remain separate. Unavailable official percentages are JSON `null`.

See [API contract](../docs/API_CONTRACT.md) for the callable methods and response fields.
