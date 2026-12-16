"""Transport-independent API and response envelopes."""

import inspect
import re
from functools import wraps
from math import isfinite

from .common import BackendError, iso_utc
from .config_store import EFFORT_LEVELS, MAX_REVISION, identifier, nonempty, profile_id
from .tray import validate_appearance_patch
from .workspace_engine import (
    MAX_TIMEOUT_SEC,
    MAX_TURNS_LIMIT,
    MIN_TIMEOUT_SEC,
    PROJECT_ID_RE,
    RUN_ID_RE,
    VALID_MODELS,
    VALID_RESUME_MODES,
)

AUDIT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$", re.ASCII)


def _valid_audit_id(value):
    return isinstance(value, str) and AUDIT_ID_RE.fullmatch(value) is not None


def _valid_project_id(value):
    return isinstance(value, str) and PROJECT_ID_RE.fullmatch(value) is not None


def _valid_run_id(value):
    return isinstance(value, str) and RUN_ID_RE.fullmatch(value) is not None


def _string_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


ACTIONS = frozenset({
    "validate_config", "save_config", "ui_set_appearance", "vm_connect", "vm_disconnect", "vm_power",
    "vm_apply_compute_preset", "vm_apply_memory_preset", "vm_toggle_clipboard", "update_rdp_layout", "window_fullscreen",
    "network_verify", "network_restart_gateway", "service_action", "bridge_reset_breaker",
    "studio_run_audit", "studio_cancel_audit",
    "profile_list", "profile_create", "profile_update", "profile_remove", "switch_profile",
    "bridge_reset_session", "bridge_restart_daemon", "bridge_update_plan_settings", "bridge_refresh_quota",
    "workspace_list", "workspace_browse_dir", "workspace_bind", "workspace_update", "workspace_unbind",
    "workspace_scan", "workspace_run", "workspace_poll", "workspace_cancel",
    "workspace_diff", "workspace_apply", "workspace_discard",
})


def envelope(data=None, *, error=None):
    return {"ok": error is None, "data": data, "error": error, "timestamp": iso_utc()}


def failure(code, message):
    return envelope(error={"code": code, "message": message})


def endpoint(method):
    @wraps(method)
    def call(self, payload: dict | None = None):
        if payload is not None and not isinstance(payload, dict):
            return failure("INVALID_PAYLOAD", "The request payload must be a JSON object.")
        try:
            return envelope(method(self, payload if payload is not None else {}))
        except BackendError as exc:
            return failure(exc.code, exc.message)
        except Exception:
            return failure("INTERNAL_ERROR", "The backend could not complete the request.")

    return call


def _field(payload, name, test):
    value = payload.get(name)
    if not test(value):
        raise BackendError("INVALID_PAYLOAD", f"The {name} field has an invalid or missing value.")
    return value


def _one_of(*allowed):
    return lambda value: isinstance(value, str) and value in allowed


def _bool(value):
    return type(value) is bool


def _optional_epoch(payload):
    if "expected_snapshot_epoch" not in payload or payload["expected_snapshot_epoch"] is None:
        return None
    return _field(payload, "expected_snapshot_epoch", nonempty)


def _layout(payload):
    layout = {
        "visible": _field(payload, "visible", _bool) if "visible" in payload else False,
        "hidden": _field(payload, "hidden", _bool) if "hidden" in payload else False,
    }
    for key in ("x", "y", "width", "height", "viewport_width", "viewport_height", "corner_radius"):
        value = payload.get(key, 0)
        minimum = -32768 if key in ("x", "y") else 0
        if type(value) not in (int, float) or not minimum <= value <= 32768 or not isfinite(value):
            raise BackendError("INVALID_PAYLOAD", f"The {key} field has an invalid layout coordinate.")
        layout[key] = value
    if "seq" in payload:
        layout["seq"] = _field(payload, "seq", lambda value: type(value) is int and value > 0)
    if "epoch" in payload:
        layout["epoch"] = _field(
            payload, "epoch", lambda value: type(value) is int and 0 < value <= (1 << 53) - 1,
        )
    if "expected_snapshot_epoch" in payload:
        layout["expected_snapshot_epoch"] = _field(payload, "expected_snapshot_epoch", nonempty)
    if "require_hidden_ack" in payload:
        layout["require_hidden_ack"] = _field(payload, "require_hidden_ack", _bool)
        if layout["require_hidden_ack"] and not layout["hidden"]:
            raise BackendError("INVALID_PAYLOAD", "A hide acknowledgment requires hidden layout.")
    return layout


class BackendAPI:
    def __init__(self, backend):
        self._backend = backend

    @endpoint
    def get_snapshot(self, payload: dict | None = None):
        return self._backend.snapshot()

    @endpoint
    def get_snapshot_delta(self, payload: dict | None = None):
        return self._backend.snapshot(payload)

    @endpoint
    def get_config(self, payload: dict | None = None):
        getter = getattr(self._backend, "get_config", None)
        if getter is not None:
            return getter()
        config, _, _ = self._backend.store.current(include_sampling=False)
        return config

    @endpoint
    def validate_config(self, payload: dict | None = None):
        return self._backend.store.validate(payload)

    @endpoint
    def save_config(self, payload: dict | None = None):
        return self._backend.save_config(payload)

    @endpoint
    def ui_set_appearance(self, payload: dict | None = None):
        patch = validate_appearance_patch(payload)
        return self._backend.set_ui_appearance(patch)

    @endpoint
    def vm_connect(self, payload: dict | None = None):
        epoch = _optional_epoch(payload)
        return self._backend.vm_connect() if epoch is None else self._backend.vm_connect(expected_snapshot_epoch=epoch)

    @endpoint
    def vm_disconnect(self, payload: dict | None = None):
        epoch = _optional_epoch(payload)
        return self._backend.vm_disconnect() if epoch is None else self._backend.vm_disconnect(expected_snapshot_epoch=epoch)

    @endpoint
    def vm_power(self, payload: dict | None = None):
        action = _field(payload, "action", _one_of("start", "stop", "restart"))
        epoch = _optional_epoch(payload)
        return self._backend.vm_power(action) if epoch is None else self._backend.vm_power(action, expected_snapshot_epoch=epoch)

    @endpoint
    def vm_apply_compute_preset(self, payload: dict | None = None):
        fields = {"cpu_count", "fixed_memory_mb"}
        if not fields.intersection(payload) or payload.keys() - fields - {"allow_restart", "expected_snapshot_epoch"}:
            raise BackendError("INVALID_PAYLOAD", "Specify CPU count or fixed memory.")
        for key in fields.intersection(payload):
            _field(payload, key, lambda n: type(n) is int and n > 0)
        if "allow_restart" in payload:
            _field(payload, "allow_restart", _bool)
        if "expected_snapshot_epoch" in payload:
            _field(payload, "expected_snapshot_epoch", nonempty)
        return self._backend.vm_apply_compute_preset(**payload)

    @endpoint
    def vm_apply_memory_preset(self, payload: dict | None = None):
        preset = _field(payload, "preset_id", identifier)
        allow_restart = payload.get("allow_restart")
        if "allow_restart" in payload and not _bool(allow_restart):
            raise BackendError("INVALID_PAYLOAD", "allow_restart must be a boolean.")
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.vm_apply_memory_preset(preset, bool(allow_restart))
        return self._backend.vm_apply_memory_preset(preset, bool(allow_restart), expected_snapshot_epoch=epoch)

    @endpoint
    def vm_toggle_clipboard(self, payload: dict | None = None):
        enabled = _field(payload, "enabled", _bool)
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.vm_toggle_clipboard(enabled)
        return self._backend.vm_toggle_clipboard(enabled, expected_snapshot_epoch=epoch)

    @endpoint
    def update_rdp_layout(self, payload: dict | None = None):
        return self._backend.update_rdp_layout(_layout(payload))

    @endpoint
    def window_fullscreen(self, payload: dict | None = None):
        enabled = _field(payload, "fullscreen", _bool)
        dark = payload.get("dark", False)
        if not _bool(dark):
            raise BackendError("INVALID_PAYLOAD", "dark must be a boolean.")
        options = {"dark": dark}
        if "animate" in payload:
            options["animate"] = _field(payload, "animate", _bool)
        if "expected_snapshot_epoch" in payload:
            options["expected_snapshot_epoch"] = _field(payload, "expected_snapshot_epoch", nonempty)
        return self._backend.window_fullscreen(enabled, **options)

    @endpoint
    def profile_list(self, payload: dict | None = None):
        key = _field(payload, "profile_id", profile_id) if "profile_id" in payload else None
        return self._backend.store.profile_list(key)

    def _profile_action(self, operation, payload, *, patch=False):
        revision = _field(payload, "catalog_revision", lambda v: type(v) is int and 0 <= v <= MAX_REVISION)
        options = {}
        if operation != "migrate":
            options["key"] = _field(payload, "profile_id", profile_id)
        if patch:
            options["patch"] = _field(payload, "profile", lambda v: isinstance(v, dict))
        if operation == "create" and "legacy_profile" in payload:
            options["legacy_patch"] = _field(payload, "legacy_profile", lambda v: isinstance(v, dict))
        if "confirm_binding" in payload:
            options["confirm_binding"] = _field(payload, "confirm_binding", _bool)
        return self._backend.catalog_action(operation, revision, **options)

    @endpoint
    def profile_create(self, payload: dict | None = None):
        migrate = _field(payload, "migrate", _bool) if "migrate" in payload else False
        return self._profile_action("migrate" if migrate else "create", payload, patch=not migrate)

    @endpoint
    def profile_update(self, payload: dict | None = None):
        return self._profile_action("update", payload, patch=True)

    @endpoint
    def profile_remove(self, payload: dict | None = None):
        return self._profile_action("remove", payload)

    @endpoint
    def switch_profile(self, payload: dict | None = None):
        return self._profile_action("switch", payload)

    @endpoint
    def studio_run_audit(self, payload: dict | None = None):
        key = _field(payload, "profile_id", profile_id)
        revision = _field(payload, "catalog_revision", lambda v: type(v) is int and 0 <= v <= MAX_REVISION)
        if "audit_id" in payload and payload["audit_id"] is not None:
            audit_id = _field(payload, "audit_id", _valid_audit_id)
            return self._backend.studio_run_audit(key, revision, audit_id=audit_id)
        return self._backend.studio_run_audit(key, revision)

    @endpoint
    def studio_cancel_audit(self, payload: dict | None = None):
        has_key = "audit_id" in payload or "expected_audit_id" in payload
        raw_id = payload.get("audit_id", payload.get("expected_audit_id"))
        if not has_key or raw_id is None:
            return self._backend.studio_cancel_audit()
        if not _valid_audit_id(raw_id):
            raise BackendError("INVALID_PAYLOAD", "The audit_id field has an invalid value.")
        return self._backend.studio_cancel_audit(expected_audit_id=raw_id)

    @endpoint
    def network_verify(self, payload: dict | None = None):
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.network_verify()
        fn = self._backend.network_verify
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "expected_snapshot_epoch" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return fn(expected_snapshot_epoch=epoch)
        return fn()

    @endpoint
    def network_restart_gateway(self, payload: dict | None = None):
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.network_restart_gateway()
        return self._backend.network_restart_gateway(expected_snapshot_epoch=epoch)

    @endpoint
    def service_action(self, payload: dict | None = None):
        service_id = _field(payload, "id", identifier)
        action = _field(payload, "action", _one_of("inspect", "start", "stop"))
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.service_action(service_id, action)
        return self._backend.service_action(service_id, action, expected_snapshot_epoch=epoch)

    @endpoint
    def bridge_reset_breaker(self, payload: dict | None = None):
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.bridge_reset_breaker()
        return self._backend.bridge_reset_breaker(expected_snapshot_epoch=epoch)

    @endpoint
    def bridge_reset_session(self, payload: dict | None = None):
        slug = _field(payload, "slug", lambda value: value == "*" or identifier(value))
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.bridge_reset_session(slug)
        return self._backend.bridge_reset_session(slug, expected_snapshot_epoch=epoch)

    @endpoint
    def bridge_restart_daemon(self, payload: dict | None = None):
        force = payload.get("force", False)
        if not _bool(force):
            raise BackendError("INVALID_PAYLOAD", "force must be a boolean.")
        epoch = _optional_epoch(payload)
        options = {}
        if force:
            options["force"] = True
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        return self._backend.bridge_restart_daemon(**options)

    @endpoint
    def bridge_refresh_quota(self, payload: dict | None = None):
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.bridge_refresh_quota()
        return self._backend.bridge_refresh_quota(expected_snapshot_epoch=epoch)

    @endpoint
    def bridge_update_plan_settings(self, payload: dict | None = None):
        effort = _field(payload, "default_effort", _one_of(*EFFORT_LEVELS)) if "default_effort" in payload else None
        revision = _field(payload, "effort_revision", identifier) if "effort_revision" in payload else None
        epoch = _optional_epoch(payload)
        fields = ("has_five_hour_limit", "has_weekly_limit", "has_weekly_opus_limit")
        plan = {}
        if effort is None or any(key in payload for key in ("plan_label", *fields)):
            plan = {"label": _field(payload, "plan_label", nonempty), **{
                key: _field(payload, key, _bool) for key in fields
            }}
        options = {}
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        if effort is None:
            return self._backend.bridge_update_plan_settings(plan, **options)
        return self._backend.bridge_update_plan_settings(plan, effort=effort, effort_revision=revision, **options)

    @endpoint
    def workspace_list(self, payload: dict | None = None):
        return self._backend.workspace_list()

    @endpoint
    def workspace_browse_dir(self, payload: dict | None = None):
        return self._backend.workspace_browse_dir()

    @endpoint
    def workspace_bind(self, payload: dict | None = None):
        host_path = _field(payload, "host_path", nonempty)
        options = {}
        if "name" in payload and payload["name"] not in (None, ""):
            options["name"] = _field(payload, "name", nonempty)
        if "slug" in payload and payload["slug"] not in (None, ""):
            options["slug"] = _field(payload, "slug", nonempty)
        if "strict_ascii" in payload and payload["strict_ascii"] is not None:
            options["strict_ascii"] = _field(payload, "strict_ascii", _bool)
        if "ignore_patterns" in payload and payload["ignore_patterns"] is not None:
            options["ignore_patterns"] = _field(payload, "ignore_patterns", _string_list)
        epoch = _optional_epoch(payload)
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        return self._backend.workspace_bind(host_path, **options)

    @endpoint
    def workspace_update(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        options = {}
        if "strict_ascii" in payload and payload["strict_ascii"] is not None:
            options["strict_ascii"] = _field(payload, "strict_ascii", _bool)
        if "ignore_patterns" in payload and payload["ignore_patterns"] is not None:
            options["ignore_patterns"] = _field(payload, "ignore_patterns", _string_list)
        if "name" in payload and payload["name"] is not None:
            options["name"] = _field(payload, "name", nonempty)
        epoch = _optional_epoch(payload)
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        return self._backend.workspace_update(project_id, **options)

    @endpoint
    def workspace_unbind(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.workspace_unbind(project_id)
        return self._backend.workspace_unbind(project_id, expected_snapshot_epoch=epoch)

    @endpoint
    def workspace_scan(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.workspace_scan(project_id)
        return self._backend.workspace_scan(project_id, expected_snapshot_epoch=epoch)

    @endpoint
    def workspace_run(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        prompt = _field(payload, "prompt", lambda v: isinstance(v, str) and bool(v.strip()))
        options = {}
        if "model" in payload and payload["model"] is not None:
            options["model"] = _field(payload, "model", _one_of(*VALID_MODELS))
        if "effort" in payload and payload["effort"] is not None:
            options["effort"] = _field(payload, "effort", _one_of(*EFFORT_LEVELS))
        if "allow_bash" in payload and payload["allow_bash"] is not None:
            options["allow_bash"] = _field(payload, "allow_bash", _bool)
        if "resume_mode" in payload and payload["resume_mode"] is not None:
            options["resume_mode"] = _field(payload, "resume_mode", _one_of(*VALID_RESUME_MODES))
        if "max_turns" in payload and payload["max_turns"] is not None:
            options["max_turns"] = _field(payload, "max_turns", lambda v: type(v) is int and 1 <= v <= MAX_TURNS_LIMIT)
        if "timeout_sec" in payload and payload["timeout_sec"] is not None:
            options["timeout_sec"] = _field(
                payload,
                "timeout_sec",
                lambda v: type(v) is int and (v == 0 or MIN_TIMEOUT_SEC <= v <= MAX_TIMEOUT_SEC),
            )
        epoch = _optional_epoch(payload)
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        return self._backend.workspace_run(project_id, prompt, **options)

    @endpoint
    def workspace_poll(self, payload: dict | None = None):
        run_id = _field(payload, "run_id", _valid_run_id)
        after_seq = 0
        if "after_seq" in payload and payload["after_seq"] is not None:
            after_seq = _field(payload, "after_seq", lambda v: type(v) is int and v >= 0)
        return self._backend.workspace_poll(run_id, after_seq=after_seq)

    @endpoint
    def workspace_cancel(self, payload: dict | None = None):
        run_id = _field(payload, "run_id", _valid_run_id)
        epoch = _optional_epoch(payload)
        if epoch is None:
            return self._backend.workspace_cancel(run_id)
        return self._backend.workspace_cancel(run_id, expected_snapshot_epoch=epoch)

    @endpoint
    def workspace_diff(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        run_id = None
        if "run_id" in payload and payload["run_id"] not in (None, ""):
            run_id = _field(payload, "run_id", _valid_run_id)
        return self._backend.workspace_diff(project_id, run_id=run_id)

    @endpoint
    def workspace_apply(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        paths = _field(payload, "paths", _string_list)
        options = {}
        if "run_id" in payload and payload["run_id"] not in (None, ""):
            options["run_id"] = _field(payload, "run_id", _valid_run_id)
        if "force_conflicts" in payload and payload["force_conflicts"] is not None:
            options["force_conflicts"] = _field(payload, "force_conflicts", _bool)
        epoch = _optional_epoch(payload)
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        return self._backend.workspace_apply(project_id, paths, **options)

    @endpoint
    def workspace_discard(self, payload: dict | None = None):
        project_id = _field(payload, "project_id", _valid_project_id)
        options = {}
        if "run_id" in payload and payload["run_id"] not in (None, ""):
            options["run_id"] = _field(payload, "run_id", _valid_run_id)
        if "paths" in payload and payload["paths"] is not None:
            options["paths"] = _field(payload, "paths", _string_list)
        epoch = _optional_epoch(payload)
        if epoch is not None:
            options["expected_snapshot_epoch"] = epoch
        return self._backend.workspace_discard(project_id, **options)
