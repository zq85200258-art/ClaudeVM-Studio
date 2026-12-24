import json
import os
import socket
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from backend.common import (
    MAX_JSON_BYTES, ROOT, BackendError, atomic_json, is_unsafe_path_str, read_json,
    read_telemetry, reject_reparse_chain,
)
from backend.config_store import SAMPLING_DEFAULTS, ConfigStore, _disk_lock, command, identifier, merge, profile_id, trace_url, valid_default_model, validate_profile


class ConfigStoreTests(unittest.TestCase):
    def test_default_model_aliases_and_exact_matching(self):
        for model in ("opus-5-6", "sonnet-4-6[1m]", "claude-opus-5-6[1m]"):
            self.assertTrue(valid_default_model(model), model)
        for model in ("claude-opus", "haiku", "OPUS", "opus\n"):
            self.assertFalse(valid_default_model(model), model)

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.example = self.root / "config.example.json"
        self.example.write_bytes((ROOT / self.example.name).read_bytes())
        try:
            __import__("ctypes")
        except ImportError:
            # mxc blocks the native extension. Exercise real DACL application on the Windows host.
            self.enterContext(patch("backend.config_store._restrict_backup"))
        self.before = self.example.read_bytes()
        self.local = self.root / "config.local.json"
        self.enterContext(patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")}))

    def test_legacy_config_keeps_schema(self):
        path = self.root / "legacy.json"
        raw = b'{"schema_version":"1.1","vm":{}}'
        path.write_bytes(raw)
        config = ConfigStore(path).current()[0]
        self.assertEqual(config["schema_version"], "1.1")
        self.assertEqual(config["vm"]["cpu_presets"], [4, 8, 12])
        self.assertEqual(config["vm"]["fixed_memory_presets_mb"], [8192, 12288, 16384, 24576])
        self.assertEqual(config["vm"]["gpu_vram_presets_pct"], [25, 50, 75, 100])
        self.assertEqual(path.read_bytes(), raw)

    def test_catalog_projection_adds_compute_defaults(self):
        from backend.config_store import _promote

        config = json.loads(self.before)
        for key in ("cpu_presets", "fixed_memory_presets_mb", "gpu_vram_presets_pct"):
            del config["vm"][key]
        path = self.root / "catalog.json"
        raw = json.dumps(_promote(config)).encode()
        path.write_bytes(raw)
        store = ConfigStore(path)
        self.assertTrue(store.is_catalog)
        projected = store.current()[0]
        self.assertEqual(projected["schema_version"], "1.1")
        self.assertEqual(projected["vm"], json.loads(self.before)["vm"])
        self.assertEqual(path.read_bytes(), raw)

    def test_reject_boolean_cpu_and_memory(self):
        config = json.loads(self.before)
        for key, invalid in (("cpu_presets", [129]), ("fixed_memory_presets_mb", [1025])):
            for bad in ([], [True], [False], [0], [-1024], [1.5], ["4"], [4, 4], [1024, 1024], None, invalid):
                with self.subTest(key=key, value=bad):
                    self.assertTrue(validate_profile(merge(config, {"vm": {key: bad}})))

    def test_config_discovery_and_local_override(self):
        store = ConfigStore(root=self.root)
        self.assertEqual(store.current()[1:], (self.example.resolve(), True))
        appdata = self.root / "appdata" / "ClaudeVM-Studio" / "config.json"
        atomic_json(appdata, {"profile_name": "User profile"})
        store = ConfigStore(root=self.root)
        self.assertEqual(store.current()[0]["profile_name"], "User profile")
        atomic_json(self.local, {"profile_name": "Local profile"})
        self.assertEqual(ConfigStore(root=self.root).current()[1:], (self.local.resolve(), False))

    def test_atomic_deep_merge_protects_example_and_appearance(self):
        store = ConfigStore(self.example, root=self.root)
        initial = store.current()[0]
        expected_network = {"expected_exit_ip": "198.51.100.7", "expected_country": "GB"}
        updated = store.save({
            "vm": {"rdp": {"redirect_clipboard": False}},
            "ui": {"color_style": "warm", "glass_opacity": 94, "blur_px": 0, "glow_intensity": 0, "rim_intensity": 100},
            "network": expected_network,
        })
        self.assertEqual(updated["network"], {**initial["network"], **expected_network})
        self.assertEqual(updated["vm"]["rdp"], {**initial["vm"]["rdp"], "redirect_clipboard": False})
        self.assertEqual(read_json(self.local), updated)
        self.assertEqual(self.example.read_bytes(), self.before)
        self.assertEqual(list(self.root.glob("*.tmp")), [])
        self.assertEqual(ConfigStore(root=self.root).current()[0], updated)

    def test_migration_backs_up_exact_bytes_across_failed_publish_and_reupgrade(self):
        raw = b'\xef\xbb\xbf{\r\n "profile_name": "Legacy", "network": {"gateway_status_path": "gateway.json"}\r\n}\r\n'
        self.local.write_bytes(raw)
        store = ConfigStore(root=self.root)
        self.assertFalse(store.is_catalog)
        self.assertEqual(self.local.read_bytes(), raw)
        lock = self.local.with_name(self.local.name + ".lock")
        with patch("backend.config_store.atomic_json", side_effect=OSError("interrupted before replace")):
            with self.assertRaises(BackendError) as failed:
                store.catalog_edit("migrate", 0)
        self.assertEqual(failed.exception.code, "CONFIG_WRITE_FAILED")
        self.assertEqual(self.local.read_bytes(), raw)
        self.assertTrue(lock.exists())
        self.assertFalse(store.is_catalog)
        backups = set(self.root.glob(self.local.name + ".v1.1.*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertTrue(store.catalog_edit("migrate", 0))
        restored = ConfigStore(root=self.root)
        self.assertTrue(restored.is_catalog)
        self.assertEqual(restored.current()[0]["network"]["gateway_status_path"], "gateway.json")
        self.assertEqual([p["id"] for p in restored.current()[0]["vm"]["memory_presets_mb"]],
                         ["light", "balanced", "heavy"])
        self.local.write_bytes(raw)
        self.assertTrue(ConfigStore(root=self.root).catalog_edit("migrate", 0))
        new_backups = set(self.root.glob(self.local.name + ".v1.1.*.bak"))
        self.assertTrue(backups < new_backups)
        self.assertEqual(len(new_backups), 3)
        self.assertTrue(all(path.read_bytes() == raw for path in new_backups))
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_two_writers_cas_and_cosmetic_reload_for_structural_action(self):
        first = ConfigStore(root=self.root)
        stale = ConfigStore(root=self.root)
        first.save({"profile_name": "First writer"})
        with self.assertRaises(BackendError) as conflict:
            stale.save({"profile_name": "Second writer"})
        self.assertEqual(conflict.exception.code, "CONFIG_CONFLICT")
        first.catalog_edit("migrate", 0)
        second = ConfigStore(root=self.root)
        first.save({"ui": {"theme": "dark"}})
        second.catalog_edit("create", 1, key="other", patch={
            "vm": {"vm_name": "Other VM", "rdp": {"port": 13390}},
            "network": {"probe_ports": []},
        })
        self.assertEqual(second.current()[0]["ui"]["theme"], "dark")
        self.assertEqual(second.profile_list()["catalog_revision"], 2)
        with self.assertRaises(BackendError) as conflict:
            first.catalog_edit("create", 1, key="third", patch={})
        self.assertEqual(conflict.exception.code, "PROFILE_CHANGED")

    def test_sibling_lock_bounds_a_competing_writer_and_remains_in_place(self):
        store = ConfigStore(root=self.root)
        held, release = Event(), Event()

        def owner():
            with _disk_lock(self.local):
                held.set()
                release.wait(2)

        worker = Thread(target=owner)
        worker.start()
        try:
            self.assertTrue(held.wait(1))
            with patch("backend.config_store.monotonic", side_effect=(0, 2)):
                with self.assertRaises(BackendError) as conflict:
                    store.save({"profile_name": "Contender"})
            self.assertEqual(conflict.exception.code, "CONFIG_CONFLICT")
            self.assertFalse(self.local.exists())
        finally:
            release.set()
            worker.join(2)
        lock = self.local.with_name(self.local.name + ".lock")
        before = lock.stat()
        self.assertEqual(store.save({"profile_name": "Later"})["profile_name"], "Later")
        self.assertEqual(lock.stat().st_ino, before.st_ino)

    def test_catalog_collision_rules_and_allowed_sharing(self):
        store = ConfigStore(root=self.root, mock=True)
        store.save({
            "network": {"expected_exit_ip": "203.0.113.10", "gateway_task_name": "FixtureGateway"},
            "vm": {"credential_ref": "first.xml"},
        })
        store.catalog_edit("migrate", 0)
        distinct = {
            "account_label": "Second",
            "vm": {"vm_name": "Other VM", "credential_ref": "second.xml", "rdp": {"port": 13390}},
            "network": {"expected_exit_ip": "203.0.113.20", "gateway_task_name": "\\fixturegateway",
                        "probe_ports": [{"id": "socks", "label": "SOCKS", "host": "localhost", "port": 1081}]},
        }
        for override in (
            {"vm": {"rdp": {"port": 13389}}},
            {"vm": {"vm_name": "EXAMPLE VM"}},
            {"vm": {"credential_ref": "FIRST.xml"}},
            {"network": {"expected_exit_ip": "::ffff:203.0.113.10"}},
            {"network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "::", "port": 1080}]}},
        ):
            with self.subTest(override=override), self.assertRaises(BackendError):
                store.catalog_edit("create", 1, key="other", patch=merge(distinct, override))
        store.catalog_edit("create", 1, key="other", patch=distinct)
        self.assertEqual(len(store.profile_list()["warnings"]), 2)
        store.catalog_edit("update", 2, key="other", patch={"bridge": {"plan": {"label": "Custom"}}})
        self.assertEqual(store.profile_list()["catalog_revision"], 2)
        store.catalog_edit("switch", 2, key="other")
        self.assertEqual(store.profile_list()["catalog_revision"], 2)

    def test_sampling_merges_legacy_and_partial_profiles_and_round_trips(self):
        defaults = read_json(self.example)
        defaults.pop("sampling")
        atomic_json(self.example, defaults)
        atomic_json(self.local, {"profile_name": "Legacy profile"})
        store = ConfigStore(root=self.root)
        self.assertEqual(store.current()[0]["sampling"], SAMPLING_DEFAULTS)
        self.assertEqual(read_json(self.local), {"profile_name": "Legacy profile"})

        atomic_json(self.local, {"sampling": {"fast_hidden_sec": 30}})
        store = ConfigStore(root=self.root)
        self.assertEqual(store.current()[0]["sampling"], {**SAMPLING_DEFAULTS, "fast_hidden_sec": 30})
        updated = store.save({"sampling": {"deep_interval_sec": 300}})
        self.assertEqual(updated["sampling"], {**SAMPLING_DEFAULTS, "fast_hidden_sec": 30, "deep_interval_sec": 300})
        self.assertEqual(store.current()[0], updated)
        self.assertEqual(read_json(self.local), updated)
        self.assertEqual(ConfigStore(root=self.root).current()[0], updated)
        for invalid in (True, -1, 1, 299, 3601):
            with self.subTest(invalid=invalid):
                self.assertFalse(store.validate({"sampling": {"deep_interval_sec": invalid}})["valid"])

    def test_audit_binding_uses_validated_catalog_and_ignores_cosmetic_edits(self):
        from backend.isolation_audit import AuditBinding

        atomic_json(self.local, {"vm": {"vm_name": "Fixture VM"}, "bridge": {"enabled": False}})
        store = ConfigStore(root=self.root)
        legacy = AuditBinding.from_store(store)
        store.save({"ui": {"theme": "dark"}, "vm": {"rdp": {"redirect_clipboard": False}}})
        self.assertTrue(legacy.same_topology(AuditBinding.from_store(store)))
        store.catalog_edit("migrate", 0)
        enrolled = AuditBinding.from_store(store)
        self.assertFalse(legacy.same_topology(enrolled))
        store.save({"bridge": {"plan": {"label": "Fixture plan"}}})
        self.assertTrue(enrolled.same_topology(AuditBinding.from_store(store)))
        store.save({"network": {"expected_exit_ip": "203.0.113.42"}})
        current = AuditBinding.from_store(store)
        self.assertFalse(enrolled.same_topology(current))
        with self.assertRaisesRegex(BackendError, "profile binding changed"):
            current.select("default", enrolled.revision)

    def test_profile_id_is_ascii_bounded_and_rejects_reserved_names(self):
        for value in ("a", "0", "profile-2", "x" * 64):
            with self.subTest(value=value):
                self.assertTrue(profile_id(value))
        for value in (None, "", "x" * 65, "-a", "a-", "A", "a_b", "a.b", "é", "a\n", "aux", "com0", "lpt0"):
            with self.subTest(value=value):
                self.assertFalse(profile_id(value))
        self.assertTrue(identifier("Legacy.ID_2"))

    def test_trace_url_validates_the_raw_host_port_and_path(self):
        for value in ("", "https://trace.example.invalid", "HTTPS://Trace.Example.Invalid:443/v1/a._~-"):
            with self.subTest(value=value):
                self.assertTrue(trace_url(value))
        for value in (
            " https://trace.example.invalid", "https://trace.example.invalid\n",
            "https://tra\tce.example.invalid", "https://trace.example.invalid/\u007f",
            "https://tracé.example.invalid", "https://-trace.example.invalid",
            "https://trace..example.invalid", "https://trace.example.invalid:",
            "https://trace.example.invalid:0", "https://trace.example.invalid:65536",
            "https://operator@trace.example.invalid", "https://trace.example.invalid/?",
            "https://trace.example.invalid/#", "https://trace.example.invalid/a%2fb",
            "https://trace.example.invalid/$(fixture)", "https://trace.example.invalid/a;b",
            "https://192.168.0.1", "https://0300.0250.0.1", "https://0xc0a80001",
            "https://3232235521", "https://[::ffff:192.168.0.1]",
        ):
            with self.subTest(value=value):
                self.assertFalse(trace_url(value))

    def test_path_rejects_drive_relative_streams_and_device_aliases(self):
        for value in (r"C:rel", r"C:", "CONIN$", "CONOUT$.txt", "COM0. log", "dir/LPT0 .xml",
                      r"C:\fixtures\status.json:stream", "status.json::$DATA"):
            with self.subTest(value=value):
                self.assertTrue(is_unsafe_path_str(value))
        for value in (r"C:\fixtures\status.json", "state/COM10.json", "state/report.json"):
            self.assertFalse(is_unsafe_path_str(value))

    def test_reparse_chain_fails_closed_or_checks_deeper_read_only_components(self):
        parent = self.root / "denied"
        leaf = parent / "junction"
        checked = []
        original_lstat = Path.lstat

        def lstat(candidate):
            checked.append(candidate)
            if candidate == parent:
                raise PermissionError
            if candidate == leaf:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return original_lstat(candidate)

        with patch("backend.common.is_reparse", return_value=False), patch.object(Path, "lstat", lstat):
            with self.assertRaises(PermissionError):
                reject_reparse_chain(leaf, stop_at=parent)
            self.assertEqual(checked, [parent])
            checked.clear()
            with self.assertRaisesRegex(ValueError, "Reparse"):
                reject_reparse_chain(leaf, stop_at=parent, allow_unreadable=True)
            self.assertEqual(checked, [parent, leaf])

    def test_forbidden_plaintext_keys_are_recursive_and_redacted(self):
        store = ConfigStore(root=self.root)
        for key in (
            "password", "passwd", "secret", "token", "access_token", "refresh_token",
            "api_key", "apikey", "private_key", "clear_text_password", "AccessToken",
            "Login Pass-Phrase", "oauth-bearer", "session_cookie", "service_authorization",
        ):
            with self.subTest(key=key):
                marker = uuid4().hex
                update = {"companion_services": [{"unexpected": [{key: marker}]}]}
                validation = store.validate(update)
                self.assertFalse(validation["valid"])
                self.assertNotIn(marker, json.dumps(validation))
                with self.assertRaises(BackendError) as raised:
                    store.save(update)
                self.assertEqual(raised.exception.code, "CONFIG_INVALID")
                self.assertNotIn(marker, str(raised.exception))
        self.assertFalse(self.local.exists())

    def test_existing_config_redacts_legacy_plaintext_fields(self):
        marker = uuid4().hex
        atomic_json(self.local, {"vm": {"password": marker, "credential_ref": "workspace.credential.xml"}})
        store = ConfigStore(root=self.root)
        config = store.current()[0]
        self.assertEqual(config["vm"]["credential_ref"], "workspace.credential.xml")
        self.assertNotIn("password", config["vm"])
        self.assertNotIn(marker, json.dumps(config))
        self.assertFalse(store.validate({"vm": {"password": marker}})["valid"])

    def test_failed_replace_preserves_disk_and_memory(self):
        store = ConfigStore(root=self.root)
        initial = store.save({"profile_name": "Initial profile"})
        with patch("backend.common.os.replace", side_effect=OSError):
            with self.assertRaises(BackendError) as raised:
                store.save({"profile_name": "Updated profile"})
        self.assertEqual(raised.exception.code, "CONFIG_WRITE_FAILED")
        self.assertEqual(store.current()[0], initial)
        self.assertEqual(read_json(self.local), initial)
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_thinking_effort_binding_and_rdp_sizing_validation(self):
        store = ConfigStore(root=self.root, mock=True)
        config, _, _ = store.current()
        self.assertTrue(config["vm"]["rdp"]["dynamic_resize"])
        self.assertEqual(config["bridge"]["default_effort"], "auto")
        for preset in ("1920x1080", "1600x900"):
            self.assertTrue(store.validate({"vm": {"rdp": {"dynamic_resize": False, "fixed_resolution": preset}}})["valid"])
        for patch in (
            {"vm": {"rdp": {"dynamic_resize": False, "fixed_resolution": ""}}},
            {"vm": {"rdp": {"dynamic_resize": False, "fixed_resolution": "320x240"}}},
            {"vm": {"rdp": {"dynamic_resize": False, "redirect_audio_capture": True}}},
            {"bridge": {"default_effort": "HIGH"}},
            {"bridge": {"config_path": "../config.local.json"}},
        ):
            self.assertFalse(store.validate(patch)["valid"], patch)
        self.assertTrue(store.validate({"bridge": {"config_path": "bridge/bridge.config.local.json"}})["valid"])

    def test_invalid_shapes_dpi_and_locked_redirects(self):
        store = ConfigStore(root=self.root)
        for value in (
            {"schema_version": "bad"}, {"network": {"expected_exit_ip": "bad"}},
            {"vm": {"rdp": {"redirect_drives": True}}}, {"vm": {"rdp": {"dpi_scale_percent": 90}}},
            {"ui": {"glass_opacity": 95}}, {"ui": {"poll_interval_ms": True}},
            {"companion_services": {}},
        ):
            with self.subTest(value=value):
                self.assertFalse(store.validate(value)["valid"])
        self.assertTrue(store.validate({"vm": {"credential_ref": "workspace.credential.xml"}})["valid"])

    def test_malformed_runtime_config_raises_safe_error(self):
        marker = uuid4().hex
        self.local.write_text(marker, encoding="utf-8")
        with self.assertRaises(BackendError) as raised:
            ConfigStore(root=self.root)
        self.assertEqual(raised.exception.code, "CONFIG_INVALID")
        self.assertNotIn(marker, str(raised.exception))

    def test_only_manual_configuration_can_add_or_change_service_commands(self):
        store = ConfigStore(root=self.root)
        service = store.current()[0]["companion_services"][0]
        executable = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        argv = [executable, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", r"D:\fixtures\probe.ps1"]
        for field in ("inspect_command", "start_command", "stop_command"):
            with self.subTest(field=field):
                update = {"companion_services": [{**service, field: argv}]}
                self.assertFalse(store.validate(update)["valid"])
                with self.assertRaisesRegex(BackendError, r"must be edited manually in config\.local\.json"):
                    store.save(update)
        atomic_json(self.local, {"companion_services": [{**service, "start_command": argv}]})
        store = ConfigStore(root=self.root)
        profile = store.current()[0]
        self.assertEqual(profile["companion_services"][0]["start_command"], argv)
        self.assertEqual(store.save(profile), profile)
        service = profile["companion_services"][0]
        updated = {"companion_services": [{
            **service, "enabled": True, "name": "Service", "description": "Local fixture",
            "probe_host": "172.16.0.1", "probe_port": 8080,
        }]}
        self.assertTrue(store.validate(updated)["valid"])
        self.assertEqual(store.save(updated)["companion_services"][0]["start_command"], argv)
        for new in ({**service, "id": "new-service"}, {**service, "start_command": ["helper.exe"]}):
            self.assertFalse(store.validate({"companion_services": [new]})["valid"])
        self.assertEqual(store.save({"companion_services": [{**service, "start_command": []}]})
                         ["companion_services"][0]["start_command"], [])

    def test_command_rejects_unsafe_executables_and_secret_arguments(self):
        for argv in (
            [r"\\example.invalid\share\helper.exe"], ["//example.invalid/share/helper.exe"],
            [r"\\.\NUL"], [r"\\?\C:\fixtures\helper.exe"], ["helper.exe\0"],
            *([f"helper{suffix}.  "] for suffix in (".BAT", ".cmd", ".COM", ".vbs")),
            ["helper.exe", "https://fixture:placeholder@example.invalid"],
            *(["helper.exe", f"--service-{flag}=placeholder"] for flag in ("password", "token", "secret", "key")),
            *(["helper.exe", flag, "placeholder"] for flag in ("-p", "-k", "-t", "-EncodedCommand", "-enc", "-e")),
            ["helper.exe", "-pplaceholder"], ["helper.exe", "-kplaceholder"], ["helper.exe", "-tplaceholder"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(command(argv))
        self.assertTrue(command(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", "fixture.ps1"]))

    def test_path_and_network_policy_preserves_local_overrides(self):
        store = ConfigStore(root=self.root)
        outside = Path(self.enterContext(TemporaryDirectory(dir=self.root.parent))).absolute()
        valid = {
            "vm": {
                "computer_name": socket.gethostname().upper(), "credential_ref": str(outside / "credential.XML"),
                "rdp": {"host": "172.16.0.1"},
            },
            "bridge": {"root_dir": str(outside), "sessions_file": "state/sessions.json"},
            "network": {"gateway_status_path": str(outside / "gateway.json"), "trace_url": "https://example.invalid/trace"},
            "ui": {"poll_interval_ms": 1000},
        }
        self.assertTrue(store.validate(valid)["valid"])
        self.assertEqual(store.save(valid)["bridge"]["root_dir"], str(outside))
        for update in (
            {"vm": {"credential_ref": "credential.json"}}, {"vm": {"computer_name": "remote.invalid"}},
            {"vm": {"rdp": {"allowed_drive_letter": "D"}}}, {"ui": {"poll_interval_ms": 999}},
            *({"vm": {"rdp": {"host": host}}} for host in ("198.51.100.9", "169.254.0.1", "remote.invalid")),
            *({"network": {"trace_url": url}} for url in (
                "http://example.invalid", "https://localhost.", "https://gateway.local",
                "https://127.0.0.1/", "https://172.16.0.1/", "https://169.254.0.1/", "https://0.0.0.0/",
                "https://224.0.0.1/", "https://[::1]/", "https://[::ffff:127.0.0.1]/", "https://2130706433/",
            )),
            *({section: {field: value}}
              for section, field in (("vm", "credential_ref"), ("network", "gateway_status_path"),
                                     ("bridge", "root_dir"), ("bridge", "sessions_file"))
              for value in (r"\\example.invalid\share\status.xml", "//example.invalid/share/status.xml",
                            r"\\.\NUL", r"\\?\C:\fixtures\state.xml", "state/LpT1 .xml", "state/a\0.xml")),
            {"bridge": {"status_file": str(outside / "state.json")}},
            {"bridge": {"call_history_file": "../state.json"}},
        ):
            with self.subTest(update=update):
                self.assertFalse(store.validate(update)["valid"])
        for host in ("localhost", "127.0.0.2", "::1", "172.16.0.1"):
            self.assertTrue(store.validate({"vm": {"rdp": {"host": host}}})["valid"])

    def test_profile_validation_allows_unreadable_gateway_status(self):
        path = self.root / "status.json"
        path.write_text("{}", encoding="utf-8")
        profile = read_json(self.example)
        profile["network"]["gateway_status_path"] = str(path)
        original_lstat = Path.lstat

        def deny_leaf(candidate):
            if candidate == path:
                raise PermissionError("Access denied")
            return original_lstat(candidate)

        with patch.object(Path, "lstat", deny_leaf):
            self.assertEqual(validate_profile(profile, self.root), [])
            with self.assertRaises(PermissionError):
                read_json(path)

    def test_config_rejects_existing_reparse_ancestors(self):
        store = ConfigStore(root=self.root)
        junction = self.root / "junction"
        with patch.object(Path, "is_junction", autospec=True, side_effect=lambda path: path == junction):
            for update in (
                {"vm": {"credential_ref": "junction/credential.xml"}},
                {"network": {"gateway_status_path": str(junction / "status.json")}},
                {"bridge": {"root_dir": "junction"}},
                {"bridge": {"root_dir": ".", "status_file": "junction/status.json"}},
            ):
                with self.subTest(update=update):
                    self.assertFalse(store.validate(update)["valid"])
            with self.assertRaises(BackendError):
                ConfigStore(junction / "profile.json", root=self.root)

    def test_bounded_regular_json_reads_and_atomic_destination_recheck(self):
        path = self.root / "state.json"
        with path.open("wb") as stream:
            stream.truncate(MAX_JSON_BYTES + 1)
        with patch("backend.common.os.open") as opened:
            self.assertIsNone(read_telemetry(path))
            opened.assert_not_called()
        atomic_json(path, {"state": True})
        self.assertEqual(read_json(path), {"state": True})
        self.assertIsNone(read_telemetry(path, max_bytes=1))
        self.assertIsNone(read_telemetry(self.root))
        original_lstat = Path.lstat

        def non_regular(candidate):
            if candidate == path:
                return os.stat_result((stat.S_IFIFO,) + (0,) * 9)
            return original_lstat(candidate)

        with patch.object(Path, "lstat", non_regular), patch("backend.common.os.open") as opened:
            self.assertIsNone(read_telemetry(path))
            opened.assert_not_called()
        original_dump = json.dump
        wrote = False

        def dump(*args, **kwargs):
            nonlocal wrote
            original_dump(*args, **kwargs)
            wrote = True

        with (
            patch("backend.common.json.dump", side_effect=dump),
            patch.object(Path, "is_junction", autospec=True, side_effect=lambda p: wrote and p == path),
            patch("backend.common.os.replace") as replace,
        ):
            with self.assertRaises(ValueError):
                atomic_json(path, {"state": False})
            replace.assert_not_called()
        self.assertEqual(read_json(path), {"state": True})
        self.assertEqual(list(self.root.glob("*.tmp")), [])
        with self.assertRaises(ValueError):
            atomic_json(self.root, {})

    def test_reparse_chain_checks_inclusive_stop_before_following_leaf(self):
        stop = self.root / "junction"
        leaf = stop / "status.json"
        with patch("backend.common.is_reparse", side_effect=lambda p: p == stop) as check:
            with self.assertRaises(ValueError):
                reject_reparse_chain(leaf, stop_at=stop)
            check.assert_called_once_with(stop)

    def test_rejects_ipv6_scope_ids_and_detects_localhost_ipv6_listener_overlap(self):
        from backend.config_store import canonical_ip

        for scoped in ("fe80::1%12", "::1%lo0", "2001:db8::1%eth0"):
            with self.subTest(scoped=scoped), self.assertRaises(ValueError):
                canonical_ip(scoped)

        store = ConfigStore(root=self.root, mock=True)
        for patch_data in (
            {"network": {"expected_exit_ip": "2001:db8::1%eth0"}},
            {"vm": {"rdp": {"host": "::1%1"}}},
            {"vm": {"rdp": {"host": "fe80::1%12"}}},
            {"network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "::1%1", "port": 1080}]}},
            {"network": {"probe_ports": [{"id": "vm_relay", "label": "Relay", "host": "fe80::1%eth0", "port": 8080}]}},
        ):
            with self.subTest(patch_data=patch_data):
                self.assertFalse(store.validate(patch_data)["valid"])

        store.save({
            "vm": {"credential_ref": "first.xml", "rdp": {"host": "localhost", "port": 13389}},
            "network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "localhost", "port": 1080}]},
        })
        store.catalog_edit("migrate", 0)
        base_second = {
            "account_label": "Second",
            "vm": {"vm_name": "Second VM", "credential_ref": "second.xml", "rdp": {"host": "::1", "port": 13390}},
            "network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "::1", "port": 1081}]},
        }
        for conflict, expected in (
            ({"vm": {"rdp": {"host": "::1", "port": 13389}}}, "overlapping RDP listeners"),
            ({"network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "::1", "port": 1080}]}},
             "overlapping SOCKS listeners"),
            ({"network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "[::1]", "port": 1080}]}},
             "overlapping SOCKS listeners"),
        ):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(BackendError, expected):
                store.catalog_edit("create", 1, key="second", patch=merge(base_second, conflict))
        self.assertTrue(store.catalog_edit("create", 1, key="second", patch=base_second))
        with self.assertRaisesRegex(BackendError, "overlapping RDP listeners"):
            store.catalog_edit("create", 2, key="third", patch={
                "account_label": "Third",
                "vm": {"vm_name": "Third VM", "credential_ref": "third.xml", "rdp": {"host": "localhost.", "port": 13390}},
                "network": {"probe_ports": [{"id": "socks", "label": "SOCKS", "host": "127.0.0.1", "port": 1082}]},
            })

    def test_partial_profile_update_mirrors_single_sided_vm_id_and_rejects_mismatch(self):
        first_id = "00000000-0000-4000-8000-000000000001"
        second_id = "00000000-0000-4000-8000-000000000002"
        third_id = "00000000-0000-4000-8000-000000000003"
        store = ConfigStore(root=self.root, mock=True)
        store.save({"vm": {"vm_id": first_id}})
        store.catalog_edit("migrate", 0)
        self.assertEqual(store.profile_list("default")["profile"]["identity"]["vm_id"], first_id)

        store.catalog_edit("update", 1, key="default", confirm_binding=True, patch={"vm": {"vm_id": second_id}})
        updated = store.profile_list("default")["profile"]
        self.assertEqual(updated["vm"]["vm_id"], second_id)
        self.assertEqual(updated["identity"]["vm_id"], second_id)

        store.catalog_edit("update", 2, key="default", confirm_binding=True, patch={"identity": {"vm_id": third_id}})
        updated = store.profile_list("default")["profile"]
        self.assertEqual(updated["vm"]["vm_id"], third_id)
        self.assertEqual(updated["identity"]["vm_id"], third_id)

        with self.assertRaises(BackendError) as raised:
            store.catalog_edit("update", 3, key="default", confirm_binding=True, patch={
                "vm": {"vm_id": first_id},
                "identity": {"vm_id": second_id},
            })
        self.assertEqual(raised.exception.code, "CONFIG_INVALID")
