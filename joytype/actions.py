"""Platform-neutral Action Intent emitters compiled from Mapping config.

Binder calls :meth:`Action.on_press` and :meth:`Action.on_release`; these small
immutable objects emit typed intents through ActionRuntime.  Native key
resolution, stateful ownership, ordering, and cleanup do not live here.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .action_runtime import (
    ActionIntent,
    ActionOwner,
    ActionRuntime,
    PressChordIntent,
    ReleaseOwnerIntent,
    TapChordIntent,
    TapKeyIntent,
    WindowSwitchIntent,
)
from .config import ConfigError, _parse_hotkey  # noqa: F401 (re-exported helper)
from .desktop import DesktopEffects, KeyChord, create_desktop_effects

log = logging.getLogger(__name__)

# Optional latency instrumentation. Set env INPUT_PLATFORM_TIMING=1 or
# JOYTYPE_TIMING=1 to print a
# millisecond-stamped line each time a voice hotkey is injected/released, so
# the end-to-end delay (controller -> JoyType -> dictation tool) can be measured
# against a screen recording. Off by default (no production noise).
_TIMING = bool(
    os.environ.get("INPUT_PLATFORM_TIMING") or os.environ.get("JOYTYPE_TIMING")
)


def _stamp() -> str:
    t = time.time()
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


# ---------------------------------------------------------------------------
# Action base + simple key/chord actions
# ---------------------------------------------------------------------------

class Action:
    """Base class. Subclasses override on_press / on_release as needed."""

    def on_press(self, ctx: "ActionContext") -> None:  # noqa: D401 - thin base
        """Called once when the bound button transitions to pressed."""

    def on_release(self, ctx: "ActionContext") -> None:
        """Called once when the bound button transitions to released."""

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"{type(self).__name__}()"


@dataclass(frozen=True, slots=True)
class KeyAction(Action):
    """Tap a single virtual key."""

    key: str

    def on_press(self, ctx: "ActionContext") -> None:
        log.info("key action tap key=%s", self.key)
        ctx.emit(TapKeyIntent(self.key))


@dataclass(frozen=True, slots=True)
class ChordAction(Action):
    """Tap a modifier chord, e.g. Ctrl+Shift+P."""

    chord: KeyChord

    def on_press(self, ctx: "ActionContext") -> None:
        log.info("chord action tap chord=%s", "+".join(self.chord.tokens))
        ctx.emit(TapChordIntent(self.chord.tokens))


@dataclass(frozen=True, slots=True)
class WindowSwitchAction(Action):
    """Emit platform-neutral window-switch semantics for ActionRuntime."""

    forward: bool = True
    modifier_token: str = "alt"
    shift_token: str = "shift"
    tab_token: str = "tab"
    commit_ms: int = 800

    def on_press(self, ctx: "ActionContext") -> None:
        ctx.emit(WindowSwitchIntent(
            forward=self.forward,
            modifier=self.modifier_token,
            shift=self.shift_token,
            tab=self.tab_token,
            commit_ms=self.commit_ms,
        ))


# ---------------------------------------------------------------------------
# Stateful actions: voice (hold-to-talk)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class VoiceAction(Action):
    """Drive a dictation tool's hotkey for push-to-talk or toggle.

    Two modes:

    - ``mode="hold"`` (push-to-talk): genuinely hold the chord DOWN while the
      controller button is held, then release it when the button releases.
      This is what a dictation tool's "press and hold to talk" hotkey expects.
      The chord MUST be free of Alt - a held Alt activates Win32 menu access
      keys (Alt -> File etc.); configure a Shift/Ctrl-based hotkey instead.

    - ``mode="toggle"`` (latching): tap the chord once per press; the dictation
      tool flips itself on/off. ``on_release`` does nothing.

    Stateful ownership and shared-source reference counting live entirely in
    ActionRuntime; this Action remains an immutable Mapping result.
    """

    chord: KeyChord
    mode: str = "hold"

    def on_press(self, ctx: "ActionContext") -> None:
        if self.mode == "toggle":
            ctx.emit(TapChordIntent(self.chord.tokens))
            if _TIMING:
                log.info("[TIMING] voice TOGGLE  injected @ %s", _stamp())
            return
        ctx.emit(PressChordIntent(self.chord.tokens))
        if _TIMING:
            log.info("[TIMING] voice HOLD start injected @ %s", _stamp())

    def on_release(self, ctx: "ActionContext") -> None:
        if self.mode != "hold":
            return  # toggle mode latches on press only
        ctx.emit(ReleaseOwnerIntent())
        if _TIMING:
            log.info("[TIMING] voice HOLD stop  released @ %s", _stamp())

# ---------------------------------------------------------------------------
# Execution context (passed to every fire())
# ---------------------------------------------------------------------------

@dataclass
class ActionContext:
    """Per-dispatch context object passed to every action call."""

    desktop: DesktopEffects = field(default_factory=lambda: create_desktop_effects())
    runtime: ActionRuntime | None = None
    owner: ActionOwner | None = None

    def __post_init__(self) -> None:
        if self.runtime is None:
            self.runtime = ActionRuntime(self.desktop)
        if self.owner is None:
            self.owner = self.runtime.new_owner("", "direct-action")

    def emit(self, intent: ActionIntent) -> None:
        assert self.runtime is not None
        assert self.owner is not None
        self.runtime.dispatch(self.owner, intent)


# ---------------------------------------------------------------------------
# Factory: turn a raw YAML action dict into an Action object
# ---------------------------------------------------------------------------

def _default_desktop(desktop: DesktopEffects | None) -> DesktopEffects:
    return desktop or create_desktop_effects()


def _normalize_key(token: Any) -> str:
    return str(token).strip().lower()


def _validate_key(token: str, desktop: DesktopEffects, where: str) -> None:
    if not desktop.supports_key(token):
        raise ConfigError(f"{where}: Unknown key name '{token}'")


def _validate_chord(chord: KeyChord, desktop: DesktopEffects, where: str) -> None:
    if not chord:
        raise ConfigError(f"{where}: empty hotkey")
    for token in chord.tokens:
        _validate_key(token, desktop, where)


def _action_from_dict(
    raw: dict, where: str, desktop: DesktopEffects | None = None
) -> Action:
    """Build the right Action subclass from a parsed config dict."""
    desktop = _default_desktop(desktop)
    keys = set(raw.keys())

    if "key" in raw:
        key = _normalize_key(raw["key"])
        _validate_key(key, desktop, where)
        return KeyAction(key=key)

    if "hotkey" in raw:
        chord = _parse_hotkey(raw["hotkey"], where)
        _validate_chord(chord, desktop, where)
        window_switcher = _window_switcher_action_from_hotkey(chord)
        if window_switcher is not None:
            return window_switcher
        if len(chord.tokens) == 1:
            return KeyAction(key=chord.tokens[0])
        return ChordAction(chord=chord)

    if "voice" in raw and raw["voice"]:
        # Voice config is resolved at binder build time and attached by the
        # caller via `_with_voice`. Bare {voice: true} becomes a placeholder
        # we can't resolve here; the binder swaps it in.
        raise ConfigError(
            f"{where}: {{voice: true}} requires a voice.* config block"
        )

    if "voice_toggle" in raw and raw["voice_toggle"]:
        # Same dance as {voice: true}, but resolves to the toggle-hotkey
        # VoiceAction instead of the hold-hotkey one.
        raise ConfigError(
            f"{where}: {{voice_toggle: true}} requires a voice.* config block"
        )

    raise ConfigError(f"{where}: action dict has no recognized key. Got: {sorted(keys)}")


def _window_switcher_action_from_hotkey(
    chord: KeyChord,
) -> Optional[Action]:
    """Recognize Logical Key Token window switching without platform I/O."""
    modifier_tokens = {
        "alt", "lalt", "ralt", "menu", "lmenu", "rmenu",
        "cmd", "command", "meta", "super", "win", "lcmd", "lcommand",
        "lwin", "rcmd", "rcommand", "rwin",
    }
    shift_tokens = {"shift", "lshift", "rshift"}
    if chord.tokens.count("tab") != 1:
        return None
    modifiers = [token for token in chord.tokens if token in modifier_tokens]
    shifts = [token for token in chord.tokens if token in shift_tokens]
    allowed = modifier_tokens | shift_tokens | {"tab"}
    if len(modifiers) != 1 or any(token not in allowed for token in chord.tokens):
        return None
    if len(chord.tokens) == 2 and not shifts:
        return WindowSwitchAction(forward=True, modifier_token=modifiers[0])
    if len(chord.tokens) == 3 and len(shifts) == 1:
        return WindowSwitchAction(
            forward=False,
            modifier_token=modifiers[0],
            shift_token=shifts[0],
        )
    return None


def build_action(
    raw: Any, where: str, *, desktop: DesktopEffects | None = None
) -> Action:
    """Public entry point: any config action spec -> an :class:`Action`."""
    if isinstance(raw, str):
        # Shorthand: "B: escape"  ->  {key: escape}
        raw = {"key": raw}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: action must be a string or mapping")
    return _action_from_dict(raw, where, desktop=desktop)


def make_voice_action(
    hotkey: KeyChord, mode: str, where: str, *, desktop: DesktopEffects | None = None
) -> VoiceAction:
    """Construct a VoiceAction, validating that a hotkey was configured."""
    desktop = _default_desktop(desktop)
    chord = hotkey if isinstance(hotkey, KeyChord) else _parse_hotkey(hotkey, where)
    if not chord:
        raise ConfigError(f"{where}: voice action but no hotkey configured")
    _validate_chord(chord, desktop, where)
    return VoiceAction(chord=chord, mode=mode)
