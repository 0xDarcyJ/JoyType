"""Ordered, isolated execution and ownership for typed Action Intents.

Mapping emits platform-neutral intents.  ActionRuntime is the single owner of
native key state and the scheduling seam for Desktop Effects: low-latency key,
chord and pointer work runs independently from blocking window work, continuous
pointer values occupy one coalescing slot per owner, and forced cleanup can
retire queued work without waiting behind an ordinary slow effect.
"""

from __future__ import annotations

import heapq
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Literal, TypeAlias

from .desktop import DesktopEffects

log = logging.getLogger(__name__)
_WorkerThread = threading.Thread


@dataclass(frozen=True)
class ActionOwner:
    """One action lifetime owned by a Runtime Source and compiled binding."""

    source_id: str
    binding_id: str
    lifetime: int


@dataclass(frozen=True)
class TapKeyIntent:
    key: str


@dataclass(frozen=True)
class TapChordIntent:
    keys: tuple[str, ...]


@dataclass(frozen=True)
class PressChordIntent:
    keys: tuple[str, ...]


@dataclass(frozen=True)
class ReleaseOwnerIntent:
    """Release every native key currently held by the dispatch owner."""


@dataclass(frozen=True)
class WindowSwitchIntent:
    """Advance the platform window switcher without exposing native codes."""

    forward: bool
    modifier: str
    tab: str = "tab"
    shift: str = "shift"
    commit_ms: int = 800


@dataclass(frozen=True)
class PointerMotionIntent:
    """One relative move/scroll contribution eligible for bounded coalescing."""

    dx: int = 0
    dy: int = 0
    scroll: int = 0


@dataclass(frozen=True)
class PointerClickIntent:
    """One lossless pointer click effect."""

    button: str


ActionIntent: TypeAlias = (
    TapKeyIntent
    | TapChordIntent
    | PressChordIntent
    | ReleaseOwnerIntent
    | WindowSwitchIntent
    | PointerMotionIntent
    | PointerClickIntent
)


@dataclass(frozen=True)
class _CommitWindowSwitch:
    expected_generation: int


_ExecutableIntent: TypeAlias = ActionIntent | _CommitWindowSwitch
_Lane: TypeAlias = Literal["fast", "blocking"]


@dataclass(eq=False)
class _WorkItem:
    owner: ActionOwner | None
    intent: _ExecutableIntent
    lane: _Lane
    priority: int
    sequence: int
    wait_for_result: bool
    done: threading.Event = field(default_factory=threading.Event)
    started: bool = False
    cancelled: bool = False
    error: Exception | None = None


class ActionRuntime:
    """Execute Action Intents with isolated lanes and authoritative cleanup.

    Discrete fast-lane dispatch remains synchronous to preserve existing action
    error and ordering behavior.  Window and continuous pointer dispatch are
    asynchronous: window work uses one blocking lane, while pointer motion uses
    one coalescing pending slot per owner on the fast lane.  Effects from the
    same owner are admitted to a lane one at a time so cross-lane ordering is
    retained without allowing a slow owner to stall unrelated owners.
    """

    _IDLE_WORKER_S = 0.25

    def __init__(self, desktop: DesktopEffects) -> None:
        self._desktop = desktop
        self._state_lock = threading.RLock()
        self._next_lifetime = 0
        self._owner_keys: dict[ActionOwner, tuple[int, ...]] = {}
        self._key_owners: dict[int, set[ActionOwner]] = {}
        self._switch_owners: set[ActionOwner] = set()
        self._switch_timer: threading.Timer | None = None
        self._switch_generation = 0

        self._scheduler = threading.Condition(threading.RLock())
        self._ready_fast: list[tuple[int, int, _WorkItem]] = []
        self._ready_blocking: list[tuple[int, int, _WorkItem]] = []
        self._owner_work: dict[ActionOwner, deque[_WorkItem]] = {}
        self._pointer_pending: dict[ActionOwner, _WorkItem] = {}
        self._retired_owners: set[ActionOwner] = set()
        self._pending_work = 0
        self._work_sequence = 0
        self._fast_worker: threading.Thread | None = None
        self._blocking_worker: threading.Thread | None = None
        self._closed = False
        self._stopping = False

    def new_owner(self, source_id: str, binding_id: str) -> ActionOwner:
        """Create a unique identity for one binding activation lifetime."""

        with self._state_lock:
            self._next_lifetime += 1
            return ActionOwner(source_id, binding_id, self._next_lifetime)

    def dispatch(self, owner: ActionOwner, intent: ActionIntent) -> None:
        """Submit one typed intent while preserving per-owner order.

        Key, chord and discrete click intents return after their fast-lane
        effect completes. Window and continuous pointer intents return after
        bounded admission so slow native work never blocks the input caller.
        """

        if isinstance(intent, PointerMotionIntent):
            if not (intent.dx or intent.dy or intent.scroll):
                return
            item = self._submit_pointer(owner, intent)
        else:
            lane: _Lane = (
                "blocking" if isinstance(intent, WindowSwitchIntent) else "fast"
            )
            priority = 0 if isinstance(intent, ReleaseOwnerIntent) else 1
            wait_for_result = lane == "fast"
            item = self._submit(
                owner,
                intent,
                lane=lane,
                priority=priority,
                wait_for_result=wait_for_result,
            )
        if not item.wait_for_result:
            return
        item.done.wait()
        if item.error is not None:
            raise item.error

    def release_source(self, source_id: str) -> None:
        """Force-release and retire queued work for one Runtime Source."""

        owners, commit_generation = self._retire_matching_owners(
            lambda owner: owner.source_id == source_id
        )
        with self._state_lock:
            for owner in owners:
                self._release_owner_safely(owner)
        if commit_generation is not None:
            self._queue_window_commit(commit_generation)
        self._prune_retired_owners(owners)

    def panic_release(self) -> None:
        """Best-effort release that outranks queued ordinary work."""

        owners, commit_generation = self._retire_matching_owners(lambda _owner: True)
        with self._state_lock:
            for owner in list(self._owner_keys):
                self._release_owner_safely(owner)
        if commit_generation is not None:
            self._queue_window_commit(commit_generation)
        self._prune_retired_owners(owners)

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait for admitted work to finish; timers not yet fired are excluded."""

        deadline = None if timeout is None else time.monotonic() + max(timeout, 0.0)
        with self._scheduler:
            while self._pending_work:
                if deadline is None:
                    self._scheduler.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._scheduler.wait(remaining)
            return True

    def shutdown(self, timeout: float = 1.0) -> bool:
        """Reject new work, release owned state and stop both lane workers."""

        deadline = time.monotonic() + max(timeout, 0.0)
        with self._scheduler:
            first_shutdown = not self._closed
            self._closed = True
        if first_shutdown:
            self.panic_release()
        idle = self.wait_idle(max(deadline - time.monotonic(), 0.0))
        with self._scheduler:
            self._stopping = True
            self._cancel_all_queued_locked()
            self._scheduler.notify_all()
            workers = (self._fast_worker, self._blocking_worker)
        for worker in workers:
            if worker is None or worker is threading.current_thread():
                continue
            worker.join(max(deadline - time.monotonic(), 0.0))
        with self._scheduler:
            stopped = all(
                worker is None or not worker.is_alive()
                for worker in (self._fast_worker, self._blocking_worker)
            )
        return idle and stopped

    def _submit_pointer(
        self, owner: ActionOwner, intent: PointerMotionIntent
    ) -> _WorkItem:
        with self._scheduler:
            self._assert_accepting_locked()
            existing = self._pointer_pending.get(owner)
            if existing is not None and not existing.started and not existing.cancelled:
                current = existing.intent
                assert isinstance(current, PointerMotionIntent)
                existing.intent = PointerMotionIntent(
                    dx=current.dx + intent.dx,
                    dy=current.dy + intent.dy,
                    scroll=current.scroll + intent.scroll,
                )
                return existing
            item = self._new_item_locked(
                owner,
                intent,
                lane="fast",
                priority=2,
                wait_for_result=False,
            )
            self._pointer_pending[owner] = item
            self._admit_owner_item_locked(item)
            return item

    def _submit(
        self,
        owner: ActionOwner,
        intent: _ExecutableIntent,
        *,
        lane: _Lane,
        priority: int,
        wait_for_result: bool,
    ) -> _WorkItem:
        with self._scheduler:
            self._assert_accepting_locked()
            item = self._new_item_locked(
                owner,
                intent,
                lane=lane,
                priority=priority,
                wait_for_result=wait_for_result,
            )
            self._admit_owner_item_locked(item)
            return item

    def _new_item_locked(
        self,
        owner: ActionOwner | None,
        intent: _ExecutableIntent,
        *,
        lane: _Lane,
        priority: int,
        wait_for_result: bool,
    ) -> _WorkItem:
        self._work_sequence += 1
        return _WorkItem(
            owner=owner,
            intent=intent,
            lane=lane,
            priority=priority,
            sequence=self._work_sequence,
            wait_for_result=wait_for_result,
        )

    def _admit_owner_item_locked(self, item: _WorkItem) -> None:
        assert item.owner is not None
        if item.owner in self._retired_owners:
            item.cancelled = True
            item.done.set()
            return
        owner_queue = self._owner_work.setdefault(item.owner, deque())
        owner_queue.append(item)
        self._pending_work += 1
        if len(owner_queue) == 1:
            self._enqueue_ready_locked(item)

    def _enqueue_ready_locked(self, item: _WorkItem) -> None:
        ready = self._ready_fast if item.lane == "fast" else self._ready_blocking
        heapq.heappush(ready, (item.priority, item.sequence, item))
        self._ensure_worker_locked(item.lane)
        self._scheduler.notify_all()

    def _ensure_worker_locked(self, lane: _Lane) -> None:
        current = self._fast_worker if lane == "fast" else self._blocking_worker
        if current is not None and current.is_alive():
            return
        worker = _WorkerThread(
            target=self._worker_loop,
            args=(lane,),
            name=f"action-runtime-{lane}",
            daemon=True,
        )
        if lane == "fast":
            self._fast_worker = worker
        else:
            self._blocking_worker = worker
        worker.start()

    def _worker_loop(self, lane: _Lane) -> None:
        while True:
            with self._scheduler:
                ready = self._ready_fast if lane == "fast" else self._ready_blocking
                if not ready and not self._stopping:
                    self._scheduler.wait(self._IDLE_WORKER_S)
                if not ready:
                    self._clear_worker_locked(lane)
                    self._scheduler.notify_all()
                    return
                _priority, _sequence, item = heapq.heappop(ready)
                if item.cancelled:
                    continue
                item.started = True
                if isinstance(item.intent, PointerMotionIntent) and item.owner is not None:
                    if self._pointer_pending.get(item.owner) is item:
                        self._pointer_pending.pop(item.owner, None)
            try:
                if item.owner is None or not self._owner_is_retired(item.owner):
                    self._execute(item.owner, item.intent)
            except Exception as exc:
                item.error = exc
                if not item.wait_for_result:
                    log.exception(
                        "ActionRuntime %s-lane effect failed: %s",
                        lane,
                        type(item.intent).__name__,
                    )
            finally:
                with self._scheduler:
                    self._finish_item_locked(item)

    def _clear_worker_locked(self, lane: _Lane) -> None:
        current = threading.current_thread()
        if lane == "fast" and self._fast_worker is current:
            self._fast_worker = None
        if lane == "blocking" and self._blocking_worker is current:
            self._blocking_worker = None

    def _finish_item_locked(self, item: _WorkItem) -> None:
        if item.owner is None:
            self._pending_work -= 1
        else:
            owner_queue = self._owner_work.get(item.owner)
            if owner_queue and owner_queue[0] is item:
                owner_queue.popleft()
                if owner_queue:
                    self._enqueue_ready_locked(owner_queue[0])
                else:
                    self._owner_work.pop(item.owner, None)
            self._pending_work -= 1
            self._prune_retired_owner_locked(item.owner)
        item.done.set()
        self._scheduler.notify_all()

    def _execute(
        self,
        owner: ActionOwner | None,
        intent: _ExecutableIntent,
    ) -> None:
        if isinstance(intent, _CommitWindowSwitch):
            self._commit_window_switcher(intent.expected_generation)
            return
        assert owner is not None
        if isinstance(intent, WindowSwitchIntent):
            self._step_window_switcher(owner, intent)
            return
        if isinstance(intent, PointerMotionIntent):
            self._apply_pointer_motion(intent)
            return
        if isinstance(intent, PointerClickIntent):
            self._desktop.click_mouse(intent.button)
            return
        with self._state_lock:
            if isinstance(intent, TapKeyIntent):
                self._desktop.tap_key(self._resolve_key(intent.key))
                return
            if isinstance(intent, TapChordIntent):
                self._desktop.tap_chord(self._resolve_keys(intent.keys))
                return
            if isinstance(intent, PressChordIntent):
                self._press_chord(owner, intent.keys)
                return
            if isinstance(intent, ReleaseOwnerIntent):
                self._release_owner(owner)
                return
        raise TypeError(f"Unsupported ActionIntent: {type(intent).__name__}")

    def _apply_pointer_motion(self, intent: PointerMotionIntent) -> None:
        first_error: Exception | None = None
        if intent.dx or intent.dy:
            try:
                self._desktop.move_mouse_relative(intent.dx, intent.dy)
            except Exception as exc:
                first_error = exc
        if intent.scroll:
            try:
                self._desktop.scroll_wheel(intent.scroll)
            except Exception as exc:
                first_error = first_error or exc
        if first_error is not None:
            raise first_error

    def _resolve_key(self, token: str) -> int:
        return self._desktop.resolve_key(token)

    def _resolve_keys(self, tokens: tuple[str, ...]) -> tuple[int, ...]:
        return tuple(self._resolve_key(token) for token in tokens)

    def _press_chord(self, owner: ActionOwner, tokens: tuple[str, ...]) -> None:
        if owner in self._owner_keys:
            return
        keys = tuple(dict.fromkeys(self._resolve_keys(tokens)))
        if not keys:
            return
        new_keys = tuple(key for key in keys if not self._key_owners.get(key))
        pressed: list[int] = []
        try:
            if len(new_keys) == len(keys):
                # ``press_chord`` may fail after a partial native injection, so
                # pessimistically make every requested key eligible for rollback.
                pressed.extend(keys)
                self._desktop.press_chord(keys)
            else:
                for key in new_keys:
                    self._desktop.press_key(key)
                    pressed.append(key)
        except Exception:
            for key in reversed(pressed):
                try:
                    self._desktop.release_key(key)
                except Exception:
                    log.exception("ActionRuntime rollback release failed for key %s", key)
            raise
        self._owner_keys[owner] = keys
        for key in keys:
            self._key_owners.setdefault(key, set()).add(owner)

    def _release_owner(self, owner: ActionOwner) -> None:
        keys = self._owner_keys.pop(owner, ())
        if not keys:
            return
        final_keys = tuple(
            key for key in keys if self._key_owners.get(key) == {owner}
        )
        first_error: Exception | None = None
        try:
            if len(final_keys) == len(keys):
                try:
                    self._desktop.release_chord(keys)
                except Exception as exc:
                    first_error = exc
            else:
                for key in reversed(final_keys):
                    try:
                        self._desktop.release_key(key)
                    except Exception as exc:
                        first_error = first_error or exc
        finally:
            for key in keys:
                owners = self._key_owners.get(key)
                if owners is None:
                    continue
                owners.discard(owner)
                if not owners:
                    self._key_owners.pop(key, None)
        if first_error is not None:
            raise first_error

    def _release_owner_safely(self, owner: ActionOwner) -> None:
        try:
            self._release_owner(owner)
        except Exception:
            log.exception("ActionRuntime forced release failed for %r", owner)

    def _step_window_switcher(
        self, owner: ActionOwner, intent: WindowSwitchIntent
    ) -> None:
        with self._scheduler:
            with self._state_lock:
                if owner in self._retired_owners:
                    return
                self._switch_owners.add(owner)
        try:
            self._desktop.step_window_switcher(
                forward=intent.forward,
                modifier=intent.modifier,
                tab=intent.tab,
                shift=intent.shift,
            )
        except Exception:
            self._fail_window_switcher(owner)
            raise
        commit_now = False
        with self._scheduler:
            with self._state_lock:
                if owner in self._retired_owners or self._closed:
                    commit_now = True
                    generation = self._switch_generation
                else:
                    self._arm_window_switcher_locked(intent.commit_ms)
                    generation = self._switch_generation
        if commit_now:
            self._commit_window_switcher(generation)

    def _arm_window_switcher_locked(self, commit_ms: int) -> None:
        if self._switch_timer is not None:
            self._switch_timer.cancel()
        self._switch_generation += 1
        generation = self._switch_generation
        timer = threading.Timer(
            max(commit_ms, 0) / 1000.0,
            self._queue_window_commit,
            args=(generation,),
        )
        timer.daemon = True
        self._switch_timer = timer
        timer.start()

    def _queue_window_commit(self, expected_generation: int) -> None:
        with self._scheduler:
            if self._stopping:
                return
            item = self._new_item_locked(
                None,
                _CommitWindowSwitch(expected_generation),
                lane="blocking",
                priority=0,
                wait_for_result=False,
            )
            self._pending_work += 1
            self._enqueue_ready_locked(item)

    def _commit_window_switcher(self, expected_generation: int) -> None:
        with self._state_lock:
            if expected_generation != self._switch_generation:
                return
            timer = self._switch_timer
            self._switch_timer = None
            if timer is not None:
                timer.cancel()
            self._switch_owners.clear()
            self._switch_generation += 1
        self._desktop.commit_window_switcher()

    def _fail_window_switcher(self, owner: ActionOwner) -> None:
        with self._state_lock:
            self._switch_owners.discard(owner)
            generation = self._switch_generation
        try:
            self._commit_window_switcher(generation)
        except Exception:
            log.exception("ActionRuntime window-switch failure cleanup failed")

    def _retire_matching_owners(
        self,
        predicate: Callable[[ActionOwner], bool],
    ) -> tuple[set[ActionOwner], int | None]:
        with self._scheduler:
            with self._state_lock:
                candidates = (
                    set(self._owner_work)
                    | set(self._owner_keys)
                    | set(self._switch_owners)
                )
                owners = {owner for owner in candidates if predicate(owner)}
                self._retired_owners.update(owners)
                should_commit = any(owner in self._switch_owners for owner in owners)
                generation = self._switch_generation if should_commit else None
            for owner in owners:
                self._cancel_owner_queued_locked(owner)
            return owners, generation

    def _cancel_owner_queued_locked(self, owner: ActionOwner) -> None:
        owner_queue = self._owner_work.get(owner)
        if not owner_queue:
            return
        active = owner_queue[0] if owner_queue[0].started else None
        cancelled = list(owner_queue)[1:] if active is not None else list(owner_queue)
        if active is None:
            self._owner_work.pop(owner, None)
        else:
            self._owner_work[owner] = deque((active,))
        for item in cancelled:
            item.cancelled = True
            if isinstance(item.intent, PointerMotionIntent):
                if self._pointer_pending.get(owner) is item:
                    self._pointer_pending.pop(owner, None)
            self._pending_work -= 1
            item.done.set()
        self._scheduler.notify_all()

    def _cancel_all_queued_locked(self) -> None:
        for owner in list(self._owner_work):
            self._cancel_owner_queued_locked(owner)
        for ready in (self._ready_fast, self._ready_blocking):
            for _priority, _sequence, item in ready:
                if item.owner is None and not item.cancelled and not item.started:
                    item.cancelled = True
                    self._pending_work -= 1
                    item.done.set()
        self._scheduler.notify_all()

    def _owner_is_retired(self, owner: ActionOwner) -> bool:
        with self._scheduler:
            return owner in self._retired_owners

    def _prune_retired_owners(self, owners: set[ActionOwner]) -> None:
        with self._scheduler:
            for owner in owners:
                self._prune_retired_owner_locked(owner)

    def _prune_retired_owner_locked(self, owner: ActionOwner) -> None:
        if owner in self._owner_work:
            return
        with self._state_lock:
            if owner in self._owner_keys or owner in self._switch_owners:
                return
        self._retired_owners.discard(owner)

    def _assert_accepting_locked(self) -> None:
        if self._closed or self._stopping:
            raise RuntimeError("ActionRuntime is shut down")
