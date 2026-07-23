"""JoyType GUI host (QWebEngine + QWebChannel proof-of-concept).

Loads webui/index.html in a QWebEngineView and bridges the existing controller
daemon to the web UI via QWebChannel. This proves the architecture end-to-end
(web rendering + fonts + JS<->Python bridge + live device status) before the
full design is built.

Run:  python joytype_gui.py
"""
from __future__ import annotations

from ctypes import c_void_p
from dataclasses import replace
import importlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import time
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
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebChannel import QWebChannel

from joytype import __version__
from joytype.application_core import (
    ApplicationCore,
    ApplicationSnapshot,
)
from joytype.application_facade import (
    APPLICATION_FACADE_VERSION,
    ApplicationFacade,
)
from joytype.daemon import ControllerDaemon
from joytype.device import create_device_adapter
from joytype.host_key_capture import (
    HostKeyCapture,
    HostKeyCaptureAdapter,
    NativeKeyEvent,
    create_host_key_capture_adapter,
)
from joytype import config_writer
from joytype import paths as jpaths
from joytype.tray_lifecycle import CloseToTrayController, restore_tray_window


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
    applicationSnapshotChanged = Signal(str)  # versioned facade envelope
    _applicationSnapshotReady = Signal(object)  # marshal callbacks to GUI thread
    trayStatusChanged = Signal(str)  # semantic status updates independent of Web UI
    hostKeyCaptureEvent = Signal(str)  # normalized Logical Key Tokens only

    def __init__(
        self,
        daemon: ControllerDaemon,
        application_core: ApplicationCore | None = None,
        host_key_capture: "QtHostKeyCapture | None" = None,
    ) -> None:
        super().__init__()
        core = (
            application_core
            if application_core is not None
            else daemon.application_core
        )
        self._facade = ApplicationFacade(core)
        self._window = None  # set by main() so JS can drive the frameless window
        self._presentation_visible = True
        self._pending_presentation_snapshot: ApplicationSnapshot | None = None
        self._last_emitted_application_revision = -1
        self._host_key_capture = host_key_capture
        if self._host_key_capture is not None:
            self._host_key_capture.captureEvent.connect(
                self.hostKeyCaptureEvent.emit
            )
        self._window_drag_origin_global = None
        self._window_drag_origin_pos = None
        self._window_drag_timer = QTimer(self)
        self._window_drag_timer.setInterval(16)
        self._window_drag_timer.timeout.connect(self._tick_window_drag)
        self._health_display_acks: dict[str, tuple[object, ...]] = {}
        self._battery_host_acks: dict[str, int] = {}
        self._battery_display_acks: dict[str, int] = {}
        self._applicationSnapshotReady.connect(self._on_snapshot)
        self._facade.subscribe(self._queue_snapshot)

    def _queue_snapshot(self, snapshot: ApplicationSnapshot) -> None:
        """Marshal Core callbacks onto this QObject's GUI thread."""

        self._applicationSnapshotReady.emit(snapshot)

    def _on_snapshot(self, snapshot: ApplicationSnapshot) -> None:
        envelope = self._facade.envelope_for(snapshot)
        if snapshot.revision <= self._last_emitted_application_revision:
            return
        if not self._presentation_visible:
            pending = self._pending_presentation_snapshot
            if pending is not None and snapshot.revision <= pending.revision:
                return
            self._pending_presentation_snapshot = snapshot
            self.trayStatusChanged.emit(
                json.dumps(envelope["snapshot"]["status"])
            )
            return
        self._last_emitted_application_revision = snapshot.revision
        self.trayStatusChanged.emit(json.dumps(envelope["snapshot"]["status"]))
        self._emit_presentation(snapshot, envelope=envelope)

    def _emit_presentation(
        self,
        snapshot: ApplicationSnapshot,
        *,
        envelope: dict | None = None,
    ) -> None:
        if envelope is None:
            envelope = self._facade.envelope_for(snapshot)
        application_at = time.perf_counter()
        for device in envelope["snapshot"]["status"].get("devices", []):
            if device.get("layout_id") != "iine-mini":
                continue
            try:
                device_id = str(device["id"])
                battery = int(device.get("battery", -1))
            except (KeyError, TypeError, ValueError):
                continue
            if self._battery_host_acks.get(device_id) == battery:
                continue
            self._battery_host_acks[device_id] = battery
            if battery >= 0:
                logging.getLogger("joytype.gui").info(
                    "IINE battery Application/Host source=%s battery=%d "
                    "application_at=%.6f host_emit_at=%.6f",
                    device_id,
                    battery,
                    application_at,
                    time.perf_counter(),
                )
        self.statusChanged.emit(json.dumps(envelope["snapshot"]["status"]))
        self.applicationSnapshotChanged.emit(json.dumps(envelope))

    @Slot(bool)
    def setPresentationVisible(self, visible: bool) -> None:
        """Suspend WebChannel notifications while retaining the latest snapshot."""

        visible = bool(visible)
        if visible == self._presentation_visible:
            return
        self._presentation_visible = visible
        if not visible or self._pending_presentation_snapshot is None:
            return
        snapshot = self._pending_presentation_snapshot
        self._pending_presentation_snapshot = None
        if snapshot.revision <= self._last_emitted_application_revision:
            return
        self._last_emitted_application_revision = snapshot.revision
        self._emit_presentation(snapshot)

    @Slot(str)
    def acknowledgeHealthDisplay(self, payload_json: str) -> None:
        """Log the monotonic instant at which Web UI applied Source health."""

        try:
            payload = json.loads(payload_json)
            sources = payload.get("sources", [])
        except (AttributeError, TypeError, ValueError):
            return
        if not isinstance(sources, list):
            return
        presentation_revision = payload.get("presentation_revision")
        try:
            presentation_revision = int(presentation_revision)
        except (TypeError, ValueError):
            presentation_revision = None
        ui_at = time.perf_counter()
        health_log = logging.getLogger("joytype.gui")
        for source in sources:
            if not isinstance(source, dict):
                continue
            try:
                source_id = str(source["id"])
                generation = int(source["generation"])
                health = str(source["health"])
            except (KeyError, TypeError, ValueError):
                continue
            backend_at = source.get("health_changed_at")
            if backend_at is not None:
                try:
                    backend_at = float(backend_at)
                except (TypeError, ValueError):
                    continue
            key = (
                ("presentation", presentation_revision, generation, health)
                if presentation_revision is not None
                else ("legacy", generation, health, backend_at)
            )
            if self._health_display_acks.get(source_id) == key:
                continue
            self._health_display_acks[source_id] = key
            health_log.info(
                "Runtime Source health UI source=%s generation=%d health=%s "
                "presentation_revision=%s backend_at=%s ui_at=%.6f",
                source_id,
                generation,
                health,
                presentation_revision if presentation_revision is not None else "legacy",
                f"{backend_at:.6f}" if backend_at is not None else "none",
                ui_at,
            )
        devices = payload.get("devices", [])
        if not isinstance(devices, list):
            return
        for device in devices:
            if not isinstance(device, dict):
                continue
            if device.get("layout_id") != "iine-mini":
                continue
            try:
                device_id = str(device["id"])
                battery = int(device.get("battery", -1))
            except (KeyError, TypeError, ValueError):
                continue
            if battery < 0:
                self._battery_display_acks[device_id] = battery
                continue
            if self._battery_display_acks.get(device_id) == battery:
                continue
            self._battery_display_acks[device_id] = battery
            health_log.info(
                "IINE battery Web UI source=%s battery=%d ui_at=%.6f",
                device_id,
                battery,
                ui_at,
            )

    @Slot(result=str)
    def getStatus(self) -> str:
        """Current status, so JS can PULL it on connect (avoids the race where
        the daemon's first push fires before the web channel is ready)."""
        result = self._facade.execute({
            "contract_version": APPLICATION_FACADE_VERSION,
            "type": "application.refresh-status",
        })
        return json.dumps(result["snapshot"]["status"])

    @Slot(result=str)
    def getAppVersion(self) -> str:
        """Expose the package version to the web UI so release text has one source."""
        return __version__

    @Slot(result=str)
    def getApplicationSnapshot(self) -> str:
        """Return one versioned coherent ApplicationFacade snapshot."""

        return json.dumps(self._facade.snapshot())

    @Slot(str, result=str)
    def executeApplicationCommand(self, command_json: str) -> str:
        """Translate one JSON command into the typed ApplicationFacade seam."""

        try:
            payload = json.loads(command_json)
            if not isinstance(payload, dict):
                raise ValueError("ApplicationFacade command must be an object")
        except Exception as exc:
            result = {
                **self._facade.snapshot(),
                "ok": False,
                "error": {"kind": "validation", "message": str(exc)},
            }
        else:
            result = self._facade.execute(payload)
        return json.dumps(result)

    @Slot(result=str)
    def getStickState(self) -> str:
        """Latest shaped stick deflection for the GUI live pointer preview."""
        return json.dumps(self._facade.telemetry())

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

    @Slot(result=str)
    def startHostKeyCapture(self) -> str:
        if self._host_key_capture is None:
            return json.dumps({
                "ok": False,
                "active": False,
                "message": "Key capture is unavailable in this Host.",
            })
        return self._host_key_capture.start().to_json()

    @Slot(result=str)
    def cancelHostKeyCapture(self) -> str:
        if self._host_key_capture is None:
            return json.dumps({
                "kind": "cancelled",
                "tokens": [],
                "reason": "unavailable",
                "message": "Key capture is unavailable in this Host.",
            })
        update = self._host_key_capture.cancel()
        if update is None:
            return json.dumps({
                "kind": "cancelled",
                "tokens": [],
                "reason": "inactive",
                "message": "",
            })
        return update.to_json()


_QT_KEY_HINTS = {
    int(Qt.Key.Key_Control): "ctrl",
    int(Qt.Key.Key_Shift): "shift",
    int(Qt.Key.Key_Alt): "alt",
    int(Qt.Key.Key_AltGr): "ralt",
    int(Qt.Key.Key_Meta): "meta",
    int(Qt.Key.Key_Escape): "esc",
    int(Qt.Key.Key_Return): "enter",
    int(Qt.Key.Key_Enter): "enter",
    int(Qt.Key.Key_Tab): "tab",
    int(Qt.Key.Key_Space): "space",
    int(Qt.Key.Key_Backspace): "backspace",
    int(Qt.Key.Key_Delete): "delete",
    int(Qt.Key.Key_Insert): "insert",
    int(Qt.Key.Key_Up): "up",
    int(Qt.Key.Key_Down): "down",
    int(Qt.Key.Key_Left): "left",
    int(Qt.Key.Key_Right): "right",
    int(Qt.Key.Key_Home): "home",
    int(Qt.Key.Key_End): "end",
    int(Qt.Key.Key_PageUp): "pageup",
    int(Qt.Key.Key_PageDown): "pagedown",
}
for _function_number in range(1, 13):
    _QT_KEY_HINTS[int(getattr(Qt.Key, f"Key_F{_function_number}"))] = (
        f"f{_function_number}"
    )


class QtHostKeyCapture(QObject):
    """Shallow Qt adapter over the platform-neutral HostKeyCapture Module."""

    captureEvent = Signal(str)

    def __init__(
        self,
        application,
        *,
        adapter: HostKeyCaptureAdapter,
        native_capture=None,
    ) -> None:
        super().__init__(application)
        self._capture = HostKeyCapture(adapter)
        self._native_capture = native_capture
        self._event_source = None
        self._event_filter_sources = ()
        if application is not None and hasattr(application, "aboutToQuit"):
            application.aboutToQuit.connect(self.close)

    @property
    def active(self) -> bool:
        return self._capture.active

    def set_event_source(self, event_source) -> None:
        if event_source is self._event_source:
            return
        self._stop_event_filter()
        self._event_source = event_source
        if self._capture.active:
            self._start_event_filter()

    def start(self):
        status = self._capture.start()
        self._start_event_filter()
        if self._native_capture is None:
            return status
        try:
            self._native_capture.start(self._consume_native_event)
        except (OSError, RuntimeError) as exc:
            self._capture.cancel()
            self._stop_event_filter()
            self._stop_native_capture()
            logging.getLogger("joytype.gui.key_capture").exception(
                "native key capture unavailable"
            )
            return replace(
                status,
                active=False,
                ok=False,
                message=f"Native key capture is unavailable: {exc}",
            )
        logging.getLogger("joytype.gui.key_capture").info(
            "native key capture started platform=%s",
            self._capture.platform,
        )
        return status

    def cancel(self):
        update = self._capture.cancel()
        self._finish(update)
        return update

    def focus_lost(self):
        update = self._capture.focus_lost()
        self._finish(update)
        return update

    def close(self) -> None:
        self._capture.cancel()
        self._stop_event_filter()
        self._stop_native_capture()

    def eventFilter(self, watched, event) -> bool:
        if not self._capture.active:
            return False
        event_type = event.type()
        if event_type in (
            QEvent.Type.ApplicationDeactivate,
            QEvent.Type.WindowDeactivate,
        ):
            self.focus_lost()
            return False
        if self._native_capture is not None and self._native_capture.active:
            # The Windows low-level capture owns physical keys while REC is
            # active. It suppresses them before the shell and avoids a second
            # Qt translation of the same transition.
            return False
        if event_type == QEvent.Type.ShortcutOverride:
            event.accept()
            return True
        if event_type not in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            return False

        native_key = int(event.nativeVirtualKey())
        update = self._capture.handle(NativeKeyEvent(
            native_key=native_key,
            logical_hint=self._logical_hint(event),
            pressed=event_type == QEvent.Type.KeyPress,
            auto_repeat=bool(event.isAutoRepeat()),
            native_scan_code=int(event.nativeScanCode()),
            native_modifiers=int(event.nativeModifiers()),
        ))
        logging.getLogger("joytype.gui.key_capture").info(
            "key event platform=%s qt=%s native_vk=%s native_scan=%s "
            "native_modifiers=%s pressed=%s update=%s",
            self._capture.platform,
            int(event.key()),
            native_key,
            int(event.nativeScanCode()),
            int(event.nativeModifiers()),
            event_type == QEvent.Type.KeyPress,
            None if update is None else update.kind,
        )
        event.accept()
        self._finish(update)
        return True

    def _consume_native_event(self, event: NativeKeyEvent) -> bool:
        if not self._capture.active:
            return False
        update = self._capture.handle(event)
        logging.getLogger("joytype.gui.key_capture").info(
            "native key event platform=%s native_vk=%s native_scan=%s "
            "native_modifiers=%s pressed=%s update=%s",
            self._capture.platform,
            event.native_key,
            event.native_scan_code,
            event.native_modifiers,
            event.pressed,
            None if update is None else update.kind,
        )
        self._finish(update)
        return True

    @staticmethod
    def _logical_hint(event) -> str | None:
        hint = _QT_KEY_HINTS.get(int(event.key()))
        if hint is not None:
            return hint
        text = event.text()
        if len(text) == 1 and text.isprintable():
            return text.lower()
        return None

    def _emit(self, update) -> None:
        if update is not None:
            self.captureEvent.emit(update.to_json())

    def _finish(self, update) -> None:
        if update is not None and not self._capture.active:
            self._stop_event_filter()
            self._stop_native_capture()
        self._emit(update)

    def _start_event_filter(self) -> None:
        if self._event_source is None or self._event_filter_sources:
            return

        sources = [self._event_source]
        focus_proxy_getter = getattr(self._event_source, "focusProxy", None)
        if callable(focus_proxy_getter):
            focus_proxy = focus_proxy_getter()
            if focus_proxy is not None and focus_proxy is not self._event_source:
                sources.append(focus_proxy)

        for source in sources:
            source.installEventFilter(self)
        # Keep the PySide wrappers alive for exactly the REC lifetime. The
        # QWebEngine focus proxy, rather than the outer view, owns physical key
        # events on macOS.
        self._event_filter_sources = tuple(sources)

    def _stop_event_filter(self) -> None:
        sources = self._event_filter_sources
        if not sources:
            return
        self._event_filter_sources = ()
        for source in sources:
            try:
                source.removeEventFilter(self)
            except RuntimeError:
                pass

    def _stop_native_capture(self) -> None:
        if self._native_capture is not None:
            was_active = self._native_capture.active
            try:
                self._native_capture.stop()
            except OSError:
                logging.getLogger("joytype.gui.key_capture").exception(
                    "native key capture cleanup failed"
                )
            else:
                if was_active:
                    logging.getLogger("joytype.gui.key_capture").info(
                        "native key capture stopped platform=%s",
                        self._capture.platform,
                    )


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
    macos_controller_timer.setInterval(
        getattr(controller_module, "OWNER_PUMP_INTERVAL_MS", 16)
        if macos_controller_backend is not None
        else 250
    )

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
    native_key_capture = None
    if sys.platform == "win32":
        from joytype.windows_key_capture import WindowsNativeKeyCapture

        native_key_capture = WindowsNativeKeyCapture(
            is_application_active=lambda: (
                app.applicationState()
                == Qt.ApplicationState.ApplicationActive
            ),
        )
    host_key_capture = QtHostKeyCapture(
        app,
        adapter=create_host_key_capture_adapter(),
        native_capture=native_key_capture,
    )
    bridge = Bridge(daemon, host_key_capture=host_key_capture)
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
    log.info("desktop platform: %s", daemon.desktop_effects.platform_id)
    permissions = daemon.desktop_effects.permission_status()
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
    host_key_capture.set_event_source(view)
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

        host_key_capture.focus_lost()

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

    view.visibilityChanged.connect(bridge.setPresentationVisible)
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
        restore_tray_window(view)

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
    bridge.trayStatusChanged.connect(tray_presenter.apply_status_json)
    tray_presenter.apply_status_json(bridge.getStatus())

    daemon.start()
    try:
        return app.exec()
    finally:
        stop_daemon_once()
        close_input_backends_once()


if __name__ == "__main__":
    sys.exit(main())
