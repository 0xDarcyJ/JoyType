"""Normalize Host key events into stable Logical Key Tokens.

The Web Editor never interprets browser key names.  A shallow Host adapter
feeds native key identity plus an optional already-local hint into this state
machine, which owns the complete recording lifecycle and emits only logical
tokens or an explicit capability/cancellation result.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import sys
from typing import Literal, Protocol


CaptureKind = Literal["completed", "cancelled", "unsupported"]


class HostKeyCaptureAdapter(Protocol):
    """Translate Host-native key identity without exposing Desktop Effects."""

    platform_id: str

    def key_name(self, native_key: int) -> str | None:
        ...


class WindowsHostKeyCaptureAdapter:
    platform_id = "win32"

    def key_name(self, native_key: int) -> str | None:
        from . import windows_util as wu

        return wu.vk_to_name(native_key)


class MacHostKeyCaptureAdapter:
    platform_id = "darwin"

    def key_name(self, native_key: int) -> str | None:
        from . import macos_util as mu

        return mu.key_to_name(native_key)


def create_host_key_capture_adapter(
    platform: str | None = None,
) -> HostKeyCaptureAdapter:
    platform_id = platform or sys.platform
    if platform_id == "win32":
        return WindowsHostKeyCaptureAdapter()
    if platform_id == "darwin":
        return MacHostKeyCaptureAdapter()
    raise RuntimeError(f"Unsupported desktop platform: {platform_id}")


@dataclass(frozen=True, slots=True)
class NativeKeyEvent:
    """One Host-local key transition before persistence-facing normalization."""

    native_key: int | None
    logical_hint: str | None
    pressed: bool
    auto_repeat: bool = False
    native_scan_code: int | None = None
    native_modifiers: int | None = None


@dataclass(frozen=True, slots=True)
class CaptureStatus:
    """Capabilities for the active Host capture session."""

    active: bool
    platform: str
    side_specific_modifiers: str
    fn_globe: str
    ok: bool = True
    message: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class CaptureUpdate:
    """One persistence-safe update delivered to the Web Editor."""

    kind: CaptureKind
    tokens: tuple[str, ...] = ()
    reason: str = ""
    message: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "kind": self.kind,
                "tokens": list(self.tokens),
                "reason": self.reason,
                "message": self.message,
            },
            separators=(",", ":"),
        )


_ALIASES = {
    "escape": "esc",
    "return": "enter",
    "spacebar": "space",
    "del": "delete",
    "ins": "insert",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "control": "ctrl",
    "lcontrol": "lctrl",
    "rcontrol": "rctrl",
    "option": "alt",
    "menu": "alt",
    "loption": "lalt",
    "lmenu": "lalt",
    "roption": "ralt",
    "rmenu": "ralt",
    "function": "fn",
    "globe": "fn",
}

_MODIFIER_FAMILY = {
    "ctrl": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "shift": "shift",
    "lshift": "shift",
    "rshift": "shift",
    "alt": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "win": "meta",
    "lwin": "meta",
    "rwin": "meta",
    "cmd": "meta",
    "lcmd": "meta",
    "rcmd": "meta",
    "fn": "fn",
}
_MODIFIER_ORDER = {"ctrl": 0, "shift": 1, "alt": 2, "meta": 3, "fn": 4}
_SIDE_ORDER = {"": 0, "l": 1, "r": 2}

# QWindowsKeyMapper publishes the side-specific modifier state through
# QKeyEvent.nativeModifiers().  The virtual key remains the generic
# VK_SHIFT/VK_CONTROL/VK_MENU value, so consuming only nativeVirtualKey loses
# information that the platform has already reported.
_WINDOWS_MODIFIER_SIDES = {
    "shift": ((0x00000001, "lshift"), (0x00000010, "rshift")),
    "ctrl": ((0x00000002, "lctrl"), (0x00000020, "rctrl")),
    "alt": ((0x00000004, "lalt"), (0x00000040, "ralt")),
    "meta": ((0x00000008, "lwin"), (0x00000080, "rwin")),
}


def _modifier_sort_key(token: str) -> tuple[int, int, str]:
    family = _MODIFIER_FAMILY[token]
    side = token[0] if token[:1] in ("l", "r") else ""
    return (_MODIFIER_ORDER[family], _SIDE_ORDER[side], token)


class HostKeyCapture:
    """Explicit start/capture/complete/cancel/focus-loss state machine."""

    def __init__(self, adapter: HostKeyCaptureAdapter) -> None:
        self.platform = (
            "darwin" if adapter.platform_id == "darwin" else "win32"
        )
        self._adapter = adapter
        self._active = False
        self._pressed_modifiers: set[str] = set()

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> CaptureStatus:
        self._active = True
        self._pressed_modifiers.clear()
        return CaptureStatus(
            active=True,
            platform=self.platform,
            side_specific_modifiers="when_reported",
            fn_globe="best_effort" if self.platform == "darwin" else "unsupported",
        )

    def cancel(self) -> CaptureUpdate | None:
        return self._cancel("explicit")

    def focus_lost(self) -> CaptureUpdate | None:
        return self._cancel("focus_lost")

    def _cancel(self, reason: str) -> CaptureUpdate | None:
        if not self._active:
            return None
        self._reset()
        return CaptureUpdate("cancelled", reason=reason)

    def handle(self, event: NativeKeyEvent) -> CaptureUpdate | None:
        if not self._active or event.auto_repeat:
            return None

        token = self._event_token(event)
        if token is None:
            if not event.pressed:
                return None
            return CaptureUpdate(
                "unsupported",
                reason="unavailable_key",
                message=(
                    "This physical key is not available for capture on "
                    f"{self.platform}."
                ),
            )

        if token in _MODIFIER_FAMILY:
            if event.pressed:
                self._pressed_modifiers.add(token)
                return None
            token = self._released_modifier_token(token)
            # A modifier-only recording is confirmed on key-up.  Include the
            # released key even if capture began while it was already held.
            self._pressed_modifiers.add(token)
            return self._complete(self._ordered_modifiers())

        if not event.pressed:
            return None
        return self._complete((*self._ordered_modifiers(), token))

    def _event_token(self, event: NativeKeyEvent) -> str | None:
        platform_modifier = self._platform_modifier_token(event)
        if platform_modifier is not None:
            return platform_modifier
        native = None
        if event.native_key is not None:
            try:
                native = self._adapter.key_name(int(event.native_key))
            except (KeyError, OSError, TypeError, ValueError):
                native = None
        if native:
            return self._normalize_token(native)
        return self._normalize_token(event.logical_hint)

    def _platform_modifier_token(self, event: NativeKeyEvent) -> str | None:
        if self.platform != "win32" or event.native_modifiers is None:
            return None
        hint = self._normalize_token(event.logical_hint)
        if hint not in _MODIFIER_FAMILY:
            return None
        family = _MODIFIER_FAMILY[hint]
        matches = [
            token
            for mask, token in _WINDOWS_MODIFIER_SIDES.get(family, ())
            if int(event.native_modifiers) & mask
        ]
        return matches[0] if len(matches) == 1 else None

    def _released_modifier_token(self, token: str) -> str:
        """Recover a key-up side from the matching captured key-down.

        Qt's Windows native modifier flags exclude the key being released.
        When exactly one held modifier belongs to the released family, retain
        that observed side.  Ambiguous or missing state keeps the stable
        generic token rather than guessing.
        """

        family = _MODIFIER_FAMILY[token]
        matching = [
            held
            for held in self._pressed_modifiers
            if _MODIFIER_FAMILY[held] == family
        ]
        if len(matching) == 1:
            return matching[0]
        return token

    def _normalize_token(self, value: str | None) -> str | None:
        if value is None:
            return None
        token = str(value).strip().lower()
        if not token:
            return None
        token = _ALIASES.get(token, token)

        meta_aliases = {
            "meta",
            "super",
            "command",
            "lcommand",
            "rcommand",
        }
        if token in meta_aliases:
            side = token[0] if token[:1] in ("l", "r") else ""
            token = f"{side}{'cmd' if self.platform == 'darwin' else 'win'}"
        elif self.platform == "darwin" and token in ("win", "lwin", "rwin"):
            token = token.replace("win", "cmd")
        elif self.platform == "win32" and token in ("cmd", "lcmd", "rcmd"):
            token = token.replace("cmd", "win")

        if token == "fn" and self.platform != "darwin":
            return None
        if token in _MODIFIER_FAMILY:
            return token
        if token in {
            "enter",
            "esc",
            "tab",
            "space",
            "backspace",
            "delete",
            "insert",
            "up",
            "down",
            "left",
            "right",
            "home",
            "end",
            "pageup",
            "pagedown",
        }:
            return token
        if token.startswith("f") and token[1:].isdigit():
            number = int(token[1:])
            return token if 1 <= number <= 12 else None
        if len(token) == 1 and token.isprintable():
            return token
        return None

    def _ordered_modifiers(self) -> tuple[str, ...]:
        return tuple(sorted(self._pressed_modifiers, key=_modifier_sort_key))

    def _complete(self, tokens: tuple[str, ...]) -> CaptureUpdate:
        result = CaptureUpdate("completed", tuple(dict.fromkeys(tokens)))
        self._reset()
        return result

    def _reset(self) -> None:
        self._active = False
        self._pressed_modifiers.clear()
