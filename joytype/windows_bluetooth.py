"""Windows Bluetooth battery fallback for controllers hidden behind SDL."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes


log = logging.getLogger(__name__)

BATTERY_PROPERTY_KEY = "{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2"
WIRELESS_CONTROLLER_FRIENDLY_NAME = "Wireless Controller"

_BLUETOOTH_DEVICE_CLASS = "e0cbf06c-cd8b-4647-bb8a-263b43f0f974"
_FRIENDLY_NAME_PROPERTY = "a45c254e-df1c-4efd-8020-67d146a850e0"


class _Guid(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, value: str) -> "_Guid":
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


class _SpDevinfoData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("ClassGuid", _Guid),
        ("DevInst", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


class _Devpropkey(ctypes.Structure):
    _fields_ = [("fmtid", _Guid), ("pid", wintypes.DWORD)]


def _configure_setupapi(setupapi) -> None:
    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_Guid),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
    setupapi.SetupDiEnumDeviceInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(_SpDevinfoData),
    ]
    setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    setupapi.SetupDiGetDevicePropertyW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_SpDevinfoData),
        ctypes.POINTER(_Devpropkey),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_ubyte),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetDevicePropertyW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL


def _read_setupapi_property(setupapi, handle, info, key) -> bytes | None:
    prop_type = wintypes.DWORD()
    required = wintypes.DWORD()
    buffer = (ctypes.c_ubyte * 512)()
    if not setupapi.SetupDiGetDevicePropertyW(
        handle,
        ctypes.byref(info),
        ctypes.byref(key),
        ctypes.byref(prop_type),
        buffer,
        len(buffer),
        ctypes.byref(required),
        0,
    ):
        return None
    return bytes(buffer[: required.value])


def _query_windows_bluetooth_battery_percent_native(
    friendly_name: str,
) -> int:
    """Read one exact Bluetooth Device property without spawning PowerShell."""

    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    _configure_setupapi(setupapi)
    bluetooth_class = _Guid.parse(_BLUETOOTH_DEVICE_CLASS)
    friendly_key = _Devpropkey(_Guid.parse(_FRIENDLY_NAME_PROPERTY), 14)
    battery_key = _Devpropkey(_Guid.parse(BATTERY_PROPERTY_KEY.split()[0]), 2)
    handle = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(bluetooth_class),
        None,
        None,
        2,  # DIGCF_PRESENT
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    matches: list[int] = []
    try:
        index = 0
        while True:
            info = _SpDevinfoData(cbSize=ctypes.sizeof(_SpDevinfoData))
            if not setupapi.SetupDiEnumDeviceInfo(
                handle,
                index,
                ctypes.byref(info),
            ):
                error = ctypes.get_last_error()
                if error == 259:  # ERROR_NO_MORE_ITEMS
                    break
                raise ctypes.WinError(error)
            index += 1
            raw_name = _read_setupapi_property(
                setupapi,
                handle,
                info,
                friendly_key,
            )
            if raw_name is None:
                continue
            name = raw_name.decode("utf-16-le").rstrip("\0")
            if name != friendly_name:
                continue
            raw_value = _read_setupapi_property(
                setupapi,
                handle,
                info,
                battery_key,
            )
            value = (
                int.from_bytes(raw_value, "little")
                if raw_value
                else -1
            )
            matches.append(value if 0 <= value <= 100 else -1)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(handle)
    return matches[0] if len(matches) == 1 else -1


def _query_windows_bluetooth_battery_percent_powershell(
    friendly_name: str,
) -> int:
    """Compatibility fallback when the native SetupAPI call is unavailable."""

    escaped_name = str(friendly_name).replace("'", "''")
    script = (
        "$values=@(Get-PnpDevice -Class Bluetooth -PresentOnly "
        "-ErrorAction SilentlyContinue|Where-Object{$_.FriendlyName -eq '"
        + escaped_name
        + "'}|ForEach-Object{Get-PnpDeviceProperty -InstanceId $_.InstanceId "
        "-KeyName '"
        + BATTERY_PROPERTY_KEY
        + "' -ErrorAction SilentlyContinue}|Where-Object{$_.Type -ne 'Empty'}|"
        "ForEach-Object{[int]$_.Data});"
        "if($values.Count -eq 1){[Console]::Out.Write($values[0])}"
    )
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        value = int(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        return -1
    return value if 0 <= value <= 100 else -1


def query_windows_bluetooth_battery_percent(
    friendly_name: str = WIRELESS_CONTROLLER_FRIENDLY_NAME,
) -> int:
    """Return the sole matching Windows Bluetooth battery percentage."""
    if os.name != "nt":
        return -1
    try:
        return _query_windows_bluetooth_battery_percent_native(
            friendly_name,
        )
    except (AttributeError, OSError):
        log.debug("native Windows Bluetooth battery query failed", exc_info=True)
        return _query_windows_bluetooth_battery_percent_powershell(friendly_name)


class WindowsBluetoothBattery:
    """Non-blocking, low-frequency cache around Windows' Bluetooth property."""

    def __init__(
        self,
        *,
        query: Callable[[], int] | None = None,
        friendly_name: str = WIRELESS_CONTROLLER_FRIENDLY_NAME,
        stale_after_s: float = 30.0,
        max_stale_s: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._query = query or (
            lambda: query_windows_bluetooth_battery_percent(friendly_name)
        )
        self._stale_after_s = max(1.0, float(stale_after_s))
        self._max_stale_s = max(self._stale_after_s, float(max_stale_s))
        self._clock = clock
        self._battery = -1
        self._refreshed_at = float("-inf")
        self._last_valid_at = float("-inf")
        self._refreshing = False
        self._generation = 0
        self._lock = threading.Lock()

    def refresh(self) -> int:
        with self._lock:
            generation = self._generation
        query_started_at = time.perf_counter()
        log.info(
            "Windows IINE battery query start generation=%d query_at=%.6f",
            generation,
            query_started_at,
        )
        try:
            value = int(self._query())
        except Exception:  # noqa: BLE001 - platform fallback must stay optional
            log.debug("Windows Bluetooth battery refresh failed", exc_info=True)
            value = -1
        if not 0 <= value <= 100:
            value = -1
        query_finished_at = time.perf_counter()
        with self._lock:
            now = self._clock()
            if generation != self._generation:
                log.info(
                    "Windows IINE battery query result generation=%d value=%d "
                    "applied=false result_at=%.6f duration_ms=%.1f",
                    generation,
                    value,
                    query_finished_at,
                    (query_finished_at - query_started_at) * 1000.0,
                )
                return self._battery
            self._refreshed_at = now
            if value >= 0:
                self._battery = value
                self._last_valid_at = now
            elif now - self._last_valid_at > self._max_stale_s:
                self._battery = -1
            self._refreshing = False
            cached = self._battery
        log.info(
            "Windows IINE battery query result generation=%d value=%d cached=%d "
            "applied=true result_at=%.6f duration_ms=%.1f",
            generation,
            value,
            cached,
            query_finished_at,
            (query_finished_at - query_started_at) * 1000.0,
        )
        return cached

    def reset(self) -> None:
        """Discard cached ownership when the IINE device session ends."""
        with self._lock:
            self._generation += 1
            self._battery = -1
            self._refreshed_at = float("-inf")
            self._last_valid_at = float("-inf")
            self._refreshing = False

    def _refresh_in_background(self) -> None:
        threading.Thread(
            target=self.refresh,
            name="joytype-bluetooth-battery",
            daemon=True,
        ).start()

    def prime(self) -> None:
        """Start a cold-cache refresh before the UI needs the first value."""

        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        self._refresh_in_background()

    def read(self) -> tuple[int, bool]:
        should_refresh = False
        with self._lock:
            if (
                not self._refreshing
                and self._clock() - self._refreshed_at >= self._stale_after_s
            ):
                self._refreshing = True
                should_refresh = True
            if self._clock() - self._last_valid_at > self._max_stale_s:
                value = -1
            else:
                value = self._battery
        if should_refresh:
            self._refresh_in_background()
        return value, False
