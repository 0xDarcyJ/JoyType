"""Non-blocking foreground-window observation and immutable snapshots."""

from __future__ import annotations

import threading
import sys
import time
from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass(frozen=True, slots=True)
class ForegroundWindow:
    process_name: str
    process_stem: str
    title: str


class ForegroundContextAdapter(Protocol):
    """Perform only the platform query owned by Foreground Context."""

    def get_foreground_window(self) -> ForegroundWindow | None:
        ...


class WindowsForegroundContextAdapter:
    def get_foreground_window(self) -> ForegroundWindow | None:
        from . import windows_util as wu

        window = wu.get_foreground_window()
        if window is None:
            return None
        return ForegroundWindow(
            process_name=window.process_name,
            process_stem=window.process_stem,
            title=window.title,
        )


class MacForegroundContextAdapter:
    def get_foreground_window(self) -> ForegroundWindow | None:
        from . import macos_util as mu

        try:
            window = mu.get_foreground_window()
        except mu.MacOSFrameworkError:
            return None
        if window is None:
            return None
        return ForegroundWindow(
            process_name=window.process_name,
            process_stem=window.process_stem,
            title=window.title,
        )


def create_foreground_context_adapter(
    platform: str | None = None,
) -> ForegroundContextAdapter:
    platform_id = platform or sys.platform
    if platform_id == "win32":
        return WindowsForegroundContextAdapter()
    if platform_id == "darwin":
        return MacForegroundContextAdapter()
    raise RuntimeError(f"Unsupported desktop platform: {platform_id}")


@dataclass(frozen=True, slots=True)
class ForegroundContextSnapshot:
    """One coherent foreground observation published to consumers.

    ``observed_at`` is the monotonic completion time of the observation.  It is
    ``None`` only for the initial, not-yet-observed snapshot.  A stale snapshot
    is unavailable now but retains the last successfully observed window.
    """

    revision: int
    window: ForegroundWindow | None
    observed_at: float | None
    available: bool
    stale: bool
    error: str | None

    @classmethod
    def initial(cls) -> "ForegroundContextSnapshot":
        """Return the no-I/O snapshot used before the first observation."""

        return cls(
            revision=0,
            window=None,
            observed_at=None,
            available=False,
            stale=False,
            error=None,
        )


class ForegroundContextReader(Protocol):
    """Read-only consumer seam for the latest immutable context snapshot."""

    def current(self) -> ForegroundContextSnapshot:
        ...


class ForegroundContextOwner(ForegroundContextReader, Protocol):
    """Process-owned Foreground Context lifecycle used by the daemon."""

    def start(self) -> None:
        ...

    def stop(self, *, timeout: float = 1.0) -> bool:
        ...


class ForegroundContextObserver:
    """Own foreground queries off consumer threads and publish snapshots.

    The injected query may block indefinitely.  ``stop`` therefore invalidates
    the active generation before applying a bounded join.  It returns ``False``
    while any daemon worker remains blocked; a later ``stop`` can report clean
    termination after that query returns.  Restart is allowed in the meantime,
    and generation checks prevent an older result from being published.
    """

    def __init__(
        self,
        query: Callable[[], ForegroundWindow | None],
        *,
        interval: float = 0.12,
        clock: Callable[[], float] = time.monotonic,
        thread_name: str = "joytype-foreground-context",
    ) -> None:
        if not callable(query):
            raise TypeError("query must be callable")
        if interval <= 0:
            raise ValueError("interval must be greater than zero")

        self._query = query
        self._interval = float(interval)
        self._clock = clock
        self._thread_name = thread_name

        self._lock = threading.Lock()
        self._snapshot = ForegroundContextSnapshot.initial()
        self._generation = 0
        self._active_generation: int | None = None
        self._active_stop: threading.Event | None = None
        self._workers: set[threading.Thread] = set()

    def current(self) -> ForegroundContextSnapshot:
        """Return the latest immutable snapshot without performing OS I/O."""

        with self._lock:
            return self._snapshot

    def start(self) -> None:
        """Start observation, or do nothing when already running."""

        with self._lock:
            if self._active_generation is not None:
                return
            self._generation += 1
            generation = self._generation
            stop_event = threading.Event()
            worker = threading.Thread(
                target=self._run,
                args=(generation, stop_event),
                name=self._thread_name,
                daemon=True,
            )
            self._active_generation = generation
            self._active_stop = stop_event
            self._workers.add(worker)
            worker.start()

    def stop(self, *, timeout: float = 1.0) -> bool:
        """Request stop and wait at most ``timeout`` seconds for all workers.

        ``False`` explicitly means at least one OS query is still blocked.  No
        result from such an invalidated worker can update ``current()``.
        """

        if timeout < 0:
            raise ValueError("timeout must not be negative")
        deadline = time.monotonic() + timeout
        with self._lock:
            if self._active_stop is not None:
                self._active_stop.set()
                self._active_stop = None
                self._active_generation = None
                self._generation += 1
            workers = tuple(self._workers)

        current = threading.current_thread()
        for worker in workers:
            if worker is current:
                continue
            remaining = max(0.0, deadline - time.monotonic())
            worker.join(remaining)

        with self._lock:
            self._workers = {worker for worker in self._workers if worker.is_alive()}
            return not self._workers

    def _run(self, generation: int, stop_event: threading.Event) -> None:
        try:
            while not stop_event.is_set():
                try:
                    window = self._query()
                    error = None if window is not None else "foreground window unavailable"
                except Exception as exc:
                    window = None
                    detail = str(exc)
                    error = type(exc).__name__
                    if detail:
                        error = f"{error}: {detail}"

                observed_at = self._clock()
                self._publish(
                    generation,
                    stop_event,
                    window=window,
                    observed_at=observed_at,
                    error=error,
                )
                if stop_event.wait(self._interval):
                    return
        finally:
            worker = threading.current_thread()
            with self._lock:
                self._workers.discard(worker)
                if self._active_generation == generation:
                    self._active_generation = None
                    self._active_stop = None

    def _publish(
        self,
        generation: int,
        stop_event: threading.Event,
        *,
        window: ForegroundWindow | None,
        observed_at: float,
        error: str | None,
    ) -> None:
        with self._lock:
            if stop_event.is_set() or self._active_generation != generation:
                return

            previous = self._snapshot
            if error is None:
                snapshot = ForegroundContextSnapshot(
                    revision=previous.revision + 1,
                    window=window,
                    observed_at=observed_at,
                    available=True,
                    stale=False,
                    error=None,
                )
            else:
                last_known = previous.window
                snapshot = ForegroundContextSnapshot(
                    revision=previous.revision + 1,
                    window=last_known,
                    observed_at=observed_at,
                    available=False,
                    stale=last_known is not None,
                    error=error,
                )
            self._snapshot = snapshot
