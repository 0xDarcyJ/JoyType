"""Desktop adapter seam for OS-specific actions."""

from __future__ import annotations

import logging
import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Protocol

log = logging.getLogger(__name__)

DESKTOP_CAP_KEY_INPUT = "desktop.key_input"
DESKTOP_CAP_MOUSE_INPUT = "desktop.mouse_input"
DESKTOP_CAP_FOREGROUND_WINDOW = "desktop.foreground_window"
DESKTOP_CAP_HIGH_RES_TIMER = "desktop.high_res_timer"
DESKTOP_CAP_TEXT_INPUT = "desktop.text_input"


@dataclass(frozen=True)
class PermissionStatus:
    id: str
    label: str
    granted: bool
    required: bool = True
    detail: str = ""


@dataclass(frozen=True)
class ForegroundWindow:
    process_name: str
    process_stem: str
    title: str


@dataclass(frozen=True)
class KeyChord:
    tokens: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.tokens)

    @classmethod
    def parse(cls, spec) -> "KeyChord":
        if spec is None:
            return cls(())
        if isinstance(spec, str):
            tokens = [t.strip().lower() for t in re.split(r"[+\s]+", spec) if t.strip()]
        elif isinstance(spec, list):
            tokens = [str(t).strip().lower() for t in spec if str(t).strip()]
        else:
            raise TypeError(f"hotkey must be a string or list, got {type(spec)}")
        return cls(tuple(tokens))

    def native_keys(self, desktop: "DesktopAdapter") -> list[int]:
        return [desktop.resolve_key(token) for token in self.tokens]


class DesktopAdapter(Protocol):
    platform_id: str
    capabilities: tuple[str, ...]

    def permission_status(self) -> tuple[PermissionStatus, ...]:
        ...

    def resolve_key(self, token: str) -> int:
        ...

    def key_name(self, native_key: int) -> str | None:
        ...

    def press_key(self, native_key: int) -> None:
        ...

    def release_key(self, native_key: int) -> None:
        ...

    def tap_key(self, native_key: int) -> None:
        ...

    def press_chord(self, native_keys: Iterable[int]) -> None:
        ...

    def release_chord(self, native_keys: Iterable[int]) -> None:
        ...

    def tap_chord(self, native_keys: Iterable[int]) -> None:
        ...

    def move_mouse_relative(self, dx: int, dy: int) -> None:
        ...

    def scroll_wheel(self, clicks: int) -> None:
        ...

    def click_mouse(self, button: str) -> None:
        ...

    def get_foreground_window(self) -> Optional[ForegroundWindow]:
        ...

    def find_app_windows(self, app_names: Iterable[str]) -> list[Any]:
        ...

    def activate_app_window(self, window: Any) -> bool:
        ...

    def switch_app(self, app_names: Iterable[str], forward: bool = True) -> bool:
        ...

    def release_all_modifiers(self) -> None:
        ...

    def begin_high_res_timer(self, period_ms: int = 1) -> None:
        ...

    def end_high_res_timer(self, period_ms: int = 1) -> None:
        ...


class WindowsDesktopAdapter:
    platform_id = "win32"
    capabilities = (
        DESKTOP_CAP_KEY_INPUT,
        DESKTOP_CAP_MOUSE_INPUT,
        DESKTOP_CAP_FOREGROUND_WINDOW,
        DESKTOP_CAP_HIGH_RES_TIMER,
    )

    def permission_status(self) -> tuple[PermissionStatus, ...]:
        return ()

    def resolve_key(self, token: str) -> int:
        from . import windows_util as wu
        return wu.resolve_vk(token)

    def key_name(self, native_key: int) -> str | None:
        from . import windows_util as wu
        return wu.vk_to_name(native_key)

    def press_key(self, native_key: int) -> None:
        from . import windows_util as wu
        wu.press_key(native_key)

    def release_key(self, native_key: int) -> None:
        from . import windows_util as wu
        wu.release_key(native_key)

    def tap_key(self, native_key: int) -> None:
        from . import windows_util as wu
        wu.tap_key(native_key)

    def press_chord(self, native_keys: Iterable[int]) -> None:
        from . import windows_util as wu
        wu.press_chord(native_keys)

    def release_chord(self, native_keys: Iterable[int]) -> None:
        from . import windows_util as wu
        wu.release_chord(native_keys)

    def tap_chord(self, native_keys: Iterable[int]) -> None:
        from . import windows_util as wu
        wu.tap_chord(native_keys)

    def move_mouse_relative(self, dx: int, dy: int) -> None:
        from . import windows_util as wu
        wu.move_mouse_relative(dx, dy)

    def scroll_wheel(self, clicks: int) -> None:
        from . import windows_util as wu
        wu.scroll_wheel(clicks)

    def click_mouse(self, button: str) -> None:
        from . import windows_util as wu
        wu.click_mouse(button)

    def get_foreground_window(self) -> Optional[ForegroundWindow]:
        from . import windows_util as wu
        fg = wu.get_foreground_window()
        if fg is None:
            return None
        return ForegroundWindow(
            process_name=fg.process_name,
            process_stem=fg.process_stem,
            title=fg.title,
        )

    def switch_app(self, app_names: Iterable[str], forward: bool = True) -> bool:
        from . import windows_util as wu
        return wu.switch_app(list(app_names), forward=forward)

    def find_app_windows(self, app_names: Iterable[str]) -> list[Any]:
        from . import windows_util as wu
        return wu.find_app_windows(list(app_names))

    def activate_app_window(self, window: Any) -> bool:
        from . import windows_util as wu
        return wu.switch_to_app_window(window)

    def release_all_modifiers(self) -> None:
        from . import windows_util as wu
        wu.release_all_modifiers()

    def begin_high_res_timer(self, period_ms: int = 1) -> None:
        from . import windows_util as wu
        wu.begin_high_res_timer(period_ms)

    def end_high_res_timer(self, period_ms: int = 1) -> None:
        from . import windows_util as wu
        wu.end_high_res_timer(period_ms)


class MacDesktopAdapter:
    _ACCESSIBILITY_CACHE_S = 2.0
    platform_id = "darwin"
    capabilities = (
        DESKTOP_CAP_KEY_INPUT,
        DESKTOP_CAP_MOUSE_INPUT,
        DESKTOP_CAP_FOREGROUND_WINDOW,
    )

    def __init__(self) -> None:
        self._missing_accessibility_logged = False
        self._accessibility_lock = threading.Lock()
        self._accessibility_cached: bool | None = None
        self._accessibility_checked_at = 0.0

    def _read_accessibility_granted(self, *, force: bool = False) -> bool:
        """Read AX trust without calling AppKit/AX on every mouse tick."""
        from . import macos_util as mu

        now = time.monotonic()
        with self._accessibility_lock:
            if (
                not force
                and self._accessibility_cached is not None
                and now - self._accessibility_checked_at
                < self._ACCESSIBILITY_CACHE_S
            ):
                return self._accessibility_cached
            try:
                granted = bool(mu.is_accessibility_trusted())
            except mu.MacOSFrameworkError:
                granted = False
            self._accessibility_cached = granted
            self._accessibility_checked_at = now
            return granted

    def _accessibility_granted(self) -> bool:
        granted = self._read_accessibility_granted()
        if granted:
            self._missing_accessibility_logged = False
            return True
        if not self._missing_accessibility_logged:
            self._missing_accessibility_logged = True
            log.info("macOS Accessibility is not granted; skipping input injection.")
        return False

    def permission_status(self) -> tuple[PermissionStatus, ...]:
        from . import macos_util as mu

        try:
            accessibility_granted = self._read_accessibility_granted(force=True)
            accessibility_detail = (
                ""
                if accessibility_granted
                else (
                    "Enable JoyType in System Settings > Privacy & Security "
                    "> Accessibility."
                )
            )
        except mu.MacOSFrameworkError as exc:
            accessibility_granted = False
            accessibility_detail = str(exc)
        try:
            input_monitoring = mu.input_monitoring_preflight()
            input_detail = ""
            if input_monitoring is None:
                input_monitoring = False
                input_detail = (
                    "Input Monitoring preflight is unavailable on this macOS "
                    "runtime."
                )
            elif not input_monitoring:
                input_detail = (
                    "Optional for future keyboard-listening features; desktop "
                    "action injection does not require it."
                )
        except mu.MacOSFrameworkError as exc:
            input_monitoring = False
            input_detail = str(exc)
        return (
            PermissionStatus(
                id="accessibility",
                label="Accessibility",
                granted=accessibility_granted,
                required=True,
                detail=accessibility_detail,
            ),
            PermissionStatus(
                id="input_monitoring",
                label="Input Monitoring",
                granted=bool(input_monitoring),
                required=False,
                detail=input_detail,
            ),
        )

    def resolve_key(self, token: str) -> int:
        from . import macos_util as mu
        return mu.resolve_key(token)

    def key_name(self, native_key: int) -> str | None:
        from . import macos_util as mu
        return mu.key_to_name(native_key)

    def press_key(self, native_key: int) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.press_key(native_key)

    def release_key(self, native_key: int) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.release_key(native_key)

    def tap_key(self, native_key: int) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.tap_key(native_key)

    def press_chord(self, native_keys: Iterable[int]) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.press_chord(native_keys)

    def release_chord(self, native_keys: Iterable[int]) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.release_chord(native_keys)

    def tap_chord(self, native_keys: Iterable[int]) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.tap_chord(native_keys)

    def move_mouse_relative(self, dx: int, dy: int) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.move_mouse_relative(dx, dy)

    def scroll_wheel(self, clicks: int) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.scroll_wheel(clicks)

    def click_mouse(self, button: str) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.click_mouse(button)

    def get_foreground_window(self) -> Optional[ForegroundWindow]:
        from . import macos_util as mu
        try:
            fg = mu.get_foreground_window()
        except mu.MacOSFrameworkError:
            return None
        if fg is None:
            return None
        return ForegroundWindow(
            process_name=fg.process_name,
            process_stem=fg.process_stem,
            title=fg.title,
        )

    def switch_window(self, forward: bool = True) -> bool:
        if not self._accessibility_granted():
            return False
        from . import macos_util as mu
        return mu.switch_window(forward=forward)

    def switch_app(self, app_names: Iterable[str], forward: bool = True) -> bool:
        if not self._accessibility_granted():
            return False
        from . import macos_util as mu
        return mu.switch_app(list(app_names), forward=forward)

    def find_app_windows(self, app_names: Iterable[str]) -> list[Any]:
        try:
            from . import macos_util as mu
            return mu.find_app_windows(list(app_names))
        except mu.MacOSFrameworkError:
            return []

    def activate_app_window(self, window: Any) -> bool:
        if not self._accessibility_granted():
            return False
        from . import macos_util as mu
        return mu.switch_to_app_window(window)

    def release_all_modifiers(self) -> None:
        if not self._accessibility_granted():
            return
        from . import macos_util as mu
        mu.release_all_modifiers()

    def begin_high_res_timer(self, period_ms: int = 1) -> None:
        from . import macos_util as mu
        mu.begin_high_res_timer(period_ms)

    def end_high_res_timer(self, period_ms: int = 1) -> None:
        from . import macos_util as mu
        mu.end_high_res_timer(period_ms)


def create_desktop_adapter(platform: str | None = None) -> DesktopAdapter:
    platform_id = platform or sys.platform
    if platform_id == "win32":
        return WindowsDesktopAdapter()
    if platform_id == "darwin":
        return MacDesktopAdapter()
    raise RuntimeError(f"Unsupported desktop platform: {platform_id}")
