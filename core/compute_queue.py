"""Bounded FIFO compute queue for CPU/RAM-intensive background jobs.

Designed for single-node hosts (e.g. 1 vCPU / 6 GB RAM) so simultaneous job
submissions serialize safely through a fixed pool instead of spawning
unbounded daemon threads and exhausting memory.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Callable

logger = logging.getLogger(__name__)


class BoundedComputeQueue:
    """Thread-safe FIFO job queue with fixed concurrency and per-user uniqueness."""

    def __init__(self, name: str, max_workers: int = 1, max_queue_size: int = 25) -> None:
        self.name = name
        self.max_workers = max(1, int(max_workers))
        self.max_queue_size = max(1, int(max_queue_size))
        self._cond = threading.Condition()
        self._pending: deque[tuple[str, int, Callable[[], None]]] = deque()
        self._running: dict[str, int] = {}
        self._active_users: set[int] = set()
        self._workers: list[threading.Thread] = []

    def _ensure_workers(self) -> None:
        """Lazy-start daemon workers while holding self._cond."""
        alive = [t for t in self._workers if t.is_alive()]
        self._workers = alive
        while len(self._workers) < self.max_workers:
            idx = len(self._workers) + 1
            t = threading.Thread(
                target=self._worker_loop,
                daemon=True,
                name=f"{self.name}-queue-{idx}",
            )
            t.start()
            self._workers.append(t)

    def _capacity_check_locked(self, user_id: int) -> tuple[bool, str | None, dict]:
        """Inspect capacity and user uniqueness under lock."""
        if user_id and user_id in self._active_users:
            return False, "user_job_active", {
                "running": len(self._running),
                "queued": len(self._pending),
            }
        if len(self._pending) >= self.max_queue_size:
            return False, "queue_full", {
                "running": len(self._running),
                "queued": len(self._pending),
                "max_queue_size": self.max_queue_size,
            }
        return True, None, {
            "running": len(self._running),
            "queued": len(self._pending),
            "max_queue_size": self.max_queue_size,
        }

    def can_accept(self, user_id: int) -> tuple[bool, str | None, dict]:
        """Return (ok, reason, stats) without mutating queue state."""
        with self._cond:
            return self._capacity_check_locked(user_id)

    def submit(
        self,
        job_id: str,
        user_id: int,
        fn: Callable[[], None],
    ) -> tuple[bool, str | None, dict]:
        """Validate capacity + per-user lock and enqueue job in FIFO order."""
        with self._cond:
            ok, reason, info = self._capacity_check_locked(user_id)
            if not ok:
                return False, reason, info
            self._ensure_workers()
            self._pending.append((job_id, user_id, fn))
            if user_id:
                self._active_users.add(user_id)
            pos = len(self._pending)
            queued = len(self._pending)
            running = len(self._running)
            self._cond.notify()
            return True, None, {
                "queue_position": pos,
                "queued": queued,
                "running": running,
            }

    def queue_position(self, job_id: str) -> int:
        """Return 1-based FIFO position while queued, or 0 if running/finished."""
        with self._cond:
            for idx, (queued_id, _, _) in enumerate(self._pending, start=1):
                if queued_id == job_id:
                    return idx
            return 0

    def stats(self) -> dict:
        """Snapshot current queue occupancy and configuration."""
        with self._cond:
            return {
                "name": self.name,
                "running": len(self._running),
                "queued": len(self._pending),
                "max_workers": self.max_workers,
                "max_queue_size": self.max_queue_size,
            }

    def reset_for_tests(self) -> None:
        """Clear queued/running tracking state for isolated unit tests."""
        with self._cond:
            self._pending.clear()
            self._running.clear()
            self._active_users.clear()

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending:
                    self._cond.wait()
                job_id, user_id, fn = self._pending.popleft()
                self._running[job_id] = user_id
            try:
                fn()
            except Exception:
                logger.exception("%s queue worker failed on job %s", self.name, job_id)
            finally:
                with self._cond:
                    self._running.pop(job_id, None)
                    if user_id:
                        still_active = any(u == user_id for _, u, _ in self._pending) or any(
                            u == user_id for u in self._running.values()
                        )
                        if not still_active:
                            self._active_users.discard(user_id)
