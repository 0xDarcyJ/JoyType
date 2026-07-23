"""Comment-preserving writes to ``config.yaml`` for the GUI editor.

The daemon *reads* config with PyYAML (see :mod:`joytype.config`); this module
*writes* it with ruamel.yaml round-trip so the user's hand-written comments and
formatting survive GUI edits. Every mutation is validated by attempting a full
``parse_config`` + ``Binder`` compile on the candidate document BEFORE it
touches disk, so a bad edit can never brick the daemon - the write simply fails
and the caller surfaces the error.

Action dicts are emitted in flow style (``{key: enter}``) to match the compact
style already used throughout config.yaml.
"""
from __future__ import annotations

import errno
import io
import math
import os
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from .binder import Binder
from .config import Config, ConfigError, PROFILE_LAYER_SEPARATOR, parse_config

_yaml = YAML()                 # round-trip mode (preserves comments)
_yaml.preserve_quotes = True
_yaml.width = 4096             # never line-wrap our flow maps / lists


class DocumentConflictError(RuntimeError):
    """The destination no longer matches the writer's expected document."""


@contextmanager
def _configuration_writer_lock(path: Path) -> Iterator[None]:
    """Serialize JoyType-owned writers with a persistent sidecar file.

    The lock is advisory: every JoyType writer uses it, but arbitrary editors
    are not forced to participate. Expected-document checks below still catch
    edits visible before replacement and a post-replace read catches an edit
    that wins immediately after replacement.
    """

    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        if os.name == "nt":
            import msvcrt

            while True:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                        raise
                    time.sleep(0.01)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _load_text(text: str) -> CommentedMap:
    data = _yaml.load(text)
    if data is None:
        raise ValueError("config.yaml is empty")
    if "profiles" not in data or not isinstance(data["profiles"], dict):
        raise ValueError("config.yaml has no 'profiles' mapping")
    return data


def _load(path: Path) -> CommentedMap:
    return _load_text(path.read_text(encoding="utf-8"))


def _flow(value: Any) -> Any:
    """Deep-copy a plain dict/list into ruamel containers rendered in flow
    style, so an action writes as ``{hotkey: [ctrl, enter]}`` not a block."""
    if isinstance(value, dict):
        m = CommentedMap()
        for k, v in value.items():
            m[k] = _flow(v)
        m.fa.set_flow_style()
        return m
    if isinstance(value, (list, tuple)):
        s = CommentedSeq(_flow(v) for v in value)
        s.fa.set_flow_style()
        return s
    return value


def _valid_profile_name(name: str) -> bool:
    return bool(name) and name.replace("_", "").isalnum()


def _split_layer_id(profile: str) -> tuple[str, str | None]:
    if PROFILE_LAYER_SEPARATOR in profile:
        base, override = profile.split(PROFILE_LAYER_SEPARATOR, 1)
        if not base or not override:
            raise ValueError(f"bad profile layer id {profile!r}")
        return base, override
    return profile, None


def _ensure_map(parent: CommentedMap, key: str) -> CommentedMap:
    value = parent.get(key)
    if value is None:
        value = CommentedMap()
        parent[key] = value
    if not isinstance(value, CommentedMap):
        raise ValueError(f"{key} must be a mapping")
    return value


def _ensure_nested_base(profs: CommentedMap, base: str) -> CommentedMap:
    if base not in profs:
        raise KeyError(f"unknown base profile {base!r}")
    body = profs[base]
    if body is None:
        body = CommentedMap()
        profs[base] = body
    if not isinstance(body, CommentedMap):
        raise ValueError(f"profile {base!r} must be a mapping")
    if "bindings" not in body and "overrides" not in body:
        bindings = CommentedMap()
        for key in list(body.keys()):
            if str(key).lower() == "match":
                raise ValueError("base profiles cannot define match")
            bindings[key] = body.pop(key)
        body["bindings"] = bindings
    _ensure_map(body, "bindings")
    _ensure_map(body, "overrides")
    return body


def _binding_map(data: CommentedMap, profile: str) -> CommentedMap:
    profs = data["profiles"]
    base, override = _split_layer_id(profile)
    if override is None:
        if base not in profs:
            raise KeyError(f"unknown profile {profile!r}")
        body = profs[base]
        if body is None:
            body = CommentedMap()
            profs[base] = body
        if not isinstance(body, CommentedMap):
            raise ValueError(f"profile {profile!r} must be a mapping")
        if "bindings" in body or "overrides" in body:
            return _ensure_map(body, "bindings")
        return body

    base_body = _ensure_nested_base(profs, base)
    overrides = _ensure_map(base_body, "overrides")
    if override not in overrides:
        raise KeyError(f"unknown profile {profile!r}")
    override_body = overrides[override]
    if override_body is None:
        override_body = CommentedMap()
        overrides[override] = override_body
    if not isinstance(override_body, CommentedMap):
        raise ValueError(f"profile {profile!r} must be a mapping")
    return _ensure_map(override_body, "bindings")


def _match_map(data: CommentedMap, profile: str) -> CommentedMap:
    profs = data["profiles"]
    base, override = _split_layer_id(profile)
    if override is None:
        if base not in profs:
            raise KeyError(f"unknown profile {profile!r}")
        body = profs[base]
        if not isinstance(body, CommentedMap):
            raise ValueError(f"profile {profile!r} must be a mapping")
        if "bindings" in body or "overrides" in body:
            raise ValueError("base profiles do not have app match rules")
        return body

    base_body = _ensure_nested_base(profs, base)
    overrides = _ensure_map(base_body, "overrides")
    if override not in overrides:
        raise KeyError(f"unknown profile {profile!r}")
    override_body = overrides[override]
    if not isinstance(override_body, CommentedMap):
        raise ValueError(f"profile {profile!r} must be a mapping")
    return override_body


def _dump(data: CommentedMap) -> str:
    buf = io.StringIO()
    _yaml.dump(data, buf)
    return buf.getvalue()


def render_set_binding_document(
    document: str,
    profile: str,
    button: str,
    action: dict,
) -> str:
    """Return one comment-preserving document with a binding edit applied."""

    data = _load_text(document)
    _binding_map(data, profile)[button] = _flow(action)
    return _dump(data)


def render_clear_binding_document(
    document: str,
    profile: str,
    button: str,
) -> str:
    """Return one document with a Profile binding removed."""

    data = _load_text(document)
    bindings = _binding_map(data, profile)
    if button in bindings:
        del bindings[button]
    return _dump(data)


def render_set_match_document(
    document: str,
    profile: str,
    match: dict,
) -> str:
    """Return one document with a Profile match rule replaced."""

    data = _load_text(document)
    _match_map(data, profile)["match"] = _flow(match)
    return _dump(data)


def render_create_profile_document(
    document: str,
    name: str,
    match: dict,
) -> str:
    """Return one document with a legacy top-level app Profile added."""

    data = _load_text(document)
    profs = data["profiles"]
    if name in profs:
        raise ValueError(f"profile {name!r} already exists")
    if not _valid_profile_name(name):
        raise ValueError("profile name must be alphanumeric / underscores")
    body = CommentedMap()
    body["match"] = _flow(match)
    profs[name] = body
    return _dump(data)


def render_create_base_profile_document(document: str, name: str) -> str:
    """Return one document with an empty base Profile added."""

    data = _load_text(document)
    profs = data["profiles"]
    if name in profs:
        raise ValueError(f"profile {name!r} already exists")
    if not _valid_profile_name(name):
        raise ValueError("profile name must be alphanumeric / underscores")
    body = CommentedMap()
    body["bindings"] = CommentedMap()
    body["overrides"] = CommentedMap()
    profs[name] = body
    return _dump(data)


def render_create_override_document(
    document: str,
    base: str,
    name: str,
    match: dict,
) -> str:
    """Return one document with an app override added to a base Profile."""

    data = _load_text(document)
    if not _valid_profile_name(name):
        raise ValueError("override name must be alphanumeric / underscores")
    base_body = _ensure_nested_base(data["profiles"], base)
    overrides = _ensure_map(base_body, "overrides")
    if name in overrides:
        raise ValueError(f"override {name!r} already exists under {base!r}")
    body = CommentedMap()
    body["match"] = _flow(match)
    body["bindings"] = CommentedMap()
    overrides[name] = body
    return _dump(data)


def render_set_profile_display_name_document(
    document: str,
    profile: str,
    display_name: str,
) -> str:
    """Return one document with a Profile's display label replaced."""

    label = str(display_name or "").strip()
    if not label:
        raise ValueError("profile display name is required")
    data = _load_text(document)
    profs = data["profiles"]
    base, override = _split_layer_id(profile)
    if override is None:
        if base not in profs:
            raise KeyError(f"unknown profile {profile!r}")
        body = profs[base]
        if body is None:
            body = CommentedMap()
            profs[base] = body
        if not isinstance(body, CommentedMap):
            raise ValueError(f"profile {profile!r} must be a mapping")
    else:
        base_body = _ensure_nested_base(profs, base)
        overrides = _ensure_map(base_body, "overrides")
        if override not in overrides:
            raise KeyError(f"unknown profile {profile!r}")
        body = overrides[override]
        if body is None:
            body = CommentedMap()
            overrides[override] = body
        if not isinstance(body, CommentedMap):
            raise ValueError(f"profile {profile!r} must be a mapping")
    body["display_name"] = label
    return _dump(data)


def render_delete_profile_document(document: str, name: str) -> str:
    """Return one document with a non-default Profile removed."""

    data = _load_text(document)
    base, override = _split_layer_id(name)
    if override is None:
        if base == "default":
            raise ValueError("cannot delete the default profile")
        if base in data["profiles"]:
            del data["profiles"][base]
    else:
        base_body = _ensure_nested_base(data["profiles"], base)
        overrides = _ensure_map(base_body, "overrides")
        if override in overrides:
            del overrides[override]
    return _dump(data)


def render_set_voice_hotkey_document(
    document: str,
    mode: str,
    keys: list[str] | tuple[str, ...],
) -> str:
    """Return one document with a dictation hotkey replaced."""

    if mode not in {"hold", "toggle"}:
        raise ValueError("voice hotkey mode must be 'hold' or 'toggle'")
    data = _load_text(document)
    voice = data.get("voice")
    if voice is None:
        voice = CommentedMap()
        data["voice"] = voice
    if not isinstance(voice, CommentedMap):
        raise ValueError("voice must be a mapping")
    voice[f"{mode}_hotkey"] = _flow(list(keys))
    return _dump(data)


def render_set_haptics_document(
    document: str,
    click_buttons: list[str] | tuple[str, ...],
    strength: str,
) -> str:
    """Return one document with global haptic settings replaced."""

    data = _load_text(document)
    haptics = data.get("haptics")
    if haptics is None:
        haptics = CommentedMap()
        data["haptics"] = haptics
    if not isinstance(haptics, CommentedMap):
        raise ValueError("haptics must be a mapping")
    haptics["click"] = _flow(list(click_buttons))
    haptics["strength"] = strength
    return _dump(data)


def render_set_mouse_acceleration_document(document: str, value: float) -> str:
    """Return one document with the pointer acceleration value replaced."""

    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("mouse acceleration must be > 0")
    data = _load_text(document)
    mouse = data.get("mouse")
    if mouse is None:
        mouse = CommentedMap()
        data["mouse"] = mouse
    if not isinstance(mouse, CommentedMap):
        raise ValueError("mouse must be a mapping")
    mouse["acceleration"] = value
    return _dump(data)


def parse_document(document: str) -> Config:
    """Validate one rendered configuration document without compiling it."""

    import yaml as _pyyaml

    try:
        data = _pyyaml.safe_load(document)
    except _pyyaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc)
        if mark is not None:
            location = f"line {mark.line + 1}, column {mark.column + 1}"
            raise ConfigError(f"Invalid YAML at {location}: {problem}") from exc
        raise ConfigError(f"Invalid YAML: {problem}") from exc
    return parse_config(data)


def persist_document_atomic(
    path: str | Path,
    document: str,
    *,
    expected_document: str | None = None,
) -> None:
    """Durably replace a document after an authoritative locked CAS check.

    The sidecar lock makes compare-and-replace exclusive among JoyType-owned
    writers. It cannot make an arbitrary third-party editor honor that lock.
    """

    path = Path(path)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, stat.S_IMODE(path.stat().st_mode))
        with _configuration_writer_lock(path):
            if expected_document is not None:
                current = path.read_text(encoding="utf-8")
                if current != expected_document:
                    raise DocumentConflictError(
                        "configuration changed before atomic replacement"
                    )
            os.replace(temporary_path, path)
            if path.read_text(encoding="utf-8") != document:
                raise DocumentConflictError(
                    "configuration changed during atomic replacement"
                )
    finally:
        temporary_path.unlink(missing_ok=True)


def _commit(
    path: Path,
    data: CommentedMap,
    *,
    desktop=None,
    expected_document: str | None = None,
) -> None:
    """Validate the candidate document, then write it atomically."""
    _commit_document(
        path,
        _dump(data),
        desktop=desktop,
        expected_document=expected_document,
    )


def _commit_document(
    path: Path,
    text: str,
    *,
    desktop=None,
    expected_document: str | None = None,
) -> None:
    """Validate and atomically persist one already-rendered document."""

    # Full validation: the same path the daemon will take on reload. parse_config
    # raises on schema errors; Binder() compiles every action (catches bad keys,
    # unsupported action shapes, voice placeholders without a voice block, etc.).
    cfg = parse_document(text)
    Binder(cfg, desktop=desktop)
    persist_document_atomic(
        path,
        text,
        expected_document=expected_document,
    )


def _mutate_document(path: Path, render, *, desktop=None) -> None:
    """Render from one exact document and CAS it through the shared writer lock."""

    original = path.read_text(encoding="utf-8")
    _commit_document(
        path,
        render(original),
        desktop=desktop,
        expected_document=original,
    )


# ---------------------------------------------------------------------------
# Public mutations
# ---------------------------------------------------------------------------

def set_binding(
    path: str | Path,
    profile: str,
    button: str,
    action: dict,
    *,
    desktop=None,
) -> None:
    """Set ``button`` and validate it against the selected desktop adapter."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_set_binding_document(
            document, profile, button, action
        ),
        desktop=desktop,
    )


def clear_binding(path: str | Path, profile: str, button: str) -> None:
    """Remove ``button`` from ``profile`` (reverts to the inherited default)."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_clear_binding_document(
            document, profile, button
        ),
    )


def set_match(path: str | Path, profile: str, match: dict) -> None:
    """Set the foreground-window match rule for a (non-default) profile."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_set_match_document(document, profile, match),
    )


def create_profile(path: str | Path, name: str, match: dict) -> None:
    """Create a new per-app override profile with an empty binding table."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_create_profile_document(document, name, match),
    )


def create_base_profile(path: str | Path, name: str) -> None:
    """Create a new base profile with an empty binding table."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_create_base_profile_document(document, name),
    )


def create_override(path: str | Path, base: str, name: str, match: dict) -> None:
    """Create a per-app override under a base profile."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_create_override_document(
            document, base, name, match
        ),
    )


def set_profile_display_name(path: str | Path, profile: str, display_name: str) -> None:
    """Set the user-visible profile name without changing the stable layer id."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_set_profile_display_name_document(
            document, profile, display_name
        ),
    )


def delete_profile(path: str | Path, name: str) -> None:
    """Delete a profile. The global ``default`` profile cannot be removed."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_delete_profile_document(document, name),
    )


def set_voice_hotkey(path: str | Path, mode: str, keys: list) -> None:
    """Set the dictation-IME hotkey JoyType fires for a voice mode.

    ``mode`` = 'hold' (push-to-talk) or 'toggle'. ``keys`` is a list of key-name
    tokens (e.g. ['lshift','lctrl','f8']). These must match the hotkeys set in
    the user's voice IME, so they need to be editable when the IME changes.
    """
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_set_voice_hotkey_document(document, mode, keys),
    )


def migrate_macos_starter_defaults(path: str | Path) -> tuple[str, ...]:
    """Upgrade exact legacy macOS starter values without touching custom ones.

    This is intentionally value-based and narrow: existing users keep their
    profiles and personally chosen shortcuts, while untouched v0.0.5-era
    defaults gain both stick-clicks and Typeless's current Fn toggle.
    """
    from .desktop import MacDesktopEffects

    path = Path(path)
    original = path.read_text(encoding="utf-8")
    data = _load_text(original)
    changed: list[str] = []

    mouse = data.get("mouse")
    if (
        isinstance(mouse, CommentedMap)
        and str(mouse.get("click_button", "")).upper() == "R3"
    ):
        mouse["click_button"] = _flow(["R3", "L3"])
        changed.append("mouse.click_button")

    voice = data.get("voice")
    if isinstance(voice, CommentedMap):
        hold = tuple(str(key).lower() for key in (voice.get("hold_hotkey") or []))
        if hold == ("lshift", "lctrl", "f8"):
            voice["hold_hotkey"] = _flow(["lshift", "lcmd", "f8"])
            changed.append("voice.hold_hotkey")

        toggle = tuple(str(key).lower() for key in (voice.get("toggle_hotkey") or []))
        if toggle in {
            ("lctrl", "lalt", "f8"),
            ("lshift", "lalt", "f8"),
        }:
            voice["toggle_hotkey"] = _flow(["fn"])
            changed.append("voice.toggle_hotkey")

    if changed:
        # Validate with the target platform even when this contract is tested
        # from a Windows development machine.
        _commit(
            path,
            data,
            desktop=MacDesktopEffects(),
            expected_document=original,
        )
    return tuple(changed)


def set_haptics(path: str | Path, click_buttons: list, strength: str) -> None:
    """Set click-feedback buttons and global haptic strength."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_set_haptics_document(
            document, click_buttons, strength
        ),
    )


def set_mouse_acceleration(path: str | Path, value: float) -> None:
    """Set the stick-to-mouse acceleration curve value."""
    path = Path(path)
    _mutate_document(
        path,
        lambda document: render_set_mouse_acceleration_document(document, value),
    )
