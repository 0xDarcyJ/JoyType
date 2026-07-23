"""Public Application Core command/snapshot seam for Host adapters."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable, TYPE_CHECKING

from .foreground_context import ForegroundContextSnapshot
from .input_runtime import InputBatch
from .profile_contract import (
    APPLICATION_MUTATION_TYPES,
    ConfigurationRevisionConflictError,
    EMPTY_APPLICATION_SETTINGS_SNAPSHOT,
    EMPTY_PROFILE_WORKSPACE_SNAPSHOT,
    ApplicationMutation,
    ApplicationSettingsSnapshot,
    ClearBinding,
    CreateBaseProfile,
    CreateProfile,
    CreateProfileOverride,
    DeleteProfile,
    ProfileMutation,
    ProfileWorkspaceSnapshot,
    SetBinding,
    SetProfileDisplayName,
    SetProfileMatch,
)

if TYPE_CHECKING:
    from .daemon import ControllerDaemon, DaemonStatus


@dataclass(frozen=True, slots=True)
class ProfileState:
    """Current Profile selection represented without exposing Mapping state."""

    active: str
    manual: str | None
    available: tuple[str, ...]
    context_revision: int | None


@dataclass(frozen=True, slots=True)
class ApplicationSnapshot:
    """One coherent immutable view published through the Application Core."""

    revision: int
    status: DaemonStatus
    foreground_context: ForegroundContextSnapshot
    profile: ProfileState
    configuration_revision: int = 0
    profile_workspace: ProfileWorkspaceSnapshot = field(
        default=EMPTY_PROFILE_WORKSPACE_SNAPSHOT
    )
    settings: ApplicationSettingsSnapshot = field(
        default=EMPTY_APPLICATION_SETTINGS_SNAPSHOT
    )


@dataclass(frozen=True, slots=True)
class SelectProfile:
    """Select one named Profile, or the automatic-selection token."""

    name: str


@dataclass(frozen=True, slots=True)
class RefreshStatus:
    """Refresh permission-backed status before returning a snapshot."""


class RevisionConflictError(RuntimeError):
    """An Application command targeted a stale snapshot revision."""

    def __init__(self, message: str, *, snapshot: ApplicationSnapshot) -> None:
        super().__init__(message)
        self.snapshot = snapshot


ApplicationCommand = SelectProfile | RefreshStatus | ApplicationMutation
SnapshotCallback = Callable[[ApplicationSnapshot], None]
InputBatchCallback = Callable[[InputBatch], None]


class ApplicationCore:
    """Small Host-facing interface over coherent application state."""

    def __init__(self, daemon: ControllerDaemon) -> None:
        self._daemon = daemon
        self._lock = threading.Lock()
        self._command_lock = threading.RLock()
        captured = daemon.capture_application_state()
        status, foreground_context, profile, workspace = captured[:4]
        settings = (
            captured[4]
            if len(captured) > 4
            else EMPTY_APPLICATION_SETTINGS_SNAPSHOT
        )
        configuration_revision = captured[5] if len(captured) > 5 else 0
        self._snapshot = ApplicationSnapshot(
            revision=0,
            status=status,
            foreground_context=foreground_context,
            profile=profile,
            configuration_revision=configuration_revision,
            profile_workspace=workspace,
            settings=settings,
        )
        self.on_snapshot: list[SnapshotCallback] = []
        self.on_input_batch: list[InputBatchCallback] = []
        self._input_batches: dict[str, InputBatch] = {}
        daemon.on_status.append(self._on_status)
        daemon.on_configuration_change.append(self.publish_configuration_change)

    def snapshot(self) -> ApplicationSnapshot:
        """Return the latest coherent state without performing platform I/O."""

        with self._command_lock:
            return self._capture_snapshot()

    def _capture_snapshot(
        self,
        *,
        force_revision: bool = False,
    ) -> ApplicationSnapshot:
        with self._lock:
            captured = self._daemon.capture_application_state()
            status, foreground_context, profile, workspace = captured[:4]
            settings = (
                captured[4]
                if len(captured) > 4
                else EMPTY_APPLICATION_SETTINGS_SNAPSHOT
            )
            configuration_revision = (
                captured[5]
                if len(captured) > 5
                else self._snapshot.configuration_revision
            )
            previous = self._snapshot
            if force_revision or (
                status,
                foreground_context,
                profile,
                configuration_revision,
                workspace,
                settings,
            ) != (
                previous.status,
                previous.foreground_context,
                previous.profile,
                previous.configuration_revision,
                previous.profile_workspace,
                previous.settings,
            ):
                self._snapshot = ApplicationSnapshot(
                    revision=previous.revision + 1,
                    status=status,
                    foreground_context=foreground_context,
                    profile=profile,
                    configuration_revision=configuration_revision,
                    profile_workspace=workspace,
                    settings=settings,
                )
            return self._snapshot

    def execute(self, command: ApplicationCommand) -> ApplicationSnapshot:
        """Execute one typed command and return its coherent result snapshot."""

        with self._command_lock:
            if isinstance(command, SelectProfile):
                self._daemon.set_profile(command.name)
                return self._capture_snapshot()
            if isinstance(command, RefreshStatus):
                self._daemon.refresh_status()
                return self._capture_snapshot()
            if isinstance(command, APPLICATION_MUTATION_TYPES):
                current = self._capture_snapshot()
                if (
                    command.expected_configuration_revision
                    != current.configuration_revision
                ):
                    raise RevisionConflictError(
                        "expected configuration revision "
                        f"{command.expected_configuration_revision}, current "
                        f"configuration revision is {current.configuration_revision}",
                        snapshot=current,
                    )
                try:
                    self._daemon.apply_application_command(command)
                except ConfigurationRevisionConflictError:
                    current = self._capture_snapshot()
                    raise RevisionConflictError(
                        "expected configuration revision "
                        f"{command.expected_configuration_revision}, current "
                        "configuration revision is "
                        f"{current.configuration_revision}",
                        snapshot=current,
                    ) from None
                return self._capture_snapshot()
            raise TypeError(
                f"unsupported Application Core command: {type(command)!r}"
            )

    def stick_telemetry(self) -> dict:
        """Return bounded UI telemetry without adding it to the control plane."""

        return self._daemon.capture_stick_telemetry()

    def consume_input_batch(self, batch: InputBatch) -> bool:
        """Accept a newer Runtime Source batch and reject stale delivery."""

        source_id = batch.source.source_id
        with self._lock:
            previous = self._input_batches.get(source_id)
            if previous is not None:
                previous_key = (
                    previous.source.generation,
                    previous.revision,
                )
                candidate_key = (batch.source.generation, batch.revision)
                if candidate_key <= previous_key:
                    return False
            self._input_batches[source_id] = batch
        for callback in tuple(self.on_input_batch):
            callback(batch)
        return True

    def latest_input_batch(self, source_id: str) -> InputBatch | None:
        """Return the latest accepted immutable batch for one Runtime Source."""

        with self._lock:
            return self._input_batches.get(source_id)

    def _on_status(self, _status: DaemonStatus) -> None:
        self._publish_snapshot()

    def _publish_snapshot(
        self,
        *,
        force_revision: bool = False,
    ) -> ApplicationSnapshot:
        """Capture and deliver one coherent snapshot to every Host."""

        with self._command_lock:
            snapshot = self._capture_snapshot(force_revision=force_revision)
            for callback in tuple(self.on_snapshot):
                callback(snapshot)
            return snapshot

    def publish_configuration_change(self) -> ApplicationSnapshot:
        """Publish one accepted configuration generation to every Host."""

        return self._publish_snapshot(force_revision=True)
