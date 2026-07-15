"""Non-blocking CoreBluetooth battery reader for macOS controllers."""

from __future__ import annotations

import logging
import threading
from typing import Callable

import CoreBluetooth as CB  # type: ignore[import-not-found]
import objc  # type: ignore[import-not-found]
from Foundation import NSObject  # type: ignore[import-not-found]
from PyObjCTools import AppHelper  # type: ignore[import-not-found]

from joytype.macos_iine import IINE_PRODUCT_ID, IINE_VENDOR_ID


log = logging.getLogger(__name__)

BATTERY_SERVICE_UUID = "180F"
BATTERY_LEVEL_UUID = "2A19"
DEVICE_INFORMATION_SERVICE_UUID = "180A"
PNP_ID_UUID = "2A50"
IINE_BLUETOOTH_NAME = "Wireless Controller"


def _pnp_vendor_product(value: object) -> tuple[int, int] | None:
    """Return the standard GATT PnP vendor/product pair, if complete."""

    try:
        data = bytes(value) if value is not None else b""
    except (TypeError, ValueError):
        return None
    if len(data) < 7:
        return None
    return int.from_bytes(data[1:3], "little"), int.from_bytes(data[3:5], "little")


class _BatteryDelegate(NSObject):
    """CoreBluetooth callbacks; all methods execute on the macOS main queue."""

    def initWithOwner_name_(self, owner, name):
        self = objc.super(_BatteryDelegate, self).init()
        if self is None:
            return None
        self._owner = owner
        self._target_name = str(name).strip().casefold()
        self._manager = None
        self._peripheral = None
        self._battery_characteristic = None
        self._identity_verified = False
        self._notify_enabled = False
        return self

    def setManager_(self, manager):
        self._manager = manager

    def _clear_candidate(self):
        peripheral = self._peripheral
        characteristic = self._battery_characteristic
        if peripheral is not None and characteristic is not None and self._notify_enabled:
            try:
                peripheral.setNotifyValue_forCharacteristic_(False, characteristic)
            except Exception:  # noqa: BLE001 - cleanup must stay best-effort
                pass
        self._peripheral = None
        self._battery_characteristic = None
        self._identity_verified = False
        self._notify_enabled = False
        self._owner._update_battery(-1)  # noqa: SLF001 - callback contract

    def deactivate(self):
        self._clear_candidate()

    def _start_battery_reads(self):
        if not self._owner._is_active() or not self._identity_verified:  # noqa: SLF001
            return
        peripheral = self._peripheral
        characteristic = self._battery_characteristic
        if peripheral is None or characteristic is None:
            return
        peripheral.readValueForCharacteristic_(characteristic)
        if (
            not self._notify_enabled
            and characteristic.properties() & CB.CBCharacteristicPropertyNotify
        ):
            peripheral.setNotifyValue_forCharacteristic_(True, characteristic)
            self._notify_enabled = True

    def refresh(self):
        if not self._owner._is_active():  # noqa: SLF001 - callback contract
            return
        manager = self._manager
        if manager is None or manager.state() != CB.CBManagerStatePoweredOn:
            return
        battery_service = CB.CBUUID.UUIDWithString_(BATTERY_SERVICE_UUID)
        identity_service = CB.CBUUID.UUIDWithString_(DEVICE_INFORMATION_SERVICE_UUID)
        peripherals = manager.retrieveConnectedPeripheralsWithServices_([battery_service])
        matches = [
            item
            for item in peripherals
            if str(item.name() or "").strip().casefold() == self._target_name
        ]
        if len(matches) != 1:
            report = log.warning if len(matches) > 1 else log.debug
            report(
                "macOS IINE battery identity is ambiguous: %d named candidate(s)",
                len(matches),
            )
            self._clear_candidate()
            return
        peripheral = matches[0]
        if peripheral != self._peripheral:
            self._clear_candidate()
            self._peripheral = peripheral
        peripheral.setDelegate_(self)
        if peripheral.state() == CB.CBPeripheralStateConnected:
            peripheral.discoverServices_([battery_service, identity_service])
        elif peripheral.state() != CB.CBPeripheralStateConnecting:
            manager.connectPeripheral_options_(peripheral, None)

    def centralManagerDidUpdateState_(self, manager):
        if manager.state() == CB.CBManagerStatePoweredOn:
            self.refresh()
        elif manager.state() in (
            CB.CBManagerStatePoweredOff,
            CB.CBManagerStateUnauthorized,
            CB.CBManagerStateUnsupported,
        ):
            self._owner._update_battery(-1)  # noqa: SLF001 - callback contract

    def centralManager_didConnectPeripheral_(self, manager, peripheral):
        del manager
        if not self._owner._is_active() or peripheral != self._peripheral:  # noqa: SLF001
            return
        peripheral.discoverServices_([
            CB.CBUUID.UUIDWithString_(BATTERY_SERVICE_UUID),
            CB.CBUUID.UUIDWithString_(DEVICE_INFORMATION_SERVICE_UUID),
        ])

    def centralManager_didFailToConnectPeripheral_error_(
        self,
        manager,
        peripheral,
        error,
    ):
        del manager
        if peripheral != self._peripheral:
            return
        log.debug("IINE CoreBluetooth battery connection failed: %s", error)
        self._clear_candidate()

    def centralManager_didDisconnectPeripheral_error_(
        self,
        manager,
        peripheral,
        error,
    ):
        del manager, error
        if peripheral == self._peripheral:
            self._clear_candidate()

    def peripheral_didDiscoverServices_(self, peripheral, error):
        if not self._owner._is_active() or peripheral != self._peripheral:  # noqa: SLF001
            return
        if error is not None:
            log.debug("IINE battery-service discovery failed: %s", error)
            self._clear_candidate()
            return
        battery_service = CB.CBUUID.UUIDWithString_(BATTERY_SERVICE_UUID)
        identity_service = CB.CBUUID.UUIDWithString_(DEVICE_INFORMATION_SERVICE_UUID)
        for service in peripheral.services() or ():
            if service.UUID() == battery_service:
                peripheral.discoverCharacteristics_forService_(
                    [CB.CBUUID.UUIDWithString_(BATTERY_LEVEL_UUID)],
                    service,
                )
            elif service.UUID() == identity_service:
                peripheral.discoverCharacteristics_forService_(
                    [CB.CBUUID.UUIDWithString_(PNP_ID_UUID)],
                    service,
                )

    def peripheral_didDiscoverCharacteristicsForService_error_(
        self,
        peripheral,
        service,
        error,
    ):
        if not self._owner._is_active() or peripheral != self._peripheral:  # noqa: SLF001
            return
        if error is not None:
            log.debug("IINE battery characteristic discovery failed: %s", error)
            self._clear_candidate()
            return
        battery_uuid = CB.CBUUID.UUIDWithString_(BATTERY_LEVEL_UUID)
        pnp_uuid = CB.CBUUID.UUIDWithString_(PNP_ID_UUID)
        for characteristic in service.characteristics() or ():
            if characteristic.UUID() == battery_uuid:
                self._battery_characteristic = characteristic
                self._start_battery_reads()
            elif characteristic.UUID() == pnp_uuid:
                peripheral.readValueForCharacteristic_(characteristic)

    def peripheral_didUpdateValueForCharacteristic_error_(
        self,
        peripheral,
        characteristic,
        error,
    ):
        if not self._owner._is_active() or peripheral != self._peripheral:  # noqa: SLF001
            return
        if error is not None:
            log.debug("IINE battery read failed: %s", error)
            return
        characteristic_uuid = characteristic.UUID()
        pnp_uuid = CB.CBUUID.UUIDWithString_(PNP_ID_UUID)
        if characteristic_uuid == pnp_uuid:
            identity = _pnp_vendor_product(characteristic.value())
            self._identity_verified = identity == (IINE_VENDOR_ID, IINE_PRODUCT_ID)
            if not self._identity_verified:
                log.warning("macOS battery candidate failed IINE PnP identity validation")
                self._owner._update_battery(-1)  # noqa: SLF001 - callback contract
                return
            self._start_battery_reads()
            return
        if characteristic_uuid != CB.CBUUID.UUIDWithString_(BATTERY_LEVEL_UUID):
            return
        if not self._identity_verified:
            return
        value = characteristic.value()
        data = bytes(value) if value is not None else b""
        if data:
            self._owner._update_battery(data[0])  # noqa: SLF001 - callback contract


class _CoreBluetoothRuntime:
    def __init__(self, owner: "MacBluetoothBattery", name: str) -> None:
        self._delegate = _BatteryDelegate.alloc().initWithOwner_name_(owner, name)
        self._manager = CB.CBCentralManager.alloc().initWithDelegate_queue_(
            self._delegate,
            None,
        )
        self._delegate.setManager_(self._manager)

    def refresh(self) -> None:
        AppHelper.callAfter(self._delegate.refresh)

    def deactivate(self) -> None:
        AppHelper.callAfter(self._delegate.deactivate)


class MacBluetoothBattery:
    """Thread-safe cached battery percentage fed by CoreBluetooth callbacks."""

    def __init__(
        self,
        *,
        name: str = IINE_BLUETOOTH_NAME,
        runtime_factory: Callable[["MacBluetoothBattery", str], object] = (
            _CoreBluetoothRuntime
        ),
    ) -> None:
        self._lock = threading.Lock()
        self._battery = -1
        self._active = False
        self._runtime = runtime_factory(self, name)

    def _is_active(self) -> bool:
        with self._lock:
            return self._active

    def _update_battery(self, value: int) -> None:
        try:
            normalized = int(value)
        except (TypeError, ValueError):
            normalized = -1
        if not 0 <= normalized <= 100:
            normalized = -1
        with self._lock:
            if not self._active:
                return
            self._battery = normalized
        if normalized >= 0:
            log.info("macOS IINE battery updated: %d%%", normalized)

    def refresh(self) -> None:
        with self._lock:
            self._active = True
        refresh = getattr(self._runtime, "refresh", None)
        if callable(refresh):
            refresh()

    def deactivate(self) -> None:
        with self._lock:
            self._active = False
            self._battery = -1
        deactivate = getattr(self._runtime, "deactivate", None)
        if callable(deactivate):
            deactivate()

    def read(self) -> tuple[int, bool]:
        with self._lock:
            return self._battery, False
