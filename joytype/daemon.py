"""Controller daemon - the runtime engine, decoupled from any UI.

The JoyType WebEngine host drives this :class:`ControllerDaemon` from the GUI
thread. The daemon owns:

- a worker thread that drives the process-owned
  :class:`~joytype.input_runtime.InputRuntime` and feeds its typed batches to
  the :class:`~joytype.binder.Binder`
- retry policy around InputRuntime connections (controllers sleep, Bluetooth
  drops)
- a dedicated config watcher that remains live during long input streams
- a callback surface (``on_event``, ``on_profile_change``, ``on_state_change``)
  that the WebEngine host subscribes to for live updates

Threading model
---------------
The worker runs in its own thread. Callbacks run synchronously on whichever
thread invokes the daemon operation: worker-originated events use the worker,
while UI commands may publish from the UI caller thread. UI hosts MUST marshal
callbacks onto their own thread (Qt: ``QMetaObject.invokeMethod`` or a
``Signal``; JoyType's host layer handles this). The daemon never imports any UI
framework on purpose.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Optional

from . import __version__, config_writer
from .application_core import ApplicationCore, ProfileState
from .binder import Binder
from .config import Config, ConfigError, load_config
from .desktop import DesktopEffects, PermissionStatus, create_desktop_effects
from .device import (
    HAPTIC_CLICK,
    DeviceAdapter,
    DeviceInfo,
    DeviceRuntimeStatus,
    InputReadSettings,
    create_device_adapter,
)
from .foreground_context import (
    ForegroundContextObserver,
    ForegroundContextOwner,
    ForegroundContextSnapshot,
    create_foreground_context_adapter,
)
from .input_runtime import (
    InputBatch,
    InputFeedbackCommand,
    InputRuntime,
    InputRuntimePolicy,
    LogicalInputKind,
    RuntimeSourceSnapshot,
    RuntimeSourceLifecycle,
)
from .mapping_plan import MappingPlan
from .profile_contract import (
    ApplicationMutation,
    ApplicationSettingsSnapshot,
    ConfigurationRevisionConflictError,
    ProfileMutation,
    ProfileWorkspaceSnapshot,
    SetBinding,
    application_settings_snapshot,
    profile_workspace_snapshot,
)
from .profile_workspace import (
    PreparedProfileChange,
    ProfileWorkspace,
    ProfileWorkspaceConflictError,
)
from .state import (
    ButtonEvent,
    ControllerState,
    InputSourceEvent,
    StickState,
    parse_button,
)

log = logging.getLogger("joytype")
_DaemonThread = threading.Thread
_ANY_STATUS_ERROR = object()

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


def _source_status_key(source: RuntimeSourceSnapshot) -> tuple:
    """Return the control-plane fields that require a UI status update.

    Report timestamps, sequence counters, and analog values advance on every
    HID report. They belong to the Input Batch/telemetry seams and must not
    churn the revision used for configuration concurrency. The source snapshot
    is refreshed when lifecycle, health, generation, or capabilities change,
    so transition diagnostics still include the latest report timestamp.
    """

    return (
        source.source_id,
        source.generation,
        source.lifecycle,
        source.health,
        source.health_changed_at,
        source.controls,
    )


def _same_source_status(
    current: tuple[RuntimeSourceSnapshot, ...],
    candidate: tuple[RuntimeSourceSnapshot, ...],
) -> bool:
    return tuple(map(_source_status_key, current)) == tuple(
        map(_source_status_key, candidate)
    )


# ---------------------------------------------------------------------------
# Callback protocols - UIs implement these, daemon calls them
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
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
    sources: tuple[RuntimeSourceSnapshot, ...] = ()
    desktop_platform: str = ""
    desktop_capabilities: tuple[str, ...] = ()
    permissions: tuple[PermissionStatus, ...] = ()


# Callback signatures. Delivery is synchronous on the invoking thread.
StatusCallback = Callable[[DaemonStatus], None]
ConfigurationCallback = Callable[[], None]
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
        desktop: DesktopEffects | None = None,
        foreground_context: ForegroundContextOwner | None = None,
    ) -> None:
        self.config_path = Path(config_path).resolve()
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config not found: {self.config_path}")

        self.device_adapter: DeviceAdapter = device_adapter or create_device_adapter()
        self.input_runtime = InputRuntime(self.device_adapter)
        self.desktop_effects: DesktopEffects = desktop or create_desktop_effects()
        self.profile_workspace = ProfileWorkspace(
            self.config_path,
            desktop=self.desktop_effects,
        )
        if foreground_context is None:
            context_adapter = create_foreground_context_adapter()
            foreground_context = ForegroundContextObserver(
                context_adapter.get_foreground_window,
            )
        # One process-owned observer feeds the initial Binder and every reload.
        # It is intentionally created before _build_binder() below.
        self._foreground_context = foreground_context
        self._foreground_context_started = False
        self._runtime_started = False

        self._lifecycle_lock = threading.RLock()
        self._binder_lock = threading.RLock()
        self._status_lock = threading.RLock()
        self._watcher_commit_lock = threading.Lock()
        self._reload_error_lock = threading.RLock()
        self._reload_deferred_lock = threading.Lock()
        self._reload_deferred_thread: Optional[threading.Thread] = None
        self._reload_deferred_generation: int | None = None
        self._reload_gate = threading.Event()
        self._reload_gate_lock = threading.Lock()
        self._reload_gate_depth = 0
        self._reload_gate_depths: dict[int, int] = {}
        self._reload_gate_generation = 0
        self._worker_generation = 0
        self._configuration_revision = 0
        self._mouse_activity = threading.Event()
        self._actions_shutdown = False

        # Binder and configuration identity come from the same exact document.
        # Config errors surface immediately before any callback can observe it.
        initial_document = self.config_path.read_text(encoding="utf-8")
        initial_config = self._parse_configuration_document(initial_document)
        self.binder: Binder = self._build_binder(config=initial_config)
        self._configuration_document = initial_document
        self._last_status: DaemonStatus = DaemonStatus(
            connected=False,
            running=False,
            desktop_platform=self.desktop_effects.platform_id,
            desktop_capabilities=tuple(self.desktop_effects.capabilities),
            permissions=tuple(self.desktop_effects.permission_status()),
        )
        self._reload_error_message: str | None = None
        self._runtime_error_message: str | None = None
        self._runtime_error_clear_on_connect = False
        # Latest battery reading from the stream (coarse 0..4, -1=unknown).
        self._battery_level: int = -1
        self._charging: bool = False
        # Dedupe the "no controller found" log across a search episode.
        self._search_logged: bool = False
        self._last_haptic_at: dict[tuple[str, str], float] = {}
        self._preserve_status_for_roster_reconnect: bool = False

        # Callback lists - UIs append to these. Delivery is synchronous on the
        # invoking thread; UI hosts must marshal as documented above.
        self.on_status: list[StatusCallback] = []
        self.on_configuration_change: list[ConfigurationCallback] = []
        self.on_button_event: list[EventCallback] = []
        self.on_log: list[LogCallback] = []
        self.application_core = ApplicationCore(self)

        # Thread control.
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        # Config observation must not depend on one input connection episode
        # returning, because a healthy Device stream can remain live for hours.
        self._config_worker: Optional[threading.Thread] = None
        # Dedicated fixed-rate mouse mover (smooth cursor independent of HID
        # report jitter). Runs for the daemon's lifetime.
        self._mouse_worker: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------

    def _build_binder(
        self,
        config: Config | None = None,
        mapping_plan: MappingPlan | None = None,
    ) -> Binder:
        cfg = config or load_config(self.config_path)
        return Binder(
            cfg,
            desktop=self.desktop_effects,
            foreground_context=self._foreground_context,
            mapping_plan=mapping_plan,
        )

    def _parse_configuration_document(self, document: str) -> Config:
        """Parse one exact on-disk document and attach reload metadata."""

        config = config_writer.parse_document(document)
        config.source = self.config_path
        config._loaded_mtime = self.config_path.stat().st_mtime
        return config

    def _activate_binder_locked(self, fresh: Binder) -> None:
        """Release old Mapping ownership and install a prepared Binder."""

        manual_profile = self.binder._manual_profile  # noqa: SLF001
        active_profile = self.binder._active_name  # noqa: SLF001
        old_binder = self.binder
        old_binder.panic_release_all()

        if manual_profile in fresh._compiled:  # noqa: SLF001
            fresh._manual_profile = manual_profile  # noqa: SLF001
        if active_profile in fresh._compiled:  # noqa: SLF001
            fresh._active_name = active_profile  # noqa: SLF001
        self.binder = fresh
        shutdown_actions = getattr(old_binder, "shutdown_actions", None)
        if callable(shutdown_actions):
            try:
                stopped = shutdown_actions(timeout=1.0)
            except Exception:
                log.exception("Stopping replaced ActionRuntime lanes failed")
            else:
                if not stopped:
                    log.warning(
                        "Replaced ActionRuntime lanes did not stop within timeout"
                    )

    @staticmethod
    def _discard_prepared_binder(fresh: Binder) -> None:
        """Stop a compiled Binder that lost a configuration race."""

        shutdown_actions = getattr(fresh, "shutdown_actions", None)
        if callable(shutdown_actions):
            shutdown_actions(timeout=0.1)

    @staticmethod
    def _batch_button_events(batch: InputBatch) -> tuple[ButtonEvent, ...]:
        events: list[ButtonEvent] = []
        for event in batch.discrete_events:
            if event.kind is LogicalInputKind.CONTROL_PRESSED:
                assert event.control is not None
                events.append(ButtonEvent(parse_button(event.control), pressed=True))
            elif event.kind is LogicalInputKind.CONTROL_RELEASED:
                assert event.control is not None
                events.append(ButtonEvent(parse_button(event.control), pressed=False))
        return tuple(events)

    @staticmethod
    def _batch_controller_state(batch: InputBatch) -> ControllerState:
        values = dict(batch.continuous_values)
        return ControllerState(
            buttons=frozenset(
                parse_button(control) for control in batch.source.controls
            ),
            left=StickState(
                values.get("LEFT_X", 0.0),
                values.get("LEFT_Y", 0.0),
            ),
            right=StickState(
                values.get("RIGHT_X", 0.0),
                values.get("RIGHT_Y", 0.0),
            ),
            zl=values.get("ZL", 0.0),
            zr=values.get("ZR", 0.0),
            source_id=batch.source.source_id,
            source_event=(
                InputSourceEvent.DISCONNECTED
                if batch.source.lifecycle is RuntimeSourceLifecycle.OFFLINE
                else InputSourceEvent.SNAPSHOT
            ),
        )

    def _update_binder_input(
        self,
        state: ControllerState,
        *,
        dt: float,
        confirmed_events: tuple[ButtonEvent, ...] | None,
    ) -> None:
        if confirmed_events is not None:
            update_confirmed = getattr(self.binder, "update_confirmed", None)
            if callable(update_confirmed):
                update_confirmed(state, confirmed_events, dt=dt)
                return
        self.binder.update(state, dt=dt)

    def _sync_foreground_context(self, *, stop_timeout: float = 0.0) -> bool:
        """Match observer lifecycle to runtime state and Profile requirements."""

        with self._lifecycle_lock:
            should_run = (
                self._runtime_started and self.binder.has_automatic_profiles
            )
            if should_run:
                if not self._foreground_context_started:
                    self._foreground_context.start()
                    self._foreground_context_started = True
                return True
            if not self._foreground_context_started:
                return True
            self._foreground_context_started = False
            return self._foreground_context.stop(timeout=stop_timeout)

    def _emit_status(self, **overrides) -> bool:
        """Rebuild the status snapshot and fan out to subscribers."""

        published, next_status = self._commit_status(**overrides)
        if next_status is not None:
            self._fanout_status(next_status)
        return published

    def _commit_status(
        self,
        **overrides,
    ) -> tuple[bool, DaemonStatus | None]:
        """Commit one status projection without invoking arbitrary callbacks."""

        expected_error = overrides.pop("_expected_error", _ANY_STATUS_ERROR)
        expected_generation = overrides.pop("_expected_generation", None)
        permissions = overrides.get("permissions")
        if permissions is None:
            try:
                permissions = tuple(self.desktop_effects.permission_status())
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
        generation_owner = (
            self._lifecycle_lock
            if expected_generation is not None
            else nullcontext()
        )
        with generation_owner:
            if (
                expected_generation is not None
                and expected_generation != self._worker_generation
            ):
                return False, None
            with self._binder_lock:
                profile_state = self.binder.profile_state()
                with self._status_lock:
                    previous = self._last_status
                    if (
                        expected_error is not _ANY_STATUS_ERROR
                        and previous.error != expected_error
                    ):
                        return False, None
                    connected = overrides.get("connected", previous.connected)
                    controls = overrides.get("controls", previous.controls)
                    layout_id = overrides.get("layout_id", previous.layout_id)
                    devices = overrides.get("devices", previous.devices)
                    available_devices = overrides.get(
                        "available_devices",
                        previous.available_devices,
                    )
                    sources = overrides.get("sources", previous.sources)
                    if not connected:
                        controls = ()
                        layout_id = ""
                        devices = ()
                    next_status = DaemonStatus(
                        connected=connected,
                        device_name=overrides.get(
                            "device_name",
                            previous.device_name,
                        ),
                        profile=overrides.get("profile", profile_state.active),
                        manual_profile=overrides.get(
                            "manual_profile",
                            profile_state.manual,
                        ),
                        running=overrides.get("running", previous.running),
                        error=overrides.get("error", previous.error),
                        battery=overrides.get("battery", self._battery_level),
                        charging=overrides.get("charging", self._charging),
                        controls=tuple(controls),
                        layout_id=layout_id,
                        devices=tuple(devices),
                        available_devices=tuple(available_devices),
                        sources=tuple(sources),
                        desktop_platform=overrides.get(
                            "desktop_platform",
                            self.desktop_effects.platform_id,
                        ),
                        desktop_capabilities=tuple(
                            overrides.get(
                                "desktop_capabilities",
                                self.desktop_effects.capabilities,
                            )
                        ),
                        permissions=tuple(permissions),
                    )
                    if next_status == previous:
                        return True, None
                    self._last_status = next_status
            return True, next_status

    def _fanout_status(self, status: DaemonStatus) -> None:
        """Notify status subscribers after every daemon lock is released."""

        for cb in list(self.on_status):
            try:
                cb(status)
            except Exception:
                log.exception("status callback raised")

    def _emit_log(self, level: str, message: str) -> None:
        for cb in list(self.on_log):
            try:
                cb(level, message)
            except Exception:
                log.exception("log callback raised")

    def _emit_configuration_change(self) -> None:
        """Publish one accepted configuration generation outside Binder locks."""

        for callback in list(self.on_configuration_change):
            try:
                callback()
            except Exception:
                log.exception("configuration callback raised")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Spawn the worker thread. Safe to call once."""
        next_status = None
        with self._lifecycle_lock:
            if self._worker is not None:
                if self._worker.is_alive():
                    return
                self._worker = None
            if self._mouse_worker is not None:
                if self._mouse_worker.is_alive():
                    return
                self._mouse_worker = None
            if self._config_worker is not None:
                if self._config_worker.is_alive():
                    return
                self._config_worker = None

            if self._actions_shutdown:
                with self._binder_lock:
                    fresh = self._build_binder(
                        config=self.binder.cfg,
                        mapping_plan=self.binder.mapping_plan,
                    )
                    self._activate_binder_locked(fresh)
                    self._actions_shutdown = False

            self._worker_generation += 1
            generation = self._worker_generation
            self._stop.clear()
            with self._reload_error_lock:
                self._reload_error_message = None
                self._runtime_error_message = None
                self._runtime_error_clear_on_connect = False
            self._select_reload_gate_generation(generation)
            self._mouse_activity.clear()
            self._runtime_started = True
            # Observation owns its own background/platform scheduling and is
            # enabled only when this configuration has automatic Profiles.
            self._sync_foreground_context()
            # Self-heal: clear any modifier left stuck by a previous crash /
            # force-kill (e.g. Alt held by the window-cycler when the process
            # was killed mid-cycle), so a fresh launch never inherits a jammed
            # keyboard.
            try:
                self.desktop_effects.release_all_modifiers()
            except Exception:
                pass
            self._worker = _DaemonThread(
                target=self._run_owned_worker,
                args=("input", generation, self._run, generation),
                name="input-platform-worker",
                daemon=True,
            )
            self._worker.start()
            self._config_worker = _DaemonThread(
                target=self._run_owned_worker,
                args=(
                    "config",
                    generation,
                    self._run_config_watcher,
                    generation,
                ),
                name="input-platform-config",
                daemon=True,
            )
            self._config_worker.start()
            self._mouse_worker = _DaemonThread(
                target=self._run_owned_worker,
                args=("mouse", generation, self._mouse_loop, generation),
                name="input-platform-mouse", daemon=True,
            )
            self._mouse_worker.start()
            previous = self.status
            _published, next_status = self._commit_status(
                _expected_generation=generation,
                permissions=previous.permissions,
                running=True,
                error="",
            )
        if next_status is not None:
            self._fanout_status(next_status)

    def stop(self) -> None:
        """Signal the worker to stop and join it."""
        next_status = None
        with self._lifecycle_lock:
            generation = self._worker_generation
            self._runtime_started = False
            # Linearize stop against watcher commit admission. A candidate
            # already admitted completes before stop is visible; every later
            # candidate observes the stop and is discarded.
            with self._watcher_commit_lock:
                self._stop.set()
            self._mouse_activity.set()
            worker = self._worker
            config_worker = self._config_worker
            mouse_worker = self._mouse_worker
            deferred_worker = (
                self._reload_deferred_thread
                if self._reload_deferred_generation == self._worker_generation
                else None
            )
            foreground_stopped = self._sync_foreground_context(stop_timeout=1.0)
        self.input_runtime.request_stop()
        if not foreground_stopped:
            log.warning("Foreground Context observer did not stop within timeout")
        if worker is not None:
            worker.join(timeout=5.0)
        if config_worker is not None:
            config_worker.join(timeout=1.0)
        if mouse_worker is not None:
            mouse_worker.join(timeout=1.0)
        if deferred_worker is not None:
            deferred_worker.join(timeout=1.0)
        with self._lifecycle_lock:
            worker_alive = worker is not None and worker.is_alive()
            config_alive = (
                config_worker is not None and config_worker.is_alive()
            )
            mouse_alive = mouse_worker is not None and mouse_worker.is_alive()
            if self._worker is worker and not worker_alive:
                self._worker = None
            if self._mouse_worker is mouse_worker and not mouse_alive:
                self._mouse_worker = None
            if self._config_worker is config_worker and not config_alive:
                self._config_worker = None
            running = self._workers_running_locked(generation)
            # Linearize permanent lane shutdown with the next start. The next
            # generation cannot inspect/rebuild Binder until this completes.
            self._release_action_safety(shutdown=True)
            previous = self.status
            _published, next_status = self._commit_status(
                _expected_generation=generation,
                permissions=previous.permissions,
                running=running,
                connected=False,
            )
        if next_status is not None:
            self._fanout_status(next_status)

    def _run_owned_worker(
        self,
        role: str,
        generation: int,
        target,
        *args,
    ) -> None:
        """Run one generation-owned worker and publish its eventual exit."""

        try:
            target(*args)
        finally:
            self._worker_finished(role, generation, threading.current_thread())

    def _worker_finished(
        self,
        role: str,
        generation: int,
        thread: threading.Thread,
    ) -> None:
        """Clear one exact worker reference and recompute current running state."""

        attribute = {
            "input": "_worker",
            "config": "_config_worker",
            "mouse": "_mouse_worker",
            "deferred": "_reload_deferred_thread",
        }[role]
        with self._lifecycle_lock:
            if role == "deferred":
                with self._reload_deferred_lock:
                    if self._reload_deferred_thread is thread:
                        self._reload_deferred_thread = None
                        self._reload_deferred_generation = None
            elif getattr(self, attribute) is thread:
                setattr(self, attribute, None)
            if generation != self._worker_generation:
                return
            running = self._workers_running_locked(generation)
            previous = self.status
            _published, next_status = self._commit_status(
                _expected_generation=generation,
                permissions=previous.permissions,
                running=running,
                connected=False if not running else previous.connected,
            )
        if next_status is not None:
            self._fanout_status(next_status)

    def _workers_running_locked(self, generation: int) -> bool:
        """Return current generation liveness while lifecycle ownership is held."""

        return any(
            worker is not None and worker.is_alive()
            for worker in (
                self._worker,
                self._config_worker,
                self._mouse_worker,
                (
                    self._reload_deferred_thread
                    if self._reload_deferred_generation == generation
                    else None
                ),
            )
        )

    @property
    def status(self) -> DaemonStatus:
        with self._status_lock:
            return self._last_status

    def refresh_status(self) -> DaemonStatus:
        """Refresh permission-backed fields and return the latest status."""
        self._emit_status()
        return self.status

    def capture_application_state(
        self,
    ) -> tuple[
        DaemonStatus,
        ForegroundContextSnapshot,
        ProfileState,
        ProfileWorkspaceSnapshot,
        ApplicationSettingsSnapshot,
        int,
    ]:
        """Capture cached Host state coherently without performing native I/O."""

        with self._binder_lock:
            foreground_context = self._foreground_context.current()
            profile = self.binder.profile_state()
            workspace = profile_workspace_snapshot(
                self.binder.cfg,
                default_name=self.binder.mapping_plan.default_name,
            )
            settings = application_settings_snapshot(self.binder.cfg)
            configuration_revision = self._configuration_revision
            with self._status_lock:
                status = self._last_status
        if (
            status.profile != profile.active
            or status.manual_profile != profile.manual
        ):
            status = replace(
                status,
                profile=profile.active,
                manual_profile=profile.manual,
            )
        return (
            status,
            foreground_context,
            profile,
            workspace,
            settings,
            configuration_revision,
        )

    # ------------------------------------------------------------------
    # Worker thread
    # ------------------------------------------------------------------

    def _is_worker_current(self, generation: int) -> bool:
        with self._lifecycle_lock:
            return generation == self._worker_generation

    def _stream_is_current(self, generation: Optional[int]) -> bool:
        return generation is None or self._is_worker_current(generation)

    def _sync_input_runtime_status(self, *, force: bool = False) -> None:
        snapshot = self.input_runtime.snapshot
        if not snapshot.connected:
            current = self.status
            if force or (
                current.connected
                or current.available_devices != snapshot.available_devices
                or not _same_source_status(current.sources, snapshot.sources)
            ):
                self._emit_status(
                    connected=False,
                    available_devices=snapshot.available_devices,
                    sources=snapshot.sources,
                )
            return
        devices = snapshot.devices
        known_batteries = [
            device.battery for device in devices if device.battery >= 0
        ]
        battery = max(known_batteries, default=-1)
        charging = any(device.charging for device in devices)
        next_status = None
        with self._reload_error_lock:
            current = self.status
            if not force and (
                current.connected == snapshot.connected
                and current.device_name == snapshot.device_name
                and current.controls == snapshot.controls
                and current.layout_id == snapshot.layout_id
                and current.devices == devices
                and current.available_devices == snapshot.available_devices
                and _same_source_status(current.sources, snapshot.sources)
                and self._battery_level == battery
                and self._charging == charging
            ):
                return
            self._battery_level = battery
            self._charging = charging
            if self._runtime_error_clear_on_connect:
                self._runtime_error_message = None
                self._runtime_error_clear_on_connect = False
            connected_error = self._project_error_locked()
            _published, next_status = self._commit_status(
                _expected_error=current.error,
                connected=snapshot.connected,
                device_name=snapshot.device_name,
                error=connected_error,
                controls=snapshot.controls,
                layout_id=snapshot.layout_id,
                devices=devices,
                available_devices=snapshot.available_devices,
                sources=snapshot.sources,
            )
        if next_status is not None:
            self._fanout_status(next_status)

    def _consume_runtime_batch(self, batch: InputBatch, *, dt: float) -> None:
        self.application_core.consume_input_batch(batch)
        events = self._batch_button_events(batch)
        runtime_state = self._batch_controller_state(batch)

        for event in events:
            for callback in list(self.on_button_event):
                try:
                    callback(event)
                except Exception:
                    log.exception("button-event callback raised")

        with self._binder_lock:
            self._update_binder_input(
                runtime_state,
                dt=dt,
                confirmed_events=events,
            )
            pointer_input_active = getattr(
                self.binder,
                "pointer_input_active",
                None,
            )
            pointer_active = (
                bool(pointer_input_active())
                if callable(pointer_input_active)
                else False
            )
        if pointer_active:
            self._mouse_activity.set()
        else:
            self._mouse_activity.clear()

        for event in events:
            self._play_press_haptic(
                event,
                source_id=batch.source.source_id,
            )

    def _run(self, generation: int) -> None:
        """Top-level input worker loop: connect, stream, and reconnect."""
        self._emit_log("INFO", f"JoyType {__version__} worker started.")
        search_start = time.perf_counter()  # when the current search episode began

        while not self._stop.is_set() and self._is_worker_current(generation):
            # --- Connect + stream -------------------------------------------
            connected = self._connect_and_stream(generation)

            if self._stop.is_set() or not self._is_worker_current(generation):
                break

            if self._preserve_status_for_roster_reconnect:
                self._preserve_status_for_roster_reconnect = False
                search_start = time.perf_counter()
                continue

            self._publish_runtime_status(
                "disconnected" if connected else None,
                clear_on_connect=True,
                connected=False,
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
        self._emit_status(connected=False)

    def _run_config_watcher(self, generation: int) -> None:
        """Observe exact document changes independently of Device lifetime."""

        rejected_document: str | None = None
        watcher_error_pending = False
        while (
            not self._stop.wait(CONFIG_CHECK_INTERVAL)
            and self._is_worker_current(generation)
        ):
            try:
                document = self.config_path.read_text(encoding="utf-8")
            except Exception as exc:  # noqa: BLE001 - watcher must survive I/O
                if self._stop.is_set() or generation != self._worker_generation:
                    break
                self._report_reload_failure(
                    exc,
                    expected_generation=generation,
                )
                watcher_error_pending = True
                continue
            with self._binder_lock:
                active_document = self._configuration_document
            if document == active_document:
                rejected_document = None
                if watcher_error_pending:
                    self._clear_reload_failure(
                        expected_generation=generation,
                    )
                    watcher_error_pending = False
                continue
            if document == rejected_document:
                continue

            self._emit_generation_log(
                generation,
                "INFO",
                "Config file changed; reloading...",
            )
            try:
                changed = self._reload_config(
                    skip_if_active=True,
                    owner_generation=generation,
                )
            except ConfigError as exc:
                if self._stop.is_set() or generation != self._worker_generation:
                    break
                rejected_document = document
                self._report_reload_failure(
                    exc,
                    expected_generation=generation,
                )
                watcher_error_pending = True
                continue
            except Exception as exc:  # noqa: BLE001 - watcher retries transient failures
                if self._stop.is_set() or generation != self._worker_generation:
                    break
                self._report_reload_failure(
                    exc,
                    expected_generation=generation,
                )
                watcher_error_pending = True
                continue

            rejected_document = None
            if self._stop.is_set() or generation != self._worker_generation:
                break
            if changed:
                self._complete_owned_reload(generation)
            else:
                self._clear_reload_failure(
                    expected_generation=generation,
                )
            watcher_error_pending = False

    def _connect_and_stream(self, generation: Optional[int] = None) -> bool:
        """Run one InputRuntime connection until all Sources retire."""

        self._preserve_status_for_roster_reconnect = False
        try:
            snapshot = self.input_runtime.connect()
        except RuntimeError as exc:
            self._sync_input_runtime_status()
            if not self._search_logged:
                self._emit_log("INFO", f"{exc} (will keep retrying)")
                self._search_logged = True
            return False
        except Exception as exc:
            self._sync_input_runtime_status()
            self._emit_log("ERROR", f"open device failed: {exc}")
            return False
        self._search_logged = False
        self._sync_input_runtime_status(force=True)
        self._emit_log("INFO", f"Connected: {snapshot.device_name}")
        self._emit_log(
            "INFO",
            "Device metadata: "
            f"layout={snapshot.layout_id} "
            f"controls={','.join(snapshot.controls) or '-'} "
            f"capabilities={','.join(snapshot.capabilities) or '-'}",
        )

        self._emit_status()

        prev_t = time.perf_counter()
        with self._binder_lock:
            cfg = self.binder.cfg
            settings = InputReadSettings(
                deadzone=cfg.deadzone,
                curve=cfg.stick_curve,
            )
            keep_alive_s = cfg.keep_alive_s
        policy = InputRuntimePolicy(
            reconcile_interval_s=DEVICE_ROSTER_CHECK_INTERVAL_S,
            steady_interval_s=DEVICE_ROSTER_STEADY_INTERVAL_S,
            sibling_steady_interval_s=DEVICE_ROSTER_SIBLING_STEADY_INTERVAL_S,
            stable_checks=DEVICE_ROSTER_STABLE_CHECKS,
            keep_alive_s=keep_alive_s,
        )
        stream = self.input_runtime.read_batches(settings, policy=policy)
        try:
            for batch in stream:
                if self._stop.is_set() or not self._stream_is_current(generation):
                    break
                now = time.perf_counter()
                dt = max(now - prev_t, 1e-3)
                prev_t = now
                if (
                    self._reload_gate.is_set()
                    and not batch.discrete_events
                    and batch.source.lifecycle is RuntimeSourceLifecycle.ONLINE
                ):
                    # Reload suppresses mapping consumption, not Runtime Source
                    # health.  Health-only batches must still reach the
                    # Application Core and UI while configuration is reloaded.
                    self._sync_input_runtime_status()
                    time.sleep(0.002)
                    continue
                if self._stop.is_set() or not self._stream_is_current(generation):
                    break
                self._consume_runtime_batch(batch, dt=dt)
                self._sync_input_runtime_status()
        except ConnectionError as exc:
            self._emit_log("WARNING", f"Controller disconnected: {exc}")
        except Exception as exc:  # noqa: BLE001 - worker must survive any error
            self._emit_log("ERROR", f"Stream error: {exc}")
        finally:
            try:
                stream.close()
            except Exception:
                pass
            try:
                terminal_batches = self.input_runtime.shutdown()
                for batch in terminal_batches:
                    self._consume_runtime_batch(batch, dt=0.0)
                if not self.input_runtime.snapshot.reconnect_requested:
                    self._sync_input_runtime_status(force=True)
            except Exception:
                log.exception("InputRuntime shutdown failed")
            self._preserve_status_for_roster_reconnect = (
                self.input_runtime.snapshot.reconnect_requested
            )
            if self._preserve_status_for_roster_reconnect:
                self._emit_log(
                    "INFO",
                    "Device roster changed; reconnecting input session.",
                )
            # Safety: if a push-to-talk press was still down when the controller
            # dropped, lift the held chord so modifier keys never stick down.
            self._release_action_safety()
            # Stop the cursor: zero the cached deflection so the mouse thread
            # doesn't keep moving from the last-seen stick value.
            try:
                with self._binder_lock:
                    self.binder.reset_sticks()
                self._mouse_activity.clear()
            except Exception:
                pass
            if not self._preserve_status_for_roster_reconnect:
                self._battery_level = -1
                self._charging = False
                self._emit_status(connected=False)
        return True

    def _play_press_haptic(
        self,
        ev: ButtonEvent,
        *,
        source_id: str,
    ) -> None:
        if not ev.pressed:
            return
        with self._binder_lock:
            click_buttons = self.binder.cfg.haptics.click
            strength = self.binder.cfg.haptics.strength
        if ev.button not in click_buttons:
            return
        runtime = self.input_runtime.snapshot
        if HAPTIC_CLICK not in runtime.capabilities:
            return
        if ev.button.value not in runtime.controls:
            return
        now = time.perf_counter()
        haptic_key = (source_id, ev.button.value)
        last = self._last_haptic_at.get(haptic_key)
        if last is not None and now - last < HAPTIC_MIN_INTERVAL_S:
            return
        self._last_haptic_at[haptic_key] = now
        try:
            self.input_runtime.play_feedback(InputFeedbackCommand(
                source_id=source_id,
                effect=HAPTIC_CLICK,
                control=ev.button.value,
                strength=strength,
            ))
        except Exception as exc:
            self._emit_log(
                "WARNING",
                f"Feedback failed for {ev.button.value}: {exc}",
            )
            log.debug("feedback failed for %s", ev.button.value, exc_info=True)

    def _release_action_safety(self, *, shutdown: bool = False) -> None:
        """Force-release every key owned by the active ActionRuntime."""
        try:
            with self._binder_lock:
                if shutdown:
                    self._actions_shutdown = True
                    shutdown_actions = getattr(self.binder, "shutdown_actions", None)
                    if callable(shutdown_actions):
                        stopped = bool(shutdown_actions(timeout=1.0))
                    else:
                        self.binder.panic_release_all()
                        stopped = True
                    if not stopped:
                        log.warning("ActionRuntime lanes did not stop within timeout")
                else:
                    self.binder.panic_release_all()
        except Exception:
            log.exception("panic_release_all failed")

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
                        self.desktop_effects.end_high_res_timer(1)
                        timer_active = False
                    self._mouse_activity.wait(0.25)
                    last = time.perf_counter()
                    continue
                if not timer_active:
                    self.desktop_effects.begin_high_res_timer(1)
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
                self.desktop_effects.end_high_res_timer(1)

    # ------------------------------------------------------------------
    # UI-driven actions
    # ------------------------------------------------------------------

    def set_profile(self, name: str) -> None:
        """Force a profile (``__auto__`` to reset to auto-detect)."""
        with self._binder_lock:
            self.binder.set_profile(name)
        self._emit_status()

    def set_binding(self, profile: str, control: str, action: dict) -> MappingPlan:
        """Commit one Profile binding and activate its exact compiled plan."""

        with self._binder_lock:
            expected_revision = self._configuration_revision
        return self.apply_profile_command(SetBinding(
            profile=profile,
            control=control,
            action=action,
            expected_configuration_revision=expected_revision,
        ))

    def apply_application_command(
        self,
        command: ApplicationMutation,
    ) -> MappingPlan:
        """Commit any configuration mutation through one exact-plan transaction."""

        with self._binder_lock:
            if (
                command.expected_configuration_revision
                != self._configuration_revision
            ):
                raise ConfigurationRevisionConflictError(
                    self._configuration_revision
                )
            source_document = self._configuration_document

        prepared = self.profile_workspace.prepare(
            command,
            source_document=source_document,
        )
        fresh = self._build_binder(
            config=prepared.config,
            mapping_plan=prepared.mapping_plan,
        )

        def activate(change: PreparedProfileChange) -> None:
            if fresh.mapping_plan is not change.mapping_plan:
                raise RuntimeError("prepared MappingPlan identity was not preserved")
            self._activate_binder_locked(fresh)

        try:
            with self._binder_lock:
                if (
                    command.expected_configuration_revision
                    != self._configuration_revision
                    or source_document != self._configuration_document
                ):
                    raise ConfigurationRevisionConflictError(
                        self._configuration_revision
                    )
                mapping_plan = self.profile_workspace.commit(
                    prepared,
                    activate=activate,
                )
                self._configuration_document = prepared.document
                self._configuration_revision += 1
        except ProfileWorkspaceConflictError:
            self._discard_prepared_binder(fresh)
            try:
                self._reload_config()
            except Exception as exc:
                log.warning(
                    "External configuration could not be accepted after "
                    "a document conflict: %s",
                    exc,
                )
            raise ConfigurationRevisionConflictError(
                self._configuration_revision
            ) from None
        except Exception:
            self._discard_prepared_binder(fresh)
            raise
        try:
            self._sync_foreground_context(stop_timeout=0.0)
        except Exception:
            log.exception(
                "Synchronizing Foreground Context after configuration edit failed"
            )
        with self._binder_lock:
            pointer_active = self.binder.pointer_input_active()
        if pointer_active:
            self._mouse_activity.set()
        else:
            self._mouse_activity.clear()
        self._emit_log("INFO", "Configuration change applied.")
        self._emit_configuration_change()
        return mapping_plan

    def apply_profile_command(self, command: ProfileMutation) -> MappingPlan:
        """Compatibility wrapper for callers that still submit Profile mutations."""

        return self.apply_application_command(command)

    def capture_stick_telemetry(self) -> dict:
        """Return the bounded shaped-stick preview without exposing Binder."""

        with self._binder_lock:
            return self.binder.stick_snapshot()

    def reload_config(self, *, max_block_s: float | None = None) -> bool:
        """Public reload entry point (e.g. GUI 'Reload' button)."""
        gate_reload = max_block_s is not None
        gate_generation = self._worker_generation
        if gate_reload:
            self._enter_reload_gate(gate_generation)
        try:
            self._reload_config(lock_timeout=max_block_s)
            self._emit_log("INFO", "Config reloaded.")
            self._clear_reload_failure()
            if gate_reload:
                self._leave_reload_gate(gate_generation)
            return True
        except TimeoutError:
            self._emit_log("WARNING", "Config reload deferred; input loop is busy.")
            scheduled = self._schedule_deferred_reload(
                gate_already_held=gate_reload,
                owner_generation=gate_generation,
            )
            if gate_reload and not scheduled:
                self._leave_reload_gate(gate_generation)
            return False
        except ConfigError as exc:
            self._report_reload_failure(exc)
            if gate_reload:
                self._leave_reload_gate(gate_generation)
            return False
        except Exception as exc:  # noqa: BLE001 - user config is recoverable
            self._report_reload_failure(exc)
            if gate_reload:
                self._leave_reload_gate(gate_generation)
            return False

    def _report_reload_failure(
        self,
        exc: BaseException,
        *,
        expected_generation: int | None = None,
        log_traceback: bool = False,
    ) -> bool:
        """Publish one consistent, recoverable reload failure."""

        message = f"Config reload failed: {exc}"
        next_status = None
        with self._lifecycle_lock:
            if expected_generation is not None and (
                self._stop.is_set()
                or expected_generation != self._worker_generation
            ):
                return False
            with self._reload_error_lock:
                with self._status_lock:
                    expected_error = self._last_status.error
                self._emit_log("ERROR", message)
                self._reload_error_message = message
                published, next_status = self._commit_status(
                    _expected_error=expected_error,
                    _expected_generation=expected_generation,
                    error=self._project_error_locked(),
                )
            if log_traceback:
                log.exception("deferred config reload failed")
        if next_status is not None:
            self._fanout_status(next_status)
        return published

    def _clear_reload_failure(
        self,
        *,
        expected_generation: int | None = None,
    ) -> bool:
        """Clear only the reload error still owned by this subsystem."""

        next_status = None
        with self._lifecycle_lock:
            if expected_generation is not None and (
                self._stop.is_set()
                or expected_generation != self._worker_generation
            ):
                return False
            with self._reload_error_lock:
                with self._status_lock:
                    expected_error = self._last_status.error
                previous_owned_error = self._project_error_locked()
                self._reload_error_message = None
                published, next_status = self._commit_status(
                    _expected_error=expected_error,
                    _expected_generation=expected_generation,
                    error=self._project_error_locked(
                        current_error=expected_error,
                        previous_owned_error=previous_owned_error,
                    ),
                )
        if next_status is not None:
            self._fanout_status(next_status)
        return published

    def _project_error_locked(
        self,
        *,
        current_error: str | None = None,
        previous_owned_error: str | None = None,
    ) -> str:
        """Project runtime-over-reload error priority under the error lock."""

        projected = (
            self._runtime_error_message or self._reload_error_message or ""
        )
        if (
            current_error is not None
            and previous_owned_error is not None
            and current_error != previous_owned_error
        ):
            return current_error
        return projected

    def _publish_runtime_status(
        self,
        error: str | None,
        *,
        clear_on_connect: bool = False,
        **overrides,
    ) -> bool:
        """Update runtime-error ownership and publish outside the error lock."""

        next_status = None
        with self._reload_error_lock:
            with self._status_lock:
                expected_error = self._last_status.error
            self._runtime_error_message = error
            self._runtime_error_clear_on_connect = (
                error is not None and clear_on_connect
            )
            published, next_status = self._commit_status(
                _expected_error=expected_error,
                error=self._project_error_locked(),
                **overrides,
            )
        if next_status is not None:
            self._fanout_status(next_status)
        return published

    def _emit_generation_log(
        self,
        generation: int,
        level: str,
        message: str,
    ) -> bool:
        """Publish a worker log only while its generation still owns runtime."""

        with self._lifecycle_lock:
            if (
                self._stop.is_set()
                or generation != self._worker_generation
            ):
                return False
            self._emit_log(level, message)
            return True

    def _complete_owned_reload(self, generation: int | None) -> bool:
        """Publish success only while the scheduling generation still owns it."""

        with self._lifecycle_lock:
            if generation is not None and (
                self._stop.is_set()
                or generation != self._worker_generation
            ):
                return False
            self._emit_log("INFO", "Config reloaded.")
        return self._clear_reload_failure(expected_generation=generation)

    def _select_reload_gate_generation(self, generation: int) -> None:
        """Project only the active generation's reload gate to runtime loops."""

        with self._reload_gate_lock:
            self._reload_gate_generation = generation
            self._reload_gate_depth = self._reload_gate_depths.get(generation, 0)
            if self._reload_gate_depth:
                self._reload_gate.set()
            else:
                self._reload_gate.clear()

    def _enter_reload_gate(self, generation: int | None = None) -> None:
        generation = self._worker_generation if generation is None else generation
        with self._reload_gate_lock:
            depth = self._reload_gate_depths.get(generation, 0) + 1
            self._reload_gate_depths[generation] = depth
            if generation == self._reload_gate_generation:
                self._reload_gate_depth = depth
                self._reload_gate.set()

    def _leave_reload_gate(self, generation: int | None = None) -> None:
        generation = self._worker_generation if generation is None else generation
        with self._reload_gate_lock:
            depth = max(0, self._reload_gate_depths.get(generation, 0) - 1)
            if depth:
                self._reload_gate_depths[generation] = depth
            else:
                self._reload_gate_depths.pop(generation, None)
            if generation == self._reload_gate_generation:
                self._reload_gate_depth = depth
                if depth:
                    self._reload_gate.set()
                else:
                    self._reload_gate.clear()

    def _schedule_deferred_reload(
        self,
        *,
        gate_already_held: bool = False,
        owner_generation: int | None = None,
    ) -> bool:
        with self._lifecycle_lock:
            generation = (
                self._worker_generation
                if owner_generation is None
                else owner_generation
            )
            if self._stop.is_set() or generation != self._worker_generation:
                return False
            with self._reload_deferred_lock:
                if (
                    self._reload_deferred_thread is not None
                    and self._reload_deferred_thread.is_alive()
                    and self._reload_deferred_generation == generation
                ):
                    return False
                thread = _DaemonThread(
                    target=self._run_owned_worker,
                    args=(
                        "deferred",
                        generation,
                        self._run_deferred_reload,
                        gate_already_held,
                        generation,
                    ),
                    name="input-platform-reload",
                    daemon=True,
                )
                self._reload_deferred_thread = thread
                self._reload_deferred_generation = generation
                thread.start()
                return True

    def _run_deferred_reload(
        self,
        gate_already_held: bool = False,
        owner_generation: int | None = None,
    ) -> None:
        if not gate_already_held:
            self._enter_reload_gate(owner_generation)
        try:
            self._reload_config(owner_generation=owner_generation)
            self._complete_owned_reload(owner_generation)
        except ConfigError as exc:
            self._report_reload_failure(
                exc,
                expected_generation=owner_generation,
            )
        except Exception as exc:  # noqa: BLE001 - background reload must not die loudly
            self._report_reload_failure(
                exc,
                expected_generation=owner_generation,
                log_traceback=True,
            )
        finally:
            self._leave_reload_gate(owner_generation)

    def _reload_config(
        self,
        *,
        lock_timeout: float | None = None,
        skip_if_active: bool = False,
        owner_generation: int | None = None,
    ) -> bool:
        """Rebuild the binder from disk after safely releasing held actions."""
        for attempt in range(3):
            document = self.config_path.read_text(encoding="utf-8")
            config = self._parse_configuration_document(document)
            fresh = self._build_binder(config=config)
            watcher_commit_held = False
            binder_held = False
            try:
                if lock_timeout is None:
                    self._binder_lock.acquire()
                    binder_held = True
                elif self._binder_lock.acquire(timeout=max(lock_timeout, 0.0)):
                    binder_held = True
                else:
                    self._discard_prepared_binder(fresh)
                    raise TimeoutError("binder is busy")
                if owner_generation is not None:
                    self._watcher_commit_lock.acquire()
                    watcher_commit_held = True
                try:
                    stale = False
                    changed = False
                    # A command may have persisted a newer document while this
                    # reload compiled. Never activate that stale runtime plan.
                    stale = (
                        self.config_path.read_text(encoding="utf-8") != document
                    )
                    if stale:
                        pass
                    elif owner_generation is not None and (
                        self._stop.is_set()
                        or owner_generation != self._worker_generation
                    ):
                        self._discard_prepared_binder(fresh)
                        return False
                    elif (
                        skip_if_active
                        and document == self._configuration_document
                    ):
                        self._discard_prepared_binder(fresh)
                        return False
                    else:
                        # Release old stateful actions only after the new config
                        # compiles, and while HID/mouse dispatch is paused. If
                        # reload is invalid, the running binder stays intact.
                        self._activate_binder_locked(fresh)
                        self._configuration_document = document
                        self._configuration_revision += 1
                        changed = True
                finally:
                    if binder_held:
                        self._binder_lock.release()
                        binder_held = False
            finally:
                if watcher_commit_held:
                    self._watcher_commit_lock.release()
                if binder_held:
                    self._binder_lock.release()
            if changed:
                # An admitted commit always publishes exactly once, while
                # arbitrary callbacks run outside transaction/lifecycle locks.
                self._emit_configuration_change()
            if not stale:
                break
            self._discard_prepared_binder(fresh)
            if attempt == 2:
                raise ConfigError(
                    "configuration changed while reload was prepared"
                )
        try:
            self._sync_foreground_context(stop_timeout=0.0)
        except Exception as exc:  # noqa: BLE001 - config is already committed
            self._emit_log(
                "ERROR",
                f"Foreground Context synchronization failed: {exc}",
            )
            log.exception(
                "Synchronizing Foreground Context after config reload failed"
            )
        try:
            with self._binder_lock:
                pointer_check = getattr(self.binder, "pointer_input_active", None)
                pointer_active = (
                    bool(pointer_check()) if callable(pointer_check) else False
                )
            if pointer_active:
                self._mouse_activity.set()
            else:
                self._mouse_activity.clear()
        except Exception:  # noqa: BLE001 - config is already committed
            log.exception("Refreshing pointer activity after config reload failed")
        return changed
