"""Windows Bluetooth battery fallback for controllers hidden behind SDL."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable


log = logging.getLogger(__name__)

BATTERY_PROPERTY_KEY = "{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2"
WIRELESS_CONTROLLER_FRIENDLY_NAME = "Wireless Controller"


def query_windows_bluetooth_battery_percent(
    friendly_name: str = WIRELESS_CONTROLLER_FRIENDLY_NAME,
) -> int:
    """Return the sole matching Windows Bluetooth battery percentage."""
    if os.name != "nt":
        return -1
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


class WindowsBluetoothBattery:
    """Non-blocking, low-frequency cache around Windows' Bluetooth property."""

    def __init__(
        self,
        *,
        query: Callable[[], int] | None = None,
        friendly_name: str = WIRELESS_CONTROLLER_FRIENDLY_NAME,
        stale_after_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._query = query or (
            lambda: query_windows_bluetooth_battery_percent(friendly_name)
        )
        self._stale_after_s = max(1.0, float(stale_after_s))
        self._clock = clock
        self._battery = -1
        self._updated_at = float("-inf")
        self._refreshing = False
        self._lock = threading.Lock()

    def refresh(self) -> int:
        try:
            value = int(self._query())
        except Exception:  # noqa: BLE001 - platform fallback must stay optional
            log.debug("Windows Bluetooth battery refresh failed", exc_info=True)
            value = -1
        if not 0 <= value <= 100:
            value = -1
        with self._lock:
            self._battery = value
            self._updated_at = self._clock()
            self._refreshing = False
        return value

    def _refresh_in_background(self) -> None:
        threading.Thread(
            target=self.refresh,
            name="joytype-bluetooth-battery",
            daemon=True,
        ).start()

    def read(self) -> tuple[int, bool]:
        should_refresh = False
        with self._lock:
            if (
                not self._refreshing
                and self._clock() - self._updated_at >= self._stale_after_s
            ):
                self._refreshing = True
                should_refresh = True
            value = self._battery
        if should_refresh:
            self._refresh_in_background()
        return value, False
