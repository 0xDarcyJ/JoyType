"""Immutable Profile command and snapshot contract types."""

from __future__ import annotations

import json
from dataclasses import dataclass

from .config import Config


class ConfigurationRevisionConflictError(RuntimeError):
    """The active configuration generation changed before commit."""

    def __init__(self, current_revision: int) -> None:
        super().__init__(
            f"current configuration revision is {current_revision}"
        )
        self.current_revision = current_revision


@dataclass(frozen=True, slots=True)
class SetBinding:
    profile: str
    control: str
    action: dict
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class ClearBinding:
    profile: str
    control: str
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class SetProfileMatch:
    profile: str
    match: dict
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class CreateProfile:
    name: str
    match: dict
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class CreateBaseProfile:
    name: str
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class CreateProfileOverride:
    base: str
    name: str
    match: dict
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class SetProfileDisplayName:
    profile: str
    display_name: str
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class DeleteProfile:
    name: str
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class SetVoiceHotkey:
    mode: str
    keys: tuple[str, ...]
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class SetHaptics:
    click: tuple[str, ...]
    strength: str
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class SetMouseAcceleration:
    value: float
    expected_configuration_revision: int


@dataclass(frozen=True, slots=True)
class ApplyBindingHaptics:
    profile: str
    control: str
    action: dict
    click: tuple[str, ...]
    strength: str
    expected_configuration_revision: int


ProfileMutation = (
    SetBinding
    | ClearBinding
    | SetProfileMatch
    | CreateProfile
    | CreateBaseProfile
    | CreateProfileOverride
    | SetProfileDisplayName
    | DeleteProfile
)
PROFILE_MUTATION_TYPES = (
    SetBinding,
    ClearBinding,
    SetProfileMatch,
    CreateProfile,
    CreateBaseProfile,
    CreateProfileOverride,
    SetProfileDisplayName,
    DeleteProfile,
)

ApplicationMutation = (
    ProfileMutation
    | SetVoiceHotkey
    | SetHaptics
    | SetMouseAcceleration
    | ApplyBindingHaptics
)
APPLICATION_MUTATION_TYPES = (
    *PROFILE_MUTATION_TYPES,
    SetVoiceHotkey,
    SetHaptics,
    SetMouseAcceleration,
    ApplyBindingHaptics,
)


@dataclass(frozen=True, slots=True)
class ProfileMatchSnapshot:
    process: tuple[str, ...]
    process_icase: bool
    title_regex: str


@dataclass(frozen=True, slots=True)
class ProfileBindingSnapshot:
    control: str
    action_json: str


@dataclass(frozen=True, slots=True)
class ProfileDocumentSnapshot:
    name: str
    display_name: str
    base: str | None
    is_default: bool
    match: ProfileMatchSnapshot | None
    bindings: tuple[ProfileBindingSnapshot, ...]


@dataclass(frozen=True, slots=True)
class ProfileWorkspaceSnapshot:
    default: str
    documents: tuple[ProfileDocumentSnapshot, ...]


@dataclass(frozen=True, slots=True)
class VoiceSettingsSnapshot:
    hold: tuple[str, ...]
    toggle: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class HapticsSettingsSnapshot:
    click: tuple[str, ...]
    strength: str


@dataclass(frozen=True, slots=True)
class MouseSettingsSnapshot:
    left_stick: str
    right_stick: str
    speed: int
    scroll_speed: int
    acceleration: float
    click_buttons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ApplicationSettingsSnapshot:
    voice: VoiceSettingsSnapshot
    haptics: HapticsSettingsSnapshot
    mouse: MouseSettingsSnapshot


EMPTY_PROFILE_WORKSPACE_SNAPSHOT = ProfileWorkspaceSnapshot(
    default="default",
    documents=(),
)
EMPTY_APPLICATION_SETTINGS_SNAPSHOT = ApplicationSettingsSnapshot(
    voice=VoiceSettingsSnapshot(hold=(), toggle=()),
    haptics=HapticsSettingsSnapshot(click=(), strength="medium"),
    mouse=MouseSettingsSnapshot(
        left_stick="move",
        right_stick="move",
        speed=1200,
        scroll_speed=8,
        acceleration=1.4,
        click_buttons=(),
    ),
)


def application_settings_snapshot(config: Config) -> ApplicationSettingsSnapshot:
    """Project active global configuration into an immutable public snapshot."""

    return ApplicationSettingsSnapshot(
        voice=VoiceSettingsSnapshot(
            hold=tuple(config.voice.hold_hotkey.tokens),
            toggle=tuple(config.voice.toggle_hotkey.tokens),
        ),
        haptics=HapticsSettingsSnapshot(
            click=tuple(button.value for button in config.haptics.click),
            strength=config.haptics.strength,
        ),
        mouse=MouseSettingsSnapshot(
            left_stick=config.mouse.left_stick,
            right_stick=config.mouse.right_stick,
            speed=config.mouse.speed,
            scroll_speed=config.mouse.scroll_speed,
            acceleration=config.mouse.acceleration,
            click_buttons=tuple(
                button.value for button in config.mouse.click_buttons
            ),
        ),
    )


def profile_workspace_snapshot(
    config: Config,
    *,
    default_name: str,
) -> ProfileWorkspaceSnapshot:
    """Project active Config into an immutable editable-Profile snapshot."""

    documents = []
    for name, profile in config.profiles.items():
        match = None
        if profile.match is not None:
            match = ProfileMatchSnapshot(
                process=tuple(profile.match.process),
                process_icase=profile.match.process_icase,
                title_regex=(
                    profile.match.title_regex.pattern
                    if profile.match.title_regex is not None
                    else ""
                ),
            )
        bindings = tuple(
            ProfileBindingSnapshot(
                control=control.name,
                action_json=json.dumps(
                    action,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
            for control, action in profile.bindings.items()
        )
        documents.append(ProfileDocumentSnapshot(
            name=name,
            display_name=profile.display_name or profile.name,
            base=profile.base,
            is_default=name == default_name,
            match=match,
            bindings=bindings,
        ))
    return ProfileWorkspaceSnapshot(
        default=default_name,
        documents=tuple(documents),
    )
