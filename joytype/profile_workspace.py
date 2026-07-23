"""Transactional owner for editable application configuration."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config_writer
from .config import Config
from .desktop import DesktopEffects
from .mapping_plan import MappingPlan, compile_mapping_plan
from .profile_contract import (
    ApplyBindingHaptics,
    ApplicationMutation,
    ClearBinding,
    CreateBaseProfile,
    CreateProfile,
    CreateProfileOverride,
    DeleteProfile,
    ProfileMutation,
    SetBinding,
    SetHaptics,
    SetMouseAcceleration,
    SetProfileDisplayName,
    SetProfileMatch,
    SetVoiceHotkey,
)


class ProfileWorkspaceConflictError(RuntimeError):
    """The document changed after a Profile command was prepared."""


@dataclass(frozen=True, slots=True)
class PreparedProfileChange:
    """Validated document plus its one compiled MappingPlan."""

    original_document: str
    document: str
    config: Config
    mapping_plan: MappingPlan


MappingCompiler = Callable[..., MappingPlan]
DocumentPersister = Callable[..., None]
Activation = Callable[[PreparedProfileChange], None]


class ProfileWorkspace:
    """Prepare and commit coherent configuration document/Mapping changes."""

    def __init__(
        self,
        path: str | Path,
        *,
        desktop: DesktopEffects,
        compiler: MappingCompiler = compile_mapping_plan,
        persist_document: DocumentPersister = (
            config_writer.persist_document_atomic
        ),
    ) -> None:
        self.path = Path(path).resolve()
        self._desktop = desktop
        self._compiler = compiler
        self._persist_document = persist_document
        self._lock = threading.RLock()

    def prepare_set_binding(
        self,
        profile: str,
        control: str,
        action: dict,
    ) -> PreparedProfileChange:
        """Validate one edit and compile exactly one immutable MappingPlan."""

        return self.prepare(SetBinding(
            profile=profile,
            control=control,
            action=action,
            expected_configuration_revision=0,
        ))

    @staticmethod
    def _render(document: str, command: ApplicationMutation) -> str:
        if isinstance(command, SetBinding):
            return config_writer.render_set_binding_document(
                document, command.profile, command.control, command.action
            )
        if isinstance(command, ClearBinding):
            return config_writer.render_clear_binding_document(
                document, command.profile, command.control
            )
        if isinstance(command, SetProfileMatch):
            return config_writer.render_set_match_document(
                document, command.profile, command.match
            )
        if isinstance(command, CreateProfile):
            return config_writer.render_create_profile_document(
                document, command.name, command.match
            )
        if isinstance(command, CreateBaseProfile):
            return config_writer.render_create_base_profile_document(
                document, command.name
            )
        if isinstance(command, CreateProfileOverride):
            return config_writer.render_create_override_document(
                document, command.base, command.name, command.match
            )
        if isinstance(command, SetProfileDisplayName):
            return config_writer.render_set_profile_display_name_document(
                document, command.profile, command.display_name
            )
        if isinstance(command, DeleteProfile):
            return config_writer.render_delete_profile_document(
                document, command.name
            )
        if isinstance(command, SetVoiceHotkey):
            return config_writer.render_set_voice_hotkey_document(
                document, command.mode, command.keys
            )
        if isinstance(command, SetHaptics):
            return config_writer.render_set_haptics_document(
                document, command.click, command.strength
            )
        if isinstance(command, SetMouseAcceleration):
            return config_writer.render_set_mouse_acceleration_document(
                document, command.value
            )
        if isinstance(command, ApplyBindingHaptics):
            document = config_writer.render_set_binding_document(
                document,
                command.profile,
                command.control,
                command.action,
            )
            return config_writer.render_set_haptics_document(
                document,
                command.click,
                command.strength,
            )
        raise TypeError(f"unsupported application command: {type(command)!r}")

    def prepare(
        self,
        command: ApplicationMutation,
        *,
        source_document: str | None = None,
    ) -> PreparedProfileChange:
        """Validate one configuration command and compile one immutable plan."""

        with self._lock:
            original = (
                self.path.read_text(encoding="utf-8")
                if source_document is None
                else source_document
            )
            document = self._render(original, command)
            config = config_writer.parse_document(document)
            mapping_plan = self._compiler(config, desktop=self._desktop)
            return PreparedProfileChange(
                original_document=original,
                document=document,
                config=config,
                mapping_plan=mapping_plan,
            )

    def commit(
        self,
        prepared: PreparedProfileChange,
        *,
        activate: Activation,
    ) -> MappingPlan:
        """Persist, then activate the prepared plan as one coordinated commit."""

        with self._lock:
            try:
                self._persist_document(
                    self.path,
                    prepared.document,
                    expected_document=prepared.original_document,
                )
            except config_writer.DocumentConflictError:
                raise ProfileWorkspaceConflictError(
                    "configuration changed after the Profile edit was prepared"
                ) from None
            prepared.config.source = self.path
            prepared.config._loaded_mtime = self.path.stat().st_mtime
            try:
                activate(prepared)
            except Exception as activation_error:
                try:
                    self._persist_document(
                        self.path,
                        prepared.original_document,
                        expected_document=prepared.document,
                    )
                except config_writer.DocumentConflictError:
                    raise ProfileWorkspaceConflictError(
                        "configuration changed before activation rollback"
                    ) from activation_error
                raise
            return prepared.mapping_plan
