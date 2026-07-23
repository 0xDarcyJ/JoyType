"""Immutable compiled Mapping state, independent of Binder runtime lifetime."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Callable, Mapping

from .actions import Action, VoiceAction, build_action, make_voice_action
from .config import Config, ConfigError, MatchRule
from .desktop import DesktopEffects
from .state import Button


DEFAULT_DOUBLE_MS = 280
DEFAULT_HOLD_MS = 350


@dataclass(frozen=True, slots=True)
class CompiledMatchRule:
    """Immutable foreground match data used by a MappingPlan."""

    process: tuple[str, ...] = ()
    process_icase: bool = True
    title_regex: re.Pattern[str] | None = None


@dataclass(frozen=True, slots=True)
class HoldTrigger:
    """Compiled hold gesture: threshold plus immutable Action."""

    action: Action
    after_s: float = DEFAULT_HOLD_MS / 1000.0
    on_release: bool = False


@dataclass(frozen=True, slots=True)
class TriggerBinding:
    """All immutable gestures assigned to one physical Control."""

    binding_id: str = ""
    press: Action | None = None
    double: Action | None = None
    hold: HoldTrigger | None = None
    double_s: float = DEFAULT_DOUBLE_MS / 1000.0

    @property
    def fires_press_immediately(self) -> bool:
        return self.press is not None and self.double is None and self.hold is None


@dataclass(frozen=True, slots=True)
class CompiledProfile:
    """One immutable compiled Profile inside a MappingPlan."""

    name: str
    bindings: Mapping[Button, TriggerBinding] = field(
        default_factory=lambda: MappingProxyType({})
    )
    match: CompiledMatchRule | None = None
    base: str | None = None
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class PointerMapping:
    """Immutable pointer-related Mapping configuration."""

    left_stick: str
    right_stick: str
    speed: int
    scroll_speed: int
    acceleration: float
    click_buttons: tuple[Button, ...]


@dataclass(frozen=True, slots=True)
class MappingPlan:
    """One fully compiled immutable Mapping revision ready for activation."""

    profiles: Mapping[str, CompiledProfile]
    default_name: str
    pointer: PointerMapping
    has_automatic_profiles: bool


ActionBuilder = Callable[..., Action]


class _MappingCompiler:
    def __init__(
        self,
        config: Config,
        desktop: DesktopEffects,
        action_builder: ActionBuilder,
    ) -> None:
        self._config = config
        self._desktop = desktop
        self._action_builder = action_builder
        self._voice_hold_action: VoiceAction | None = None
        self._voice_toggle_action: VoiceAction | None = None

    def compile(self) -> MappingPlan:
        voice = self._config.voice
        if voice.hold_hotkey:
            self._voice_hold_action = make_voice_action(
                voice.hold_hotkey,
                "hold",
                "voice.hold_hotkey",
                desktop=self._desktop,
            )
        if voice.toggle_hotkey:
            self._voice_toggle_action = make_voice_action(
                voice.toggle_hotkey,
                "toggle",
                "voice.toggle_hotkey",
                desktop=self._desktop,
            )

        profiles: dict[str, CompiledProfile] = {}
        for name, profile in self._config.profiles.items():
            bindings = {
                control: self._compile_binding(
                    raw,
                    f"profiles.{name}.{control.value}",
                )
                for control, raw in profile.bindings.items()
            }
            profiles[name] = CompiledProfile(
                name=name,
                bindings=MappingProxyType(bindings),
                match=self._compile_match(profile.match),
                base=profile.base,
                display_name=profile.display_name,
            )

        mouse = self._config.mouse
        frozen_profiles = MappingProxyType(profiles)
        return MappingPlan(
            profiles=frozen_profiles,
            default_name=self._default_profile_name(frozen_profiles),
            pointer=PointerMapping(
                left_stick=mouse.left_stick,
                right_stick=mouse.right_stick,
                speed=mouse.speed,
                scroll_speed=mouse.scroll_speed,
                acceleration=mouse.acceleration,
                click_buttons=tuple(mouse.click_buttons),
            ),
            has_automatic_profiles=any(
                profile.match is not None for profile in frozen_profiles.values()
            ),
        )

    @staticmethod
    def _compile_match(rule: MatchRule | None) -> CompiledMatchRule | None:
        if rule is None:
            return None
        return CompiledMatchRule(
            process=tuple(rule.process),
            process_icase=rule.process_icase,
            title_regex=rule.title_regex,
        )

    @staticmethod
    def _default_profile_name(
        profiles: Mapping[str, CompiledProfile],
    ) -> str:
        default = profiles.get("default")
        if default is not None and default.match is None:
            return "default"
        for name, profile in profiles.items():
            if profile.match is None:
                return name
        return "default"

    def _compile_binding(self, raw, where: str) -> TriggerBinding:
        if isinstance(raw, dict) and "triggers" in raw:
            triggers = raw["triggers"]
            if not isinstance(triggers, dict):
                raise ConfigError(f"{where}.triggers: must be a mapping")
            self._reject_push_to_talk_trigger(triggers, where)
            double_ms = int(triggers.get("double_ms", DEFAULT_DOUBLE_MS))
            if double_ms <= 0:
                raise ConfigError(f"{where}.triggers.double_ms: must be > 0")
            press = (
                self._compile_action(
                    triggers["press"],
                    f"{where}.triggers.press",
                )
                if triggers.get("press") is not None
                else None
            )
            double = (
                self._compile_action(
                    triggers["double"],
                    f"{where}.triggers.double",
                )
                if triggers.get("double") is not None
                else None
            )
            hold = (
                self._compile_hold_trigger(
                    triggers["hold"],
                    f"{where}.triggers.hold",
                )
                if triggers.get("hold") is not None
                else None
            )
            if press is None and double is None and hold is None:
                raise ConfigError(
                    f"{where}.triggers: at least one trigger is required"
                )
            return TriggerBinding(
                binding_id=where,
                press=press,
                double=double,
                hold=hold,
                double_s=double_ms / 1000.0,
            )
        return TriggerBinding(
            binding_id=where,
            press=self._compile_action(raw, where),
        )

    def _compile_hold_trigger(self, raw, where: str) -> HoldTrigger:
        if isinstance(raw, dict) and "action" in raw:
            action_raw = raw["action"]
            after_ms = int(raw.get("after_ms", DEFAULT_HOLD_MS))
            on_release = bool(raw.get("on_release", False))
        else:
            action_raw = raw
            after_ms = DEFAULT_HOLD_MS
            on_release = False
        if after_ms <= 0:
            raise ConfigError(f"{where}.after_ms: must be > 0")
        return HoldTrigger(
            action=self._compile_action(action_raw, f"{where}.action"),
            after_s=after_ms / 1000.0,
            on_release=on_release,
        )

    def _compile_action(self, raw, where: str) -> Action:
        if self._is_voice_hold_placeholder(raw):
            if self._voice_hold_action is None:
                raise ConfigError(
                    f"{where}: {{voice: true}} but no voice.hold_hotkey configured"
                )
            return self._voice_hold_action
        if self._is_voice_toggle_placeholder(raw):
            if self._voice_toggle_action is None:
                raise ConfigError(
                    f"{where}: {{voice_toggle: true}} but no voice.toggle_hotkey "
                    "configured"
                )
            return self._voice_toggle_action
        return self._action_builder(raw, where, desktop=self._desktop)

    def _reject_push_to_talk_trigger(self, triggers: dict, where: str) -> None:
        for trigger_name in ("press", "double"):
            if self._is_voice_hold_placeholder(triggers.get(trigger_name)):
                raise ConfigError(
                    f"{where}.triggers.{trigger_name}: PUSH TO TALK must be a "
                    "direct {voice: true} binding, not a gesture trigger"
                )
        hold = triggers.get("hold")
        hold_action = hold.get("action") if isinstance(hold, dict) else hold
        if self._is_voice_hold_placeholder(hold_action):
            raise ConfigError(
                f"{where}.triggers.hold: PUSH TO TALK must be a direct "
                "{voice: true} binding, not a gesture trigger"
            )

    @staticmethod
    def _is_voice_hold_placeholder(raw) -> bool:
        return isinstance(raw, dict) and raw.get("voice") is True and len(raw) == 1

    @staticmethod
    def _is_voice_toggle_placeholder(raw) -> bool:
        return (
            isinstance(raw, dict)
            and raw.get("voice_toggle") is True
            and len(raw) == 1
        )


def compile_mapping_plan(
    config: Config,
    *,
    desktop: DesktopEffects,
    action_builder: ActionBuilder = build_action,
) -> MappingPlan:
    """Validate and compile one Config into one immutable MappingPlan."""

    return _MappingCompiler(config, desktop, action_builder).compile()
