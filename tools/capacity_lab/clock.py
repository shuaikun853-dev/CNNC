"""Thread-safe virtual clock for the offline capacity lab.

Why a virtual clock: the real pipeline's cost is dominated by external
boundary latency (model provider, DETAIL, crawler round-trips). Waiting those
latencies for real would make the 1k/6k/10k/12k suite take hours. The lab
therefore advances a single virtual monotonic clock inside the boundary
doubles. The real engine computes its budgets from ``deps.monotonic`` and
records durable timestamps from ``deps.wall_clock``, so pointing both at the
virtual clock makes every budget/deadline rule execute exactly as in
production, but in milliseconds of wall time.

Two advancing styles are provided:

* ``advance(seconds)`` - sequential cost (a serial callback).
* ``advance_by(seconds)`` - thread-safe additive cost used by the model
  provider double. The model stage runs ``concurrency`` worker threads; each
  call contributes ``latency / concurrency`` so the *aggregate* stage cost
  equals ``waves * latency`` without relying on thread scheduling order.

The clock is intentionally deterministic: callers only ever add
non-negative, pre-configured deltas.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta


class VirtualClock:
    """A monotonic virtual clock with an attached virtual wall clock."""

    def __init__(self, start: float = 0.0, wall_base: datetime | None = None) -> None:
        self._started_real = time.monotonic()
        self._t = float(start)
        self._lock = threading.Lock()
        self._wall_base = wall_base or datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC)

    # -- monotonic seam ---------------------------------------------------
    def __call__(self) -> float:
        return self.now()

    def now(self) -> float:
        with self._lock:
            return self._t

    def advance(self, seconds: float) -> float:
        """Advance sequentially; returns the new virtual time."""
        delta = float(seconds)
        if delta < 0:
            raise ValueError("virtual clock cannot move backwards")
        with self._lock:
            self._t += delta
            return self._t

    def advance_to(self, target: float) -> float:
        """Monotone max advance (used for parallel completion simulation)."""
        with self._lock:
            if target > self._t:
                self._t = float(target)
            return self._t

    def sleep(self, seconds: float) -> None:
        """A virtual ``time.sleep`` - consumes virtual time only."""
        self.advance(seconds)

    def elapsed(self) -> float:
        return self.now()

    # -- wall-clock seam --------------------------------------------------
    def wall(self) -> datetime:
        return self._wall_base + timedelta(seconds=self.now())

    def wall_base(self) -> datetime:
        return self._wall_base

    # -- real measurement -------------------------------------------------
    def real_elapsed(self) -> float:
        return time.monotonic() - self._started_real

    @staticmethod
    def real_now() -> float:
        return time.monotonic()
