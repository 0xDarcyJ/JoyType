"""Single-owner macOS input runtime for Joy-Con L/R and IINE Mini.

All supported macOS controllers share one IOHIDManager scheduled on the Cocoa
main run loop. Daemon workers consume cached reports and queue output writes;
they never create hidapi devices or call IOKit directly. When L, R, and IINE
are all connected, the runtime keeps one Joy-Con in full analog report mode
and uses the other one's simple-HID activity as a fast side-switch trigger.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterator

from . import hid_reader
from .device import (
    HAPTIC_CLICK,
    DeviceInfo,
    DeviceRuntimeStatus,
    InputReadSettings,
    JoyConHidSession,
)
from .device_definition import (
    IINE_MINI_DEVICE_DEFINITION,
    JOYCON_L_DEVICE_DEFINITION,
    JOYCON_R_DEVICE_DEFINITION,
)
from .macos_iine import (
    IINE_DEVICE_ID,
    IINE_IOHID_MATCHING,
    IINE_PRODUCT_ID,
    parse_iine_report,
)
from .state import ControllerState


log = logging.getLogger(__name__)

MACOS_JOYCON_L_ID = "joycon-hid:057e:2006:macos-native"
MACOS_JOYCON_R_ID = "joycon-hid:057e:2007:macos-native"
MACOS_CONTROLLER_MATCHING = (
    {
        "VendorID": hid_reader.NINTENDO_VENDOR_ID,
        "ProductID": hid_reader.JOYCON_L_PRODUCT_ID,
        "DeviceUsagePage": 1,
        "DeviceUsage": 5,
    },
    {
        "VendorID": hid_reader.NINTENDO_VENDOR_ID,
        "ProductID": hid_reader.JOYCON_R_PRODUCT_ID,
        "DeviceUsagePage": 1,
        "DeviceUsage": 5,
    },
    IINE_IOHID_MATCHING,
)
SIMPLE_HID_REPORT_MODE = 0x3F
ACTIVE_SIDE_SWITCH_SUPPRESS_S = 0.8
REPORT_MODE_SET_ATTEMPTS = 3
REPORT_MODE_SET_INTERVAL_S = 0.03
OWNER_PUMP_INTERVAL_MS = 16
RECOVERY_PUMP_INTERVAL_S = 0.25


@dataclass(frozen=True)
class MacControllerDescriptor:
    id: str
    display_name: str
    product_id: int


@dataclass(frozen=True)
class _OwnerReportCommand:
    native_key: int
    payload: bytes
    delay_after_s: float = 0.0


@dataclass
class _OwnerCommandSequence:
    label: str
    commands: deque[_OwnerReportCommand]
    on_complete: Callable[[bool], None]
    next_due_at: float = 0.0


def _descriptor_for_product(product_id: int) -> MacControllerDescriptor | None:
    return {
        hid_reader.JOYCON_L_PRODUCT_ID: MacControllerDescriptor(
            MACOS_JOYCON_L_ID,
            JOYCON_L_DEVICE_DEFINITION.family.display_name,
            hid_reader.JOYCON_L_PRODUCT_ID,
        ),
        hid_reader.JOYCON_R_PRODUCT_ID: MacControllerDescriptor(
            MACOS_JOYCON_R_ID,
            JOYCON_R_DEVICE_DEFINITION.family.display_name,
            hid_reader.JOYCON_R_PRODUCT_ID,
        ),
        IINE_PRODUCT_ID: MacControllerDescriptor(
            IINE_DEVICE_ID,
            IINE_MINI_DEVICE_DEFINITION.family.display_name,
            IINE_PRODUCT_ID,
        ),
    }.get(int(product_id))


def _is_valid_input_report(product_id: int, report: bytes) -> bool:
    try:
        if product_id == IINE_PRODUCT_ID:
            return parse_iine_report(report) is not None
        if product_id in hid_reader.NINTENDO_PRODUCT_IDS:
            return hid_reader.parse_report(
                report,
                product_id=product_id,
            ) is not None
    except ValueError:
        return False
    return False


def _is_simple_hid_activity(report: bytes) -> bool:
    """Return whether a 0x3F standby report represents physical activity."""
    if len(report) < 4 or report[0] != SIMPLE_HID_REPORT_MODE:
        return False
    hat = report[3] & 0x0F
    return report[1] != 0 or report[2] != 0 or hat != 8


def _is_joycon_activity(product_id: int, report: bytes) -> bool:
    try:
        state = hid_reader.parse_report(report, product_id=product_id)
    except ValueError:
        return False
    if state is None:
        return False
    stick = (
        state.left
        if product_id == hid_reader.JOYCON_L_PRODUCT_ID
        else state.right
    )
    return bool(state.buttons) or stick.magnitude > 0.2


def _native_nsstring(value: str):
    """Return the underlying Objective-C NSString instead of PyObjC unicode."""
    from Foundation import NSString  # type: ignore[import-not-found]

    bridged = NSString.stringWithString_(value)
    nsstring = getattr(bridged, "nsstring", None)
    return nsstring() if callable(nsstring) else bridged


class _RawReportHandle:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._pending: deque[bytes] = deque(maxlen=256)
        self._error: BaseException | None = None

    def publish(self, report: bytes) -> None:
        with self._condition:
            self._pending.append(bytes(report))
            self._error = None
            self._condition.notify_all()

    def publish_error(self, error: BaseException) -> None:
        with self._condition:
            self._error = error
            self._pending.clear()
            self._condition.notify_all()

    def wake(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def read_report(self, timeout_ms: int | None) -> bytes:
        timeout_s = None if timeout_ms is None else max(timeout_ms, 0) / 1000.0
        with self._condition:
            if not self._pending and self._error is None:
                self._condition.wait(timeout_s)
            if self._error is not None:
                raise ConnectionError(str(self._error)) from self._error
            if not self._pending:
                return b""
            return self._pending.popleft()


@dataclass
class _DeviceRecord:
    descriptor: MacControllerDescriptor
    native_key: int
    reports: _RawReportHandle
    ready: bool = False


class _NativeWriter:
    def __init__(self, runtime: "_IOKitMacControllerRuntime", native_key: int):
        self._runtime = runtime
        self._native_key = native_key

    def write(self, data: bytes) -> int:
        return self._runtime.write_report(self._native_key, data)


class _IOKitMacControllerRuntime:
    """ctypes boundary for one exact-matched IOHIDManager."""

    _IOKIT = "/System/Library/Frameworks/IOKit.framework/IOKit"
    _CORE_FOUNDATION = (
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    _CF_NUMBER_INT_TYPE = 9
    _OUTPUT_REPORT_TYPE = 1

    def __init__(
        self,
        on_connected: Callable[[int, int], None],
        on_report: Callable[[int, int, bytes], None],
        on_disconnected: Callable[[int, int], None],
    ) -> None:
        import objc  # type: ignore[import-not-found]
        from Foundation import (  # type: ignore[import-not-found]
            NSArray,
            NSDictionary,
        )

        self._on_connected = on_connected
        self._on_report = on_report
        self._on_disconnected = on_disconnected
        self._on_ready: Callable[[int, int], None] | None = None
        self._io = ctypes.CDLL(self._IOKIT)
        self._cf = ctypes.CDLL(self._CORE_FOUNDATION)
        self._pointer = ctypes.c_void_p
        self._buffers: dict[int, ctypes.Array] = {}
        self._devices: dict[int, int] = {}
        self._native_refs: dict[int, int] = {}
        self._last_report_at: dict[int, float] = {}
        self._last_write_at: dict[int, float] = {}
        self._matched_at: dict[int, float] = {}
        self._clock = time.monotonic
        self._trace_enabled = os.environ.get("JOYTYPE_INPUT_TRACE") == "1"
        self._trace_total: dict[int, int] = {}
        self._trace_valid: dict[int, int] = {}
        self._trace_simple: dict[int, int] = {}
        self._trace_last = self._clock()
        self._last_activity_at: dict[int, float] = {}
        self._active_joycon_key: int | None = None
        self._standby_joycon_key: int | None = None
        self._pending_standby_joycon_key: int | None = None
        self._active_switch_suppress_until = 0.0
        self._owner_sequences: deque[_OwnerCommandSequence] = deque()
        self._active_owner_sequence: _OwnerCommandSequence | None = None
        self._initializing_joycons: set[int] = set()
        self._last_recovery_pump_at = float("-inf")
        self._reconciling_arbitration = False
        self._closed = False
        self._configure_functions()

        self._matching_callback = self._matching_callback_type(
            self._device_matched
        )
        self._removal_callback = self._matching_callback_type(
            self._device_removed
        )
        self._report_callback = self._report_callback_type(
            self._input_report
        )
        self._product_id_key = _native_nsstring("ProductID")

        manager = self._io.IOHIDManagerCreate(None, 0)
        if not manager:
            raise RuntimeError("creating macOS controller IOHIDManager failed")
        self._manager = manager
        dictionaries = [
            NSDictionary.dictionaryWithDictionary_(matching)
            for matching in MACOS_CONTROLLER_MATCHING
        ]
        matching_array = NSArray.arrayWithArray_(dictionaries)
        self._io.IOHIDManagerSetDeviceMatchingMultiple(
            manager,
            self._pointer(objc.pyobjc_id(matching_array)),
        )
        self._io.IOHIDManagerRegisterDeviceMatchingCallback(
            manager,
            self._matching_callback,
            None,
        )
        self._io.IOHIDManagerRegisterDeviceRemovalCallback(
            manager,
            self._removal_callback,
            None,
        )
        self._run_loop = self._cf.CFRunLoopGetCurrent()
        self._run_loop_mode = self._pointer.in_dll(
            self._cf,
            "kCFRunLoopDefaultMode",
        )
        self._io.IOHIDManagerScheduleWithRunLoop(
            manager,
            self._run_loop,
            self._run_loop_mode,
        )
        result = int(self._io.IOHIDManagerOpen(manager, 0))
        if result != 0:
            self.close()
            raise OSError(result, "opening macOS controller IOHIDManager failed")

    def set_ready_callback(
        self,
        callback: Callable[[int, int], None],
    ) -> None:
        self._on_ready = callback

    def _configure_functions(self) -> None:
        pointer = self._pointer
        io_return = ctypes.c_int32
        uint32 = ctypes.c_uint32
        uint8 = ctypes.c_uint8
        cf_index = ctypes.c_long
        self._matching_callback_type = ctypes.CFUNCTYPE(
            None, pointer, io_return, pointer, pointer
        )
        self._report_callback_type = ctypes.CFUNCTYPE(
            None,
            pointer,
            io_return,
            pointer,
            uint32,
            uint32,
            ctypes.POINTER(uint8),
            cf_index,
        )
        self._io.IOHIDManagerCreate.argtypes = [pointer, uint32]
        self._io.IOHIDManagerCreate.restype = pointer
        self._io.IOHIDManagerSetDeviceMatchingMultiple.argtypes = [pointer, pointer]
        self._io.IOHIDManagerRegisterDeviceMatchingCallback.argtypes = [
            pointer, self._matching_callback_type, pointer
        ]
        self._io.IOHIDManagerRegisterDeviceRemovalCallback.argtypes = [
            pointer, self._matching_callback_type, pointer
        ]
        self._io.IOHIDManagerScheduleWithRunLoop.argtypes = [pointer, pointer, pointer]
        self._io.IOHIDManagerUnscheduleFromRunLoop.argtypes = [
            pointer, pointer, pointer
        ]
        self._io.IOHIDManagerOpen.argtypes = [pointer, uint32]
        self._io.IOHIDManagerOpen.restype = io_return
        self._io.IOHIDManagerClose.argtypes = [pointer, uint32]
        self._io.IOHIDManagerClose.restype = io_return
        self._io.IOHIDDeviceGetProperty.argtypes = [pointer, pointer]
        self._io.IOHIDDeviceGetProperty.restype = pointer
        self._io.IOHIDDeviceRegisterInputReportCallback.argtypes = [
            pointer,
            ctypes.POINTER(uint8),
            cf_index,
            self._report_callback_type,
            pointer,
        ]
        self._io.IOHIDDeviceSetReport.argtypes = [
            pointer,
            uint32,
            cf_index,
            ctypes.POINTER(uint8),
            cf_index,
        ]
        self._io.IOHIDDeviceSetReport.restype = io_return
        self._cf.CFNumberGetValue.argtypes = [pointer, ctypes.c_int, pointer]
        self._cf.CFNumberGetValue.restype = ctypes.c_bool
        self._cf.CFRunLoopGetCurrent.restype = pointer
        self._cf.CFRelease.argtypes = [pointer]

    def _product_id(self, device) -> int | None:
        import objc  # type: ignore[import-not-found]

        value = self._io.IOHIDDeviceGetProperty(
            device,
            self._pointer(objc.pyobjc_id(self._product_id_key)),
        )
        if not value:
            return None
        product_id = ctypes.c_int()
        if not self._cf.CFNumberGetValue(
            value,
            self._CF_NUMBER_INT_TYPE,
            ctypes.byref(product_id),
        ):
            return None
        return int(product_id.value)

    def _device_matched(self, _context, result, _sender, device) -> None:
        if self._closed or int(result) != 0:
            return
        product_id = self._product_id(device)
        if _descriptor_for_product(product_id or -1) is None:
            return
        key = int(device)
        if key in self._buffers:
            return
        buffer = (ctypes.c_uint8 * 64)()
        self._buffers[key] = buffer
        self._devices[key] = int(product_id)
        self._native_refs[key] = int(device)
        now = self._clock()
        self._matched_at[key] = now
        self._last_write_at[key] = 0.0
        self._trace_total[key] = 0
        self._trace_valid[key] = 0
        self._trace_simple[key] = 0
        self._last_activity_at[key] = 0.0
        self._io.IOHIDDeviceRegisterInputReportCallback(
            device,
            buffer,
            len(buffer),
            self._report_callback,
            None,
        )
        self._on_connected(key, int(product_id))
        if int(product_id) in hid_reader.NINTENDO_PRODUCT_IDS:
            self._schedule_initial_joycon_handshake(key)
        log.info(
            "macOS shared input matched %s",
            _descriptor_for_product(int(product_id)).display_name,
        )
        self._reconcile_joycon_arbitration()

    def _device_removed(self, _context, _result, _sender, device) -> None:
        if self._closed:
            return
        self._retire_device(int(device))

    def _retire_device(
        self,
        key: int,
        *,
        error: BaseException | None = None,
    ) -> None:
        product_id = self._devices.pop(key, None)
        self._buffers.pop(key, None)
        self._native_refs.pop(key, None)
        self._matched_at.pop(key, None)
        self._last_report_at.pop(key, None)
        self._last_write_at.pop(key, None)
        self._trace_total.pop(key, None)
        self._trace_valid.pop(key, None)
        self._trace_simple.pop(key, None)
        self._last_activity_at.pop(key, None)
        self._initializing_joycons.discard(key)
        if key == self._pending_standby_joycon_key:
            self._pending_standby_joycon_key = None
        if product_id is not None:
            if error is not None:
                log.warning(
                    "retiring failed macOS controller %s: %s",
                    _descriptor_for_product(product_id).display_name,
                    error,
                )
            self._on_disconnected(key, product_id)
            self._reconcile_joycon_arbitration()

    def _input_report(
        self,
        _context,
        result,
        sender,
        _report_type,
        _report_id,
        data,
        length,
    ) -> None:
        if self._closed:
            return
        key = int(sender)
        if int(result) != 0:
            self._retire_device(
                key,
                error=OSError(int(result), "macOS controller input report failed"),
            )
            return
        if int(length) <= 0:
            return
        product_id = self._devices.get(key)
        if product_id is None:
            return
        report = bytes(data[: int(length)])
        now = self._clock()
        valid = _is_valid_input_report(product_id, report)
        if valid:
            self._last_report_at[key] = now
            if (
                product_id in hid_reader.NINTENDO_PRODUCT_IDS
                and _is_joycon_activity(product_id, report)
            ):
                self._last_activity_at[key] = now
        elif (
            product_id in hid_reader.NINTENDO_PRODUCT_IDS
            and report
            and report[0] == SIMPLE_HID_REPORT_MODE
        ):
            self._trace_simple[key] = self._trace_simple.get(key, 0) + 1
            if (
                key == self._standby_joycon_key
                and now >= self._active_switch_suppress_until
                and _is_simple_hid_activity(report)
            ):
                self._switch_active_joycon(key)
        if self._trace_enabled:
            self._trace_total[key] = self._trace_total.get(key, 0) + 1
            if valid:
                self._trace_valid[key] = self._trace_valid.get(key, 0) + 1
            self._log_trace_if_due(now)
        self._on_report(key, product_id, report)

    def _log_trace_if_due(self, now: float) -> None:
        elapsed = now - self._trace_last
        if elapsed < 1.0:
            return
        details = []
        for key, product_id in self._devices.items():
            descriptor = _descriptor_for_product(product_id)
            if descriptor is None:
                continue
            total = self._trace_total.get(key, 0)
            valid = self._trace_valid.get(key, 0)
            simple = self._trace_simple.get(key, 0)
            if key == self._standby_joycon_key:
                details.append(
                    f"{descriptor.display_name}=standby "
                    f"simple={simple / elapsed:.0f}/s"
                )
            else:
                details.append(
                    f"{descriptor.display_name}={total / elapsed:.0f}/s "
                    f"valid={valid / elapsed:.0f}/s"
                )
            self._trace_total[key] = 0
            self._trace_valid[key] = 0
            self._trace_simple[key] = 0
        if details:
            log.info("macOS native input trace: %s", "; ".join(details))
        self._trace_last = now

    @staticmethod
    def _is_full_report_mode_write(payload: bytes) -> bool:
        return (
            len(payload) > 11
            and payload[0] == hid_reader.OUTPUT_REPORT_RUMBLE_AND_SUBCMD
            and payload[10] == hid_reader.SUBCMD_SET_REPORT_MODE
            and payload[11] == hid_reader.SUBCMD_ARG_FULL_REPORT
        )

    def _write_native_report(self, native_key: int, payload: bytes) -> int:
        payload = bytes(payload)
        device = self._native_refs.get(int(native_key))
        if device is None or not payload:
            return -1
        report_id = payload[0]
        # IOHIDDeviceSetReport takes the report ID separately but, for a
        # multi-report device, Apple's API also requires that ID to remain in
        # byte zero of the report buffer. Joy-Con output reports are 49 bytes
        # including their 0x01 ID, exactly like the hidapi write contract.
        buffer = (ctypes.c_uint8 * len(payload)).from_buffer_copy(payload)
        result = int(self._io.IOHIDDeviceSetReport(
            self._pointer(device),
            self._OUTPUT_REPORT_TYPE,
            report_id,
            buffer,
            len(payload),
        ))
        if result != 0:
            self._retire_device(
                int(native_key),
                error=OSError(result, "macOS controller output report failed"),
            )
            return -1
        self._last_write_at[int(native_key)] = self._clock()
        return len(payload)

    def write_report(self, native_key: int, data: bytes) -> int:
        payload = bytes(data)
        if (
            int(native_key) in {
                self._standby_joycon_key,
                self._pending_standby_joycon_key,
            }
            and self._is_full_report_mode_write(payload)
        ):
            return len(payload)
        return self._write_native_report(native_key, payload)

    @staticmethod
    def _subcommand_payload(
        subcommand: int,
        argument: int,
        packet_num: int,
    ) -> bytes:
        payload = bytearray(hid_reader.OUTPUT_REPORT_LEN)
        payload[0] = hid_reader.OUTPUT_REPORT_RUMBLE_AND_SUBCMD
        payload[1] = packet_num & 0x0F
        payload[2:10] = hid_reader.RUMBLE_NEUTRAL
        payload[10] = subcommand
        payload[11] = argument
        return bytes(payload)

    def _enqueue_owner_sequence(
        self,
        label: str,
        commands: list[_OwnerReportCommand],
        on_complete: Callable[[bool], None],
    ) -> None:
        if not commands:
            on_complete(True)
            return
        self._owner_sequences.append(_OwnerCommandSequence(
            label=label,
            commands=deque(commands),
            on_complete=on_complete,
        ))

    def _finish_owner_sequence(self, success: bool) -> None:
        sequence = self._active_owner_sequence
        self._active_owner_sequence = None
        if sequence is None:
            return
        if not success:
            log.warning("macOS owner command sequence failed: %s", sequence.label)
        sequence.on_complete(success)

    def _advance_owner_commands(self) -> None:
        """Advance queued native writes without sleeping on the Cocoa owner."""

        while not self._closed:
            if self._active_owner_sequence is None:
                if not self._owner_sequences:
                    return
                self._active_owner_sequence = self._owner_sequences.popleft()
                self._active_owner_sequence.next_due_at = self._clock()
            sequence = self._active_owner_sequence
            if sequence is None:
                continue
            if self._clock() < sequence.next_due_at:
                return
            if not sequence.commands:
                self._finish_owner_sequence(True)
                continue
            command = sequence.commands.popleft()
            if self._write_native_report(
                command.native_key,
                command.payload,
            ) <= 0:
                self._finish_owner_sequence(False)
                continue
            if not sequence.commands:
                self._finish_owner_sequence(True)
                continue
            sequence.next_due_at = self._clock() + max(
                0.0,
                command.delay_after_s,
            )
            if command.delay_after_s > 0:
                return

    def _report_mode_commands(
        self,
        key: int,
        mode: int,
    ) -> list[_OwnerReportCommand]:
        commands = [_OwnerReportCommand(
            key,
            self._subcommand_payload(hid_reader.SUBCMD_ENABLE_IMU, 0x00, 0),
            REPORT_MODE_SET_INTERVAL_S,
        )]
        commands.extend(
            _OwnerReportCommand(
                key,
                self._subcommand_payload(
                    hid_reader.SUBCMD_SET_REPORT_MODE,
                    mode,
                    packet_num,
                ),
                (
                    REPORT_MODE_SET_INTERVAL_S
                    if packet_num < REPORT_MODE_SET_ATTEMPTS
                    else 0.0
                ),
            )
            for packet_num in range(1, REPORT_MODE_SET_ATTEMPTS + 1)
        )
        return commands

    def _initial_joycon_commands(self, key: int) -> list[_OwnerReportCommand]:
        settle = hid_reader.SUBCOMMAND_SETTLE_S
        commands = [
            _OwnerReportCommand(
                key,
                self._subcommand_payload(hid_reader.SUBCMD_ENABLE_IMU, 0x01, 0),
                settle,
            ),
            _OwnerReportCommand(
                key,
                self._subcommand_payload(
                    hid_reader.SUBCMD_ENABLE_VIBRATION,
                    0x01,
                    1,
                ),
                settle,
            ),
            _OwnerReportCommand(
                key,
                self._subcommand_payload(
                    hid_reader.SUBCMD_SET_REPORT_MODE,
                    hid_reader.SUBCMD_ARG_FULL_REPORT,
                    2,
                ),
                settle,
            ),
        ]
        commands.extend(
            _OwnerReportCommand(
                key,
                self._subcommand_payload(
                    hid_reader.SUBCMD_SET_PLAYER_LIGHTS,
                    hid_reader.SUBCMD_ARG_PLAYER_1,
                    3 + attempt,
                ),
                (
                    settle
                    if attempt + 1 < hid_reader.PLAYER_LIGHT_SET_ATTEMPTS
                    else 0.0
                ),
            )
            for attempt in range(hid_reader.PLAYER_LIGHT_SET_ATTEMPTS)
        )
        return commands

    def _schedule_initial_joycon_handshake(self, key: int) -> None:
        self._initializing_joycons.add(key)

        def completed(success: bool) -> None:
            self._initializing_joycons.discard(key)
            if not success and key in self._native_refs:
                self._retire_device(
                    key,
                    error=OSError("initial macOS Joy-Con handshake failed"),
                )
            self._reconcile_joycon_arbitration()

        self._enqueue_owner_sequence(
            f"initialize Joy-Con {key}",
            self._initial_joycon_commands(key),
            completed,
        )

    def _restore_full_report_then_reconcile(self, key: int) -> None:
        self._active_joycon_key = None
        self._standby_joycon_key = None
        self._pending_standby_joycon_key = None
        self._active_switch_suppress_until = 0.0
        if key not in self._native_refs:
            self._reconciling_arbitration = False
            self._reconcile_joycon_arbitration()
            return

        def restored(_success: bool) -> None:
            self._reconciling_arbitration = False
            self._reconcile_joycon_arbitration()

        self._enqueue_owner_sequence(
            f"restore full-report Joy-Con {key}",
            self._report_mode_commands(
                key,
                hid_reader.SUBCMD_ARG_FULL_REPORT,
            ),
            restored,
        )

    def _reconcile_joycon_arbitration(self) -> None:
        if (
            self._closed
            or self._reconciling_arbitration
            or self._initializing_joycons
        ):
            return
        joycon_keys = [
            key
            for key, product_id in self._devices.items()
            if product_id in hid_reader.NINTENDO_PRODUCT_IDS
        ]
        iine_present = IINE_PRODUCT_ID in self._devices.values()
        should_arbitrate = len(joycon_keys) == 2 and iine_present
        if not should_arbitrate:
            standby = self._standby_joycon_key
            if standby in joycon_keys:
                self._reconciling_arbitration = True
                self._restore_full_report_then_reconcile(standby)
            else:
                self._active_joycon_key = None
                self._standby_joycon_key = None
                self._active_switch_suppress_until = 0.0
            return
        if (
            self._active_joycon_key in joycon_keys
            and self._standby_joycon_key in joycon_keys
        ):
            return
        active = max(
            joycon_keys,
            key=lambda key: (
                self._last_activity_at.get(key, 0.0),
                self._devices.get(key) == hid_reader.JOYCON_R_PRODUCT_ID,
            ),
        )
        standby = next(key for key in joycon_keys if key != active)
        self._reconciling_arbitration = True
        self._pending_standby_joycon_key = standby
        commands = self._report_mode_commands(standby, SIMPLE_HID_REPORT_MODE)
        commands.extend(self._report_mode_commands(
            active,
            hid_reader.SUBCMD_ARG_FULL_REPORT,
        ))

        def entered(success: bool) -> None:
            if (
                success
                and active in self._native_refs
                and standby in self._native_refs
                and IINE_PRODUCT_ID in self._devices.values()
            ):
                self._active_joycon_key = active
                self._standby_joycon_key = standby
                self._pending_standby_joycon_key = None
                self._active_switch_suppress_until = (
                    self._clock() + ACTIVE_SIDE_SWITCH_SUPPRESS_S
                )
                self._reconciling_arbitration = False
                log.info(
                    "macOS three-controller arbitration active=%s standby=%s",
                    _descriptor_for_product(self._devices[active]).display_name,
                    _descriptor_for_product(self._devices[standby]).display_name,
                )
                if self._on_ready is not None:
                    self._on_ready(standby, self._devices[standby])
                return
            self._restore_full_report_then_reconcile(standby)

        self._enqueue_owner_sequence(
            "enter macOS three-controller policy",
            commands,
            entered,
        )

    def _switch_active_joycon(self, target: int) -> None:
        previous = self._active_joycon_key
        if (
            self._reconciling_arbitration
            or previous is None
            or target == previous
            or target != self._standby_joycon_key
        ):
            return
        self._reconciling_arbitration = True
        self._pending_standby_joycon_key = previous
        commands = self._report_mode_commands(previous, SIMPLE_HID_REPORT_MODE)
        commands.extend(self._report_mode_commands(
            target,
            hid_reader.SUBCMD_ARG_FULL_REPORT,
        ))

        def switched(success: bool) -> None:
            if (
                success
                and previous in self._native_refs
                and target in self._native_refs
            ):
                self._active_joycon_key = target
                self._standby_joycon_key = previous
                self._pending_standby_joycon_key = None
                self._active_switch_suppress_until = (
                    self._clock() + ACTIVE_SIDE_SWITCH_SUPPRESS_S
                )
                self._reconciling_arbitration = False
                log.info(
                    "macOS three-controller active Joy-Con switched %s -> %s",
                    _descriptor_for_product(self._devices[previous]).display_name,
                    _descriptor_for_product(self._devices[target]).display_name,
                )
                return
            self._restore_full_report_then_reconcile(previous)

        self._enqueue_owner_sequence(
            f"switch active Joy-Con {previous} -> {target}",
            commands,
            switched,
        )

    def pump(self) -> None:
        """Advance owner commands and low-frequency recovery without blocking."""

        self._advance_owner_commands()
        if self._active_owner_sequence is not None or self._owner_sequences:
            return
        now = self._clock()
        if now - self._last_recovery_pump_at < RECOVERY_PUMP_INTERVAL_S:
            return
        self._last_recovery_pump_at = now
        self.recover_silent_joycons()

    def recover_silent_joycons(self) -> None:
        now = self._clock()
        for key, product_id in tuple(self._devices.items()):
            if product_id not in hid_reader.NINTENDO_PRODUCT_IDS:
                continue
            if key == self._standby_joycon_key:
                continue
            last_report = self._last_report_at.get(
                key,
                self._matched_at.get(key, now),
            )
            if (
                now - last_report < hid_reader.SILENT_RECOVERY_INTERVAL_S
                or now - self._last_write_at.get(key, 0.0)
                < hid_reader.SILENT_RECOVERY_INTERVAL_S
            ):
                continue
            try:
                hid_reader.send_keep_alive(_NativeWriter(self, key))
            except OSError as exc:
                self._retire_device(key, error=exc)
                log.warning(
                    "macOS shared Joy-Con recovery write failed",
                    exc_info=True,
                )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        manager = getattr(self, "_manager", None)
        if manager:
            self._io.IOHIDManagerUnscheduleFromRunLoop(
                manager,
                self._run_loop,
                self._run_loop_mode,
            )
            self._io.IOHIDManagerClose(manager, 0)
            self._cf.CFRelease(manager)
            self._manager = None
        self._buffers.clear()
        self._devices.clear()
        self._native_refs.clear()
        self._trace_simple.clear()
        self._last_activity_at.clear()
        self._owner_sequences.clear()
        self._active_owner_sequence = None
        self._initializing_joycons.clear()
        self._active_joycon_key = None
        self._standby_joycon_key = None
        self._pending_standby_joycon_key = None


class MainThreadMacControllerBackend:
    """Thread-safe cache around the one Cocoa-owned native runtime."""

    def __init__(
        self,
        *,
        runtime_factory=_IOKitMacControllerRuntime,
        scheduler=None,
    ) -> None:
        if scheduler is None:
            from PyObjCTools import AppHelper  # type: ignore[import-not-found]

            scheduler = AppHelper.callAfter
        self._scheduler = scheduler
        self._owner_thread_id = threading.get_ident()
        self._lock = threading.Lock()
        self._records: dict[str, _DeviceRecord] = {}
        self._closed = False
        self._runtime = runtime_factory(
            self._connected,
            self._report,
            self._disconnected,
        )
        set_ready_callback = getattr(self._runtime, "set_ready_callback", None)
        if callable(set_ready_callback):
            set_ready_callback(self._ready)

    def _assert_owner_thread(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            raise RuntimeError("macOS controller runtime requires its owner thread")

    def _connected(self, native_key: int, product_id: int) -> None:
        descriptor = _descriptor_for_product(product_id)
        if descriptor is None:
            return
        with self._lock:
            if self._closed:
                return
            old = self._records.get(descriptor.id)
            if old is not None:
                old.reports.publish_error(ConnectionError("Controller replaced"))
            self._records[descriptor.id] = _DeviceRecord(
                descriptor=descriptor,
                native_key=native_key,
                reports=_RawReportHandle(),
            )

    def _report(self, native_key: int, product_id: int, report: bytes) -> None:
        descriptor = _descriptor_for_product(product_id)
        if descriptor is None:
            return
        if not _is_valid_input_report(product_id, report):
            return
        with self._lock:
            record = self._records.get(descriptor.id)
            if record is None or record.native_key != native_key or self._closed:
                return
            record.ready = True
            handle = record.reports
        handle.publish(report)

    def _ready(self, native_key: int, product_id: int) -> None:
        descriptor = _descriptor_for_product(product_id)
        if descriptor is None:
            return
        with self._lock:
            record = self._records.get(descriptor.id)
            if record is None or record.native_key != native_key or self._closed:
                return
            record.ready = True

    def _disconnected(self, native_key: int, product_id: int) -> None:
        descriptor = _descriptor_for_product(product_id)
        if descriptor is None:
            return
        with self._lock:
            record = self._records.get(descriptor.id)
            if record is None or record.native_key != native_key:
                return
            self._records.pop(descriptor.id, None)
        record.reports.publish_error(ConnectionError(
            f"{descriptor.display_name} disconnected"
        ))

    def pump(self) -> None:
        self._assert_owner_thread()
        if not self._closed:
            owner_pump = getattr(self._runtime, "pump", None)
            if callable(owner_pump):
                owner_pump()
            else:
                self._runtime.recover_silent_joycons()

    def discover(self) -> list[MacControllerDescriptor]:
        with self._lock:
            return [
                record.descriptor
                for record in self._records.values()
                if record.ready
            ]

    def open(self, device_id: str) -> tuple[MacControllerDescriptor, _RawReportHandle]:
        with self._lock:
            record = self._records.get(device_id)
            if record is None or not record.ready:
                raise RuntimeError(f"macOS controller not ready: {device_id}")
            return record.descriptor, record.reports

    def queue_write(self, device_id: str, data: bytes) -> int:
        with self._lock:
            record = self._records.get(device_id)
            if record is None:
                return -1
            native_key = record.native_key
        self._scheduler(self._runtime.write_report, native_key, bytes(data))
        return len(data)

    def close(self) -> None:
        self._assert_owner_thread()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            records = tuple(self._records.values())
            self._records.clear()
        for record in records:
            record.reports.publish_error(ConnectionError(
                "macOS controller backend closed"
            ))
        self._runtime.close()


class _MacJoyConDeviceProxy:
    def __init__(
        self,
        backend: MainThreadMacControllerBackend,
        device_id: str,
        reports: _RawReportHandle,
    ) -> None:
        self._backend = backend
        self._device_id = device_id
        self._reports = reports
        self._nonblocking = False
        self._closed = threading.Event()

    def set_nonblocking(self, value: bool) -> None:
        self._nonblocking = bool(value)

    def read(self, _length: int):
        if self._closed.is_set():
            raise OSError("macOS Joy-Con proxy closed")
        # This is a cache wait, not a native HID read. Keep it bounded so a
        # hot-disconnect or daemon stop cannot strand a worker thread.
        report = self._reports.read_report(8)
        if self._closed.is_set():
            raise OSError("macOS Joy-Con proxy closed")
        return list(report)

    def write(self, data: bytes) -> int:
        if self._closed.is_set():
            return -1
        return self._backend.queue_write(self._device_id, data)

    def close(self) -> None:
        self._closed.set()
        self._reports.wake()


class MacIineSharedSession:
    def __init__(
        self,
        reports: _RawReportHandle,
        info: DeviceInfo,
        battery=None,
    ) -> None:
        self._reports = reports
        self.info = info
        self._battery = battery
        self._stop = threading.Event()
        self._latest_battery = -1
        self._latest_charging = False

    def request_stop(self) -> None:
        self._stop.set()
        self._reports.wake()

    def read_states(self, settings: InputReadSettings) -> Iterator[ControllerState]:
        del settings
        while not self._stop.is_set():
            report = self._reports.read_report(50)
            if self._stop.is_set():
                return
            if not report:
                continue
            try:
                state = parse_iine_report(report)
            except ValueError:
                continue
            battery, charging = (-1, False)
            if self._battery is not None:
                try:
                    battery, charging = self._battery.read()
                except Exception:  # noqa: BLE001 - optional cache
                    pass
            self._latest_battery = battery
            self._latest_charging = charging
            yield ControllerState(
                buttons=state.buttons,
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
        self.request_stop()
        battery = self._battery
        self._battery = None
        if battery is not None:
            try:
                deactivate = getattr(battery, "deactivate", None)
                if callable(deactivate):
                    deactivate()
            except Exception:  # noqa: BLE001 - input cleanup must complete
                pass


class MacControllerInputAdapter:
    name = "macos-shared-iohid"

    def __init__(self, backend: MainThreadMacControllerBackend, battery=None) -> None:
        self._backend = backend
        self._battery = battery

    @classmethod
    def _info(cls, descriptor: MacControllerDescriptor) -> DeviceInfo:
        if descriptor.product_id == hid_reader.JOYCON_L_PRODUCT_ID:
            family = JOYCON_L_DEVICE_DEFINITION.family
            return DeviceInfo(
                id=descriptor.id,
                display_name=family.display_name,
                adapter_name=cls.name,
                layout_id=family.layout_id,
                controls=family.controls,
                capabilities=family.capabilities,
                physical_id=descriptor.id,
                auto_open_siblings=True,
            )
        if descriptor.product_id == hid_reader.JOYCON_R_PRODUCT_ID:
            family = JOYCON_R_DEVICE_DEFINITION.family
            return DeviceInfo(
                id=descriptor.id,
                display_name=family.display_name,
                adapter_name=cls.name,
                layout_id=family.layout_id,
                controls=family.controls,
                capabilities=family.capabilities,
                physical_id=descriptor.id,
                auto_open_siblings=True,
            )
        family = IINE_MINI_DEVICE_DEFINITION.family
        return DeviceInfo(
            id=descriptor.id,
            display_name=family.display_name,
            adapter_name=cls.name,
            layout_id=family.layout_id,
            controls=family.controls,
            capabilities=family.capabilities,
            physical_id=descriptor.id,
            auto_open_siblings=True,
        )

    def discover(self) -> list[DeviceInfo]:
        return [self._info(descriptor) for descriptor in self._backend.discover()]

    def open(self, device_id: str | None = None):
        available = self._backend.discover()
        if device_id is None:
            if not available:
                raise RuntimeError("No supported macOS controller found")
            device_id = available[0].id
        descriptor, reports = self._backend.open(device_id)
        info = self._info(descriptor)
        if descriptor.product_id in hid_reader.NINTENDO_PRODUCT_IDS:
            proxy = _MacJoyConDeviceProxy(self._backend, descriptor.id, reports)
            proxy.set_nonblocking(False)
            return JoyConHidSession(
                proxy,
                descriptor.product_id,
                info,
                allow_initial_silence=True,
            )
        if self._battery is not None:
            try:
                self._battery.refresh()
            except Exception:  # noqa: BLE001 - input must remain live
                pass
        return MacIineSharedSession(reports, info, self._battery)
