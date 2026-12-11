"""Loopback HTTP transport for the frontend development server."""

import hmac
import ipaddress
import json
import socket
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BufferedReader, RawIOBase
from threading import BoundedSemaphore
from time import monotonic

from .api import ACTIONS, failure
from .common import BackendError


LOOPBACK = "127.0.0.1"
API_BASE = "/api/v1/"
ACTION_BASE = API_BASE + "actions/"
CORS_ORIGINS = frozenset({"http://localhost:5173", f"http://{LOOPBACK}:5173"})
MAX_BODY = 1024 * 1024
REQUEST_TIMEOUT = 5.0
READ_CHUNK = 65536
GET_ROUTES = {API_BASE + "snapshot": "get_snapshot", API_BASE + "config": "get_config"}


def _reject_constant(_name):
    raise ValueError("Non-finite JSON number")


class DeadlineReader(RawIOBase):
    def __init__(self, connection, deadline):
        self.connection = connection
        self.deadline = deadline

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.connection.settimeout(remaining)
        return self.connection.recv_into(memoryview(buffer)[:READ_CHUNK])


class ApiServer(ThreadingHTTPServer):
    def __init__(self, api, host=LOOPBACK, port=18790, auth_token=None):
        if host == "localhost":
            host = LOOPBACK
        try:
            address = ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError as exc:
            raise BackendError("CONFIG_INVALID", "The development server requires an IPv4 loopback address.") from exc
        if not address.is_loopback:
            raise BackendError("CONFIG_INVALID", "The development server requires an IPv4 loopback address.")
        self.api = api
        if auth_token is not None and (
            not isinstance(auth_token, str) or not auth_token.isascii()
            or not auth_token or any(not 33 <= ord(char) <= 126 for char in auth_token)
        ):
            raise BackendError("CONFIG_INVALID", "Use a non-empty ASCII bearer token without spaces.")
        self.auth_token = auth_token.encode("ascii") if auth_token is not None else None
        self._slots = BoundedSemaphore(16)
        super().__init__((str(address), port), ApiHandler)
        actual_port = self.server_address[1]
        self.allowed_hosts = {
            str(address), "localhost", f"{address}:{actual_port}", f"localhost:{actual_port}",
        }

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            body = json.dumps(failure("SERVER_BUSY", "The development server is busy.")).encode("ascii")
            headers = (
                "HTTP/1.0 503 Service Unavailable\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                "X-Content-Type-Options: nosniff\r\nCache-Control: no-store\r\n"
                f"Connection: close\r\nContent-Length: {len(body)}\r\n\r\n"
            )
            try:
                request.setblocking(False)
                request.sendall(headers.encode("ascii") + body)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        pass


class ApiHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self._deadline = monotonic() + REQUEST_TIMEOUT
        if isinstance(self.connection, socket.socket):
            self.rfile.close()
            self.rfile = BufferedReader(DeadlineReader(self.connection, self._deadline))

    def log_message(self, *args):
        pass

    def _origin(self):
        origins = self.headers.get_all("Origin", [])
        return origins[0] if len(origins) == 1 and origins[0] in CORS_ORIGINS else None

    def _respond(self, status, response=None):
        body = b""
        if response is not None:
            try:
                body = json.dumps(response, ensure_ascii=True, allow_nan=False).encode("ascii")
            except (ValueError, TypeError, RecursionError):
                status = 200
                body = json.dumps(failure("INTERNAL_ERROR", "The backend could not encode the response.")).encode("ascii")
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.send_response(status)
        if response is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
        origin = self._origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if status == HTTPStatus.UNAUTHORIZED:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        # The HTTP parser can fail before it has initialized headers.
        if not hasattr(self, "headers"):
            self.headers = self.MessageClass()
        self._respond(code, failure("INVALID_REQUEST", "The HTTP request is invalid."))

    def _trusted(self, *, preflight=False):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.allowed_hosts:
            self._respond(HTTPStatus.FORBIDDEN, failure("PERMISSION_DENIED", "Use a local backend address."))
            return False
        if not preflight and "Origin" in self.headers and self._origin() is None:
            self._respond(HTTPStatus.FORBIDDEN, failure("PERMISSION_DENIED", "This browser origin is not allowed."))
            return False
        if not preflight and self.server.auth_token is not None:
            headers = self.headers.get_all("Authorization", [])
            scheme, _, token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
            if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode("latin-1"), self.server.auth_token):
                self._respond(HTTPStatus.UNAUTHORIZED, failure("UNAUTHORIZED", "A valid bearer token is required."))
                return False
        return True

    def _not_found(self):
        self._respond(HTTPStatus.NOT_FOUND, failure("NOT_FOUND", "The requested API route was not found."))

    def do_OPTIONS(self):
        if self._trusted(preflight=True):
            if self.path.partition("?")[0].startswith(API_BASE):
                self._respond(HTTPStatus.NO_CONTENT)
            else:
                self._not_found()

    def do_GET(self):
        if not self._trusted():
            return
        method = GET_ROUTES.get(self.path.partition("?")[0])
        if method is None:
            self._not_found()
        else:
            self._respond(HTTPStatus.OK, getattr(self.server.api, method)())

    def do_POST(self):
        if not self._trusted():
            return
        path = self.path.partition("?")[0]
        if path == API_BASE + "snapshot":
            method = "get_snapshot_delta"
        elif path.startswith(ACTION_BASE):
            method = path[len(ACTION_BASE):]
        else:
            self._not_found()
            return
        if self.headers.get_content_type() != "application/json" or len(self.headers.get_all("Content-Type", [])) != 1:
            self._respond(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, failure("INVALID_REQUEST", "Use application/json."))
            return
        if path != API_BASE + "snapshot" and method not in ACTIONS:
            self._not_found()
            return
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            self._respond(HTTPStatus.BAD_REQUEST, failure("INVALID_REQUEST", "Invalid request body framing."))
            return
        try:
            if lengths and (not lengths[0].isascii() or not lengths[0].isdecimal()):
                raise ValueError
            length = int(lengths[0]) if lengths else 0
        except ValueError:
            self._respond(HTTPStatus.BAD_REQUEST, failure("INVALID_REQUEST", "Invalid request body length."))
            return
        if length > MAX_BODY:
            self._respond(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, failure("PAYLOAD_TOO_LARGE", "Request exceeds 1 MiB."))
            return
        try:
            body = bytearray()
            while len(body) < length:
                if monotonic() >= self._deadline:
                    raise TimeoutError
                chunk = self.rfile.read1(min(length - len(body), READ_CHUNK))
                if not chunk:
                    raise ValueError
                body.extend(chunk)
            if monotonic() >= self._deadline:
                raise TimeoutError
            payload = json.loads(body.decode("utf-8"), parse_constant=_reject_constant) if body else None
        except TimeoutError:
            self._respond(HTTPStatus.REQUEST_TIMEOUT, failure("REQUEST_TIMEOUT", "The request body arrived too slowly."))
            return
        except (ValueError, RecursionError):
            self._respond(HTTPStatus.BAD_REQUEST, failure("INVALID_JSON", "Request body must be valid JSON."))
            return
        if hasattr(self.connection, "settimeout"):
            self.connection.settimeout(REQUEST_TIMEOUT)
        self._respond(HTTPStatus.OK, getattr(self.server.api, method)(payload))
