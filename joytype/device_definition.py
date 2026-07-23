"""Validated, platform-neutral Device Definitions.

Definitions describe stable family metadata and editor presentation. Native
matching, transport, parsing, negotiation, recovery and feedback execution stay
in code-owned platform bindings.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .state import Button


HAPTIC_CLICK = "haptic.click"


def _require_text(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")


def _require_unique(values: tuple[str, ...], label: str) -> None:
    seen: set[str] = set()
    for value in values:
        _require_text(value, label)
        if value in seen:
            raise ValueError(f"duplicate {label}: {value}")
        seen.add(value)


@dataclass(frozen=True)
class DeviceFamilySpec:
    """Platform-neutral identity and normalized behavior of one Device family."""

    family_id: str
    display_name: str
    layout_id: str
    controls: tuple[str, ...]
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.family_id, "Device family ID")
        _require_text(self.display_name, "Device display name")
        _require_text(self.layout_id, "Device layout ID")
        if not self.controls:
            raise ValueError("Device family requires at least one Control")
        _require_unique(self.controls, "Control")
        _require_unique(self.capabilities, "capability")

    def to_web_contract(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "display_name": self.display_name,
            "layout_id": self.layout_id,
            "controls": list(self.controls),
            "capabilities": list(self.capabilities),
        }


@dataclass(frozen=True)
class DevicePresentationView:
    view: str
    image: str
    label: str = ""

    def __post_init__(self) -> None:
        _require_text(self.view, "presentation view")
        _require_text(self.image, "presentation image")


@dataclass(frozen=True)
class DevicePresentationControl:
    control: str
    number: str
    label: str
    group: str
    view: str
    fixed: bool = False

    def __post_init__(self) -> None:
        _require_text(self.control, "presentation Control")
        _require_text(self.number, "presentation number")
        _require_text(self.label, "presentation label")
        _require_text(self.group, "presentation group")
        _require_text(self.view, "presentation view")


@dataclass(frozen=True)
class DevicePresentationHotspot:
    control: str
    view: str
    x: float
    y: float

    def __post_init__(self) -> None:
        _require_text(self.control, "hotspot Control")
        _require_text(self.view, "hotspot view")
        if not 0 <= self.x <= 100 or not 0 <= self.y <= 100:
            raise ValueError("hotspot coordinates must be between 0 and 100")


@dataclass(frozen=True)
class DevicePresentation:
    """Editor images, labels, views and hotspots for one Device definition."""

    title: str
    default_control: str
    views: tuple[DevicePresentationView, ...]
    controls: tuple[DevicePresentationControl, ...]
    hotspots: tuple[DevicePresentationHotspot, ...]

    def __post_init__(self) -> None:
        _require_text(self.title, "presentation title")
        if not self.views:
            raise ValueError("Device presentation requires at least one view")
        if not self.controls:
            raise ValueError("Device presentation requires at least one Control")
        view_ids = tuple(view.view for view in self.views)
        control_ids = tuple(control.control for control in self.controls)
        _require_unique(view_ids, "presentation view")
        _require_unique(control_ids, "presentation Control")
        _require_unique(
            tuple(control.number for control in self.controls),
            "presentation number",
        )
        if self.default_control not in control_ids:
            raise ValueError("default presentation Control is not declared")
        controls_by_id = {control.control: control for control in self.controls}
        hotspot_pairs: set[tuple[str, str]] = set()
        for control in self.controls:
            if control.view not in view_ids:
                raise ValueError(
                    f"presentation Control {control.control} uses unknown view"
                )
        for hotspot in self.hotspots:
            control = controls_by_id.get(hotspot.control)
            if control is None:
                raise ValueError(f"hotspot uses unknown Control: {hotspot.control}")
            if hotspot.view not in view_ids:
                raise ValueError(f"hotspot uses unknown view: {hotspot.view}")
            if control.view != hotspot.view:
                raise ValueError(
                    f"hotspot view does not match Control: {hotspot.control}"
                )
            pair = (hotspot.view, hotspot.control)
            if pair in hotspot_pairs:
                raise ValueError(f"duplicate hotspot: {hotspot.control}")
            hotspot_pairs.add(pair)

    def to_web_contract(self) -> dict[str, Any]:
        images = {view.view: view.image for view in self.views}
        view_labels = {
            view.view: view.label
            for view in self.views
            if view.label
        }
        buttons: dict[str, dict[str, Any]] = {}
        for control in self.controls:
            value: dict[str, Any] = {
                "num": control.number,
                "name": control.label,
                "group": control.group,
                "view": control.view,
            }
            if control.fixed:
                value["fixed"] = True
            buttons[control.control] = value
        hotspots: dict[str, dict[str, list[float]]] = {
            view.view: {} for view in self.views
        }
        for hotspot in self.hotspots:
            hotspots[hotspot.view][hotspot.control] = [hotspot.x, hotspot.y]
        contract: dict[str, Any] = {
            "title": self.title,
            "defaultButton": self.default_control,
            "images": images,
            "buttons": buttons,
            "hotspots": hotspots,
        }
        if view_labels:
            contract["viewLabels"] = view_labels
        return contract


@dataclass(frozen=True)
class DeviceDefinition:
    family: DeviceFamilySpec
    presentation: DevicePresentation

    def __post_init__(self) -> None:
        family_controls = frozenset(self.family.controls)
        for control in self.presentation.controls:
            if not control.fixed and control.control not in family_controls:
                raise ValueError(
                    f"presentation Control {control.control} is not a normalized "
                    "family Control"
                )

    def to_web_contract(self) -> dict[str, Any]:
        return {
            "family": self.family.to_web_contract(),
            "presentation": self.presentation.to_web_contract(),
        }


JOYCON_L_DEVICE_DEFINITION = DeviceDefinition(
    family=DeviceFamilySpec(
        family_id="nintendo.joycon.left",
        display_name="Joy-Con (L)",
        layout_id="joycon-l",
        controls=tuple(
            button.value
            for button in (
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
        ),
        capabilities=(HAPTIC_CLICK,),
    ),
    presentation=DevicePresentation(
        title="JOY-CON L",
        default_control="LEFT_SL",
        views=(
            DevicePresentationView(
                "3d",
                "img/model_3d.webp?v=joycon-detail-4",
            ),
            DevicePresentationView(
                "top",
                "img/model_top.webp?v=joycon-r-2",
            ),
        ),
        controls=(
            DevicePresentationControl(
                "STICK", "01", "STICK", "FACE · STICK", "3d", fixed=True
            ),
            DevicePresentationControl("MINUS", "02", "MINUS", "FACE · MINUS", "3d"),
            DevicePresentationControl("UP", "03", "UP", "FACE · D-PAD", "3d"),
            DevicePresentationControl("DOWN", "04", "DOWN", "FACE · D-PAD", "3d"),
            DevicePresentationControl("LEFT", "05", "LEFT", "FACE · D-PAD", "3d"),
            DevicePresentationControl("RIGHT", "06", "RIGHT", "FACE · D-PAD", "3d"),
            DevicePresentationControl(
                "CAPTURE", "07", "CAPTURE", "FACE · CAPTURE", "3d"
            ),
            DevicePresentationControl("LEFT_SL", "08", "SL", "RAIL · SL", "3d"),
            DevicePresentationControl("LEFT_SR", "09", "SR", "RAIL · SR", "3d"),
            DevicePresentationControl("L", "10", "L", "TOP · L", "top"),
            DevicePresentationControl("ZL", "11", "ZL", "TOP · ZL", "top"),
        ),
        hotspots=(
            DevicePresentationHotspot("STICK", "3d", 35, 30),
            DevicePresentationHotspot("MINUS", "3d", 56, 15),
            DevicePresentationHotspot("UP", "3d", 40, 49),
            DevicePresentationHotspot("DOWN", "3d", 40, 63),
            DevicePresentationHotspot("LEFT", "3d", 32, 57),
            DevicePresentationHotspot("RIGHT", "3d", 48, 57),
            DevicePresentationHotspot("CAPTURE", "3d", 48, 74),
            DevicePresentationHotspot("LEFT_SL", "3d", 86, 31),
            DevicePresentationHotspot("LEFT_SR", "3d", 86, 61),
            DevicePresentationHotspot("L", "top", 69, 57),
            DevicePresentationHotspot("ZL", "top", 30, 20),
        ),
    ),
)


JOYCON_R_DEVICE_DEFINITION = DeviceDefinition(
    family=DeviceFamilySpec(
        family_id="nintendo.joycon.right",
        display_name="Joy-Con (R)",
        layout_id="joycon-r",
        controls=tuple(
            button.value
            for button in (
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
        ),
        capabilities=(HAPTIC_CLICK,),
    ),
    presentation=DevicePresentation(
        title="JOY-CON R",
        default_control="PLUS",
        views=(
            DevicePresentationView("3d", "img/model_3d_r.webp?v=joycon-detail-4"),
            DevicePresentationView("top", "img/model_top_r.webp?v=joycon-r-2"),
        ),
        controls=(
            DevicePresentationControl(
                "STICK", "01", "STICK", "FACE · STICK", "3d", fixed=True
            ),
            DevicePresentationControl("PLUS", "02", "PLUS", "FACE · PLUS", "3d"),
            DevicePresentationControl("X", "03", "X", "FACE · BUTTONS", "3d"),
            DevicePresentationControl("B", "04", "B", "FACE · BUTTONS", "3d"),
            DevicePresentationControl("Y", "05", "Y", "FACE · BUTTONS", "3d"),
            DevicePresentationControl("A", "06", "A", "FACE · BUTTONS", "3d"),
            DevicePresentationControl("HOME", "07", "HOME", "FACE · HOME", "3d"),
            DevicePresentationControl("RIGHT_SL", "08", "SL", "RAIL · SL", "3d"),
            DevicePresentationControl("RIGHT_SR", "09", "SR", "RAIL · SR", "3d"),
            DevicePresentationControl("R", "10", "R", "TOP · R", "top"),
            DevicePresentationControl("ZR", "11", "ZR", "TOP · ZR", "top"),
        ),
        hotspots=(
            DevicePresentationHotspot("STICK", "3d", 50, 58),
            DevicePresentationHotspot("PLUS", "3d", 40, 15),
            DevicePresentationHotspot("X", "3d", 65, 26),
            DevicePresentationHotspot("B", "3d", 64, 42),
            DevicePresentationHotspot("Y", "3d", 46, 34),
            DevicePresentationHotspot("A", "3d", 81, 34),
            DevicePresentationHotspot("HOME", "3d", 42, 79),
            DevicePresentationHotspot("RIGHT_SL", "3d", 15, 30),
            DevicePresentationHotspot("RIGHT_SR", "3d", 15, 66),
            DevicePresentationHotspot("R", "top", 50, 52),
            DevicePresentationHotspot("ZR", "top", 50, 18),
        ),
    ),
)


IINE_MINI_DEVICE_DEFINITION = DeviceDefinition(
    family=DeviceFamilySpec(
        family_id="iine.gamebrick.mini",
        display_name="IINE Gamebrick Mini",
        layout_id="iine-mini",
        controls=tuple(
            button.value
            for button in (
                Button.A,
                Button.B,
                Button.UP,
                Button.DOWN,
                Button.LEFT,
                Button.RIGHT,
            )
        ),
    ),
    presentation=DevicePresentation(
        title="IINE MINI",
        default_control="A",
        views=(
            DevicePresentationView(
                "3d",
                "img/model_iine_mini.webp?v=imagegen-1",
                label="Front view",
            ),
        ),
        controls=(
            DevicePresentationControl("A", "01", "A", "FACE · BUTTON", "3d"),
            DevicePresentationControl("B", "02", "B", "FACE · BUTTON", "3d"),
            DevicePresentationControl("UP", "03", "UP", "FACE · D-PAD", "3d"),
            DevicePresentationControl("DOWN", "04", "DOWN", "FACE · D-PAD", "3d"),
            DevicePresentationControl("LEFT", "05", "LEFT", "FACE · D-PAD", "3d"),
            DevicePresentationControl("RIGHT", "06", "RIGHT", "FACE · D-PAD", "3d"),
        ),
        hotspots=(
            DevicePresentationHotspot("A", "3d", 73, 32),
            DevicePresentationHotspot("B", "3d", 73, 67),
            DevicePresentationHotspot("UP", "3d", 34, 30),
            DevicePresentationHotspot("DOWN", "3d", 34, 70),
            DevicePresentationHotspot("LEFT", "3d", 21, 50),
            DevicePresentationHotspot("RIGHT", "3d", 50, 50),
        ),
    ),
)


DEVICE_DEFINITIONS = (
    JOYCON_L_DEVICE_DEFINITION,
    JOYCON_R_DEVICE_DEFINITION,
    IINE_MINI_DEVICE_DEFINITION,
)
_DEFINITIONS_BY_FAMILY = {
    definition.family.family_id: definition for definition in DEVICE_DEFINITIONS
}
_DEFINITIONS_BY_LAYOUT = {
    definition.family.layout_id: definition for definition in DEVICE_DEFINITIONS
}


def device_definition_for_family(family_id: str) -> DeviceDefinition | None:
    return _DEFINITIONS_BY_FAMILY.get(family_id)


def device_definition_for_layout(layout_id: str) -> DeviceDefinition | None:
    return _DEFINITIONS_BY_LAYOUT.get(layout_id)


def device_definition_web_contract() -> dict[str, Any]:
    return {
        "version": 1,
        "definitions": [
            definition.to_web_contract() for definition in DEVICE_DEFINITIONS
        ],
    }
