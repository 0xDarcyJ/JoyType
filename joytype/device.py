"""Device adapter seam for input hardware."""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass
from typing import Iterator, Protocol

from . import hid_reader
from .state import Button, ControllerState, StickState

log = logging.getLogger(__name__)

HAPTIC_CLICK = "haptic.click"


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


@dataclass(frozen=True)
class DeviceRuntimeStatus:
    id: str
    display_name: str
    layout_id: str
    battery: int = -1
    charging: bool = False
    controls: tuple[str, ...] = ()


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
    def __init__(self, device, product_id: int, info: DeviceInfo) -> None:
        self._device = device
        self._product_id = product_id
        self.info = info
        self._latest_battery = info.battery
        self._latest_charging = info.charging
        self._stop_reading = threading.Event()

    def set_nonblocking(self, value: bool) -> None:
        self._device.set_nonblocking(value)

    def request_stop(self) -> None:
        self._stop_reading.set()

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        self._stop_reading.clear()
        source = hid_reader.read_states(
            self._device,
            report_len=hid_reader.report_length_for(self._product_id),
            product_id=self._product_id,
            deadzone=settings.deadzone,
            curve=settings.curve,
            should_stop=self._stop_reading.is_set,
        )
        while not self._stop_reading.is_set():
            try:
                state = next(source)
            except StopIteration:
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
    def __init__(self, sessions: list[DeviceSession]) -> None:
        if not sessions:
            raise ValueError("CompositeDeviceSession requires at least one session")
        self._sessions = tuple(sessions)
        for session in self._sessions:
            set_nonblocking = getattr(session, "set_nonblocking", None)
            if callable(set_nonblocking):
                set_nonblocking(True)
        self.info = self._merge_info(self._sessions)
        self._state_lock = threading.Lock()
        self._latest_states = [ControllerState() for _ in self._sessions]
        self._stop_reading = threading.Event()
        self._thread_lock = threading.Lock()
        self._threads: tuple[threading.Thread, ...] = ()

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
        )

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        self._stop_reading.clear()
        updates: queue.Queue[tuple[int, ControllerState | None, BaseException | None]] = queue.Queue()
        active_latest = [ControllerState() for _ in self._sessions]

        def pump(index: int, session: DeviceSession) -> None:
            try:
                for state in session.read_states(settings):
                    if self._stop_reading.is_set():
                        break
                    updates.put((index, state, None))
            except BaseException as exc:  # noqa: BLE001 - forwarded on reader thread
                updates.put((index, None, exc))
            finally:
                updates.put((index, None, None))

        threads = [
            threading.Thread(
                target=pump,
                args=(index, session),
                name=f"input-platform-device-{index}",
                daemon=True,
            )
            for index, session in enumerate(self._sessions)
        ]
        with self._thread_lock:
            self._threads = tuple(threads)
        for thread in threads:
            thread.start()

        try:
            active = len(threads)
            while active:
                index, state, error = updates.get()
                if error is not None:
                    raise ConnectionError(f"Composite device read failed: {error}") from error
                if state is None:
                    active -= 1
                    active_latest[index] = ControllerState()
                    if active and not self._stop_reading.is_set():
                        yield self._merge_states(active_latest)
                    continue
                with self._state_lock:
                    self._latest_states[index] = state
                active_latest[index] = state
                yield self._merge_states(active_latest)
        finally:
            self.request_stop()
            self._join_reader_threads()

    def device_statuses(self) -> tuple[DeviceRuntimeStatus, ...]:
        with self._state_lock:
            states = tuple(self._latest_states)
        statuses: list[DeviceRuntimeStatus] = []
        for index, session in enumerate(self._sessions):
            state = states[index]
            statuses.append(
                DeviceRuntimeStatus(
                    id=session.info.id,
                    display_name=session.info.display_name,
                    layout_id=session.info.layout_id,
                    battery=state.battery,
                    charging=state.charging,
                    controls=session.info.controls,
                )
            )
        return tuple(statuses)

    @staticmethod
    def _merge_states(states: list[ControllerState]) -> ControllerState:
        buttons: set[Button] = set()
        left = StickState()
        right = StickState()
        zl = 0.0
        zr = 0.0
        battery = -1
        charging = False
        for state in states:
            buttons.update(state.buttons)
            if state.left.magnitude > left.magnitude:
                left = state.left
            if state.right.magnitude > right.magnitude:
                right = state.right
            zl = max(zl, state.zl)
            zr = max(zr, state.zr)
            if state.battery >= 0:
                battery = max(battery, state.battery)
            charging = charging or state.charging
        return ControllerState(
            buttons=frozenset(buttons),
            left=left,
            right=right,
            zl=zl,
            zr=zr,
            battery=battery,
            charging=charging,
        )

    def keep_alive(self) -> None:
        for session in self._sessions:
            session.keep_alive()

    def request_stop(self) -> None:
        self._stop_reading.set()
        for session in self._sessions:
            request_stop = getattr(session, "request_stop", None)
            if callable(request_stop):
                request_stop()

    def _join_reader_threads(self, timeout_s: float = 1.0) -> None:
        with self._thread_lock:
            threads = self._threads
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
        for session in self._sessions:
            if control is not None and control not in session.info.controls:
                continue
            if effect not in session.info.capabilities:
                continue
            session.play_feedback(effect, control, strength)

    def close(self) -> None:
        self.request_stop()
        self._join_reader_threads()
        for session in self._sessions:
            session.close()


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
        )

    def discover(self) -> list[DeviceInfo]:
        hid = hid_reader._open_hid_module()  # noqa: SLF001 - adapter owns HID discovery
        devices: list[DeviceInfo] = []
        for product_id in hid_reader.NINTENDO_PRODUCT_IDS:
            for raw in hid.enumerate(hid_reader.NINTENDO_VENDOR_ID, product_id):
                devices.append(
                    self.info_for_product(
                        int(raw.get("product_id") or product_id),
                        device_id=self._device_id(raw.get("path")),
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
            try:
                for raw in raw_devices:
                    sessions.append(
                        self._open_raw_device(
                            hid,
                            raw,
                            self._device_id(raw.get("path")),
                        )
                    )
            except Exception:
                for session in sessions:
                    session.close()
                raise
            if len(sessions) == 1:
                return sessions[0]
            return CompositeDeviceSession(sessions)

        for raw in self._raw_devices(hid):
            raw_device_id = self._device_id(raw.get("path"))
            if raw_device_id != device_id:
                continue
            return self._open_raw_device(hid, raw, raw_device_id)
        raise RuntimeError(f"Joy-Con device not found: {device_id}")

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
            log.warning(
                "Could not send init subcommand; button reports may stay "
                "empty. Continuing anyway - retry happens on next connect.",
                exc_info=True,
            )
        return JoyConHidSession(
            device,
            product_id,
            self.info_for_product(product_id, device_id=device_id),
        )

    @staticmethod
    def _device_id(path) -> str:
        if isinstance(path, bytes):
            return path.hex()
        return str(path)
