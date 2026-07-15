"""Exact macOS report identity and parser for the IINE Gamebrick Mini."""

from __future__ import annotations

from .state import Button, ControllerState


IINE_VENDOR_ID = 0x4353
IINE_PRODUCT_ID = 0x9B09
IINE_MANUFACTURER = "zhuhai_jieli"
IINE_PRODUCT_NAME = "wireless controller"
# Preserve the v0.0.5 preview identity across the input-transport repair.
IINE_DEVICE_ID = "iine-hid:4353:9b09"
IINE_CONTROLS = (
    Button.A.value,
    Button.B.value,
    Button.UP.value,
    Button.DOWN.value,
    Button.LEFT.value,
    Button.RIGHT.value,
)
IINE_IOHID_MATCHING = {
    "VendorID": IINE_VENDOR_ID,
    "ProductID": IINE_PRODUCT_ID,
    "DeviceUsagePage": 1,
    "DeviceUsage": 5,
    "Manufacturer": IINE_MANUFACTURER,
    "Product": "Wireless Controller",
}

_DPAD_BUTTONS = {
    0: (Button.UP,),
    1: (Button.UP, Button.RIGHT),
    2: (Button.RIGHT,),
    3: (Button.DOWN, Button.RIGHT),
    4: (Button.DOWN,),
    5: (Button.DOWN, Button.LEFT),
    6: (Button.LEFT,),
    7: (Button.UP, Button.LEFT),
    15: (),
}


def parse_iine_report(report: bytes | bytearray | list[int]) -> ControllerState:
    """Parse the observed macOS IINE report into its six physical controls."""
    data = bytes(report)
    if len(data) != 10 or data[0] != 0x01:
        raise ValueError("Unsupported IINE HID input report")

    hat = data[7] & 0x0F
    if hat not in _DPAD_BUTTONS:
        raise ValueError("Unsupported IINE d-pad value")
    buttons: set[Button] = set(_DPAD_BUTTONS[hat])
    face = data[8]
    if face & 0x01:
        buttons.add(Button.A)
    if face & 0x02:
        buttons.add(Button.B)
    return ControllerState(buttons=frozenset(buttons))
