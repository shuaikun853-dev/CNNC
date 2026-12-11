"""Unified metrics collector for the offline capacity lab.

Two measurement planes are kept strictly apart:

* **virtual plan** - stage wall time, throughput, concurrency and count
  metrics derived from the virtual clock. These are *planning* numbers under
  the configured boundary latencies (they are NOT live provider measurements).
* **real execution** - process CPU time, peak RSS, real wall time, thread
  count, SQLite file/WAL/page statistics and store-operation counts. These
  prove that the harness itself (and the durable state machine) is not the
  hidden bottleneck and provide the CPU/RSS/SQLite evidence the WP10 task
  asks for.

No production resource is touched.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field


def _peak_rss_bytes() -> int | None:
    try:
        import psutil  # type: ignore

        return int(psutil.Process(os.getpid()).memory_info().rss)
    except Exception:
        pass
    try:
        import resource  # type: ignore

        value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        # Linux reports KiB, macOS bytes; Windows reports bytes.
        if os.name != "nt" and value < 10**10:
            value *= 1024
        return value
    except Exception:
        return None


@dataclass
class Metrics:
    """Thread-safe counters/timers for one capacity run or scenario."""

    stage_seconds: dict[str, float] = field(default_factory=dict)
    stage_calls: dict[str, int] = field(default_factory=dict)
    real_stage_seconds: dict[str, float] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    ticks: list[dict] = field(default_factory=list)
    notes: dict[str, object] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _t0_real: float = field(default_factory=time.perf_counter, repr=False)
    _t0_cpu: float = field(default_factory=time.process_time, repr=False)
    _peak_rss: int = field(default=0, repr=False)
    _max_threads: int = field(default=1, repr=False)

    def add_stage(self, stage: str, seconds: float, calls: int = 1) -> None:
        with self._lock:
            self.stage_seconds[stage] = round(self.stage_seconds.get(stage, 0.0) + float(seconds), 6)
            self.stage_calls[stage] = self.stage_calls.get(stage, 0) + int(calls)

    def count(self, name: str, value: int = 1) -> None:
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + int(value)

    def add_real(self, stage: str, seconds: float) -> None:
        with self._lock:
            self.real_stage_seconds[stage] = round(self.real_stage_seconds.get(stage, 0.0) + float(seconds), 6)

    def get(self, name: str) -> int:
        with self._lock:
            return int(self.counters.get(name, 0))

    def set_max(self, name: str, value: int | float) -> None:
        with self._lock:
            current = self.counters.get(name)
            if current is None or value > current:
                self.counters[name] = int(value)

    def record_tick(self, record: dict) -> None:
        with self._lock:
            self.ticks.append(dict(record))

    def sample_process(self) -> None:
        rss = _peak_rss_bytes() or 0
        with self._lock:
            if rss > self._peak_rss:
                self._peak_rss = rss
            threads = threading.active_count()
            if threads > self._max_threads:
                self._max_threads = threads

    def real_seconds(self) -> float:
        return time.perf_counter() - self._t0_real

    def cpu_seconds(self) -> float:
        return time.process_time() - self._t0_cpu

    def peak_rss_bytes(self) -> int:
        self.sample_process()
        with self._lock:
            return int(self._peak_rss)

    def max_threads(self) -> int:
        return int(self._max_threads)

    def virtual_total(self) -> float:
        with self._lock:
            return round(sum(self.stage_seconds.values()), 6)


def sqlite_stats(path: str | os.PathLike[str]) -> dict:
    """Read-only SQLite statistics used as persistence evidence."""
    stats: dict[str, object] = {}
    p = str(path)
    stats["db_bytes"] = os.path.getsize(p) if os.path.exists(p) else 0
    for suffix in ("-wal", "-shm"):
        side = p + suffix
        stats[f"db{suffix}_bytes"] = os.path.getsize(side) if os.path.exists(side) else 0
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            stats["journal_mode"] = con.execute("PRAGMA journal_mode").fetchone()[0]
            stats["busy_timeout_ms"] = con.execute("PRAGMA busy_timeout").fetchone()[0]
            stats["page_count"] = con.execute("PRAGMA page_count").fetchone()[0]
            stats["page_size"] = con.execute("PRAGMA page_size").fetchone()[0]
            stats["freelist_count"] = con.execute("PRAGMA freelist_count").fetchone()[0]
            stats["integrity_check"] = con.execute("PRAGMA quick_check").fetchone()[0]
            for table in (
                "audit_items", "snapshots", "snapshot_members", "stage_work",
                "crawl_work", "remote_jobs", "local_fallback_work", "daily_runs",
            ):
                try:
                    stats[f"rows_{table}"] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                except sqlite3.Error:
                    stats[f"rows_{table}"] = None
        finally:
            con.close()
    except sqlite3.Error as exc:  # pragma: no cover - diagnostic only
        stats["sqlite_error"] = f"{type(exc).__name__}: {exc}"
    return stats
