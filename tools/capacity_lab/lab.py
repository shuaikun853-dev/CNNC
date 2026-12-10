"""Capacity runner: drive the REAL tick engine for 1k/6k/10k/12k rows offline.

Design
------
One capacity measurement = one simulated production day:

* the real ``run_incremental_tick`` executes against a real
  ``DailyAuditStore`` (real SQLite, real budgets, real durable state machine);
* the six external boundaries are the scripted doubles from ``doubles.py``
  with virtual latencies from ``LatencyProfile``;
* a virtual scheduler reproduces the documented production cadence:
  ``-BudgetSeconds 720 -CloseoutBudgetSeconds 1680`` with 3-minute tick
  triggers and ``IgnoreNew`` overlap, i.e. a tick pass starts on the next
  3-minute grid slot after the previous process ends; the 19:00 closeout runs
  rolling passes inside its 1,680 s wall budget with the 120 s materialize
  reserve. The first closeout pass freezes the authoritative snapshot
  (``finalize=True`` after the 10:00 cutoff), exactly like production.
* the 40-minute envelope is measured as production defines it: one tick
  process (720 s budget) plus one closeout process (1,680 s budget), with the
  3-minute scheduler grid and remote round-trip wall clock included. Rows
  published at the end of that envelope is the "40-min capacity" number.
* after the envelope the simulated day continues (3-minute ticks) until the
  durable work completes or the day wall cap is reached; time-to-complete,
  cycles and the durable completion view are recorded.

Real SQLite file/CPU/RSS measurements are collected alongside; the lab
accelerates SQLite connections (pooled connection, synchronous=OFF) purely to
keep the suite under the runtime budget - the store transaction count is
reported so the production durability cost can be projected.

No network / production runtime / production DB. Temporary SQLite files live
under ``%TEMP%\\capacity_lab\\...`` and are removed after metrics are read.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.same_product_match_policy import MAX_CONCURRENCY as HARD_MODEL_MAX_CONCURRENCY
from app.workflows.incremental_price_audit import (
    TickConfig,
    _config_for_policy,
    run_incremental_tick,
)

from .clock import VirtualClock
from .doubles import BoundaryHarness, FaultPlan, LatencyProfile, build_binary_policy
from .metrics import Metrics, sqlite_stats
from .shape import Shape, generate

BUSINESS_DATE = "2026-12-04"
TICK_INTERVAL_SECONDS = 180.0
TICK_BUDGET_SECONDS = 720.0
CLOSEOUT_BUDGET_SECONDS = 1680.0
CLOSEOUT_RESERVE_SECONDS = 120.0
ENVELOPE_SECONDS = TICK_BUDGET_SECONDS + CLOSEOUT_BUDGET_SECONDS  # 2400 s
DEFAULT_DAY_CAP_SECONDS = 9.0 * 3600.0  # production day ran 09:00 -> 18:07
TERMINAL_REMOTE_STATES = {"COMPLETED", "MANUAL_REQUIRED", "SUPERSEDED"}


class _PooledConnection:
    """sqlite3.Connection proxy that returns the real connection to a pool.

    The production store opens one SQLite connection per operation
    (``DailyAuditStore._connect``). On this host that costs ~8 ms/op, which
    would make a 12k-row multi-pass run take tens of minutes and add no
    information about the *boundary* capacity being measured. The lab
    therefore reuses connections through a small per-thread pool and switches
    the journal to ``synchronous=OFF`` (lab acceleration; production default is
    FULL). The store transaction count is reported so the production SQLite
    overhead can be projected separately.
    """

    __slots__ = ("_real", "_pool")

    def __init__(self, real, pool):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_pool", pool)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_real"), name)

    def close(self):
        pool = object.__getattribute__(self, "_pool")
        real = object.__getattribute__(self, "_real")
        if pool is not None and len(pool) < 6:
            pool.append(real)
        else:
            try:
                real.close()
            except sqlite3.Error:
                pass


class CountingStore(DailyAuditStore):
    """DailyAuditStore with lab-only instrumentation (no behaviour change)."""

    def __init__(self, *args, metrics: Metrics | None = None, **kwargs):
        object.__setattr__(self, "_lab_metrics", metrics)
        object.__setattr__(self, "_lab_pools", {})
        object.__setattr__(self, "_lab_pool_lock", threading.Lock())
        object.__setattr__(self, "_lab_exclusive", False)
        object.__setattr__(self, "_lab_stage_cache", {})
        object.__setattr__(self, "_lab_work_cache", {})
        super().__init__(*args, **kwargs)
        # EXCLUSIVE locking is only safe after construction: the store's schema
        # migration opens a second raw connection and would see "database is
        # locked" if the pooled connection held the exclusive lock already.
        object.__setattr__(self, "_lab_exclusive", True)

    # -- lab acceleration: memoise immutable SUCCESS stage rows ----------
    # Once a stage row is SUCCESS it never changes again in the capacity run
    # (only invalidate_stage_work may reset it). The tick engine re-reads every
    # item's stage row on every pass; memoising the immutable SUCCESS rows
    # removes the dominant repeated SQLite transactions without changing any
    # observable transition.
    def ensure_stage_work(self, token, audit_item_id, stage, fingerprint):  # type: ignore[override]
        cache = object.__getattribute__(self, "_lab_stage_cache")
        metrics = object.__getattribute__(self, "_lab_metrics")
        key = (int(audit_item_id), str(stage))
        cached = cache.get(key)
        if cached is not None and cached.get("fingerprint") == fingerprint:
            if metrics is not None:
                metrics.count("stage_cache_hits")
            return dict(cached)
        if metrics is not None:
            metrics.count("stage_cache_misses")
        row = super().ensure_stage_work(token, audit_item_id, stage, fingerprint)
        if str(row.get("state")) == "SUCCESS":
            cache[key] = dict(row)
            object.__getattribute__(self, "_lab_work_cache")[int(row["id"])] = dict(row)
            return dict(row)
        return row

    def reuse_successful_stage_work(self, token, work_id):  # type: ignore[override]
        cache = object.__getattribute__(self, "_lab_work_cache")
        cached = cache.get(int(work_id))
        if cached is not None:
            return dict(cached)
        row = super().reuse_successful_stage_work(token, work_id)
        if row is not None and str(row.get("state")) == "SUCCESS":
            cache[int(row["id"])] = dict(row)
            object.__getattribute__(self, "_lab_stage_cache")[
                (int(row["audit_item_id"]), str(row["stage"]))
            ] = dict(row)
        return row

    def invalidate_stage_work(self, token, work_id, *, reason=""):  # type: ignore[override]
        object.__getattribute__(self, "_lab_stage_cache").clear()
        object.__getattribute__(self, "_lab_work_cache").pop(int(work_id), None)
        return super().invalidate_stage_work(token, work_id, reason=reason)

    # -- lab acceleration: memoise the *batch* ensure/reuse variants -----
    # The model phase re-reads every row's MODEL stage row on every tick through
    # ``ensure_stage_work_batch``/``reuse_successful_stage_work_batch``.  An
    # all-day incremental run has ~50+ tick passes, so without the same
    # immutable-SUCCESS memoisation the single-row override already provides,
    # the repeated point queries dominate the lab wall clock.  Correctness is
    # unchanged: a cached row is returned only when the immutable SUCCESS state
    # and the fingerprint match; everything else (including fingerprint resets)
    # goes through the real batched transaction, and
    # ``invalidate_stage_work`` clears both caches.
    def ensure_stage_work_batch(self, token, entries):  # type: ignore[override]
        cache = object.__getattribute__(self, "_lab_stage_cache")
        work_cache = object.__getattribute__(self, "_lab_work_cache")
        metrics = object.__getattribute__(self, "_lab_metrics")
        results: dict[int, dict] = {}
        pending: list[tuple[int, str, str]] = []
        for audit_item_id, stage, fingerprint in entries:
            key = (int(audit_item_id), str(stage))
            cached = cache.get(key)
            if cached is not None and cached.get("fingerprint") == fingerprint:
                results[int(audit_item_id)] = dict(cached)
                if metrics is not None:
                    metrics.count("stage_cache_hits")
            else:
                pending.append((audit_item_id, stage, fingerprint))
                if metrics is not None:
                    metrics.count("stage_cache_misses")
        if pending:
            fresh = super().ensure_stage_work_batch(token, pending)
            for item_id, row in fresh.items():
                results[int(item_id)] = row
                if str(row.get("state")) == "SUCCESS":
                    cache[(int(item_id), str(row.get("stage")))] = dict(row)
                    work_cache[int(row["id"])] = dict(row)
        return results

    def reuse_successful_stage_work_batch(self, token, work_ids):  # type: ignore[override]
        cache = object.__getattribute__(self, "_lab_stage_cache")
        work_cache = object.__getattribute__(self, "_lab_work_cache")
        results: dict[int, dict | None] = {}
        pending: list[int] = []
        for work_id in work_ids:
            cached = work_cache.get(int(work_id))
            if cached is not None and str(cached.get("state")) == "SUCCESS":
                results[int(work_id)] = dict(cached)
            else:
                pending.append(work_id)
        if pending:
            fresh = super().reuse_successful_stage_work_batch(token, pending)
            for work_id, row in fresh.items():
                results[int(work_id)] = row
                if row is not None and str(row.get("state")) == "SUCCESS":
                    work_cache[int(row["id"])] = dict(row)
                    cache[(int(row["audit_item_id"]), str(row["stage"]))] = dict(row)
        return results

    def _connect(self):  # type: ignore[override]
        metrics = object.__getattribute__(self, "_lab_metrics")
        pools = object.__getattribute__(self, "_lab_pools")
        exclusive = object.__getattribute__(self, "_lab_exclusive")
        key = threading.get_ident()
        with object.__getattribute__(self, "_lab_pool_lock"):
            pool = pools.setdefault(key, [])
            if pool:
                real = pool.pop()
                if exclusive:
                    try:
                        real.execute("PRAGMA locking_mode = EXCLUSIVE")
                    except sqlite3.DatabaseError:
                        pass
                return _PooledConnection(real, pool)
        connection = super()._connect()
        # lab-only acceleration: keep the durable state-machine semantics but
        # drop two orders of magnitude of journal/lock overhead so the whole
        # 1k/6k/10k/12k suite fits the runtime budget. Production keeps
        # journal_mode=WAL + synchronous=FULL; the store operation count is
        # reported so the production cost can be projected.
        try:
            connection.execute("PRAGMA journal_mode = OFF")
            connection.execute("PRAGMA synchronous = OFF")
            if exclusive:
                connection.execute("PRAGMA locking_mode = EXCLUSIVE")
        except sqlite3.DatabaseError:
            pass
        if metrics is not None:
            metrics.count("sqlite_connections")
        return _PooledConnection(connection, pool)

    def close_pools(self) -> None:
        pools = object.__getattribute__(self, "_lab_pools")
        with object.__getattribute__(self, "_lab_pool_lock"):
            for pool in pools.values():
                while pool:
                    try:
                        pool.pop().close()
                    except sqlite3.Error:
                        pass

    def __getattribute__(self, name: str):
        attr = object.__getattribute__(self, name)
        if name.startswith("_") or not callable(attr):
            return attr
        metrics = object.__getattribute__(self, "_lab_metrics")
        if metrics is None:
            return attr

        def tracked(*args, **kwargs):
            started = time.perf_counter()
            try:
                return attr(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                text = str(exc).lower()
                if "lock" in text or "busy" in text:
                    metrics.count("sqlite_lock_errors")
                raise
            finally:
                metrics.count("store_ops")
                metrics.count(f"op_{name}")
                metrics.add_real("store", time.perf_counter() - started)

        return tracked


def _noop_method(self, *args, **kwargs):  # pragma: no cover - lab shim
    return None


def _install_lab_model_gate_shims():
    """Disable the WP2 model-gate audit/claim file I/O for capacity runs only.

    The gate's per-batch audit JSONL append and per-batch claim file create/
    delete are local observability/coordination writes, not one of the six
    external boundaries. With batch_size=1 the production code performs one
    audit append + claim/release file cycle per model call; on this host that
    dominates the lab wall clock and would make the 12k suite exceed the
    runtime budget. The tick's model-path control flow is unchanged: these
    methods are best-effort (audit) or single-process coordination (claims).
    Restored immediately after the run so the fault suites keep the real gate.
    """
    try:
        from app.services import model_execution_gate as gate_module
    except Exception:  # pragma: no cover - product shape drift
        return lambda: None
    gate_cls = getattr(gate_module, "ModelExecutionGate", None)
    if gate_cls is None:  # pragma: no cover
        return lambda: None
    originals: dict[str, object] = {}
    for name in ("write_batch_audit", "_append_audit", "claim_batch", "release_batch"):
        if hasattr(gate_cls, name):
            originals[name] = getattr(gate_cls, name)
            setattr(gate_cls, name, _noop_method)

    def undo() -> None:
        for name, original in originals.items():
            setattr(gate_cls, name, original)

    return undo


@dataclass
class CapacityRun:
    rows: int
    out_dir: Path
    keep_temp: bool = False
    binary: bool = True
    day_cap_seconds: float = DEFAULT_DAY_CAP_SECONDS
    envelope_seconds: float = ENVELOPE_SECONDS
    profile: LatencyProfile | None = None

    def execute(self) -> dict[str, Any]:
        undo = _install_lab_model_gate_shims()
        try:
            return self._execute()
        finally:
            undo()

    def _execute(self) -> dict[str, Any]:
        profile = self.profile or LatencyProfile()
        clock = VirtualClock(wall_base=datetime.now(timezone.utc))
        metrics = Metrics()
        shape: Shape = generate(self.rows)
        temp_root = _temp_root() / f"{shape.stats['rows']}rows"
        if temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)
        temp_root.mkdir(parents=True, exist_ok=True)
        db_path = temp_root / "state.sqlite3"
        lock_path = temp_root / "incremental_price_audit.lock"

        policy = (
            build_binary_policy(
                max_concurrency=min(
                    int(profile.model_concurrency), HARD_MODEL_MAX_CONCURRENCY
                )
            )
            if self.binary
            else None
        )
        if policy is None and self.binary:
            self.binary = False  # product shape drifted; legacy fallback is recorded
        harness = BoundaryHarness(
            shape, clock, metrics,
            profile=profile,
            faults=FaultPlan(),
            model_concurrency=profile.model_concurrency,
        )
        deps = harness.dependencies()
        config = _tick_config(clock, policy, profile)
        # Read the *effective* engine configuration through the same resolver the
        # production tick uses, instead of re-deriving the minimum here.  This is
        # the value the engine will actually run with (policy bound + worker cap).
        effective_config = _config_for_policy(config, policy) if policy is not None else config
        store = CountingStore(db_path, metrics=metrics)

        result: dict[str, Any] = {
            "kind": "capacity",
            "rows": self.rows,
            "business_date": BUSINESS_DATE,
            "binary_policy": self.binary,
            "latency_profile": profile.__dict__,
            "capacity_model": {
                "throughput_concurrency": int(profile.model_concurrency),
                "policy_max_concurrency": (
                    int(policy.max_concurrency) if policy is not None else None
                ),
                "engine_worker_limit": (
                    int(effective_config.model_worker_limit)
                    if effective_config.model_worker_limit is not None
                    else None
                ),
                "effective_engine_workers": int(effective_config.model_max_concurrency),
                "timing_mode": profile.model_timing_mode,
                "configuration_class": (
                    "unverified_sensitivity"
                    if profile.unverified_sensitivity
                    else "candidate"
                ),
                "hard_ceiling": int(HARD_MODEL_MAX_CONCURRENCY),
                "formula": "N calls * model_seconds / throughput_concurrency",
                "is_real_parallel_measurement": False,
            },
            "shape": shape.stats,
            "envelope_seconds": self.envelope_seconds,
            "day_cap_seconds": self.day_cap_seconds,
            "passes": [],
            "complete": False,
            "error": None,
        }
        day_start = clock.now()
        day_cap_deadline = day_start + float(self.day_cap_seconds)
        envelope_deadline = day_start + float(self.envelope_seconds)
        try:
            # ---- 40-minute envelope -----------------------------------
            status = _run_tick_phase(store, lock_path, config, deps, metrics, clock, day_start,
                                     min(day_start + TICK_BUDGET_SECONDS, envelope_deadline),
                                     result["passes"], day_cap_deadline)
            result["rows_published_in_first_40min"] = status["published_rows"] if status else 0
            # closeout process inside the documented envelope
            closeout_end = min(envelope_deadline, day_cap_deadline)
            status = _run_closeout_phase(store, lock_path, config, deps, metrics, clock,
                                         clock.now(), closeout_end, result["passes"],
                                         harness.next_remote_ready_seconds) or _status(store)
            result["rows_published_in_first_40min"] = status["published_rows"]
            result["status_at_40min"] = status
            result["virtual_at_40min"] = round(clock.now() - day_start, 3)
            result["envelope_frozen_snapshot_id"] = status["frozen_snapshot_id"]
            result["complete_in_first_40min"] = bool(status["complete"])

            # ---- rest of the simulated production day ------------------
            while not status["complete"] and clock.now() < day_cap_deadline:
                phase_end = min(clock.now() + TICK_BUDGET_SECONDS, day_cap_deadline)
                status = _run_tick_phase(store, lock_path, config, deps, metrics, clock,
                                         clock.now(), phase_end, result["passes"], day_cap_deadline) or _status(store)
            result["status_at_day_cap"] = status
            result["complete"] = bool(status["complete"])
            result["time_to_complete_seconds"] = (
                round(clock.now() - day_start, 3) if result["complete"] else None
            )
        except Exception as exc:  # noqa: BLE001 - capacity evidence, not a test
            result["error"] = f"{type(exc).__name__}: {exc}"
            try:
                result["status_at_day_cap"] = _status(store)
            except Exception:  # pragma: no cover
                result["status_at_day_cap"] = None

        # ---- final freeze / artifact equivalence -----------------------
        try:
            freeze = _run_one(store, lock_path, replace(config, runtime_budget_seconds=CLOSEOUT_BUDGET_SECONDS),
                              deps, metrics, clock, True, "final-freeze", day_start)
            result["final_freeze_tick"] = freeze
        except Exception as exc:  # noqa: BLE001
            result["final_freeze_error"] = f"{type(exc).__name__}: {exc}"
        result["artifact"] = _artifact_equivalence(store, shape)
        result["status_final"] = _status(store)
        try:
            store.close_pools()
        except Exception:  # pragma: no cover - diagnostic only
            pass
        result["sqlite"] = sqlite_stats(db_path)
        result["real_seconds"] = round(metrics.real_seconds(), 3)
        result["cpu_seconds"] = round(metrics.cpu_seconds(), 3)
        result["peak_rss_bytes"] = metrics.peak_rss_bytes()
        result["max_threads"] = metrics.max_threads()
        result["virtual_seconds"] = round(metrics.virtual_total(), 3)
        result["virtual_by_stage"] = dict(sorted(metrics.stage_seconds.items()))
        result["boundary_calls"] = dict(sorted(metrics.stage_calls.items()))
        result["counters"] = dict(sorted(metrics.counters.items()))
        result["real_by_stage"] = dict(sorted(metrics.real_stage_seconds.items()))
        result["harness_state"] = {
            "discoveries": len(harness.discoveries),
            "detail_requests": len(harness.detail_rows),
            "model_calls": harness.model_calls,
            "plan_calls": harness.plan_calls,
            "submit_posts": len(harness.submitted_task_names),
            "duplicate_task_attempts": harness.duplicate_task_attempts,
            "harvest_calls": harness.harvest_calls,
            "harvest_jobs": harness.harvest_jobs,
            "remote_completed_jobs": len(harness.completed_jobs),
        }
        total_rows = result["status_final"]["items"] if result.get("status_final") else self.rows
        result["rows"] = self.rows
        result["virtual_hours"] = round(result["virtual_seconds"] / 3600.0, 3)
        result["rows_per_virtual_hour"] = (
            round(total_rows / result["virtual_hours"], 1) if result["virtual_hours"] else None
        )
        result["rows_per_real_second"] = (
            round(self.rows / result["real_seconds"], 1) if result["real_seconds"] else None
        )
        if not self.keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)
            result["sqlite"]["temporary_db_removed"] = True
        else:
            result["temp_root"] = str(temp_root)
        return result


# ----------------------------------------------------------------------
# simulated scheduler
# ----------------------------------------------------------------------
def _next_tick_slot(clock: VirtualClock, day_start: float) -> float:
    elapsed = clock.now() - day_start
    slot = (int(elapsed // TICK_INTERVAL_SECONDS) + 1) * TICK_INTERVAL_SECONDS
    return day_start + slot


def _run_tick_phase(store, lock_path, config, deps, metrics, clock,
                    phase_start, phase_end, passes, day_cap_deadline):
    """Tick process cadence: one pass per 3-minute grid slot (IgnoreNew)."""
    if clock.now() < phase_start:
        clock.advance_to(phase_start)
    status = None
    consecutive_failures = 0
    consecutive_no_progress = 0
    while clock.now() < phase_end:
        tick_start = clock.now()
        tick = _run_one(store, lock_path, replace(config, runtime_budget_seconds=TICK_BUDGET_SECONDS),
                        deps, metrics, clock, False, "tick", _next_tick_slot(clock, phase_start))
        tick["wall_start"] = round(tick_start, 3)
        tick["budget_seconds"] = TICK_BUDGET_SECONDS
        passes.append(tick)
        if tick.get("outcome") == "FAILED":
            consecutive_failures += 1
            if consecutive_failures >= 2:
                raise RuntimeError(
                    f"engine failed twice in a row: {tick.get('error') or 'unknown error'}"
                )
        else:
            consecutive_failures = 0
        if float(tick.get("virtual_seconds") or 0.0) <= 0.0:
            consecutive_no_progress += 1
            if consecutive_no_progress >= 5:
                raise RuntimeError(
                    "scheduler made no progress for five consecutive tick passes "
                    f"(outcome={tick.get('outcome')})"
                )
        else:
            consecutive_no_progress = 0
        status = _status(store)
        tick["status_after"] = status
        if status["complete"]:
            return status
        if clock.now() >= day_cap_deadline:
            return status
        slot = _next_tick_slot(clock, phase_start)
        if slot > clock.now():
            clock.advance_to(min(slot, phase_end, day_cap_deadline))
        else:
            clock.advance_to(min(clock.now() + 1.0, phase_end, day_cap_deadline))
    return status


def _run_closeout_phase(store, lock_path, config, deps, metrics, clock,
                        phase_start, phase_end, passes, next_ready):
    """Closeout process: rolling passes inside one wall budget (120 s reserve)."""
    if clock.now() < phase_start:
        clock.advance_to(phase_start)
    status = None
    consecutive_failures = 0
    while clock.now() < phase_end - CLOSEOUT_RESERVE_SECONDS:
        remaining = phase_end - CLOSEOUT_RESERVE_SECONDS - clock.now()
        pass_budget = max(CLOSEOUT_RESERVE_SECONDS + 30.0, remaining)
        tick = _run_one(store, lock_path, replace(config, runtime_budget_seconds=pass_budget),
                        deps, metrics, clock, True, "closeout", 0)
        tick["budget_seconds"] = pass_budget
        passes.append(tick)
        if tick.get("outcome") == "FAILED":
            consecutive_failures += 1
            if consecutive_failures >= 2:
                raise RuntimeError(
                    f"closeout failed twice in a row: {tick.get('error') or 'unknown error'}"
                )
        else:
            consecutive_failures = 0
        status = _status(store)
        tick["status_after"] = status
        if status["complete"]:
            return status
        consumed = float(tick["virtual_seconds"])
        if consumed < 1.0:
            clock.advance(30.0)  # idle closeout retry consumes wall clock
            continue
        # Production closeout paces itself (source observation 300 s / remote
        # sweep 600 s). Sleep until the next relevant wall event: the earliest
        # remote-ready time, bounded by 300 s, so the simulated closeout does
        # not spin through thousands of no-progress passes.
        delay = next_ready()
        pace = 300.0 if delay is None else max(30.0, min(300.0, float(delay)))
        clock.advance_to(min(clock.now() + pace, phase_end - CLOSEOUT_RESERVE_SECONDS))
    return status


def _run_one(store, lock_path, config, deps, metrics, clock, finalize, slot, marker) -> dict:
    virtual_start = clock.now()
    real_start = time.perf_counter()
    summary = run_incremental_tick(store, ProcessLock(lock_path), config, deps, finalize=finalize)
    real_seconds = time.perf_counter() - real_start
    virtual_end = clock.now()
    record = {
        "slot": slot,
        "finalize": finalize,
        "budget_seconds": config.runtime_budget_seconds,
        "outcome": summary.outcome,
        "virtual_start": round(virtual_start, 3),
        "virtual_end": round(virtual_end, 3),
        "virtual_seconds": round(virtual_end - virtual_start, 3),
        "real_seconds": round(real_seconds, 3),
        "counters": dict(summary.counters),
        "backlog": dict(summary.backlog),
        "frozen_snapshot_id": summary.frozen_snapshot_id,
        "phase_trace": list(summary.phase_trace),
        "error": summary.error,
        "marker": marker,
    }
    metrics.record_tick(record)
    metrics.sample_process()
    return record


def _status(store) -> dict:
    """Durable completion view for the current run / business date."""
    run = store.get_run(BUSINESS_DATE)
    empty = {"exists": False, "complete": False, "model_pending": 0, "crawl_pending": 0,
             "remote_open": 0, "published_rows": 0, "detail_success": 0, "model_success": 0,
             "frozen_snapshot_id": None, "items": 0, "stage_pending": 0}
    if run is None:
        return empty
    token = store.acquire_lease(BUSINESS_DATE, "capacity-lab-status", 120)
    try:
        frozen_id = run.get("frozen_snapshot_id")
        items = store.ordered_snapshot_items(int(frozen_id)) if frozen_id else []
        stages = store.list_stage_work(token)
        crawls = store.list_crawl_work(token)
        remote_jobs = store.list_remote_jobs(token)
    finally:
        store.release_lease(token)
    detail_success = sum(1 for row in stages if row.get("stage") == "DETAIL" and row.get("state") == "SUCCESS")
    model_success = sum(1 for row in stages if row.get("stage") == "MODEL" and row.get("state") == "SUCCESS")
    crawl_state: dict[tuple[str, str, str, str], str] = {}
    for crawl in crawls:
        key = (
            str(crawl.get("mall_key") or ""),
            str(crawl.get("source_id") or ""),
            str(crawl.get("sku_id") or ""),
            str(crawl.get("exact_url") or "").strip(),
        )
        state = str(crawl.get("state") or "")
        if crawl_state.get(key) != "SUCCESS":
            crawl_state[key] = state
    item_ids = {int(item["id"]) for item in items}
    model_ok_ids = {
        int(work["audit_item_id"])
        for work in stages
        if work.get("stage") == "MODEL" and work.get("state") == "SUCCESS"
    }
    required_crawl = 0
    crawl_success = 0
    crawl_manual = 0
    published = 0
    for item in items:
        item_id = int(item["id"])
        row = item.get("row") or {}
        has_link = bool(str(row.get("extLink") or "").strip())
        if has_link:
            required_crawl += 1
            key = (
                str(row.get("__crawl_mall_key") or ""),
                str(row.get("vCommodityId") or ""),
                str(row.get("skuId") or ""),
                str(row.get("extLink") or "").strip(),
            )
            state = crawl_state.get(key, "PENDING")
            if state in {"SUCCESS", "NO_RESULT"}:
                crawl_success += 1
            elif state in {"MANUAL_REQUIRED", "TERMINAL_FAILED"}:
                crawl_manual += 1
        if item_id in model_ok_ids and (
            not has_link
            or crawl_state.get(
                (
                    str(row.get("__crawl_mall_key") or ""),
                    str(row.get("vCommodityId") or ""),
                    str(row.get("skuId") or ""),
                    str(row.get("extLink") or "").strip(),
                ),
                "PENDING",
            ) in {"SUCCESS", "NO_RESULT"}
        ):
            published += 1
    remote_open = sum(1 for job in remote_jobs if str(job.get("state") or "") not in TERMINAL_REMOTE_STATES)
    stage_pending = sum(
        1 for work in stages
        if work.get("stage") in {"DETAIL", "MODEL"} and work.get("state") not in {"SUCCESS", "TERMINAL_FAILED"}
    )
    complete = (
        bool(items)
        and item_ids <= model_ok_ids
        and published == len(items)
        and remote_open == 0
        and crawl_manual == 0
    )
    return {
        "exists": True,
        "frozen_snapshot_id": frozen_id,
        "items": len(items),
        "item_ids": len(item_ids),
        "detail_success": detail_success,
        "model_success": model_success,
        "model_pending": len(item_ids - model_ok_ids),
        "stage_pending": stage_pending,
        "required_crawl": required_crawl,
        "crawl_success": crawl_success,
        "crawl_manual": crawl_manual,
        "crawl_pending": max(0, required_crawl - crawl_success - crawl_manual),
        "remote_open": remote_open,
        "published_rows": published,
        "complete": complete,
    }


def _artifact_equivalence(store, shape: Shape) -> dict:
    run = store.get_run(BUSINESS_DATE)
    if run is None or run.get("frozen_snapshot_id") is None:
        return {"frozen": False, "identity_order_match": False, "reason": "no frozen snapshot"}
    frozen_id = int(run["frozen_snapshot_id"])
    items = store.ordered_snapshot_items(frozen_id)
    actual = [
        (
            str((item.get("row") or {}).get("vCommodityId") or ""),
            str((item.get("row") or {}).get("skuId") or ""),
            str((item.get("row") or {}).get("extLink") or ""),
        )
        for item in items
    ]
    expected = shape.expected_identity_order()
    return {
        "frozen": True,
        "frozen_snapshot_id": frozen_id,
        "frozen_member_count": len(actual),
        "expected_row_count": len(expected),
        "identity_order_match": actual == expected,
        "frozen_duplicate_identity_rows": len(actual) - len(set(actual)),
        "expected_duplicate_identity_rows": len(expected) - len(set(expected)),
        "run_state": run.get("state"),
    }


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def _temp_root() -> Path:
    base = os.environ.get("TEMP") or os.environ.get("TMP") or r"E:\_zcode_tmp"
    # pid suffix: the driver runs one process per row size in parallel.
    return Path(base) / "capacity_lab" / f"run-{int(time.time() * 1000)}-{os.getpid()}"


def _tick_config(clock: VirtualClock, policy, profile: LatencyProfile) -> TickConfig:
    cutoff = clock.wall_base() - timedelta(seconds=60)
    kwargs: dict[str, Any] = dict(
        business_date=BUSINESS_DATE,
        runtime_budget_seconds=TICK_BUDGET_SECONDS,
        heavy_work_reserve_seconds=120.0,
        lease_ttl_seconds=1440.0,
        cutoff_at=cutoff,
        source_stability_seconds=0.0,
        detail_max_attempts=3,
        detail_max_elapsed_seconds=300.0,
        model_max_attempts=3,
        model_max_elapsed_seconds=300.0,
        model_batch_size=1 if policy is not None else 10,
        # The capacity plan models provider concurrency in the *latency
        # accounting*: each callback charges L / profile.model_concurrency of
        # virtual time, so N calls cost N*L/C.  This is an aggregate throughput
        # projection, not a real parallel-execution measurement.  Therefore the
        # engine must run exactly one model worker (``model_worker_limit=1``);
        # leaving 256 real workers in place would advance the same virtual clock
        # concurrently and count the C=256 concurrency twice.  The policy still
        # carries the code ceiling as the throughput assumption and is recorded
        # in the result.  For REAL concurrency evidence use
        # ``tools/capacity_lab/real_concurrency.py``, which runs actual worker
        # threads against a loopback provider instead of dividing latency by C.
        model_max_concurrency=1,
        model_worker_limit=1,
        model_timeout_seconds=180.0,
        external_timeout_seconds=60.0,
        snapshot_discovery_timeout_seconds=180.0,
        harvest_max_attempts=120,
        harvest_max_elapsed_seconds=21600.0,
        harvest_batch_size=6,
    )
    if policy is not None:
        kwargs["matching_policy"] = policy
        kwargs["model_name"] = "injected-title-match"
    return TickConfig(**kwargs)
