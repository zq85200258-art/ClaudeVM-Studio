"""TCP health and exit verification through the configured gateway."""

import http.client
import io
import ipaddress
import json
import socket
import struct
from pathlib import Path
from threading import Lock
from time import monotonic, perf_counter, sleep, time
from urllib.parse import urlsplit

from ..common import BackendError, as_dict, is_unsafe_path_str, iso_utc, parse_time, read_telemetry
from ..config_store import canonical_host, canonical_ip, trace_url as valid_trace_url
from .windows import restart_task

STATUS_MAX_AGE_SEC = 600


def tcp_open(host, port, timeout=0.8):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


class TraceCancellation:
    def __init__(self):
        self._lock = Lock()
        self._sockets = set()
        self._cancelled = False

    def __call__(self):
        return self._cancelled

    def register(self, sock):
        with self._lock:
            if self._cancelled:
                sock.close()
                raise OSError("Trace cancelled")
            self._sockets.add(sock)

    def cancel(self):
        with self._lock:
            self._cancelled = True
            for sock in self._sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            self._sockets.clear()


def _arm(sock, deadline, cancelled):
    remaining = deadline - monotonic()
    if cancelled() or remaining <= 0:
        raise TimeoutError("Trace cancelled or expired")
    sock.settimeout(remaining)


def receive_exact(sock, length, deadline, cancelled):
    data = bytearray()
    while len(data) < length:
        _arm(sock, deadline, cancelled)
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise OSError("SOCKS connection closed")
        data.extend(chunk)
    return data


def _register(sock, cancelled):
    register = getattr(cancelled, "register", None)
    if register is not None:
        register(sock)


def socks_connect(proxy, host, port, *, deadline=None, cancelled=lambda: False):
    deadline = monotonic() + 4 if deadline is None else deadline
    address = ipaddress.ip_address(canonical_host(proxy["host"]))
    sock = socket.socket(socket.AF_INET if address.version == 4 else socket.AF_INET6, socket.SOCK_STREAM)
    try:
        _register(sock, cancelled)
        _arm(sock, deadline, cancelled)
        sock.connect((str(address), proxy["port"]))
        _arm(sock, deadline, cancelled)
        sock.sendall(b"\x05\x01\x00")
        if receive_exact(sock, 2, deadline, cancelled) != b"\x05\x00":
            raise OSError("SOCKS negotiation failed")
        try:
            destination = ipaddress.ip_address(host)
            target = bytes([1 if destination.version == 4 else 4]) + destination.packed
        except ValueError:
            name = host.encode("ascii")
            target = bytes([3, len(name)]) + name
        _arm(sock, deadline, cancelled)
        sock.sendall(b"\x05\x01\x00" + target + struct.pack("!H", port))
        version, result, _, kind = receive_exact(sock, 4, deadline, cancelled)
        if version != 5 or result != 0 or kind not in (1, 3, 4):
            raise OSError("SOCKS route unavailable")
        length = receive_exact(sock, 1, deadline, cancelled)[0] if kind == 3 else {1: 4, 4: 16}[kind]
        receive_exact(sock, length + 2, deadline, cancelled)
        return sock
    except BaseException:
        sock.close()
        raise


class _TraceReader(io.RawIOBase):
    def __init__(self, sock, deadline, cancelled):
        self.sock = sock
        self.deadline = deadline
        self.cancelled = cancelled

    def readable(self):
        return True

    def readinto(self, buffer):
        _arm(self.sock, self.deadline, self.cancelled)
        return self.sock.recv_into(buffer)

    def makefile(self, _mode):
        return io.BufferedReader(self)


def fetch_trace(url, proxy, *, cancelled=lambda: False, deadline=None):
    import ssl

    deadline = monotonic() + 4 if deadline is None else deadline
    if proxy is None or not url or not valid_trace_url(url):
        raise ValueError("Exit tracing requires a valid HTTPS URL over SOCKS.")
    parsed = urlsplit(url)
    port = parsed.port or 443
    context = ssl.create_default_context()
    with socks_connect(proxy, parsed.hostname, port, deadline=deadline, cancelled=cancelled) as raw:
        with context.wrap_socket(raw, server_hostname=parsed.hostname, do_handshake_on_connect=False) as tls:
            _register(tls, cancelled)
            _arm(tls, deadline, cancelled)
            tls.do_handshake()
            _arm(tls, deadline, cancelled)
            request = (
                f"GET {parsed.path or '/'} HTTP/1.1\r\nHost: {parsed.netloc}\r\n"
                "Accept: text/plain, application/json\r\nConnection: close\r\n\r\n"
            )
            tls.sendall(request.encode("ascii"))
            with http.client.HTTPResponse(_TraceReader(tls, deadline, cancelled)) as response:
                response.begin()
                if response.status != 200:
                    return {}
                body = response.read(16385)
    if len(body) > 16384 or cancelled() or monotonic() >= deadline:
        return {}
    content = body.decode()
    if content.lstrip().startswith("{"):
        return as_dict(json.loads(content))
    return dict(line.split("=", 1) for line in content.splitlines() if "=" in line)


def network_snapshot(config):
    return {
        "gateway_name": config["gateway_name"],
        "gateway_state": "unknown",
        "expected_exit_ip": config["expected_exit_ip"],
        "expected_country": config["expected_country"].upper(),
        "actual_exit_ip": "",
        "actual_country": "",
        "colo": "",
        "exit_verified": False,
        "latency_ms": 0,
        "last_checked_at": "",
        "ports": [{**port, "open": False} for port in config["probe_ports"]],
    }


class EgressAdapter:
    def __init__(self, config, base):
        self.config = config
        self.base = base

    def probe(self, cancelled=lambda: False):
        return self._sample(cancelled, deep=True)

    def audit_route(self, *, cancelled, deadline):
        """Probe only the selected route, with no direct or telemetry fallback."""
        proxy = next((port for port in self.config["probe_ports"] if port["id"] == "socks"), None)
        url = self.config["trace_url"]
        if not url or proxy is None:
            return "TRACE_NOT_CONFIGURED"
        expected_ip = self.config["expected_exit_ip"]
        expected_country = self.config["expected_country"].upper()
        if not expected_ip and not expected_country:
            return "TRACE_EXPECTATION_MISSING"
        result = network_snapshot(self.config)
        try:
            self._apply_exit_fields(result, fetch_trace(url, proxy, cancelled=cancelled, deadline=deadline))
        except (ImportError, OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
            return "TRACE_UNAVAILABLE"
        if not result["actual_exit_ip"] or (expected_country and not result["actual_country"]):
            return "TRACE_UNAVAILABLE"
        if ((expected_ip and not self._same_ip(result["actual_exit_ip"], expected_ip))
                or (expected_country and result["actual_country"] != expected_country)):
            return "TRACE_MISMATCH"
        return "TRACE_MATCH"

    def sample_local(self):
        return self._sample(lambda: False, deep=False)

    def _sample(self, cancelled, *, deep):
        result = network_snapshot(self.config)
        start = perf_counter()
        trace_url = self.config["trace_url"]
        for port in result["ports"]:
            if cancelled():
                return result
            host = port["host"]
            if trace_url and port["id"] == "socks":
                try:
                    host = "127.0.0.1" if host.lower() == "localhost" else str(ipaddress.ip_address(host))
                except ValueError:
                    continue
            port["open"] = tcp_open(host, port["port"])
        proxy = next((port for port in result["ports"] if port["id"] == "socks"), None)
        if deep and trace_url and proxy is not None and proxy["open"] and not cancelled():
            try:
                self._apply_exit_fields(result, fetch_trace(trace_url, proxy, cancelled=cancelled))
            except (ImportError, OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
                pass
        status_state = ""
        status_fresh = True
        status_time = None
        status_path = self.config["gateway_status_path"]
        trace_missing_proxy = bool(trace_url) and proxy is None
        if (
            not trace_url and status_path
            and not is_unsafe_path_str(status_path) and not cancelled()
        ):
            status = as_dict(read_telemetry(self.base / Path(status_path)))
            if status:
                raw_state = status.get("gateway_state", status.get("state", status.get("State", "")))
                if isinstance(raw_state, str) and raw_state.lower() in ("online", "degraded", "offline"):
                    status_state = raw_state.lower()
                raw_time = status.get("last_checked_at", status.get("updated_at", status.get("Time")))
                status_time = parse_time(raw_time)
                status_fresh = status_time is not None and -300 <= time() - status_time <= STATUS_MAX_AGE_SEC
                if not status_fresh:
                    status_time = None
                    status_state = ""
                elif status_state != "offline":
                    self._apply_exit_fields(result, status)
        expected_ip = result["expected_exit_ip"]
        expected_country = result["expected_country"]
        ip_matches = not expected_ip or self._same_ip(result["actual_exit_ip"], expected_ip)
        country_matches = not expected_country or result["actual_country"] == expected_country
        result["exit_verified"] = bool(
            result["actual_exit_ip"] and status_fresh and (expected_ip or expected_country) and ip_matches and country_matches
        )
        ports = result["ports"]
        opened = sum(port["open"] for port in ports)
        need_exit = bool(trace_url or (self.config["gateway_status_path"] and (expected_ip or expected_country)))
        exit_ok = bool(result["actual_exit_ip"] and status_fresh and ip_matches and country_matches)
        if trace_missing_proxy:
            result["gateway_state"] = "degraded"
        elif status_state == "offline" and opened == 0:
            result["gateway_state"] = "offline"
        elif (ports or need_exit) and opened == len(ports) and (not need_exit or exit_ok) and status_state != "degraded":
            result["gateway_state"] = "online"
        elif opened or result["actual_exit_ip"] or status_state == "degraded":
            result["gateway_state"] = "degraded"
        elif ports or trace_url:
            result["gateway_state"] = "offline"
        elif status_state:
            result["gateway_state"] = status_state
        result["latency_ms"] = round((perf_counter() - start) * 1000)
        if status_time is not None:
            result["last_checked_at"] = iso_utc(status_time)
        elif deep:
            result["last_checked_at"] = iso_utc()
        return result

    @staticmethod
    def _apply_exit_fields(result, data):
        raw_ip = next(
            (data.get(k) for k in ("ip", "actual_exit_ip", "exit_ip", "ExitIP") if data.get(k)),
            "",
        )
        if isinstance(raw_ip, str) and raw_ip:
            try:
                result["actual_exit_ip"] = str(ipaddress.ip_address(raw_ip.strip()))
            except ValueError:
                pass
        country = next(
            (data.get(k) for k in ("loc", "actual_country", "country", "Country") if data.get(k)),
            "",
        )
        colo = next((data.get(k) for k in ("colo", "Colo") if data.get(k)), "")
        if isinstance(country, str) and len(country) == 2 and country.isascii() and country.isalpha():
            result["actual_country"] = country.upper()
        if isinstance(colo, str) and 0 < len(colo) <= 8 and colo.isascii() and colo.isalnum():
            result["colo"] = colo.upper()

    @staticmethod
    def _same_ip(actual, expected):
        try:
            return bool(actual and expected) and canonical_ip(actual) == canonical_ip(expected)
        except ValueError:
            return False

    def restart(self):
        restart_task(self.config["gateway_task_name"])
        ports = self.config["probe_ports"]
        if not ports:
            return
        deadline = monotonic() + 8
        while monotonic() < deadline:
            for port in ports:
                remaining = deadline - monotonic()
                if remaining <= 0 or not tcp_open(port["host"], port["port"], timeout=min(0.4, remaining)):
                    break
            else:
                return
            sleep(max(0, min(0.25, deadline - monotonic())))
        raise BackendError("GATEWAY_TIMEOUT", "The gateway ports did not become ready after restart.")
