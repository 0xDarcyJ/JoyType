"""macOS input injection and foreground-app inspection.

The public surface mirrors ``windows_util`` so ``MacDesktopAdapter`` can stay a
thin platform wrapper. PyObjC imports are intentionally lazy: key-name
validation can run without Quartz installed, while real desktop automation
raises a clear dependency error.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import queue
import subprocess
import threading
from typing import Any, Iterable, Optional

log = logging.getLogger(__name__)


class MacOSFrameworkError(RuntimeError):
    """Raised when PyObjC frameworks required for macOS automation are absent."""


def _missing_framework_error(name: str, exc: BaseException) -> MacOSFrameworkError:
    return MacOSFrameworkError(
        f"macOS desktop automation requires PyObjC framework '{name}'. "
        "Install the macOS requirements before using JoyType desktop actions."
    )


def _import_quartz():
    try:
        import Quartz  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on local env
        raise _missing_framework_error("Quartz", exc) from exc
    return Quartz


def _import_appkit():
    try:
        import AppKit  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - depends on local env
        raise _missing_framework_error("Cocoa/AppKit", exc) from exc
    return AppKit


def _import_application_services():
    try:
        import ApplicationServices  # type: ignore[import-not-found]
    except ImportError:
        # PyObjC exposes a large part of ApplicationServices through Quartz.
        return _import_quartz()
    return ApplicationServices


# Hardware-independent key tokens -> macOS virtual key codes.
# Values are the conventional Carbon/Quartz keyboard codes for US layout keys.
KEY_CODES: dict[str, int] = {
    # Modifiers
    "shift": 56,
    "lshift": 56,
    "rshift": 60,
    "ctrl": 59,
    "control": 59,
    "lctrl": 59,
    "lcontrol": 59,
    "rctrl": 62,
    "rcontrol": 62,
    "alt": 58,
    "option": 58,
    "menu": 58,
    "lalt": 58,
    "loption": 58,
    "lmenu": 58,
    "ralt": 61,
    "roption": 61,
    "rmenu": 61,
    "cmd": 55,
    "command": 55,
    "meta": 55,
    "super": 55,
    "win": 55,
    "lcmd": 55,
    "lcommand": 55,
    "lwin": 55,
    "rcmd": 54,
    "rcommand": 54,
    "rwin": 54,
    # Globe/Fn. Carbon exposes this as kVK_Function (0x3f); Quartz marks the
    # event with kCGEventFlagMaskSecondaryFn so global-shortcut listeners such
    # as Typeless can distinguish it from an ordinary key.
    "fn": 63,
    "function": 63,
    "globe": 63,
    # Whitespace / editing
    "enter": 36,
    "return": 36,
    "tab": 48,
    "space": 49,
    "backspace": 51,
    "back": 51,
    "delete": 117,
    "del": 117,
    "forwarddelete": 117,
    "insert": 114,
    "ins": 114,
    "esc": 53,
    "escape": 53,
    # Navigation
    "up": 126,
    "down": 125,
    "left": 123,
    "right": 124,
    "home": 115,
    "end": 119,
    "pageup": 116,
    "pgup": 116,
    "pagedown": 121,
    "pgdn": 121,
    # Function keys
    "f1": 122,
    "f2": 120,
    "f3": 99,
    "f4": 118,
    "f5": 96,
    "f6": 97,
    "f7": 98,
    "f8": 100,
    "f9": 101,
    "f10": 109,
    "f11": 103,
    "f12": 111,
    # Punctuation on a US keyboard layout.
    "`": 50,
    "-": 27,
    "=": 24,
    "[": 33,
    "]": 30,
    "\\": 42,
    ";": 41,
    "'": 39,
    ",": 43,
    ".": 47,
    "/": 44,
}

KEY_CODES.update({
    "a": 0,
    "s": 1,
    "d": 2,
    "f": 3,
    "h": 4,
    "g": 5,
    "z": 6,
    "x": 7,
    "c": 8,
    "v": 9,
    "b": 11,
    "q": 12,
    "w": 13,
    "e": 14,
    "r": 15,
    "y": 16,
    "t": 17,
    "1": 18,
    "2": 19,
    "3": 20,
    "4": 21,
    "6": 22,
    "5": 23,
    "9": 25,
    "7": 26,
    "8": 28,
    "0": 29,
    "o": 31,
    "u": 32,
    "i": 34,
    "p": 35,
    "l": 37,
    "j": 38,
    "k": 40,
    "n": 45,
    "m": 46,
})

_KEY_CODE_TO_NAME: dict[int, str] = {
    56: "lshift",
    60: "rshift",
    59: "lctrl",
    62: "rctrl",
    58: "lalt",
    61: "ralt",
    55: "lcmd",
    54: "rcmd",
    63: "fn",
    36: "enter",
    48: "tab",
    49: "space",
    51: "backspace",
    117: "delete",
    114: "insert",
    53: "esc",
    126: "up",
    125: "down",
    123: "left",
    124: "right",
    115: "home",
    119: "end",
    116: "pageup",
    121: "pagedown",
    122: "f1",
    120: "f2",
    99: "f3",
    118: "f4",
    96: "f5",
    97: "f6",
    98: "f7",
    100: "f8",
    101: "f9",
    109: "f10",
    103: "f11",
    111: "f12",
}
for _token, _code in KEY_CODES.items():
    _KEY_CODE_TO_NAME.setdefault(_code, _token)

_HELD_MODIFIER_FLAGS = 0
_SWITCHER_COMMIT_MS = 800
_SWITCHER_LOCK = threading.Lock()
_SWITCHER_TIMER: threading.Timer | None = None
_SWITCHER_COMMAND_HELD = False
_SWITCHER_TASKS: queue.Queue[bool] = queue.Queue()
_SWITCHER_WORKER_LOCK = threading.Lock()
_SWITCHER_WORKER: threading.Thread | None = None
_APP_SWITCH_CURSORS: dict[tuple[str, ...], int] = {}


def resolve_key(name: str) -> int:
    """Map a logical key token to a macOS virtual key code."""
    key = name.strip().lower()
    if key in KEY_CODES:
        return KEY_CODES[key]
    if len(key) == 1:
        try:
            return KEY_CODES[key]
        except KeyError:
            pass
    raise KeyError(
        f"Unknown key name '{name}'. Use a single character or one of: "
        + ", ".join(sorted(KEY_CODES))
    )


def key_to_name(key_code: int) -> Optional[str]:
    """Map a macOS virtual key code back to a canonical config token."""
    return _KEY_CODE_TO_NAME.get(key_code)


def _modifier_flags(q) -> dict[int, int]:
    return {
        KEY_CODES["lshift"]: q.kCGEventFlagMaskShift,
        KEY_CODES["rshift"]: q.kCGEventFlagMaskShift,
        KEY_CODES["lctrl"]: q.kCGEventFlagMaskControl,
        KEY_CODES["rctrl"]: q.kCGEventFlagMaskControl,
        KEY_CODES["lalt"]: q.kCGEventFlagMaskAlternate,
        KEY_CODES["ralt"]: q.kCGEventFlagMaskAlternate,
        KEY_CODES["lcmd"]: q.kCGEventFlagMaskCommand,
        KEY_CODES["rcmd"]: q.kCGEventFlagMaskCommand,
        KEY_CODES["fn"]: getattr(q, "kCGEventFlagMaskSecondaryFn", 1 << 23),
    }


def _flags_for(q, keys: Iterable[int]) -> int:
    flag_map = _modifier_flags(q)
    flags = 0
    for key in keys:
        flags |= flag_map.get(key, 0)
    return flags


def _modifier_flag_for(q, key_code: int) -> int:
    return _modifier_flags(q).get(key_code, 0)


def _post_key(q, key_code: int, down: bool, flags: int = 0) -> None:
    event = q.CGEventCreateKeyboardEvent(None, int(key_code), bool(down))
    if event is None:
        raise OSError("CGEventCreateKeyboardEvent returned None")
    q.CGEventSetFlags(event, flags)
    q.CGEventPost(q.kCGHIDEventTap, event)


def press_key(key_code: int) -> None:
    """Send a single key-down event."""
    global _HELD_MODIFIER_FLAGS
    q = _import_quartz()
    modifier_flag = _modifier_flag_for(q, key_code)
    if modifier_flag:
        _HELD_MODIFIER_FLAGS |= modifier_flag
    _post_key(q, key_code, True, _HELD_MODIFIER_FLAGS)


def release_key(key_code: int) -> None:
    """Send a single key-up event."""
    global _HELD_MODIFIER_FLAGS
    q = _import_quartz()
    modifier_flag = _modifier_flag_for(q, key_code)
    if modifier_flag:
        _HELD_MODIFIER_FLAGS &= ~modifier_flag
    _post_key(q, key_code, False, _HELD_MODIFIER_FLAGS)


def tap_key(key_code: int) -> None:
    """Press and immediately release a key."""
    q = _import_quartz()
    flags = _HELD_MODIFIER_FLAGS | _modifier_flag_for(q, key_code)
    log.info("macos tap_key key_code=%s flags=%s", key_code, flags)
    _post_key(q, key_code, True, flags)
    _post_key(q, key_code, False, _HELD_MODIFIER_FLAGS)


def press_chord(key_codes: Iterable[int]) -> None:
    """Press all keys in order, applying modifier flags as the chord builds."""
    keys = list(key_codes)
    if not keys:
        return
    q = _import_quartz()
    modifier_map = _modifier_flags(q)
    flags = _HELD_MODIFIER_FLAGS
    for key in keys:
        flags |= modifier_map.get(key, 0)
        _post_key(q, key, True, flags)


def release_chord(key_codes: Iterable[int]) -> None:
    """Release all keys in reverse order."""
    keys = list(key_codes)
    if not keys:
        return
    q = _import_quartz()
    modifier_map = _modifier_flags(q)
    flags = _HELD_MODIFIER_FLAGS | _flags_for(q, keys)
    for key in reversed(keys):
        if key in modifier_map:
            flags &= ~modifier_map[key]
        _post_key(q, key, False, flags)


def tap_chord(key_codes: Iterable[int]) -> None:
    """Hold all keys down, then release all in reverse order."""
    keys = list(key_codes)
    if not keys:
        return
    press_chord(keys)
    release_chord(keys)


def release_all_modifiers() -> None:
    """Release common modifier keys; harmless if a modifier is not down."""
    global _HELD_MODIFIER_FLAGS
    for key_code in (
        KEY_CODES["lshift"],
        KEY_CODES["rshift"],
        KEY_CODES["lctrl"],
        KEY_CODES["rctrl"],
        KEY_CODES["lalt"],
        KEY_CODES["ralt"],
        KEY_CODES["lcmd"],
        KEY_CODES["rcmd"],
        KEY_CODES["fn"],
    ):
        try:
            release_key(key_code)
        except Exception:
            pass
    _HELD_MODIFIER_FLAGS = 0
    _cancel_pending_system_switches()
    _release_system_switcher()


def _point_xy(point) -> tuple[float, float]:
    if hasattr(point, "x") and hasattr(point, "y"):
        return float(point.x), float(point.y)
    return float(point[0]), float(point[1])


def _current_mouse_location(q) -> tuple[float, float]:
    event = q.CGEventCreate(None)
    if event is None:
        raise OSError("CGEventCreate returned None")
    return _point_xy(q.CGEventGetLocation(event))


def _post_mouse_event(q, event_type: int, button: int, x: float, y: float) -> None:
    event = q.CGEventCreateMouseEvent(None, event_type, (x, y), button)
    if event is None:
        raise OSError("CGEventCreateMouseEvent returned None")
    q.CGEventPost(q.kCGHIDEventTap, event)


def move_mouse_relative(dx: int, dy: int) -> None:
    """Move the cursor by (dx, dy) pixels from its current position."""
    if dx == 0 and dy == 0:
        return
    q = _import_quartz()
    x, y = _current_mouse_location(q)
    _post_mouse_event(
        q,
        q.kCGEventMouseMoved,
        q.kCGMouseButtonLeft,
        x + int(dx),
        y + int(dy),
    )


def scroll_wheel(clicks: int) -> None:
    """Send vertical scroll-wheel line deltas. Positive = up."""
    if clicks == 0:
        return
    q = _import_quartz()
    event = q.CGEventCreateScrollWheelEvent(
        None,
        q.kCGScrollEventUnitLine,
        1,
        int(clicks),
    )
    if event is None:
        raise OSError("CGEventCreateScrollWheelEvent returned None")
    q.CGEventPost(q.kCGHIDEventTap, event)


def click_mouse(button: str = "left") -> None:
    """Press and release a mouse button (``left`` / ``right`` / ``middle``)."""
    button = button.lower()
    q = _import_quartz()
    if button == "left":
        down, up, native_button = (
            q.kCGEventLeftMouseDown,
            q.kCGEventLeftMouseUp,
            q.kCGMouseButtonLeft,
        )
    elif button == "right":
        down, up, native_button = (
            q.kCGEventRightMouseDown,
            q.kCGEventRightMouseUp,
            q.kCGMouseButtonRight,
        )
    elif button == "middle":
        down, up, native_button = (
            q.kCGEventOtherMouseDown,
            q.kCGEventOtherMouseUp,
            getattr(q, "kCGMouseButtonCenter", 2),
        )
    else:
        raise ValueError(f"Unknown mouse button '{button}'")
    x, y = _current_mouse_location(q)
    _post_mouse_event(q, down, native_button, x, y)
    _post_mouse_event(q, up, native_button, x, y)


@dataclass(frozen=True)
class ForegroundWindow:
    """Identity of the frontmost app/window."""

    process_name: str
    process_stem: str
    title: str


@dataclass(frozen=True)
class AppWindow:
    app: Any
    pid: int
    process_name: str
    process_stem: str
    title: str
    bundle_id: str = ""
    matched_name: str = ""
    window_id: int = 0


def _frontmost_app():
    appkit = _import_appkit()
    workspace = appkit.NSWorkspace.sharedWorkspace()
    if workspace is None:
        return None
    return workspace.frontmostApplication()


def _current_app(appkit):
    running_app = getattr(appkit, "NSRunningApplication", None)
    if running_app is None:
        return None
    try:
        return running_app.currentApplication()
    except Exception:
        return None


def _app_process_name(app) -> str:
    if app is None:
        return ""
    bundle_url = app.bundleURL()
    if bundle_url is not None:
        path = str(bundle_url.path() or "")
        if path:
            return Path(path).name.lower()
    localized = app.localizedName()
    return str(localized or "").lower()


def _app_pid(app) -> int | None:
    if app is None:
        return None
    pid = app.processIdentifier()
    try:
        return int(pid)
    except (TypeError, ValueError):
        return None


def _app_bundle_id(app) -> str:
    if app is None:
        return ""
    try:
        return str(app.bundleIdentifier() or "")
    except Exception:
        return ""


def _normalized_app_names(app) -> set[str]:
    names: set[str] = set()
    process_name = _app_process_name(app)
    if process_name:
        names.add(process_name)
        names.add(Path(process_name).stem)
        if process_name.endswith(".app"):
            names.add(process_name[:-4])
    bundle_id = _app_bundle_id(app)
    if bundle_id:
        names.add(bundle_id.lower())
        names.add(bundle_id.rsplit(".", 1)[-1].lower())
    try:
        localized = str(app.localizedName() or "").strip().lower()
    except Exception:
        localized = ""
    if localized:
        names.add(localized)
        names.add(Path(localized).stem)
    return {name for name in names if name}


def _requested_app_names(app_names: Iterable[str]) -> tuple[list[str], set[str]]:
    requested = [str(name).strip().lower() for name in app_names if str(name).strip()]
    aliases: set[str] = set()
    for name in requested:
        aliases.add(name)
        aliases.add(Path(name).stem)
        if name.endswith(".exe") or name.endswith(".app"):
            aliases.add(name[:-4])
    return requested, {alias for alias in aliases if alias}


def _regular_app_for_pid(appkit, pid: int):
    running_app = getattr(appkit, "NSRunningApplication", None)
    if running_app is None:
        return None
    app = running_app.runningApplicationWithProcessIdentifier_(pid)
    if app is None:
        return None
    try:
        if app.isTerminated():
            return None
    except Exception:
        pass
    regular = getattr(appkit, "NSApplicationActivationPolicyRegular", 0)
    try:
        if app.activationPolicy() != regular:
            return None
    except Exception:
        pass
    return app


def _app_name_matches(app, wanted: set[str]) -> str:
    for candidate in _normalized_app_names(app):
        if candidate in wanted:
            return candidate
    return ""


def _ordered_window_apps(q, appkit) -> list:
    windows = q.CGWindowListCopyWindowInfo(
        q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements,
        q.kCGNullWindowID,
    )
    apps = []
    seen: set[int] = set()
    seen_bundles: set[str] = set()
    for window in windows or ():
        if window.get(q.kCGWindowLayer) != 0:
            continue
        try:
            pid = int(window.get(q.kCGWindowOwnerPID))
        except (TypeError, ValueError):
            continue
        if pid in seen:
            continue
        app = _regular_app_for_pid(appkit, pid)
        if app is None:
            continue
        bundle_id = _app_bundle_id(app)
        if bundle_id:
            if bundle_id in seen_bundles:
                continue
            seen_bundles.add(bundle_id)
        seen.add(pid)
        apps.append(app)
    return apps


def _find_app_windows(app_names: Iterable[str]) -> list[AppWindow]:
    requested, wanted = _requested_app_names(app_names)
    if not requested:
        return []
    order = {name: i for i, name in enumerate(requested)}
    order.update({Path(name).stem: i for i, name in enumerate(requested)})
    q = _import_quartz()
    appkit = _import_appkit()
    windows = q.CGWindowListCopyWindowInfo(
        q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements,
        q.kCGNullWindowID,
    )
    matches: list[AppWindow] = []
    seen: set[tuple[int, str, int]] = set()
    for window in windows or ():
        if window.get(q.kCGWindowLayer) != 0:
            continue
        try:
            pid = int(window.get(q.kCGWindowOwnerPID))
        except (TypeError, ValueError):
            continue
        app = _regular_app_for_pid(appkit, pid)
        if app is None:
            continue
        matched_name = _app_name_matches(app, wanted)
        if not matched_name:
            continue
        title = str(window.get(q.kCGWindowName) or "").strip()
        if not title:
            continue
        try:
            window_id = int(window.get(q.kCGWindowNumber) or 0)
        except (TypeError, ValueError):
            window_id = 0
        key = (pid, title, window_id)
        if key in seen:
            continue
        seen.add(key)
        process_name = _app_process_name(app)
        matches.append(
            AppWindow(
                app=app,
                pid=pid,
                process_name=process_name,
                process_stem=Path(process_name).stem if process_name else "",
                title=title,
                bundle_id=_app_bundle_id(app),
                matched_name=matched_name,
                window_id=window_id,
            )
        )
    matches.sort(
        key=lambda w: (
            order.get(
                w.matched_name,
                order.get(w.process_name, order.get(w.process_stem, len(order))),
            ),
            w.title.lower(),
            w.window_id,
        )
    )
    return matches


def find_app_windows(app_names: Iterable[str]) -> list[AppWindow]:
    """Enumerate visible windows whose owning app matches configured names."""
    return _find_app_windows(app_names)


def _activate_app(appkit, app) -> bool:
    bundle_id = _app_bundle_id(app)
    if bundle_id:
        try:
            result = subprocess.run(
                ["/usr/bin/open", "-b", bundle_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass
        try:
            result = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    f'tell application id "{bundle_id}" to activate',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass

    options = getattr(appkit, "NSApplicationActivateIgnoringOtherApps", 2)
    try:
        if hasattr(app, "unhide"):
            app.unhide()
    except Exception:
        pass
    try:
        return bool(app.activateWithOptions_(options))
    except Exception:
        return False


def switch_to_app_window(window: AppWindow) -> bool:
    """Bring a matched macOS app/window candidate to the foreground."""
    appkit = _import_appkit()
    app = getattr(window, "app", None)
    if app is None:
        return False
    ok = _activate_app(appkit, app)
    log.info(
        "macos app switch activate process=%s bundle=%s title=%r window_id=%s ok=%s",
        getattr(window, "process_name", ""),
        getattr(window, "bundle_id", ""),
        getattr(window, "title", ""),
        getattr(window, "window_id", 0),
        ok,
    )
    return ok


def switch_app(app_names: Iterable[str], forward: bool = True) -> bool:
    """Cycle visible windows for configured apps such as ChatGPT or Claude."""
    requested, _wanted = _requested_app_names(app_names)
    key = tuple(requested)
    windows = _find_app_windows(key)
    if not windows:
        _APP_SWITCH_CURSORS.pop(key, None)
        log.info("macos app switch no visible windows for apps=%s", list(key))
        return False
    front_app = _frontmost_app()
    front_pid = _app_pid(front_app)
    current_index = next(
        (i for i, window in enumerate(windows) if window.pid == front_pid),
        None,
    )
    step = 1 if forward else -1
    if current_index is not None:
        base_index = current_index
    else:
        base_index = _APP_SWITCH_CURSORS.get(key, -1 if forward else 0)
    target_index = (base_index + step) % len(windows)
    target = windows[target_index]
    _APP_SWITCH_CURSORS[key] = target_index
    return switch_to_app_window(target)


def _run_osascript(script: str) -> bool:
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=2.0,
        )
    except Exception:
        return False
    return result.returncode == 0


def _arm_system_switcher_commit_locked() -> None:
    global _SWITCHER_TIMER
    if _SWITCHER_TIMER is not None:
        _SWITCHER_TIMER.cancel()
    _SWITCHER_TIMER = threading.Timer(
        _SWITCHER_COMMIT_MS / 1000.0,
        _commit_system_switcher,
    )
    _SWITCHER_TIMER.daemon = True
    _SWITCHER_TIMER.start()


def _release_system_switcher_locked() -> None:
    global _SWITCHER_COMMAND_HELD, _SWITCHER_TIMER
    if _SWITCHER_TIMER is not None:
        _SWITCHER_TIMER.cancel()
        _SWITCHER_TIMER = None
    _run_osascript(
        'tell application "System Events"\n'
        "  key up command\n"
        "  key up shift\n"
        "end tell"
    )
    _SWITCHER_COMMAND_HELD = False


def _release_system_switcher() -> None:
    with _SWITCHER_LOCK:
        _release_system_switcher_locked()


def _commit_system_switcher() -> None:
    with _SWITCHER_LOCK:
        _release_system_switcher_locked()


def _ensure_system_switcher_worker() -> None:
    global _SWITCHER_WORKER
    with _SWITCHER_WORKER_LOCK:
        if _SWITCHER_WORKER is not None and _SWITCHER_WORKER.is_alive():
            return
        _SWITCHER_WORKER = threading.Thread(
            target=_system_switcher_worker,
            name="macos-system-switcher",
            daemon=True,
        )
        _SWITCHER_WORKER.start()


def _system_switcher_worker() -> None:
    while True:
        forward = _SWITCHER_TASKS.get()
        try:
            if not _switch_window_via_system_events(forward=forward):
                log.info("macos switch_window falling back to direct activation")
                _activate_window_direct(forward=forward)
        except Exception:
            log.exception("queued macOS window switch failed")
        finally:
            _SWITCHER_TASKS.task_done()


def _cancel_pending_system_switches() -> None:
    while True:
        try:
            _SWITCHER_TASKS.get_nowait()
        except queue.Empty:
            return
        else:
            _SWITCHER_TASKS.task_done()


def _wait_for_system_switcher_idle() -> None:
    """Wait for queued switch steps; intended for deterministic tests."""
    _SWITCHER_TASKS.join()


def _switch_window_via_system_events(forward: bool = True) -> bool:
    """Use macOS's real Command+Tab switcher through System Events.

    Quartz-injected Cmd+Tab is ignored by the system switcher on recent macOS
    builds. System Events can still drive the same switcher, including holding
    Command across repeated Joy-Con presses so the native overlay remains
    visible until the short commit timer releases it.
    """
    global _SWITCHER_COMMAND_HELD
    step = "key code 48" if forward else "key code 48 using shift down"
    with _SWITCHER_LOCK:
        if not _SWITCHER_COMMAND_HELD:
            if not _run_osascript(
                'tell application "System Events" to key down command'
            ):
                _release_system_switcher_locked()
                return False
            _SWITCHER_COMMAND_HELD = True
        if not _run_osascript(f'tell application "System Events" to {step}'):
            _release_system_switcher_locked()
            return False
        _arm_system_switcher_commit_locked()
        log.info(
            "macos switch_window via system switcher forward=%s commit_ms=%s",
            forward,
            _SWITCHER_COMMIT_MS,
        )
        return True


def _activate_window_direct(forward: bool = True) -> bool:
    """Activate the next/previous regular app in front-to-back window order."""
    q = _import_quartz()
    appkit = _import_appkit()
    apps = _ordered_window_apps(q, appkit)
    if len(apps) < 2:
        return False
    front_app = _frontmost_app()
    front_pid = _app_pid(front_app)
    front_bundle = _app_bundle_id(front_app)
    pids = [_app_pid(app) for app in apps]
    try:
        index = pids.index(front_pid)
    except ValueError:
        index = 0
    step = 1 if forward else -1
    for offset in range(1, len(apps) + 1):
        target = apps[(index + step * offset) % len(apps)]
        if _app_pid(target) == front_pid or (
            front_bundle and _app_bundle_id(target) == front_bundle
        ):
            continue
        current = _current_app(appkit)
        if current is not None and front_bundle == _app_bundle_id(current):
            try:
                current.hide()
            except Exception:
                pass
        return _activate_app(appkit, target)
    return False


def switch_window(forward: bool = True) -> bool:
    """Queue one native app-switch step without blocking HID report intake."""
    _ensure_system_switcher_worker()
    _SWITCHER_TASKS.put(bool(forward))
    return True


def _front_window_title(q, pid: int | None) -> str:
    if pid is None:
        return ""
    windows = q.CGWindowListCopyWindowInfo(
        q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements,
        q.kCGNullWindowID,
    )
    for window in windows or ():
        owner_pid = window.get(q.kCGWindowOwnerPID)
        layer = window.get(q.kCGWindowLayer)
        if owner_pid == pid and layer == 0:
            return str(window.get(q.kCGWindowName) or "")
    return ""


def get_foreground_window() -> Optional[ForegroundWindow]:
    """Inspect the frontmost macOS app and best-effort front window title."""
    app = _frontmost_app()
    if app is None:
        return None
    process_name = _app_process_name(app)
    stem = Path(process_name).stem if process_name else ""
    try:
        title = _front_window_title(_import_quartz(), _app_pid(app))
    except Exception:
        title = ""
    return ForegroundWindow(
        process_name=process_name,
        process_stem=stem,
        title=title,
    )


def begin_high_res_timer(period_ms: int = 1) -> None:
    """No-op on macOS; timer granularity does not need the Win32 adjustment."""


def end_high_res_timer(period_ms: int = 1) -> None:
    """No-op counterpart to :func:`begin_high_res_timer`."""


def is_accessibility_trusted() -> bool:
    app_services = _import_application_services()
    checker = getattr(app_services, "AXIsProcessTrusted", None)
    if checker is None:
        return False
    return bool(checker())


def request_accessibility_trust() -> bool:
    """Ask macOS to show the Accessibility permission prompt for this app."""
    app_services = _import_application_services()
    checker = getattr(app_services, "AXIsProcessTrustedWithOptions", None)
    option = getattr(app_services, "kAXTrustedCheckOptionPrompt", None)
    if checker is None or option is None:
        return is_accessibility_trusted()
    return bool(checker({option: True}))


def input_monitoring_preflight() -> bool | None:
    q = _import_quartz()
    checker = getattr(q, "CGPreflightListenEventAccess", None)
    if checker is None:
        return None
    return bool(checker())
