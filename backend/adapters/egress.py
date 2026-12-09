"""TCP health and exit verification through the configured gateway."""

import http.client
import ipaddress
import json
import socket
import struct
from pathlib import Path
from time import monotonic, perf_counter, sleep, time
from urllib.parse import urlsplit

from ..common import BackendError, as_dict, is_unsafe_path_str, iso_utc, parse_time, read_telemetry
from .windows import restart_task

STATUS_MAX_AGE_SEC = 600


def tcp_open(host, port, timeout=0.8):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def receive_exact(sock, length):
    data = bytearray()
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise OSError("SOCKS connection closed")
        data.extend(chunk)
    return data


def socks_connect(proxy, host, port):
    sock = socket.create_connection((proxy["host"], proxy["port"]), timeout=2)
    try:
        sock.sendall(b"\x05\x01\x00")
        if receive_exact(sock, 2) != b"\x05\x00":
            raise OSError("SOCKS negotiation failed")
        try:
            destination = ipaddress.ip_address(host)
            address = bytes([1 if destination.version == 4 else 4]) + destination.packed
        except ValueError:
            name = host.encode("idna")
            address = bytes([3, len(name)]) + name
        sock.sendall(b"\x05\x01\x00" + address + struct.pack("!H", port))
        version, result, _, kind = receive_exact(sock, 4)
        if version != 5 or result != 0 or kind not in (1, 3, 4):
            raise OSError("SOCKS route unavailable")
        length = receive_exact(sock, 1)[0] if kind == 3 else {1: 4, 4: 16}[kind]
        receive_exact(sock, length + 2)
        return sock
    except Exception:
        sock.close()
        raise


def fetch_trace(url, proxy):
    import ssl

    url = urlsplit(url)
    if proxy is None or url.scheme != "https":
        raise ValueError("Exit tracing requires HTTPS over SOCKS.")
    port = url.port or 443
    path = url.path or "/"
    with_connection = http.client.HTTPSConnection(url.hostname, port, timeout=2)
    try:
        with_connection.sock = socks_connect(proxy, url.hostname, port)
        with_connection.sock = ssl.create_default_context().wrap_socket(
            with_connection.sock, server_hostname=url.hostname
        )
        with_connection.request("GET", path, headers={"Accept": "text/plain, application/json"})
        response = with_connection.getresponse()
        if response.status != 200:
            return {}
        body = response.read(16385)
        if len(body) > 16384:
            return {}
        body = body.decode()
        if body.lstrip().startswith("{"):
            return as_dict(json.loads(body))
        return dict(line.split("=", 1) for line in body.splitlines() if "=" in line)
    finally:
        with_connection.close()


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
        result = network_snapshot(self.config)
        start = perf_counter()
        for port in result["ports"]:
            if cancelled():
                return result
            port["open"] = tcp_open(port["host"], port["port"])
        proxy = next((port for port in result["ports"] if port["id"] == "socks"), None)
        trace_url = self.config["trace_url"]
        if trace_url and proxy is not None and proxy["open"] and not cancelled():
            try:
                trace = fetch_trace(trace_url, proxy)
                self._apply_exit_fields(result, trace)
            except (ImportError, OSError, ValueError, TypeError, RecursionError, http.client.HTTPException):
                pass
        status_state = ""
        status_fresh = True
        status_time = None
        status_path = self.config["gateway_status_path"]
        trace_missing_proxy = bool(trace_url) and proxy is None
        if (
            not result["actual_exit_ip"] and not trace_missing_proxy and status_path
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
        result["last_checked_at"] = iso_utc(status_time) if (status_time is not None and not trace_url) else iso_utc()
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
            return ipaddress.ip_address(actual) == ipaddress.ip_address(expected)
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
