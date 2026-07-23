"""Versioned control-plane Adapter over the typed Application Core seam."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

from .application_core import (
    ApplicationCore,
    ApplicationSnapshot,
    ProfileState,
    RefreshStatus,
    RevisionConflictError,
    SelectProfile,
)
from .profile_contract import (
    ApplyBindingHaptics,
    ApplicationSettingsSnapshot,
    ClearBinding,
    CreateBaseProfile,
    CreateProfile,
    CreateProfileOverride,
    DeleteProfile,
    ProfileDocumentSnapshot,
    ProfileWorkspaceSnapshot,
    SetBinding,
    SetHaptics,
    SetMouseAcceleration,
    SetProfileDisplayName,
    SetProfileMatch,
    SetVoiceHotkey,
)


APPLICATION_FACADE_VERSION = 2
APPLICATION_PROFILE_COMMAND_TYPES = (
    "profile.set-binding",
    "profile.clear-binding",
    "profile.set-match",
    "profile.create",
    "profile.create-base",
    "profile.create-override",
    "profile.set-display-name",
    "profile.delete",
)
APPLICATION_SETTINGS_COMMAND_TYPES = (
    "settings.set-voice-hotkey",
    "settings.set-haptics",
    "settings.set-mouse-acceleration",
)
APPLICATION_COMPOSITE_COMMAND_TYPES = (
    "configuration.apply-edit",
)
APPLICATION_COMMAND_TYPES = (
    "application.refresh-status",
    "profile.select",
    *APPLICATION_PROFILE_COMMAND_TYPES,
    *APPLICATION_SETTINGS_COMMAND_TYPES,
    *APPLICATION_COMPOSITE_COMMAND_TYPES,
)


def _profile_document_payload(document: ProfileDocumentSnapshot) -> dict:
    match = None
    if document.match is not None:
        match = {
            "process": list(document.match.process),
            "process_icase": document.match.process_icase,
            "title_regex": document.match.title_regex,
        }
    return {
        "name": document.name,
        "displayName": document.display_name,
        "base": document.base,
        "isBase": document.base is None,
        "isOverride": document.base is not None,
        "isDefault": document.is_default,
        "match": match,
        "bindings": {
            binding.control: json.loads(binding.action_json)
            for binding in document.bindings
        },
    }


def profile_snapshot_payload(
    profile: ProfileState,
    workspace: ProfileWorkspaceSnapshot,
) -> dict:
    return {
        "active": profile.active,
        "manual": profile.manual,
        "available": list(profile.available),
        "context_revision": profile.context_revision,
        "default": workspace.default,
        "documents": [
            _profile_document_payload(document)
            for document in workspace.documents
        ],
    }


def settings_snapshot_payload(settings: ApplicationSettingsSnapshot) -> dict:
    return {
        "voice": {
            "hold": list(settings.voice.hold),
            "toggle": list(settings.voice.toggle),
        },
        "haptics": {
            "click": list(settings.haptics.click),
            "strength": settings.haptics.strength,
        },
        "mouse": {
            "left_stick": settings.mouse.left_stick,
            "right_stick": settings.mouse.right_stick,
            "speed": settings.mouse.speed,
            "scroll_speed": settings.mouse.scroll_speed,
            "acceleration": settings.mouse.acceleration,
            "click_button": list(settings.mouse.click_buttons),
        },
    }


def _source_health_payload(source) -> dict:
    return {
        "lifecycle": source.lifecycle.value,
        "health": source.health.value,
        "last_report_at": source.last_report_at,
        "health_changed_at": source.health_changed_at,
    }


def _device_payload(device, *, catalog: bool = False, source=None) -> dict:
    payload = {
        "id": device.id,
        "physical_id": device.canonical_physical_id,
        "name": device.display_name,
        "layout_id": device.layout_id,
        "battery": device.battery,
        "charging": device.charging,
        "controls": list(device.controls),
    }
    if source is not None:
        payload.update(_source_health_payload(source))
    if catalog:
        payload.update({
            "adapter": device.adapter_name,
            "capabilities": list(device.capabilities),
        })
    return payload


def status_snapshot_payload(status) -> dict:
    """Serialize cached Host status without exposing daemon implementation."""

    sources = tuple(getattr(status, "sources", ()) or ())
    sources_by_id = {source.source_id: source for source in sources}
    devices = [
        _device_payload(device, source=sources_by_id.get(device.id))
        for device in (getattr(status, "devices", ()) or ())
    ]
    available_devices = [
        _device_payload(
            device,
            catalog=True,
            source=sources_by_id.get(device.id),
        )
        for device in (getattr(status, "available_devices", ()) or ())
    ]
    return {
        "connected": status.connected,
        "device": status.device_name,
        "battery": status.battery,
        "charging": status.charging,
        "profile": status.manual_profile or status.profile,
        "running": status.running,
        "error": status.error,
        "controls": list(status.controls),
        "layout_id": status.layout_id,
        "devices": devices,
        "available_devices": available_devices,
        "sources": [
            {"id": source.source_id, "generation": source.generation,
             **_source_health_payload(source)}
            for source in sources
        ],
        "desktop_platform": getattr(status, "desktop_platform", ""),
        "desktop_capabilities": list(
            getattr(status, "desktop_capabilities", ()) or ()
        ),
        "permissions": [
            {
                "id": permission.id,
                "label": permission.label,
                "granted": permission.granted,
                "required": permission.required,
                "detail": permission.detail,
            }
            for permission in (getattr(status, "permissions", ()) or ())
        ],
    }


def application_snapshot_payload(snapshot: ApplicationSnapshot) -> dict:
    """Serialize the coherent Profile control plane without private state."""

    return {
        "revision": snapshot.revision,
        "configuration_revision": snapshot.configuration_revision,
        "status": status_snapshot_payload(snapshot.status),
        "profile": profile_snapshot_payload(
            snapshot.profile,
            snapshot.profile_workspace,
        ),
        "settings": settings_snapshot_payload(snapshot.settings),
    }


def application_snapshot_envelope(snapshot: ApplicationSnapshot) -> dict:
    return {
        "contract_version": APPLICATION_FACADE_VERSION,
        "commands": list(APPLICATION_COMMAND_TYPES),
        "snapshot": application_snapshot_payload(snapshot),
    }


def _require_string(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_object(payload: Mapping[str, Any], name: str) -> dict:
    value = payload.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _require_strings(payload: Mapping[str, Any], name: str) -> tuple[str, ...]:
    value = payload.get(name)
    if not isinstance(value, list) or any(
        not isinstance(item, str) for item in value
    ):
        raise ValueError(f"{name} must be an array of strings")
    return tuple(value)


def application_command_from_payload(payload: Mapping[str, Any]):
    """Decode one versioned discriminated Application command."""

    if payload.get("contract_version") != APPLICATION_FACADE_VERSION:
        raise ValueError(
            "unsupported ApplicationFacade contract version "
            f"{payload.get('contract_version')!r}"
        )
    command_type = _require_string(payload, "type")
    if command_type == "application.refresh-status":
        return RefreshStatus()
    if command_type == "profile.select":
        return SelectProfile(_require_string(payload, "name"))

    expected_configuration_revision = payload.get(
        "expected_configuration_revision"
    )
    if not isinstance(expected_configuration_revision, int) or isinstance(
        expected_configuration_revision, bool
    ):
        raise ValueError("expected_configuration_revision must be an integer")

    if command_type == "profile.set-binding":
        return SetBinding(
            profile=_require_string(payload, "profile"),
            control=_require_string(payload, "control"),
            action=_require_object(payload, "action"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.clear-binding":
        return ClearBinding(
            profile=_require_string(payload, "profile"),
            control=_require_string(payload, "control"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.set-match":
        return SetProfileMatch(
            profile=_require_string(payload, "profile"),
            match=_require_object(payload, "match"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.create":
        return CreateProfile(
            name=_require_string(payload, "name"),
            match=_require_object(payload, "match"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.create-base":
        return CreateBaseProfile(
            name=_require_string(payload, "name"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.create-override":
        return CreateProfileOverride(
            base=_require_string(payload, "base"),
            name=_require_string(payload, "name"),
            match=_require_object(payload, "match"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.set-display-name":
        return SetProfileDisplayName(
            profile=_require_string(payload, "profile"),
            display_name=_require_string(payload, "display_name"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "profile.delete":
        return DeleteProfile(
            name=_require_string(payload, "name"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "settings.set-voice-hotkey":
        return SetVoiceHotkey(
            mode=_require_string(payload, "mode"),
            keys=_require_strings(payload, "keys"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "settings.set-haptics":
        return SetHaptics(
            click=_require_strings(payload, "click"),
            strength=_require_string(payload, "strength"),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "settings.set-mouse-acceleration":
        value = payload.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("value must be a number")
        if not math.isfinite(value):
            raise ValueError("value must be finite")
        return SetMouseAcceleration(
            value=float(value),
            expected_configuration_revision=expected_configuration_revision,
        )
    if command_type == "configuration.apply-edit":
        return ApplyBindingHaptics(
            profile=_require_string(payload, "profile"),
            control=_require_string(payload, "control"),
            action=_require_object(payload, "action"),
            click=_require_strings(payload, "click"),
            strength=_require_string(payload, "strength"),
            expected_configuration_revision=expected_configuration_revision,
        )
    raise ValueError(f"unsupported ApplicationFacade command {command_type!r}")


class ApplicationFacade:
    """Deep versioned command/snapshot interface shared by Host adapters."""

    def __init__(self, core: ApplicationCore) -> None:
        self._core = core

    @staticmethod
    def _snapshot_envelope(snapshot: ApplicationSnapshot) -> dict:
        return application_snapshot_envelope(snapshot)

    def snapshot(self) -> dict:
        return self._snapshot_envelope(self._core.snapshot())

    def subscribe(self, callback) -> None:
        """Subscribe a Host adapter to coherent Application snapshots."""

        self._core.on_snapshot.append(callback)

    def telemetry(self) -> dict:
        """Return bounded preview telemetry outside the control-plane snapshot."""

        return self._core.stick_telemetry()

    def envelope_for(self, snapshot: ApplicationSnapshot) -> dict:
        """Serialize a snapshot delivered by the subscription interface."""

        return self._snapshot_envelope(snapshot)

    def execute(self, payload: Mapping[str, Any]) -> dict:
        try:
            command = application_command_from_payload(payload)
            snapshot = self._core.execute(command)
        except RevisionConflictError as exc:
            return {
                **self._snapshot_envelope(exc.snapshot),
                "ok": False,
                "error": {
                    "kind": "revision-conflict",
                    "message": str(exc),
                },
            }
        except (KeyError, TypeError, ValueError) as exc:
            return {
                **self.snapshot(),
                "ok": False,
                "error": {"kind": "validation", "message": str(exc)},
            }
        except Exception as exc:
            return {
                **self.snapshot(),
                "ok": False,
                "error": {"kind": "command-failed", "message": str(exc)},
            }
        return {
            **self._snapshot_envelope(snapshot),
            "ok": True,
        }
