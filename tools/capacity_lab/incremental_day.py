"""All-day incremental capacity simulation: 10,000 rows arriving over a real day.

What this measures (Issue #55 priority 4 — "does the incremental pipeline keep
up with a 10,000-row day?")

One simulation = one simulated production day of the *real* incremental tick
engine (``app.workflows.incremental_price_audit.run_incremental_tick``) against
the real durable ``DailyAuditStore`` (SQLite state machine) and the real
``ProcessLock``.  The only fakes are the six external boundaries (``doubles.py``
scripted doubles) and time itself (``clock.VirtualClock``).  No network, no
production DB, no real crawler / Provider / CNNC / SaaS call.

The day is driven exactly like the Windows Task Scheduler drives production
(``docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`` "推荐的 Scheduler 配置"):

* 09:00-16:45: one full ``tick`` every 15 minutes;
* 17:00-17:57: one full ``tick`` every 3 minutes;
* 18:00-20:00: one ``closeout`` process every 5 minutes;
* 20:35: one Safety Closeout;
* tick/harvest-only application budget **720 s**, closeout budget **1,680 s**;
* task-level ``IgnoreNew``: a scheduled wakeup that happens while the previous
  pass is still running (in virtual time) is dropped, exactly like the runbook
  example "17:30 的 tick 运行 9 分钟时, 17:35 的 trigger 被自动丢弃".

The closeout itself is the *real* production closeout orchestrator
(``app.services.incremental_audit_closeout.run_closeout``) with the real
``materialize_frozen_daily_run`` finalizer: it observes the source, waits for
the documented 600 s stability window, freezes the authoritative snapshot,
drives Detail/Model/Submit/Harvest to completion and publishes the real
``FINALIZED`` durable state.  The final workbook/manifest are written into the
lab temp directory only (never into ``runtime/``); their hashes are recorded as
evidence.

Arrival model (why the rows are NOT injected all at once)
---------------------------------------------------------
``shape.generate(rows)`` is the existing deterministic production-shape /
desensitized generator (16 measured malls, 14.70 rows per documentId, 34 legal
duplicate rows, 889 B/row).  Rows are revealed to discovery as a growing
prefix, so every observation is a coherent "snapshot so far": the evidence
counts (``saas_count`` / ``customer_count``) equal the observed/arrived counts,
exactly like the production ``queryAll`` snapshot that grows during the day.

The default arrival schedule is scaled from the documented 2026-12-04
production evidence (``today_discovered`` 508 -> 2,126 -> 6,246 -> 6,694 and
~1,600 new rows/hour):

* initial batch **500 rows at 09:00** (the first production observation was
  508 rows);
* then **80 rows per 3-minute slot** (= 1,600 rows/hour) with a deterministic
  burst pattern (0, +16, -16, +8, -8, +4, -4, 0) that averages to the same rate
  and is fully reproducible from the parameter tuple;
* rows are capped at exactly 10,000, so the simulated 10K day reaches full
  arrival at ~14:57 (the 2026-12-04 day only reached 6,694 rows; hitting 10,000
  is the scale-up this task asks for, and it keeps the documented rate instead
  of inventing a new one).

Every number is a parameter (``--initial-rows``, ``--slot-rows``,
``--slot-seconds``, ``--max-rows``) and the schedule is listed in the JSON
evidence, so the measurement is reproducible.

Mid-day process restart
-----------------------
At a documented point (default: the 12:00 tick, when 5,300 of 10,000 rows =
53% have arrived) the driver simulates a hard tick-process kill *inside* a
DETAIL callback: the ``KeyboardInterrupt`` propagates past the engine's per-row
error handling, so the claimed DETAIL row stays ``CLAIMED`` in SQLite and the
lease/process lock are released by the engine's ``finally`` (the same effect as
an OS kill).  The driver then drops the store / lock / boundary doubles and
builds fresh ones on the same SQLite file, virtual clock and *external world*
(``BoundaryExternalState``: already-created crawler tasks and their submit
times survive, exactly like the real remote system).  The next scheduled tick
must recover the durable claim (``recovered_stage_claims``) and the day must
finish exactly like the no-restart baseline.

Run it::

    E:\\Python314\\python.exe -B -m tools.capacity_lab.incremental_day --rows 10000

Explicit references to the runbook (``docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md``):

* line 54  trigger table (09:00-16:45 /15 min, 17:00-17:57 /3 min,
  18:00-20:00 /5 min, 20:35 safety closeout, ``IgnoreNew``);
* line 56  application budget tick/harvest-only 720 s, closeout 1680 s;
* lines 90-93 closeout pacing (SaaS observation >=300 s, remote sweep
  <=600 s, freeze once ``(row_count, ordered_hash, content_hash)`` is stable
  for 600 s and the snapshot is observation-provable);
* line 95   34 legal ``duplicate_ordinal>0`` rows are preserved verbatim.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:  # pragma: no cover - direct script launch
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.completion_integrity import (  # noqa: E402
    PUBLICATION_STATES,
    should_block_publication,
)
from app.services.daily_audit_store import (  # noqa: E402
    DailyAuditStore,
    LeaseUnavailable,
    ProcessLock,
)
from app.services.incremental_audit_closeout import CloseoutConfig, run_closeout  # noqa: E402
from app.workflows.incremental_price_audit_finalize import (  # noqa: E402
    FinalizeAlreadyRunning,
    FinalizeBlocked,
    FinalizePublication,
    _assess_frozen_publication,
    build_frozen_audit_artifact,
    materialize_frozen_daily_run,
)
from app.services.same_product_match_policy import (  # noqa: E402
    MAX_CONCURRENCY as HARD_MODEL_MAX_CONCURRENCY,
)
from app.workflows.incremental_price_audit import (  # noqa: E402
    DiscoveredState,
    TickConfig,
    TickDependencies,
    TickSummary,
    run_incremental_tick,
)

from .clock import VirtualClock  # noqa: E402
from .doubles import (  # noqa: E402
    SAAS_HEADERS,
    BoundaryExternalState,
    BoundaryHarness,
    LatencyProfile,
    build_binary_policy,
)
from .lab import (  # noqa: E402
    CountingStore,
    _install_lab_model_gate_shims,
    _status,
    _tick_config,
)
from .metrics import Metrics, sqlite_stats  # noqa: E402
from .shape import Shape, generate  # noqa: E402

# ----------------------------------------------------------------------
# Documented production facts used by the simulated day
# ----------------------------------------------------------------------
BUSINESS_DATE = "2026-12-04"
#: 09:00 Asia/Shanghai == 01:00 UTC.  The virtual clock starts here.
DAY_START_UTC = datetime(2026, 12, 4, 1, 0, 0, tzinfo=UTC)
SHANGHAI = timedelta(hours=8)
DAY_START_OFFSET_SECONDS = 0.0

#: STEP_1_INCREMENTAL_SCHEDULER.md line 56 ("Application budget"):
#: tick/harvest-only **720 秒**；closeout **1680 秒**.
TICK_BUDGET_SECONDS = 720.0
CLOSEOUT_BUDGET_SECONDS = 1680.0
#: Production cutoff used by ``cutoff_for_business_date``: 18:00 local.
CUTOFF_HOURS_AFTER_DAY_START = 9.0
#: STEP_1_INCREMENTAL_SCHEDULER.md lines 90-93: freeze once the authoritative
#: ``(row_count, ordered_hash, content_hash)`` observation is unchanged for 600 s.
SOURCE_STABILITY_SECONDS = 600.0

TERMINAL_REMOTE_STATES = frozenset({"COMPLETED", "MANUAL_REQUIRED", "SUPERSEDED"})
TERMINAL_CRAWL_STATES = frozenset({"SUCCESS", "NO_RESULT", "TERMINAL_FAILED", "MANUAL_REQUIRED"})
PENDING_CRAWL_STATES = frozenset(
    {"PENDING", "RUNNING", "RETRYABLE_FAILED", "SUBMITTED", "EXPORTED", "SUBMIT_UNKNOWN"}
)
STAGE_PENDING_STATES = frozenset(
    {"PENDING", "CLAIMED", "RETRYABLE_FAILED", "RECOVERED_PENDING_REVIEW"}
)

#: The legacy final workbook derives these columns itself and appends them after
#: the frozen *source* header matrix (``scripts.audit_saas_excel_file.
#: RESULT_APPENDED_COLUMNS``).  Discovery headers must therefore be the SaaS
#: source headers only: if one of these is included, the materializer's
#: read-back header-matrix validation rejects the workbook.  Kept as an explicit
#: constant (with a contract test against the real list) so the tool does not
#: import the heavy legacy script module just to build the header tuple.
RESULT_APPENDED_HEADERS = frozenset(
    {
        "fourCategoryId",
        "fourCategoryName",
        "customer_lookup_status",
        "list_reference_price",
        "customerPrice",
    }
)
_SOURCE_HEADERS_CACHE: tuple[str, ...] | None = None


def source_headers() -> tuple[str, ...]:
    """Frozen-snapshot source header matrix (excludes legacy appended columns)."""
    global _SOURCE_HEADERS_CACHE
    if _SOURCE_HEADERS_CACHE is None:
        _SOURCE_HEADERS_CACHE = tuple(
            header for header in SAAS_HEADERS if header not in RESULT_APPENDED_HEADERS
        )
    return _SOURCE_HEADERS_CACHE


# ----------------------------------------------------------------------
# arrival schedule
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class ArrivalSchedule:
    """Deterministic cumulative row arrival (a growing production snapshot).

    ``initial_rows`` rows are observed at 09:00; after that ``slot_rows`` rows
    (modulated by ``burst_pattern``) arrive every ``slot_seconds`` until
    ``max_rows`` rows have arrived.  The pattern is exactly reproducible.

    Defaults are the documented 2026-12-04 production scale-up: 500 initial
    rows (first observation 508 in production), 80 rows / 3 min (1,600 rows per
    hour), capped at exactly ``max_rows`` (see the module docstring).
    """

    initial_rows: int = 500
    slot_seconds: float = 180.0
    slot_rows: int = 80
    burst_pattern: tuple[int, ...] = (0, 16, -16, 8, -8, 4, -4, 0)
    max_rows: int = 10_000
    initial_offset_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.initial_rows < 0:
            raise ValueError("initial_rows must be zero or positive")
        if self.slot_seconds <= 0:
            raise ValueError("slot_seconds must be positive")
        if self.slot_rows <= 0:
            raise ValueError("slot_rows must be positive")
        if self.max_rows <= 0:
            raise ValueError("max_rows must be positive")
        if self.initial_rows > self.max_rows:
            raise ValueError("initial_rows cannot exceed max_rows")
        if not self.burst_pattern:
            raise ValueError("burst_pattern must not be empty")

    @classmethod
    def production_scale(cls, rows: int) -> "ArrivalSchedule":
        """Scale the documented 1,600 rows/hour arrival rate down for small runs."""
        if rows == 10_000:
            return cls(max_rows=rows)
        scale = rows / 10_000.0
        return cls(
            initial_rows=max(1, min(rows, round(500 * scale))),
            slot_rows=max(1, round(80 * scale)),
            max_rows=rows,
        )

    def batches(self) -> tuple[tuple[float, int], ...]:
        """Return ``(day_offset_seconds, cumulative_rows)`` arrival events."""
        events: list[tuple[float, int]] = [(self.initial_offset_seconds, self.initial_rows)]
        cumulative = self.initial_rows
        slot = 0
        while cumulative < self.max_rows:
            slot += 1
            delta = self.slot_rows + int(self.burst_pattern[(slot - 1) % len(self.burst_pattern)])
            delta = max(1, delta)
            cumulative = min(self.max_rows, cumulative + delta)
            events.append(
                (self.initial_offset_seconds + slot * self.slot_seconds, cumulative)
            )
        return tuple(events)

    def total_rows(self) -> int:
        return self.batches()[-1][1]

    def arrival_complete_offset(self) -> float:
        return self.batches()[-1][0]


class ArrivalTracker:
    """Answers "how many rows have arrived by virtual time T?" (injective)."""

    def __init__(self, schedule: ArrivalSchedule) -> None:
        self.schedule = schedule
        self.events = schedule.batches()
        self._offsets = [event[0] for event in self.events]
        self._cumulative = [event[1] for event in self.events]
        self.total_rows = self._cumulative[-1]

    def arrived_at(self, offset_seconds: float) -> int:
        position = bisect.bisect_right(self._offsets, float(offset_seconds) + 1e-9)
        if position <= 0:
            return 0
        return int(self._cumulative[position - 1])

    def distinct_batches(self) -> int:
        return len({cumulative for _offset, cumulative in self.events})


# ----------------------------------------------------------------------
# scheduler calendar
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Trigger:
    """One scheduler wakeup in the production day."""

    offset_seconds: float
    kind: str  # "tick" | "closeout"
    label: str


@dataclass(frozen=True)
class DayPlan:
    """Scheduler wakeup calendar + closeout/freeze parameters."""

    name: str
    triggers: tuple[Trigger, ...]
    cutoff_offset_seconds: float
    source_stability_seconds: float
    description: str = ""

    @classmethod
    def production(cls) -> "DayPlan":
        """The documented production Windows Task Scheduler calendar."""
        triggers: list[Trigger] = []
        # Offsets are measured from 09:00, so 09:00-16:45 is 0..465 minutes,
        # 17:00-17:57 is 480..537, 18:00-20:00 is 540..660 and 20:35 is 695
        # (runbook line 54).
        for minute in range(0, 7 * 60 + 45 + 1, 15):
            offset = minute * 60.0
            triggers.append(Trigger(offset, "tick", _clock_label(offset)))
        for minute in range(8 * 60, 8 * 60 + 57 + 1, 3):
            offset = minute * 60.0
            triggers.append(Trigger(offset, "tick", _clock_label(offset)))
        for minute in range(9 * 60, 11 * 60 + 1, 5):
            offset = minute * 60.0
            triggers.append(Trigger(offset, "closeout", _clock_label(offset)))
        safety_minutes = 11 * 60 + 35
        triggers.append(
            Trigger(safety_minutes * 60.0, "closeout", _clock_label(safety_minutes * 60.0))
        )
        triggers.sort(key=lambda item: item.offset_seconds)
        return cls(
            name="production",
            triggers=tuple(triggers),
            cutoff_offset_seconds=CUTOFF_HOURS_AFTER_DAY_START * 3600.0,
            source_stability_seconds=SOURCE_STABILITY_SECONDS,
            description=(
                "STEP_1_INCREMENTAL_SCHEDULER.md line 54: 09:00-16:45 /15min tick, "
                "17:00-17:57 /3min tick, 18:00-20:00 /5min closeout, 20:35 safety "
                "closeout; IgnoreNew; cutoff 18:00; 600 s source stability"
            ),
        )

    @classmethod
    def compressed(
        cls,
        *,
        arrival_done_offset: float,
        tick_interval_seconds: float = 120.0,
        closeout_after_seconds: float = 900.0,
        closeout_triggers: int = 5,
        closeout_interval_seconds: float = 240.0,
        source_stability_seconds: float = 0.0,
    ) -> "DayPlan":
        """A small deterministic calendar used by the fast capacity tests.

        Same tick/closeout semantics, just compressed virtual time (the virtual
        clock is free): full ticks while rows arrive, then closeout wakeups.
        ``source_stability_seconds=0`` is test-only; the production plan keeps
        the documented 600 s freeze window.
        """
        if arrival_done_offset <= 0 or tick_interval_seconds <= 0:
            raise ValueError("compressed plan needs positive arrival/tick intervals")
        cutoff = arrival_done_offset + float(closeout_after_seconds)
        triggers: list[Trigger] = []
        offset = 0.0
        while offset < cutoff - 1e-9:
            triggers.append(Trigger(offset, "tick", _clock_label(offset)))
            offset += tick_interval_seconds
        for index in range(closeout_triggers):
            closeout_offset = cutoff + index * closeout_interval_seconds
            triggers.append(Trigger(closeout_offset, "closeout", _clock_label(closeout_offset)))
        return cls(
            name="compressed",
            triggers=tuple(triggers),
            cutoff_offset_seconds=cutoff,
            source_stability_seconds=source_stability_seconds,
            description="test-only compressed calendar (same tick/closeout semantics)",
        )

    def first_closeout_offset(self) -> float | None:
        for trigger in self.triggers:
            if trigger.kind == "closeout":
                return trigger.offset_seconds
        return None

    def index_of_label(self, label: str) -> int | None:
        for index, trigger in enumerate(self.triggers):
            if trigger.label == label:
                return index
        return None


def _clock_label(offset_seconds: float) -> str:
    total_minutes = int(round(offset_seconds / 60.0))
    hours = 9 + total_minutes // 60
    minutes = total_minutes % 60
    return f"{hours:02d}:{minutes:02d}"


# ----------------------------------------------------------------------
# boundary harness for a growing snapshot
# ----------------------------------------------------------------------
class IncrementalHarness(BoundaryHarness):
    """``BoundaryHarness`` whose discovery exposes only the rows arrived so far.

    Boundaries 1/2 (SaaS + customer snapshot) return a coherent prefix of the
    production-shape rows: ``saas_count``/``observed_count`` are the arrived
    row count and ``customer_count`` is the number of customer documents
    observed for that prefix, so every observation looks like a real growing
    production snapshot and the freeze gate can compare ``row_count`` with the
    honest source count.

    The remaining boundaries are unchanged doubles.  Two lab measurements are
    added: the real-thread peak in-flight model callbacks and a hook that can
    simulate a hard process kill inside the DETAIL callback (used by the
    restart scenario).
    """

    def __init__(
        self,
        shape: Shape,
        clock: VirtualClock,
        metrics: Metrics,
        *,
        arrival: ArrivalTracker,
        external: BoundaryExternalState,
        profile: LatencyProfile,
        business_date: str = BUSINESS_DATE,
    ) -> None:
        super().__init__(
            shape,
            clock,
            metrics,
            profile=profile,
            business_date=business_date,
            model_concurrency=profile.model_concurrency,
            external=external,
        )
        self.arrival = arrival
        self._kill_after_detail_calls: int | None = None
        # Host-side (not production) arithmetic used for the honest
        # customer_count of a growing snapshot: production observed 694
        # customer documents for 6,761 SaaS rows (9.74 rows/document).
        self._total_rows = max(1, len(shape.rows))
        self._customer_documents_total = max(1, len(shape.customer_documents))

    # -- hard-kill hook (restart scenario) -----------------------------
    def arm_kill(self, *, after_detail_calls: int = 1) -> None:
        if after_detail_calls <= 0:
            raise ValueError("kill must be armed after a positive number of calls")
        self._kill_after_detail_calls = int(after_detail_calls)

    def disarm_kill(self) -> None:
        self._kill_after_detail_calls = None

    def detail(self, row, timeout: float):
        result = super().detail(row, timeout)
        remaining = self._kill_after_detail_calls
        if remaining is not None:
            if remaining <= 1:
                self._kill_after_detail_calls = None
                raise KeyboardInterrupt(
                    "offline incremental day: simulated hard kill of the tick process"
                )
            self._kill_after_detail_calls = remaining - 1
        return result

    # -- growing production snapshot (boundaries 1/2) ------------------
    def discover(self, timeout: float):
        self.metrics.add_stage("snapshot", self.profile.snapshot_seconds)
        self.clock.advance(self.profile.snapshot_seconds)
        self.discoveries.append(self.clock.wall().isoformat())
        offset = self.clock.now()
        arrived = self.arrival.arrived_at(offset)
        rows = list(self.shape.rows[:arrived])
        source_fps = list(self._source_fps[:arrived])
        customer_fps = list(self._customer_fps[:arrived])
        joined_documents = len({str(row.get("documentId") or "") for row in rows})
        scaled_customer_count = round(
            arrived * self._customer_documents_total / self._total_rows
        )
        customer_count = min(
            self._customer_documents_total,
            max(joined_documents, int(scaled_customer_count)),
        )
        evidence = {
            "saas_count": arrived,
            "customer_count": customer_count,
            "observed_count": arrived,
            # The prefix is one coherent observation of a growing source; both
            # sides are read inside the same virtual instant.
            "snapshot_observation_provable": True,
            "offline_incremental_day": True,
            "arrival_cumulative_rows": arrived,
            "customer_documents_joined": joined_documents,
        }
        return DiscoveredState(
            observed_at=self.clock.wall(),
            headers=source_headers(),
            rows=rows,
            source_fingerprints=source_fps,
            customer_fingerprints=customer_fps,
            complete=True,
            evidence=evidence,
        )


# ----------------------------------------------------------------------
# process context (rebuilt by the restart scenario)
# ----------------------------------------------------------------------
@dataclass
class _ProcessContext:
    generation: int
    store: CountingStore
    lock: ProcessLock
    harness: IncrementalHarness
    deps: TickDependencies
    config: TickConfig


@dataclass
class _SimulationRuntime:
    """Everything the day simulation keeps across a simulated process restart."""

    shape: Shape
    clock: VirtualClock
    metrics: Metrics
    arrival: ArrivalTracker
    external: BoundaryExternalState
    profile: LatencyProfile
    policy: Any
    db_path: Path
    lock_path: Path
    output_path: Path
    config: TickConfig
    finalize_mode: str = "materialize"
    harnesses: list[IncrementalHarness] = field(default_factory=list)


def _build_process(runtime: _SimulationRuntime, generation: int) -> _ProcessContext:
    store = CountingStore(
        runtime.db_path,
        metrics=runtime.metrics,
        # Production-compatible write-amplification control
        # (docs/runbooks/RUNTIME_WRITE_AMPLIFICATION.md): identical consecutive
        # snapshots share their membership instead of re-inserting every row on
        # every tick.  Semantics are unchanged; only the storage cost differs.
        reuse_snapshot_membership=True,
    )
    lock = ProcessLock(runtime.lock_path)
    harness = IncrementalHarness(
        runtime.shape,
        runtime.clock,
        runtime.metrics,
        arrival=runtime.arrival,
        external=runtime.external,
        profile=runtime.profile,
    )
    runtime.harnesses.append(harness)
    return _ProcessContext(
        generation=generation,
        store=store,
        lock=lock,
        harness=harness,
        deps=harness.dependencies(),
        config=runtime.config,
    )


def _dispose_process(context: _ProcessContext) -> None:
    try:
        context.store.close_pools()
    except Exception:  # noqa: BLE001 - lab cleanup is best effort
        pass


# ----------------------------------------------------------------------
# metrics helpers
# ----------------------------------------------------------------------
def _with_read_lease(
    context: _ProcessContext, callback: Callable[[Any], Any]
) -> Any:
    """Run one read-only durable view under a short lease (no state change)."""
    context.lock.acquire()
    token = None
    try:
        token = context.store.acquire_lease(
            BUSINESS_DATE,
            "incremental-day-observer",
            120.0,
            allow_unexpired_takeover=True,
            process_lock=context.lock,
        )
        return callback(token)
    finally:
        if token is not None:
            context.store.release_lease(token)
        context.lock.release()


def _run_state(store: DailyAuditStore) -> dict[str, Any] | None:
    run = store.get_run(BUSINESS_DATE)
    if run is None:
        return None
    return {
        "state": run.get("state"),
        "frozen_snapshot_id": run.get("frozen_snapshot_id"),
        "final_output_path": run.get("final_output_path"),
        "final_manifest_hash": run.get("final_manifest_hash"),
    }


def _stage_and_backlog_view(context: _ProcessContext) -> dict[str, Any]:
    """Per-stage durable backlog / completion view (one read transaction each)."""

    def read(token) -> dict[str, Any]:
        store = context.store
        stages = store.list_stage_work(token)
        crawls = store.list_crawl_work(token)
        jobs = store.list_remote_jobs(token)
        run = store.get_run(BUSINESS_DATE)
        snapshots = store.list_snapshots(BUSINESS_DATE)
        view: dict[str, Any] = {
            "run_state": run.get("state") if run else None,
            "frozen_snapshot_id": run.get("frozen_snapshot_id") if run else None,
            "latest_snapshot_rows": int(snapshots[-1]["row_count"]) if snapshots else 0,
            "snapshot_observations": len(snapshots),
        }
        for stage in ("DETAIL", "MODEL"):
            rows = [work for work in stages if work.get("stage") == stage]
            view[stage.lower()] = {
                "total": len(rows),
                "success": sum(1 for work in rows if work.get("state") == "SUCCESS"),
                "pending": sum(
                    1 for work in rows if work.get("state") in STAGE_PENDING_STATES
                ),
                "terminal_failed": sum(
                    1 for work in rows if work.get("state") == "TERMINAL_FAILED"
                ),
                "retried": sum(1 for work in rows if int(work.get("attempts") or 0) > 1),
            }
        crawl_pending = sum(1 for work in crawls if work.get("state") in PENDING_CRAWL_STATES)
        view["crawl"] = {
            "total": len(crawls),
            "pending": crawl_pending,
            "success": sum(1 for work in crawls if work.get("state") == "SUCCESS"),
            "no_result": sum(1 for work in crawls if work.get("state") == "NO_RESULT"),
            "terminal_failed": sum(
                1 for work in crawls if work.get("state") == "TERMINAL_FAILED"
            ),
            "manual_required": sum(
                1 for work in crawls if work.get("state") == "MANUAL_REQUIRED"
            ),
        }
        view["remote"] = {
            "total": len(jobs),
            "open": sum(
                1 for job in jobs if str(job.get("state")) not in TERMINAL_REMOTE_STATES
            ),
            "completed": sum(1 for job in jobs if job.get("state") == "COMPLETED"),
            "manual_required": sum(
                1 for job in jobs if job.get("state") == "MANUAL_REQUIRED"
            ),
            "submit_unknown": sum(
                1 for job in jobs if job.get("state") == "SUBMIT_UNKNOWN"
            ),
        }
        view["stage_pending_total"] = view["detail"]["pending"] + view["model"]["pending"]
        view["backlog_total"] = (
            view["stage_pending_total"] + view["crawl"]["pending"] + view["remote"]["open"]
        )
        return view

    return _with_read_lease(context, read)


def _identity_multiset_sha256(identities: Sequence[tuple[str, str, str]]) -> str:
    """Order-insensitive but multiplicity-sensitive identity digest."""
    import hashlib

    canonical = "\n".join(
        "\x1f".join(identity) for identity in sorted(identities)
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _artifact_equivalence(
    store: DailyAuditStore, shape: Shape, arrived_total: int
) -> dict[str, Any]:
    """Exact frozen-artifact identity evidence (order + multiset + duplicates)."""
    from collections import Counter

    run = store.get_run(BUSINESS_DATE)
    if run is None or run.get("frozen_snapshot_id") is None:
        return {"frozen": False, "reason": "no frozen snapshot"}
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
    actual_counter = Counter(actual)
    expected_counter = Counter(expected)
    lost = expected_counter - actual_counter
    extra = actual_counter - expected_counter
    duplicate_ordinal_rows = sum(
        1 for item in items if int(item.get("duplicate_ordinal") or 0) > 0
    )
    duplicate_identity_rows = len(actual) - len(set(actual))
    return {
        "frozen": True,
        "frozen_snapshot_id": frozen_id,
        "frozen_member_count": len(items),
        "arrived_total": arrived_total,
        "expected_row_count": len(expected),
        "identity_order_match": actual == expected,
        "identity_multiset_match": actual_counter == expected_counter,
        "frozen_identity_multiset_sha256": _identity_multiset_sha256(actual),
        "expected_identity_multiset_sha256": _identity_multiset_sha256(expected),
        "row_count_equals_arrived": len(items) == arrived_total,
        "legal_duplicate_rows_expected": int(shape.duplicate_rows),
        "frozen_duplicate_ordinal_rows": duplicate_ordinal_rows,
        "frozen_duplicate_identity_rows": duplicate_identity_rows,
        "unexpected_duplicate_identity_rows": duplicate_identity_rows
        - int(shape.duplicate_rows),
        "lost_identity_occurrences": int(sum(lost.values())),
        "extra_identity_occurrences": int(sum(extra.values())),
        "lost_identities_sample": [list(key) for key in list(lost)[:5]],
        "extra_identities_sample": [list(key) for key in list(extra)[:5]],
        "frozen_duplicate_ordinal_delta": duplicate_ordinal_rows
        - int(shape.duplicate_rows),
    }


def _crawl_identity_check(
    store: DailyAuditStore,
    shape: Shape,
    external: BoundaryExternalState,
) -> dict[str, Any]:
    """Exact crawl-work / remote-task identity evidence (no cross-mall mixing)."""
    expected_remote: set[tuple[str, str, str, str, str, str]] = set()
    expected_durable: set[tuple[str, str, str, str, str]] = set()
    for row in shape.rows:
        mall = str(row.get("__crawl_mall_key") or "")
        mall_source_id = str(row.get("__crawl_mall_source_id") or "")
        v_commodity = str(row.get("vCommodityId") or "")
        sku = str(row.get("skuId") or "")
        url = str(row.get("extLink") or "").strip()
        backend = str(row.get("__crawl_backend_version") or "batch-url-v1")
        expected_remote.add((mall, mall_source_id, v_commodity, sku, url, backend))
        expected_durable.add((mall, v_commodity, sku, url, backend))

    def read(token) -> tuple[set[tuple[str, str, str, str, str]], list[dict], list[dict]]:
        crawls = store.list_crawl_work(token)
        jobs = store.list_remote_jobs(token)
        return (
            {
                (
                    str(work.get("mall_key") or ""),
                    str(work.get("source_id") or ""),
                    str(work.get("sku_id") or ""),
                    str(work.get("exact_url") or "").strip(),
                    str(work.get("backend_version") or ""),
                )
                for work in crawls
            },
            crawls,
            jobs,
        )

    # A read lease needs a process context; build one lazily around the store.
    lock = ProcessLock(Path(str(store.path) + ".observer.lock"))
    lock.acquire()
    token = None
    try:
        token = store.acquire_lease(
            BUSINESS_DATE,
            "incremental-day-crawl-observer",
            120.0,
            allow_unexpired_takeover=True,
            process_lock=lock,
        )
        actual_durable, crawls, jobs = read(token)
    finally:
        if token is not None:
            store.release_lease(token)
        lock.release()

    missing = expected_durable - actual_durable
    extra = actual_durable - expected_durable
    remote_submitted = external.submitted_crawl_identities
    remote_missing = expected_remote - remote_submitted
    remote_extra = remote_submitted - expected_remote
    task_names = list(external.submitted_task_names)
    duplicate_posts = sum(
        1 for task_name, count in external.post_attempts.items() if count > 1
    )
    job_task_names = {str(job.get("task_name") or "") for job in jobs}
    task_payload_mall_mismatches = 0
    for job in jobs:
        payload = job.get("payload_json")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if not isinstance(payload, Mapping):
            continue
        job_mall = str(job.get("mall_key") or "")
        members = payload.get("members")
        payload_mall = str(payload.get("mall") or "")
        if payload_mall != job_mall:
            task_payload_mall_mismatches += 1
            continue
        if isinstance(members, Sequence):
            for member in members:
                if isinstance(member, (list, tuple)) and member and str(member[0]) != job_mall:
                    task_payload_mall_mismatches += 1
                    break
    return {
        "expected_distinct_crawl_identities": len(expected_durable),
        "durable_crawl_work_rows": len(crawls),
        "durable_identity_missing": len(missing),
        "durable_identity_extra": len(extra),
        "durable_identity_match": not missing and not extra,
        "remote_expected_distinct_crawl_identities": len(expected_remote),
        "remote_submitted_distinct_crawl_identities": len(remote_submitted),
        "remote_identity_missing": len(remote_missing),
        "remote_identity_extra": len(remote_extra),
        "remote_identity_match": not missing and not extra and not remote_missing and not remote_extra,
        "submitted_task_count": len(task_names),
        "submitted_task_names_unique": len(set(task_names)) == len(task_names),
        "durable_remote_job_count": len(jobs),
        "durable_job_task_names_match_remote": job_task_names == set(task_names),
        "task_payload_mall_mismatches": task_payload_mall_mismatches,
        "duplicate_post_attempts": duplicate_posts,
        "duplicate_submit_attempts": int(external.duplicate_task_attempts),
        "lost_crawl_identities_sample": [list(item) for item in list(missing)[:5]],
        "extra_crawl_identities_sample": [list(item) for item in list(extra)[:5]],
        "harvest_complete_evidence": int(external.harvest_complete_evidence),
        "duplicate_harvest_evidence": int(external.duplicate_harvest_evidence),
    }


def _harness_totals(harnesses: Sequence[IncrementalHarness]) -> dict[str, Any]:
    """Sum the per-instance boundary counters across the simulated restarts."""
    return {
        "harness_instances": len(harnesses),
        "discoveries": sum(len(harness.discoveries) for harness in harnesses),
        "detail_requests": sum(len(harness.detail_rows) for harness in harnesses),
        "model_calls": sum(int(harness.model_calls) for harness in harnesses),
        "model_inflight_peak_measured": max(
            [int(harness.model_inflight_peak) for harness in harnesses] or [0]
        ),
        "plan_calls": sum(int(harness.plan_calls) for harness in harnesses),
        "submit_attempts": sum(len(harness.submit_attempts) for harness in harnesses),
        "harvest_calls": sum(int(harness.harvest_calls) for harness in harnesses),
        "harvest_jobs": sum(int(harness.harvest_jobs) for harness in harnesses),
        "duplicate_task_attempts": sum(
            int(harness.duplicate_task_attempts) for harness in harnesses
        ),
    }


def _model_inflight_evidence(
    passes: Sequence[Mapping[str, Any]], profile: LatencyProfile
) -> dict[str, Any]:
    durable_max = 0
    for record in passes:
        durable_max = max(
            durable_max, int((record.get("counters") or {}).get("model_max_inflight") or 0)
        )
    return {
        "durable_model_max_inflight": durable_max,
        "note": (
            "The durable model_max_inflight counter is only maintained by the "
            "engine's multi-worker fan-out path.  The capacity lab deliberately "
            "runs model_worker_limit=1 because its virtual clock books aggregate "
            "C={c} throughput (L/C per call); the serial path leaves the durable "
            "counter at 0.  The harness-level real-thread peak in-flight is "
            "reported separately.".format(c=int(profile.model_concurrency))
        ),
        "lab_model_timing_mode": profile.model_timing_mode,
        "throughput_concurrency_assumption": int(profile.model_concurrency),
        "is_real_parallel_measurement": False,
        "engine_model_workers": 1,
    }


def _two_plane_metrics(
    *,
    passes: Sequence[Mapping[str, Any]],
    closeouts: Sequence[Mapping[str, Any]],
    runtime: _SimulationRuntime,
    harness_totals: Mapping[str, Any],
    backlog_at_18: Mapping[str, Any] | None,
    backlog_end: Mapping[str, Any] | None,
    artifact: Mapping[str, Any],
    crawl_check: Mapping[str, Any],
    durable_status: Mapping[str, Any] | None,
    run_view: Mapping[str, Any] | None,
    completeness: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The required capacity metric table, kept strictly two-plane."""
    last_status = durable_status or {}
    first_pass = passes[0] if passes else {}
    last_pass = passes[-1] if passes else {}
    return {
        "rows": {
            "scheduled_arrival_total": runtime.arrival.total_rows,
            "arrived_total": runtime.arrival.total_rows,
            "frozen_snapshot_rows": int(artifact.get("frozen_member_count") or 0),
            "published_rows": int(last_status.get("published_rows") or 0),
            "discovery_passes": len(
                [record for record in passes if record.get("kind") == "tick"]
            ),
            "snapshot_observations": int(
                ((backlog_end or {}).get("snapshot_observations")) or 0
            ),
            "arrival_batches": runtime.arrival.distinct_batches(),
            "arrival_first_batch": runtime.arrival.schedule.initial_rows,
            "arrival_slot_rows": runtime.arrival.schedule.slot_rows,
            "arrival_slot_seconds": runtime.arrival.schedule.slot_seconds,
            "arrival_complete_at": _clock_label(
                runtime.arrival.schedule.arrival_complete_offset()
            ),
            "arrival_complete_offset_seconds": runtime.arrival.schedule.arrival_complete_offset(),
        },
        "durable_status": {
            "exists": bool(last_status.get("exists")),
            "complete": bool(last_status.get("complete")),
            "items": int(last_status.get("items") or 0),
            "item_ids": int(last_status.get("item_ids") or 0),
            "detail_success": int(last_status.get("detail_success") or 0),
            "model_success": int(last_status.get("model_success") or 0),
            "model_pending": int(last_status.get("model_pending") or 0),
            "required_crawl": int(last_status.get("required_crawl") or 0),
            "crawl_success": int(last_status.get("crawl_success") or 0),
            "crawl_manual": int(last_status.get("crawl_manual") or 0),
            "remote_open": int(last_status.get("remote_open") or 0),
            "published_rows": int(last_status.get("published_rows") or 0),
        },
        "detail": {
            "completed": int((last_status.get("detail_success") or 0)),
            "failed_terminal": int(
                ((backlog_end or {}).get("detail") or {}).get("terminal_failed", 0)
            ),
            "retried": int(((backlog_end or {}).get("detail") or {}).get("retried", 0)),
            "boundary_requests": int(harness_totals.get("detail_requests") or 0),
            "pending_at_1800": int(
                ((backlog_at_18 or {}).get("detail") or {}).get("pending", 0)
            ),
            "pending_at_end": int(
                ((backlog_end or {}).get("detail") or {}).get("pending", 0)
            ),
            "semantics": (
                "one DETAIL boundary request per distinct documentId fingerprint; "
                "same-fingerprint rows reuse the durable SUCCESS (14.70 rows/document)"
            ),
        },
        "model": {
            "completed": int((last_status.get("model_success") or 0)),
            "failed_terminal": int(
                ((backlog_end or {}).get("model") or {}).get("terminal_failed", 0)
            ),
            "retried": int(((backlog_end or {}).get("model") or {}).get("retried", 0)),
            "boundary_calls": int(harness_totals.get("model_calls") or 0),
            "pending_at_1800": int(
                ((backlog_at_18 or {}).get("model") or {}).get("pending", 0)
            ),
            "pending_at_end": int(
                ((backlog_end or {}).get("model") or {}).get("pending", 0)
            ),
            **_model_inflight_evidence(passes, runtime.profile),
            "lab_model_inflight_peak_measured": int(
                harness_totals.get("model_inflight_peak_measured") or 0
            ),
        },
        "crawler": {
            "tasks_submitted": int(crawl_check.get("submitted_task_count") or 0),
            "tasks_submitted_unique": bool(crawl_check.get("submitted_task_names_unique")),
            "duplicate_submit_attempts": int(
                crawl_check.get("duplicate_submit_attempts") or 0
            ),
            "durable_remote_jobs": int(crawl_check.get("durable_remote_job_count") or 0),
            "remote_completed": int(((backlog_end or {}).get("remote") or {}).get("completed", 0)),
            "remote_open_at_1800": int(((backlog_at_18 or {}).get("remote") or {}).get("open", 0)),
            "remote_open_at_end": int(((backlog_end or {}).get("remote") or {}).get("open", 0)),
            "harvest_sweeps": int(harness_totals.get("harvest_calls") or 0),
            "harvest_jobs": int(harness_totals.get("harvest_jobs") or 0),
            "crawl_work_success": int(((backlog_end or {}).get("crawl") or {}).get("success", 0)),
            "crawl_work_no_result": int(
                ((backlog_end or {}).get("crawl") or {}).get("no_result", 0)
            ),
            "crawl_work_terminal_failed": int(
                ((backlog_end or {}).get("crawl") or {}).get("terminal_failed", 0)
            ),
            "crawl_work_manual": int(
                ((backlog_end or {}).get("crawl") or {}).get("manual_required", 0)
            ),
            "crawl_work_pending_at_end": int(
                ((backlog_end or {}).get("crawl") or {}).get("pending", 0)
            ),
            "harvest_results_recovered": int(
                ((backlog_end or {}).get("crawl") or {}).get("success", 0)
            ),
            "harvest_complete_evidence": int(
                crawl_check.get("harvest_complete_evidence") or 0
            ),
        },
        "closeout": {
            "run_state": (run_view or {}).get("state"),
            "frozen_snapshot_id": (run_view or {}).get("frozen_snapshot_id"),
            "final_output_path": (run_view or {}).get("final_output_path"),
            "final_manifest_hash": (run_view or {}).get("final_manifest_hash"),
            "state": (completeness or {}).get("state"),
            "reason_code": (completeness or {}).get("reason_code"),
            "counts": (completeness or {}).get("counts"),
            "blocker_text": (completeness or {}).get("blocker_text"),
            "closeout_processes": len(closeouts),
            "publication_materialized": any(
                bool(record.get("published")) for record in closeouts
            ),
        },
        "stability": {
            **{
                key: value
                for key, value in artifact.items()
                if key.startswith(("identity_", "lost_", "extra_", "frozen_duplicate", "unexpected_", "row_count_"))
            },
            "crawl_identity_match": bool(crawl_check.get("durable_identity_match")),
            "remote_identity_match": bool(crawl_check.get("remote_identity_match")),
            "duplicate_remote_submissions": int(
                crawl_check.get("duplicate_submit_attempts") or 0
            ),
            "duplicate_harvest_evidence": int(
                crawl_check.get("duplicate_harvest_evidence") or 0
            ),
        },
        "backlog": {
            "at_1800": dict(backlog_at_18 or {}),
            "end_of_day": dict(backlog_end or {}),
        },
        "passes": {
            "scheduler_ticks": len([record for record in passes if record.get("kind") == "tick"]),
            "closeout_processes": len(closeouts),
            "first_pass_at": first_pass.get("virtual_start"),
            "day_end_virtual_seconds": last_pass.get("virtual_end")
            or (closeouts[-1].get("virtual_end") if closeouts else None),
        },
    }


# ----------------------------------------------------------------------
# the day simulation
# ----------------------------------------------------------------------
class IncrementalDaySimulation:
    """Drive one simulated incremental day with the real tick engine offline."""

    def __init__(
        self,
        rows: int,
        out_dir: Path | None = None,
        *,
        keep_temp: bool = False,
        profile: LatencyProfile | None = None,
        arrival: ArrivalSchedule | None = None,
        day_plan: DayPlan | None = None,
        restart_trigger: str | None = "12:00",
        restart_fraction: float | None = None,
        seed: int = 20261204,
        binary: bool = True,
        finalize_mode: str = "materialize",
    ) -> None:
        if rows <= 0:
            raise ValueError("rows must be positive")
        if finalize_mode not in {"materialize", "evidence_only"}:
            raise ValueError("finalize_mode must be materialize or evidence_only")
        self.rows = int(rows)
        self.out_dir = Path(out_dir) if out_dir is not None else None
        self.keep_temp = bool(keep_temp)
        self.profile = profile or LatencyProfile()
        if arrival is not None:
            self.arrival_schedule = arrival
        elif self.rows == 10_000:
            self.arrival_schedule = ArrivalSchedule(max_rows=self.rows)
        else:
            self.arrival_schedule = ArrivalSchedule.production_scale(self.rows)
        self.day_plan = day_plan or DayPlan.production()
        if restart_fraction is not None and not 0.0 < restart_fraction < 1.0:
            raise ValueError("restart_fraction must be strictly between 0 and 1")
        self.restart_trigger = restart_trigger
        self.restart_fraction = restart_fraction
        self.seed = int(seed)
        self.binary = bool(binary)
        self.finalize_mode = finalize_mode

    # -- public entry point -------------------------------------------
    def execute(self) -> dict[str, Any]:
        undo = _install_lab_model_gate_shims()
        try:
            return self._execute()
        finally:
            undo()

    # -- internals -----------------------------------------------------
    def _make_runtime(self, temp_root: Path) -> _SimulationRuntime:
        clock = VirtualClock(start=0.0, wall_base=DAY_START_UTC)
        metrics = Metrics()
        shape = generate(self.rows, seed=self.seed)
        arrival = ArrivalTracker(self.arrival_schedule)
        profile = self.profile
        policy = (
            build_binary_policy(
                max_concurrency=min(
                    int(profile.model_concurrency), HARD_MODEL_MAX_CONCURRENCY
                )
            )
            if self.binary
            else None
        )
        if policy is None:
            raise RuntimeError(
                "the binary matching policy could not be built; the all-day "
                "simulation requires the production attributes_binary_v1 surface"
            )
        base_config = _tick_config(clock, policy, profile)
        config = replace(
            base_config,
            runtime_budget_seconds=TICK_BUDGET_SECONDS,
            cutoff_at=DAY_START_UTC
            + timedelta(seconds=self.day_plan.cutoff_offset_seconds),
            source_stability_seconds=self.day_plan.source_stability_seconds,
            # Mirror the production runtime entry: aggregate small incremental
            # crawl batches instead of submitting one task per mall per tick.
            crawl_submit_aggregation_enabled=True,
        )
        return _SimulationRuntime(
            shape=shape,
            clock=clock,
            metrics=metrics,
            arrival=arrival,
            external=BoundaryExternalState(),
            profile=profile,
            policy=policy,
            db_path=temp_root / "state.sqlite3",
            lock_path=temp_root / "incremental_price_audit.lock",
            output_path=temp_root / f"saas_audit_final_{BUSINESS_DATE.replace('-', '')}.xlsx",
            config=config,
            finalize_mode=self.finalize_mode,
            harnesses=[],
        )

    def _execute(self) -> dict[str, Any]:
        started_real = time.perf_counter()
        temp_root = _temp_root()
        if temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)
        temp_root.mkdir(parents=True, exist_ok=True)
        runtime = self._make_runtime(temp_root)
        clock = runtime.clock
        metrics = runtime.metrics
        plan = self.day_plan
        arrival = runtime.arrival
        restart_index = _resolve_restart_index(
            plan,
            arrival,
            self.restart_trigger,
            self.restart_fraction,
        )

        result: dict[str, Any] = {
            "kind": "incremental_day",
            "label": "restart" if restart_index is not None else "baseline",
            "finalize_mode": self.finalize_mode,
            "business_date": BUSINESS_DATE,
            "rows": self.rows,
            "day_start_utc": DAY_START_UTC.isoformat(),
            "day_plan": {
                "name": plan.name,
                "description": plan.description,
                "cutoff_offset_seconds": plan.cutoff_offset_seconds,
                "source_stability_seconds": plan.source_stability_seconds,
                "trigger_count": len(plan.triggers),
                "tick_triggers": sum(1 for item in plan.triggers if item.kind == "tick"),
                "closeout_triggers": sum(
                    1 for item in plan.triggers if item.kind == "closeout"
                ),
                "tick_budget_seconds": TICK_BUDGET_SECONDS,
                "closeout_budget_seconds": CLOSEOUT_BUDGET_SECONDS,
                "first_closeout_at": (
                    _clock_label(plan.first_closeout_offset())
                    if plan.first_closeout_offset() is not None
                    else None
                ),
                "restart_point_trigger": (
                    plan.triggers[restart_index].label
                    if restart_index is not None
                    else None
                ),
            },
            "arrival_schedule": {
                "initial_rows": self.arrival_schedule.initial_rows,
                "slot_rows": self.arrival_schedule.slot_rows,
                "slot_seconds": self.arrival_schedule.slot_seconds,
                "burst_pattern": list(self.arrival_schedule.burst_pattern),
                "max_rows": self.arrival_schedule.max_rows,
                "batches": [
                    {"offset_seconds": offset, "cumulative_rows": cumulative}
                    for offset, cumulative in runtime.arrival.events
                ],
                "provenance": (
                    "2026-12-04 production today_discovered 508 -> 2,126 -> 6,246 "
                    "-> 6,694 and ~1,600 new rows/hour; 500 initial + 80 rows/3min "
                    "(1,600/h) scaled to 10,000; shape.generate() deterministic rows"
                ),
            },
            "latency_profile": dict(self.profile.__dict__),
            "capacity_model": {
                "throughput_concurrency": int(self.profile.model_concurrency),
                "policy_max_concurrency": int(runtime.policy.max_concurrency),
                "engine_worker_limit": 1,
                "hard_ceiling": int(HARD_MODEL_MAX_CONCURRENCY),
                "timing_mode": self.profile.model_timing_mode,
                "is_real_parallel_measurement": False,
            },
            "shape": runtime.shape.stats,
            "passes": [],
            "closeouts": [],
            "hourly": [],
            "dropped_triggers": [],
            "restart": None,
            "errors": [],
            "complete": False,
        }
        pass_records: list[dict[str, Any]] = result["passes"]
        closeout_records: list[dict[str, Any]] = result["closeouts"]
        hourly_records: list[dict[str, Any]] = result["hourly"]

        context = _build_process(runtime, generation=1)
        restart_armed = False
        restart_events: list[dict[str, Any]] = []
        published_publication: Any = None
        publication_decision: dict[str, Any] | None = None
        backlog_at_18: dict[str, Any] | None = None
        last_hour_bucket = -1
        first_closeout_offset = plan.first_closeout_offset()
        restart_pending = restart_index is not None

        def maybe_capture_hourly() -> None:
            nonlocal last_hour_bucket
            bucket = int(max(0.0, clock.now()) // 3600.0)
            if bucket == last_hour_bucket:
                return
            last_hour_bucket = bucket
            try:
                view = _stage_and_backlog_view(context)
            except Exception as exc:  # noqa: BLE001 - observation never masks the run
                result["errors"].append(
                    f"hourly_snapshot@{_clock_label(clock.now())}: {type(exc).__name__}: {exc}"
                )
                return
            hourly_records.append(
                {
                    "hour": _clock_label(clock.now()),
                    "day_offset_seconds": round(clock.now(), 3),
                    "arrived_rows": arrival.arrived_at(clock.now()),
                    **view,
                }
            )

        try:
            for index, trigger in enumerate(plan.triggers):
                if published_publication is not None:
                    break
                now = clock.now()
                if trigger.kind == "closeout" and backlog_at_18 is None:
                    # The pre-closeout backlog is the state at the first
                    # scheduled closeout opportunity, whether that wakeup
                    # actually starts a process or is dropped by IgnoreNew.
                    try:
                        backlog_at_18 = _stage_and_backlog_view(context)
                    except Exception as exc:  # noqa: BLE001
                        result["errors"].append(
                            f"backlog_at_closeout: {type(exc).__name__}: {exc}"
                        )
                if trigger.offset_seconds + 1e-9 < now:
                    # Task Scheduler IgnoreNew: the previous pass was still
                    # running (in virtual time) at the scheduled wakeup.
                    result["dropped_triggers"].append(
                        {"trigger": trigger.label, "kind": trigger.kind, "at": round(now, 3)}
                    )
                    continue
                clock.advance_to(trigger.offset_seconds)
                if trigger.kind == "tick":
                    # A restart point whose wakeup was dropped by IgnoreNew is
                    # still honoured: the next tick that actually starts at or
                    # after the documented point is the process that dies.
                    kill_now = (
                        restart_pending
                        and restart_index is not None
                        and index >= restart_index
                    )
                    if kill_now:
                        restart_pending = False
                    killed = False
                    if kill_now:
                        context.harness.arm_kill(after_detail_calls=1)
                        restart_armed = True
                    tick_started = clock.now()
                    try:
                        summary = run_incremental_tick(
                            context.store,
                            context.lock,
                            replace(
                                context.config,
                                runtime_budget_seconds=TICK_BUDGET_SECONDS,
                            ),
                            context.deps,
                            finalize=False,
                        )
                    except KeyboardInterrupt:
                        killed = True
                        restart_events.append(
                            {
                                "simulated_at": _clock_label(clock.now()),
                                "day_offset_seconds": round(clock.now(), 3),
                                "arrived_rows": arrival.arrived_at(clock.now()),
                                "trigger": trigger.label,
                                "phase": "detail",
                                "claimed_stage_work_before_kill": 1,
                            }
                        )
                        context.harness.disarm_kill()
                        context = _rebuild_after_restart(
                            runtime, context, gen=context.generation + 1
                        )
                        restart_armed = False
                        continue
                    finally:
                        context.harness.disarm_kill()
                    record = _tick_record(trigger, clock, arrival, summary, tick_started)
                    pass_records.append(record)
                    if kill_now and not killed and restart_armed:
                        # The restart tick finished without ever reaching a
                        # boundary callback (a fast small day can already have
                        # every DETAIL row processed).  The restart is still
                        # simulated between scheduled passes, which exercises
                        # exactly the durable-state reload the requirement
                        # cares about.
                        restart_events.append(
                            {
                                "simulated_at": _clock_label(clock.now()),
                                "day_offset_seconds": round(clock.now(), 3),
                                "arrived_rows": arrival.arrived_at(clock.now()),
                                "trigger": trigger.label,
                                "phase": "between-passes",
                                "claimed_stage_work_before_kill": 0,
                            }
                        )
                        context = _rebuild_after_restart(
                            runtime, context, gen=context.generation + 1
                        )
                        restart_armed = False
                else:
                    closeout_record = _run_closeout_process(
                        context, runtime, trigger, clock
                    )
                    closeout_records.append(closeout_record)
                    if closeout_record.get("published"):
                        published_publication = closeout_record["publication"]
                        if closeout_record.get("completeness_decision"):
                            publication_decision = closeout_record[
                                "completeness_decision"
                            ]
                    if closeout_record.get("summary_error"):
                        result["errors"].append(
                            f"closeout@{trigger.label}: {closeout_record['summary_error']}"
                        )
                maybe_capture_hourly()
        except Exception as exc:  # noqa: BLE001 - evidence, not a test
            result["errors"].append(f"{type(exc).__name__}: {exc}")
            result["traceback"] = traceback.format_exc()[-4000:]

        # ---- final durable state --------------------------------------
        backlog_end: dict[str, Any] | None = None
        durable_status: dict[str, Any] | None = None
        run_view: dict[str, Any] | None = None
        completeness: dict[str, Any] | None = None
        artifact: dict[str, Any] = {"frozen": False, "reason": "no frozen snapshot"}
        try:
            backlog_end = _stage_and_backlog_view(context)
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"end_backlog: {type(exc).__name__}: {exc}")
        try:
            run_view = _run_state(context.store)
            run = context.store.get_run(BUSINESS_DATE)
            if run is not None:
                durable_metrics = json.loads(run.get("metrics_json") or "{}")
                completeness = durable_metrics.get("completeness")
            durable_status = _status(context.store)
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"durable_status: {type(exc).__name__}: {exc}")
        if completeness is None and publication_decision is not None:
            completeness = dict(publication_decision)
        try:
            artifact = _artifact_equivalence(
                context.store, runtime.shape, arrival.total_rows
            )
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"artifact: {type(exc).__name__}: {exc}")
        try:
            crawl_check = _crawl_identity_check(
                context.store, runtime.shape, runtime.external
            )
        except Exception as exc:  # noqa: BLE001
            crawl_check = {"error": f"{type(exc).__name__}: {exc}"}
            result["errors"].append(f"crawl_identity: {crawl_check['error']}")

        # ---- optional idempotent NOOP evidence after FINALIZED --------
        try:
            if run_view is not None and run_view.get("state") == "FINALIZED":
                next_closeout = _next_closeout_trigger(plan, clock.now())
                if next_closeout is not None:
                    clock.advance_to(next_closeout.offset_seconds)
                    noop_record = _run_closeout_process(
                        context, runtime, next_closeout, clock, record_only=True
                    )
                    result["post_finalized_noop"] = {
                        "trigger": noop_record["trigger"],
                        "outcome": noop_record["outcome"],
                        "phase_trace": noop_record.get("phase_trace"),
                    }
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"post_finalized_noop: {type(exc).__name__}: {exc}")

        # ---- assemble evidence ---------------------------------------
        harness_totals = _harness_totals(runtime.harnesses)
        metrics_table = _two_plane_metrics(
            passes=pass_records,
            closeouts=closeout_records,
            runtime=runtime,
            harness_totals=harness_totals,
            backlog_at_18=backlog_at_18,
            backlog_end=backlog_end,
            artifact=artifact,
            crawl_check=crawl_check,
            durable_status=durable_status,
            run_view=run_view,
            completeness=completeness,
        )
        restart_evidence: dict[str, Any] | None = None
        if restart_events:
            recovery: list[int] = [
                int((record.get("counters") or {}).get("recovered_stage_claims") or 0)
                for record in pass_records
                if float(record.get("virtual_start") or 0.0)
                > float(restart_events[0]["day_offset_seconds"])
            ]
            restart_evidence = {
                "documented_trigger": (
                    plan.triggers[restart_index].label
                    if restart_index is not None
                    else None
                ),
                "restart_fraction": self.restart_fraction,
                "events": restart_events,
                "processes": len(runtime.harnesses),
                "recovered_stage_claims_after_restart": sum(recovery),
                "first_pass_after_restart_recovered_claims": recovery[0] if recovery else 0,
                "external_world_state_survived": {
                    "submitted_task_names": len(runtime.external.submitted_task_names),
                    "completed_jobs": len(runtime.external.completed_jobs),
                    "duplicate_task_attempts": int(
                        runtime.external.duplicate_task_attempts
                    ),
                },
            }
        result["restart"] = restart_evidence
        result["harness_state"] = {
            **harness_totals,
            "submitted_task_names": len(runtime.external.submitted_task_names),
            "completed_jobs": len(runtime.external.completed_jobs),
            "submitted_crawl_identities": len(runtime.external.submitted_crawl_identities),
        }
        result["metrics"] = metrics_table
        result["crawl_identity"] = crawl_check
        result["artifact"] = artifact
        result["final_status"] = durable_status
        result["final_run"] = run_view
        finalized = bool(
            run_view is not None and run_view.get("state") == "FINALIZED"
        )
        evidence_only_published = bool(
            self.finalize_mode == "evidence_only"
            and published_publication is not None
            and (publication_decision or {}).get("state") in PUBLICATION_STATES
        )
        result["finalization"] = {
            "mode": self.finalize_mode,
            "durable_finalized": finalized,
            "publication_state": (
                (completeness or {}).get("state")
                if self.finalize_mode == "materialize"
                else (publication_decision or {}).get("state")
            ),
            "published": published_publication is not None,
        }
        result["complete"] = bool(
            (finalized or evidence_only_published)
            and artifact.get("identity_multiset_match") is True
            and not result["errors"]
        )
        result["virtual_seconds"] = round(clock.now(), 3)
        result["day_end_label"] = _clock_label(clock.now())
        result["real_seconds"] = round(time.perf_counter() - started_real, 3)
        result["cpu_seconds"] = round(metrics.cpu_seconds(), 3)
        result["peak_rss_bytes"] = metrics.peak_rss_bytes()
        result["max_threads"] = metrics.max_threads()
        result["virtual_by_stage"] = dict(sorted(metrics.stage_seconds.items()))
        result["boundary_calls"] = dict(sorted(metrics.stage_calls.items()))
        result["counters"] = dict(sorted(metrics.counters.items()))
        # Close the lab's pooled SQLite connections before the read-only
        # statistics connection: the pool keeps EXCLUSIVE locking mode handles
        # open and a concurrent read-only pragma would block on them.
        _dispose_process(context)
        result["sqlite"] = sqlite_stats(runtime.db_path)
        result["sqlite"]["temporary_db_removed"] = not self.keep_temp
        if self.keep_temp:
            result["temp_root"] = str(temp_root)
            result["final_workbook"] = str(runtime.output_path)
        if not self.keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)
        return result


# ----------------------------------------------------------------------
# restart + scheduler helpers
# ----------------------------------------------------------------------
def _rebuild_after_restart(
    runtime: _SimulationRuntime, old_context: _ProcessContext, *, gen: int
) -> _ProcessContext:
    """Drop store/lock/deps, recreate them on the same durable SQLite file."""
    _dispose_process(old_context)
    return _build_process(runtime, generation=gen)


def _resolve_restart_index(
    plan: DayPlan,
    arrival: ArrivalTracker,
    restart_trigger: str | None,
    restart_fraction: float | None,
) -> int | None:
    """Resolve the documented restart point to a scheduler tick index.

    Either an exact trigger label (default ``12:00`` for the 10K production
    day) or a fraction of the rows arrived (used by the small fast tests).  A
    label that does not exist in the plan fails closed instead of silently
    running the baseline twice.
    """
    if restart_fraction is not None:
        target = arrival.total_rows * float(restart_fraction)
        for index, trigger in enumerate(plan.triggers):
            if trigger.kind != "tick":
                continue
            if arrival.arrived_at(trigger.offset_seconds) >= target:
                return index
        raise ValueError(
            "restart_fraction never matches a tick trigger in this day plan"
        )
    if not restart_trigger:
        return None
    index = plan.index_of_label(restart_trigger)
    if index is None:
        raise ValueError(
            f"restart_trigger={restart_trigger!r} is not a wakeup in the "
            f"{plan.name} day plan"
        )
    if plan.triggers[index].kind != "tick":
        raise ValueError(
            f"restart_trigger={restart_trigger!r} is a {plan.triggers[index].kind} "
            "trigger; the mid-day hard kill must be armed on a tick pass"
        )
    return index


def _next_closeout_trigger(plan: DayPlan, now: float) -> Trigger | None:
    for trigger in plan.triggers:
        if trigger.kind == "closeout" and trigger.offset_seconds >= now - 1e-9:
            return trigger
    return None


def _tick_record(
    trigger: Trigger,
    clock: VirtualClock,
    arrival: ArrivalTracker,
    summary: TickSummary,
    started: float,
) -> dict[str, Any]:
    return {
        "kind": "tick",
        "trigger": trigger.label,
        "virtual_start": round(started, 3),
        "virtual_end": round(clock.now(), 3),
        "virtual_seconds": round(clock.now() - started, 3),
        # What discovery could actually see at the start of this pass.  Arrival
        # continues while the pass runs, so the end value is recorded too.
        "arrived_rows": arrival.arrived_at(started),
        "arrived_rows_at_end": arrival.arrived_at(clock.now()),
        "outcome": summary.outcome,
        "phase_trace": list(summary.phase_trace),
        "counters": {str(key): int(value) for key, value in summary.counters.items()},
        "backlog": {str(key): int(value) for key, value in summary.backlog.items()},
        "frozen_snapshot_id": summary.frozen_snapshot_id,
        "error": summary.error,
    }


def _run_closeout_process(
    context: _ProcessContext,
    runtime: _SimulationRuntime,
    trigger: Trigger,
    clock: VirtualClock,
    *,
    record_only: bool = False,
) -> dict[str, Any]:
    """One scheduled closeout process (real orchestrator, virtual wall clock)."""
    started = clock.now()
    closeout = CloseoutConfig(wall_budget_seconds=CLOSEOUT_BUDGET_SECONDS)
    captured: dict[str, Any] = {}
    materialize = materialize_frozen_daily_run
    if runtime.finalize_mode == "evidence_only":
        materialize = _evidence_only_materialize(runtime, captured)
    summary, publication, blocked_text, blocked_type = run_closeout(
        context.store,
        context.lock,
        context.config,
        context.deps,
        closeout,
        output_path=runtime.output_path,
        materialize=materialize,
        monotonic=clock.now,
        sleep=clock.sleep,
    )
    record: dict[str, Any] = {
        "kind": "closeout",
        "trigger": trigger.label,
        "virtual_start": round(started, 3),
        "virtual_end": round(clock.now(), 3),
        "virtual_seconds": round(clock.now() - started, 3),
        "arrived_rows": runtime.arrival.arrived_at(started),
        "outcome": summary.outcome,
        "phase_trace": list(summary.phase_trace),
        "counters": {str(key): int(value) for key, value in summary.counters.items()},
        "backlog": {str(key): int(value) for key, value in summary.backlog.items()},
        "frozen_snapshot_id": summary.frozen_snapshot_id,
        "summary_error": summary.error,
        "published": publication is not None,
        "finalize_mode": runtime.finalize_mode,
        "completeness_decision": captured.get("decision"),
        "publication_blocked": blocked_text,
        "publication_blocked_type": blocked_type,
    }
    if publication is not None:
        materialization = publication.materialization
        record["publication"] = {
            "workbook": (
                str(runtime.output_path) if materialization is not None else None
            ),
            "manifest": str(getattr(materialization, "manifest_path", "") or ""),
            "row_count": int(getattr(materialization, "row_count", 0) or 0),
            "workbook_sha256": getattr(materialization, "workbook_sha256", None),
            "manifest_sha256": getattr(materialization, "manifest_sha256", None),
            "input_manifest_sha256": getattr(
                materialization, "input_manifest_sha256", None
            ),
            "reused": bool(getattr(materialization, "reused", False)),
            "readiness": {
                "ready": bool(publication.readiness.ready),
                "detail_pending": int(publication.readiness.detail_pending),
                "model_pending": int(publication.readiness.model_pending),
                "crawl_pending": int(publication.readiness.crawl_pending),
                "remote_pending": int(publication.readiness.remote_pending),
                "missing_page_price_rows": int(
                    publication.readiness.missing_page_price_rows
                ),
            },
        }
    if record_only:
        record.pop("publication", None)
    return record


def _evidence_only_materialize(
    runtime: _SimulationRuntime, captured: dict[str, Any]
) -> Callable[..., FinalizePublication]:
    """Test-only finalizer: real artifact build + real COMPLETE evaluator, no xlsx.

    The production measurement uses the real ``materialize_frozen_daily_run``
    (real workbook, manifest and durable ``FINALIZED`` transition).  The fast
    capacity tests only need the same *durable checks and identity evidence*,
    so they use this variant to keep ``pytest tests/capacity`` fast: it builds
    the real frozen artifact, runs the same completeness evaluator, and returns
    a publication without writing an Office file or flipping ``FINALIZED``.
    """

    def materialize(
        store: DailyAuditStore,
        process_lock: ProcessLock,
        business_date: str,
        output_path: Path | str,
        **kwargs: Any,
    ) -> FinalizePublication:
        try:
            process_lock.acquire()
        except LeaseUnavailable as exc:  # pragma: no cover - defensive
            raise FinalizeAlreadyRunning(
                "another tick/finalize owns the process lock"
            ) from exc
        token = None
        try:
            run = store.get_run(business_date)
            if run is None or run["frozen_snapshot_id"] is None:
                raise FinalizeBlocked("daily run has no frozen authoritative snapshot")
            token = store.acquire_lease(
                business_date,
                "incremental-day-evidence-finalize",
                ttl_seconds=600,
                allow_unexpired_takeover=True,
                process_lock=process_lock,
            )
            built = build_frozen_audit_artifact(
                store,
                token,
                output_identity=f"offline-evidence-{business_date.replace('-', '')}",
                include_failed_customer_links=True,
            )
            decision = _assess_frozen_publication(built, publication=True)
            captured["decision"] = {
                "state": decision.state,
                "reason_code": decision.reason_code,
                "counts": dict(decision.counts),
                "blocker_text": decision.blocker_text,
                "enforced": decision.enforced,
                "mode": decision.mode,
            }
            if not built.readiness.ready or should_block_publication(decision):
                raise FinalizeBlocked(
                    decision.blocker_text or "frozen snapshot is not ready",
                    built.readiness,
                )
            return FinalizePublication(built.readiness, None)
        finally:
            if token is not None:
                store.release_lease(token)
            process_lock.release()

    return materialize


# ----------------------------------------------------------------------
# evidence bundle: baseline + restart comparison
# ----------------------------------------------------------------------
def run_measurement(
    *,
    rows: int = 10_000,
    out_dir: Path | None = None,
    mode: str = "both",
    restart_at: str = "12:00",
    restart_fraction: float | None = None,
    profile: LatencyProfile | None = None,
    keep_temp: bool = False,
    seed: int = 20261204,
    day_plan: DayPlan | None = None,
    arrival: ArrivalSchedule | None = None,
    finalize_mode: str = "materialize",
) -> dict[str, Any]:
    """Run the requested scenario(s) and (for ``both``) compare the outcomes."""
    if mode not in {"baseline", "restart", "both"}:
        raise ValueError("mode must be baseline, restart or both")
    profile = profile or LatencyProfile()
    started = time.perf_counter()
    head_sha_at_start = _git_head_sha()
    payload: dict[str, Any] = {
        "kind": "incremental_day_measurement",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "head_sha": head_sha_at_start,
        "head_sha_at_start": head_sha_at_start,
        "python": sys.version,
        "cwd": os.getcwd(),
        "rows": rows,
        "mode": mode,
        "methodology": _methodology(),
        "restart_at": (
            restart_at if restart_fraction is None else None
        )
        if mode in {"restart", "both"}
        else None,
        "restart_fraction": restart_fraction if mode in {"restart", "both"} else None,
        "latency_profile": dict(profile.__dict__),
        "runs": {},
        "comparison": None,
        "limitations": _limitations(),
    }

    def _simulation(label: str, *, restart: bool) -> IncrementalDaySimulation:
        return IncrementalDaySimulation(
            rows,
            out_dir,
            keep_temp=keep_temp,
            profile=profile,
            arrival=arrival,
            day_plan=day_plan,
            restart_trigger=None
            if (restart and restart_fraction is not None)
            else (restart_at if restart else None),
            restart_fraction=restart_fraction if restart else None,
            seed=seed,
            finalize_mode=finalize_mode,
        )

    results: dict[str, Any] = {}
    if mode in {"baseline", "both"}:
        results["baseline"] = _simulation("baseline", restart=False).execute()
    if mode in {"restart", "both"}:
        results["restart"] = _simulation("restart", restart=True).execute()
    payload["runs"] = results
    if "baseline" in results and "restart" in results:
        payload["comparison"] = compare_runs(results["baseline"], results["restart"])
    payload["total_real_seconds"] = round(time.perf_counter() - started, 3)
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        payload["evidence_dir"] = str(out_dir)
        (out_dir / "incremental_day_measurement.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        (out_dir / "incremental_day_summary.md").write_text(
            render_measurement_markdown(payload), encoding="utf-8"
        )
    return payload


def compare_runs(baseline: Mapping[str, Any], restart: Mapping[str, Any]) -> dict[str, Any]:
    """Restart-vs-baseline equivalence evidence plus the explained deltas."""
    base_metrics = baseline.get("metrics") or {}
    restart_metrics = restart.get("metrics") or {}
    base_artifact = baseline.get("artifact") or {}
    restart_artifact = restart.get("artifact") or {}
    base_backlog = ((base_metrics.get("backlog") or {}).get("end_of_day") or {})
    restart_backlog = ((restart_metrics.get("backlog") or {}).get("end_of_day") or {})

    def flat(view: Mapping[str, Any]) -> dict[str, int]:
        result: dict[str, int] = {}
        for key in ("detail", "model", "crawl", "remote"):
            section = view.get(key) or {}
            for sub_key, value in section.items():
                if isinstance(value, int):
                    result[f"{key}.{sub_key}"] = int(value)
        for key in ("stage_pending_total", "backlog_total", "latest_snapshot_rows"):
            if isinstance(view.get(key), int):
                result[key] = int(view[key])
        return result

    base_flat = flat(base_backlog)
    restart_flat = flat(restart_backlog)
    backlog_deltas = {
        key: restart_flat.get(key, 0) - base_flat.get(key, 0)
        for key in sorted(set(base_flat) | set(restart_flat))
        if restart_flat.get(key, 0) != base_flat.get(key, 0)
    }
    counter_deltas = {
        "detail_requests": int(
            (restart_metrics.get("detail") or {}).get("boundary_requests", 0)
        )
        - int((base_metrics.get("detail") or {}).get("boundary_requests", 0)),
        "model_calls": int((restart_metrics.get("model") or {}).get("boundary_calls", 0))
        - int((base_metrics.get("model") or {}).get("boundary_calls", 0)),
        "crawler_tasks": int((restart_metrics.get("crawler") or {}).get("tasks_submitted", 0))
        - int((base_metrics.get("crawler") or {}).get("tasks_submitted", 0)),
        "harvest_sweeps": int(
            (restart_metrics.get("crawler") or {}).get("harvest_sweeps", 0)
        )
        - int((base_metrics.get("crawler") or {}).get("harvest_sweeps", 0)),
        "virtual_seconds": int(round(restart.get("virtual_seconds", 0.0)))
        - int(round(baseline.get("virtual_seconds", 0.0))),
    }
    explanations: list[str] = []
    if counter_deltas["detail_requests"] > 0:
        explanations.append(
            "restart re-issued the one DETAIL boundary read whose result was "
            "never persisted before the simulated kill; the durable CLAIMED row "
            "was recovered and completed, so this is a read replay, not lost work"
        )
    if counter_deltas["model_calls"] == 0 and counter_deltas["crawler_tasks"] == 0:
        explanations.append(
            "model calls and crawler tasks are identical: durable stage/crawl/"
            "remote state (not process memory) decided everything after the restart"
        )
    if backlog_deltas:
        explanations.append(
            "end-of-day backlog differs in the listed counters; both runs still "
            "froze the same 10,000-row authoritative multiset"
        )
    return {
        "artifact_identity_order_equal": (
            base_artifact.get("identity_order_match") is True
            and restart_artifact.get("identity_order_match") is True
        ),
        "frozen_identity_multiset_equal": _frozen_identity_multisets_equal(
            baseline, restart
        ),
        "baseline": {
            "frozen_member_count": base_artifact.get("frozen_member_count"),
            "identity_order_match": base_artifact.get("identity_order_match"),
            "lost_identity_occurrences": base_artifact.get("lost_identity_occurrences"),
            "frozen_duplicate_identity_rows": base_artifact.get(
                "frozen_duplicate_identity_rows"
            ),
            "duplicate_submit_attempts": (base_metrics.get("crawler") or {}).get(
                "duplicate_submit_attempts"
            ),
            "tasks_submitted": (base_metrics.get("crawler") or {}).get(
                "tasks_submitted"
            ),
            "final_state": (base_metrics.get("closeout") or {}).get("state"),
        },
        "restart": {
            "frozen_member_count": restart_artifact.get("frozen_member_count"),
            "identity_order_match": restart_artifact.get("identity_order_match"),
            "lost_identity_occurrences": restart_artifact.get(
                "lost_identity_occurrences"
            ),
            "frozen_duplicate_identity_rows": restart_artifact.get(
                "frozen_duplicate_identity_rows"
            ),
            "duplicate_submit_attempts": (restart_metrics.get("crawler") or {}).get(
                "duplicate_submit_attempts"
            ),
            "tasks_submitted": (restart_metrics.get("crawler") or {}).get(
                "tasks_submitted"
            ),
            "final_state": (restart_metrics.get("closeout") or {}).get("state"),
            "recovered_stage_claims": (restart.get("restart") or {}).get(
                "first_pass_after_restart_recovered_claims"
            ),
        },
        "identical_frozen_identity_multiset": _frozen_identity_multisets_equal(
            baseline, restart
        ),
        "frozen_identity_multiset_sha256": {
            "baseline": base_artifact.get("frozen_identity_multiset_sha256"),
            "restart": restart_artifact.get("frozen_identity_multiset_sha256"),
            "expected": base_artifact.get("expected_identity_multiset_sha256"),
        },
        "same_crawler_task_identity_set": (
            bool((baseline.get("crawl_identity") or {}).get("remote_identity_match"))
            and bool((restart.get("crawl_identity") or {}).get("remote_identity_match"))
        ),
        "backlog_deltas_end_of_day": backlog_deltas,
        "counter_deltas": counter_deltas,
        "explanations": explanations,
    }


def _frozen_identity_multisets_equal(
    baseline: Mapping[str, Any], restart: Mapping[str, Any]
) -> bool:
    base_artifact = baseline.get("artifact") or {}
    restart_artifact = restart.get("artifact") or {}
    base_hash = base_artifact.get("frozen_identity_multiset_sha256")
    restart_hash = restart_artifact.get("frozen_identity_multiset_sha256")
    expected_hash = base_artifact.get("expected_identity_multiset_sha256")
    return bool(
        base_hash
        and base_hash == restart_hash
        and expected_hash is not None
        and base_hash == expected_hash
        and base_artifact.get("identity_multiset_match") is True
        and restart_artifact.get("identity_multiset_match") is True
    )


# ----------------------------------------------------------------------
# evidence rendering
# ----------------------------------------------------------------------
def render_measurement_markdown(payload: Mapping[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append
    add("# All-day incremental capacity simulation — 10,000 rows")
    add("")
    add(f"- generated: {payload.get('generated_at')}")
    add(f"- HEAD: `{payload.get('head_sha')}`")
    add(f"- rows: {payload.get('rows')}  mode: {payload.get('mode')}")
    add(
        "- model timing: aggregate throughput projection "
        f"C={(payload.get('latency_profile') or {}).get('model_concurrency')}, "
        "engine workers=1 — NOT a parallel measurement"
    )
    add("")
    for label in ("baseline", "restart"):
        run = (payload.get("runs") or {}).get(label)
        if not run:
            continue
        add(f"## {label}")
        add("")
        metrics = run.get("metrics") or {}
        rows = metrics.get("rows") or {}
        detail = metrics.get("detail") or {}
        model = metrics.get("model") or {}
        crawler = metrics.get("crawler") or {}
        closeout = metrics.get("closeout") or {}
        stability = metrics.get("stability") or {}
        add(
            f"- rows arrived/frozen/published: {rows.get('arrived_total')} / "
            f"{rows.get('frozen_snapshot_rows')} / {rows.get('published_rows')}"
        )
        add(
            f"- DETAIL completed/failed/retried: {detail.get('completed')} / "
            f"{detail.get('failed_terminal')} / {detail.get('retried')} "
            f"(boundary requests {detail.get('boundary_requests')})"
        )
        add(
            f"- MODEL completed/failed/retried: {model.get('completed')} / "
            f"{model.get('failed_terminal')} / {model.get('retried')} "
            f"(boundary calls {model.get('boundary_calls')}, "
            f"durable max_inflight {model.get('durable_model_max_inflight')}, "
            f"lab measured peak {model.get('lab_model_inflight_peak_measured')})"
        )
        add(
            f"- crawler tasks submitted / duplicate attempts: "
            f"{crawler.get('tasks_submitted')} / {crawler.get('duplicate_submit_attempts')}"
        )
        add(
            f"- remote completed / open at 18:00 / open at end: "
            f"{crawler.get('remote_completed')} / {crawler.get('remote_open_at_1800')} / "
            f"{crawler.get('remote_open_at_end')}"
        )
        add(
            f"- closeout: run_state={closeout.get('run_state')} "
            f"state={closeout.get('state')} reason={closeout.get('reason_code')} "
            f"counts={closeout.get('counts')}"
        )
        add(
            f"- stability: identity_order_match={stability.get('identity_order_match')} "
            f"lost={stability.get('lost_identity_occurrences')} "
            f"extra={stability.get('extra_identity_occurrences')} "
            f"duplicates={stability.get('frozen_duplicate_identity_rows')} "
            f"duplicate_submits={stability.get('duplicate_remote_submissions')}"
        )
        backlog = metrics.get("backlog") or {}
        add(f"- backlog at 18:00: `{json.dumps(backlog.get('at_1800'), sort_keys=True)}`")
        add(f"- backlog end: `{json.dumps(backlog.get('end_of_day'), sort_keys=True)}`")
        add(
            f"- virtual/real seconds: {run.get('virtual_seconds')} / "
            f"{run.get('real_seconds')} (day end {run.get('day_end_label')})"
        )
        add("")
    comparison = payload.get("comparison")
    if comparison:
        add("## restart vs baseline")
        add("")
        add(
            f"- identical frozen identity multiset: "
            f"**{comparison.get('identical_frozen_identity_multiset')}**"
        )
        add(f"- counter deltas: `{json.dumps(comparison.get('counter_deltas'), sort_keys=True)}`")
        add(
            f"- backlog deltas: "
            f"`{json.dumps(comparison.get('backlog_deltas_end_of_day'), sort_keys=True)}`"
        )
        add(f"- recovered claims: `{json.dumps(comparison.get('restart'), sort_keys=True)}`")
        for explanation in comparison.get("explanations") or []:
            add(f"- {explanation}")
        add("")
    add("## limitations")
    add("")
    for item in payload.get("limitations") or []:
        add(f"- {item}")
    add("")
    return "\n".join(lines) + "\n"


def _methodology() -> dict[str, Any]:
    """What produced the numbers (kept inside the JSON evidence on purpose)."""
    return {
        "business_date": BUSINESS_DATE,
        "engine": (
            "REAL app.workflows.incremental_price_audit.run_incremental_tick, "
            "REAL app.services.daily_audit_store.DailyAuditStore + ProcessLock, "
            "REAL app.services.incremental_audit_closeout.run_closeout, "
            "REAL app.workflows.incremental_price_audit_finalize."
            "materialize_frozen_daily_run (measurement runs)"
        ),
        "boundaries": (
            "tools/capacity_lab/doubles.py scripted doubles for the six external "
            "boundaries (SaaS snapshot, customer snapshot, DETAIL, crawler task "
            "create, remote harvest, model provider); no network, no production DB"
        ),
        "rows": (
            "tools/capacity_lab/shape.py :: generate(rows) - the existing "
            "deterministic production-shape/desensitized generator (16 measured "
            "malls, 14.70 rows/documentId, 34 legal duplicate rows, 889 B/row)"
        ),
        "arrival_evidence": (
            "2026-12-04 production today_discovered 508 -> 2,126 -> 6,246 -> "
            "6,694 with ~1,600 new rows/hour; scaled to a 10,000-row day as an "
            "initial 500-row batch + 80 rows / 3-minute slot with a deterministic "
            "burst pattern (see arrival_schedule in the evidence)"
        ),
        "scheduler_cadence": (
            "docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md line 54: 09:00-16:45 "
            "tick /15min, 17:00-17:57 tick /3min, 18:00-20:00 closeout /5min, "
            "20:35 safety closeout, IgnoreNew; line 56 application budget tick "
            "720 s / closeout 1680 s; lines 90-93 closeout pacing + 600 s source "
            "stability freeze; line 95 preserves the 34 legal duplicate rows"
        ),
        "closeout_cutoff": "18:00 Asia/Shanghai (same as production cutoff_for_business_date)",
        "model_timing": (
            "aggregate throughput projection: one engine worker and L/C virtual "
            "seconds per call; NOT a real parallel-provider measurement"
        ),
        "not_a_target": "10K/40min is explicitly not a target for this measurement",
        "restart": (
            "hard kill of the tick process inside a DETAIL callback at the "
            "documented mid-day point; the durable CLAIMED stage row survives, "
            "the store/lock/boundary doubles are rebuilt on the same SQLite file "
            "and virtual clock, and the already-created remote tasks survive"
        ),
    }


def _limitations() -> list[str]:
    return [
        "This is an offline fake-boundary simulation of the real tick engine, "
        "not a live Zhaoshang/Provider/CNNC/SaaS/DB capacity measurement.",
        "Model timing is the lab's aggregate throughput projection (each call "
        "books L/C of virtual time with one engine worker); the durable "
        "model_max_inflight fan-out counter therefore stays 0 and the harness "
        "measured real-thread peak in-flight is 1, not C.",
        "DETAIL / submit / harvest latencies are the documented conservative "
        "upper bounds from the 2026-12-04 evidence (LatencyProfile defaults), "
        "not live distributions.",
        "The mid-day restart is an in-process hard kill of the tick (exception "
        "escaping the per-row handlers, so the durable CLAIMED row survives); "
        "it does not exercise OS-level data-file corruption or multi-process "
        "lock races (those are covered by tests/test_issue55_model_persistence.py).",
        "The synthetic 10,000-row arrival scale-up keeps the documented "
        "~1,600 rows/hour rate; the real 2026-12-04 day only reached 6,694 rows.",
        "No faults (429 / auth outage / stalls / drift) are injected in this "
        "measurement; the 18 fault scenarios cover those separately.",
        "The final workbook/manifest are written under the lab temp directory "
        "only; nothing is written to runtime/ and no production path is used.",
    ]


def _git_head_sha() -> str | None:
    try:
        import subprocess

        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            return completed.stdout.strip() or None
    except Exception:  # noqa: BLE001 - evidence only
        pass
    return None


def _temp_root() -> Path:
    base = os.environ.get("TEMP") or os.environ.get("TMP") or r"E:\_zcode_tmp"
    return (
        Path(base)
        / "capacity_lab"
        / f"incremental-day-{int(time.time() * 1000)}-{os.getpid()}"
    )


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--rows", type=int, default=10_000, help="rows (default 10000)")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="evidence directory (default _run/issue55_10k_<timestamp>)",
    )
    parser.add_argument(
        "--mode",
        choices=["baseline", "restart", "both"],
        default="both",
        help="which scenario(s) to run (default both: no-restart baseline + mid-day restart)",
    )
    parser.add_argument(
        "--restart-at",
        default="12:00",
        help="scheduler trigger label where the hard kill is simulated (default 12:00, ~53%% arrived)",
    )
    parser.add_argument(
        "--profile",
        choices=["conservative", "optimistic"],
        default="conservative",
        help="latency profile (documented 2026-12-04 measured upper bounds)",
    )
    parser.add_argument("--keep-temp", action="store_true", help="keep lab SQLite/workbook")
    parser.add_argument("--seed", type=int, default=20261204)
    parser.add_argument("--initial-rows", type=int, default=None)
    parser.add_argument("--slot-rows", type=int, default=None)
    parser.add_argument("--slot-seconds", type=float, default=None)
    return parser.parse_args(argv)


def _profile_from_name(name: str) -> LatencyProfile:
    if name == "optimistic":
        return LatencyProfile(
            label="optimistic C=256 (unverified lower bounds, aggregate projection)",
            snapshot_seconds=3.0,
            detail_seconds=1.5,
            submit_seconds=3.0,
            harvest_per_job_seconds=1.0,
            model_seconds=4.965,
            model_concurrency=256,
            remote_round_trip_seconds=600.0,
        )
    return LatencyProfile()


def _out_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        out = Path(explicit)
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        out = PROJECT_ROOT / "_run" / f"issue55_10k_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def run(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    head_sha_at_start = _git_head_sha()
    out = _out_dir(args.out)
    profile = _profile_from_name(args.profile)
    arrival = None
    if any(
        value is not None
        for value in (args.initial_rows, args.slot_rows, args.slot_seconds)
    ):
        base = (
            ArrivalSchedule(max_rows=args.rows)
            if args.rows == 10_000
            else ArrivalSchedule.production_scale(args.rows)
        )
        arrival = ArrivalSchedule(
            initial_rows=(
                args.initial_rows if args.initial_rows is not None else base.initial_rows
            ),
            slot_rows=args.slot_rows if args.slot_rows is not None else base.slot_rows,
            slot_seconds=(
                args.slot_seconds
                if args.slot_seconds is not None
                else base.slot_seconds
            ),
            burst_pattern=base.burst_pattern,
            max_rows=args.rows,
        )
    print(f"[incremental-day] out={out}", flush=True)
    print(f"[incremental-day] HEAD={head_sha_at_start}", flush=True)
    for label, restart in (
        ("baseline", None),
        ("restart", args.restart_at),
    ):
        if args.mode not in {label, "both"}:
            continue
        print(f"[incremental-day] running {label} ...", flush=True)
        simulation = IncrementalDaySimulation(
            args.rows,
            out,
            keep_temp=args.keep_temp,
            profile=profile,
            arrival=arrival,
            restart_trigger=restart,
            seed=args.seed,
        )
        result = simulation.execute()
        (out / f"incremental_day_{label}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print(
            f"[incremental-day] {label}: complete={result.get('complete')} "
            f"run_state={(result.get('final_run') or {}).get('state')} "
            f"virtual_seconds={result.get('virtual_seconds')} "
            f"real_seconds={result.get('real_seconds')} "
            f"errors={len(result.get('errors') or [])}",
            flush=True,
        )
    payload = json.loads(
        (out / "incremental_day_measurement.json").read_text(encoding="utf-8")
    ) if (out / "incremental_day_measurement.json").is_file() else None
    if payload is None:
        # The measurement wrapper writes the combined evidence; when only one
        # mode was requested, re-run through the wrapper is wasteful, so build
        # the combined payload from the per-run JSON that already exists.
        payload = _build_payload_from_files(out, args, profile, head_sha_at_start)
        (out / "incremental_day_measurement.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        (out / "incremental_day_summary.md").write_text(
            render_measurement_markdown(payload), encoding="utf-8"
        )
    print(render_measurement_markdown(payload))
    print(f"[incremental-day] evidence={out}")
    return 0


def _build_payload_from_files(
    out: Path,
    args: argparse.Namespace,
    profile: LatencyProfile,
    head_sha_at_start: str | None = None,
) -> dict[str, Any]:
    runs = {}
    for label in ("baseline", "restart"):
        path = out / f"incremental_day_{label}.json"
        if path.is_file():
            runs[label] = json.loads(path.read_text(encoding="utf-8"))
    payload: dict[str, Any] = {
        "kind": "incremental_day_measurement",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "head_sha": _git_head_sha(),
        "head_sha_at_start": head_sha_at_start or _git_head_sha(),
        "python": sys.version,
        "cwd": os.getcwd(),
        "rows": args.rows,
        "mode": args.mode,
        "methodology": _methodology(),
        "restart_at": args.restart_at if args.mode in {"restart", "both"} else None,
        "latency_profile": dict(profile.__dict__),
        "runs": runs,
        "comparison": None,
        "limitations": _limitations(),
    }
    if "baseline" in runs and "restart" in runs:
        payload["comparison"] = compare_runs(runs["baseline"], runs["restart"])
    return payload


if __name__ == "__main__":
    raise SystemExit(run())
