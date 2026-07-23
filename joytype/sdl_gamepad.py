"""Windows raw SDL joystick support for the IINE Gamebrick Mini.

The adapter accepts exactly the verified Wireless Controller GUID and exposes
the Mini's physical d-pad plus A/B. It never interprets mapped-controller names,
creates mode aliases, or falls back to another SDL backend.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable, Iterator, Protocol

from .device import DeviceInfo, DeviceRuntimeStatus, InputReadSettings
from .device_definition import IINE_MINI_DEVICE_DEFINITION
from .state import Button, ControllerState


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SdlDeviceProfile:
    """Capabilities and UI shape for one normalized SDL device family."""

    layout_id: str
    controls: tuple[str, ...]
    capabilities: tuple[str, ...]


IINE_MINI_CONTROLS = IINE_MINI_DEVICE_DEFINITION.family.controls
IINE_MINI_PROFILE = SdlDeviceProfile(
    layout_id=IINE_MINI_DEVICE_DEFINITION.family.layout_id,
    controls=IINE_MINI_DEVICE_DEFINITION.family.controls,
    capabilities=IINE_MINI_DEVICE_DEFINITION.family.capabilities,
)

IINE_MINI_DISPLAY_NAME = IINE_MINI_DEVICE_DEFINITION.family.display_name
# Observed Windows SDL GUID for the Mini's non-XInput "Wireless Controller"
# mode. Its localized raw name is mojibake-prone, so accept this exact stable
# identity rather than guessing from a generic name or transient HID path.
IINE_MINI_WIRELESS_GUID = "0300315453430000099b000000000000"
IINE_MINI_REMOVAL_CONFIRM_S = 2.0

_IINE_MINI_BUTTONS = {
    "south": Button.A,
    "east": Button.B,
    "dpad_up": Button.UP,
    "dpad_down": Button.DOWN,
    "dpad_left": Button.LEFT,
    "dpad_right": Button.RIGHT,
}


@dataclass(frozen=True)
class SdlGamepadDescriptor:
    id: str
    display_name: str
    battery: int = -1
    charging: bool = False
    profile: SdlDeviceProfile = IINE_MINI_PROFILE


@dataclass(frozen=True)
class SdlGamepadSnapshot:
    pressed: frozenset[str] = frozenset()
    battery: int = -1
    charging: bool = False


def normalize_sdl_snapshot_buttons(
    snapshot: SdlGamepadSnapshot,
    profile: SdlDeviceProfile,
) -> frozenset[Button]:
    """Map SDL position tokens into the controls exposed by one profile."""
    allowed = frozenset(profile.controls)
    buttons = {
        _IINE_MINI_BUTTONS[token]
        for token in snapshot.pressed
        if token in _IINE_MINI_BUTTONS
    }
    buttons = {button for button in buttons if button.value in allowed}
    return frozenset(buttons)


class SdlGamepadHandle(Protocol):
    def read_snapshot(self, timeout_ms: int) -> SdlGamepadSnapshot:
        ...

    def close(self) -> None:
        ...


class _SdlSnapshotSilent(Exception):
    """The native source is silent while a disconnect is being confirmed."""


class SdlGamepadBackend(Protocol):
    def discover(self) -> list[SdlGamepadDescriptor]:
        ...

    def open(self, device_id: str) -> SdlGamepadHandle:
        ...


class BatteryFallback(Protocol):
    def read(self) -> tuple[int, bool]:
        ...


class PygameSdlBackend:
    """Small pygame-ce/SDL boundary used by :class:`IineMiniAdapter`."""

    def __init__(self, pygame_module=None) -> None:
        if pygame_module is None:
            os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
            os.environ.setdefault("SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", "1")
            import pygame as pygame_module  # type: ignore[no-redef]
        self._pygame = pygame_module
        self._pygame.display.init()
        self._pygame.joystick.init()
        self._indexes: dict[str, int] = {}

    @staticmethod
    def _battery(power_level: str) -> tuple[int, bool]:
        power = str(power_level or "unknown").lower()
        return {
            "empty": (0, False),
            "low": (1, False),
            "medium": (2, False),
            "full": (4, False),
            "max": (4, False),
            "wired": (4, True),
        }.get(power, (-1, False))

    def discover(self) -> list[SdlGamepadDescriptor]:
        self._pygame.event.pump()
        descriptors: list[SdlGamepadDescriptor] = []
        indexes: dict[str, int] = {}
        count = int(self._pygame.joystick.get_count())
        for index in range(count):
            try:
                joystick = self._pygame.joystick.Joystick(index)
            except Exception:
                # Joy-Con HID sessions can already own another SDL-visible
                # index in this process. One unopenable sibling must not abort
                # discovery before the exact IINE GUID is reached.
                log.debug(
                    "skipping unopenable SDL joystick index %s",
                    index,
                    exc_info=True,
                )
                continue
            try:
                guid = str(joystick.get_guid() or "unknown").lower()
                if guid != IINE_MINI_WIRELESS_GUID:
                    continue
                device_id = f"sdl:{guid}"
                if device_id in indexes:
                    continue
                battery, charging = self._battery(joystick.get_power_level())
                descriptors.append(SdlGamepadDescriptor(
                    id=device_id,
                    display_name=IINE_MINI_DISPLAY_NAME,
                    battery=battery,
                    charging=charging,
                    profile=IINE_MINI_PROFILE,
                ))
                indexes[device_id] = index
            finally:
                joystick.quit()
        self._indexes = indexes
        return descriptors

    def open(self, device_id: str) -> SdlGamepadHandle:
        if device_id not in self._indexes:
            self.discover()
        target = self._indexes.get(device_id)
        if target is None:
            raise RuntimeError(f"Gamepad device not found: {device_id}")
        joystick = self._pygame.joystick.Joystick(target)
        return _PygameRawIineHandle(
            self._pygame,
            joystick,
            battery_mapper=self._battery,
        )


class _PygameRawIineHandle:
    """Verified six-control reader for the Mini's Wireless Controller mode."""

    def __init__(
        self,
        pygame_module,
        joystick,
        battery_mapper,
        *,
        clock: Callable[[], float] = time.monotonic,
        removal_confirm_s: float = IINE_MINI_REMOVAL_CONFIRM_S,
    ) -> None:
        self._pygame = pygame_module
        self._joystick = joystick
        self._battery_mapper = battery_mapper
        self._clock = clock
        self._removal_confirm_s = max(0.0, float(removal_confirm_s))
        self._removal_seen_at: float | None = None
        self._battery = (-1, False)
        self._battery_checked_at = 0.0
        get_instance_id = getattr(self._joystick, "get_instance_id", None)
        self._instance_id = (
            int(get_instance_id()) if callable(get_instance_id) else None
        )

    def _removed_event_seen(self) -> bool:
        """Consume the native removal event for this exact SDL instance."""

        event_type = getattr(self._pygame, "JOYDEVICEREMOVED", None)
        get_events = getattr(self._pygame.event, "get", None)
        if event_type is None or self._instance_id is None or not callable(get_events):
            return False
        for event in get_events(event_type):
            removed_instance = getattr(
                event,
                "instance_id",
                getattr(event, "instanceid", None),
            )
            if removed_instance is None:
                continue
            try:
                if int(removed_instance) == self._instance_id:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def read_snapshot(self, timeout_ms: int) -> SdlGamepadSnapshot:
        if timeout_ms > 0:
            time.sleep(timeout_ms / 1000.0)
        self._pygame.event.pump()
        removal_seen = self._removed_event_seen()
        get_attached = getattr(self._joystick, "get_attached", None)
        if callable(get_attached) and not get_attached():
            removal_seen = True
        if removal_seen and self._removal_seen_at is None:
            self._removal_seen_at = self._clock()
        if self._removal_seen_at is not None:
            if self._clock() - self._removal_seen_at < self._removal_confirm_s:
                raise _SdlSnapshotSilent("Gamepad disconnect is being confirmed")
            raise ConnectionError("Gamepad disconnected")

        pressed: set[str] = set()
        if self._joystick.get_button(0):
            pressed.add("south")
        if self._joystick.get_button(1):
            pressed.add("east")
        hat_x, hat_y = self._joystick.get_hat(0)
        if hat_y > 0:
            pressed.add("dpad_up")
        elif hat_y < 0:
            pressed.add("dpad_down")
        if hat_x < 0:
            pressed.add("dpad_left")
        elif hat_x > 0:
            pressed.add("dpad_right")

        now = time.monotonic()
        if now - self._battery_checked_at >= 1.0:
            self._battery = self._battery_mapper(
                self._joystick.get_power_level()
            )
            self._battery_checked_at = now
        battery, charging = self._battery
        return SdlGamepadSnapshot(
            pressed=frozenset(pressed),
            battery=battery,
            charging=charging,
        )

    def close(self) -> None:
        self._joystick.quit()


class _PumpedSnapshotHandle:
    """Thread-safe consumer view of snapshots sampled by the UI thread."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._latest: SdlGamepadSnapshot | None = None
        self._error: BaseException | None = None
        self._silent = False
        self._serial = 0
        self._read_serial = 0

    def publish(self, snapshot: SdlGamepadSnapshot) -> None:
        with self._condition:
            self._latest = snapshot
            self._error = None
            self._silent = False
            self._serial += 1
            self._condition.notify_all()

    def publish_silence(self) -> None:
        with self._condition:
            self._silent = True
            self._error = None
            self._serial += 1
            self._condition.notify_all()

    def publish_error(self, error: BaseException) -> None:
        with self._condition:
            self._error = error
            self._silent = False
            self._serial += 1
            self._condition.notify_all()

    def read_snapshot(self, timeout_ms: int) -> SdlGamepadSnapshot:
        timeout_s = max(0, timeout_ms) / 1000.0
        with self._condition:
            if (
                timeout_s > 0
                and self._serial == self._read_serial
                and self._error is None
            ):
                self._condition.wait(timeout_s)
            if self._error is not None:
                raise ConnectionError(str(self._error)) from self._error
            if self._silent:
                self._read_serial = self._serial
                raise _SdlSnapshotSilent("Gamepad snapshot is temporarily silent")
            if self._latest is None:
                raise ConnectionError("Gamepad has not produced an input sample")
            self._read_serial = self._serial
            return self._latest

    def close(self) -> None:
        # The pump owns the native SDL handle.  Device sessions only consume
        # cached snapshots and must not close SDL from a worker thread.
        return None


class MainThreadPumpedSdlBackend:
    """Keep every pygame/SDL call on one owner (the Qt main) thread.

    pygame's Windows joystick state only advances reliably when both the event
    pump and button reads run on the process main thread. ``pump`` does
    that small piece of work; daemon sessions receive cached snapshots through
    :class:`_PumpedSnapshotHandle` without ever entering SDL themselves.
    """

    def __init__(
        self,
        *,
        source: SdlGamepadBackend | None = None,
        refresh_interval_s: float = 2.0,
    ) -> None:
        self._owner_thread_id = threading.get_ident()
        self._source = source or PygameSdlBackend()
        self._refresh_interval_s = max(0.1, float(refresh_interval_s))
        self._last_refresh = 0.0
        self._lock = threading.Lock()
        self._descriptors: dict[str, SdlGamepadDescriptor] = {}
        self._native_handles: dict[str, SdlGamepadHandle] = {}
        self._snapshot_handles: dict[str, _PumpedSnapshotHandle] = {}
        self._refresh_devices(force=True)

    def _assert_owner_thread(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            raise RuntimeError("SDL pump must run on its owner thread")

    def _refresh_devices(self, *, force: bool = False) -> None:
        self._assert_owner_thread()
        with self._lock:
            has_live_handles = bool(self._native_handles)
        if has_live_handles and not force:
            return
        now = time.monotonic()
        if not force and now - self._last_refresh < self._refresh_interval_s:
            return
        self._last_refresh = now
        discovered = [
            descriptor
            for descriptor in self._source.discover()
            if descriptor.id == f"sdl:{IINE_MINI_WIRELESS_GUID}"
        ]
        discovered_by_id = {descriptor.id: descriptor for descriptor in discovered}
        with self._lock:
            self._descriptors = discovered_by_id
            missing_ids = [
                device_id
                for device_id in discovered_by_id
                if device_id not in self._native_handles
            ]
        for device_id in missing_ids:
            native = self._source.open(device_id)
            proxy = _PumpedSnapshotHandle()
            with self._lock:
                self._native_handles[device_id] = native
                self._snapshot_handles[device_id] = proxy

    def pump(self) -> None:
        """Sample every live SDL handle; call from a Qt main-thread timer."""
        self._assert_owner_thread()
        self._refresh_devices()
        with self._lock:
            items = tuple(
                (
                    device_id,
                    native,
                    self._snapshot_handles[device_id],
                )
                for device_id, native in self._native_handles.items()
            )
        failed: list[str] = []
        for device_id, native, proxy in items:
            try:
                proxy.publish(native.read_snapshot(timeout_ms=0))
            except _SdlSnapshotSilent:
                proxy.publish_silence()
            except BaseException as exc:  # noqa: BLE001 - forwarded to session
                proxy.publish_error(exc)
                failed.append(device_id)
        for device_id in failed:
            with self._lock:
                native = self._native_handles.pop(device_id, None)
                self._snapshot_handles.pop(device_id, None)
            if native is not None:
                try:
                    native.close()
                except Exception:
                    pass
        if failed:
            # Native SDL enumeration can block the Qt thread long enough to
            # miss the backend-to-UI health latency gate.  Give the queued
            # offline snapshot a full event-loop turn before rediscovery.
            self._last_refresh = time.monotonic()

    def discover(self) -> list[SdlGamepadDescriptor]:
        with self._lock:
            return list(self._descriptors.values())

    def open(self, device_id: str) -> SdlGamepadHandle:
        with self._lock:
            handle = self._snapshot_handles.get(device_id)
        if handle is None:
            raise RuntimeError(f"Gamepad device not ready: {device_id}")
        return handle

    def close(self) -> None:
        self._assert_owner_thread()
        with self._lock:
            handles = tuple(self._native_handles.values())
            self._native_handles.clear()
            self._snapshot_handles.clear()
            self._descriptors.clear()
        for handle in handles:
            try:
                handle.close()
            except Exception:
                pass


class SdlGamepadSession:
    def __init__(
        self,
        handle: SdlGamepadHandle,
        descriptor: SdlGamepadDescriptor,
        info: DeviceInfo,
        battery_fallback: BatteryFallback | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._handle = handle
        self._descriptor = descriptor
        self.info = info
        self._battery_fallback = battery_fallback
        self._on_close = on_close
        self._close_lock = threading.Lock()
        self._closed = False
        self._stop_reading = threading.Event()
        self._latest_battery = descriptor.battery
        self._latest_charging = descriptor.charging

    def request_stop(self) -> None:
        self._stop_reading.set()

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        del settings  # The IINE Mini exposes no analog controls.
        while not self._stop_reading.is_set():
            try:
                snapshot = self._handle.read_snapshot(timeout_ms=8)
            except _SdlSnapshotSilent:
                continue
            if self._stop_reading.is_set():
                break
            buttons = normalize_sdl_snapshot_buttons(
                snapshot,
                self._descriptor.profile,
            )
            battery, charging = snapshot.battery, snapshot.charging
            if battery < 0 and self._battery_fallback is not None:
                battery, charging = self._battery_fallback.read()
            self._latest_battery = battery
            self._latest_charging = charging
            yield ControllerState(
                buttons=buttons,
                battery=battery,
                charging=charging,
            )

    def keep_alive(self) -> None:
        return None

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
        del effect, control, strength
        raise OSError("IINE Gamebrick Mini haptic feedback is not supported")

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.request_stop()
            self._handle.close()
        finally:
            if self._on_close is not None:
                self._on_close()


class IineMiniAdapter:
    """Product-facing adapter for the supported IINE Mini Device family."""

    name = "iine-mini"

    _DEFAULT_BATTERY_FALLBACK = object()

    def __init__(
        self,
        backend: SdlGamepadBackend | None = None,
        iine_wireless_battery_fallback: BatteryFallback | None | object = (
            _DEFAULT_BATTERY_FALLBACK
        ),
    ) -> None:
        self._backend = backend
        self._catalog_lock = threading.Lock()
        self._catalog_cache: list[SdlGamepadDescriptor] = []
        self._active_sessions = 0
        if iine_wireless_battery_fallback is self._DEFAULT_BATTERY_FALLBACK:
            if os.name == "nt":
                from .windows_bluetooth import (
                    WIRELESS_CONTROLLER_FRIENDLY_NAME,
                    WindowsBluetoothBattery,
                )

                self._iine_wireless_battery_fallback: BatteryFallback | None = (
                    WindowsBluetoothBattery(
                        friendly_name=WIRELESS_CONTROLLER_FRIENDLY_NAME,
                    )
                )
            else:
                self._iine_wireless_battery_fallback = None
        else:
            self._iine_wireless_battery_fallback = (  # type: ignore[assignment]
                iine_wireless_battery_fallback
            )
        self._prime_battery_fallback(self._iine_wireless_battery_fallback)

    @staticmethod
    def _prime_battery_fallback(fallback: BatteryFallback | None) -> None:
        prime = getattr(fallback, "prime", None)
        if callable(prime):
            prime()

    def _battery_fallback_for(
        self,
        descriptor: SdlGamepadDescriptor,
    ) -> BatteryFallback | None:
        if descriptor.id == f"sdl:{IINE_MINI_WIRELESS_GUID}":
            return self._iine_wireless_battery_fallback
        return None

    def _get_backend(self) -> SdlGamepadBackend:
        if self._backend is None:
            self._backend = PygameSdlBackend()
        return self._backend

    def _catalog_descriptors(
        self,
        descriptors: list[SdlGamepadDescriptor],
    ) -> list[SdlGamepadDescriptor]:
        catalog: list[SdlGamepadDescriptor] = []
        for descriptor in descriptors:
            if descriptor.id != f"sdl:{IINE_MINI_WIRELESS_GUID}":
                continue
            descriptor = replace(
                descriptor,
                display_name=IINE_MINI_DISPLAY_NAME,
                profile=IINE_MINI_PROFILE,
            )
            fallback = self._battery_fallback_for(descriptor)
            if descriptor.battery < 0 and fallback is not None:
                battery, charging = fallback.read()
                if battery >= 0:
                    descriptor = replace(
                        descriptor,
                        battery=battery,
                        charging=charging,
                    )
                else:
                    # The adapter is created before a hot-plugged IINE exists.
                    # Restart a completed cold-cache miss as soon as its exact
                    # identity appears instead of waiting for the 30 s cadence.
                    self._prime_battery_fallback(fallback)
            catalog.append(descriptor)
        return catalog

    @staticmethod
    def _info(descriptor: SdlGamepadDescriptor) -> DeviceInfo:
        family = IINE_MINI_DEVICE_DEFINITION.family
        return DeviceInfo(
            id=descriptor.id,
            display_name=family.display_name,
            adapter_name=IineMiniAdapter.name,
            layout_id=family.layout_id,
            controls=family.controls,
            capabilities=family.capabilities,
            battery=descriptor.battery,
            charging=descriptor.charging,
            physical_id=descriptor.id,
        )

    def discover(self) -> list[DeviceInfo]:
        with self._catalog_lock:
            if self._active_sessions and self._catalog_cache:
                descriptors = list(self._catalog_cache)
            else:
                descriptors = self._catalog_descriptors(
                    self._get_backend().discover()
                )
                self._catalog_cache = list(descriptors)
        return [
            self._info(descriptor)
            for descriptor in descriptors
        ]

    def open(self, device_id: str | None = None) -> SdlGamepadSession:
        backend = self._get_backend()
        with self._catalog_lock:
            descriptors = list(self._catalog_cache)
        if not descriptors:
            descriptors = self._catalog_descriptors(backend.discover())
            with self._catalog_lock:
                self._catalog_cache = list(descriptors)
        if device_id is None:
            if not descriptors:
                raise RuntimeError("No IINE Wireless Controller found")
            descriptor = descriptors[0]
        else:
            descriptor = next(
                (item for item in descriptors if item.id == device_id),
                None,
            )
            if descriptor is None:
                raise RuntimeError(f"Gamepad device not found: {device_id}")
        handle = backend.open(descriptor.id)
        with self._catalog_lock:
            self._active_sessions += 1

        def session_closed() -> None:
            with self._catalog_lock:
                self._active_sessions = max(0, self._active_sessions - 1)
                no_active_sessions = self._active_sessions == 0
            if no_active_sessions:
                fallback = self._battery_fallback_for(descriptor)
                reset = getattr(fallback, "reset", None)
                if callable(reset):
                    reset()

        return SdlGamepadSession(
            handle,
            descriptor,
            self._info(descriptor),
            battery_fallback=self._battery_fallback_for(descriptor),
            on_close=session_closed,
        )
