"""Probe the platform gamepad path, including the six-control IINE mini.

Run on Windows or macOS while the controller is awake::

    python -m joytype.tools.gamepad_diag --seconds 5
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass

from joytype.sdl_gamepad import (
    PygameSdlBackend,
    SdlGamepadBackend,
    normalize_sdl_snapshot_buttons,
)


@dataclass(frozen=True)
class GamepadProbeResult:
    devices_found: int
    device_id: str = ""
    display_name: str = ""
    samples: int = 0
    changed_samples: int = 0
    controls_seen: tuple[str, ...] = ()
    error: str = ""


def probe_gamepad(
    seconds: float,
    *,
    backend: SdlGamepadBackend | None = None,
    device_id: str | None = None,
    platform_id: str | None = None,
    macos_adapter=None,
) -> GamepadProbeResult:
    """Open one catalog gamepad and summarize normalized platform samples."""
    platform_id = platform_id or sys.platform
    if backend is None and platform_id == "darwin":
        return _probe_macos_iine(
            seconds,
            device_id=device_id,
            adapter=macos_adapter,
        )

    try:
        backend = backend or PygameSdlBackend()
        devices = backend.discover()
    except Exception as exc:  # noqa: BLE001 - diagnostic result
        return GamepadProbeResult(devices_found=0, error=str(exc))
    if not devices:
        return GamepadProbeResult(devices_found=0)
    descriptor = next(
        (device for device in devices if device.id == device_id),
        devices[0] if device_id is None else None,
    )
    if descriptor is None:
        return GamepadProbeResult(
            devices_found=len(devices),
            device_id=str(device_id or ""),
            error="Selected gamepad is not available",
        )

    handle = None
    samples = 0
    changed_samples = 0
    controls_seen: set[str] = set()
    previous = None
    try:
        handle = backend.open(descriptor.id)
        deadline = time.perf_counter() + max(float(seconds), 0.01)
        while time.perf_counter() < deadline:
            snapshot = handle.read_snapshot(timeout_ms=8)
            samples += 1
            controls_seen.update(
                button.value
                for button in normalize_sdl_snapshot_buttons(
                    snapshot,
                    descriptor.profile,
                )
            )
            if previous is not None and snapshot != previous:
                changed_samples += 1
            previous = snapshot
        return GamepadProbeResult(
            devices_found=len(devices),
            device_id=descriptor.id,
            display_name=descriptor.display_name,
            samples=samples,
            changed_samples=changed_samples,
            controls_seen=tuple(sorted(controls_seen)),
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic result
        return GamepadProbeResult(
            devices_found=len(devices),
            device_id=descriptor.id,
            display_name=descriptor.display_name,
            samples=samples,
            changed_samples=changed_samples,
            controls_seen=tuple(sorted(controls_seen)),
            error=str(exc),
        )
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


def _probe_macos_iine(
    seconds: float,
    *,
    device_id: str | None = None,
    adapter=None,
) -> GamepadProbeResult:
    from joytype.device import InputReadSettings
    from joytype.macos_controllers import (
        MacControllerInputAdapter,
        MainThreadMacControllerBackend,
    )
    from joytype.macos_iine import IINE_DEVICE_ID

    owned_backend = None
    run_loop = None
    if adapter is None:
        from Foundation import NSDate, NSRunLoop  # type: ignore[import-not-found]

        owned_backend = MainThreadMacControllerBackend()
        adapter = MacControllerInputAdapter(owned_backend)
        run_loop = (NSRunLoop.currentRunLoop(), NSDate)
        run_loop[0].runUntilDate_(run_loop[1].dateWithTimeIntervalSinceNow_(0.2))
    try:
        devices = adapter.discover()
    except Exception as exc:  # noqa: BLE001 - diagnostic result
        if owned_backend is not None:
            owned_backend.close()
        return GamepadProbeResult(devices_found=0, error=str(exc))
    if not devices:
        if owned_backend is not None:
            owned_backend.close()
        return GamepadProbeResult(devices_found=0)
    descriptor = next(
        (device for device in devices if device.id == device_id),
        next(
            (device for device in devices if device.id == IINE_DEVICE_ID),
            devices[0],
        ) if device_id is None else None,
    )
    if descriptor is None:
        if owned_backend is not None:
            owned_backend.close()
        return GamepadProbeResult(
            devices_found=len(devices),
            device_id=str(device_id or ""),
            error="Selected gamepad is not available",
        )

    session = None
    samples = 0
    changed_samples = 0
    controls_seen: set[str] = set()
    previous = None
    try:
        session = adapter.open(descriptor.id)
        deadline = time.perf_counter() + max(float(seconds), 0.01)
        for state in session.read_states(InputReadSettings()):
            samples += 1
            controls_seen.update(button.value for button in state.buttons)
            if previous is not None and state != previous:
                changed_samples += 1
            previous = state
            if run_loop is not None:
                run_loop[0].runUntilDate_(
                    run_loop[1].dateWithTimeIntervalSinceNow_(0.001)
                )
            if time.perf_counter() >= deadline:
                break
        return GamepadProbeResult(
            devices_found=len(devices),
            device_id=descriptor.id,
            display_name=descriptor.display_name,
            samples=samples,
            changed_samples=changed_samples,
            controls_seen=tuple(sorted(controls_seen)),
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic result
        return GamepadProbeResult(
            devices_found=len(devices),
            device_id=descriptor.id,
            display_name=descriptor.display_name,
            samples=samples,
            changed_samples=changed_samples,
            controls_seen=tuple(sorted(controls_seen)),
            error=str(exc),
        )
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        if owned_backend is not None:
            try:
                owned_backend.close()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--device", default=None, help="Exact catalog device id")
    args = parser.parse_args(argv)

    result = probe_gamepad(args.seconds, device_id=args.device)
    print("JoyType cross-platform gamepad diagnostic")
    print(f"devices_found={result.devices_found}")
    print(f"device_id={result.device_id or '-'}")
    print(f"display_name={result.display_name or '-'}")
    print(f"samples={result.samples}")
    print(f"changed_samples={result.changed_samples}")
    print(f"controls_seen={','.join(result.controls_seen) or '-'}")
    print(f"error={result.error or '-'}")
    if result.error:
        return 2
    if result.samples == 0:
        print(
            "Next: switch the IINE mini to Wireless Controller Mode, "
            "pair or wake it, then rerun the probe."
        )
        return 1
    print("diagnosis=streaming")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
