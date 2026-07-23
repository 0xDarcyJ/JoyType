"""Device adapter seam for input hardware."""

from __future__ import annotations

import hashlib
import importlib
import logging
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Iterator, Protocol

from . import hid_reader
from .device_definition import (
    HAPTIC_CLICK,
    JOYCON_L_DEVICE_DEFINITION,
    JOYCON_R_DEVICE_DEFINITION,
)
from .state import Button, ControllerState, InputSourceEvent, StickState

log = logging.getLogger(__name__)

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
    # Sibling-capable adapters use the shorter Runtime roster cadence.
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


@dataclass(frozen=True)
class InputDeliveryMetrics:
    """Read-only bounded input-snapshot diagnostics owned by InputRuntime.

    Reader completion and error markers are control-plane queue items, not
    pending input snapshots, so they are excluded from both depth metrics.
    """

    pending_depth: int
    max_pending_depth: int


class DeviceSession(Protocol):
    info: DeviceInfo

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        ...

    def keep_alive(self) -> None:
        ...

    def request_stop(self) -> None:
        """Wake an active read so InputRuntime can complete ordered shutdown."""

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

    def open(self, device_id: str) -> DeviceSession:
        ...


@dataclass(frozen=True)
class DeviceSelectionResolver:
    """Explicit optional selection migration for one Device Adapter."""

    adapter_name: str
    resolve: Callable[[str], str | None]


JOYCON_R_CONTROLS = JOYCON_R_DEVICE_DEFINITION.family.controls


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


class JoyConHidAdapter:
    name = "joycon-hid"

    @staticmethod
    def info_for_product(product_id: int, device_id: str) -> DeviceInfo:
        if product_id == hid_reader.JOYCON_L_PRODUCT_ID:
            family = JOYCON_L_DEVICE_DEFINITION.family
            display_name = family.display_name
            layout_id = family.layout_id
            controls = family.controls
            capabilities = family.capabilities
        elif product_id == hid_reader.JOYCON_R_PRODUCT_ID:
            family = JOYCON_R_DEVICE_DEFINITION.family
            display_name = family.display_name
            layout_id = family.layout_id
            controls = family.controls
            capabilities = family.capabilities
        else:
            raise ValueError(f"Unsupported Joy-Con product ID: 0x{product_id:04x}")
        return DeviceInfo(
            id=device_id,
            display_name=display_name,
            adapter_name=JoyConHidAdapter.name,
            layout_id=layout_id,
            controls=controls,
            capabilities=capabilities,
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
            if len(raw_devices) != 1:
                raise RuntimeError(
                    "An exact Joy-Con device ID is required when multiple "
                    "Devices are connected"
                )
            raw = raw_devices[0]
            return self._open_raw_device(
                hid,
                raw,
                self._selection_id(raw),
            )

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
            JOYCON_L_DEVICE_DEFINITION.family.layout_id
            if product_id == hid_reader.JOYCON_L_PRODUCT_ID
            else JOYCON_R_DEVICE_DEFINITION.family.layout_id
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
        # InputRuntime owns one reader thread per physical Device. A
        # non-blocking HID handle is therefore part of the declared lifecycle:
        # request_stop() can be observed without waiting for another report.
        device.set_nonblocking(True)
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
    """Discover supported Devices and route exact opens to their Adapter."""

    name = "input-device-catalog"

    def __init__(
        self,
        adapters: list[DeviceAdapter],
        *,
        selection_resolvers: tuple[DeviceSelectionResolver, ...] = (),
    ) -> None:
        if not adapters:
            raise ValueError("DeviceCatalogAdapter requires at least one adapter")
        self._adapters = tuple(adapters)
        self._selection_resolvers = {
            resolver.adapter_name: resolver.resolve
            for resolver in selection_resolvers
        }
        self._owner_lock = threading.Lock()
        self._owners: dict[str, DeviceAdapter] = {}

    def discover(self) -> list[DeviceInfo]:
        devices: list[DeviceInfo] = []
        seen: set[str] = set()
        owners: dict[str, DeviceAdapter] = {}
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
                owners[device.id] = adapter
        with self._owner_lock:
            self._owners = owners
        return devices

    def open(self, device_id: str) -> DeviceSession:
        with self._owner_lock:
            adapter = self._owners.get(device_id)
        if adapter is None:
            self.discover()
            with self._owner_lock:
                adapter = self._owners.get(device_id)
        if adapter is not None:
            return adapter.open(device_id)
        for adapter in self._adapters:
            resolve_selection = self._selection_resolvers.get(adapter.name)
            if resolve_selection is None:
                continue
            resolved_id = resolve_selection(device_id)
            if resolved_id is not None:
                return adapter.open(resolved_id)
        raise RuntimeError(f"Input device not found: {device_id}")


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

    joycon_adapter = JoyConHidAdapter()
    adapters: list[DeviceAdapter] = [joycon_adapter]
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
    return DeviceCatalogAdapter(
        adapters,
        selection_resolvers=(DeviceSelectionResolver(
            adapter_name=joycon_adapter.name,
            resolve=joycon_adapter.resolve_selection,
        ),),
    )
