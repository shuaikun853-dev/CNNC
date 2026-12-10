"""Evening closeout orchestrator: keep advancing one day's audit run to FINAL.

The closeout is an orchestrator, not a second business state machine.  Every
business operation — discovery, Detail, Model, submit, priority, harvest and
the final materialization — runs through the existing finite tick engine and
the existing final materializer with their durable SQLite checkpointing.  The
orchestrator only removes two artificial waits the 15-minute scheduler imposed:

* the source-stability wait: fresh authoritative observations are paced at
  ``source_observation_interval_seconds`` until two identical observations span
  ``TickConfig.source_stability_seconds``, when the latest snapshot freezes;
* the remote wait: a full remote sweep runs at most every
  ``remote_sweep_interval_seconds`` while local work continues immediately.

The whole closeout owns the production writer lock, so the scheduler's
``IgnoreNew`` policy turns overlapping wakeups into no-ops.  Any state is
already checkpointed in SQLite; a closeout stopped at its wall deadline is
continued by the next scheduled closeout.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from app.services.daily_audit_store import DailyAuditStore, FrozenSnapshotConflict, ProcessLock
from app.services.incremental_audit_materializer import (
    ArtifactConflictError,
    MaterializationValidationError,
)
from app.workflows.incremental_price_audit import (
    TickConfig,
    TickDependencies,
    TickSummary,
    run_incremental_tick,
)
from app.workflows.incremental_price_audit_finalize import (
    FinalizeAlreadyRunning,
    FinalizeBlocked,
    FinalizePublication,
    is_recoverable_finalize_wait,
    materialize_frozen_daily_run,
)


# Secondary guard: never start the final materialization with less than this
# wall-clock left, even if the configured reserve was already consumed.
MIN_MATERIALIZE_SECONDS = 60.0
# Gauge-like tick counters describe the latest observation, not an amount of
# work done, so accumulating them across passes would overcount.
_GAUGE_COUNTER_KEYS = {"crawl_running", "saas_count", "customer_count", "source_count_gap"}

# Known-transient failure labels (from _safe_error's fixed vocabulary) keep
# retrying until the long-operation deadline.  Known-deterministic labels fail
# fast.  Anything else keeps the historical bounded stop — unknown exceptions
# must never gain an unbounded retry loop.
_RETRYABLE_CLOSEOUT_FAILURE_NAMES = frozenset(
    {
        "SnapshotFetchExhausted",
        "SnapshotConsistencyDrift",
        "TimeoutError",
        "ConnectionError",
        "URLError",
        "InterfaceError",
    }
)
_PERMANENT_CLOSEOUT_FAILURE_NAMES = frozenset(
    {
        "RuntimeConfigurationError",
        "RemoteIntentConflict",
        "FrozenSnapshotConflict",
        "ArtifactConflictError",
        "MaterializationValidationError",
        "TemplateConflictError",
        "PriorityEvidenceConflictError",
        "SubmissionEvidenceConflictError",
        "DatabaseError",
        "IntegrityError",
    }
)
# A global CNNC auth outage (dead refresh token, revoked cookie, forced login)
# is neither a deterministic data failure nor a transient transport failure:
# only a human/credential action clears it.  It is classified separately so the
# closeout stops immediately in WAITING_USER with the original auth diagnostic
# instead of (a) burning the whole budget retrying or (b) being permanently
# failed after the generic "unknown" bounded stop.  The durable checkpoint is
# untouched, so the next scheduled closeout resumes after the operator restores
# credentials.  ``CnncAuthError`` is the provider-side alias.
_AUTH_CLOSEOUT_FAILURE_NAMES = frozenset({"CnncAuthUnavailable", "CnncAuthError"})
_FAILED_PASS_BACKOFF_CAP_SECONDS = 300.0


def _closeout_failure_class(summary: TickSummary) -> str:
    """Classify one failed pass as ``retryable``/``permanent``/``auth``/``unknown``."""
    if summary.outcome == "DISCOVERY_INCOMPLETE":
        return "retryable"
    error = str(summary.error or "").strip()
    if error.startswith("HTTPError(status=") and error.endswith(")"):
        try:
            code = int(error[len("HTTPError(status=") : -1])
        except ValueError:
            return "unknown"
        if code in {408, 429} or 500 <= code <= 599:
            return "retryable"
        return "permanent"
    # _safe_error may append "(attempts=...,last_cause=...)" context; the
    # leading type name is the stable classification key.
    type_name = error.split("(", 1)[0].strip()
    auth_key = re.split(r"[:(]", type_name, maxsplit=1)[0].strip()
    if (
        error in _AUTH_CLOSEOUT_FAILURE_NAMES
        or type_name in _AUTH_CLOSEOUT_FAILURE_NAMES
        or auth_key in _AUTH_CLOSEOUT_FAILURE_NAMES
    ):
        return "auth"
    if error in _RETRYABLE_CLOSEOUT_FAILURE_NAMES or type_name in _RETRYABLE_CLOSEOUT_FAILURE_NAMES:
        return "retryable"
    if error in _PERMANENT_CLOSEOUT_FAILURE_NAMES or type_name in _PERMANENT_CLOSEOUT_FAILURE_NAMES:
        return "permanent"
    return "unknown"


def _failed_pass_backoff_seconds(closeout: CloseoutConfig, consecutive_failed: int) -> float:
    """Exponential spacing between retryable passes: 30s, 60s, 120s, 300s cap."""
    if consecutive_failed <= 1:
        return closeout.failed_pass_retry_seconds
    if consecutive_failed <= 3:
        return closeout.failed_pass_retry_seconds * (2 ** (consecutive_failed - 1))
    return _FAILED_PASS_BACKOFF_CAP_SECONDS


def _failure_type_name(error: object) -> str:
    """Stable classification key (leading type name of the persisted error)."""
    return str(error or "").split("(", 1)[0].strip()


def _failure_signature(error: object) -> str:
    """Coarse reason signature: type name + digit-normalised reason.

    Two passes with the same signature mean the *same* condition persisted
    (e.g. the same duplicate customer documentId set), as opposed to a moving
    source that produces a different drift reason each pass.
    """
    text = str(error or "")
    type_name = text.split("(", 1)[0].strip()
    reason = ""
    marker = "reason="
    index = text.find(marker)
    if index >= 0:
        reason = text[index + len(marker) :]
        for terminator in (",rounds=", ",causes=", ")"):
            cut = reason.find(terminator)
            if cut >= 0:
                reason = reason[:cut]
    normalized = re.sub(r"\d+", "#", reason.strip())
    return f"{type_name}|{normalized[:80]}"


def _bounded_history_entry(error: object) -> str:
    return " ".join(str(error or "").split())[:120]


def _exhausted_failure_error(
    error: object,
    retryable_passes: int,
    identical_streak: int,
    history: list[str],
) -> str:
    """Loud, bounded exhaustion diagnostic that never hides the causes.

    Terminates in the failure type name so ``_closeout_failure_class`` remains
    stable and the CLI/scheduler keep treating the pass as a hard failure
    (exit 2) instead of a silent ``CLOSEOUT_DEADLINE`` success.
    """
    type_name = _failure_type_name(error) or "SnapshotConsistencyDrift"
    tail = " | ".join(history[-3:])
    return (
        f"{type_name}(retry_exhausted=true,retryable_passes={retryable_passes},"
        f"identical_streak={identical_streak},history=[{tail}])"
    )[:700]


@dataclass(frozen=True)
class CloseoutConfig:
    wall_budget_seconds: float
    source_observation_interval_seconds: float = 300.0
    remote_sweep_interval_seconds: float = 600.0
    # Reserved for checkpoint + final.xlsx materialization + manifest + exit;
    # no new long operation starts once only this much wall clock remains.
    final_materialize_reserve_seconds: float = 120.0
    failed_pass_retry_seconds: float = 30.0
    idle_pass_retry_seconds: float = 30.0
    max_consecutive_failed_passes: int = 2
    # Finite retryable cap: a retryable failure may never consume an unbounded
    # number of passes (the wall deadline is the second, outer bound).  The
    # default preserves the historic full-budget behaviour for transport
    # failures (existing closeout tests rely on 4/7 passes reaching the
    # deadline), while a *persistent identical* snapshot drift is capped much
    # tighter below because retrying it cannot change the source.
    max_consecutive_retryable_failed_passes: int = 8
    # A persistent duplicate documentId / repeated page replay is the same
    # condition on every pass; three identical observations prove it is not a
    # transient moving window, so stop loudly instead of burning the window.
    max_consecutive_identical_drift_failures: int = 3

    def __post_init__(self) -> None:
        values = (
            self.wall_budget_seconds,
            self.source_observation_interval_seconds,
            self.remote_sweep_interval_seconds,
            self.final_materialize_reserve_seconds,
            self.failed_pass_retry_seconds,
            self.idle_pass_retry_seconds,
        )
        if any(value < 0 for value in values):
            raise ValueError("closeout intervals and budgets must be zero or positive")
        if self.wall_budget_seconds <= 0:
            raise ValueError("closeout wall budget must be positive")
        if self.max_consecutive_failed_passes <= 0:
            raise ValueError("closeout failed-pass limit must be positive")
        for name in (
            "max_consecutive_failed_passes",
            "max_consecutive_retryable_failed_passes",
            "max_consecutive_identical_drift_failures",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


def _accumulate(counters: dict[str, int], summary: TickSummary) -> None:
    for key, value in summary.counters.items():
        if key in _GAUGE_COUNTER_KEYS:
            counters[key] = int(value)
        else:
            counters[key] = counters.get(key, 0) + int(value)


def run_closeout(
    store: DailyAuditStore,
    process_lock: ProcessLock,
    config: TickConfig,
    deps: TickDependencies,
    closeout: CloseoutConfig,
    *,
    output_path: Path | str,
    materialize: Callable[..., FinalizePublication] = materialize_frozen_daily_run,
    materialize_kwargs: Mapping[str, Any] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[TickSummary, FinalizePublication | None, str | None, str | None]:
    """Drive one business day to FINAL inside a single production writer.

    Returns the merged tick summary, the final publication when the day was
    materialized, and the publication blocker when a non-waiting blocker
    stopped the closeout.  Every pass reuses ``run_incremental_tick`` so all
    existing idempotency, lease and crash-recovery contracts apply unchanged.

    ``materialize_kwargs`` carries the operator's missing-price exception
    handoff (``CNNC_MISSING_PRICE_EXCEPTION_FILE`` / ``CNNC_EXPECTED_*`` /
    ``CNNC_MAX_*``) into the final materializer.  Before Issue #55 the closeout
    path called ``materialize()`` with no arguments while the one-shot runtime
    path forwarded ``_integrity_materialize_kwargs()``, so on the scheduled
    closeout every approved exception was silently ignored and the day could
    never reach COMPLETE_WITH_EXCEPTIONS.  The caller passes the exact same
    mapping the one-shot path uses, so both entries take one code path.
    """
    forward_kwargs: dict[str, Any] = dict(materialize_kwargs or {})
    started = monotonic()
    wall_deadline = started + closeout.wall_budget_seconds
    long_op_deadline = wall_deadline - closeout.final_materialize_reserve_seconds
    next_observation_at = started
    next_sweep_at = started
    passes = 0
    consecutive_failed = 0
    previous_failure_signature = ""
    identical_failure_streak = 0
    failure_history: list[str] = []
    last: TickSummary | None = None
    counters: dict[str, int] = {}
    trace: list[str] = ["closeout:start"]

    def merged(outcome: str) -> TickSummary:
        return TickSummary(
            outcome,
            tuple(trace),
            counters,
            dict(last.backlog) if last is not None else {},
            last.frozen_snapshot_id if last is not None else None,
            last.error if last is not None else None,
        )

    while True:
        now = monotonic()
        run = store.get_run(config.business_date)
        if run is not None and run["state"] == "FINALIZED":
            trace.append("noop:already_finalized")
            return merged("ALREADY_FINALIZED"), None, None, None
        if now >= long_op_deadline:
            trace.append("stop:deadline")
            return merged("CLOSEOUT_DEADLINE"), None, None, None
        frozen = run is not None and run["frozen_snapshot_id"] is not None
        observation_due = now + 1e-9 >= next_observation_at
        sweep_due = now + 1e-9 >= next_sweep_at
        if frozen:
            needs_pass = (
                passes == 0
                or sweep_due
                or (last is not None and last.outcome == "PENDING_RETRY")
            )
        else:
            needs_pass = observation_due or sweep_due
        if not needs_pass:
            wake_at = long_op_deadline
            if not frozen:
                wake_at = min(wake_at, next_observation_at)
            wake_at = min(wake_at, next_sweep_at)
            sleep(max(0.0, wake_at - monotonic()))
            continue

        pass_budget = wall_deadline - monotonic()
        if pass_budget <= config.heavy_work_reserve_seconds:
            trace.append("stop:deadline")
            return merged("CLOSEOUT_DEADLINE"), None, None, None

        passes += 1
        summary = run_incremental_tick(
            store,
            process_lock,
            replace(config, runtime_budget_seconds=pass_budget),
            deps,
            finalize=True,
            skip_opening_harvest=not sweep_due,
            skip_discovery=not observation_due,
        )
        previous_outcome = last.outcome if last is not None else None
        previous_counters = dict(last.counters) if last is not None else {}
        last = summary
        _accumulate(counters, summary)
        trace.append(f"pass{passes}:{summary.outcome}")
        after_pass = monotonic()
        if summary.outcome == "ALREADY_RUNNING":
            return merged("ALREADY_RUNNING"), None, None, None
        if summary.outcome != "ALREADY_FINALIZED":
            if observation_due:
                next_observation_at = after_pass + closeout.source_observation_interval_seconds
            if sweep_due:
                next_sweep_at = after_pass + closeout.remote_sweep_interval_seconds
        if summary.outcome == "ALREADY_FINALIZED":
            return merged("ALREADY_FINALIZED"), None, None, None
        if summary.outcome in {"FAILED", "DISCOVERY_INCOMPLETE"}:
            failure_class = _closeout_failure_class(summary)
            consecutive_failed += 1
            signature = _failure_signature(summary.error)
            if signature == previous_failure_signature:
                identical_failure_streak += 1
            else:
                previous_failure_signature = signature
                identical_failure_streak = 1
            failure_history.append(_bounded_history_entry(summary.error))
            if failure_class == "auth":
                # Auth outage: stop now in WAITING_USER (MANUAL_REVIEW_REQUIRED)
                # with the original credential diagnostic.  One pass is enough;
                # retrying cannot clear a dead token and the generic "unknown"
                # two-pass stop would terminate the run.  The durable checkpoint
                # stays intact for the next closeout after a manual login.
                trace.append("stop:auth_unavailable")
                merged_summary = merged("MANUAL_REVIEW_REQUIRED")
                return (
                    TickSummary(
                        merged_summary.outcome,
                        merged_summary.phase_trace,
                        merged_summary.counters,
                        merged_summary.backlog,
                        merged_summary.frozen_snapshot_id,
                        summary.error,
                    ),
                    None,
                    None,
                    None,
                )
            if monotonic() >= long_op_deadline or failure_class == "permanent":
                return merged(summary.outcome), None, None, None
            if failure_class == "unknown" and (
                consecutive_failed >= closeout.max_consecutive_failed_passes
            ):
                return merged(summary.outcome), None, None, None
            if failure_class == "retryable":
                # Explicit retry budget.  A snapshot drift repeating the same
                # signature proves the condition is persistent (retrying cannot
                # change the source): stop loudly with an exhaustion diagnostic
                # instead of ending as a silent CLOSEOUT_DEADLINE success.  The
                # generic cap bounds any other retryable failure as well.
                identical_drift_exhausted = (
                    _failure_type_name(summary.error) == "SnapshotConsistencyDrift"
                    and identical_failure_streak
                    >= closeout.max_consecutive_identical_drift_failures
                )
                retryable_budget_exhausted = (
                    consecutive_failed
                    >= closeout.max_consecutive_retryable_failed_passes
                )
                if identical_drift_exhausted or retryable_budget_exhausted:
                    trace.append(
                        "stop:retry_exhausted:"
                        + (
                            "identical_drift"
                            if identical_drift_exhausted
                            else "retryable_passes"
                        )
                    )
                    merged_summary = merged("FAILED")
                    return (
                        TickSummary(
                            merged_summary.outcome,
                            merged_summary.phase_trace,
                            merged_summary.counters,
                            merged_summary.backlog,
                            merged_summary.frozen_snapshot_id,
                            _exhausted_failure_error(
                                summary.error,
                                consecutive_failed,
                                identical_failure_streak,
                                failure_history,
                            ),
                        ),
                        None,
                        None,
                        None,
                    )
            # Retryable failures spend the remaining budget with a growing
            # backoff; unknown failures keep the fixed historical wait.  Either
            # wait is clamped to the long-operation deadline so the loop can
            # never sleep into the final materialization reserve and exits on
            # its own clock instead of relying on a scheduler hard kill.
            wait_seconds = (
                _failed_pass_backoff_seconds(closeout, consecutive_failed)
                if failure_class == "retryable"
                else closeout.failed_pass_retry_seconds
            )
            sleep(min(wait_seconds, max(0.0, long_op_deadline - monotonic())))
            continue
        consecutive_failed = 0
        previous_failure_signature = ""
        identical_failure_streak = 0
        failure_history.clear()
        if summary.frozen_snapshot_id is None:
            # Source not stable yet; the observation pacing above decides when
            # the next pass may look at SaaS again.
            _idle_wait(
                closeout,
                monotonic,
                sleep,
                summary.outcome == previous_outcome
                and dict(summary.counters) == previous_counters,
            )
            continue
        if wall_deadline - monotonic() < MIN_MATERIALIZE_SECONDS:
            trace.append("stop:deadline")
            return merged("CLOSEOUT_DEADLINE"), None, None, None
        try:
            publication = materialize(
                store,
                process_lock,
                config.business_date,
                Path(output_path),
                **forward_kwargs,
            )
        except FinalizeAlreadyRunning:
            trace.append("publication_overlap")
            return merged("ALREADY_RUNNING"), None, None, None
        except FinalizeBlocked as exc:
            trace.append("publication_blocked")
            if is_recoverable_finalize_wait(exc.readiness):
                # Only genuinely external pending work remains; wait for the
                # next allowed observation or remote sweep instead of exiting.
                _idle_wait(
                    closeout,
                    monotonic,
                    sleep,
                    summary.outcome == previous_outcome
                    and dict(summary.counters) == previous_counters,
                )
                continue
            return merged(summary.outcome), None, str(exc), type(exc).__name__
        except (FrozenSnapshotConflict, ArtifactConflictError, MaterializationValidationError) as exc:
            return merged(summary.outcome), None, str(exc), type(exc).__name__
        trace.append("publication:materialized")
        return merged(summary.outcome), publication, None, None


def _idle_wait(
    closeout: CloseoutConfig,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    repeated_without_progress: bool,
) -> None:
    """Avoid a hot loop when a pass repeats without moving any counter."""
    if repeated_without_progress:
        sleep(closeout.idle_pass_retry_seconds)
