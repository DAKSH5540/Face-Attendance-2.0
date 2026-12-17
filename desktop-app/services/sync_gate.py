"""Shared coordination gate between synchronization operations and identity transitions."""

import threading
import time
from contextlib import contextmanager
from typing import Iterator, Optional


class IdentityTransitionInProgressError(RuntimeError):
    """Raised when a sync operation is attempted while an identity transition is active."""


class TransitionConflictError(RuntimeError):
    """Raised when an identity transition cannot acquire exclusive access."""


class SyncTransitionGate:
    """Coordinates shared sync sessions with exclusive device identity transitions.

    - Multiple sync operations (embeddings, metadata, attendance) may run concurrently.
    - An identity transition (device enrollment / re-enrollment) blocks new syncs,
      waits up to ``timeout`` seconds for active syncs to finish, and holds
      exclusive transition state without holding SQLite transactions open.
    - Simultaneous identity transitions are rejected immediately.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._active_syncs: int = 0
        self._thread_sync_depth: dict[int, int] = {}
        self._transition_waiting: int = 0
        self._transition_active: bool = False

    @property
    def is_transition_active(self) -> bool:
        with self._cond:
            return self._transition_active or self._transition_waiting > 0

    @property
    def active_sync_count(self) -> int:
        with self._cond:
            return self._active_syncs

    @contextmanager
    def sync_session(self) -> Iterator[None]:
        tid = threading.get_ident()
        with self._cond:
            depth = self._thread_sync_depth.get(tid, 0)
            if depth == 0 and (self._transition_active or self._transition_waiting > 0):
                raise IdentityTransitionInProgressError(
                    "Synchronization cannot start while device identity transition is in progress."
                )
            self._thread_sync_depth[tid] = depth + 1
            self._active_syncs += 1
        try:
            yield
        finally:
            with self._cond:
                new_depth = self._thread_sync_depth.get(tid, 1) - 1
                if new_depth <= 0:
                    self._thread_sync_depth.pop(tid, None)
                else:
                    self._thread_sync_depth[tid] = new_depth
                self._active_syncs -= 1
                if self._active_syncs == 0:
                    self._cond.notify_all()

    @contextmanager
    def transition_session(self, timeout: Optional[float] = 5.0) -> Iterator[None]:
        if timeout is not None and (isinstance(timeout, bool) or timeout < 0):
            raise ValueError("timeout must be a non-negative number or None")

        with self._cond:
            if self._transition_active or self._transition_waiting > 0:
                raise TransitionConflictError(
                    "Another device enrollment or identity transition is already in progress."
                )
            self._transition_waiting += 1
            try:
                deadline = (time.monotonic() + timeout) if timeout is not None else None
                while self._active_syncs > 0:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TransitionConflictError(
                                "Timed out waiting for active synchronization to finish before identity transition."
                            )
                        self._cond.wait(timeout=remaining)
                    else:
                        self._cond.wait()
                self._transition_active = True
            except Exception:
                self._transition_waiting -= 1
                self._cond.notify_all()
                raise
            self._transition_waiting -= 1

        try:
            yield
        finally:
            with self._cond:
                self._transition_active = False
                self._cond.notify_all()
