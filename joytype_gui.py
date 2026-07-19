"""JoyType GUI host (QWebEngine + QWebChannel proof-of-concept).

Loads webui/index.html in a QWebEngineView and bridges the existing controller
daemon to the web UI via QWebChannel. This proves the architecture end-to-end
(web rendering + fonts + JS<->Python bridge + live device status) before the
full design is built.

Run:  python joytype_gui.py
"""
from __future__ import annotations

from ctypes import c_void_p
import importlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
from pathlib import Path


def _append_qtwebengine_chromium_flags(*flags: str) -> None:
    current = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    tokens = current.split()
    for flag in flags:
        if flag not in tokens:
            tokens.append(flag)
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(tokens)


def _prepare_qtwebengine_runtime() -> None:
    """Prepare QtWebEngine before importing PySide6."""
    _append_qtwebengine_chromium_flags(
        "--disable-pinch",
        "--overscroll-history-navigation=0",
    )
    _prepare_frozen_qtwebengine_paths()


def _prepare_frozen_qtwebengine_paths() -> None:
    """Point QtWebEngine at PyInstaller's bundled helper resources."""
    if not getattr(sys, "frozen", False):
        return
    if sys.platform == "darwin":
        # The unsigned/ad-hoc macOS preview bundle needs this before PySide6
        # imports, otherwise Chromium's helper sandbox can prevent rendering.
        os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
    contents = Path(sys.executable).resolve().parent.parent
    framework_roots = (
        contents / "Frameworks" / "QtWebEngineCore.framework" / "Versions" / "A",
        contents
        / "Frameworks" / "PySide6" / "Qt" / "lib"
        / "QtWebEngineCore.framework" / "Versions" / "A",
    )
    for qtwebengine in framework_roots:
        helper = (
            qtwebengine
            / "Helpers"
            / "QtWebEngineProcess.app"
            / "Contents"
            / "MacOS"
            / "QtWebEngineProcess"
        )
        resources = qtwebengine / "Resources"
        locales = resources / "qtwebengine_locales"
        if helper.exists():
            os.environ.setdefault("QTWEBENGINEPROCESS_PATH", str(helper))
        if resources.exists():
            os.environ.setdefault("QTWEBENGINE_RESOURCES_PATH", str(resources))
        if locales.exists():
            os.environ.setdefault("QTWEBENGINE_LOCALES_PATH", str(locales))
        if helper.exists() and resources.exists():
            break


_prepare_qtwebengine_runtime()

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QCursor,
    QGuiApplication,
    QIcon,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QMenu,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebChannel import QWebChannel

from joytype import __version__
from joytype.daemon import ControllerDaemon, DaemonStatus
from joytype.device import create_device_adapter
from joytype import actions as jactions
from joytype import config_writer
from joytype import paths as jpaths
from joytype.tray_lifecycle import CloseToTrayController
from joytype.state import Button

# Joy-Con L buttons shown/editable in the UI (the stick is handled separately).
JOYCON_L_BUTTONS = [
    "ZL", "L", "UP", "DOWN", "LEFT", "RIGHT",
    "MINUS", "CAPTURE", "L3", "LEFT_SL", "LEFT_SR",
]


def _action_label(a) -> str:
    """Short human label for a bound action (for the UI)."""
    if a is None:
        return "—"
    if hasattr(a, "press") and hasattr(a, "double") and hasattr(a, "hold"):
        return _action_label(a.press)
    if isinstance(a, jactions.VoiceAction):
        return "PUSH-TO-TALK" if a.mode == "hold" else "DICTATION"
    if isinstance(a, jactions.ChordAction):
        return "+".join(a.chord.tokens).upper()
    if isinstance(a, jactions.KeyAction):
        return a.key.upper()
    if isinstance(a, jactions.AppSwitchAction):
        return "APP SWITCH"
    return type(a).__name__


# Resolve assets for both source and packaged runs. Bundled web assets
# live under _MEIPASS; the writable runtime config is resolved by joytype.paths.
CONFIG = jpaths.ensure_runtime_config_path()
WEBUI = jpaths.bundled_resource_path("webui/index.html")
ICON = jpaths.bundled_resource_path("assets/joytype.ico")
LOG_FILE = jpaths.runtime_log_file_path()
WINDOWS_APP_ID = "0xDarcyJ.JoyType"


def _set_windows_app_user_model_id(shell32=None) -> None:
    """Give Windows a stable app identity so the taskbar uses JoyType's icon."""
    if sys.platform != "win32":
        return
    try:
        if shell32 is None:
            import ctypes

            shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_ID)
    except Exception:
        logging.getLogger("joytype.gui").debug(
            "setting Windows AppUserModelID failed",
            exc_info=True,
        )


def _should_hard_exit_after_qt_shutdown() -> bool:
    """Frozen macOS builds skip fragile Qt/PyObjC/IOKit atexit teardown."""
    return sys.platform == "darwin" and bool(getattr(sys, "frozen", False))


def _hard_exit_after_logging_shutdown(exit_code: int = 0, exit_fn=os._exit) -> None:
    logging.shutdown()
    exit_fn(exit_code)


def _configure_file_logging() -> None:
    """Write runtime diagnostics somewhere users can inspect after smoke tests."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if any(
        isinstance(handler, RotatingFileHandler)
        and getattr(handler, "baseFilename", "") == str(LOG_FILE)
        for handler in root.handlers
    ):
        return
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=512 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    ))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


class Bridge(QObject):
    """JS-facing object. Lives on the GUI thread; daemon callbacks fire on the
    worker thread and emit Qt signals, which Qt queues onto the GUI thread for
    QWebChannel to forward to JavaScript."""

    statusChanged = Signal(str)  # JSON string

    def __init__(self, daemon: ControllerDaemon) -> None:
        super().__init__()
        self._d = daemon
        self._window = None  # set by main() so JS can drive the frameless window
        self._window_drag_origin_global = None
        self._window_drag_origin_pos = None
        self._window_drag_timer = QTimer(self)
        self._window_drag_timer.setInterval(16)
        self._window_drag_timer.timeout.connect(self._tick_window_drag)
        daemon.on_status.append(self._on_status)

    @staticmethod
    def _device_dict(device, *, catalog: bool = False) -> dict:
        payload = {
            "id": device.id,
            "physical_id": device.canonical_physical_id,
            "name": device.display_name,
            "layout_id": device.layout_id,
            "battery": device.battery,
            "charging": device.charging,
            "controls": list(device.controls),
        }
        if catalog:
            payload.update({
                "adapter": device.adapter_name,
                "capabilities": list(device.capabilities),
            })
        return payload

    @classmethod
    def _status_dict(cls, status: DaemonStatus) -> dict:
        devices = [
            cls._device_dict(device)
            for device in (getattr(status, "devices", ()) or ())
        ]
        available_devices = [
            cls._device_dict(device, catalog=True)
            for device in (getattr(status, "available_devices", ()) or ())
        ]
        return {
            "connected": status.connected,
            "device": status.device_name,
            "battery": status.battery,
            "charging": status.charging,
            "profile": status.manual_profile or status.profile,
            "running": status.running,
            "error": status.error,
            "controls": list(status.controls),
            "layout_id": status.layout_id,
            "devices": devices,
            "available_devices": available_devices,
            "desktop_platform": getattr(status, "desktop_platform", ""),
            "desktop_capabilities": list(
                getattr(status, "desktop_capabilities", ()) or ()
            ),
            "permissions": [
                {
                    "id": perm.id,
                    "label": perm.label,
                    "granted": perm.granted,
                    "required": perm.required,
                    "detail": perm.detail,
                }
                for perm in (getattr(status, "permissions", ()) or ())
            ],
        }

    def _current_controls(self) -> tuple[str, ...]:
        controls = tuple(getattr(self._d.status, "controls", ()) or ())
        return controls or tuple(JOYCON_L_BUTTONS)

    def _current_stick_mode(self) -> str:
        layout_id = getattr(self._d.status, "layout_id", "")
        if layout_id == "joycon-r":
            return self._d.binder.cfg.mouse.right_stick
        return self._d.binder.cfg.mouse.left_stick

    def _on_status(self, status: DaemonStatus) -> None:
        self.statusChanged.emit(json.dumps(self._status_dict(status)))

    @Slot(result=str)
    def getStatus(self) -> str:
        """Current status, so JS can PULL it on connect (avoids the race where
        the daemon's first push fires before the web channel is ready)."""
        refresh = getattr(self._d, "refresh_status", None)
        status = refresh() if callable(refresh) else self._d.status
        return json.dumps(self._status_dict(status))

    @Slot(result=str)
    def getAppVersion(self) -> str:
        """Expose the package version to the web UI so release text has one source."""
        return __version__

    @Slot(result=str)
    def getProfiles(self) -> str:
        return json.dumps(list(self._d.binder.cfg.profiles.keys()))

    @Slot(str, result=str)
    def getBindings(self, profile: str) -> str:
        """Effective bindings for the current device, inheriting from its base."""
        b = self._d.binder
        default = b._compiled.get(b._default_name)        # noqa: SLF001
        comp = b._compiled.get(profile, default)          # noqa: SLF001
        prof_cfg = b.cfg.profiles.get(profile)
        base_name = prof_cfg.base if prof_cfg is not None else None
        base = b._compiled.get(base_name) if base_name else default  # noqa: SLF001
        out = {}
        controls = self._current_controls()
        for name in controls:
            try:
                btn = Button[name]
            except KeyError:
                continue
            act = comp.bindings.get(btn)
            if act is None and base is not None and comp is not base:
                act = base.bindings.get(btn)
            out[name] = _action_label(act)
        out["STICK"] = "MOUSE" if self._current_stick_mode() == "move" else "—"
        for stick_click in (Button.L3, Button.R3):
            if stick_click.value in controls and stick_click in b.cfg.mouse.click_buttons:
                out[stick_click.value] = "MOUSE L"
        return json.dumps(out)

    @Slot(str)
    def setProfile(self, name: str) -> None:
        self._d.set_profile(name)

    # --- profile / binding editing (writes the runtime config, reloads the daemon) ---
    @Slot(str, result=str)
    def getProfileDetail(self, profile: str) -> str:
        """Raw bindings + match rule for a profile, so the editor can pre-fill.
        Returns the profile's OWN bindings (overrides); inheritance from default
        is resolved on the JS side by also fetching the default profile."""
        prof = self._d.binder.cfg.profiles.get(profile)
        if prof is None:
            return json.dumps({"error": f"unknown profile {profile}"})
        match = None
        if prof.match is not None:
            m = prof.match
            match = {
                "process": list(m.process),
                "process_icase": m.process_icase,
                "title_regex": m.title_regex.pattern if m.title_regex else "",
            }
        bindings = {btn.name: raw for btn, raw in prof.bindings.items()}
        display_name = prof.display_name or prof.name
        is_base = prof.base is None
        return json.dumps({
            "name": profile,
            "displayName": display_name,
            "base": prof.base,
            "isBase": is_base,
            "isOverride": not is_base,
            "isDefault": profile == self._d.binder._default_name,  # noqa: SLF001
            "match": match,
            "bindings": bindings,
        })

    def _write(self, fn, *args) -> str:
        """Run a config_writer mutation, hot-reload the daemon, report result."""
        try:
            fn(self._d.config_path, *args)
        except Exception as exc:  # validation / IO error: config left intact
            return json.dumps({"ok": False, "error": str(exc)})
        applied = self._d.reload_config(max_block_s=0.2)
        return json.dumps({"ok": True, "reload": "applied" if applied else "deferred"})

    @Slot(str, str, str, result=str)
    def setBinding(self, profile: str, button: str, action_json: str) -> str:
        try:
            action = json.loads(action_json)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"bad action: {exc}"})
        return self._write(config_writer.set_binding, profile, button, action)

    @Slot(str, str, result=str)
    def clearBinding(self, profile: str, button: str) -> str:
        return self._write(config_writer.clear_binding, profile, button)

    @Slot(str, str, result=str)
    def setMatch(self, profile: str, match_json: str) -> str:
        try:
            match = json.loads(match_json)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"bad match: {exc}"})
        return self._write(config_writer.set_match, profile, match)

    @Slot(str, str, result=str)
    def createProfile(self, name: str, match_json: str) -> str:
        try:
            match = json.loads(match_json)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"bad match: {exc}"})
        return self._write(config_writer.create_profile, name, match)

    @Slot(str, result=str)
    def createBaseProfile(self, name: str) -> str:
        return self._write(config_writer.create_base_profile, name)

    @Slot(str, str, str, result=str)
    def createOverride(self, base: str, name: str, match_json: str) -> str:
        try:
            match = json.loads(match_json)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"bad match: {exc}"})
        return self._write(config_writer.create_override, base, name, match)

    @Slot(str, str, result=str)
    def setProfileDisplayName(self, profile: str, display_name: str) -> str:
        return self._write(config_writer.set_profile_display_name, profile, display_name)

    @Slot(str, result=str)
    def deleteProfile(self, name: str) -> str:
        return self._write(config_writer.delete_profile, name)

    @Slot(result=str)
    def getVoiceConfig(self) -> str:
        """The two dictation-IME hotkeys, as editable key-name tokens."""
        v = self._d.binder.cfg.voice
        return json.dumps({
            "hold": list(v.hold_hotkey.tokens),
            "toggle": list(v.toggle_hotkey.tokens),
        })

    @Slot(str, str, result=str)
    def setVoiceHotkey(self, mode: str, keys_json: str) -> str:
        try:
            keys = json.loads(keys_json)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"bad keys: {exc}"})
        return self._write(config_writer.set_voice_hotkey, mode, keys)

    @Slot(result=str)
    def getHapticsConfig(self) -> str:
        h = self._d.binder.cfg.haptics
        return json.dumps({
            "click": [button.value for button in h.click],
            "strength": h.strength,
        })

    @Slot(str, result=str)
    def setHapticsConfig(self, config_json: str) -> str:
        try:
            haptics = json.loads(config_json)
            if not isinstance(haptics, dict):
                raise ValueError("must be an object")
            click = haptics.get("click", [])
            strength = haptics.get("strength", "medium")
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"bad haptics: {exc}"})
        return self._write(config_writer.set_haptics, click, strength)

    @Slot(result=str)
    def getMouseConfig(self) -> str:
        m = self._d.binder.cfg.mouse
        return json.dumps({
            "left_stick": m.left_stick,
            "right_stick": m.right_stick,
            "speed": m.speed,
            "scroll_speed": m.scroll_speed,
            "acceleration": m.acceleration,
        })

    @Slot(result=str)
    def getStickState(self) -> str:
        """Latest shaped stick deflection for the GUI live pointer preview."""
        return json.dumps(self._d.binder.stick_snapshot())

    @Slot(float, result=str)
    def setMouseAcceleration(self, value: float) -> str:
        return self._write(config_writer.set_mouse_acceleration, value)

    @staticmethod
    def _process_stem_from_picker_path(path: str) -> str:
        name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        return os.path.splitext(name)[0].lower()

    @staticmethod
    def _app_picker_config() -> tuple[str, str, str]:
        if sys.platform == "darwin":
            start_dir = "/Applications" if Path("/Applications").exists() else ""
            return "Pick the application", start_dir, "Applications (*.app);;All files (*)"
        return "Pick the application's .exe", "", "Programs (*.exe);;All files (*.*)"

    @Slot(result=str)
    def pickExe(self) -> str:
        """Open an app picker and return the process stem used by app matching."""
        from PySide6.QtWidgets import QFileDialog
        title, start_dir, file_filter = self._app_picker_config()
        path, _ = QFileDialog.getOpenFileName(
            self._window, title, start_dir, file_filter)
        if not path:
            return ""
        return self._process_stem_from_picker_path(path)

    # --- frameless window controls (the web header replaces the OS title bar) ---
    @Slot()
    def minimizeWindow(self) -> None:
        if self._window is not None:
            self._window.showMinimized()

    @Slot()
    def closeWindow(self) -> None:
        if self._window is not None:
            self._window.close()

    @Slot()
    def dragWindow(self) -> None:
        """Begin moving the frameless window from a WebEngine drag gesture."""
        if self._window is None:
            return
        self._window_drag_origin_global = QCursor.pos()
        self._window_drag_origin_pos = self._window.pos()
        self._window_drag_timer.start()

    @Slot()
    def updateWindowDrag(self) -> None:
        self._update_window_drag(require_left_button=False)

    @Slot()
    def endWindowDrag(self) -> None:
        self._finish_window_drag()

    def _tick_window_drag(self) -> None:
        self._update_window_drag(require_left_button=True)

    def _update_window_drag(self, *, require_left_button: bool) -> None:
        if (
            self._window is None
            or self._window_drag_origin_global is None
            or self._window_drag_origin_pos is None
        ):
            self._finish_window_drag()
            return
        if require_left_button and not (
            QGuiApplication.mouseButtons() & Qt.MouseButton.LeftButton
        ):
            self._finish_window_drag()
            return
        delta = QCursor.pos() - self._window_drag_origin_global
        self._window.move(self._window_drag_origin_pos + delta)

    def _finish_window_drag(self) -> None:
        self._window_drag_timer.stop()
        self._window_drag_origin_global = None
        self._window_drag_origin_pos = None

    @Slot()
    def start(self) -> None:
        self._d.start()

    @Slot()
    def stop(self) -> None:
        self._d.stop()


class InputPlatformWindow(QWebEngineView):
    """WebEngine host window that hides to tray on ordinary close."""

    visibilityChanged = Signal(bool)

    def __init__(self, close_lifecycle: CloseToTrayController) -> None:
        super().__init__()
        self._close_lifecycle = close_lifecycle

    def _lock_zoom_factor(self) -> None:
        if self.zoomFactor() != 1.0:
            self.setZoomFactor(1.0)

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.NativeGesture:
            event.accept()
            self._lock_zoom_factor()
            return True
        return super().event(event)

    def wheelEvent(self, event) -> None:
        zoom_modifier = (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        if event.modifiers() & zoom_modifier:
            event.accept()
            self._lock_zoom_factor()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event) -> None:
        zoom_modifier = (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        if event.modifiers() & zoom_modifier and event.key() in (
            Qt.Key.Key_0,
            Qt.Key.Key_Equal,
            Qt.Key.Key_Minus,
            Qt.Key.Key_Plus,
        ):
            event.accept()
            self._lock_zoom_factor()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._close_lifecycle.handle_close(event, self.hide)

    def hideEvent(self, event) -> None:
        self.visibilityChanged.emit(False)
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.visibilityChanged.emit(True)


class LoggingWebEnginePage(QWebEnginePage):
    """Mirror web console diagnostics into JoyType's runtime log."""

    def javaScriptConsoleMessage(self, level, message, line_number, source_id) -> None:
        logging.getLogger("joytype.gui.web").info(
            "console[%s] %s:%s %s",
            getattr(level, "name", str(level)),
            source_id,
            line_number,
            message,
        )


class AppSwitchOverlay(QWidget):
    """Small transient overlay for APP SWITCH candidates."""

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("JoyType App Switch")
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._frame = QFrame(self)
        self._frame.setObjectName("appSwitchFrame")
        outer.addWidget(self._frame)

        self._layout = QVBoxLayout(self._frame)
        self._layout.setContentsMargins(12, 10, 12, 10)
        self._layout.setSpacing(4)

        self._title = QLabel("APP SWITCH", self._frame)
        self._title.setObjectName("appSwitchTitle")
        self._layout.addWidget(self._title)
        self._labels: list[QLabel] = []

        self.setStyleSheet(
            """
            QFrame#appSwitchFrame {
                background: rgba(30, 30, 46, 225);
                border: 1px solid rgba(130, 140, 170, 150);
                border-radius: 8px;
            }
            QLabel#appSwitchTitle {
                color: #cdd6f4;
                font: 600 10pt "Microsoft YaHei UI";
                padding: 0 4px 5px 4px;
            }
            QLabel[entry="true"] {
                color: #cdd6f4;
                font: 10pt "Microsoft YaHei UI";
                padding: 5px 10px;
                border-radius: 5px;
            }
            QLabel[selected="true"] {
                background: rgba(89, 99, 130, 220);
                color: #ffffff;
                font-weight: 700;
            }
            QLabel[selected="false"] {
                background: transparent;
            }
            """
        )

    @Slot(str)
    def show_payload(self, payload_json: str) -> None:
        try:
            payload = json.loads(payload_json)
        except Exception:
            return
        if payload.get("hide"):
            self.hide()
            return
        windows = payload.get("windows") or []
        index = int(payload.get("index", -1))
        if not windows:
            self.hide()
            return
        self._set_items(windows, index)
        self.adjustSize()
        self._position()
        self.show()
        self.raise_()
        self._hide_timer.start(1200)

    def _set_items(self, windows: list[dict], index: int) -> None:
        for label in self._labels:
            self._layout.removeWidget(label)
            label.deleteLater()
        self._labels.clear()

        for i, window in enumerate(windows):
            process = str(window.get("matched") or window.get("process") or "").strip()
            title = str(window.get("title") or "").strip()
            text = process
            if title:
                text = f"{process}  -  {title}" if process else title
            if len(text) > 80:
                text = text[:77] + "..."
            label = QLabel(text, self._frame)
            label.setProperty("entry", True)
            label.setProperty("selected", i == index)
            label.setMinimumWidth(360)
            self._layout.addWidget(label)
            self._labels.append(label)
            label.style().unpolish(label)
            label.style().polish(label)

    def _position(self) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + max(80, geo.height() // 5)
        self.move(x, y)


class AppSwitchOverlayPresenter(QObject):
    showRequested = Signal(str)

    def __init__(self, overlay: AppSwitchOverlay) -> None:
        super().__init__()
        self.showRequested.connect(overlay.show_payload)

    def publish(self, payload: dict) -> None:
        self.showRequested.emit(json.dumps(payload, ensure_ascii=False))


def _apply_macos_rounded_window(view: QWebEngineView, log: logging.Logger) -> None:
    """Use AppKit layer clipping so macOS corners stay anti-aliased."""
    if sys.platform != "darwin":
        return
    try:
        import AppKit  # type: ignore[import-not-found]
        import objc  # type: ignore[import-not-found]
    except Exception:
        log.debug("macOS rounded layer unavailable", exc_info=True)
        return

    try:
        ns_obj = objc.objc_object(c_void_p=int(view.winId()))
        if hasattr(ns_obj, "contentView"):
            ns_window = ns_obj
            content_view = ns_window.contentView()
        else:
            content_view = ns_obj
            ns_window = content_view.window()

        ns_window.setOpaque_(False)
        ns_window.setBackgroundColor_(AppKit.NSColor.clearColor())
        ns_window.setHasShadow_(True)

        content_view.setWantsLayer_(True)
        layer = content_view.layer()
        if layer is None:
            return
        layer.setCornerRadius_(16.0)
        layer.setMasksToBounds_(True)
        layer.setContentsScale_(view.devicePixelRatioF())
    except Exception:
        log.debug("applying macOS rounded layer failed", exc_info=True)


def _load_webui(view: QWebEngineView, log: logging.Logger) -> None:
    """Load bundled HTML with an explicit base URL for relative assets."""
    try:
        html = WEBUI.read_text(encoding="utf-8")
    except OSError:
        log.exception("reading webui failed; falling back to file URL")
        view.setUrl(QUrl.fromLocalFile(str(WEBUI)))
        return
    base_url = QUrl.fromLocalFile(str(WEBUI.parent) + os.sep)
    view.setHtml(html, base_url)


class TrayPresenter(QObject):
    """Keeps tray tooltip/menu state in sync on the GUI thread."""

    def __init__(self, tray: QSystemTrayIcon, start_action, stop_action) -> None:
        super().__init__()
        self._tray = tray
        self._start_action = start_action
        self._stop_action = stop_action

    @Slot(str)
    def apply_status_json(self, status_json: str) -> None:
        try:
            status = json.loads(status_json)
        except Exception:
            return
        profile = status.get("profile") or "(auto)"
        if status.get("error"):
            state = f"error: {status['error']}"
        elif not status.get("running"):
            state = "stopped"
        elif status.get("connected"):
            state = "connected"
        else:
            state = "searching"
        self._tray.setToolTip(f"JoyType - {state} - profile: {profile}")
        self._start_action.setEnabled(not bool(status.get("running")))
        self._stop_action.setEnabled(bool(status.get("running")))


def main() -> int:
    _configure_file_logging()
    log = logging.getLogger("joytype.gui")
    _set_windows_app_user_model_id()
    if sys.platform == "darwin" and CONFIG.exists():
        try:
            migrated = config_writer.migrate_macos_starter_defaults(CONFIG)
            if migrated:
                log.info("migrated macOS starter config fields: %s", ", ".join(migrated))
        except Exception:
            # A migration must never prevent an otherwise valid user config
            # from starting. The original file remains untouched because the
            # writer validates and replaces it atomically.
            log.exception("migrating macOS starter config failed")
    app = QApplication(sys.argv)
    app.setApplicationName("JoyType")
    app.setQuitOnLastWindowClosed(False)
    if ICON.exists():
        app.setWindowIcon(QIcon(str(ICON)))
    app_switch_overlay = AppSwitchOverlay()
    app_switch_presenter = AppSwitchOverlayPresenter(app_switch_overlay)
    jactions.add_app_switch_observer(app_switch_presenter.publish)
    app.aboutToQuit.connect(
        lambda: jactions.remove_app_switch_observer(app_switch_presenter.publish)
    )

    sdl_pump_backend = None
    sdl_battery_fallback = None
    macos_iine_battery = None
    macos_controller_backend = None
    if sys.platform == "darwin":
        try:
            battery_module = importlib.import_module("joytype.macos_bluetooth")
            macos_iine_battery = battery_module.MacBluetoothBattery()
        except Exception:
            log.exception("initializing macOS IINE battery reader failed")
        try:
            controller_module = importlib.import_module("joytype.macos_controllers")
            macos_controller_backend = (
                controller_module.MainThreadMacControllerBackend()
            )
        except Exception:
            log.exception("initializing shared main-thread macOS input failed")
            return 2
    if sys.platform == "win32":
        try:
            from joytype.windows_bluetooth import WindowsBluetoothBattery

            sdl_module = importlib.import_module("joytype.sdl_gamepad")
            sdl_pump_backend = sdl_module.MainThreadPumpedSdlBackend()
            sdl_battery_fallback = WindowsBluetoothBattery()
            # Seed the first cached snapshot before the daemon's worker opens
            # its consumer session.  All native SDL work stays on this thread.
            sdl_pump_backend.pump()
        except Exception:
            log.exception("initializing main-thread SDL input pump failed")
            if sdl_pump_backend is not None:
                try:
                    sdl_pump_backend.close()
                except Exception:
                    log.exception("closing failed SDL input pump failed")
            sdl_pump_backend = None

    daemon = ControllerDaemon(
        CONFIG,
        device_adapter=create_device_adapter(
            sdl_backend=sdl_pump_backend,
            sdl_battery_fallback=sdl_battery_fallback,
            macos_iine_battery=macos_iine_battery,
            macos_controller_backend=macos_controller_backend,
        ) if sdl_pump_backend is not None else create_device_adapter(
            include_sdl=False,
            macos_iine_battery=macos_iine_battery,
            macos_controller_backend=macos_controller_backend,
        ),
    )
    sdl_pump_timer = QTimer(app)
    sdl_pump_timer.setInterval(16)

    def pump_sdl_inputs() -> None:
        if sdl_pump_backend is None:
            return
        try:
            sdl_pump_backend.pump()
        except Exception:
            log.exception("main-thread SDL input pump failed")

    sdl_pump_timer.timeout.connect(pump_sdl_inputs)
    if sdl_pump_backend is not None:
        sdl_pump_timer.start()
    macos_controller_timer = QTimer(app)
    macos_controller_timer.setInterval(250)

    def pump_macos_controllers() -> None:
        if macos_controller_backend is None:
            return
        try:
            macos_controller_backend.pump()
        except Exception:
            log.exception("main-thread macOS controller recovery pump failed")

    macos_controller_timer.timeout.connect(pump_macos_controllers)
    if macos_controller_backend is not None:
        macos_controller_timer.start()
    bridge = Bridge(daemon)
    daemon.on_log.append(
        lambda level, message: log.log(
            getattr(logging, str(level).upper(), logging.INFO),
            "daemon: %s",
            message,
        )
    )
    daemon.on_button_event.append(
        lambda ev: log.info(
            "button %s %s",
            ev.button.value,
            "DOWN" if ev.pressed else "UP",
        )
    )
    log.info("JoyType %s starting from %s", __version__, sys.executable)
    log.info("config path: %s", CONFIG)
    log.info("webui path: %s exists=%s", WEBUI, WEBUI.exists())
    log.info("desktop platform: %s", daemon.desktop.platform_id)
    permissions = daemon.desktop.permission_status()
    for perm in permissions:
        log.info(
            "permission %s granted=%s required=%s detail=%s",
            perm.id,
            perm.granted,
            perm.required,
            perm.detail,
        )
    icon = QIcon(str(ICON)) if ICON.exists() else QIcon()
    tray = QSystemTrayIcon(icon)
    tray.setToolTip("JoyType")
    menu = QMenu()
    act_show = menu.addAction("Show window")
    act_hide = menu.addAction("Hide to tray")
    menu.addSeparator()
    act_start = menu.addAction("Start daemon")
    act_stop = menu.addAction("Stop daemon")
    act_reload = menu.addAction("Reload config")
    menu.addSeparator()
    act_quit = menu.addAction("Quit JoyType")
    tray.setContextMenu(menu)
    tray.setVisible(True)

    daemon_stopped = False
    input_backends_closed = False

    def stop_daemon_once() -> None:
        nonlocal daemon_stopped
        if daemon_stopped:
            return
        daemon_stopped = True
        daemon.stop()

    def close_input_backends_once() -> None:
        nonlocal input_backends_closed
        if input_backends_closed:
            return
        input_backends_closed = True
        if sdl_pump_backend is not None:
            sdl_pump_timer.stop()
            sdl_pump_backend.close()
        if macos_controller_backend is not None:
            macos_controller_timer.stop()
            macos_controller_backend.close()

    close_lifecycle = CloseToTrayController(
        "JoyType",
        on_real_close=stop_daemon_once,
    )

    view = InputPlatformWindow(close_lifecycle)
    view.setPage(LoggingWebEnginePage(view))
    view.setWindowTitle("JoyType")
    if ICON.exists():
        view.setWindowIcon(icon)
    view.setWindowFlag(Qt.FramelessWindowHint, True)  # web header is the title bar
    view.setStyleSheet("background: #e7eeee;")
    view.page().setBackgroundColor(QColor("#e7eeee"))
    # Size to fit the current screen (the 1920x1080 canvas scales to fill the
    # window). Cap at the design size on big monitors; shrink to ~90% of the
    # available area on small ones so it never overflows. Keep the 16:9 aspect.
    avail = app.primaryScreen().availableGeometry()
    design_aspect = 16 / 9
    w = min(1500, int(avail.width() * 0.9))
    h = int(w / design_aspect)
    if h > avail.height() * 0.9:
        h = int(avail.height() * 0.9)
        w = int(h * design_aspect)
    view.setFixedSize(w, h)
    view.move(avail.x() + (avail.width() - w) // 2, avail.y() + (avail.height() - h) // 2)
    bridge._window = view
    channel = QWebChannel()
    channel.registerObject("bridge", bridge)
    view.page().setWebChannel(channel)
    webui_visible = True

    def sync_webui_visibility(visible: bool) -> None:
        nonlocal webui_visible
        webui_visible = visible
        page = view.page()
        if visible:
            try:
                page.setLifecycleState(QWebEnginePage.LifecycleState.Active)
                page.runJavaScript("window.setJoyTypeVisible && window.setJoyTypeVisible(true)")
            except RuntimeError:
                pass
            return

        def freeze_after_js(_result=None) -> None:
            if webui_visible:
                return
            try:
                page.setLifecycleState(QWebEnginePage.LifecycleState.Frozen)
            except RuntimeError:
                pass

        try:
            page.runJavaScript(
                "(() => {"
                "window.setJoyTypeVisible && window.setJoyTypeVisible(false);"
                "})()",
                freeze_after_js,
            )
        except RuntimeError:
            freeze_after_js()

    view.visibilityChanged.connect(sync_webui_visibility)
    view.loadStarted.connect(lambda: log.info("webui load started: %s", WEBUI))
    view.loadFinished.connect(
        lambda ok: log.info("webui load finished ok=%s url=%s", ok, view.url().toString())
    )
    _load_webui(view, log)
    view.show()
    if sys.platform == "darwin":
        QTimer.singleShot(0, lambda: _apply_macos_rounded_window(view, log))

    def show_and_raise() -> None:
        view.showNormal() if view.isMinimized() else view.show()
        view.raise_()
        view.activateWindow()

    shutdown_started = False

    def perform_shutdown() -> None:
        nonlocal shutdown_started
        if shutdown_started:
            return
        shutdown_started = True
        close_lifecycle.request_real_close()
        log.info("JoyType shutdown requested")
        try:
            stop_daemon_once()
        except Exception:
            log.exception("stopping daemon during shutdown failed")
        try:
            close_input_backends_once()
        except Exception:
            log.exception("closing main-thread input backend failed")
        try:
            bridge.endWindowDrag()
        except Exception:
            log.debug("ending window drag during shutdown failed", exc_info=True)
        try:
            tray.hide()
            tray.setVisible(False)
        except RuntimeError:
            pass
        try:
            view.close()
        except RuntimeError:
            pass

    def finish_process_exit() -> None:
        if _should_hard_exit_after_qt_shutdown():
            log.info("using macOS frozen hard exit after graceful shutdown")
            _hard_exit_after_logging_shutdown(0)

    def quit_from_tray() -> None:
        perform_shutdown()
        finish_process_exit()
        app.quit()

    def on_about_to_quit() -> None:
        perform_shutdown()
        finish_process_exit()

    def on_tray_activated(reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            show_and_raise()

    act_show.triggered.connect(show_and_raise)
    act_hide.triggered.connect(view.hide)
    act_start.triggered.connect(daemon.start)
    act_stop.triggered.connect(daemon.stop)
    act_reload.triggered.connect(daemon.reload_config)
    act_quit.triggered.connect(quit_from_tray)
    tray.activated.connect(on_tray_activated)
    app.aboutToQuit.connect(on_about_to_quit)

    tray_presenter = TrayPresenter(tray, act_start, act_stop)
    bridge.statusChanged.connect(tray_presenter.apply_status_json)
    tray_presenter.apply_status_json(bridge.getStatus())

    daemon.start()
    try:
        return app.exec()
    finally:
        stop_daemon_once()
        close_input_backends_once()


if __name__ == "__main__":
    sys.exit(main())
