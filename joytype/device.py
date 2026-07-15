"""Device adapter seam for input hardware."""

from __future__ import annotations

import hashlib
import importlib
import logging
import os
import queue
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Iterator, Protocol

from . import hid_reader
from .state import Button, ControllerState, InputSourceEvent, StickState

log = logging.getLogger(__name__)

HAPTIC_CLICK = "haptic.click"
COMPOSITE_IDLE_POLL_S = 0.25
# Binder deliberately confirms a release across four consecutive snapshots
# (the transition frame plus three debounce frames).  Keep that many samples
# from each stable button state while coalescing newer analog-only reports.
# This prevents a high-rate stick source from building an unbounded shared FIFO
# without losing short button presses or confirmed releases.
COMPOSITE_STABLE_BUTTON_SNAPSHOTS = 4


@dataclass(frozen=True)
class DeviceInfo:
    id: str
    display_name: str
    adapter_name: str
    layout_id: str
    controls: tuple[str, ...]
    capabilities: tuple[str, ...] = ()
    battery: int = -1
    charging: bool = False
    # Several selectable profiles may refer to the same physical controller.
    physical_id: str = ""
    # Automatic open() consumes all sibling devices exposed by this adapter.
    auto_open_siblings: bool = False

    @property
    def canonical_physical_id(self) -> str:
        return self.physical_id or self.id


@dataclass(frozen=True)
class DeviceRuntimeStatus:
    id: str
    display_name: str
    layout_id: str
    battery: int = -1
    charging: bool = False
    controls: tuple[str, ...] = ()
    physical_id: str = ""

    @property
    def canonical_physical_id(self) -> str:
        return self.physical_id or self.id


@dataclass(frozen=True)
class InputReadSettings:
    deadzone: float = 0.15
    curve: str = "exponential"


class DeviceSession(Protocol):
    info: DeviceInfo

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        ...

    def keep_alive(self) -> None:
        ...

    def device_statuses(self) -> tuple[DeviceRuntimeStatus, ...]:
        ...

    def play_feedback(
        self,
        effect: str,
        control: str | None = None,
        strength: str = "medium",
    ) -> None:
        ...

    def close(self) -> None:
        ...


class DeviceAdapter(Protocol):
    name: str

    def discover(self) -> list[DeviceInfo]:
        ...

    def open(self, device_id: str | None = None) -> DeviceSession:
        ...


JOYCON_L_CONTROLS = tuple(
    btn.value
    for btn in (
        Button.MINUS,
        Button.L3,
        Button.CAPTURE,
        Button.UP,
        Button.DOWN,
        Button.LEFT,
        Button.RIGHT,
        Button.LEFT_SL,
        Button.LEFT_SR,
        Button.L,
        Button.ZL,
    )
)

JOYCON_R_CONTROLS = tuple(
    btn.value
    for btn in (
        Button.A,
        Button.B,
        Button.X,
        Button.Y,
        Button.PLUS,
        Button.R3,
        Button.HOME,
        Button.RIGHT_SL,
        Button.RIGHT_SR,
        Button.R,
        Button.ZR,
    )
)


class JoyConHidSession:
    def __init__(
        self,
        device,
        product_id: int,
        info: DeviceInfo,
        *,
        allow_initial_silence: bool = False,
    ) -> None:
        self._device = device
        self._product_id = product_id
        self.info = info
        self._allow_initial_silence = bool(allow_initial_silence)
        self._latest_battery = info.battery
        self._latest_charging = info.charging
        self._stop_reading = threading.Event()

    def set_nonblocking(self, value: bool) -> None:
        self._device.set_nonblocking(value)

    def request_stop(self) -> None:
        self._stop_reading.set()

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        source = hid_reader.read_states(
            self._device,
            report_len=hid_reader.report_length_for(self._product_id),
            product_id=self._product_id,
            deadzone=settings.deadzone,
            curve=settings.curve,
            should_stop=self._stop_reading.is_set,
            valid_report_timeout_s=(
                None
                if self._allow_initial_silence
                else (
                    hid_reader.MACOS_INITIAL_REPORT_TIMEOUT_S
                    if sys.platform == "darwin"
                    else hid_reader.INITIAL_REPORT_TIMEOUT_S
                )
            ),
            silent_disconnect_timeout_s=(
                None
                if sys.platform == "darwin"
                else hid_reader.SILENT_DISCONNECT_TIMEOUT_S
            ),
        )
        while not self._stop_reading.is_set():
            try:
                state = next(source)
            except StopIteration:
                return
            if self._stop_reading.is_set():
                return
            self._latest_battery = state.battery
            self._latest_charging = state.charging
            yield state

    def keep_alive(self) -> None:
        hid_reader.send_keep_alive(self._device)

    def device_statuses(self) -> tuple[DeviceRuntimeStatus, ...]:
        return (
            DeviceRuntimeStatus(
                id=self.info.id,
                display_name=self.info.display_name,
                layout_id=self.info.layout_id,
                battery=self._latest_battery,
                charging=self._latest_charging,
                controls=self.info.controls,
                physical_id=self.info.canonical_physical_id,
            ),
        )

    def play_feedback(
        self,
        effect: str,
        control: str | None = None,
        strength: str = "medium",
    ) -> None:
        """Play device feedback.

        ``control`` is accepted for the generic DeviceSession contract, but
        Joy-Con click feedback is whole-device rumble, so it is not used yet.
        """
        if effect != HAPTIC_CLICK:
            raise ValueError(f"Unsupported feedback effect: {effect}")
        hid_reader.send_rumble_click(self._device, strength=strength)

    def close(self) -> None:
        self.request_stop()
        self._device.close()


class CompositeDeviceSession:
    def __init__(
        self,
        sessions: list[DeviceSession],
        *,
        adapter_name: str | None = None,
        auto_open_siblings: bool | None = None,
    ) -> None:
        if not sessions:
            raise ValueError("CompositeDeviceSession requires at least one session")
        self._sessions = list(sessions)
        for session in self._sessions:
            set_nonblocking = getattr(session, "set_nonblocking", None)
            if callable(set_nonblocking):
                set_nonblocking(True)
        self._adapter_name_override = adapter_name
        self._auto_open_siblings_override = auto_open_siblings
        self.info = self._merged_info_with_overrides(tuple(self._sessions))
        self._state_lock = threading.Lock()
        self._active_indices = set(range(len(self._sessions)))
        self._closed_indices: set[int] = set()
        self._retiring_indices: set[int] = set()
        self._missing_roster_counts: dict[str, int] = {}
        self._stop_reading = threading.Event()
        self._thread_lock = threading.Lock()
        self._threads: dict[int, threading.Thread] = {}
        self._updates: queue.Queue[
            int
        ] | None = None
        self._pending_lock = threading.Lock()
        self._pending_updates: dict[
            int,
            deque[tuple[ControllerState | None, BaseException | None]],
        ] = {}
        self._queued_indices: set[int] = set()
        self._trace_enabled = os.environ.get("JOYTYPE_INPUT_TRACE") == "1"
        self._trace_received: dict[int, int] = {}
        self._trace_delivered: dict[int, int] = {}
        self._trace_last = time.perf_counter()
        self._settings: InputReadSettings | None = None

    @staticmethod
    def _merge_info(sessions: tuple[DeviceSession, ...]) -> DeviceInfo:
        controls: list[str] = []
        capabilities: list[str] = []
        for session in sessions:
            for control in session.info.controls:
                if control not in controls:
                    controls.append(control)
            for capability in session.info.capabilities:
                if capability not in capabilities:
                    capabilities.append(capability)
        layout_ids = {session.info.layout_id for session in sessions}
        layout_id = next(iter(layout_ids)) if len(layout_ids) == 1 else ""
        return DeviceInfo(
            id="+".join(session.info.id for session in sessions),
            display_name=" + ".join(session.info.display_name for session in sessions),
            adapter_name=sessions[0].info.adapter_name,
            layout_id=layout_id,
            controls=tuple(controls),
            capabilities=tuple(capabilities),
            physical_id="+".join(
                session.info.canonical_physical_id
                for session in sessions
            ),
            auto_open_siblings=all(
                session.info.auto_open_siblings for session in sessions
            ),
        )

    def _merged_info_with_overrides(
        self,
        sessions: tuple[DeviceSession, ...],
    ) -> DeviceInfo:
        info = self._merge_info(sessions)
        if (
            self._adapter_name_override is not None
            or self._auto_open_siblings_override is not None
        ):
            info = replace(
                info,
                adapter_name=self._adapter_name_override or info.adapter_name,
                auto_open_siblings=(
                    info.auto_open_siblings
                    if self._auto_open_siblings_override is None
                    else self._auto_open_siblings_override
                ),
            )
        return info

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        if self._stop_reading.is_set():
            return
        with self._thread_lock:
            if self._stop_reading.is_set():
                return
            self._updates = queue.Queue()
            self._settings = settings
            initial = list(enumerate(self._sessions))
        for index, session in initial:
            self._start_reader(index, session)

        try:
            while True:
                with self._state_lock:
                    if not self._active_indices:
                        return
                updates = self._updates
                if updates is None:
                    return
                try:
                    index = updates.get(timeout=COMPOSITE_IDLE_POLL_S)
                except queue.Empty:
                    yield ControllerState(source_event=InputSourceEvent.HEARTBEAT)
                    continue
                if self._stop_reading.is_set():
                    return
                pending = self._take_pending_update(index)
                if pending is None:
                    continue
                state, error = pending
                if state is None:
                    with self._state_lock:
                        self._active_indices.discard(index)
                        active = len(self._active_indices)
                        active_sessions = tuple(
                            self._sessions[item]
                            for item in sorted(self._active_indices)
                        )
                    if active_sessions:
                        self.info = self._merged_info_with_overrides(active_sessions)
                    try:
                        self._sessions[index].close()
                    except Exception:
                        log.debug("finished input device close failed", exc_info=True)
                    finally:
                        with self._state_lock:
                            self._closed_indices.add(index)
                            self._retiring_indices.discard(index)
                            physical_id = (
                                self._sessions[index].info.canonical_physical_id
                            )
                            self._missing_roster_counts.pop(physical_id, None)
                    if error is not None:
                        log.warning(
                            "Input device %s stopped; %d other device(s) remain active: %s",
                            self._sessions[index].info.display_name,
                            active,
                            error,
                        )
                    if not self._stop_reading.is_set():
                        yield ControllerState(
                            source_id=self._sessions[index].info.id,
                            source_event=InputSourceEvent.DISCONNECTED,
                        )
                    if error is not None and not active:
                        raise ConnectionError(
                            f"Composite device read failed: {error}"
                        ) from error
                    if not active:
                        return
                    continue
                source_id = state.source_id or self._sessions[index].info.id
                yield replace(state, source_id=source_id)
        finally:
            self.request_stop()
            self._join_reader_threads()
            with self._thread_lock:
                self._updates = None
                self._settings = None
            with self._pending_lock:
                self._pending_updates.clear()
                self._queued_indices.clear()

    def _enqueue_update(
        self,
        index: int,
        state: ControllerState | None,
        error: BaseException | None,
    ) -> None:
        """Queue one fair per-device update, coalescing analog-only backlog.

        Only one source token may occupy the shared queue at a time.  After the
        consumer takes one item, a still-pending source is placed at the tail,
        so a continuously moving R cannot starve L or IINE.  Within a source,
        four snapshots are retained for each stable button set; later reports
        with the same buttons replace the newest analog sample.  Button state
        transitions and terminal events are always appended.
        """
        updates = self._updates
        if updates is None:
            return
        should_signal = False
        trace_payload = None
        with self._pending_lock:
            pending = self._pending_updates.setdefault(index, deque())
            if self._trace_enabled:
                self._trace_received[index] = (
                    self._trace_received.get(index, 0) + 1
                )
            if state is not None and error is None:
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
                if stable_tail >= COMPOSITE_STABLE_BUTTON_SNAPSHOTS:
                    pending[-1] = (state, None)
                else:
                    pending.append((state, None))
            else:
                pending.append((state, error))
            if index not in self._queued_indices:
                self._queued_indices.add(index)
                should_signal = True
            if self._trace_enabled:
                now = time.perf_counter()
                if now - self._trace_last >= 1.0:
                    trace_payload = (
                        dict(self._trace_received),
                        dict(self._trace_delivered),
                        {
                            item: len(items)
                            for item, items in self._pending_updates.items()
                        },
                    )
                    self._trace_received.clear()
                    self._trace_delivered.clear()
                    self._trace_last = now
        if should_signal:
            updates.put(index)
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
        index: int,
    ) -> tuple[ControllerState | None, BaseException | None] | None:
        updates = self._updates
        resignal = False
        with self._pending_lock:
            pending = self._pending_updates.get(index)
            if not pending:
                self._queued_indices.discard(index)
                return None
            item = pending.popleft()
            if self._trace_enabled:
                self._trace_delivered[index] = (
                    self._trace_delivered.get(index, 0) + 1
                )
            if pending:
                resignal = True
            else:
                self._pending_updates.pop(index, None)
                self._queued_indices.discard(index)
        if resignal and updates is not None:
            # Keep the source marked as queued and move its token to the shared
            # tail.  Other devices therefore get a turn before its next frame.
            updates.put(index)
        return item

    def _start_reader(self, index: int, session: DeviceSession) -> None:
        def pump() -> None:
            error: BaseException | None = None
            try:
                settings = self._settings
                if settings is None:
                    return
                for state in session.read_states(settings):
                    if self._stop_reading.is_set():
                        break
                    if self._updates is None:
                        break
                    self._enqueue_update(index, state, None)
            except BaseException as exc:  # noqa: BLE001 - forwarded on reader thread
                error = exc
            finally:
                if self._updates is not None:
                    self._enqueue_update(index, None, error)

        thread = threading.Thread(
            target=pump,
            name=f"input-platform-device-{index}",
            daemon=True,
        )
        with self._thread_lock:
            if self._stop_reading.is_set():
                return
            self._threads[index] = thread
        thread.start()

    def add_sessions(self, sessions: list[DeviceSession]) -> None:
        """Attach newly discovered devices without interrupting active input."""
        prepared: list[DeviceSession] = []
        try:
            for session in sessions:
                set_nonblocking = getattr(session, "set_nonblocking", None)
                if callable(set_nonblocking):
                    set_nonblocking(True)
                prepared.append(session)
        except Exception:
            for session in sessions:
                try:
                    session.close()
                except Exception:
                    pass
            raise
        if not prepared:
            return
        with self._thread_lock:
            if self._stop_reading.is_set():
                for session in prepared:
                    try:
                        session.close()
                    except Exception:
                        pass
                raise RuntimeError("Composite device session is stopping")
            with self._state_lock:
                reusable = sorted(self._closed_indices)
            assigned: list[tuple[int, DeviceSession]] = []
            for session in prepared:
                if reusable:
                    index = reusable.pop(0)
                    self._sessions[index] = session
                else:
                    index = len(self._sessions)
                    self._sessions.append(session)
                assigned.append((index, session))
            reading = self._updates is not None and self._settings is not None
            with self._state_lock:
                for index, _session in assigned:
                    self._closed_indices.discard(index)
                    self._retiring_indices.discard(index)
                    physical_id = (
                        self._sessions[index].info.canonical_physical_id
                    )
                    self._missing_roster_counts.pop(physical_id, None)
                    self._active_indices.add(index)
        with self._state_lock:
            active_sessions = tuple(
                self._sessions[item] for item in sorted(self._active_indices)
            )
        self.info = self._merged_info_with_overrides(active_sessions)
        for index, session in assigned:
            if reading:
                self._start_reader(index, session)

    def remove_missing_devices(self, available_physical_ids: set[str]) -> int:
        """Retire absent children without interrupting healthy input sources."""
        with self._state_lock:
            missing_indices: list[int] = []
            for index in sorted(self._active_indices):
                physical_id = (
                    self._sessions[index].info.canonical_physical_id
                )
                if physical_id in available_physical_ids:
                    self._missing_roster_counts.pop(physical_id, None)
                    continue
                count = self._missing_roster_counts.get(physical_id, 0) + 1
                self._missing_roster_counts[physical_id] = count
                if index not in self._retiring_indices and count >= 2:
                    missing_indices.append(index)
            self._retiring_indices.update(missing_indices)
        for index in missing_indices:
            session = self._sessions[index]
            request_stop = getattr(session, "request_stop", None)
            if callable(request_stop):
                request_stop()
        return len(missing_indices)

    def device_statuses(self) -> tuple[DeviceRuntimeStatus, ...]:
        statuses: list[DeviceRuntimeStatus] = []
        with self._state_lock:
            active_indices = tuple(sorted(self._active_indices))
        for index in active_indices:
            session = self._sessions[index]
            statuses.extend(session.device_statuses())
        return tuple(statuses)

    def keep_alive(self) -> None:
        with self._state_lock:
            active_indices = tuple(sorted(self._active_indices))
        for index in active_indices:
            self._sessions[index].keep_alive()

    def request_stop(self) -> None:
        with self._thread_lock:
            self._stop_reading.set()
            updates = self._updates
            with self._state_lock:
                active_indices = tuple(sorted(self._active_indices))
        if updates is not None:
            updates.put(-1)
        for index in active_indices:
            session = self._sessions[index]
            request_stop = getattr(session, "request_stop", None)
            if callable(request_stop):
                request_stop()

    def _join_reader_threads(self, timeout_s: float = 1.0) -> None:
        with self._thread_lock:
            threads = tuple(self._threads.values())
        current = threading.current_thread()
        for thread in threads:
            if thread is current:
                continue
            thread.join(timeout=timeout_s)

    def play_feedback(
        self,
        effect: str,
        control: str | None = None,
        strength: str = "medium",
    ) -> None:
        with self._state_lock:
            active_indices = tuple(sorted(self._active_indices))
        for index in active_indices:
            session = self._sessions[index]
            if control is not None and control not in session.info.controls:
                continue
            if effect not in session.info.capabilities:
                continue
            session.play_feedback(effect, control, strength)

    def play_feedback_for_source(
        self,
        source_id: str,
        effect: str,
        control: str | None = None,
        strength: str = "medium",
    ) -> None:
        with self._state_lock:
            active_indices = tuple(sorted(self._active_indices))
        for index in active_indices:
            session = self._sessions[index]
            routed_feedback = getattr(session, "play_feedback_for_source", None)
            if callable(routed_feedback):
                routed_feedback(source_id, effect, control, strength)
                continue
            if session.info.id != source_id:
                continue
            if control is not None and control not in session.info.controls:
                return
            if effect not in session.info.capabilities:
                return
            session.play_feedback(effect, control, strength)
            return

    def close(self) -> None:
        self.request_stop()
        self._join_reader_threads()
        first_error: Exception | None = None
        with self._state_lock:
            close_indices = tuple(
                index
                for index in range(len(self._sessions))
                if index not in self._closed_indices
            )
        for index in close_indices:
            session = self._sessions[index]
            try:
                session.close()
            except Exception as exc:  # noqa: BLE001 - close every child
                if first_error is None:
                    first_error = exc
            finally:
                with self._state_lock:
                    self._closed_indices.add(index)
        if first_error is not None:
            raise first_error


class JoyConHidAdapter:
    name = "joycon-hid"

    @staticmethod
    def info_for_product(product_id: int, device_id: str) -> DeviceInfo:
        if product_id == hid_reader.JOYCON_L_PRODUCT_ID:
            layout_id = "joycon-l"
            controls = JOYCON_L_CONTROLS
        elif product_id == hid_reader.JOYCON_R_PRODUCT_ID:
            layout_id = "joycon-r"
            controls = JOYCON_R_CONTROLS
        else:
            raise ValueError(f"Unsupported Joy-Con product ID: 0x{product_id:04x}")
        return DeviceInfo(
            id=device_id,
            display_name=hid_reader.controller_kind(product_id),
            adapter_name=JoyConHidAdapter.name,
            layout_id=layout_id,
            controls=controls,
            capabilities=(HAPTIC_CLICK,),
            physical_id=device_id,
            auto_open_siblings=True,
        )

    def discover(self) -> list[DeviceInfo]:
        hid = hid_reader._open_hid_module()  # noqa: SLF001 - adapter owns HID discovery
        devices: list[DeviceInfo] = []
        for product_id in hid_reader.NINTENDO_PRODUCT_IDS:
            for raw in hid.enumerate(hid_reader.NINTENDO_VENDOR_ID, product_id):
                devices.append(
                    self.info_for_product(
                        int(raw.get("product_id") or product_id),
                        device_id=self._selection_id(raw, product_id),
                    )
                )
        return devices

    def open(self, device_id: str | None = None) -> DeviceSession:
        hid = hid_reader._open_hid_module()  # noqa: SLF001 - adapter owns HID discovery
        if device_id is None:
            raw_devices = self._raw_devices(hid)
            if not raw_devices:
                raise RuntimeError(
                    "No Joy-Con found. Make sure a Joy-Con is paired via Bluetooth "
                    "and turned on."
                )
            sessions: list[JoyConHidSession] = []
            errors: list[Exception] = []
            for raw in raw_devices:
                try:
                    sessions.append(
                        self._open_raw_device(
                            hid,
                            raw,
                            self._selection_id(raw),
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - isolate each Joy-Con
                    errors.append(exc)
            if not sessions:
                if errors:
                    raise errors[0]
                raise RuntimeError("No usable Joy-Con found")
            if len(sessions) == 1:
                return sessions[0]
            try:
                return CompositeDeviceSession(sessions)
            except Exception:
                for session in sessions:
                    try:
                        session.close()
                    except Exception:
                        pass
                raise

        matches = [
            raw
            for raw in self._raw_devices(hid)
            if self._selection_id(raw) == device_id
        ]
        if len(matches) == 1:
            return self._open_raw_device(hid, matches[0], device_id)
        if len(matches) > 1:
            raise RuntimeError(f"Joy-Con selection is ambiguous: {device_id}")
        raise RuntimeError(f"Joy-Con device not found: {device_id}")

    def resolve_selection(self, device_id: str) -> str | None:
        """Resolve a stale Joy-Con selection when exactly one side matches."""
        product_id = self._selection_product_id(device_id)
        if product_id is None:
            return None
        layout_id = (
            "joycon-l"
            if product_id == hid_reader.JOYCON_L_PRODUCT_ID
            else "joycon-r"
        )
        matches = [
            device.id for device in self.discover() if device.layout_id == layout_id
        ]
        return matches[0] if len(matches) == 1 else None

    @classmethod
    def _selection_product_id(cls, device_id: str) -> int | None:
        parts = str(device_id or "").strip().lower().split(":")
        if len(parts) >= 3 and parts[:2] == ["joycon-hid", "057e"]:
            try:
                product_id = int(parts[2], 16)
            except ValueError:
                return None
            return (
                product_id
                if product_id in hid_reader.NINTENDO_PRODUCT_IDS
                else None
            )
        return cls._legacy_path_product_id(device_id)

    @staticmethod
    def _raw_devices(hid) -> list[dict]:
        devices: list[dict] = []
        for product_id in hid_reader.NINTENDO_PRODUCT_IDS:
            for raw in hid.enumerate(hid_reader.NINTENDO_VENDOR_ID, product_id):
                normalized = dict(raw)
                if normalized.get("product_id") is None:
                    normalized["product_id"] = product_id
                devices.append(normalized)
        return devices

    def _first_raw_device(self, hid) -> dict | None:
        for raw in self._raw_devices(hid):
            return raw
        return None

    def _open_raw_device(
        self,
        hid,
        raw: dict,
        device_id: str,
    ) -> JoyConHidSession:
        product_id = int(raw["product_id"])
        device = hid.device()
        device.open_path(raw["path"])
        device.set_nonblocking(False)
        try:
            hid_reader.initialize_controller(device, enable_imu=True)
        except OSError:
            device.close()
            raise
        return JoyConHidSession(
            device,
            product_id,
            self.info_for_product(product_id, device_id=device_id),
        )

    @staticmethod
    def _legacy_path_product_id(device_id: str) -> int | None:
        candidate = str(device_id or "").strip()
        if not candidate or len(candidate) > 8192 or len(candidate) % 2:
            return None
        try:
            decoded = bytes.fromhex(candidate).decode("utf-8", errors="ignore").upper()
        except ValueError:
            return None
        if "057E" not in decoded:
            return None
        for product_id in hid_reader.NINTENDO_PRODUCT_IDS:
            token = f"{product_id:04X}"
            if f"PID&{token}" in decoded or f"PID_{token}" in decoded:
                return product_id
        return None

    @classmethod
    def _selection_id(cls, raw: dict, product_id: int | None = None) -> str:
        resolved_product_id = int(
            raw.get("product_id") or product_id or hid_reader.JOYCON_L_PRODUCT_ID
        )
        serial = "".join(
            char
            for char in str(raw.get("serial_number") or "").strip().lower()
            if char.isalnum()
        )
        if serial:
            token = hashlib.sha256(serial.encode("utf-8")).hexdigest()[:16]
            return (
                f"joycon-hid:{hid_reader.NINTENDO_VENDOR_ID:04x}:"
                f"{resolved_product_id:04x}:{token}"
            )
        return (
            f"joycon-hid:{hid_reader.NINTENDO_VENDOR_ID:04x}:"
            f"{resolved_product_id:04x}"
        )


class DeviceCatalogAdapter:
    """Expose all supported input devices as one concurrent runtime catalog."""

    name = "input-device-catalog"

    def __init__(self, adapters: list[DeviceAdapter]) -> None:
        if not adapters:
            raise ValueError("DeviceCatalogAdapter requires at least one adapter")
        self._adapters = tuple(adapters)

    def discover(self) -> list[DeviceInfo]:
        devices: list[DeviceInfo] = []
        seen: set[str] = set()
        for adapter in self._adapters:
            try:
                discovered = adapter.discover()
            except Exception:
                log.debug("device adapter %s discovery failed", adapter.name, exc_info=True)
                continue
            for device in discovered:
                if device.id in seen:
                    continue
                seen.add(device.id)
                devices.append(device)
        return devices

    def open(self, device_id: str | None = None) -> DeviceSession:
        if device_id is not None:
            for adapter in self._adapters:
                try:
                    owns_device = any(
                        device.id == device_id
                        for device in adapter.discover()
                    )
                except Exception:
                    continue
                if owns_device:
                    return adapter.open(device_id)
            for adapter in self._adapters:
                resolve_selection = getattr(adapter, "resolve_selection", None)
                if not callable(resolve_selection):
                    continue
                resolved_id = resolve_selection(device_id)
                if resolved_id is not None:
                    return adapter.open(resolved_id)
            raise RuntimeError(f"Input device not found: {device_id}")

        sessions, errors = self._open_discovered(self.discover())
        if sessions:
            try:
                return CompositeDeviceSession(
                    sessions,
                    adapter_name=self.name,
                    auto_open_siblings=True,
                )
            except Exception:
                for session in sessions:
                    try:
                        session.close()
                    except Exception:
                        pass
                raise
        detail = "; ".join(errors)
        suffix = f" ({detail})" if detail else ""
        raise RuntimeError(f"No supported input device found{suffix}")

    def open_additional(
        self,
        active_physical_ids: set[str],
    ) -> list[DeviceSession]:
        """Open newly appeared physical devices without touching active ones."""
        missing = [
            device
            for device in self.discover()
            if device.canonical_physical_id not in active_physical_ids
        ]
        sessions, _errors = self._open_discovered(missing)
        return sessions

    def _open_discovered(
        self,
        devices: list[DeviceInfo],
    ) -> tuple[list[DeviceSession], list[str]]:
        sessions: list[DeviceSession] = []
        errors: list[str] = []
        seen_physical: set[str] = set()
        adapters = {adapter.name: adapter for adapter in self._adapters}
        for device in devices:
            physical_id = device.canonical_physical_id
            if physical_id in seen_physical:
                continue
            seen_physical.add(physical_id)
            adapter = adapters.get(device.adapter_name)
            if adapter is None:
                errors.append(f"No adapter owns {device.id}")
                continue
            try:
                sessions.append(adapter.open(device.id))
            except Exception as exc:  # noqa: BLE001 - isolate each physical device
                errors.append(f"{device.display_name}: {exc}")
        return sessions, errors


_DEFAULT_SDL_BATTERY_FALLBACK = object()


def create_device_adapter(
    *,
    sdl_backend=None,
    sdl_battery_fallback=_DEFAULT_SDL_BATTERY_FALLBACK,
    include_sdl: bool = True,
    platform_id: str | None = None,
    macos_iine_battery=None,
    macos_controller_backend=None,
    include_macos_controllers: bool = True,
) -> DeviceAdapter:
    """Create the platform catalog without importing optional backends early."""
    platform_id = platform_id or sys.platform
    if platform_id == "darwin":
        if not include_macos_controllers:
            raise RuntimeError("macOS shared controller input is unavailable")
        macos_controllers = importlib.import_module("joytype.macos_controllers")
        if macos_controller_backend is None:
            macos_controller_backend = (
                macos_controllers.MainThreadMacControllerBackend()
            )
        return DeviceCatalogAdapter([
            macos_controllers.MacControllerInputAdapter(
                backend=macos_controller_backend,
                battery=macos_iine_battery,
            )
        ])

    adapters: list[DeviceAdapter] = [JoyConHidAdapter()]
    if include_sdl:
        IineMiniAdapter = importlib.import_module(
            "joytype.sdl_gamepad"
        ).IineMiniAdapter
        if sdl_battery_fallback is _DEFAULT_SDL_BATTERY_FALLBACK:
            adapters.append(IineMiniAdapter(backend=sdl_backend))
        else:
            adapters.append(IineMiniAdapter(
                backend=sdl_backend,
                iine_wireless_battery_fallback=sdl_battery_fallback,
            ))
    return DeviceCatalogAdapter(adapters)
