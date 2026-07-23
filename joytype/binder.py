"""The core router: controller events -> actions.

This is the heart of JoyType. It consumes a stream of
:class:`~joytype.state.ControllerState` snapshots and decides, for each one:

1. Which profile is active? (Auto-detected from the foreground window, with
   an optional manual override.)
2. For each button edge, which action (if any) fires?
3. For each stick frame, what mouse motion (if any) should be applied?

Mouse integration runs on a fixed timebase so motion is framerate-
independent: the main loop calls :meth:`Binder.tick` once per HID frame with
the elapsed time, and the binder scales stick deflection by ``dt`` to produce
pixels-per-second motion that feels the same regardless of how fast the
controller reports.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from .action_runtime import (
    ActionOwner,
    ActionRuntime,
    PointerClickIntent,
    PointerMotionIntent,
)
from .actions import (
    Action,
    ActionContext,
    build_action,
)
from .application_core import ProfileState
from .config import Config
from .desktop import DesktopEffects, create_desktop_effects
from .foreground_context import ForegroundContextReader, ForegroundWindow
from .mapping_plan import (
    CompiledProfile,
    MappingPlan,
    TriggerBinding,
    compile_mapping_plan,
)
from .state import (
    Button,
    ButtonEvent,
    ControllerState,
    InputSourceEvent,
    StickState,
    diff_states,
)

log = logging.getLogger(__name__)

# Sentinel profile name meaning "stop overriding, go back to auto-detect".
AUTO_PROFILE = "__auto__"

# How many consecutive frames a button must STAY released before we fire its
# on_release event. At ~60-120Hz HID this is 25-50ms - imperceptible to the
# user but long enough to swallow single-frame Bluetooth jitter. Set to 0 to
# disable debouncing entirely (useful for tests).
RELEASE_DEBOUNCE_FRAMES = 3

@dataclass
class ButtonTriggerRuntime:
    """In-flight gesture state for one button."""

    binding: TriggerBinding
    pressed: bool = False
    pressed_at: float = 0.0
    pending_deadline: Optional[float] = None
    pending_press: Optional[Action] = None
    active_action: Optional[Action] = None
    action_owner: ActionOwner | None = None
    hold_ready: bool = False
    hold_fired: bool = False


class Binder:
    """Routes controller state to actions.

    Lifecycle:
        binder = Binder(cfg)
        for state in hid_stream:
            binder.update(state, dt)
    """

    def __init__(
        self,
        cfg: Config,
        *,
        desktop: DesktopEffects | None = None,
        foreground_context: ForegroundContextReader | None = None,
        mapping_plan: MappingPlan | None = None,
    ) -> None:
        self.cfg = cfg
        self.desktop: DesktopEffects = desktop or create_desktop_effects()
        self.mapping_plan = mapping_plan or compile_mapping_plan(
            cfg,
            desktop=self.desktop,
            action_builder=build_action,
        )
        self._compiled = self.mapping_plan.profiles
        self.action_runtime = ActionRuntime(self.desktop)
        self._pointer_owner = self.action_runtime.new_owner("", "pointer")
        # The daemon owns observation lifecycle. Binder only reads immutable
        # snapshots; standalone/test callers without a reader safely remain on
        # the default Profile and never perform Desktop I/O.
        self._foreground_context = foreground_context

        # Last seen snapshot - used for edge detection.
        self._prev: Optional[ControllerState] = None
        self._prev_by_source: dict[str, ControllerState] = {}
        self._source_states: dict[str, ControllerState] = {}
        # Timestamp of the previous update; for dt computation on mouse motion.
        self._last_t: float = 0.0

        # Button-release debounce. HID streams occasionally report a button
        # as released for one frame even while it's physically held (Bluetooth
        # packet loss, sensor noise). For stateful actions like voice
        # hold-to-talk, that one-frame release fires on_release prematurely,
        # confusing the dictation tool. We hold each "release" event for
        # RELEASE_DEBOUNCE_FRAMES additional frames; if the button is back to
        # pressed by then, we drop the release entirely.
        self._release_debounce: dict[Button | tuple[str, Button], int] = {}
        self._confirmed_events_override: tuple[ButtonEvent, ...] | None = None
        # Monotonic gesture clock advanced by HID frame dt. Tests can pass dt
        # directly; production uses the daemon's measured frame interval.
        self._trigger_clock: float = 0.0
        self._button_triggers: dict[
            Button | tuple[str, Button], ButtonTriggerRuntime
        ] = {}

        # Currently active profile name. ``None`` means "use auto-detect".
        # Manual override can be driven by the GUI / API.
        self._manual_profile: Optional[str] = None
        self._active_name: str = self._default_name
        # Snapshot revisions let the hot input path skip repeated Profile
        # matching while still reacting immediately to each published context.
        self._profile_context_revision: int | None = None
        self._has_auto_profiles = self.mapping_plan.has_automatic_profiles
        # Sub-pixel mouse accumulator: carry fractional pixels across frames so
        # slow / fine stick motion moves smoothly instead of truncating to 0.
        self._mouse_accum_x: float = 0.0
        self._mouse_accum_y: float = 0.0
        # Latest shaped stick deflection, written by update() (HID thread) and
        # read by tick_mouse() (the fixed-rate mouse thread). Decoupling the two
        # keeps cursor motion smooth despite irregular Bluetooth report timing.
        self._latest_left: StickState = StickState()
        self._latest_right: StickState = StickState()

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    @property
    def _default_name(self) -> str:
        """Name of the fallback profile (the one with no `match`)."""
        return self.mapping_plan.default_name

    @property
    def has_automatic_profiles(self) -> bool:
        """Whether this configuration needs Foreground Context observation."""

        return self._has_auto_profiles

    def panic_release_all(self) -> None:
        """Force-release ActionRuntime ownership and discard gesture state."""

        self.action_runtime.panic_release()
        self._button_triggers.clear()

    def shutdown_actions(self, timeout: float = 1.0) -> bool:
        """Release action state and stop this Binder's ActionRuntime lanes."""

        self._button_triggers.clear()
        return self.action_runtime.shutdown(timeout=timeout)

    # ------------------------------------------------------------------
    # Profile selection
    # ------------------------------------------------------------------

    def set_profile(self, name: str) -> None:
        """Switch to a named profile, or back to auto-detect with AUTO_PROFILE.

        Unknown profile names are warned and ignored - the user keeps typing
        in config and we don't want a half-edited file to brick the daemon.
        """
        if name == AUTO_PROFILE:
            self._manual_profile = None
            # Force the next input to consume the latest snapshot even when its
            # revision was already seen before the manual override.
            self._profile_context_revision = None
            self._current_profile()
            log.info("Profile override cleared; back to auto-detect.")
            return
        if name not in self._compiled:
            log.warning("Unknown profile %r; ignoring switch.", name)
            return
        self._manual_profile = name
        log.info("Profile manually set to %r.", name)

    def _auto_select_profile(self) -> str:
        """Pick a Profile from the latest non-blocking context snapshot."""
        if self._foreground_context is None:
            return self._default_name
        try:
            snapshot = self._foreground_context.current()
        except Exception:
            log.exception("Foreground Context snapshot read failed")
            return self._default_name
        return self._select_profile_for_window(snapshot.window)

    @staticmethod
    def _match(fg: ForegroundWindow, prof: CompiledProfile) -> bool:
        rule = prof.match
        assert rule is not None
        # Process match: compare against either the full name (with .exe) or
        # the stem. We lower-case both sides when process_icase is set.
        if rule.process:
            stem = fg.process_stem.lower() if rule.process_icase else fg.process_stem
            full = fg.process_name.lower() if rule.process_icase else fg.process_name
            wanted = (
                tuple(p.lower() for p in rule.process)
                if rule.process_icase
                else rule.process
            )
            if stem not in wanted and full not in wanted:
                return False
        if rule.title_regex is not None and not rule.title_regex.search(fg.title):
            return False
        return True

    def _current_profile(self) -> CompiledProfile:
        """Resolve the actually-active compiled profile for this frame.

        Foreground observation happens independently. This method only reads an
        immutable snapshot and re-runs matching when its revision changes.
        """
        if self._manual_profile is not None:
            return self._compiled[self._manual_profile]
        if not self._has_auto_profiles:
            return self._compiled[self._default_name]
        snapshot = None
        if self._foreground_context is not None:
            try:
                snapshot = self._foreground_context.current()
            except Exception:
                log.exception("Foreground Context snapshot read failed")
        revision = snapshot.revision if snapshot is not None else None
        if revision != self._profile_context_revision:
            self._profile_context_revision = revision
            fg = snapshot.window if snapshot is not None else None
            name = self._select_profile_for_window(fg)
            if name != self._active_name:
                log.debug("Auto profile: %s -> %s", self._active_name, name)
                self._active_name = name
        return self._compiled[self._active_name]

    def _select_profile_for_window(self, fg: ForegroundWindow | None) -> str:
        if fg is None:
            return self._default_name
        for name, prof in self.mapping_plan.profiles.items():
            if prof.match is not None and self._match(fg, prof):
                return name
        return self._default_name

    @property
    def active_profile_name(self) -> str:
        return self._manual_profile or self._active_name

    def profile_state(self) -> ProfileState:
        """Return public current Profile state without exposing Mapping internals."""

        return ProfileState(
            active=self.active_profile_name,
            manual=self._manual_profile,
            available=tuple(self.mapping_plan.profiles),
            context_revision=self._profile_context_revision,
        )

    # ------------------------------------------------------------------
    # Main entry: ingest one HID frame
    # ------------------------------------------------------------------

    def update(self, state: ControllerState, dt: Optional[float] = None) -> None:
        """Process one parsed controller snapshot.

        ``dt`` is seconds since the previous call. When omitted we derive it
        from the wall clock; pass an explicit value in tests for determinism.
        ``update_confirmed`` reuses this path with authoritative typed events.
        """
        confirmed_events = self._confirmed_events_override
        if state.source_event is InputSourceEvent.HEARTBEAT:
            return
        now = time.perf_counter()
        if dt is None:
            dt = max(now - self._last_t, 1e-3) if self._last_t else 1 / 120
        self._last_t = now
        self._trigger_clock += dt

        profile = self._current_profile()
        source_id = state.source_id or ""
        source_key = source_id
        previous = self._prev_by_source.get(source_key)
        if state.source_event is InputSourceEvent.DISCONNECTED:
            if confirmed_events is not None:
                for event in confirmed_events:
                    self._release_debounce.pop(
                        self._runtime_key(source_id, event.button),
                        None,
                    )
                    self._fire(event, profile, source_id)
            elif previous is not None:
                for btn in previous.buttons:
                    self._release_debounce.pop(
                        self._runtime_key(source_id, btn),
                        None,
                    )
                    self._fire(ButtonEvent(btn, pressed=False), profile, source_id)
            for runtime_key in list(self._release_debounce):
                key_source, _btn = self._split_runtime_key(runtime_key)
                if key_source == source_id:
                    self._release_debounce.pop(runtime_key, None)
            for runtime_key, runtime in list(self._button_triggers.items()):
                key_source, btn = self._split_runtime_key(runtime_key)
                if key_source != source_id:
                    continue
                if runtime.active_action is not None:
                    self._release_action(
                        btn,
                        runtime.active_action,
                        runtime.action_owner,
                    )
                self._button_triggers.pop(runtime_key, None)
            self.action_runtime.release_source(source_id)
            self._prev_by_source.pop(source_key, None)
            self._source_states.pop(source_key, None)
            self._refresh_sticks_from_sources()
            self._prev = state
            return
        self._process_trigger_timers()

        # --- Button edges -> bound actions (with release debouncing) -------
        # We fire presses immediately (latency-sensitive) but delay releases.
        # A "release" only counts if the button stays released across multiple
        # consecutive frames; this swallows single-frame Bluetooth jitter that
        # would otherwise fire on_release prematurely mid-hold on a stateful
        # action like voice hold-to-talk.
        was_held = previous.buttons if previous is not None else frozenset()
        is_held = state.buttons

        # A button that returns while its release is still being debounced was
        # continuously held from the user's perspective. Cancel the pending
        # release and include it in the logical previous state so this recovery
        # does not emit a second press (notably a second Alt+Tab step).
        recovered_from_jitter: set[Button] = set()
        for runtime_key in list(self._release_debounce.keys()):
            key_source, btn = self._split_runtime_key(runtime_key)
            if key_source == source_id and btn in is_held:
                self._release_debounce.pop(runtime_key, None)
                recovered_from_jitter.add(btn)
        logical_was_held = was_held | frozenset(recovered_from_jitter)

        if confirmed_events is not None:
            for runtime_key in list(self._release_debounce):
                key_source, _button = self._split_runtime_key(runtime_key)
                if key_source == source_id:
                    self._release_debounce.pop(runtime_key, None)
            for event in confirmed_events:
                self._fire(event, profile, source_id)
        else:
            # Presses: any button newly held (wasn't in prev, is now).
            for btn in is_held - logical_was_held:
                runtime_key = self._runtime_key(source_id, btn)
                self._release_debounce.pop(runtime_key, None)
                self._fire(ButtonEvent(btn, pressed=True), profile, source_id)

            # Releases: any button newly released (was in prev, isn't now).
            # But don't fire immediately - increment its debounce counter and only
            # fire once it's stayed released past RELEASE_DEBOUNCE_FRAMES.
            for btn in was_held - is_held:
                runtime_key = self._runtime_key(source_id, btn)
                count = self._release_debounce.get(runtime_key, 0) + 1
                if count > RELEASE_DEBOUNCE_FRAMES:
                    self._release_debounce.pop(runtime_key, None)
                    self._fire(ButtonEvent(btn, pressed=False), profile, source_id)
                else:
                    self._release_debounce[runtime_key] = count

            # Now handle buttons that are STILL released (in debounce countdown).
            # These don't appear in the was/is diff above (no transition this
            # frame), but each frame they stay released increments their counter.
            for runtime_key in list(self._release_debounce.keys()):
                key_source, btn = self._split_runtime_key(runtime_key)
                if key_source != source_id:
                    continue
                if btn not in was_held and btn not in is_held:
                    # Was already released last frame, still released now.
                    # (count was incremented when the transition happened, so just
                    # continue counting from there.)
                    count = self._release_debounce[runtime_key] + 1
                    if count > RELEASE_DEBOUNCE_FRAMES:
                        self._release_debounce.pop(runtime_key, None)
                        self._fire(ButtonEvent(btn, pressed=False), profile, source_id)
                    else:
                        self._release_debounce[runtime_key] = count

        # Stash the latest deflection for the fixed-rate mouse thread (see
        # tick_mouse), and handle the edge-based click here on the HID thread.
        self._source_states[source_key] = state
        self._refresh_sticks_from_sources()
        self._handle_mouse_click(state, logical_was_held)

        self._prev_by_source[source_key] = state
        self._prev = state

    def update_confirmed(
        self,
        state: ControllerState,
        events: tuple[ButtonEvent, ...],
        dt: Optional[float] = None,
    ) -> None:
        """Process state using an InputRuntime-confirmed discrete sequence."""

        if self._confirmed_events_override is not None:
            raise RuntimeError("confirmed Logical Input update is already active")
        self._confirmed_events_override = events
        try:
            self.update(state, dt=dt)
        finally:
            self._confirmed_events_override = None

    def _refresh_sticks_from_sources(self) -> None:
        source_states = tuple(self._source_states.values())
        self._latest_left = max(
            (item.left for item in source_states),
            key=lambda stick: stick.magnitude,
            default=StickState(),
        )
        self._latest_right = max(
            (item.right for item in source_states),
            key=lambda stick: stick.magnitude,
            default=StickState(),
        )

    @staticmethod
    def _runtime_key(source_id: str, btn: Button) -> Button | tuple[str, Button]:
        return (source_id, btn) if source_id else btn

    @staticmethod
    def _split_runtime_key(
        runtime_key: Button | tuple[str, Button],
    ) -> tuple[str, Button]:
        if isinstance(runtime_key, tuple):
            return runtime_key
        return "", runtime_key

    def _fire(self, ev, profile: CompiledProfile, source_id: str = "") -> None:
        """Dispatch one button event to its bound trigger binding.

        Profile INHERITANCE: a button not bound in the active profile falls back
        to the ``default`` profile. So a per-app profile only lists the buttons
        it OVERRIDES (e.g. MINUS = send key) and inherits everything else -
        voice, keyboard shortcuts, arrows - from default.
        """
        if ev.pressed:
            self._on_button_press(ev.button, profile, source_id)
        else:
            self._on_button_release(ev.button, source_id)

    def _binding_for(
        self, btn: Button, profile: CompiledProfile
    ) -> Optional[TriggerBinding]:
        binding = profile.bindings.get(btn)
        if binding is None:
            base_name = profile.base
            if base_name is None and profile.name != self._default_name:
                base_name = self._default_name
            if base_name is not None and base_name != profile.name:
                base = self._compiled.get(base_name)
                if base is not None:
                    binding = base.bindings.get(btn)
        return binding

    def _on_button_press(
        self,
        btn: Button,
        profile: CompiledProfile,
        source_id: str = "",
    ) -> None:
        now = self._trigger_clock
        runtime_key = self._runtime_key(source_id, btn)
        rt = self._button_triggers.get(runtime_key)
        if (
            rt is not None
            and rt.pending_deadline is not None
            and now <= rt.pending_deadline
            and rt.binding.double is not None
        ):
            rt.pending_deadline = None
            rt.pending_press = None
            rt.pressed = True
            rt.pressed_at = now
            rt.hold_ready = False
            rt.hold_fired = False
            rt.active_action = rt.binding.double
            rt.action_owner = self._press_action(
                btn,
                rt.binding.double,
                source_id,
                rt.binding.binding_id,
            )
            return

        binding = self._binding_for(btn, profile)
        if binding is None:
            self._button_triggers.pop(runtime_key, None)
            return

        rt = ButtonTriggerRuntime(binding=binding, pressed=True, pressed_at=now)
        self._button_triggers[runtime_key] = rt
        if binding.fires_press_immediately:
            rt.active_action = binding.press
            rt.action_owner = self._press_action(
                btn,
                binding.press,
                source_id,
                binding.binding_id,
            )

    def _on_button_release(self, btn: Button, source_id: str = "") -> None:
        runtime_key = self._runtime_key(source_id, btn)
        rt = self._button_triggers.get(runtime_key)
        if rt is None:
            return
        now = self._trigger_clock
        rt.pressed = False

        if rt.active_action is not None:
            self._release_action(btn, rt.active_action, rt.action_owner)
            self._button_triggers.pop(runtime_key, None)
            return

        hold = rt.binding.hold
        held_long_enough = (
            hold is not None
            and (rt.hold_ready or (now - rt.pressed_at) >= hold.after_s)
        )
        if held_long_enough:
            if hold.on_release:
                self._tap_action(
                    btn,
                    hold.action,
                    source_id,
                    rt.binding.binding_id,
                )
            self._button_triggers.pop(runtime_key, None)
            return

        if rt.binding.double is not None:
            rt.pending_deadline = now + rt.binding.double_s
            rt.pending_press = rt.binding.press
            return

        if rt.binding.press is not None:
            self._tap_action(
                btn,
                rt.binding.press,
                source_id,
                rt.binding.binding_id,
            )
        self._button_triggers.pop(runtime_key, None)

    def _process_trigger_timers(self) -> None:
        now = self._trigger_clock
        for runtime_key, rt in list(self._button_triggers.items()):
            source_id, btn = self._split_runtime_key(runtime_key)
            if rt.pending_deadline is not None and now >= rt.pending_deadline:
                if rt.pending_press is not None:
                    self._tap_action(
                        btn,
                        rt.pending_press,
                        source_id,
                        rt.binding.binding_id,
                    )
                self._button_triggers.pop(runtime_key, None)
                continue

            hold = rt.binding.hold
            if (
                rt.pressed
                and hold is not None
                and not rt.hold_fired
                and not rt.hold_ready
                and (now - rt.pressed_at) >= hold.after_s
            ):
                if hold.on_release:
                    rt.hold_ready = True
                else:
                    rt.active_action = hold.action
                    rt.hold_fired = True
                    rt.action_owner = self._press_action(
                        btn,
                        hold.action,
                        source_id,
                        rt.binding.binding_id,
                    )

    def _press_action(
        self,
        btn: Button,
        action: Optional[Action],
        source_id: str,
        binding_id: str,
    ) -> ActionOwner | None:
        if action is None:
            return None
        owner = self.action_runtime.new_owner(source_id, binding_id)
        ctx = ActionContext(
            desktop=self.desktop,
            runtime=self.action_runtime,
            owner=owner,
        )
        try:
            action.on_press(ctx)
        except Exception:
            log.exception("Action %r for %s press failed", action, btn.value)
        return owner

    def _release_action(
        self,
        btn: Button,
        action: Optional[Action],
        owner: ActionOwner | None,
    ) -> None:
        if action is None or owner is None:
            return
        ctx = ActionContext(
            desktop=self.desktop,
            runtime=self.action_runtime,
            owner=owner,
        )
        try:
            action.on_release(ctx)
        except Exception:
            log.exception("Action %r for %s release failed", action, btn.value)

    def _tap_action(
        self,
        btn: Button,
        action: Optional[Action],
        source_id: str,
        binding_id: str,
    ) -> None:
        if action is None:
            return
        owner = self._press_action(btn, action, source_id, binding_id)
        self._release_action(btn, action, owner)

    # ------------------------------------------------------------------
    # Mouse integration
    # ------------------------------------------------------------------

    def stick_snapshot(self) -> dict[str, dict[str, float]]:
        """Latest shaped stick deflection for GUI instrumentation.

        The mouse loop already reads these cached values, so the GUI preview
        should observe the same source of truth instead of animating its own
        decorative state.
        """
        def pack(stick: StickState) -> dict[str, float]:
            return {
                "x": stick.x,
                "y": stick.y,
                "magnitude": min(stick.magnitude, 1.0),
            }

        return {"left": pack(self._latest_left), "right": pack(self._latest_right)}

    def pointer_input_active(self) -> bool:
        """Whether a configured pointer/scroll stick is currently deflected."""
        mc = self.mapping_plan.pointer
        return (
            mc.left_stick in ("move", "scroll")
            and self._latest_left.magnitude > 0.0
        ) or (
            mc.right_stick in ("move", "scroll")
            and self._latest_right.magnitude > 0.0
        )

    def tick_mouse(self, dt: float) -> None:
        """Move/scroll from the LATEST stick deflection on a fixed timebase.

        Called by the daemon's dedicated mouse thread (not the HID loop), so
        cursor motion is smooth regardless of how irregularly Bluetooth reports
        arrive: between reports the deflection is constant, so this emits steady
        constant-velocity motion. Sub-pixel remainder carries across ticks.
        """
        mc = self.mapping_plan.pointer
        fdx = fdy = 0.0
        if mc.left_stick == "move":
            ddx, ddy = self._stick_to_delta(self._latest_left, mc.speed, mc.acceleration, dt)
            fdx += ddx
            fdy += ddy
        if mc.right_stick == "move":
            ddx, ddy = self._stick_to_delta(self._latest_right, mc.speed, mc.acceleration, dt)
            fdx += ddx
            fdy += ddy
        idx = idy = 0
        if fdx or fdy:
            self._mouse_accum_x += fdx
            self._mouse_accum_y += fdy
            idx = int(self._mouse_accum_x)
            idy = int(self._mouse_accum_y)
            if idx or idy:
                self._mouse_accum_x -= idx
                self._mouse_accum_y -= idy

        clicks = 0
        if mc.right_stick == "scroll":
            clicks = self._stick_to_scroll(self._latest_right, mc.scroll_speed, dt)
        if idx or idy or clicks:
            self.action_runtime.dispatch(
                self._pointer_owner,
                PointerMotionIntent(dx=idx, dy=idy, scroll=clicks),
            )

    def reset_sticks(self) -> None:
        """Zero the cached deflection so the cursor stops (call on disconnect)."""
        self._latest_left = StickState()
        self._latest_right = StickState()
        self._mouse_accum_x = 0.0
        self._mouse_accum_y = 0.0
        self._source_states.clear()
        self._prev_by_source.clear()
        self._release_debounce.clear()

    def _handle_mouse_click(
        self,
        state: ControllerState,
        previous_buttons: frozenset[Button] = frozenset(),
    ) -> None:
        """Fire a left click on the click-button's rising edge (HID thread)."""
        mc = self.mapping_plan.pointer
        for click_button in mc.click_buttons:
            prev_held = click_button in previous_buttons
            now_held = state.is_pressed(click_button)
            if now_held and not prev_held:
                self.action_runtime.dispatch(
                    self._pointer_owner,
                    PointerClickIntent("left"),
                )

    @staticmethod
    def _stick_to_delta(
        stick: StickState, speed: int, accel: float, dt: float
    ) -> tuple[float, float]:
        """Deflection (already dead-zoned) -> sub-pixel delta for this frame.

        Returns floats; the caller accumulates the fractional remainder across
        frames so slow motion stays smooth. The acceleration curve maps
        magnitude through ``mag ** (1 / accel)`` so a full push (1.0) stays at
        1.0 while larger acceleration values make partial deflections faster.
        """
        mag = min(stick.magnitude, 1.0)
        if mag == 0.0:
            return 0.0, 0.0
        accel = max(accel, 0.1)
        scaled = mag ** (1.0 / accel)
        # Per-axis contribution: scale x/y by their share of the magnitude.
        if stick.magnitude > 0:
            ux, uy = stick.x / stick.magnitude, stick.y / stick.magnitude
        else:
            ux, uy = 0.0, 0.0
        pixels = speed * scaled * dt
        return ux * pixels, -uy * pixels  # invert y for screen-down

    @staticmethod
    def _stick_to_scroll(stick: StickState, speed: int, dt: float) -> int:
        """Vertical deflection -> integer wheel clicks for this frame."""
        # Only vertical matters for scroll; use a soft threshold so a centered
        # stick doesn't trickle-scroll.
        v = stick.y
        if abs(v) < 0.1:
            return 0
        return int(v * speed * dt)
