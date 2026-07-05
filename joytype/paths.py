"""Path resolution that works both in development and when frozen.

When PyInstaller bundles the Windows app (``--onedir``), the exe lives in
``dist/JoyType/JoyType.exe`` and ``config.yaml`` ships alongside it (NOT inside
the bundle), so users can edit it. On macOS, the writable runtime config lives
under ``~/Library/Application Support/JoyType`` so edits do not mutate the
signed ``.app`` bundle. This module finds that config regardless of the current
working directory.

Development mode (``python joytype_gui.py``): the checked-in release defaults
live in ``config.default.yaml`` or the platform-specific variant; the GUI writes
to ignored ``config.local.yaml`` so local edits do not leak into release
packages.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

DEFAULT_NAME = "config.yaml"
RELEASE_DEFAULT_NAME = "config.default.yaml"
MACOS_RELEASE_DEFAULT_NAME = "config.macos.default.yaml"
LOCAL_NAME = "config.local.yaml"
LOG_NAME = "JoyType.log"


def is_frozen() -> bool:
    """True when running inside a PyInstaller bundle."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def exe_dir() -> Path:
    """Directory containing the running exe (frozen) or the repo root (dev).

    Frozen: the folder holding JoyType.exe. config.yaml lives here.
    Dev: the project root (parent of joytype/).
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return project_root()


def project_root() -> Path:
    """Repository root in development mode."""
    return Path(__file__).resolve().parent.parent


def _copy_if_missing(source: Path, target: Path) -> Path:
    if not target.exists() and source.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return target


def _release_default_names(platform_id: str | None = None) -> tuple[str, ...]:
    platform_id = sys.platform if platform_id is None else platform_id
    if platform_id == "darwin":
        return (MACOS_RELEASE_DEFAULT_NAME, RELEASE_DEFAULT_NAME)
    return (RELEASE_DEFAULT_NAME,)


def macos_app_support_dir() -> Path:
    """Writable per-user config location for the macOS app."""
    return Path.home() / "Library" / "Application Support" / "JoyType"


def runtime_log_dir(platform_id: str | None = None) -> Path:
    """Writable per-user log directory for the running app."""
    platform_id = sys.platform if platform_id is None else platform_id
    if platform_id == "darwin":
        return Path.home() / "Library" / "Logs" / "JoyType"
    if platform_id == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = (
            Path(local_appdata)
            if local_appdata
            else Path.home() / "AppData" / "Local"
        )
        return base / "JoyType" / "Logs"
    return Path.home() / ".joytype" / "logs"


def runtime_log_file_path(platform_id: str | None = None) -> Path:
    """Writable runtime diagnostic log file for the running app."""
    return runtime_log_dir(platform_id) / LOG_NAME


def _bundled_file_candidates(name: str) -> tuple[Path, ...]:
    """Possible PyInstaller locations for read-only bundled data files."""
    base = bundle_dir()
    if not is_frozen():
        return (base / name,)
    exe = exe_dir()
    contents = exe.parent if exe.name == "MacOS" else exe
    if sys.platform == "darwin":
        return (
            contents / "Resources" / name,
            base / name,
            exe / name,
            exe / "_internal" / name,
            contents / "Frameworks" / name,
        )
    return (
        base / name,
        exe / name,
        exe / "_internal" / name,
        contents / "Resources" / name,
        contents / "Frameworks" / name,
    )


def _first_existing_bundled_file(names: tuple[str, ...]) -> Path | None:
    for name in names:
        for candidate in _bundled_file_candidates(name):
            if candidate.exists():
                return candidate
    return None


def bundled_resource_path(name: str | Path) -> Path:
    """Resolve a read-only bundled asset across PyInstaller layouts.

    macOS app bundles can expose ``sys._MEIPASS`` as ``Contents/Frameworks``
    while stable app resources copied by ``BUNDLE`` live under
    ``Contents/Resources``.
    Return the first existing candidate so GUI assets and icons follow the same
    robust lookup path as bundled config defaults.
    """
    rel = str(name)
    if not is_frozen():
        return bundle_dir() / rel
    for candidate in _bundled_file_candidates(rel):
        if candidate.exists():
            return candidate
    return bundle_dir() / rel


def ensure_runtime_config_path(root: Path | None = None) -> Path:
    """Return the writable config file used by the running app.

    Windows frozen builds use ``config.yaml`` beside ``JoyType.exe``. macOS
    frozen builds use ``~/Library/Application Support/JoyType/config.yaml`` so
    GUI edits do not invalidate the app bundle's code identity. Development
    uses ignored ``config.local.yaml``, created from the platform-specific
    release default on first run. This keeps the release template separate from
    local GUI edits.
    """
    if is_frozen():
        if sys.platform == "darwin":
            user_config = macos_app_support_dir() / DEFAULT_NAME
            if user_config.exists():
                return user_config
            bundled_default = _first_existing_bundled_file(_release_default_names())
            if bundled_default is not None:
                return _copy_if_missing(bundled_default, user_config)
            bundled_legacy = _first_existing_bundled_file((DEFAULT_NAME,))
            if bundled_legacy is not None:
                return _copy_if_missing(bundled_legacy, user_config)
            return user_config

        beside_exe = exe_dir() / DEFAULT_NAME
        if beside_exe.exists():
            return beside_exe
        bundled_default = _first_existing_bundled_file(_release_default_names())
        if bundled_default is not None:
            return _copy_if_missing(bundled_default, beside_exe)
        bundled_legacy = _first_existing_bundled_file((DEFAULT_NAME,))
        if bundled_legacy is not None:
            return _copy_if_missing(bundled_legacy, beside_exe)
        return beside_exe

    root = Path(root).resolve() if root is not None else project_root()
    local = root / LOCAL_NAME
    if local.exists():
        return local

    for default_name in _release_default_names():
        release_default = root / default_name
        if release_default.exists():
            return _copy_if_missing(release_default, local)

    legacy = root / DEFAULT_NAME
    if legacy.exists():
        return legacy
    return local


def default_config_path(name: str = DEFAULT_NAME) -> Path:
    """Resolve the default config path.

    Lookup order (frozen mode):
      1. Next to the exe (``dist/JoyType/config.yaml``) - the user-facing
         location, easy to find and edit.
      2. Copy bundled platform-specific release default there if the
         user-facing config is missing.
      3. Copy bundled legacy ``config.yaml`` there if present in an old build.

    Dev mode: ignored ``config.local.yaml`` copied from the platform-specific
    release default.
    """
    if name == DEFAULT_NAME:
        return ensure_runtime_config_path()

    if is_frozen():
        if name == DEFAULT_NAME and sys.platform == "darwin":
            return macos_app_support_dir() / name
        for candidate in _bundled_file_candidates(name):
            if candidate.exists():
                return candidate
    return project_root() / name


def bundle_dir() -> Path:
    """The PyInstaller bundle root (_MEIPASS), or the repo root in dev.

    Useful for locating read-only assets that ARE bundled into the exe (icons,
    default templates, etc.). The writable config is deliberately NOT here.
    """
    if is_frozen():
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return project_root()
