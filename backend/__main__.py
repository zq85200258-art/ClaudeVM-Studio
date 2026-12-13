"""Launch the desktop UI or the local development API."""

import argparse
import importlib
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

from .api import BackendAPI
from .common import ROOT, BackendError, reject_reparse_chain
from .config_store import ConfigStore
from .http_server import LOOPBACK, ApiServer
from .live_backend import LiveBackend
from .mock_backend import MockBackend
from .rdp_dock import set_process_app_id
from .single_instance import acquire_single_instance
from .tray import StudioTray


def _desktop_module(mock):
    if os.name != "nt" and not mock:
        raise BackendError("PLATFORM_UNSUPPORTED", "Run the live desktop on Windows or use --mock --dev-http.")
    try:
        return importlib.import_module("webview")
    except Exception as exc:
        raise BackendError("DESKTOP_DEPENDENCY_MISSING", "Install the optional packages in backend/requirements.txt.") from exc


def _clear_stale_webview_cache(storage_dir: Path, index: Path) -> bool:
    """Attempt cache cleanup when the frontend build stamp changes."""
    stamp_file = storage_dir / ".frontend-stamp"
    try:
        info = index.stat()
        stamp = f"{info.st_mtime_ns}:{info.st_size}".encode("ascii")
        reject_reparse_chain(stamp_file.absolute())
    except (OSError, ValueError):
        return False

    try:
        if stamp_file.read_bytes() == stamp:
            return False
    except OSError:
        pass

    profile = storage_dir / "EBWebView" / "Default"
    cleaned = True
    for name in ("Cache", "Code Cache"):
        cache = profile / name
        try:
            reject_reparse_chain(cache.absolute())
            if cache.is_dir():
                shutil.rmtree(cache)
        except (OSError, ValueError):
            cleaned = False

    if cleaned:
        try:
            reject_reparse_chain(stamp_file.absolute())
            stamp_file.write_bytes(stamp)
        except (OSError, ValueError):
            pass
    return True


def _no_cache_server_class(webview_module):
    http = getattr(webview_module, "http", None)
    base = getattr(http, "BottleServer", None)
    bottle = getattr(http, "bottle", None)
    if not isinstance(base, type) or bottle is None:
        return None

    class NoCacheServer(base):
        @classmethod
        def start_server(cls, urls, http_port, **server_args):
            local_urls = [url.split("#", 1)[0] for url in urls if http.is_local_url(url)]
            if not local_urls or any(http.is_app(url) for url in urls):
                return super().start_server(urls, http_port, **server_args)

            common_path = os.path.commonpath(local_urls)
            if not os.path.isdir(http.abspath(common_path)):
                common_path = os.path.dirname(common_path)
            root = http.abspath(common_path)
            app = bottle.Bottle()
            server = None

            @app.get("/")
            @app.get("/<file:path>")
            def asset(file="index.html"):
                response = bottle.static_file(file, root=root)
                response.set_header("Cache-Control", "no-cache, no-store, must-revalidate")
                response.set_header("Pragma", "no-cache")
                response.set_header("Expires", "0")
                return response

            @app.post("/js_api/<uid>")
            def js_api(uid):
                if server is None or uid != server.uid:
                    bottle.abort(404)
                bottle.response.headers["Access-Control-Allow-Methods"] = "PUT, GET, POST, DELETE, OPTIONS"
                bottle.response.headers["Access-Control-Allow-Headers"] = "Origin, Accept, Content-Type, X-CSRF-Token"
                body = json.loads(bottle.request.body.read().decode("utf-8"))
                if body["uid"] in server.js_callback:
                    return json.dumps(server.js_callback[body["uid"]](body))
                http.logger.error("JS callback function is not set for window %s", body["uid"])

            # BottleServer accepts a WSGI app and still owns the listener and JS endpoint.
            address, _, server = super().start_server([app], http_port, **server_args)
            server.root_path = root
            server.common_path = common_path
            return address, common_path, server

    return NoCacheServer


def _desktop(webview, api, backend, index, guard=None):
    storage_dir = ROOT / "state" / "webview"
    storage_dir.mkdir(parents=True, exist_ok=True)
    ico_path = ROOT / "assets" / "claudevm-studio.ico"
    icon_arg = str(ico_path) if ico_path.is_file() else None
    tray = None
    try:
        set_process_app_id()
        window = webview.create_window(
            "ClaudeVM Studio",
            f"{index}#studio-desktop",
            js_api=api,
            width=1400,
            height=900,
            min_size=(960, 680),
            background_color="#e6edf8",
        )
        if os.name == "nt":
            dock = getattr(backend, "dock", None)
            events = getattr(window, "events", None)
            if dock is not None and events is not None:
                dock.bind(window, ico_path=ico_path if icon_arg else None)
                events.closing += dock.prepare_cleanup
                events.closed += dock.cleanup
            tray = StudioTray(backend, ico_path=ico_path if icon_arg else None)
            tray.bind(window)
            if guard is not None:
                guard.start_listener(tray.request_restore)
        _clear_stale_webview_cache(storage_dir, index)
        server_cls = _no_cache_server_class(webview)
        server_option = {"server": server_cls} if server_cls is not None else {}
        webview.start(
            gui="edgechromium" if os.name == "nt" else None,
            debug=False,
            private_mode=False,
            storage_path=str(storage_dir),
            icon=icon_arg,
            **server_option,
        )
    except Exception as exc:
        raise BackendError("DESKTOP_START_FAILED", "Check the desktop dependencies and the Windows web runtime.") from exc
    finally:
        if tray is not None:
            tray.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description="ClaudeVM Studio backend")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--dev-http", action="store_true")
    parser.add_argument("--allow-live-http", action="store_true")
    parser.add_argument("--token", help="Bearer token for the development HTTP server")
    parser.add_argument("--host", default=LOOPBACK)
    parser.add_argument("--port", default=18790, type=int)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.dev_http and not (args.mock or args.allow_live_http):
        parser.error("Live HTTP is disabled by default. Use --mock or explicitly pass --allow-live-http.")
    backend = None
    guard = None
    try:
        if not args.dev_http:
            guard = acquire_single_instance(ROOT / "state" / "webview")
            if not guard.is_primary:
                guard.close()
                return 0
            webview = _desktop_module(args.mock)
            index = ROOT / "frontend" / "dist" / "index.html"
            if not index.is_file():
                raise BackendError("FRONTEND_NOT_BUILT", "Build the frontend with npm run build from frontend/ first.")
        store = ConfigStore(args.config, mock=args.mock)
        backend = MockBackend(store) if args.mock else LiveBackend(store, desktop=not args.dev_http)
        api = BackendAPI(backend)
        if args.dev_http:
            token = args.token if args.token is not None else os.environ.get("CLAUDEVM_HTTP_TOKEN")
            ephemeral = not args.mock and token is None
            if ephemeral:
                token = secrets.token_urlsafe(24)
            with ApiServer(api, args.host, args.port, auth_token=token) as server:
                host, port = server.server_address
                print(f"ClaudeVM Studio API at http://{host}:{port}", flush=True)
                if ephemeral:
                    print(f"Live HTTP requires Authorization: Bearer {token}", flush=True)
                elif not args.mock:
                    print("Live HTTP requires the configured Bearer token.", flush=True)
                server.serve_forever()
        else:
            _desktop(webview, api, backend, index, guard=guard)
    except KeyboardInterrupt:
        return 0
    except BackendError as exc:
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 1
    except OSError:
        print("STARTUP_FAILED: Check that the selected local address and port are available.", file=sys.stderr)
        return 1
    finally:
        try:
            if backend is not None and (
                isinstance(backend, LiveBackend)
                if isinstance(LiveBackend, type)
                else callable(getattr(backend, "close", None))
            ):
                backend.close()
        finally:
            if guard is not None:
                guard.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
