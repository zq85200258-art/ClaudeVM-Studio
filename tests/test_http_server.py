import http.client
import os
from contextlib import redirect_stderr, redirect_stdout
from io import BufferedReader, BytesIO, StringIO
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
from unittest.mock import Mock, patch
from uuid import uuid4

from backend import __main__ as launcher
from backend.api import BackendAPI
from backend.common import BackendError
from backend.config_store import V1_1_DEFAULTS, ConfigStore
from backend.http_server import LOOPBACK, MAX_BODY, READ_CHUNK, REQUEST_TIMEOUT, ApiHandler, ApiServer, DeadlineReader
from backend.mock_backend import MockBackend


class MemorySocket:
    def __init__(self, incoming):
        self.incoming = incoming
        self.output = bytearray()

    def makefile(self, _mode, _buffering=None):
        return BytesIO(bytes(self.incoming))

    def sendall(self, data):
        self.output.extend(data)


class HttpTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        api = BackendAPI(MockBackend(ConfigStore(temp / "profile.json", mock=True)))
        self.server = self.enterContext(ApiServer(api, port=0))


    def request(self, verb, path, payload=None, *, body=None, headers=None):
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers = {"Content-Type": "application/json", **(headers or {})}
        fields = {"Host": f"{LOOPBACK}:{self.server.server_port}", **(headers or {})}
        if body is not None:
            fields.setdefault("Content-Length", str(len(body)))
        head = f"{verb} /api/v1/{path} HTTP/1.1\r\n" + "".join(f"{key}: {value}\r\n" for key, value in fields.items())
        transport = MemorySocket(head.encode("ascii") + b"\r\n" + (body or b""))
        ApiHandler(transport, (LOOPBACK, 0), self.server)
        response = http.client.HTTPResponse(MemorySocket(transport.output))
        response.begin()
        raw = response.read()
        return response.status, dict(response.getheaders()), json.loads(raw) if raw else None

    def test_snapshot_config_and_latency(self):
        start = perf_counter()
        code, _, snapshot = self.request("GET", "snapshot")
        self.assertLess(perf_counter() - start, 0.150)
        self.assertEqual(code, 200)
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["data"]["mode"], "mock")
        code, _, config = self.request("GET", "config")
        self.assertEqual(code, 200)
        self.assertEqual(config["data"]["schema_version"], "1.1")

    def test_snapshot_post_uses_cursor_contract_and_request_validation(self):
        _, _, full = self.request("GET", "snapshot")
        data = full["data"]
        self.assertEqual(set(data), {
            "mode", "profile_name", "vm", "network", "bridge", "companion_services", "config_summary",
            "snapshot_epoch", "snapshot_rev", "revisions",
        })
        cursor = {key: data[key] for key in ("snapshot_epoch", "snapshot_rev", "revisions")}
        status, _, empty = self.request("POST", "snapshot", cursor)
        self.assertEqual(status, 200)
        self.assertEqual(empty["data"], {"full": False, **cursor, "changed": {}})

        busy = self.request("POST", "actions/vm_power", {"action": "stop"})[2]
        self.assertEqual(busy["error"]["code"], "ACTION_BUSY")
        self.assertEqual(self.request("POST", "snapshot", cursor)[2]["data"]["changed"], {})
        self.assertTrue(self.request("POST", "actions/vm_power", {"action": "stop", "force": True})[2]["ok"])
        _, _, update = self.request("POST", "snapshot", cursor)
        self.assertEqual(set(update["data"]["changed"]), {"vm", "bridge"})
        self.assertFalse(update["data"]["changed"]["bridge"]["live_job"]["active"])
        self.assertEqual(update["data"]["changed"]["vm"]["uptime_sec"], 0)
        self.assertIsNone(update["data"]["changed"]["vm"]["uptime_started_at"])

        for payload in ({}, {**cursor, "snapshot_epoch": "previous"}):
            status, _, refill = self.request("POST", "snapshot", payload)
            self.assertEqual(status, 200)
            self.assertEqual(set(refill["data"]), {"full", "snapshot"})
            self.assertTrue(refill["data"]["full"])
        self.assertEqual(self.request("POST", "snapshot", [])[2]["error"]["code"], "INVALID_PAYLOAD")
        self.assertEqual(self.request("POST", "snapshot")[0], 415)
        self.assertEqual(self.request("POST", "snapshot", cursor, headers={"Origin": "https://example.invalid"})[0], 403)
        self.assertEqual(self.request("POST", "actions/get_snapshot_delta", cursor)[0], 404)

    def test_profile_actions_share_http_allowlist_and_rotate_epoch(self):
        _, _, old = self.request("GET", "snapshot")
        _, _, migrated = self.request("POST", "actions/profile_create", {"migrate": True, "catalog_revision": 0})
        self.assertTrue(migrated["ok"], migrated)
        code, _, catalog = self.request("POST", "actions/profile_list", {})
        self.assertEqual(code, 200)
        self.assertEqual(catalog["data"]["catalog_revision"], 1)
        _, _, stale = self.request("POST", "actions/update_rdp_layout", {
            "hidden": True, "require_hidden_ack": True, "expected_snapshot_epoch": old["data"]["snapshot_epoch"],
        })
        self.assertEqual(stale["error"]["code"], "PROFILE_CHANGED")
        _, _, current = self.request("GET", "snapshot")
        _, _, hidden = self.request("POST", "actions/update_rdp_layout", {
            "hidden": True, "require_hidden_ack": True, "expected_snapshot_epoch": current["data"]["snapshot_epoch"],
        })
        self.assertTrue(hidden["data"]["hidden_ack"])

    def test_audit_actions_share_http_payload_and_origin_rules(self):
        payload = {"profile_id": "default", "catalog_revision": 0}
        url = "actions/studio_run_audit"
        status, _, response = self.request("POST", url, payload)
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])
        self.assertEqual(len(response["data"]["checks"]), 11)
        self.assertEqual(self.request("POST", url, {**payload, "catalog_revision": -1})[2]["error"]["code"],
                         "INVALID_PAYLOAD")
        self.assertEqual(self.request("POST", url, payload, headers={"Origin": "https://example.invalid"})[0], 403)
        status, _, response = self.request("POST", "actions/studio_cancel_audit", {})
        self.assertEqual(status, 200)
        self.assertEqual(response["data"], {"cancelled": False})

    def test_cors_preflight_echoes_exact_allowlist(self):
        for origin in ("http://localhost:5173", f"http://{LOOPBACK}:5173", "https://example.invalid"):
            with self.subTest(origin=origin):
                code, headers, data = self.request("OPTIONS", "actions/save_config", headers={"Origin": origin})
                self.assertEqual(code, 204)
                self.assertIsNone(data)
                self.assertEqual(headers["Vary"], "Origin")
                self.assertEqual(headers["Access-Control-Allow-Headers"], "Content-Type, Authorization")
                self.assertEqual(headers["Access-Control-Allow-Methods"], "GET, POST, OPTIONS")
                if origin.endswith(":5173"):
                    self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
                else:
                    self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_origin_and_host_enforced_on_mutations(self):
        for headers in ({"Origin": "https://example.invalid"}, {"Host": "example.invalid"}):
            code, _, result = self.request("POST", "actions/vm_power", {"action": "stop"}, headers=headers)
            self.assertEqual(code, 403)
            self.assertEqual(result["error"]["code"], "PERMISSION_DENIED")
        self.assertEqual(self.request("GET", "snapshot")[2]["data"]["vm"]["state"], "Running")

    def test_dry_run_rejection_and_domain_errors_keep_http_200(self):
        code, _, accepted = self.request("POST", "actions/validate_config", {"ui": {"theme": "dark"}})
        self.assertEqual(code, 200)
        self.assertTrue(accepted["data"]["valid"])
        marker = uuid4().hex
        invalid = {"vm": {"rdp": {"password": marker}}}
        code, _, rejected = self.request("POST", "actions/validate_config", invalid)
        self.assertEqual(code, 200)
        self.assertFalse(rejected["data"]["valid"])
        code, _, rejected_save = self.request("POST", "actions/save_config", invalid)
        self.assertEqual(code, 200)
        self.assertEqual(rejected_save["error"]["code"], "CONFIG_INVALID")
        self.assertNotIn(marker, json.dumps([rejected, rejected_save]))
        code, _, confirm = self.request("POST", "actions/vm_apply_memory_preset", {"preset_id": "heavy"})
        self.assertEqual(code, 200)
        self.assertEqual(confirm["error"]["code"], "CONFIRM_RESTART_REQUIRED")

    def test_compute_http_action(self):
        code, _, response = self.request("POST", "actions/vm_apply_compute_preset",
                                         {"cpu_count": 8, "allow_restart": True})
        self.assertEqual(code, 200)
        self.assertEqual(response["data"]["cpu_count"], 8)

    def test_plan_update_via_allowlisted_action(self):
        code, headers, result = self.request("POST", "actions/bridge_update_plan_settings", {
            "plan_label": "Example plan", "has_five_hour_limit": False,
            "has_weekly_limit": True, "has_weekly_opus_limit": True,
        }, headers={"Origin": "http://localhost:5173"})
        self.assertEqual(code, 200)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "http://localhost:5173")
        self.assertFalse(result["data"]["quota"]["five_hour"]["enabled"])
        self.assertTrue(result["data"]["quota"]["weekly"]["opus_enabled"])

    def test_effort_update_via_allowlisted_action(self):
        endpoint = "actions/bridge_update_plan_settings"
        code, _, result = self.request("POST", endpoint, {"default_effort": "xhigh"})
        self.assertEqual(code, 200)
        self.assertEqual(result["data"]["default_effort"], "xhigh")
        self.assertIsNone(result["data"]["effort_revision"])
        code, _, result = self.request("POST", endpoint, {"default_effort": "HIGH"})
        self.assertEqual(code, 200)
        self.assertEqual(result["error"]["code"], "INVALID_PAYLOAD")

    def test_rejects_unknown_actions_paths_and_dev_server_binding(self):
        for verb, path in (("GET", "missing"), ("POST", "actions/__dict__"), ("POST", "actions/get_snapshot")):
            code, _, result = self.request(verb, path, headers={"Content-Type": "application/json"})
            self.assertEqual(code, 404)
            self.assertEqual(result["error"]["code"], "NOT_FOUND")
        with self.assertRaises(BackendError):
            ApiServer(None, "198.51.100.8", 0)

    def test_rejects_malformed_and_oversized_bodies(self):
        marker = uuid4().hex
        for body in (b"{", b'{"value": NaN}', marker.encode("ascii"), b"\xff"):
            code, _, result = self.request("POST", "actions/save_config", body=body, headers={
                "Content-Type": "application/json",
            })
            self.assertEqual(code, 400)
            self.assertEqual(result["error"]["code"], "INVALID_JSON")
            self.assertNotIn(marker, json.dumps(result))
        code, _, result = self.request("POST", "actions/save_config", body=b"", headers={
            "Content-Type": "application/json", "Content-Length": str(MAX_BODY + 1),
        })
        self.assertEqual(code, 413)
        self.assertEqual(result["error"]["code"], "PAYLOAD_TOO_LARGE")

    def test_bearer_token_required_for_get_and_post_and_exempt_for_preflight(self):
        token = "synthetic-dev-token"
        self.server = self.enterContext(ApiServer(self.server.api, port=0, auth_token=token))
        for method, route in (("GET", "snapshot"), ("GET", "config"), ("POST", "snapshot"), ("POST", "actions/vm_disconnect")):
            for supplied in ("", "Bearer wrong-token", f"Basic {token}"):
                status, headers, body = self.request(method, route, headers={
                    "Authorization": supplied, "Content-Type": "application/json",
                })
                self.assertEqual((status, body["error"]["code"]), (401, "UNAUTHORIZED"))
                self.assertEqual(headers["WWW-Authenticate"], "Bearer")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            status, _, body = self.request(method, route, headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            })
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
        status, headers, _ = self.request("OPTIONS", "actions/vm_disconnect", headers={
            "Origin": "http://localhost:5173", "Access-Control-Request-Headers": "authorization",
        })
        self.assertEqual(status, 204)
        self.assertIn("Authorization", headers["Access-Control-Allow-Headers"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_zero_length_action_requires_json_content_type_without_origin(self):
        for headers in ({}, {"Content-Length": "0"}, {"Content-Type": "text/plain", "Content-Length": "0"}):
            status, response_headers, body = self.request("POST", "actions/vm_disconnect", headers=headers)
            self.assertEqual((status, body["error"]["code"]), (415, "INVALID_REQUEST"))
            self.assertEqual(response_headers["X-Content-Type-Options"], "nosniff")
        status, _, result = self.request("POST", "actions/vm_disconnect", body=b"", headers={
            "Content-Type": "application/json",
        })
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])

    def test_capacity_returns_503_without_spawning_a_thread(self):
        request = Mock()
        for _ in range(16):
            self.assertTrue(self.server._slots.acquire(blocking=False))
        with (
            patch.object(self.server, "shutdown_request") as shutdown,
            patch("socketserver.ThreadingMixIn.process_request") as spawn,
        ):
            self.server.process_request(request, (LOOPBACK, 0))
        spawn.assert_not_called()
        shutdown.assert_called_once_with(request)
        response = http.client.HTTPResponse(MemorySocket(request.sendall.call_args.args[0]))
        response.begin()
        self.assertEqual(response.status, 503)
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(json.loads(response.read())["error"]["code"], "SERVER_BUSY")

    def test_read_deadline_shrinks_across_partial_socket_reads(self):
        connection = Mock()

        def receive(buffer):
            self.assertLessEqual(len(buffer), READ_CHUNK)
            buffer[0] = 65
            return 1

        connection.recv_into.side_effect = receive
        clock = (0.0, 2.0, 4.0, 5.0)
        with patch("backend.http_server.monotonic", side_effect=clock), BufferedReader(
            DeadlineReader(connection, 5.0)
        ) as stream:
            for _ in range(3):
                self.assertEqual(stream.read1(READ_CHUNK * 2), b"A")
            with self.assertRaises(TimeoutError):
                stream.read1(READ_CHUNK * 2)
        self.assertEqual([call.args[0] for call in connection.settimeout.call_args_list], [5.0, 3.0, 1.0])

    def test_threaded_socket_transport_dispatches_json_actions(self):
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        client = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            try:
                client.connect()
            except PermissionError:
                self.skipTest("The sandbox blocks loopback socket connections")
            client.request("POST", "/api/v1/actions/vm_power", body=b'{"action":"stop","force":true}', headers={
                "Content-Type": "application/json",
            })
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["data"]["state"], "Off")
        finally:
            client.close()
            self.server.shutdown()
            worker.join(2)

    def test_body_deadline_returns_408_envelope(self):
        with patch("backend.http_server.monotonic", side_effect=(10.0, 12.0, 15.0)):
            status, _, body = self.request(
                "POST", "actions/vm_disconnect", body=b"{}",
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual((status, body["error"]["code"]), (408, "REQUEST_TIMEOUT"))

    def test_post_resets_timeout_when_transport_supports_settimeout(self):
        class TimedMemorySocket(MemorySocket):
            def __init__(self, incoming):
                super().__init__(incoming)
                self.timeouts = []

            def settimeout(self, value):
                self.timeouts.append(value)

        head = (
            f"POST /api/v1/actions/vm_disconnect HTTP/1.1\r\n"
            f"Host: {LOOPBACK}:{self.server.server_port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: 2\r\n\r\n{{}}"
        ).encode("ascii")
        transport = TimedMemorySocket(head)
        ApiHandler(transport, (LOOPBACK, 0), self.server)
        self.assertEqual(transport.timeouts, [REQUEST_TIMEOUT])
        response = http.client.HTTPResponse(MemorySocket(transport.output))
        response.begin()
        self.assertEqual(response.status, 200)


class LauncherHttpTests(unittest.TestCase):
    def test_refuses_implicit_live_http_before_loading_configuration(self):
        error = StringIO()
        with patch.object(launcher, "ConfigStore") as store, redirect_stderr(error), self.assertRaises(SystemExit) as stopped:
            launcher.main(["--dev-http"])
        self.assertNotEqual(stopped.exception.code, 0)
        self.assertIn("--mock", error.getvalue())
        self.assertIn("--allow-live-http", error.getvalue())
        store.assert_not_called()

    def test_live_token_generation_and_precedence(self):
        for args, configured, expected in (
            (["--allow-live-http"], None, "ephemeral"),
            (["--allow-live-http"], "from-env", "from-env"),
            (["--allow-live-http", "--token", "from-cli"], "from-env", "from-cli"),
            (["--mock"], None, None),
        ):
            with (
                self.subTest(args=args, configured=configured),
                patch.object(launcher, "ConfigStore") as store,
                patch.object(launcher.LiveBackend, "__init__", return_value=None),
                patch.object(launcher.LiveBackend, "close"),
                patch.object(launcher, "ApiServer") as server,
                patch.object(launcher.secrets, "token_urlsafe", return_value="ephemeral") as generate,
                patch.dict(os.environ),
                redirect_stdout(StringIO()) as output,
            ):
                store.return_value.current.return_value = (V1_1_DEFAULTS, Path("config.example.json"), True)
                store.return_value.is_catalog = False
                os.environ.pop("CLAUDEVM_HTTP_TOKEN", None)
                if configured is not None:
                    os.environ["CLAUDEVM_HTTP_TOKEN"] = configured
                server.return_value.__enter__.return_value.server_address = (LOOPBACK, 18790)
                self.assertEqual(launcher.main(["--dev-http", *args]), 0)
                self.assertEqual(server.call_args.kwargs["auth_token"], expected)
                if expected == "ephemeral":
                    generate.assert_called_once_with(24)
                    self.assertEqual(output.getvalue().count("Authorization: Bearer ephemeral"), 1)
                else:
                    generate.assert_not_called()
