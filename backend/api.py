"""Transport-independent API and response envelopes."""

from functools import wraps
from math import isfinite

from .common import BackendError, iso_utc
from .config_store import EFFORT_LEVELS, MAX_REVISION, identifier, nonempty, profile_id


ACTIONS = frozenset({
    "validate_config", "save_config", "vm_connect", "vm_disconnect", "vm_power",
    "vm_apply_memory_preset", "vm_toggle_clipboard", "update_rdp_layout", "window_fullscreen",
    "network_verify", "network_restart_gateway", "service_action", "bridge_reset_breaker",
    "studio_run_audit", "studio_cancel_audit",
    "profile_list", "profile_create", "profile_update", "profile_remove", "switch_profile",
    "bridge_reset_session", "bridge_restart_daemon", "bridge_update_plan_settings", "bridge_refresh_quota",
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
    def vm_connect(self, payload: dict | None = None):
        return self._backend.vm_connect()

    @endpoint
    def vm_disconnect(self, payload: dict | None = None):
        return self._backend.vm_disconnect()

    @endpoint
    def vm_power(self, payload: dict | None = None):
        return self._backend.vm_power(_field(payload, "action", _one_of("start", "stop", "restart")))

    @endpoint
    def vm_apply_memory_preset(self, payload: dict | None = None):
        preset = _field(payload, "preset_id", identifier)
        allow_restart = payload.get("allow_restart")
        if allow_restart and not _bool(allow_restart):
            raise BackendError("INVALID_PAYLOAD", "allow_restart must be a boolean.")
        return self._backend.vm_apply_memory_preset(preset, bool(allow_restart))

    @endpoint
    def vm_toggle_clipboard(self, payload: dict | None = None):
        return self._backend.vm_toggle_clipboard(_field(payload, "enabled", _bool))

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
        return self._backend.studio_run_audit(key, revision)

    @endpoint
    def studio_cancel_audit(self, payload: dict | None = None):
        return self._backend.studio_cancel_audit()

    @endpoint
    def network_verify(self, payload: dict | None = None):
        return self._backend.network_verify()

    @endpoint
    def network_restart_gateway(self, payload: dict | None = None):
        return self._backend.network_restart_gateway()

    @endpoint
    def service_action(self, payload: dict | None = None):
        service_id = _field(payload, "id", identifier)
        action = _field(payload, "action", _one_of("inspect", "start", "stop"))
        return self._backend.service_action(service_id, action)

    @endpoint
    def bridge_reset_breaker(self, payload: dict | None = None):
        return self._backend.bridge_reset_breaker()

    @endpoint
    def bridge_reset_session(self, payload: dict | None = None):
        return self._backend.bridge_reset_session(_field(payload, "slug", lambda value: value == "*" or identifier(value)))

    @endpoint
    def bridge_restart_daemon(self, payload: dict | None = None):
        return self._backend.bridge_restart_daemon()

    @endpoint
    def bridge_refresh_quota(self, payload: dict | None = None):
        return self._backend.bridge_refresh_quota()

    @endpoint
    def bridge_update_plan_settings(self, payload: dict | None = None):
        effort = _field(payload, "default_effort", _one_of(*EFFORT_LEVELS)) if "default_effort" in payload else None
        revision = _field(payload, "effort_revision", identifier) if "effort_revision" in payload else None
        fields = ("has_five_hour_limit", "has_weekly_limit", "has_weekly_opus_limit")
        plan = {}
        if effort is None or any(key in payload for key in ("plan_label", *fields)):
            plan = {"label": _field(payload, "plan_label", nonempty), **{
                key: _field(payload, key, _bool) for key in fields
            }}
        if effort is None:
            return self._backend.bridge_update_plan_settings(plan)
        return self._backend.bridge_update_plan_settings(plan, effort=effort, effort_revision=revision)
