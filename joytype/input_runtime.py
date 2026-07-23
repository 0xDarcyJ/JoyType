"""Process-owned input lifecycle and typed Logical Input batches.

``InputRuntime`` is the process-level owner of Device discovery, sessions,
Runtime Source generations, roster reconciliation, fair delivery, targeted
feedback and shutdown. Platform adapters and concrete Device sessions remain
implementation details behind its small typed interface.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterator

from .device import (
    DeviceAdapter,
    DeviceInfo,
    DeviceRuntimeStatus,
    DeviceSession,
    InputDeliveryMetrics,
    InputReadSettings,
)
from .state import Button, ControllerState, InputSourceEvent

log = logging.getLogger(__name__)

INPUT_RUNTIME_IDLE_POLL_S = 0.25
INPUT_RUNTIME_STABLE_BUTTON_SNAPSHOTS = 4


class LogicalInputKind(str, Enum):
    SOURCE_CONNECTED = "source-connected"
    CONTROL_PRESSED = "control-pressed"
    CONTROL_RELEASED = "control-released"
    SOURCE_DISCONNECTED = "source-disconnected"


class ForcedReleaseReason(str, Enum):
    SOURCE_DISCONNECTED = "source-disconnected"
    RUNTIME_SHUTDOWN = "runtime-shutdown"


class RuntimeSourceLifecycle(str, Enum):
    ONLINE = "online"
    OFFLINE = "offline"


class RuntimeSourceHealth(str, Enum):
    RESPONSIVE = "responsive"
    UNRESPONSIVE = "unresponsive"
    OFFLINE = "offline"


@dataclass(frozen=True, slots=True)
class LogicalInputEvent:
    source_id: str
    generation: int
    sequence: int
    monotonic_timestamp: float
    kind: LogicalInputKind
    control: str | None = None
    value: float | None = None
    forced_reason: ForcedReleaseReason | None = None


ContinuousValues = tuple[tuple[str, float], ...]


@dataclass(frozen=True, slots=True)
class RuntimeSourceSnapshot:
    source_id: str
    generation: int
    lifecycle: RuntimeSourceLifecycle
    health: RuntimeSourceHealth
    last_report_at: float | None
    health_changed_at: float | None
    last_sequence: int
    controls: frozenset[str]
    continuous_values: ContinuousValues


@dataclass(frozen=True, slots=True)
class InputBatch:
    revision: int
    discrete_events: tuple[LogicalInputEvent, ...]
    continuous_values: ContinuousValues
    source: RuntimeSourceSnapshot


class SingleSourceInputTracer:
    """Confirm one source's edges and publish one immutable batch per snapshot.

    Presses are immediate.  Releases must remain absent for the transition
    frame plus ``release_confirmation_frames`` additional frames.  A source
    disconnect bypasses confirmation and forces every held control up in the
    same returned batch.
    """

    def __init__(
        self,
        source_id: str,
        *,
        generation: int,
        release_confirmation_frames: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not source_id:
            raise ValueError("Runtime Source identity must not be empty")
        if generation < 1:
            raise ValueError("Runtime Source generation must be positive")
        if release_confirmation_frames < 0:
            raise ValueError("release confirmation must not be negative")
        self._source_id = source_id
        self._generation = generation
        self._release_confirmation_frames = release_confirmation_frames
        self._clock = clock
        self._revision = 0
        self._sequence = 0
        self._connected = False
        self._health = RuntimeSourceHealth.OFFLINE
        self._last_report_at: float | None = None
        self._health_changed_at: float | None = None
        self._confirmed_buttons: set[Button] = set()
        self._pending_releases: dict[Button, int] = {}
        self._continuous_values = self._continuous_from(ControllerState())

    @property
    def source_id(self) -> str:
        return self._source_id

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def health(self) -> RuntimeSourceHealth:
        return self._health

    @property
    def last_report_at(self) -> float | None:
        return self._last_report_at

    def ingest(
        self,
        state: ControllerState,
        *,
        observed_at: float | None = None,
    ) -> InputBatch:
        if state.source_id != self._source_id:
            raise ValueError(
                "Runtime Source snapshot does not match tracer identity: "
                f"{state.source_id!r} != {self._source_id!r}"
            )

        if observed_at is None:
            observed_at = self._clock()
        events: list[LogicalInputEvent] = []
        self._revision += 1

        if state.source_event is InputSourceEvent.DISCONNECTED:
            return self._disconnect_batch(
                observed_at,
                ForcedReleaseReason.SOURCE_DISCONNECTED,
            )

        if state.source_event is InputSourceEvent.HEARTBEAT:
            lifecycle = (
                RuntimeSourceLifecycle.ONLINE
                if self._connected
                else RuntimeSourceLifecycle.OFFLINE
            )
            return self._batch(events, lifecycle)

        self._last_report_at = observed_at
        if self._health is not RuntimeSourceHealth.RESPONSIVE:
            self._health = RuntimeSourceHealth.RESPONSIVE
            self._health_changed_at = observed_at

        if not self._connected:
            self._connected = True
            events.append(self._event(
                LogicalInputKind.SOURCE_CONNECTED,
                observed_at,
            ))
            # The initial snapshot establishes authoritative state but does
            # not invent a user press merely because a Control was already
            # held while the Device connected.
            self._confirmed_buttons = set(state.buttons)
            self._continuous_values = self._continuous_from(state)
            return self._batch(events, RuntimeSourceLifecycle.ONLINE)

        observed_buttons = set(state.buttons)
        for button in sorted(
            observed_buttons - self._confirmed_buttons,
            key=lambda item: item.value,
        ):
            self._confirmed_buttons.add(button)
            self._pending_releases.pop(button, None)
            events.append(self._event(
                LogicalInputKind.CONTROL_PRESSED,
                observed_at,
                control=button.value,
                value=1.0,
            ))

        for button in tuple(self._confirmed_buttons):
            if button in observed_buttons:
                self._pending_releases.pop(button, None)
                continue
            count = self._pending_releases.get(button, 0) + 1
            if count > self._release_confirmation_frames:
                self._pending_releases.pop(button, None)
                self._confirmed_buttons.remove(button)
                events.append(self._event(
                    LogicalInputKind.CONTROL_RELEASED,
                    observed_at,
                    control=button.value,
                    value=0.0,
                ))
            else:
                self._pending_releases[button] = count

        self._continuous_values = self._continuous_from(state)
        return self._batch(events, RuntimeSourceLifecycle.ONLINE)

    def mark_unresponsive(self, observed_at: float) -> InputBatch | None:
        """Publish an intermediate health state without retiring the Source."""

        if (
            not self._connected
            or self._health is not RuntimeSourceHealth.RESPONSIVE
        ):
            return None
        self._revision += 1
        self._health = RuntimeSourceHealth.UNRESPONSIVE
        self._health_changed_at = observed_at
        return self._batch([], RuntimeSourceLifecycle.ONLINE)

    def force_disconnect(
        self,
        reason: ForcedReleaseReason,
    ) -> InputBatch:
        """Force held Controls up and publish one coherent offline batch."""

        self._revision += 1
        return self._disconnect_batch(self._clock(), reason)

    def _disconnect_batch(
        self,
        observed_at: float,
        reason: ForcedReleaseReason,
    ) -> InputBatch:
        events: list[LogicalInputEvent] = []
        for button in sorted(self._confirmed_buttons, key=lambda item: item.value):
            events.append(self._event(
                LogicalInputKind.CONTROL_RELEASED,
                observed_at,
                control=button.value,
                value=0.0,
                forced_reason=reason,
            ))
        self._confirmed_buttons.clear()
        self._pending_releases.clear()
        if self._connected:
            events.append(self._event(
                LogicalInputKind.SOURCE_DISCONNECTED,
                observed_at,
            ))
        self._connected = False
        if self._health is not RuntimeSourceHealth.OFFLINE:
            self._health = RuntimeSourceHealth.OFFLINE
            self._health_changed_at = observed_at
        self._continuous_values = self._continuous_from(ControllerState())
        return self._batch(events, RuntimeSourceLifecycle.OFFLINE)

    def _event(
        self,
        kind: LogicalInputKind,
        observed_at: float,
        *,
        control: str | None = None,
        value: float | None = None,
        forced_reason: ForcedReleaseReason | None = None,
    ) -> LogicalInputEvent:
        self._sequence += 1
        return LogicalInputEvent(
            source_id=self._source_id,
            generation=self._generation,
            sequence=self._sequence,
            monotonic_timestamp=observed_at,
            kind=kind,
            control=control,
            value=value,
            forced_reason=forced_reason,
        )

    def _batch(
        self,
        events: list[LogicalInputEvent],
        lifecycle: RuntimeSourceLifecycle,
    ) -> InputBatch:
        source = RuntimeSourceSnapshot(
            source_id=self._source_id,
            generation=self._generation,
            lifecycle=lifecycle,
            health=self._health,
            last_report_at=self._last_report_at,
            health_changed_at=self._health_changed_at,
            last_sequence=self._sequence,
            controls=frozenset(button.value for button in self._confirmed_buttons),
            continuous_values=self._continuous_values,
        )
        return InputBatch(
            revision=self._revision,
            discrete_events=tuple(events),
            continuous_values=self._continuous_values,
            source=source,
        )

    @staticmethod
    def _continuous_from(state: ControllerState) -> ContinuousValues:
        return (
            ("LEFT_X", state.left.x),
            ("LEFT_Y", state.left.y),
            ("RIGHT_X", state.right.x),
            ("RIGHT_Y", state.right.y),
            ("ZL", state.zl),
            ("ZR", state.zr),
        )


@dataclass(frozen=True, slots=True)
class InputFeedbackCommand:
    source_id: str
    effect: str
    control: str | None = None
    strength: str = "medium"


@dataclass(frozen=True, slots=True)
class InputRuntimePolicy:
    reconcile_interval_s: float = 2.5
    steady_interval_s: float = 10.0
    sibling_steady_interval_s: float = 5.0
    stable_checks: int = 3
    keep_alive_s: float = 0.0
    unresponsive_after_s: float = 1.5

    def __post_init__(self) -> None:
        if self.reconcile_interval_s < 0:
            raise ValueError("reconcile interval must not be negative")
        if self.steady_interval_s < 0:
            raise ValueError("steady interval must not be negative")
        if self.sibling_steady_interval_s < 0:
            raise ValueError("sibling steady interval must not be negative")
        if self.stable_checks < 1:
            raise ValueError("stable checks must be positive")
        if self.keep_alive_s < 0:
            raise ValueError("keep-alive interval must not be negative")
        if self.unresponsive_after_s < 0:
            raise ValueError("unresponsive interval must not be negative")


@dataclass(frozen=True, slots=True)
class InputRuntimeSnapshot:
    revision: int = 0
    connected: bool = False
    device_name: str = ""
    controls: tuple[str, ...] = ()
    layout_id: str = ""
    capabilities: tuple[str, ...] = ()
    available_devices: tuple[DeviceInfo, ...] = ()
    devices: tuple[DeviceRuntimeStatus, ...] = ()
    sources: tuple[RuntimeSourceSnapshot, ...] = ()
    delivery: InputDeliveryMetrics | None = None
    reconnect_requested: bool = False


class InputRuntime:
    """Own all Runtime Sources behind one batch and command interface."""

    def __init__(
        self,
        adapter: DeviceAdapter,
        *,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._adapter = adapter
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions: dict[str, DeviceSession] = {}
        self._missing_roster_counts: dict[str, int] = {}
        self._reader_threads: dict[str, threading.Thread] = {}
        self._updates: queue.Queue[str | None] | None = None
        self._pending_lock = threading.Lock()
        self._pending_updates: dict[
            str,
            deque[tuple[ControllerState | None, BaseException | None]],
        ] = {}
        self._queued_sessions: set[str] = set()
        self._max_pending_depth = 0
        self._reading = False
        self._stop_reading = threading.Event()
        self._settings: InputReadSettings | None = None
        self._trace_enabled = os.environ.get("JOYTYPE_INPUT_TRACE") == "1"
        self._trace_received: dict[str, int] = {}
        self._trace_delivered: dict[str, int] = {}
        self._trace_last = time.perf_counter()
        self._tracers: dict[str, SingleSourceInputTracer] = {}
        self._generations: dict[str, int] = {}
        self._source_snapshots: dict[str, RuntimeSourceSnapshot] = {}
        self._available_devices: tuple[DeviceInfo, ...] = ()
        self._revision = 0
        self._snapshot = InputRuntimeSnapshot()
        self._reconnect_requested = False

    @property
    def snapshot(self) -> InputRuntimeSnapshot:
        with self._lock:
            return self._snapshot

    def connect(self) -> InputRuntimeSnapshot:
        """Discover and open every supported Device exposed by the adapter."""

        self.shutdown()
        try:
            available = tuple(self._adapter.discover())
        except Exception:
            available = ()
        with self._lock:
            self._available_devices = available
            self._reconnect_requested = False
        opened, errors = self._open_devices(available)
        if not opened:
            with self._lock:
                self._refresh_snapshot_locked()
            detail = "; ".join(errors)
            suffix = f" ({detail})" if detail else ""
            raise RuntimeError(f"No supported input device found{suffix}")
        with self._lock:
            self._sessions = dict(opened)
            self._missing_roster_counts.clear()
            self._max_pending_depth = 0
            self._stop_reading.clear()
            return self._refresh_snapshot_locked()

    def read_batches(
        self,
        settings: InputReadSettings,
        *,
        policy: InputRuntimePolicy = InputRuntimePolicy(),
    ) -> Iterator[InputBatch]:
        """Yield typed batches while owning reconciliation and keep-alive."""

        with self._lock:
            if self._reading:
                raise RuntimeError("InputRuntime is already reading")
            if not self._sessions:
                raise RuntimeError("InputRuntime is not connected")
            self._reading = True
            self._settings = settings
            self._updates = queue.Queue()
            sessions = tuple(self._sessions.items())
        for session_key, session in sessions:
            self._start_reader(session_key, session, settings)

        last_reconcile = float("-inf")
        reconcile_interval = policy.reconcile_interval_s
        stable_checks = 0
        last_keep_alive = self._clock()
        stream_error: BaseException | None = None
        try:
            while True:
                with self._lock:
                    if not self._sessions:
                        break
                    updates = self._updates
                if updates is None:
                    break
                try:
                    session_key = updates.get(timeout=INPUT_RUNTIME_IDLE_POLL_S)
                except queue.Empty:
                    session_key = None
                if session_key is None and self._stop_reading.is_set():
                    break

                now = self._clock()
                if now - last_reconcile >= reconcile_interval:
                    last_reconcile = now
                    changed, failed = self._reconcile()
                    if failed or changed:
                        stable_checks = 0
                        reconcile_interval = policy.reconcile_interval_s
                    else:
                        stable_checks += 1
                        if stable_checks >= policy.stable_checks:
                            with self._lock:
                                has_siblings = any(
                                    session.info.auto_open_siblings
                                    for session in self._sessions.values()
                                )
                            reconcile_interval = (
                                policy.sibling_steady_interval_s
                                if has_siblings
                                else policy.steady_interval_s
                            )
                if policy.keep_alive_s > 0 and (
                    now - last_keep_alive >= policy.keep_alive_s
                ):
                    last_keep_alive = now
                    self._keep_alive_sessions()

                if session_key is not None:
                    pending = self._take_pending_update(session_key)
                    if pending is not None:
                        state, error = pending
                        with self._lock:
                            session = self._sessions.get(session_key)
                        if session is not None:
                            if state is None:
                                if error is not None:
                                    for health_batch in self._health_transitions(
                                        now,
                                        policy.unresponsive_after_s,
                                    ):
                                        yield health_batch
                                remaining = self._retire_session(
                                    session_key,
                                    session,
                                )
                                batch = self._ingest_state(
                                    session,
                                    ControllerState(
                                        source_id=session.info.id,
                                        source_event=InputSourceEvent.DISCONNECTED,
                                    ),
                                    observed_at=now,
                                )
                                if batch is not None:
                                    yield batch
                                if error is not None:
                                    log.warning(
                                        "Input device %s stopped; %d other "
                                        "device(s) remain active: %s",
                                        session.info.display_name,
                                        remaining,
                                        error,
                                    )
                                    if not remaining:
                                        stream_error = error
                                if not remaining:
                                    break
                            elif state.source_event is not InputSourceEvent.HEARTBEAT:
                                source_id = state.source_id or session.info.id
                                batch = self._ingest_state(
                                    session,
                                    ControllerState(
                                        buttons=state.buttons,
                                        left=state.left,
                                        right=state.right,
                                        zl=state.zl,
                                        zr=state.zr,
                                        battery=state.battery,
                                        charging=state.charging,
                                        source_id=source_id,
                                        source_event=state.source_event,
                                    ),
                                    observed_at=now,
                                )
                                if batch is not None:
                                    yield batch

                for health_batch in self._health_transitions(
                    now,
                    policy.unresponsive_after_s,
                ):
                    yield health_batch
        finally:
            self._stop_and_close_sessions()
            with self._lock:
                self._reading = False
                self._settings = None
                self._updates = None
            with self._pending_lock:
                self._pending_updates.clear()
                self._queued_sessions.clear()
        if stream_error is not None:
            raise stream_error

    def play_feedback(self, command: InputFeedbackCommand) -> None:
        """Route feedback only to the command's originating Runtime Source."""

        with self._lock:
            session = next(
                (
                    item
                    for item in self._sessions.values()
                    if item.info.id == command.source_id
                ),
                None,
            )
        if session is None:
            raise RuntimeError(
                f"Runtime Source is not active: {command.source_id}"
            )
        if (
            command.control is not None
            and command.control not in session.info.controls
        ):
            raise ValueError(
                f"Control is not owned by Runtime Source: {command.control}"
            )
        if command.effect not in session.info.capabilities:
            raise ValueError(
                f"Feedback effect is not supported: {command.effect}"
            )
        session.play_feedback(
            command.effect,
            command.control,
            command.strength,
        )

    def request_stop(self) -> None:
        """Wake the active stream so its owner can perform ordered shutdown."""

        with self._lock:
            sessions = tuple(self._sessions.values())
            updates = self._updates
            self._stop_reading.set()
        if updates is not None:
            updates.put(None)
        for session in sessions:
            try:
                session.request_stop()
            except Exception:
                log.debug("InputRuntime stop request failed", exc_info=True)

    def shutdown(self) -> tuple[InputBatch, ...]:
        """Close native input and return immediate forced-release batches."""

        batches = self._force_disconnects(
            ForcedReleaseReason.RUNTIME_SHUTDOWN,
        )
        self._stop_and_close_sessions()
        return batches

    def _ingest_state(
        self,
        session: DeviceSession,
        state: ControllerState,
        *,
        observed_at: float,
    ) -> InputBatch | None:
        source_id = state.source_id or session.info.id
        tracer = self._tracers.get(source_id)
        if state.source_event is InputSourceEvent.DISCONNECTED:
            if tracer is None or not tracer.connected:
                return None
        elif tracer is None or not tracer.connected:
            generation = self._generations.get(source_id, 0) + 1
            self._generations[source_id] = generation
            tracer = SingleSourceInputTracer(
                source_id,
                generation=generation,
                clock=self._clock,
            )
            self._tracers[source_id] = tracer
        assert tracer is not None
        previous_health = tracer.health
        batch = tracer.ingest(
            ControllerState(
                buttons=state.buttons,
                left=state.left,
                right=state.right,
                zl=state.zl,
                zr=state.zr,
                battery=state.battery,
                charging=state.charging,
                source_id=source_id,
                source_event=state.source_event,
            ),
            observed_at=observed_at,
        )
        self._publish_batch_with_health_log(batch, previous_health)
        return batch

    def _health_transitions(
        self,
        observed_at: float,
        unresponsive_after_s: float,
    ) -> tuple[InputBatch, ...]:
        if unresponsive_after_s <= 0:
            return ()
        with self._lock:
            tracers = tuple(self._tracers.values())
        batches: list[InputBatch] = []
        for tracer in tracers:
            last_report_at = tracer.last_report_at
            if (
                not tracer.connected
                or last_report_at is None
                or observed_at - last_report_at < unresponsive_after_s
            ):
                continue
            previous_health = tracer.health
            batch = tracer.mark_unresponsive(observed_at)
            if batch is None:
                continue
            batches.append(batch)
            self._publish_batch_with_health_log(batch, previous_health)
        return tuple(batches)

    def _publish_batch_with_health_log(
        self,
        batch: InputBatch,
        previous_health: RuntimeSourceHealth,
    ) -> None:
        self._publish_batch(batch)
        self._log_health_transition(previous_health, batch.source)

    def _publish_batch(self, batch: InputBatch) -> None:
        with self._lock:
            self._source_snapshots[batch.source.source_id] = batch.source
            self._refresh_snapshot_locked()

    @staticmethod
    def _log_health_transition(
        previous: RuntimeSourceHealth,
        source: RuntimeSourceSnapshot,
    ) -> None:
        if source.health is previous:
            return
        log.info(
            "Runtime Source health source=%s generation=%d from=%s to=%s "
            "health_at=%.6f last_report_at=%s",
            source.source_id,
            source.generation,
            previous.value,
            source.health.value,
            source.health_changed_at or 0.0,
            (
                f"{source.last_report_at:.6f}"
                if source.last_report_at is not None
                else "none"
            ),
        )

    def _reconcile(self) -> tuple[bool, bool]:
        try:
            available = tuple(self._adapter.discover())
        except Exception:
            return False, True
        with self._lock:
            changed = available != self._available_devices
            self._available_devices = available

        with self._lock:
            active_ids = set(self._sessions)
        available_ids = {
            device.canonical_physical_id
            for device in available
            if device.canonical_physical_id
        }
        missing_ids: list[str] = []
        with self._lock:
            for physical_id in active_ids:
                if physical_id in available_ids:
                    self._missing_roster_counts.pop(physical_id, None)
                    continue
                count = self._missing_roster_counts.get(physical_id, 0) + 1
                self._missing_roster_counts[physical_id] = count
                if count >= 2:
                    missing_ids.append(physical_id)
            missing_sessions = tuple(
                self._sessions[physical_id]
                for physical_id in missing_ids
                if physical_id in self._sessions
            )
        for session in missing_sessions:
            try:
                session.request_stop()
            except Exception:
                log.debug("InputRuntime roster stop failed", exc_info=True)

        added_ids = available_ids - active_ids
        if added_ids:
            additions = [
                device
                for device in available
                if device.canonical_physical_id in added_ids
            ]
            opened, errors = self._open_devices(additions)
            self._add_sessions(opened)
            if errors:
                return changed, True

        with self._lock:
            self._refresh_snapshot_locked()
        return changed, False

    def _force_disconnects(
        self,
        reason: ForcedReleaseReason,
    ) -> tuple[InputBatch, ...]:
        batches: list[InputBatch] = []
        with self._lock:
            connected = tuple(
                (source_id, tracer)
                for source_id, tracer in self._tracers.items()
                if tracer.connected
            )
        for _source_id, tracer in connected:
            previous_health = tracer.health
            batch = tracer.force_disconnect(reason)
            batches.append(batch)
            self._publish_batch_with_health_log(batch, previous_health)
        return tuple(batches)

    def _open_devices(
        self,
        devices: tuple[DeviceInfo, ...] | list[DeviceInfo],
    ) -> tuple[list[tuple[str, DeviceSession]], list[str]]:
        opened: list[tuple[str, DeviceSession]] = []
        errors: list[str] = []
        seen: set[str] = set()
        for device in devices:
            physical_id = device.canonical_physical_id
            if physical_id in seen:
                continue
            seen.add(physical_id)
            try:
                opened.append((physical_id, self._adapter.open(device.id)))
            except Exception as exc:  # isolate one unavailable physical Device
                errors.append(f"{device.display_name}: {exc}")
        return opened, errors

    def _add_sessions(
        self,
        opened: list[tuple[str, DeviceSession]],
    ) -> None:
        to_start: list[tuple[str, DeviceSession]] = []
        to_close: list[DeviceSession] = []
        with self._lock:
            for physical_id, session in opened:
                if physical_id in self._sessions:
                    to_close.append(session)
                    continue
                self._sessions[physical_id] = session
                self._missing_roster_counts.pop(physical_id, None)
                if self._reading and self._settings is not None:
                    to_start.append((physical_id, session))
            self._refresh_snapshot_locked()
        for session in to_close:
            try:
                session.close()
            except Exception:
                log.debug("duplicate input session close failed", exc_info=True)
        with self._lock:
            settings = self._settings
        for physical_id, session in to_start:
            self._start_reader(physical_id, session, settings)

    def _start_reader(
        self,
        session_key: str,
        session: DeviceSession,
        settings: InputReadSettings | None,
    ) -> None:
        if settings is None:
            return

        def pump() -> None:
            error: BaseException | None = None
            try:
                for state in session.read_states(settings):
                    if self._stop_reading.is_set():
                        break
                    self._enqueue_update(session_key, state, None)
            except BaseException as exc:  # forwarded to the runtime owner
                error = exc
            finally:
                self._enqueue_update(session_key, None, error)

        thread = threading.Thread(
            target=pump,
            name=f"input-runtime-device-{session_key}",
            daemon=True,
        )
        with self._lock:
            if self._stop_reading.is_set():
                return
            self._reader_threads[session_key] = thread
        thread.start()

    def _enqueue_update(
        self,
        session_key: str,
        state: ControllerState | None,
        error: BaseException | None,
    ) -> None:
        with self._lock:
            updates = self._updates
        if updates is None:
            return
        should_signal = False
        trace_payload = None
        with self._pending_lock:
            pending = self._pending_updates.setdefault(session_key, deque())
            if self._trace_enabled:
                self._trace_received[session_key] = (
                    self._trace_received.get(session_key, 0) + 1
                )
            if state is not None and error is None:
                if pending:
                    tail_state, tail_error = pending[-1]
                    if (
                        tail_state is not None
                        and tail_error is None
                        and (
                            tail_state.source_event is not state.source_event
                            or tail_state.buttons != state.buttons
                        )
                    ):
                        # Preserve the latest pre-transition sample, but discard
                        # older copies that carry the same buttons/event. The
                        # new state still produces its edge without growing a
                        # full stable tail by one more pending snapshot.
                        redundant_start = len(pending) - 1
                        while redundant_start > 0:
                            prior_state, prior_error = pending[
                                redundant_start - 1
                            ]
                            if (
                                prior_state is None
                                or prior_error is not None
                                or prior_state.source_event
                                is not tail_state.source_event
                                or prior_state.buttons != tail_state.buttons
                            ):
                                break
                            redundant_start -= 1
                        if redundant_start < len(pending) - 1:
                            redundant_count = (
                                len(pending) - 1 - redundant_start
                            )
                            for _ in range(redundant_count):
                                del pending[redundant_start]
                stable_tail = 0
                for queued_state, queued_error in reversed(pending):
                    if queued_state is None or queued_error is not None:
                        break
                    if (
                        queued_state.source_event is not state.source_event
                        or queued_state.buttons != state.buttons
                    ):
                        break
                    stable_tail += 1
                if stable_tail >= INPUT_RUNTIME_STABLE_BUTTON_SNAPSHOTS:
                    pending[-1] = (state, None)
                else:
                    pending.append((state, None))
            else:
                pending.append((state, error))
            pending_depth = sum(
                1
                for items in self._pending_updates.values()
                for queued_state, _queued_error in items
                if queued_state is not None
            )
            self._max_pending_depth = max(self._max_pending_depth, pending_depth)
            if session_key not in self._queued_sessions:
                self._queued_sessions.add(session_key)
                should_signal = True
            if self._trace_enabled:
                now = time.perf_counter()
                if now - self._trace_last >= 1.0:
                    trace_payload = (
                        dict(self._trace_received),
                        dict(self._trace_delivered),
                        {
                            key: len(items)
                            for key, items in self._pending_updates.items()
                        },
                    )
                    self._trace_received.clear()
                    self._trace_delivered.clear()
                    self._trace_last = now
        if should_signal:
            updates.put(session_key)
        if trace_payload is not None:
            received, delivered, pending_sizes = trace_payload
            log.info(
                "input trace received=%s delivered=%s pending=%s",
                received,
                delivered,
                pending_sizes,
            )

    def _take_pending_update(
        self,
        session_key: str,
    ) -> tuple[ControllerState | None, BaseException | None] | None:
        with self._lock:
            updates = self._updates
        resignal = False
        with self._pending_lock:
            pending = self._pending_updates.get(session_key)
            if not pending:
                self._queued_sessions.discard(session_key)
                return None
            item = pending.popleft()
            if self._trace_enabled:
                self._trace_delivered[session_key] = (
                    self._trace_delivered.get(session_key, 0) + 1
                )
            if pending:
                resignal = True
            else:
                self._pending_updates.pop(session_key, None)
                self._queued_sessions.discard(session_key)
        if resignal and updates is not None:
            updates.put(session_key)
        return item

    def _retire_session(
        self,
        session_key: str,
        session: DeviceSession,
    ) -> int:
        with self._lock:
            if self._sessions.get(session_key) is session:
                self._sessions.pop(session_key, None)
                self._missing_roster_counts.pop(session_key, None)
            self._reader_threads.pop(session_key, None)
        try:
            session.close()
        except Exception:
            log.debug("finished input device close failed", exc_info=True)
        with self._lock:
            self._refresh_snapshot_locked()
            return len(self._sessions)

    def _keep_alive_sessions(self) -> None:
        with self._lock:
            sessions = tuple(self._sessions.values())
        for session in sessions:
            try:
                session.keep_alive()
            except Exception:
                log.debug("InputRuntime keep-alive failed", exc_info=True)

    def _join_reader_threads(self, timeout_s: float = 1.0) -> None:
        with self._lock:
            threads = tuple(self._reader_threads.values())
        current = threading.current_thread()
        for thread in threads:
            if thread is not current:
                thread.join(timeout=timeout_s)

    def _stop_and_close_sessions(self) -> None:
        self.request_stop()
        self._join_reader_threads()
        with self._lock:
            sessions = tuple(self._sessions.items())
        for session_key, session in sessions:
            self._retire_session(session_key, session)

    def _refresh_snapshot_locked(self) -> InputRuntimeSnapshot:
        sessions = tuple(self._sessions.values())
        if not sessions:
            devices: tuple[DeviceRuntimeStatus, ...] = ()
            name = ""
            controls: tuple[str, ...] = ()
            layout_id = ""
            capabilities: tuple[str, ...] = ()
            delivery = None
        else:
            statuses: list[DeviceRuntimeStatus] = []
            for session in sessions:
                try:
                    statuses.extend(session.device_statuses())
                except Exception:
                    log.debug("InputRuntime device status failed", exc_info=True)
            devices = tuple(statuses) or self._snapshot.devices
            name = " + ".join(session.info.display_name for session in sessions)
            controls = tuple(dict.fromkeys(
                control
                for session in sessions
                for control in session.info.controls
            ))
            layout_ids = {session.info.layout_id for session in sessions}
            layout_id = next(iter(layout_ids)) if len(layout_ids) == 1 else ""
            capabilities = tuple(dict.fromkeys(
                capability
                for session in sessions
                for capability in session.info.capabilities
            ))
            with self._pending_lock:
                delivery = InputDeliveryMetrics(
                    pending_depth=sum(
                        1
                        for items in self._pending_updates.values()
                        for queued_state, _queued_error in items
                        if queued_state is not None
                    ),
                    max_pending_depth=self._max_pending_depth,
                )
        self._revision += 1
        self._snapshot = InputRuntimeSnapshot(
            revision=self._revision,
            connected=bool(devices),
            device_name=name,
            controls=controls,
            layout_id=layout_id,
            capabilities=capabilities,
            available_devices=self._available_devices,
            devices=devices,
            sources=tuple(
                self._source_snapshots[source_id]
                for source_id in sorted(self._source_snapshots)
            ),
            delivery=delivery,
            reconnect_requested=self._reconnect_requested,
        )
        return self._snapshot
