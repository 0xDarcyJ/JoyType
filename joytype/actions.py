"""Executable actions bound to controller inputs.

Each action is a small object with a ``fire()`` method. The binder builds
these from raw ``config.yaml`` dicts; the executor (this module) knows how to
turn each one into Win32 calls. Keeping them as objects (rather than executing
immediately at bind time) lets us support hold/release semantics cleanly:
the binder calls :meth:`Action.on_press` / :meth:`Action.on_release`, and
stateful actions like VoiceAction remember whether they're "holding".
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Optional

from .config import ConfigError, _parse_hotkey  # noqa: F401 (re-exported helper)
from .desktop import DesktopAdapter, KeyChord, create_desktop_adapter

log = logging.getLogger(__name__)

AppSwitchObserver = Callable[[dict[str, Any]], None]
_APP_SWITCH_OBSERVERS: list[AppSwitchObserver] = []


def add_app_switch_observer(observer: AppSwitchObserver) -> None:
    if observer not in _APP_SWITCH_OBSERVERS:
        _APP_SWITCH_OBSERVERS.append(observer)


def remove_app_switch_observer(observer: AppSwitchObserver) -> None:
    try:
        _APP_SWITCH_OBSERVERS.remove(observer)
    except ValueError:
        pass


def _emit_app_switch_event(payload: dict[str, Any]) -> None:
    for observer in list(_APP_SWITCH_OBSERVERS):
        try:
            observer(payload)
        except Exception:
            log.debug("app switch observer failed", exc_info=True)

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


@dataclass
class KeyAction(Action):
    """Tap a single virtual key."""

    key: str

    def on_press(self, ctx: "ActionContext") -> None:
        native_key = ctx.desktop.resolve_key(self.key)
        log.info(
            "key action tap key=%s native=%s platform=%s",
            self.key,
            native_key,
            getattr(ctx.desktop, "platform_id", ""),
        )
        ctx.desktop.tap_key(native_key)


@dataclass
class ChordAction(Action):
    """Tap a modifier chord, e.g. Ctrl+Shift+P."""

    chord: KeyChord

    def on_press(self, ctx: "ActionContext") -> None:
        native_keys = self.chord.native_keys(ctx.desktop)
        log.info(
            "chord action tap chord=%s native=%s platform=%s",
            "+".join(self.chord.tokens),
            native_keys,
            getattr(ctx.desktop, "platform_id", ""),
        )
        ctx.desktop.tap_chord(native_keys)


@dataclass
class AltTabAction(Action):
    """Show the OS window/app switcher and commit after input settles.

    The UI still exposes this as a plain KEYBOARD chord (`ALT+TAB` or
    `SHIFT+ALT+TAB` on Windows, `CMD+TAB` or `SHIFT+CMD+TAB` on macOS).
    Internally it needs switcher semantics: keep the platform modifier held
    across repeated presses so the candidate strip stays visible, tap Tab for
    each press, then release the modifier shortly after the last press.
    """

    forward: bool = True
    commit_ms: int = 800
    modifier_token: str = "alt"
    shift_token: str = "shift"
    tab_token: str = "tab"

    _modifier_down: ClassVar[bool] = False
    _held_modifier_token: ClassVar[Optional[str]] = None
    _held_desktop: ClassVar[Optional[DesktopAdapter]] = None
    _timer: ClassVar[Optional[threading.Timer]] = None
    _commit_generation: ClassVar[int] = 0
    _lock: ClassVar[threading.Lock] = threading.Lock()

    def on_press(self, ctx: "ActionContext") -> None:
        cls = AltTabAction
        with cls._lock:
            if not cls._modifier_down:
                ctx.desktop.press_key(ctx.desktop.resolve_key(self.modifier_token))
                cls._modifier_down = True
                cls._held_modifier_token = self.modifier_token
                cls._held_desktop = ctx.desktop
            if self.forward:
                ctx.desktop.tap_key(ctx.desktop.resolve_key(self.tab_token))
            else:
                ctx.desktop.tap_chord([
                    ctx.desktop.resolve_key(self.shift_token),
                    ctx.desktop.resolve_key(self.tab_token),
                ])
            self._arm_commit(ctx.desktop)

    def _arm_commit(self, desktop: DesktopAdapter) -> None:
        cls = AltTabAction
        if cls._timer is not None:
            cls._timer.cancel()
        if cls._held_desktop is None:
            cls._held_desktop = desktop
        cls._commit_generation += 1
        generation = cls._commit_generation
        cls._timer = threading.Timer(
            self.commit_ms / 1000.0,
            AltTabAction._commit,
            args=(generation,),
        )
        cls._timer.daemon = True
        cls._timer.start()

    @staticmethod
    def _commit(expected_generation: int) -> None:
        cls = AltTabAction
        with cls._lock:
            if expected_generation != cls._commit_generation:
                return
            cls._timer = None
            if cls._modifier_down:
                desktop = cls._held_desktop or ActionContext().desktop
                token = cls._held_modifier_token or "alt"
                try:
                    desktop.release_key(desktop.resolve_key(token))
                finally:
                    cls._modifier_down = False
                    cls._held_modifier_token = None
                    cls._held_desktop = None

    def panic_release(self, ctx: "ActionContext | None" = None) -> None:
        cls = AltTabAction
        with cls._lock:
            cls._commit_generation += 1
            if cls._timer is not None:
                cls._timer.cancel()
                cls._timer = None
            if cls._modifier_down:
                desktop = (
                    cls._held_desktop
                    or (ctx.desktop if ctx is not None else ActionContext().desktop)
                )
                token = cls._held_modifier_token or self.modifier_token
                try:
                    desktop.release_key(desktop.resolve_key(token))
                finally:
                    cls._modifier_down = False
                    cls._held_modifier_token = None
                    cls._held_desktop = None


@dataclass
class WindowSwitchAction(Action):
    """Switch foreground apps through the platform adapter when available."""

    forward: bool = True

    def on_press(self, ctx: "ActionContext") -> None:
        switch_window = getattr(ctx.desktop, "switch_window", None)
        if not callable(switch_window):
            return
        switch_window(self.forward)


@dataclass
class AppSwitchAction(Action):
    """Cycle through windows belonging to a configured list of apps."""

    app_names: tuple[str, ...]
    forward: bool = True
    _windows: list[Any] = field(default_factory=list, init=False)
    _current_index: int = field(default=-1, init=False)
    _held: bool = field(default=False, init=False)
    _long_active: bool = field(default=False, init=False)
    _long_timer: Optional[threading.Timer] = field(default=None, init=False)
    _move_timer: Optional[threading.Timer] = field(default=None, init=False)
    _held_ctx: Optional["ActionContext"] = field(default=None, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False)

    LONG_PRESS_S: ClassVar[float] = 0.35
    MOVE_INTERVAL_S: ClassVar[float] = 0.40

    def on_press(self, ctx: "ActionContext") -> None:
        with self._lock:
            self._cancel_timers()
            self._held = True
            self._long_active = False
            self._held_ctx = ctx
            self._long_timer = threading.Timer(self.LONG_PRESS_S, self._start_long_switch)
            self._long_timer.daemon = True
            self._long_timer.start()

    def on_release(self, ctx: "ActionContext") -> None:
        with self._lock:
            was_long = self._long_active
            self._held = False
            self._long_active = False
            self._held_ctx = None
            self._cancel_timers()
        if was_long:
            _emit_app_switch_event({"hide": True})
            self._activate_current(ctx, notify=False)
        else:
            self._quick_switch(ctx)

    def panic_release(self, ctx: "ActionContext | None" = None) -> None:
        with self._lock:
            self._held = False
            self._long_active = False
            self._held_ctx = None
            self._cancel_timers()

    def _cancel_timers(self) -> None:
        for timer in (self._long_timer, self._move_timer):
            if timer is not None:
                timer.cancel()
        self._long_timer = None
        self._move_timer = None

    def _refresh_windows(self, ctx: "ActionContext") -> bool:
        find_windows = getattr(ctx.desktop, "find_app_windows", None)
        if not callable(find_windows):
            return False
        self._windows = list(find_windows(self.app_names))
        if not self._windows:
            self._current_index = -1
            log.info("app switch no windows apps=%s", list(self.app_names))
            _emit_app_switch_event({"apps": list(self.app_names), "windows": [], "index": -1})
            return False
        if self._current_index >= len(self._windows) or self._current_index < -1:
            self._current_index = -1
        return True

    def _candidates(self) -> list[dict[str, str]]:
        return [
            {
                "matched": getattr(window, "matched_name", ""),
                "process": getattr(window, "process_name", ""),
                "title": getattr(window, "title", ""),
            }
            for window in self._windows
        ]

    def _move_selection(self) -> None:
        step = 1 if self.forward else -1
        if self._current_index == -1 and not self.forward:
            self._current_index = 0
        self._current_index = (self._current_index + step) % len(self._windows)

    def _emit_selection(self, ok: bool | None = None) -> None:
        payload = {
            "apps": list(self.app_names),
            "windows": self._candidates(),
            "index": self._current_index,
        }
        if ok is not None:
            payload["ok"] = ok
        _emit_app_switch_event(payload)

    def _quick_switch(self, ctx: "ActionContext") -> None:
        if not self._refresh_windows(ctx):
            return
        self._move_selection()
        self._activate_current(ctx)

    def _activate_current(self, ctx: "ActionContext", *, notify: bool = True) -> None:
        activate_window = getattr(ctx.desktop, "activate_app_window", None)
        if not callable(activate_window) or not self._windows:
            return
        if self._current_index >= len(self._windows) or self._current_index < 0:
            self._current_index = 0
        target = self._windows[self._current_index]
        ok = activate_window(target)
        candidates = self._candidates()
        log.info(
            "app switch action apps=%s candidates=%d target=%d/%d process=%s matched=%s title=%r ok=%s platform=%s list=%s",
            list(self.app_names),
            len(self._windows),
            self._current_index + 1,
            len(self._windows),
            getattr(target, "process_name", ""),
            getattr(target, "matched_name", ""),
            getattr(target, "title", ""),
            ok,
            getattr(ctx.desktop, "platform_id", ""),
            candidates,
        )
        if notify:
            self._emit_selection(ok=ok)

    def _start_long_switch(self) -> None:
        with self._lock:
            if not self._held or self._held_ctx is None:
                return
            ctx = self._held_ctx
            if not self._refresh_windows(ctx):
                return
            if self._current_index < 0:
                self._current_index = 0
            self._long_active = True
            self._emit_selection()
            self._schedule_move_locked()

    def _schedule_move_locked(self) -> None:
        self._move_timer = threading.Timer(self.MOVE_INTERVAL_S, self._advance_long_selection)
        self._move_timer.daemon = True
        self._move_timer.start()

    def _advance_long_selection(self) -> None:
        with self._lock:
            if not self._held or not self._long_active or self._held_ctx is None:
                return
            if not self._windows and not self._refresh_windows(self._held_ctx):
                return
            self._move_selection()
            self._emit_selection()
            self._schedule_move_locked()


# ---------------------------------------------------------------------------
# Stateful actions: voice (hold-to-talk)
# ---------------------------------------------------------------------------

@dataclass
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

    Safety: ``_held`` tracks whether hold mode currently has the chord down.
    The release path runs through the configured desktop adapter's
    ``release_chord`` (the earlier ctypes bug used to drop the key-UP half and
    strand modifiers).
    As a belt-and-suspenders guard, :meth:`panic_release` lifts the chord
    unconditionally - the daemon calls it on disconnect / shutdown so a lost
    release edge can never leave modifiers stuck down.
    """

    chord: KeyChord
    mode: str = "hold"
    _held: bool = field(default=False, init=False)
    _hold_count: int = field(default=0, init=False)
    _held_desktop: Optional[DesktopAdapter] = field(default=None, init=False)

    def on_press(self, ctx: "ActionContext") -> None:
        if self.mode == "toggle":
            ctx.desktop.tap_chord(self.chord.native_keys(ctx.desktop))
            if _TIMING:
                log.info("[TIMING] voice TOGGLE  injected @ %s", _stamp())
            return
        self._hold_count += 1
        # Push-to-talk: hold the chord down for the duration of the press.
        if self._held:
            return
        ctx.desktop.press_chord(self.chord.native_keys(ctx.desktop))
        self._held = True
        self._held_desktop = ctx.desktop
        if _TIMING:
            log.info("[TIMING] voice HOLD start injected @ %s", _stamp())

    def on_release(self, ctx: "ActionContext") -> None:
        if self.mode != "hold":
            return  # toggle mode latches on press only
        self._hold_count = max(0, self._hold_count - 1)
        if self._hold_count:
            return
        if not self._held:
            return  # spurious release while not held - jitter, ignore
        desktop = self._held_desktop or ctx.desktop
        desktop.release_chord(self.chord.native_keys(desktop))
        self._held = False
        self._held_desktop = None
        if _TIMING:
            log.info("[TIMING] voice HOLD stop  released @ %s", _stamp())

    def panic_release(self, ctx: "ActionContext | None" = None) -> None:
        """Unconditionally lift the chord if hold mode left it down.

        Called by the daemon on disconnect / shutdown so a missing release
        edge can never strand modifier keys in the down state.
        """
        if self._held:
            desktop = self._held_desktop or (
                ctx.desktop if ctx is not None else ActionContext().desktop
            )
            try:
                desktop.release_chord(self.chord.native_keys(desktop))
            finally:
                self._held = False
                self._held_desktop = None
                self._hold_count = 0

# ---------------------------------------------------------------------------
# Execution context (passed to every fire())
# ---------------------------------------------------------------------------

@dataclass
class ActionContext:
    """Per-dispatch context object passed to every action call."""

    desktop: DesktopAdapter = field(default_factory=lambda: create_desktop_adapter())


# ---------------------------------------------------------------------------
# Factory: turn a raw YAML action dict into an Action object
# ---------------------------------------------------------------------------

def _default_desktop(desktop: DesktopAdapter | None) -> DesktopAdapter:
    return desktop or create_desktop_adapter()


def _normalize_key(token: Any) -> str:
    return str(token).strip().lower()


def _validate_key(token: str, desktop: DesktopAdapter, where: str) -> None:
    try:
        desktop.resolve_key(token)
    except KeyError as exc:
        raise ConfigError(f"{where}: {exc}") from exc


def _validate_chord(chord: KeyChord, desktop: DesktopAdapter, where: str) -> list[int]:
    if not chord:
        raise ConfigError(f"{where}: empty hotkey")
    try:
        return chord.native_keys(desktop)
    except KeyError as exc:
        raise ConfigError(f"{where}: {exc}") from exc


def _resolve_supported(desktop: DesktopAdapter, tokens: tuple[str, ...]) -> set[int]:
    resolved: set[int] = set()
    for token in tokens:
        try:
            resolved.add(desktop.resolve_key(token))
        except KeyError:
            pass
    return resolved


def _parse_app_switch(raw_value: Any, where: str) -> AppSwitchAction:
    forward = True
    apps_raw = raw_value
    if isinstance(raw_value, dict):
        apps_raw = raw_value.get("apps")
        if "forward" in raw_value:
            forward = bool(raw_value["forward"])
        if "reverse" in raw_value:
            forward = not bool(raw_value["reverse"])
    if isinstance(apps_raw, str):
        apps = [apps_raw]
    elif isinstance(apps_raw, (list, tuple)):
        apps = [str(app).strip().lower() for app in apps_raw if str(app).strip()]
    else:
        raise ConfigError(f"{where}.app_switch: must be a string, list, or mapping")
    if not apps:
        raise ConfigError(f"{where}.app_switch: apps cannot be empty")
    return AppSwitchAction(app_names=tuple(apps), forward=forward)


def _action_from_dict(
    raw: dict, where: str, desktop: DesktopAdapter | None = None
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
        native_keys = _validate_chord(chord, desktop, where)
        window_switcher = _window_switcher_action_from_hotkey(
            chord, native_keys, desktop
        )
        if window_switcher is not None:
            return window_switcher
        if len(chord.tokens) == 1:
            return KeyAction(key=chord.tokens[0])
        return ChordAction(chord=chord)

    if "app_switch" in raw:
        return _parse_app_switch(raw["app_switch"], where)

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
    chord: KeyChord, native_keys: list[int], desktop: DesktopAdapter
) -> Optional[Action]:
    """Map platform window-switcher chords to delayed commit semantics."""
    try:
        tab_vk = desktop.resolve_key("tab")
    except KeyError:
        return None
    if getattr(desktop, "platform_id", "") == "darwin":
        modifier_tokens = (
            "cmd",
            "command",
            "meta",
            "super",
            "win",
            "lcmd",
            "lcommand",
            "lwin",
            "rcmd",
            "rcommand",
            "rwin",
        )
    else:
        modifier_tokens = ("alt", "lalt", "ralt", "menu", "lmenu", "rmenu")
    modifier_vks = _resolve_supported(desktop, modifier_tokens)
    shift_vks = _resolve_supported(desktop, ("shift", "lshift", "rshift"))
    if native_keys.count(tab_vk) != 1:
        return None
    modifiers = [
        token for token, vk in zip(chord.tokens, native_keys) if vk in modifier_vks
    ]
    shifts = [token for token, vk in zip(chord.tokens, native_keys) if vk in shift_vks]
    allowed = modifier_vks | shift_vks | {tab_vk}
    if len(modifiers) != 1 or any(vk not in allowed for vk in native_keys):
        return None
    if len(native_keys) == 2 and not shifts:
        if getattr(desktop, "platform_id", "") == "darwin":
            return WindowSwitchAction(forward=True)
        return AltTabAction(forward=True, modifier_token=modifiers[0])
    if len(native_keys) == 3 and len(shifts) == 1:
        if getattr(desktop, "platform_id", "") == "darwin":
            return WindowSwitchAction(forward=False)
        return AltTabAction(
            forward=False,
            modifier_token=modifiers[0],
            shift_token=shifts[0],
        )
    return None


def build_action(
    raw: Any, where: str, *, desktop: DesktopAdapter | None = None
) -> Action:
    """Public entry point: any config action spec -> an :class:`Action`."""
    if isinstance(raw, str):
        # Shorthand: "B: escape"  ->  {key: escape}
        raw = {"key": raw}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: action must be a string or mapping")
    return _action_from_dict(raw, where, desktop=desktop)


def make_voice_action(
    hotkey: KeyChord, mode: str, where: str, *, desktop: DesktopAdapter | None = None
) -> VoiceAction:
    """Construct a VoiceAction, validating that a hotkey was configured."""
    desktop = _default_desktop(desktop)
    chord = hotkey if isinstance(hotkey, KeyChord) else _parse_hotkey(hotkey, where)
    if not chord:
        raise ConfigError(f"{where}: voice action but no hotkey configured")
    try:
        chord.native_keys(desktop)
    except KeyError as exc:
        raise ConfigError(f"{where}: {exc}") from exc
    return VoiceAction(chord=chord, mode=mode)
