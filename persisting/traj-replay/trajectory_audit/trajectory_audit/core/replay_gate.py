"""Process-wide sandbox slot and create-rate limits for concurrent replays."""

from __future__ import annotations

import threading
import time
from typing import Any


class ReplayGate:
    """Atomically reserve sandbox slots and space OpenSandbox creates.

    Matched control/treatment pairs must acquire every needed slot in one
    wait so two pairs cannot each hold one slot of a two-slot gate.
    """

    def __init__(self, slots: int, *, open_qps: float = 0.0) -> None:
        if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1:
            raise ValueError("replay gate slots must be a positive integer")
        if isinstance(open_qps, bool) or not isinstance(open_qps, (int, float)) or open_qps < 0:
            raise ValueError("replay open_qps must be a non-negative number")
        self._slots = slots
        self._available = slots
        self._held = 0
        self._queued = 0
        self._cond = threading.Condition()
        self._open_qps = float(open_qps)
        self._open_lock = threading.Lock()
        self._next_open_at = 0.0

    @property
    def slots(self) -> int:
        return self._slots

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {
                "replay_slots": self._slots,
                "active_replay_slots": self._held,
                "queued_replay_slots": self._queued,
                "available_replay_slots": self._available,
            }

    def acquire(self, count: int, *, timeout: float | None = None) -> bool:
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ValueError("replay slot acquire count must be a positive integer")
        if count > self._slots:
            raise ValueError(
                f"matched replay needs {count} sandbox slots, but the gate has {self._slots}"
            )
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            self._queued += count
            try:
                while self._available < count:
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    if not self._cond.wait(timeout=remaining):
                        return False
                self._available -= count
                self._held += count
            finally:
                self._queued -= count
            self._cond.notify_all()
        return True

    def release(self, count: int) -> None:
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ValueError("replay slot release count must be a positive integer")
        with self._cond:
            if count > self._held:
                raise RuntimeError("cannot release more replay slots than are held")
            self._available += count
            self._held -= count
            self._cond.notify_all()

    def wait_create(self, *, timeout: float | None = None) -> bool:
        """Reserve one create against the process-wide OpenSandbox QPS budget."""

        if self._open_qps <= 0:
            return True
        interval = 1.0 / self._open_qps
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._open_lock:
            now = time.monotonic()
            start_at = max(now, self._next_open_at)
            if deadline is not None and start_at > deadline:
                return False
            self._next_open_at = start_at + interval
            delay = start_at - now
        if delay > 0:
            if deadline is not None and time.monotonic() + delay > deadline:
                return False
            time.sleep(delay)
        return True


__all__ = ["ReplayGate"]
