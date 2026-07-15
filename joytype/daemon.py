"""Controller daemon - the runtime engine, decoupled from any UI.

The JoyType WebEngine host drives this :class:`ControllerDaemon` from the GUI
thread. The daemon owns:

- a worker thread that opens the controller, streams parsed states, and feeds
  them to the :class:`~joytype.binder.Binder`
- automatic reconnection (controllers sleep, Bluetooth drops)
- config hot-reload (file-watch every 2s)
- a callback surface (``on_event``, ``on_profile_change``, ``on_state_change``)
  that the WebEngine host subscribes to for live updates

Threading model
---------------
The worker runs in its own thread. Callbacks fire on that worker thread, so
UI hosts MUST marshal them onto their own thread (Qt: ``QMetaObject.invokeMethod``
or a ``Signal``; JoyType's host layer handles this). The daemon never imports
any UI framework on purpose.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import __version__
from .binder import Binder
from .config import ConfigError, config_changed_on_disk, load_config
from .desktop import DesktopAdapter, PermissionStatus, create_desktop_adapter
from .device import (
    HAPTIC_CLICK,
    DeviceAdapter,
    DeviceInfo,
    DeviceRuntimeStatus,
    InputReadSettings,
    create_device_adapter,
)
from .state import ButtonEvent, ControllerState, InputSourceEvent, diff_states

log = logging.getLogger("joytype")

# Reconnect backoff. Retry FAST right after a live connection drops, so an
# idle-sleeping Joy-Con that re-appears on a button press is re-grabbed almost
# immediately; back off to SLOW if it stays absent (saves CPU + avoids log spam).
RECONNECT_DELAY_FAST = 0.4
RECONNECT_DELAY_SLOW = 2.0
FAST_RECONNECT_WINDOW = 12.0   # seconds of fast retries after a drop
# How often to check whether config.yaml changed on disk.
CONFIG_CHECK_INTERVAL = 2.0
# How often to check whether the physical device roster changed while a
# controller stream is still alive. This lets a newly reconnected Joy-Con join
# without waiting for the already-open side to disconnect.
DEVICE_ROSTER_CHECK_INTERVAL_S = 2.5
# After three unchanged checks, reduce enumeration work. Joy-Con sessions keep
# a shorter steady interval so a newly awake sibling still joins promptly.
DEVICE_ROSTER_STEADY_INTERVAL_S = 10.0
DEVICE_ROSTER_SIBLING_STEADY_INTERVAL_S = 5.0
DEVICE_ROSTER_STABLE_CHECKS = 3
# Minimum spacing between click-feedback writes for the same physical control.
HAPTIC_MIN_INTERVAL_S = 0.08


# ---------------------------------------------------------------------------
# Callback protocols - UIs implement these, daemon calls them
# ---------------------------------------------------------------------------

@dataclass
class DaemonStatus:
    """Snapshot of daemon state, passed to ``on_status`` callbacks.

    Designed as a plain value object so it can be queued across threads
    safely (immutable after construction).
    """

    connected: bool
    device_name: str = ""
    profile: str = ""              # currently active profile name
    manual_profile: Optional[str] = None  # forced profile, or None=auto
    running: bool = True           # worker thread alive
    error: str = ""                # last error message, "" = none
    battery: int = -1              # coarse 0..4 (4=full), -1=unknown
    charging: bool = False
    controls: tuple[str, ...] = ()  # control tokens exposed by current device
    layout_id: str = ""            # UI/layout hint for current device
    devices: tuple[DeviceRuntimeStatus, ...] = ()
    available_devices: tuple[DeviceInfo, ...] = ()
    desktop_platform: str = ""
    desktop_capabilities: tuple[str, ...] = ()
    permissions: tuple[PermissionStatus, ...] = ()


# Callback signatures. All fire on the worker thread.
StatusCallback = Callable[[DaemonStatus], None]
EventCallback = Callable[[ButtonEvent], None]
LogCallback = Callable[[str, str], None]  # (level, message)


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

class ControllerDaemon:
    """Runs the controller loop in a background thread.

    Lifecycle::

        d = ControllerDaemon("config.yaml")
        d.on_status.append(my_status_handler)
        d.on_button_event.append(my_event_handler)
        d.start()                  # spawns the worker thread
        ...
        d.stop()                   # graceful shutdown, joins the worker
    """

    def __init__(
        self,
        config_path: str | Path,
        *,
        device_adapter: DeviceAdapter | None = None,
        desktop: DesktopAdapter | None = None,
    ) -> None:
        self.config_path = Path(config_path).resolve()
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config not found: {self.config_path}")

        self.device_adapter: DeviceAdapter = device_adapter or create_device_adapter()
        self.desktop: DesktopAdapter = desktop or create_desktop_adapter()

        self._lifecycle_lock = threading.RLock()
        self._binder_lock = threading.RLock()
        self._reload_deferred_lock = threading.Lock()
        self._reload_deferred_thread: Optional[threading.Thread] = None
        self._reload_gate = threading.Event()
        self._reload_gate_lock = threading.Lock()
        self._reload_gate_depth = 0
        self._worker_generation = 0
        self._active_session_lock = threading.Lock()
        self._active_session = None
        self._mouse_activity = threading.Event()

        # Binder is built up-front so config errors surface immediately.
        self.binder: Binder = self._build_binder()
        self._last_status: DaemonStatus = DaemonStatus(
            connected=False,
            running=False,
            desktop_platform=self.desktop.platform_id,
            desktop_capabilities=tuple(self.desktop.capabilities),
            permissions=tuple(self.desktop.permission_status()),
        )
        # Latest battery reading from the stream (coarse 0..4, -1=unknown).
        self._battery_level: int = -1
        self._charging: bool = False
        # Dedupe the "no controller found" log across a search episode.
        self._search_logged: bool = False
        self._last_haptic_at: dict[tuple[str, str], float] = {}
        self._preserve_status_for_roster_reconnect: bool = False

        # Callback lists - UIs append to these. Fires on worker thread.
        self.on_status: list[StatusCallback] = []
        self.on_button_event: list[EventCallback] = []
        self.on_log: list[LogCallback] = []

        # Thread control.
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        # Dedicated fixed-rate mouse mover (smooth cursor independent of HID
        # report jitter). Runs for the daemon's lifetime.
        self._mouse_worker: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------

    def _build_binder(self) -> Binder:
        cfg = load_config(self.config_path)
        return Binder(cfg, desktop=self.desktop)

    def _emit_status(self, **overrides) -> None:
        """Rebuild the status snapshot and fan out to subscribers."""
        connected = overrides.get("connected", self._last_status.connected)
        controls = overrides.get("controls", self._last_status.controls)
        layout_id = overrides.get("layout_id", self._last_status.layout_id)
        devices = overrides.get("devices", self._last_status.devices)
        available_devices = overrides.get(
            "available_devices",
            self._last_status.available_devices,
        )
        if not connected:
            controls = ()
            layout_id = ""
            devices = ()
        permissions = overrides.get("permissions")
        if permissions is None:
            try:
                permissions = tuple(self.desktop.permission_status())
            except Exception as exc:
                permissions = (
                    PermissionStatus(
                        id="desktop.permissions",
                        label="Desktop permissions",
                        granted=False,
                        required=True,
                        detail=str(exc),
                    ),
                )
        if "profile" in overrides and "manual_profile" in overrides:
            profile = overrides["profile"]
            manual_profile = overrides["manual_profile"]
        else:
            with self._binder_lock:
                profile = self.binder.active_profile_name
                manual_profile = self.binder._manual_profile  # noqa: SLF001
        next_status = DaemonStatus(
            connected=connected,
            device_name=overrides.get("device_name", self._last_status.device_name),
            profile=overrides.get("profile", profile),
            manual_profile=overrides.get("manual_profile", manual_profile),
            running=overrides.get("running", self._last_status.running),
            error=overrides.get("error", self._last_status.error),
            battery=overrides.get("battery", self._battery_level),
            charging=overrides.get("charging", self._charging),
            controls=tuple(controls),
            layout_id=layout_id,
            devices=tuple(devices),
            available_devices=tuple(available_devices),
            desktop_platform=overrides.get(
                "desktop_platform",
                self.desktop.platform_id,
            ),
            desktop_capabilities=tuple(
                overrides.get("desktop_capabilities", self.desktop.capabilities)
            ),
            permissions=tuple(permissions),
        )
        if next_status == self._last_status:
            return
        self._last_status = next_status
        for cb in list(self.on_status):
            try:
                cb(self._last_status)
            except Exception:
                log.exception("status callback raised")

    def _emit_log(self, level: str, message: str) -> None:
        for cb in list(self.on_log):
            try:
                cb(level, message)
            except Exception:
                log.exception("log callback raised")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Spawn the worker thread. Safe to call once."""
        with self._lifecycle_lock:
            if self._worker is not None:
                if self._worker.is_alive():
                    return
                self._worker = None
            if self._mouse_worker is not None:
                if self._mouse_worker.is_alive():
                    return
                self._mouse_worker = None

            self._worker_generation += 1
            generation = self._worker_generation
            self._stop.clear()
            self._mouse_activity.clear()
            # Self-heal: clear any modifier left stuck by a previous crash /
            # force-kill (e.g. Alt held by the window-cycler when the process
            # was killed mid-cycle), so a fresh launch never inherits a jammed
            # keyboard.
            try:
                self.desktop.release_all_modifiers()
            except Exception:
                pass
            self._worker = threading.Thread(
                target=self._run, args=(generation,),
                name="input-platform-worker",
                daemon=True,
            )
            self._worker.start()
            self._mouse_worker = threading.Thread(
                target=self._mouse_loop, args=(generation,),
                name="input-platform-mouse", daemon=True,
            )
            self._mouse_worker.start()
        self._emit_status(running=True, error="")

    def stop(self) -> None:
        """Signal the worker to stop and join it."""
        with self._lifecycle_lock:
            self._stop.set()
            self._mouse_activity.set()
            worker = self._worker
            mouse_worker = self._mouse_worker
        self._request_active_session_stop()
        if worker is not None:
            worker.join(timeout=5.0)
        if mouse_worker is not None:
            mouse_worker.join(timeout=1.0)
        with self._lifecycle_lock:
            worker_alive = worker is not None and worker.is_alive()
            mouse_alive = mouse_worker is not None and mouse_worker.is_alive()
            if self._worker is worker and not worker_alive:
                self._worker = None
            if self._mouse_worker is mouse_worker and not mouse_alive:
                self._mouse_worker = None
            running = worker_alive or mouse_alive
        # Belt-and-suspenders: lift any voice chord left held at shutdown.
        self._release_voice_safety()
        self._emit_status(running=running, connected=False)

    @property
    def status(self) -> DaemonStatus:
        return self._last_status

    def refresh_status(self) -> DaemonStatus:
        """Refresh permission-backed fields and return the latest status."""
        self._emit_status()
        return self._last_status

    # ------------------------------------------------------------------
    # Worker thread
    # ------------------------------------------------------------------

    def _is_worker_current(self, generation: int) -> bool:
        with self._lifecycle_lock:
            return generation == self._worker_generation

    def _stream_is_current(self, generation: Optional[int]) -> bool:
        return generation is None or self._is_worker_current(generation)

    def _session_device_statuses(self, session) -> tuple[DeviceRuntimeStatus, ...]:
        get_statuses = getattr(session, "device_statuses", None)
        if callable(get_statuses):
            try:
                return tuple(get_statuses())
            except Exception:
                log.debug("device_statuses failed", exc_info=True)
        info = session.info
        battery = self._battery_level if self._battery_level >= 0 else info.battery
        charging = self._charging or info.charging
        return (
            DeviceRuntimeStatus(
                id=info.id,
                display_name=info.display_name,
                layout_id=info.layout_id,
                battery=battery,
                charging=charging,
                controls=info.controls,
                physical_id=info.canonical_physical_id,
            ),
        )

    @staticmethod
    def _device_roster_signature(
        devices: tuple[DeviceRuntimeStatus, ...] | list[DeviceInfo],
    ) -> tuple[str, ...]:
        return tuple(sorted({
            device.canonical_physical_id
            for device in devices
            if device.canonical_physical_id
        }))

    def _device_roster_changed(
        self,
        current_devices: tuple[DeviceRuntimeStatus, ...],
        *,
        active_adapter_name: str | None = None,
        reconnect_on_added_devices: bool = False,
        discovered_devices: tuple[DeviceInfo, ...] | None = None,
    ) -> bool:
        if discovered_devices is None:
            try:
                discovered = self.device_adapter.discover()
            except Exception:
                log.debug("device discover failed during roster check", exc_info=True)
                return False
        else:
            discovered = list(discovered_devices)
        if (
            active_adapter_name
            and active_adapter_name != self.device_adapter.name
        ):
            discovered = [
                device
                for device in discovered
                if device.adapter_name == active_adapter_name
            ]
        current_ids = set(self._device_roster_signature(current_devices))
        discovered_ids = set(self._device_roster_signature(discovered))
        if not current_ids.issubset(discovered_ids):
            return True
        return reconnect_on_added_devices and current_ids != discovered_ids

    def _run(self, generation: int) -> None:
        """Top-level worker loop: connect, stream, reconnect, watch config."""
        self._emit_log("INFO", f"JoyType {__version__} worker started.")
        last_cfg_check = time.perf_counter()
        search_start = time.perf_counter()  # when the current search episode began

        while not self._stop.is_set() and self._is_worker_current(generation):
            # --- Periodic config hot-reload ---------------------------------
            now = time.perf_counter()
            if now - last_cfg_check > CONFIG_CHECK_INTERVAL:
                last_cfg_check = now
                with self._binder_lock:
                    cfg = self.binder.cfg
                if config_changed_on_disk(cfg):
                    self._emit_log("INFO", "Config file changed; reloading...")
                    try:
                        self._reload_config()
                    except ConfigError as exc:
                        self._emit_log("ERROR", f"Reload failed: {exc}")

            # --- Connect + stream -------------------------------------------
            connected = self._connect_and_stream(generation)

            if self._stop.is_set() or not self._is_worker_current(generation):
                break

            if self._preserve_status_for_roster_reconnect:
                self._preserve_status_for_roster_reconnect = False
                search_start = time.perf_counter()
                continue

            self._emit_status(
                connected=False,
                error="disconnected" if connected else "",
            )
            # A fresh drop from a live connection starts the fast-retry window
            # so an idle-waking Joy-Con is re-grabbed quickly.
            if connected:
                search_start = time.perf_counter()
            fast = (time.perf_counter() - search_start) < FAST_RECONNECT_WINDOW
            delay = RECONNECT_DELAY_FAST if fast else RECONNECT_DELAY_SLOW
            # Sleep in small slices so stop() stays responsive.
            deadline = time.perf_counter() + delay
            while (time.perf_counter() < deadline
                   and not self._stop.is_set()
                   and self._is_worker_current(generation)):
                time.sleep(0.05)

        self._emit_log("INFO", "Worker stopped.")
        self._emit_status(running=False, connected=False)

    def _connect_and_stream(self, generation: Optional[int] = None) -> bool:
        """One connection attempt: open + stream until disconnect.

        Returns True if a controller was opened and streamed, False if none was
        found this attempt.
        """
        self._preserve_status_for_roster_reconnect = False
        try:
            available_devices = tuple(self.device_adapter.discover())
        except Exception:
            available_devices = ()
            log.debug("device discovery failed before open", exc_info=True)
        self._emit_status(available_devices=available_devices)
        try:
            # The editor's device picker is view-only. Runtime always opens
            # every supported input exposed by the catalog so all mappings
            # remain live at the same time.
            session = self.device_adapter.open()
        except RuntimeError as exc:
            # Not paired / asleep - log once per search episode, then go quiet.
            if not self._search_logged:
                self._emit_log("INFO", f"{exc} (will keep retrying)")
                self._search_logged = True
            return False
        except Exception as exc:
            self._emit_log("ERROR", f"open device failed: {exc}")
            return False
        self._search_logged = False
        with self._active_session_lock:
            self._active_session = session

        name = session.info.display_name
        self._emit_status(
            connected=True,
            device_name=name,
            error="",
            controls=session.info.controls,
            layout_id=session.info.layout_id,
            devices=self._session_device_statuses(session),
        )
        self._emit_log("INFO", f"Connected: {name}")
        self._emit_log(
            "INFO",
            "Device metadata: "
            f"layout={session.info.layout_id} "
            f"controls={','.join(session.info.controls) or '-'} "
            f"capabilities={','.join(session.info.capabilities) or '-'}",
        )

        # Snapshot the active profile once for the UI; profile changes during
        # streaming are reported via _on_profile_switched callback.
        self._emit_status()

        prev_t = time.perf_counter()
        prev_states: dict[str, ControllerState] = {}
        with self._binder_lock:
            cfg = self.binder.cfg
            keep_alive_s = cfg.keep_alive_s
            settings = InputReadSettings(
                deadzone=cfg.deadzone,
                curve=cfg.stick_curve,
            )
        last_keepalive = time.perf_counter()
        last_roster_check = 0.0
        roster_check_interval = DEVICE_ROSTER_CHECK_INTERVAL_S
        stable_roster_checks = 0
        try:
            for state in session.read_states(settings):
                if self._stop.is_set() or not self._stream_is_current(generation):
                    break
                now = time.perf_counter()
                dt = max(now - prev_t, 1e-3)
                prev_t = now
                if (
                    self._reload_gate.is_set()
                    and state.source_event is InputSourceEvent.SNAPSHOT
                ):
                    # A UI-triggered config reload is waiting for the binder
                    # lock. Yield this frame so the new binding table can swap
                    # in before the next physical button press is handled.
                    if state.source_id is not None:
                        prev_states[state.source_id] = state
                    time.sleep(0.002)
                    continue

                # Fire button-edge events to subscribers BEFORE the binder
                # acts on them, so the UI shows what the controller did
                # regardless of any action failures. Haptics uses the same
                # edge list, so compute it once per frame when either path
                # needs button transitions.
                with self._binder_lock:
                    needs_haptic_edges = bool(self.binder.cfg.haptics.click)
                events: list[ButtonEvent] = []
                source_key = state.source_id or ""
                previous = prev_states.get(source_key)
                if previous is not None and (
                    self.on_button_event or needs_haptic_edges
                ):
                    compared_state = (
                        ControllerState()
                        if state.source_event is InputSourceEvent.DISCONNECTED
                        else state
                    )
                    events = list(diff_states(previous, compared_state))
                    for ev in events:
                        for cb in list(self.on_button_event):
                            try:
                                cb(ev)
                            except Exception:
                                log.exception("button-event callback raised")

                with self._binder_lock:
                    if (self._stop.is_set()
                            or not self._stream_is_current(generation)):
                        break
                    if state.source_event is not InputSourceEvent.HEARTBEAT:
                        self.binder.update(state, dt=dt)
                    pointer_active = self.binder.pointer_input_active()
                if pointer_active:
                    self._mouse_activity.set()
                else:
                    self._mouse_activity.clear()

                for ev in events:
                    self._play_press_haptic(session, ev, source_id=source_key)

                # Battery changes rarely; push status only when the aggregate
                # value or one child device's runtime metadata changes.
                devices = self._session_device_statuses(session)
                known_batteries = [
                    device.battery for device in devices if device.battery >= 0
                ]
                battery = max(known_batteries, default=-1)
                charging = any(device.charging for device in devices)
                if (battery != self._battery_level
                        or charging != self._charging
                        or devices != self._last_status.devices):
                    self._battery_level = battery
                    self._charging = charging
                    self._emit_status(devices=devices)

                if (
                    now - last_roster_check
                    >= roster_check_interval
                ):
                    last_roster_check = now
                    discover_failed = False
                    try:
                        available_devices = tuple(self.device_adapter.discover())
                    except Exception:
                        discover_failed = True
                        available_devices = self._last_status.available_devices
                        log.debug(
                            "device discover failed during roster refresh",
                            exc_info=True,
                        )
                    catalog_changed = (
                        available_devices != self._last_status.available_devices
                    )
                    self._emit_status(available_devices=available_devices)
                    remove_missing = getattr(
                        session,
                        "remove_missing_devices",
                        None,
                    )
                    supports_live_remove = callable(remove_missing)
                    live_remove_ok = False
                    if supports_live_remove:
                        try:
                            available_physical_ids = set(
                                self._device_roster_signature(available_devices)
                            )
                            removed_count = remove_missing(available_physical_ids)
                            live_remove_ok = True
                            if removed_count:
                                self._emit_log(
                                    "INFO",
                                    f"Removed {removed_count} input device(s).",
                                )
                        except Exception as exc:  # noqa: BLE001 - fallback below
                            self._emit_log(
                                "WARNING",
                                f"Could not remove input device: {exc}",
                            )
                    add_sessions = getattr(session, "add_sessions", None)
                    open_additional = getattr(
                        self.device_adapter,
                        "open_additional",
                        None,
                    )
                    supports_live_add = (
                        callable(add_sessions) and callable(open_additional)
                    )
                    if supports_live_add:
                        active_physical_ids = set(
                            self._device_roster_signature(devices)
                        )
                        try:
                            new_sessions = open_additional(active_physical_ids)
                            if new_sessions:
                                add_sessions(new_sessions)
                                devices = self._session_device_statuses(session)
                                self._emit_status(
                                    controls=session.info.controls,
                                    layout_id=session.info.layout_id,
                                    devices=devices,
                                )
                                self._emit_log(
                                    "INFO",
                                    f"Added {len(new_sessions)} input device(s).",
                                )
                        except Exception as exc:  # noqa: BLE001 - active input continues
                            self._emit_log(
                                "WARNING",
                                f"Could not add input device: {exc}",
                            )
                    reconnect_for_roster = self._device_roster_changed(
                        devices,
                        active_adapter_name=session.info.adapter_name,
                        reconnect_on_added_devices=(
                            session.info.auto_open_siblings
                            and not supports_live_add
                        ),
                        discovered_devices=available_devices,
                    )
                    if reconnect_for_roster:
                        if not live_remove_ok:
                            self._emit_log(
                                "INFO",
                                "Device roster changed; reconnecting input session.",
                            )
                            self._preserve_status_for_roster_reconnect = True
                            break
                    if discover_failed or catalog_changed:
                        stable_roster_checks = 0
                        roster_check_interval = DEVICE_ROSTER_CHECK_INTERVAL_S
                    else:
                        stable_roster_checks += 1
                        if stable_roster_checks >= DEVICE_ROSTER_STABLE_CHECKS:
                            roster_check_interval = (
                                DEVICE_ROSTER_SIBLING_STEADY_INTERVAL_S
                                if session.info.auto_open_siblings
                                else DEVICE_ROSTER_STEADY_INTERVAL_S
                            )

                # Optional keep-alive: poke the controller so it doesn't idle-
                # sleep (which makes the next press laggy). Disabled when 0.
                if keep_alive_s > 0 and (
                    time.perf_counter() - last_keepalive
                ) >= keep_alive_s:
                    last_keepalive = time.perf_counter()
                    try:
                        session.keep_alive()
                    except Exception:
                        pass

                if state.source_event is InputSourceEvent.DISCONNECTED:
                    prev_states.pop(source_key, None)
                elif state.source_event is InputSourceEvent.SNAPSHOT:
                    prev_states[source_key] = state
        except ConnectionError as exc:
            self._emit_log("WARNING", f"Controller disconnected: {exc}")
        except Exception as exc:  # noqa: BLE001 - worker must survive any error
            self._emit_log("ERROR", f"Stream error: {exc}")
        finally:
            # Safety: if a push-to-talk press was still down when the controller
            # dropped, lift the held chord so modifier keys never stick down.
            self._release_voice_safety()
            # Stop the cursor: zero the cached deflection so the mouse thread
            # doesn't keep moving from the last-seen stick value.
            try:
                with self._binder_lock:
                    self.binder.reset_sticks()
                self._mouse_activity.clear()
            except Exception:
                pass
            with self._active_session_lock:
                if self._active_session is session:
                    self._active_session = None
            try:
                session.close()
            except Exception:
                pass
            if not self._preserve_status_for_roster_reconnect:
                # Battery is unknown once disconnected.
                self._battery_level = -1
                self._charging = False
                self._emit_status(connected=False)
        return True

    def _play_press_haptic(
        self,
        session,
        ev: ButtonEvent,
        *,
        source_id: str = "",
    ) -> None:
        if not ev.pressed:
            return
        with self._binder_lock:
            click_buttons = self.binder.cfg.haptics.click
            strength = self.binder.cfg.haptics.strength
        if ev.button not in click_buttons:
            return
        if HAPTIC_CLICK not in session.info.capabilities:
            return
        if ev.button.value not in session.info.controls:
            return
        now = time.perf_counter()
        haptic_key = (source_id or session.info.id, ev.button.value)
        last = self._last_haptic_at.get(haptic_key)
        if last is not None and now - last < HAPTIC_MIN_INTERVAL_S:
            return
        self._last_haptic_at[haptic_key] = now
        try:
            routed_feedback = getattr(session, "play_feedback_for_source", None)
            if source_id and callable(routed_feedback):
                routed_feedback(
                    source_id,
                    HAPTIC_CLICK,
                    ev.button.value,
                    strength=strength,
                )
            else:
                session.play_feedback(
                    HAPTIC_CLICK,
                    ev.button.value,
                    strength=strength,
                )
        except Exception as exc:
            self._emit_log(
                "WARNING",
                f"Feedback failed for {ev.button.value}: {exc}",
            )
            log.debug("feedback failed for %s", ev.button.value, exc_info=True)

    def _release_voice_safety(self) -> None:
        """Force-release any held keys (voice chord, window-cycle Alt, ...)."""
        try:
            with self._binder_lock:
                self.binder.panic_release_all()
        except Exception:
            log.exception("panic_release_all failed")
        # Belt-and-suspenders: lift every modifier in case a key-up was missed.
        try:
            self.desktop.release_all_modifiers()
        except Exception:
            pass

    def _mouse_loop(self, generation: Optional[int] = None) -> None:
        """Fixed-rate cursor mover, decoupled from HID report timing.

        Moves the cursor every MOUSE_TICK seconds from the latest stick
        deflection, so motion stays smooth even when Bluetooth reports arrive
        irregularly. Runs the daemon's whole lifetime; it emits nothing while
        the deflection is centered (disconnected or stick at rest).
        """
        MOUSE_TICK = 1.0 / 144.0   # ~144 Hz only while a stick is deflected
        MAX_DT = 0.05              # clamp so a scheduling hiccup can't jump far
        timer_active = False
        trace_enabled = os.environ.get("JOYTYPE_INPUT_TRACE") == "1"
        trace_last = time.perf_counter()
        trace_ticks = 0
        trace_max_ms = 0.0
        try:
            last = time.perf_counter()
            while not self._stop.is_set() and self._stream_is_current(generation):
                if not self._mouse_activity.is_set():
                    if timer_active:
                        self.desktop.end_high_res_timer(1)
                        timer_active = False
                    self._mouse_activity.wait(0.25)
                    last = time.perf_counter()
                    continue
                if not timer_active:
                    self.desktop.begin_high_res_timer(1)
                    timer_active = True
                    last = time.perf_counter()
                now = time.perf_counter()
                dt = now - last
                last = now
                if dt > MAX_DT:
                    dt = MAX_DT
                if self._reload_gate.is_set():
                    self._stop.wait(MOUSE_TICK)
                    last = time.perf_counter()
                    continue
                try:
                    if (self._stop.is_set()
                            or not self._stream_is_current(generation)):
                        break
                    # Mouse integration owns only its accumulator and reads
                    # immutable stick snapshots. It must never wait behind the
                    # input/profile lock: foreground-window queries and config
                    # work can block that path for seconds and visibly freeze
                    # cursor motion. Binder replacement is an atomic reference
                    # swap; the reload gate above prevents normal UI reloads
                    # from racing this fast path.
                    binder = self.binder
                    tick_started = time.perf_counter()
                    binder.tick_mouse(dt)
                    if trace_enabled:
                        trace_ticks += 1
                        trace_max_ms = max(
                            trace_max_ms,
                            (time.perf_counter() - tick_started) * 1000,
                        )
                        if time.perf_counter() - trace_last >= 1.0:
                            log.info(
                                "mouse trace ticks=%d max_ms=%.3f active=%s",
                                trace_ticks,
                                trace_max_ms,
                                self._mouse_activity.is_set(),
                            )
                            trace_ticks = 0
                            trace_max_ms = 0.0
                            trace_last = time.perf_counter()
                except Exception:
                    log.exception("mouse tick failed")
                remaining = MOUSE_TICK - (time.perf_counter() - now)
                if remaining > 0:
                    self._stop.wait(remaining)
        finally:
            if timer_active:
                self.desktop.end_high_res_timer(1)

    # ------------------------------------------------------------------
    # UI-driven actions
    # ------------------------------------------------------------------

    def _request_active_session_stop(self) -> None:
        with self._active_session_lock:
            session = self._active_session
        if session is None:
            return
        request_stop = getattr(session, "request_stop", None)
        if callable(request_stop):
            try:
                request_stop()
            except Exception:
                log.debug("active device stop request failed", exc_info=True)

    def set_profile(self, name: str) -> None:
        """Force a profile (``__auto__`` to reset to auto-detect)."""
        with self._binder_lock:
            self.binder.set_profile(name)
        self._emit_status()

    def reload_config(self, *, max_block_s: float | None = None) -> bool:
        """Public reload entry point (e.g. GUI 'Reload' button)."""
        gate_reload = max_block_s is not None
        if gate_reload:
            self._enter_reload_gate()
        try:
            self._reload_config(lock_timeout=max_block_s)
            self._emit_log("INFO", "Config reloaded.")
            self._emit_status()
            if gate_reload:
                self._leave_reload_gate()
            return True
        except TimeoutError:
            self._emit_log("WARNING", "Config reload deferred; input loop is busy.")
            scheduled = self._schedule_deferred_reload(gate_already_held=gate_reload)
            if gate_reload and not scheduled:
                self._leave_reload_gate()
            return False
        except ConfigError as exc:
            self._emit_log("ERROR", f"Config error: {exc}")
            if gate_reload:
                self._leave_reload_gate()
            return False
        except Exception:
            if gate_reload:
                self._leave_reload_gate()
            raise

    def _enter_reload_gate(self) -> None:
        with self._reload_gate_lock:
            self._reload_gate_depth += 1
            self._reload_gate.set()

    def _leave_reload_gate(self) -> None:
        with self._reload_gate_lock:
            self._reload_gate_depth = max(0, self._reload_gate_depth - 1)
            if self._reload_gate_depth == 0:
                self._reload_gate.clear()

    def _schedule_deferred_reload(self, *, gate_already_held: bool = False) -> bool:
        with self._reload_deferred_lock:
            if (
                self._reload_deferred_thread is not None
                and self._reload_deferred_thread.is_alive()
            ):
                return False
            thread = threading.Thread(
                target=self._run_deferred_reload,
                args=(gate_already_held,),
                name="input-platform-reload",
                daemon=True,
            )
            self._reload_deferred_thread = thread
            thread.start()
            return True

    def _run_deferred_reload(self, gate_already_held: bool = False) -> None:
        if not gate_already_held:
            self._enter_reload_gate()
        try:
            self._reload_config()
            self._emit_log("INFO", "Config reloaded.")
            self._emit_status()
        except ConfigError as exc:
            self._emit_log("ERROR", f"Config error: {exc}")
        except Exception as exc:  # noqa: BLE001 - background reload must not die loudly
            self._emit_log("ERROR", f"Config reload failed: {exc}")
            log.exception("deferred config reload failed")
        finally:
            with self._reload_deferred_lock:
                current = threading.current_thread()
                if self._reload_deferred_thread is current:
                    self._reload_deferred_thread = None
            self._leave_reload_gate()

    def _reload_config(self, *, lock_timeout: float | None = None) -> None:
        """Rebuild the binder from disk after safely releasing held actions."""
        fresh = self._build_binder()
        if lock_timeout is None:
            self._binder_lock.acquire()
        else:
            if not self._binder_lock.acquire(timeout=max(lock_timeout, 0.0)):
                raise TimeoutError("binder is busy")
        try:
            manual_profile = self.binder._manual_profile  # noqa: SLF001
            active_profile = self.binder._active_name  # noqa: SLF001

            # Release old stateful actions only after the new config compiles,
            # and while HID/mouse dispatch is paused. If reload is invalid, the
            # running binder and held state stay intact.
            self.binder.panic_release_all()

            if manual_profile in fresh._compiled:  # noqa: SLF001
                fresh._manual_profile = manual_profile  # noqa: SLF001
            if active_profile in fresh._compiled:  # noqa: SLF001
                fresh._active_name = active_profile  # noqa: SLF001
            self.binder = fresh
        finally:
            self._binder_lock.release()
        with self._binder_lock:
            pointer_check = getattr(self.binder, "pointer_input_active", None)
            pointer_active = bool(pointer_check()) if callable(pointer_check) else False
        if pointer_active:
            self._mouse_activity.set()
        else:
            self._mouse_activity.clear()
