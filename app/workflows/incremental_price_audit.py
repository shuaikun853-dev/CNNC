"""Finite, dependency-injected incremental price-audit tick engine.

The engine deliberately cannot hard-kill a Python callback.  It always passes
the smaller of the configured external timeout, stage allowance and remaining
tick budget to injected workers; adapters must honour that value.  State is
checkpointed before and after every external operation, so a later Task
Scheduler invocation can continue without a daemon or polling loop.
"""

from __future__ import annotations

import hashlib
import json
import math
import queue
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib import error

from app.services import customer_price_semantics
from app.services.cnnc_auth_outage import is_auth_outage_exception
from app.services.customer_price_semantics import DetailBusinessRetryRequired
from app.services.customer_match_attributes import (
    attribute_evidence_is_verified,
    collect_customer_attributes,
    customer_attribute_cache_key,
)
from app.services.same_product_match_policy import (
    LEGACY_POLICY,
    SameProductPolicy,
    model_input_fingerprint,
    pin_same_product_contract,
    policy_concurrency_bound,
    resolve_run_policy,
)
from app.services.daily_audit_store import (
    DailyAuditStore,
    LeaseToken,
    LeaseUnavailable,
    ProcessLock,
    RemoteIntentConflict,
)
from app.services.model_execution_gate import (
    HARD_MODEL_MAX_CONCURRENCY,
    DuplicateModelBatch,
    ModelBudgetExhausted,
    ModelGateConfigurationError,
    ModelRateLimitedError,
    ModelScope,
    ModelSlotTimeout,
    ProviderQuotaMismatch,
    ProviderQuotaStateError,
    ProviderQuotaUnavailable,
    ProviderQuotaUpdateBusy,
    get_gate,
    model_scope,
    provider_quota_io_stats,
)
from app.services.incremental_local_fallback import (
    MAX_CHILD_TIMEOUT_SECONDS,
    run_incremental_local_fallback,
)
from app.services.page_price_semantics import (
    REMOTE_JOB_OUTCOME_ACCEPTED,
    finalize_remote_job_outcome,
    remote_job_is_closed_by_local_fallback,
    remote_post_evidence_confirmed,
    valid_page_price_result,
)
from app.services.remote_running_recovery import (
    RECOVERY_CALLBACK_TIMEOUT_SECONDS,
    run_running_recovery_pass,
)
from app.services.saas_audit_core import crawl_fingerprint, detail_fingerprint, model_fingerprint
from app.services.title_match_model_adapter import (
    BINARY_PROMPT_VERSION,
    BINARY_SCHEMA_VERSION,
    ModelCallRetryExhaustedError,
    ModelResponseContractError,
)


#: Slack above a granted model timeout before a returned result counts as late.
MODEL_DEADLINE_TOLERANCE_SECONDS = 1.0

#: Hard model-phase budget reservation.  Every tick that has MODEL-eligible
#: work (binary batch or legacy single path) holds this much of the usable
#: window for the model phase: submission/Detail may not consume it, and a
#: single model request may never be granted the reserved tail (WP2).
MODEL_PHASE_RESERVE_SECONDS = 120.0
#: Minimum usable model window when a non-punctual pre-model callback ate the
#: reservation anyway (never starve the model phase completely).
MODEL_PHASE_MIN_GRANT_SECONDS = 30.0
#: Grace kept between the model phase deadline and the tick's own deadline for
#: settlement/checkpoint writes.
MODEL_PHASE_JOIN_GRACE_SECONDS = 5.0


class ModelSettleDeadlineExceeded(RuntimeError):
    """A model worker was still running at its per-task/global settlement deadline.

    The request may already have reached the provider, so a late/abandoned
    result is never accepted as SUCCESS.  It is classified as a *retryable*
    technical failure (the provider answered, only our deadline was missed) and
    becomes terminal only after the durable attempts/elapsed budget is spent.
    """


class SubmitNotAttemptedError(RuntimeError):
    """A submit callback provably never dispatched the remote create.

    The burn-then-send claim discipline still applies: the workflow must
    durably record that no POST could have started, so the next tick may
    safely reclaim the same immutable intent. Anything merely uncertain
    must keep raising so it lands in SUBMIT_UNKNOWN instead.
    """


@dataclass(frozen=True)
class TickConfig:
    business_date: str
    runtime_budget_seconds: float = 720
    heavy_work_reserve_seconds: float = 120
    lease_ttl_seconds: float = 1440
    cutoff_at: datetime | None = None
    # Crawl submit aggregation (opt-in; production composes it in the runtime
    # entry, legacy callers/tests keep eager submission).  When enabled, every
    # ready member is re-planned through the existing planner/adapter so one
    # mall's work is sliced at <=100 and different malls are never merged.
    #
    # Same-tick policy (default): all crawl work that is ready in a submit pass
    # is released in THAT pass.  Nothing is held across ticks to fill a slice or
    # for low flow; historical/orphan pending rows are released immediately on
    # the next pass.  Only an exhausted tick budget may delay ready work, and
    # that delay is recorded under explicit `crawl_submit_deferred_budget_*` /
    # `crawl_submit_defer_reason_budget_insufficient` counters.
    #
    # Cross-tick fill is still available as an explicit opt-in for capacity
    # experiments (``crawl_submit_same_tick_only=False``): then pending work is
    # held until one mall reaches ``target_members``, the oldest anchor exceeds
    # ``max_wait_seconds``, the final ``cutoff_lead_seconds`` before cutoff, or
    # total pending is at/below ``low_flow_threshold_members``.
    crawl_submit_aggregation_enabled: bool = False
    crawl_submit_same_tick_only: bool = True
    crawl_submit_target_members: int = 100
    crawl_submit_max_wait_seconds: float = 3600.0
    crawl_submit_cutoff_lead_seconds: float = 3600.0
    # Low-flow fast path: when total unbound pending work is at or below this
    # threshold there is not enough traffic to fill useful slices soon, so
    # submit immediately instead of making a sparse mall wait the full max-wait.
    crawl_submit_low_flow_threshold_members: int = 200
    detail_max_attempts: int = 3
    detail_max_elapsed_seconds: float = 300
    # NOTE: every *_max_elapsed_seconds budget below (model, harvest, priority)
    # measures cumulative callback ACTIVE time — the sum of per-claim elapsed
    # recorded by fail_stage_work/record_harvest while a callback actually
    # ran.  It is NOT the wall-clock age of the work since its first attempt:
    # scheduler gaps, backoff windows and process downtime never consume it.
    # The adapter performs its bounded HTTP retries inside one durable claim.
    # The durable replay window spans several scheduler passes so a short
    # provider outage (transport error or model-response contract drift)
    # stays recoverable; claims are spaced by an exponential backoff derived
    # from the durable failure timestamp.
    model_max_attempts: int = 8
    model_max_elapsed_seconds: float = 900
    # Rows per model batch; production composes it through the
    # incremental-only TITLE_MATCH_MODEL_INCREMENTAL_BATCH_SIZE key (the
    # work_01 TITLE_MATCH_MODEL_BATCH_SIZE name is never read here).
    model_batch_size: int = 10
    # Upper bound on concurrently inflight model batch HTTP calls.  Durable
    # claim/checkpoint and every SQLite write stay on the calling thread; only
    # the per-batch HTTP callback fans out.  The default of 1 keeps the exact
    # serial behaviour; production composes its benchmarked value through
    # TITLE_MATCH_MODEL_MAX_CONCURRENCY.
    model_max_concurrency: int = 1
    # Optional execution cap for the model worker fan-out, independent of the
    # policy's throughput bound.  ``None`` (production) lets the policy choose
    # up to the hard ceiling.  The offline capacity lab sets this to 1 because
    # its virtual clock books the *aggregate* C=256 throughput projection
    # (each call charges L/C) rather than running C real concurrent requests;
    # leaving the engine at C workers there would count the concurrency twice.
    model_worker_limit: int | None = None
    # Model-only request ceiling.  Kept separate from external_timeout_seconds
    # so raising it for the attributes binary policy can never widen the
    # Detail / Zhaoshang waits.  ``0`` follows the external timeout, which is
    # the exact historic legacy behaviour.
    model_timeout_seconds: float = 0.0
    external_timeout_seconds: float = 60
    snapshot_discovery_timeout_seconds: float = 180
    model_name: str = "title-match"
    model_prompt_version: str = "v1"
    model_schema_version: str = "v1"
    detail_schema_version: str = "detail-v1"
    harvest_max_attempts: int = 120
    harvest_max_elapsed_seconds: float = 21600
    # Only adapter-confirmed retryable Priority failures (transient transport,
    # rows not yet materialized) consume this budget; non-retryable failures go
    # MANUAL on first evidence.  The window matches the harvest budget so a
    # remotely slow task keeps probing instead of blocking the day's closeout;
    # like harvest_max_elapsed_seconds it counts cumulative probe callback
    # time, not the wall-clock age of the pending job.
    priority_retry_max_attempts: int = 120
    priority_retry_max_elapsed_seconds: float = 21600
    harvest_batch_size: int = 6
    # Authoritative observations with identical (row_count, ordered_hash) must
    # span at least this long before a finalize freeze may trust them.  A single
    # complete pagination only proves one fetch was internally consistent.
    source_stability_seconds: float = 600
    # Matching strategy requested for this invocation.  ``LEGACY_POLICY`` keeps
    # every historic behaviour; the tick resolves it against the existing run
    # and may replace this config with the pinned policy's bounded parameters.
    matching_policy: SameProductPolicy = LEGACY_POLICY

    def __post_init__(self) -> None:
        numeric = (
            self.runtime_budget_seconds, self.heavy_work_reserve_seconds, self.lease_ttl_seconds,
            self.detail_max_elapsed_seconds, self.model_max_elapsed_seconds,
            self.external_timeout_seconds, self.snapshot_discovery_timeout_seconds,
            self.harvest_max_elapsed_seconds, self.priority_retry_max_elapsed_seconds,
            self.source_stability_seconds,
            self.crawl_submit_max_wait_seconds, self.crawl_submit_cutoff_lead_seconds,
        )
        if not all(math.isfinite(value) for value in numeric):
            raise ValueError("tick limits must be finite")
        if self.runtime_budget_seconds < 0 or self.heavy_work_reserve_seconds < 0:
            raise ValueError("tick runtime budget and reserve must be valid")
        if self.runtime_budget_seconds and self.heavy_work_reserve_seconds >= self.runtime_budget_seconds:
            raise ValueError("heavy-work reserve must be smaller than tick runtime budget")
        if not isinstance(self.crawl_submit_same_tick_only, bool):
            raise ValueError("crawl submit same-tick policy must be a boolean")
        if (
            self.lease_ttl_seconds <= 0
            or self.external_timeout_seconds <= 0
            or self.snapshot_discovery_timeout_seconds <= 0
        ):
            raise ValueError("lease TTL and external timeouts must be positive")
        if self.detail_max_attempts <= 0 or self.model_max_attempts <= 0:
            raise ValueError("stage attempt limits must be positive")
        if self.model_batch_size <= 0:
            raise ValueError("model batch size must be positive")
        if self.model_max_concurrency <= 0:
            raise ValueError("model max concurrency must be positive")
        if self.model_worker_limit is not None:
            if isinstance(self.model_worker_limit, bool) or not isinstance(self.model_worker_limit, int):
                raise ValueError("model worker limit must be an integer or None")
            if not 1 <= self.model_worker_limit <= HARD_MODEL_MAX_CONCURRENCY:
                raise ValueError(
                    "model worker limit must be within "
                    f"1..{HARD_MODEL_MAX_CONCURRENCY}"
                )
        if self.detail_max_elapsed_seconds <= 0 or self.model_max_elapsed_seconds <= 0:
            raise ValueError("stage elapsed limits must be positive")
        if (
            self.harvest_max_attempts <= 0
            or self.harvest_max_elapsed_seconds <= 0
            or self.priority_retry_max_attempts <= 0
            or self.priority_retry_max_elapsed_seconds <= 0
        ):
            raise ValueError("harvest limits must be positive")
        if self.harvest_batch_size <= 0:
            raise ValueError("harvest batch size must be positive")
        if self.source_stability_seconds < 0:
            raise ValueError("source stability window must be zero or positive")
        if self.model_timeout_seconds < 0:
            raise ValueError("model timeout must not be negative")
        if isinstance(self.crawl_submit_target_members, bool) or not (
            1 <= int(self.crawl_submit_target_members) <= 100
        ):
            raise ValueError("crawl submit target members must be in 1..100")
        if isinstance(self.crawl_submit_low_flow_threshold_members, bool) or int(
            self.crawl_submit_low_flow_threshold_members
        ) < 0:
            raise ValueError("crawl submit low-flow threshold must be zero or positive")
        if (
            self.crawl_submit_max_wait_seconds < 0
            or self.crawl_submit_cutoff_lead_seconds < 0
        ):
            raise ValueError("crawl submit wait/cutoff lead must not be negative")

    @property
    def effective_model_timeout_seconds(self) -> float:
        """Model request ceiling; legacy follows the external timeout exactly."""
        if self.model_timeout_seconds > 0:
            return self.model_timeout_seconds
        return self.external_timeout_seconds

    @property
    def cutoff_utc(self) -> datetime | None:
        if self.cutoff_at is None:
            return None
        if self.cutoff_at.tzinfo is None or self.cutoff_at.utcoffset() is None:
            raise ValueError("cutoff_at must have an explicit timezone")
        return self.cutoff_at.astimezone(UTC)


@dataclass(frozen=True)
class DiscoveredState:
    observed_at: datetime
    headers: Sequence[str]
    rows: Sequence[Mapping[str, Any]]
    source_fingerprints: Sequence[str] | None = None
    customer_fingerprints: Sequence[str] | None = None
    complete: bool = True
    evidence: Mapping[str, Any] = field(default_factory=dict)
    # Issue #9 sidecar-only channel: every observed customer document
    # (documentId-keyed), including customer-only docs with no SaaS row.
    # NEVER consumed by STEP1 stages; only the prewarm intake hook reads it.
    prewarm_rows: Sequence[Mapping[str, Any]] | None = None


@dataclass(frozen=True)
class CrawlPlan:
    mall_key: str
    logical_key: str
    task_name: str
    payload_hash: str
    payload_json: Any | None = None
    input_path: str | None = None
    result_path: str | None = None
    members: Sequence["CrawlMember"] = ()


@dataclass(frozen=True)
class CrawlMember:
    mall_key: str
    source_id: str
    sku_id: str
    exact_url: str
    backend_version: str
    row: Mapping[str, Any]


@dataclass
class TickDependencies:
    discover: Callable[[float], DiscoveredState]
    harvest: Callable[[Sequence[Mapping[str, Any]], float], Mapping[int, Mapping[str, Any]] | None] | None = None
    # Issue #55 P1: mutable per-pass read-lane statistics written by the batch
    # harvest bridge (``read_jobs``/``lanes``/``peak_inflight``/``deferred``/
    # ``errors``/``wall_ms``).  ``_harvest_batch`` copies them into the durable
    # tick counters after every pass; None means no batch bridge is wired.
    harvest_read_stats: dict[str, int] | None = None
    # A persisted remote job may outlive the CLI backend selection that
    # created it. Filter before claiming so a foreign backend cannot consume
    # attempts or reinterpret the durable payload.
    harvest_accepts: Callable[[Mapping[str, Any]], bool] | None = None
    # Classifies persisted jobs before any backend callback. "invalid" is a
    # backend-neutral terminal safety result; "foreign" and "deferred" are
    # left untouched without consuming harvest attempts.
    remote_job_disposition: Callable[[Mapping[str, Any]], str] | None = None
    detail: Callable[[Mapping[str, Any], float], Any] | None = None
    model: Callable[[Mapping[str, Any], float], Any] | None = None
    # Optional durable batching seam. The callback returns one result for every
    # zero-based request index; per-item `model` remains for test/legacy use.
    model_batch: Callable[[Sequence[Mapping[str, Any]], float], Mapping[int, Any]] | None = None
    plan_crawl: Callable[[Sequence[Mapping[str, Any]], float], Sequence[CrawlPlan]] | None = None
    # Planner only proposes memberships. This callback must build the immutable
    # task name, payload hash, input manifest/template and payload from exactly
    # the pending members it receives; it must not perform remote writes.
    finalize_crawl_plan: Callable[[CrawlPlan, Sequence[CrawlMember], float], CrawlPlan] | None = None
    submit_crawl: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]], float], Mapping[str, Any]] | None = None
    # Durable remote-stall circuit breaker. A non-empty reason must stop this
    # tick before it claims or dispatches any new remote submission; existing
    # remote jobs stay harvestable so probes and exports continue.
    submit_gate: Callable[[], str | None] | None = None
    # RUNNING-stall recovery seams. ``remote_recovery_probe`` is read-only and
    # appends durable progress evidence; ``remote_recovery_restart`` performs
    # the single exact disable->enable and is only wired under explicit
    # remote-write authorization. Both receive a timeout derived from the
    # tick's live remaining budget at call time. Both default to absent: the
    # pass is a no-op.
    remote_recovery_probe: Callable[[Mapping[str, Any], float], Mapping[str, Any] | None] | None = None
    remote_recovery_restart: Callable[[Mapping[str, Any], str | None, float], Mapping[str, Any]] | None = None
    remote_recovery_accepts: Callable[[Mapping[str, Any]], bool] | None = None
    # Issue #9 customer-prewarm sidecar: best-effort enqueue of discovered
    # documents into the prewarm inbox. Optional and None by default; any
    # exception is caught below and only counted - it can never change the
    # tick outcome, trace, approval, closeout, price or model behaviour.
    prewarm_intake: Callable[[str, Sequence[Mapping[str, Any]]], None] | None = None
    # Incremental-only automatic recovery. Full STEP_1 keeps its independent
    # count/SHA/manual authorization gate.
    local_fallback: Callable[[Sequence[Mapping[str, Any]], str, Callable[[], float]], Mapping[int, Mapping[str, Any]]] | None = None
    monotonic: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC)


@dataclass
class TickBudget:
    started_at: float
    total_seconds: float
    reserve_seconds: float
    monotonic: Callable[[], float]

    def remaining(self) -> float:
        return max(0.0, self.total_seconds - (self.monotonic() - self.started_at))

    def can_start_heavy(self) -> bool:
        return self.remaining() > self.reserve_seconds

    def callback_timeout(
        self,
        configured_timeout: float,
        stage_remaining: float | None = None,
        *,
        reserve_seconds: float = 0.0,
    ) -> float:
        # Model calls pass the tick's heavy-work reserve: a single request may
        # never consume the tail that later recovery/publication phases need.
        usable_remaining = max(0.0, self.remaining() - max(0.0, reserve_seconds))
        values = [configured_timeout, usable_remaining]
        if stage_remaining is not None:
            values.append(stage_remaining)
        return max(0.0, min(values))


def _execute_local_fallback_with_budget(
    deps: TickDependencies,
    budget: TickBudget,
    claims: Sequence[Mapping[str, Any]],
    tick_id: str,
) -> Mapping[int, Mapping[str, Any]]:
    assert deps.local_fallback is not None
    return deps.local_fallback(
        claims, tick_id,
        lambda: min(MAX_CHILD_TIMEOUT_SECONDS, max(0.0, budget.remaining() - budget.reserve_seconds)),
    )


@dataclass(frozen=True)
class TickSummary:
    outcome: str
    phase_trace: tuple[str, ...]
    counters: Mapping[str, int]
    backlog: Mapping[str, int]
    frozen_snapshot_id: int | None
    error: str | None = None


def _empty_counters() -> dict[str, int]:
    return {
        "recovered_stage_claims": 0, "recovered_submit_unknown": 0, "today_discovered": 0,
        "delta_new": 0, "delta_changed": 0, "detail_requests": 0, "model_attempts": 0,
        "crawl_submitted": 0, "crawl_harvested": 0, "submit_unknown": 0, "crawl_running": 0,
        "harvest_batches": 0, "harvest_swept": 0, "submit_paused": 0, "submit_not_attempted": 0,
        "detail_business_requeued": 0,
        # WP3 crawl-result recovery: an uncovered linked row is either
        # backfilled from the exact same-job sibling result or parked in
        # manual review.  Terminal-job leftovers are reconciled by the bounded
        # sweep; nothing here can be a silent COMPLETED + NULL.
        "crawl_backfilled": 0, "crawl_unresolved_manual": 0,
        "terminal_crawl_reconciled": 0, "terminal_crawl_manual": 0,
        "terminal_crawl_conflicts": 0,
        # Submit-aggregation / timeliness observability (latest pass values).
        # 0 is a real measured zero; the keys are always present so a pass that
        # performed no submit work cannot leave a stale previous-pass value.
        "crawl_submit_flush_events": 0, "crawl_submit_flushed_members": 0,
        "crawl_submit_deferred_members": 0, "crawl_submit_deferred_passes": 0,
        "crawl_submit_pending_peak": 0,
        "crawl_submit_historical_members": 0,
        "crawl_submit_wait_rows": 0, "crawl_submit_wait_sum_ms": 0,
        "crawl_submit_wait_max_ms": 0,
        "crawl_submit_active_aggregation_wait_rows": 0,
        "crawl_submit_active_aggregation_wait_sum_ms": 0,
        "crawl_submit_active_aggregation_wait_max_ms": 0,
        "crawl_submit_deferred_oldest_age_seconds": 0,
        "crawl_submit_oldest_pending_age_seconds": 0,
        "crawl_submit_deferred_budget_members": 0,
        "crawl_submit_deferred_budget_passes": 0,
        "crawl_submit_deferred_budget_intents": 0,
        "crawl_submit_defer_reason_budget_insufficient": 0,
        "crawl_submit_budget_stop_before_planning": 0,
        "crawl_submit_budget_stop_during_materialize": 0,
        "crawl_submit_budget_stop_before_dispatch": 0,
        "crawl_submit_budget_stop_during_dispatch": 0,
        "crawl_submit_orphan_pending": 0,
        "crawl_submit_orphan_source_row_missing": 0,
        "crawl_submit_orphan_source_row_synthesized": 0,
        "customer_count": 0, "saas_count": 0, "source_count_gap": 0,
    }


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()


def _safe_error(exc: BaseException) -> str:
    # This typed pre-send message is built only from the legacy adapter's
    # fixed diagnostic vocabulary, so it can be persisted verbatim.
    if isinstance(exc, SubmitNotAttemptedError):
        return str(exc)
    if isinstance(exc, DetailBusinessRetryRequired):
        # The structured, sanitized customerPriceStatus prefix must survive
        # into stage_work.error_text so terminal classification and finalize
        # gates can tell NOT_FOUND apart from transport failures.
        return str(exc)
    diagnostic = getattr(exc, "diagnostic", None)
    if callable(diagnostic):
        # Typed snapshot failures (SnapshotConsistencyDrift/FetchExhausted)
        # build their own bounded, credential-free diagnostic.  Persisting only
        # the class name made the 2026-12-04 drift un-auditable; their reasons
        # are a fixed internal vocabulary (side/page/cause) and never raw
        # upstream payloads.
        try:
            text = diagnostic()
        except Exception:  # noqa: BLE001 - a broken diagnostic must not mask the tick
            text = None
        if isinstance(text, str) and text:
            return text[:400]
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return f"{type(exc).__name__}(status={code})"
    # CNNC provider errors carry a fixed internal status vocabulary (never a
    # credential).  Persist it so a later audit can tell a dead login
    # (SSO_LOGIN_REQUIRED) from a transient lock/deadline failure instead of
    # treating every CnncAuthError as "the operator must log in again".  Only
    # the fixed CnncAuthStatus vocabulary may be persisted verbatim.
    auth_status = getattr(exc, "status", None)
    if isinstance(auth_status, str) and auth_status:
        try:
            from scripts.cnnc_auth_core import CnncAuthStatus

            known_statuses = {
                value
                for name, value in vars(CnncAuthStatus).items()
                if name.isupper() and isinstance(value, str)
            }
        except Exception:  # noqa: BLE001 - classification must not mask the tick
            known_statuses = set()
        if auth_status in known_statuses:
            return f"{type(exc).__name__}({auth_status})"
    attempts = getattr(exc, "attempts", None)
    last_cause = getattr(exc, "last_cause", None)
    if isinstance(attempts, int) and hasattr(exc, "elapsed_seconds"):
        cause_name = type(last_cause).__name__ if isinstance(last_cause, BaseException) else "deadline"
        cause_code = getattr(last_cause, "code", None)
        status = f",status={cause_code}" if isinstance(cause_code, int) else ""
        return f"{type(exc).__name__}(attempts={attempts},last_cause={cause_name}{status})"
    return type(exc).__name__


def _coerce_observed(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("discovered observed_at must have an explicit timezone")
    return value.astimezone(UTC)


def source_stability_seconds(
    store: DailyAuditStore, business_date: str, snapshot: Mapping[str, Any]
) -> float:
    """Seconds the snapshot's content has been observed unchanged, ending at it.

    Uses only the day's authoritative observations already persisted by
    production discovery.  A single observation has zero stability; an
    interleaved observation with different content restarts the timer because
    the upstream source demonstrably changed after that run started.
    """
    observations = store.list_snapshots(business_date)
    position = next(
        (
            index
            for index, observed in enumerate(observations)
            if int(observed["id"]) == int(snapshot["id"])
        ),
        None,
    )
    if position is None:
        return 0.0

    def _content_hash(observed: Mapping[str, Any]) -> str | None:
        try:
            value = observed.get("content_hash")
        except AttributeError:  # sqlite3.Row-like mapping without .get
            try:
                value = observed["content_hash"]
            except (KeyError, IndexError, TypeError):
                value = None
        return None if value is None else str(value)

    # Freeze equality must compare raw content, not only the
    # fingerprint-normalised membership: a field outside the normalisation (or
    # a normalisation blind spot) changes content_hash while leaving
    # ordered_hash equal, and a freeze on that content would be wrong.  Legacy
    # observations without a content_hash (migrated databases, hand-built
    # snapshot mappings) keep the historical (row_count, ordered_hash)
    # identity so old evidence stays readable.
    use_content_hash = _content_hash(snapshot) is not None

    def _identity(observed: Mapping[str, Any]) -> tuple[Any, ...]:
        base = (int(observed["row_count"]), str(observed["ordered_hash"]))
        if not use_content_hash:
            return base
        return (*base, str(_content_hash(observed)))

    identity = _identity(snapshot)
    started_at: datetime | None = None
    latest_at: datetime | None = None
    for observed in reversed(observations[: position + 1]):
        if _identity(observed) != identity:
            break
        moment = datetime.fromisoformat(str(observed["observed_at"]))
        if latest_at is None:
            latest_at = moment
        started_at = moment
    if started_at is None or latest_at is None:
        return 0.0
    return max(0.0, (latest_at - started_at).total_seconds())


_HARVESTABLE_REMOTE_STATES = {
    "PRIORITY_PENDING", "SUBMITTED", "RUNNING", "EXPORTED", "SUBMIT_UNKNOWN",
}
_HARVEST_INVALID_POST_EVIDENCE_ERROR = (
    "harvest refused: invalid durable post_attempted evidence; manual review required"
)


def _harvest_limits(
    state: object, config: TickConfig
) -> tuple[int, float]:
    if str(state) == "PRIORITY_PENDING":
        return (
            config.priority_retry_max_attempts,
            config.priority_retry_max_elapsed_seconds,
        )
    return config.harvest_max_attempts, config.harvest_max_elapsed_seconds


def _is_batch_remote_job(job: Mapping[str, Any]) -> bool:
    try:
        raw = job.get("payload_json") or "{}"
        payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError):
        return False
    return payload.get("contract_version") == "zhaoshang-batch-url-v1"


def _harvest(
    store: DailyAuditStore,
    token: LeaseToken,
    deps: TickDependencies,
    budget: TickBudget,
    counters: dict[str, int],
    config: TickConfig,
    *,
    skip_job_ids: frozenset[int] | set[int] = frozenset(),
    checked_job_ids: set[int] | None = None,
) -> set[int]:
    """Sweep every eligible remote job once, in batches, within one round.

    The eligible set is snapshotted when the sweep starts; each remote job is
    checked at most once per sweep even when an earlier batch leaves it
    RUNNING, and jobs that only become eligible during the sweep (for example
    submissions made later in the same tick) are left to the next sweep.  The
    batch size bounds one request against the remote system, never the whole
    round; the tick budget stops the sweep at a safe checkpoint.
    """
    if deps.harvest is None:
        return set()
    manualized_invalid = 0
    if deps.remote_job_disposition is not None:
        for job in store.list_remote_jobs(token):
            if deps.remote_job_disposition(job) == "invalid" and str(
                job.get("state")
            ) not in {"MANUAL_REQUIRED", "COMPLETED", "SUPERSEDED"}:
                store.mark_remote_manual(
                    token,
                    int(job["id"]),
                    "remote job backend payload is invalid",
                )
                manualized_invalid += 1
    eligible = [
        job
        for job in sorted(
            store.list_remote_jobs(token, states=_HARVESTABLE_REMOTE_STATES),
            key=lambda job: (
                int(
                    job["priority_attempts"]
                    if str(job["state"]) == "PRIORITY_PENDING"
                    else job["harvest_attempts"]
                ),
                int(job["id"]),
            ),
        )
        if int(job["id"]) not in skip_job_ids
    ]
    snapshot = [
        job
        for job in eligible
        if deps.harvest_accepts is None or deps.harvest_accepts(job)
    ]
    if not snapshot:
        if not eligible and not manualized_invalid:
            deps.harvest((), budget.callback_timeout(config.external_timeout_seconds))
        return set()
    swept: set[int] = set()
    for start in range(0, len(snapshot), config.harvest_batch_size):
        if not budget.can_start_heavy():
            break
        batch = snapshot[start : start + config.harvest_batch_size]
        swept.update(_harvest_batch(
            store, token, deps, budget, counters, config, batch,
            checked_job_ids=checked_job_ids,
        ))
    return swept


def _harvest_or_record(
    store: DailyAuditStore,
    token: LeaseToken,
    deps: TickDependencies,
    budget: TickBudget,
    counters: dict[str, Any],
    config: TickConfig,
    *,
    skip_job_ids: frozenset[int] | set[int] = frozenset(),
    checked_job_ids: set[int] | None = None,
) -> set[int]:
    """Sweep remote jobs once; a durable reconciliation conflict must not abort the tick.

    2026-11-05 事故:开场 harvest 在 discover 之前,单个 job/crawl 的
    RemoteIntentConflict 让整轮 tick 直接 FAILED,当天再没有成功 discover,
    snapshots=0,看板数量只能显示“—”。这里把冲突降级为本轮诊断计数,
    让 discover/ingest 与后续阶段继续;受影响 job 仍保持 pending,
    finalize 门禁不变,因此不会把冲突吞掉后错误出表。
    """
    try:
        return _harvest(
            store, token, deps, budget, counters, config,
            skip_job_ids=skip_job_ids, checked_job_ids=checked_job_ids,
        )
    except RemoteIntentConflict:
        # counters 会被 _record_batch_result 逐项 int() 落 BATCH_STATE,
        # 因此这里只能记整数计数;冲突消息已由调用方日志/调查记录,不写入 counters。
        counters["harvest_conflicts"] = int(counters.get("harvest_conflicts", 0)) + 1
        return set()


def _is_successful_remote_price_check(evidence: Any) -> bool:
    """Accept only evidence produced by a completed remote price query."""
    if not isinstance(evidence, Mapping):
        return False
    if evidence.get("manual_error") or evidence.get("retryable_error"):
        return False
    return str(evidence.get("state") or "") in {"RUNNING", "EXPORTED", "COMPLETED"}


def _identity_evidence_for_crawl(
    evidence: Mapping[str, Any], crawl_id: int
) -> Mapping[str, Any] | None:
    """Look up one crawl's WP4 identity evidence in a harvest payload.

    The batch SQL bridge emits ``identity_evidence: {crawl_work_id: document}``
    next to ``crawl_results``.  Accept both int and str keys because the
    durable id may round-trip through JSON.
    """
    mapping = evidence.get("identity_evidence")
    if not isinstance(mapping, Mapping):
        return None
    for key in (crawl_id, str(crawl_id)):
        value = mapping.get(key)
        if isinstance(value, Mapping):
            return value
    return None


def _resolve_uncovered_crawl_rows_after_completed_harvest(
    store: DailyAuditStore,
    token: LeaseToken,
    job_id: int,
    crawl_results: Any,
    counters: dict[str, int],
) -> None:
    """WP3 fail-closed coverage invariant for one COMPLETED remote job.

    A remote job may only be treated as complete when every linked crawl row
    has a durable result.  Rows missing from the harvest fan-out are:
      1. backfilled from the exact same-job sibling success (same mall / sku /
         exact URL / backend version) — the same evidence the adapter already
         fans out for legacy requests; or
      2. parked in ``MANUAL_REQUIRED`` with a durable diagnostic.
    A row is never left in ``COMPLETED`` with ``result_json IS NULL`` and the
    following bulk advance can never overwrite the manual marker.
    """
    persisted: set[int] = set()
    if isinstance(crawl_results, Mapping):
        for raw_crawl_id in crawl_results:
            try:
                persisted.add(int(raw_crawl_id))
            except (TypeError, ValueError):
                continue
    for row in store.crawl_work_for_job(int(job_id)):
        crawl_work_id = int(row["id"])
        if crawl_work_id in persisted:
            continue
        if str(row["state"]) in {"SUCCESS", "NO_RESULT", "TERMINAL_FAILED", "MANUAL_REQUIRED"}:
            continue
        try:
            backfilled = store.complete_crawl_work_from_job_sibling(
                token, crawl_work_id, remote_job_id=int(job_id)
            )
        except RemoteIntentConflict:
            backfilled = None
        if backfilled is not None:
            counters["crawl_backfilled"] = counters.get("crawl_backfilled", 0) + 1
            continue
        store.mark_crawl_work_unresolved_manual(
            token,
            crawl_work_id,
            remote_job_id=int(job_id),
            reason=(
                "remote job completed without a per-crawl result for this row; "
                "manual review required"
            ),
        )
        counters["crawl_unresolved_manual"] = counters.get("crawl_unresolved_manual", 0) + 1


def _reconcile_terminal_job_crawl_rows(
    store: DailyAuditStore,
    token: LeaseToken,
    counters: dict[str, int],
    *,
    limit: int = 100,
) -> int:
    """Bounded WP3 recovery sweep for terminal-job leftover crawl rows.

    Covers the crash window between the job-level terminal reconciliation and
    the bulk crawl advance (and any historical store already carrying it).
    Exactly one same-job sibling result may resolve a row; everything else is
    parked in manual review.  Never dispatches a remote call and is idempotent:
    terminal/manual rows are excluded from the candidate query.
    """
    rows = store.list_terminal_job_unresolved_crawl_rows(token, limit=limit)
    changed = 0
    for row in rows:
        crawl_work_id = int(row["id"])
        job_id = int(row["remote_job_id"])
        resolved = None
        if str(row["remote_state"]) == "COMPLETED":
            try:
                resolved = store.complete_crawl_work_from_job_sibling(
                    token, crawl_work_id, remote_job_id=job_id
                )
            except RemoteIntentConflict:
                resolved = None
        if resolved is not None:
            counters["terminal_crawl_reconciled"] = (
                counters.get("terminal_crawl_reconciled", 0) + 1
            )
            changed += 1
            continue
        try:
            store.mark_crawl_work_unresolved_manual(
                token,
                crawl_work_id,
                remote_job_id=job_id,
                reason=(
                    "terminal remote job left an unresolved crawl row; "
                    "manual review required"
                ),
            )
        except RemoteIntentConflict:
            continue
        counters["terminal_crawl_manual"] = counters.get("terminal_crawl_manual", 0) + 1
        changed += 1
    return changed


def _reconcile_terminal_job_crawl_rows_or_record(
    store: DailyAuditStore,
    token: LeaseToken,
    counters: dict[str, int],
    *,
    limit: int = 100,
) -> int:
    """Sweep wrapper: a durable conflict must never abort the whole tick."""
    try:
        return _reconcile_terminal_job_crawl_rows(store, token, counters, limit=limit)
    except RemoteIntentConflict:
        counters["terminal_crawl_conflicts"] = (
            counters.get("terminal_crawl_conflicts", 0) + 1
        )
        return 0


_HARVEST_READ_STAT_COUNTERS: Mapping[str, str] = {
    "read_jobs": "harvest_read_jobs",
    "lanes": "harvest_read_lanes",
    "peak_inflight": "harvest_read_peak_inflight",
    "deferred": "harvest_read_deferred",
    "errors": "harvest_read_errors",
    "wall_ms": "harvest_read_wall_ms",
}
# Additive across the (possibly several) harvest batches of one tick; lane and
# peak observations keep the maximum seen because they describe in-flight shape.
_HARVEST_READ_ACCUMULATED = frozenset({"read_jobs", "deferred", "errors", "wall_ms"})


def _merge_harvest_read_stats(
    counters: dict[str, int], deps: TickDependencies
) -> None:
    """Copy one batch-harvest pass's read-lane stats into durable tick counters.

    The batch bridge clears and refills ``harvest_read_stats`` for every pass,
    so a pass with no read work records zeros instead of stale values.  Values
    are coerced to int because every counter is persisted with ``int()``.
    """
    stats = deps.harvest_read_stats
    if not isinstance(stats, Mapping) or not stats:
        return
    for source, counter in _HARVEST_READ_STAT_COUNTERS.items():
        try:
            value = max(0, int(stats.get(source, 0)))
        except (TypeError, ValueError):
            continue
        if source in _HARVEST_READ_ACCUMULATED:
            counters[counter] = int(counters.get(counter, 0)) + value
        else:
            counters[counter] = max(int(counters.get(counter, 0)), value)


def _harvest_batch(
    store: DailyAuditStore,
    token: LeaseToken,
    deps: TickDependencies,
    budget: TickBudget,
    counters: dict[str, int],
    config: TickConfig,
    jobs: Sequence[Mapping[str, Any]],
    *,
    checked_job_ids: set[int] | None = None,
) -> set[int]:
    claimed = []
    claim_limits: dict[int, tuple[int, float, str]] = {}
    for job in jobs:
        max_attempts, max_elapsed_seconds = _harvest_limits(job["state"], config)
        claim = store.claim_harvest(
            token,
            int(job["id"]),
            max_attempts=max_attempts,
            max_elapsed_seconds=max_elapsed_seconds,
        )
        if claim is not None:
            claimed.append(claim)
            claim_limits[int(claim["id"])] = (
                max_attempts,
                max_elapsed_seconds,
                "priority" if str(job["state"]) == "PRIORITY_PENDING" else "harvest",
            )
    if not claimed:
        return set()
    counters["harvest_batches"] = counters.get("harvest_batches", 0) + 1
    counters["harvest_swept"] = counters.get("harvest_swept", 0) + len(claimed)
    store.renew_lease(token, max(1, budget.remaining() + budget.reserve_seconds))
    started = budget.monotonic()
    try:
        enriched_claimed = [
            {**dict(job), "crawl_work": store.crawl_work_for_job(int(job["id"]))}
            for job in claimed
        ]
        result = deps.harvest(enriched_claimed, budget.callback_timeout(config.external_timeout_seconds)) or {}
        _merge_harvest_read_stats(counters, deps)
    except Exception as exc:
        elapsed = budget.monotonic() - started
        for job in claimed:
            max_attempts, max_elapsed_seconds, phase = claim_limits[int(job["id"])]
            store.record_harvest(token, int(job["id"]), elapsed_seconds=elapsed, max_attempts=max_attempts, max_elapsed_seconds=max_elapsed_seconds, error=_safe_error(exc), phase=phase)
        return set()
    elapsed = budget.monotonic() - started
    for job in claimed:
        job_id = int(job["id"])
        evidence = result.get(job_id) if job_id in result else result.get(str(job_id))
        evidence_elapsed = elapsed
        if isinstance(evidence, Mapping):
            try:
                candidate = float(evidence.get("elapsed_seconds"))
            except (TypeError, ValueError):
                candidate = -1
            if math.isfinite(candidate) and candidate >= 0:
                evidence_elapsed = candidate
        # Every harvestable remote job already passed a durable submission
        # claim, so its canonical POST evidence is a precondition for trusting
        # ANY returned crawl result.  Check it before any complete_crawl_work
        # call: corrupt post_attempted (mapped sentinel 2 / raw float/text)
        # must never turn a crawl into SUCCESS, complete the job, or abort the
        # whole sweep.  record_harvest persists the explicit diagnostic and
        # keeps the raw evidence; the normal retry cap eventually moves the
        # job to MANUAL_REQUIRED without fabricating success/attempt state.
        if not remote_post_evidence_confirmed(job):
            counters["harvest_conflicts"] = (
                int(counters.get("harvest_conflicts", 0)) + 1
            )
            max_attempts, max_elapsed_seconds, phase = claim_limits[job_id]
            previous_error = str(job.get("error_text") or "").strip()
            diagnostic = _HARVEST_INVALID_POST_EVIDENCE_ERROR
            if previous_error and diagnostic not in previous_error:
                diagnostic = f"{previous_error}; {diagnostic}"
            store.record_harvest(
                token,
                job_id,
                elapsed_seconds=elapsed,
                max_attempts=max_attempts,
                max_elapsed_seconds=max_elapsed_seconds,
                error=diagnostic,
                phase=phase,
            )
            continue
        if not isinstance(evidence, Mapping):
            max_attempts, max_elapsed_seconds, phase = claim_limits[job_id]
            store.record_harvest(
                token,
                job_id,
                elapsed_seconds=elapsed,
                max_attempts=max_attempts,
                max_elapsed_seconds=max_elapsed_seconds,
                phase=phase,
            )
            continue
        if evidence.get("deferred") is True:
            _max_attempts, _max_elapsed_seconds, phase = claim_limits[job_id]
            store.release_harvest_claim(token, job_id, phase=phase)
            continue
        if checked_job_ids is not None and _is_successful_remote_price_check(evidence):
            checked_job_ids.add(job_id)
        if evidence.get("manual_error"):
            store.mark_remote_manual(token, job_id, str(evidence["manual_error"]))
            continue
        crawl_results = evidence.get("crawl_results")
        manual_crawl_results: list[tuple[int, str]] = []
        if isinstance(crawl_results, Mapping):
            for raw_crawl_id, crawl_result in crawl_results.items():
                existing = store.get_crawl_work(int(raw_crawl_id))
                if existing is not None and existing.get("state") == "SUCCESS":
                    try:
                        prior = json.loads(str(existing.get("result_json") or "{}"))
                    except (TypeError, ValueError):
                        prior = {}
                    if isinstance(prior, Mapping) and str(prior.get("page_price_source") or "").startswith("本地兜底:"):
                        counters["late_remote_ignored"] = counters.get("late_remote_ignored", 0) + 1
                        continue
                if isinstance(crawl_result, Mapping) and crawl_result.get("manual"):
                    manual_crawl_results.append(
                        (
                            int(raw_crawl_id),
                            str(crawl_result.get("error", "harvest provenance is ambiguous")),
                        )
                    )
                elif isinstance(crawl_result, Mapping) and crawl_result.get("no_result"):
                    store.complete_partial_exact_no_result(
                        token,
                        int(raw_crawl_id),
                        remote_job_id=job_id,
                        remote_identity=str(
                            evidence.get("remote_identity")
                            or store.get_remote_job(job_id).get("remote_identity")
                            or ""
                        ),
                        result_path=str(
                            evidence.get("export_path")
                            or store.get_remote_job(job_id).get("result_path")
                            or ""
                        ),
                        reason=str(
                            crawl_result.get(
                                "reason", "provenance-valid remote request has no result row"
                            )
                        ),
                    )
                elif isinstance(crawl_result, Mapping) and crawl_result.get("terminal"):
                    store.fail_crawl_work(token, int(raw_crawl_id), str(crawl_result.get("error", "terminal crawler result")), retryable=False)
                else:
                    try:
                        store.complete_crawl_work(
                            token,
                            int(raw_crawl_id),
                            crawl_result,
                            identity_evidence=_identity_evidence_for_crawl(
                                evidence, int(raw_crawl_id)
                            ),
                        )
                    except RemoteIntentConflict:
                        # 成功采集证据不可变:同一 crawl 行再次收割时,批量 SQL 的
                        # 价格/评论数等易变字段可能已变化。首个权威结果必须保留,
                        # 后到的差异结果按“晚到忽略”计数,不能让一条已成功的行
                        # 把整轮 sweep 打断(2026-11-05 每天都卡在这里)。
                        existing = store.get_crawl_work(int(raw_crawl_id))
                        if existing is None or existing.get("state") != "SUCCESS":
                            raise
                        counters["late_remote_ignored"] = counters.get("late_remote_ignored", 0) + 1
                counters["crawl_harvested"] += 1
        state = str(evidence.get("state", "RUNNING"))
        remote_identity = str(evidence.get("remote_identity") or store.get_remote_job(job_id).get("remote_identity") or "")
        if not remote_identity:
            if (
                str(job.get("state")) == "SUBMIT_UNKNOWN"
                and remote_post_evidence_confirmed(job)
                and str(evidence.get("reconcile_status") or "") == "NOT_FOUND"
                and not str(evidence.get("reconcile_diagnostic") or "").strip()
                and not evidence.get("manual_error")
                and not evidence.get("retryable_error")
            ):
                store.bump_remote_job_recovery_attempt(
                    token, job_id,
                    diagnostic="exact remote task not found",
                )
            max_attempts, max_elapsed_seconds, phase = claim_limits[job_id]
            store.record_harvest(token, job_id, elapsed_seconds=evidence_elapsed, max_attempts=max_attempts, max_elapsed_seconds=max_elapsed_seconds, phase=phase)
            continue
        original_state = str(job["state"])
        atomic_crawl_transition = False
        try:
            if original_state == "SUBMIT_UNKNOWN" and state == "PRIORITY_PENDING":
                if _is_batch_remote_job(job):
                    store.reconcile_batch_remote_job_and_crawl_work(
                        token,
                        job_id,
                        remote_identity=remote_identity,
                        result=evidence.get("result"),
                    )
                else:
                    store.reconcile_remote_job_and_crawl_work(
                        token,
                        job_id,
                        remote_identity=remote_identity,
                    )
                atomic_crawl_transition = True
            elif original_state == "PRIORITY_PENDING" and state == "SUBMITTED":
                if _is_batch_remote_job(job):
                    store.confirm_batch_remote_job_priority_and_crawl_work(
                        token,
                        job_id,
                        remote_identity=remote_identity,
                        result=evidence.get("result"),
                    )
                else:
                    store.confirm_remote_job_priority_and_crawl_work(
                        token,
                        job_id,
                        remote_identity=remote_identity,
                    )
                atomic_crawl_transition = True
            else:
                store.reconcile_remote_job(
                    token,
                    job_id,
                    remote_identity=remote_identity,
                    state=state,
                    export_path=evidence.get("export_path"),
                    result=evidence.get("result"),
                )
        except (RemoteIntentConflict, ValueError) as exc:
            # Only a malformed POST-evidence conflict is isolated here.  Other
            # durable conflicts (for example an identity mismatch) retain the
            # existing fail-closed sweep/outer-FAILED contract.  Never record
            # success here; leave the job/crawl for the next bounded retry
            # with an explicit diagnostic.
            if remote_post_evidence_confirmed(job) or "post_attempted" not in str(exc):
                raise
            counters["harvest_conflicts"] = (
                int(counters.get("harvest_conflicts", 0)) + 1
            )
            max_attempts, max_elapsed_seconds, phase = claim_limits[job_id]
            store.record_harvest(
                token,
                job_id,
                elapsed_seconds=evidence_elapsed,
                max_attempts=max_attempts,
                max_elapsed_seconds=max_elapsed_seconds,
                error=f"harvest reconciliation refused: {type(exc).__name__}: {str(exc)[:240]}",
                phase=phase,
            )
            continue
        if manual_crawl_results:
            store.mark_remote_manual(
                token, job_id, "harvest has unresolved provenance mappings"
            )
            for crawl_id, error in manual_crawl_results:
                store.mark_partial_exact_crawl_manual(
                    token,
                    crawl_id,
                    remote_job_id=job_id,
                    remote_identity=remote_identity,
                    error=error,
                    identity_evidence=_identity_evidence_for_crawl(evidence, crawl_id),
                )
        elif state != "PRIORITY_PENDING" and not atomic_crawl_transition:
            if state == "COMPLETED":
                # WP3 fail-closed coverage invariant: never bulk-advance a
                # linked crawl row into COMPLETED with a NULL result.
                _resolve_uncovered_crawl_rows_after_completed_harvest(
                    store, token, job_id, crawl_results, counters
                )
            store.advance_crawl_work_for_job(token, job_id, state)
        retryable_error = (
            str(evidence["retryable_error"])
            if evidence.get("retryable_error")
            else None
        )
        max_attempts, max_elapsed_seconds, phase = claim_limits[job_id]
        store.record_harvest(
            token,
            job_id,
            elapsed_seconds=evidence_elapsed,
            max_attempts=max_attempts,
            max_elapsed_seconds=max_elapsed_seconds,
            error=retryable_error,
            phase=phase,
            phase_succeeded=atomic_crawl_transition,
        )
    return {int(job["id"]) for job in claimed}


def _stage(
    store: DailyAuditStore,
    token: LeaseToken,
    item: Mapping[str, Any],
    stage: str,
    fingerprint: str,
    callback: Callable[[Mapping[str, Any], float], Any] | None,
    budget: TickBudget,
    external_timeout_seconds: float,
    max_attempts: int,
    max_elapsed_seconds: float,
    counters: dict[str, int],
    *,
    retry_caught_errors: bool = True,
    retry_classifier: Callable[[BaseException], bool] | None = None,
    retry_backoff: bool = False,
    wall_clock: Callable[[], datetime] | None = None,
    result_markers: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> bool:
    if not budget.can_start_heavy():
        return False
    work = store.ensure_stage_work(token, int(item["id"]), stage, fingerprint)
    reused = store.reuse_successful_stage_work(token, int(work["id"]))
    if reused is not None:
        work = reused
    if work["state"] == "SUCCESS" and result_markers is not None:
        # A reused SUCCESS whose markers are missing/stale cannot be published;
        # invalidate it so this pass recomputes it within the bounded budget
        # instead of looping between "always reuse" and "always block" (fix 4).
        persisted = _decoded_result_dict(work)
        expected = dict(result_markers(item["row"]))
        if not isinstance(persisted, Mapping) or any(
            persisted.get(key) != value for key, value in expected.items()
        ):
            store.invalidate_stage_work(
                token,
                int(work["id"]),
                reason="model result markers missing or stale for the current input",
            )
            work = store.get_stage_work(int(work["id"])) or work
    if work["state"] == "SUCCESS":
        return True
    if callback is None or not budget.can_start_heavy():
        return False
    if retry_backoff and _durable_retry_backoff_blocks_claim(
        work, wall_clock or (lambda: datetime.now(UTC))
    ):
        return False
    claimed = store.claim_stage_work(token, int(work["id"]), max_attempts=max_attempts, max_elapsed_seconds=max_elapsed_seconds)
    if claimed is None:
        return store.get_stage_work(int(work["id"]))["state"] == "SUCCESS"
    started = budget.monotonic()
    timeout = budget.callback_timeout(
        external_timeout_seconds,
        max_elapsed_seconds - float(claimed["elapsed_seconds"]),
        # Model calls must never be granted the heavy-work reserve tail; Detail
        # keeps its historic semantics (its own claim budget bounds it).
        reserve_seconds=budget.reserve_seconds if stage == "MODEL" else 0.0,
    )
    store.renew_lease(token, max(1, budget.remaining() + budget.reserve_seconds))
    try:
        result = callback(item["row"], timeout)
    except Exception as exc:
        elapsed = budget.monotonic() - started
        # A global CNNC auth outage is not this row's failure: refund the claim's
        # attempt/elapsed consumption so a long outage cannot terminalise a
        # healthy DETAIL backlog.  The diagnostic is still persisted.
        auth_outage = stage == "DETAIL" and _is_auth_outage_failure(exc)
        store.fail_stage_work(
            token, int(work["id"]), elapsed_seconds=elapsed, error=_safe_error(exc),
            retryable=(
                retry_classifier(exc) if retry_classifier is not None else retry_caught_errors
            ),
            max_attempts=max_attempts,
            max_elapsed_seconds=max_elapsed_seconds,
            refund_attempt=auth_outage,
        )
        if auth_outage:
            # Issue #55 F2: the outage is a *tick-level* condition, not this
            # row's failure.  Stop the DETAIL phase here (no further futile
            # per-row requests) and propagate the original diagnostic so
            # ``run_incremental_tick`` reports FAILED with
            # ``CnncAuthUnavailable``; the scheduled closeout classifies it as
            # ``auth`` and stops in WAITING_USER instead of retrying every row
            # and publishing an unverifiable result.  The durable row is already
            # persisted as RETRYABLE_FAILED with its attempt refunded above, so
            # the next tick after a manual re-authentication resumes it.
            raise
        return False
    elapsed = budget.monotonic() - started
    if stage == "MODEL" and elapsed > timeout + MODEL_DEADLINE_TOLERANCE_SECONDS:
        # A response that arrives after the granted deadline is a technical
        # failure, never a SUCCESS (audit fix 3).  It is classified *retryable*
        # (the provider did answer; only our deadline was missed) so a later
        # tick can recover it idempotently instead of permanently manualizing.
        store.fail_stage_work(
            token, int(work["id"]), elapsed_seconds=elapsed,
            error="MODEL_LATE_RESPONSE: model callback returned after its granted deadline",
            retryable=True,
            max_attempts=max_attempts, max_elapsed_seconds=max_elapsed_seconds,
        )
        counters["model_late_results"] = counters.get("model_late_results", 0) + 1
        return False
    if float(claimed["elapsed_seconds"]) + elapsed > max_elapsed_seconds:
        store.fail_stage_work(
            token, int(work["id"]), elapsed_seconds=elapsed,
            error="stage callback exceeded elapsed limit", retryable=retry_caught_errors,
            max_attempts=max_attempts, max_elapsed_seconds=max_elapsed_seconds,
        )
        return False
    if stage == "MODEL" and isinstance(result, Mapping):
        result = {**result, "_customer_attributes_key": customer_attribute_cache_key(collect_customer_attributes(item["row"]))}
        if result_markers is not None:
            result = {**result, **dict(result_markers(item["row"]))}
    store.complete_stage_work(token, int(work["id"]), result)
    counters["detail_requests" if stage == "DETAIL" else "model_attempts"] += 1
    return True


def _is_retryable_model_failure(exc: BaseException) -> bool:
    """Classify transport/infrastructure and response-contract failures as retryable."""
    cause: BaseException = exc
    if isinstance(exc, ModelCallRetryExhaustedError):
        if not isinstance(exc.last_cause, BaseException):
            return False
        cause = exc.last_cause
    if isinstance(cause, ModelResponseContractError):
        return True
    # WP2: gate refusals are transient by construction (a slot will free up /
    # the deadline is the durable budget's own bound), never business failures.
    # Quota-authority failures are also kept retryable: a runtime-root mismatch,
    # a shared-document read error or a quota mismatch is an operator/config
    # condition that must not convert every claimed row of a 10K tick into a
    # durable terminal failure.  The error text names the concrete cause, and
    # the operator restarts the entries with one consistent quota.
    if isinstance(
        cause,
        (
            ModelSlotTimeout,
            ModelBudgetExhausted,
            ModelRateLimitedError,
            ModelGateConfigurationError,
            ProviderQuotaMismatch,
            ProviderQuotaStateError,
            ProviderQuotaUnavailable,
            ProviderQuotaUpdateBusy,
        ),
    ):
        return True
    if isinstance(cause, error.HTTPError):
        return cause.code in {408, 429} or 500 <= cause.code <= 599
    if isinstance(cause, error.URLError):
        reason = cause.reason
        return isinstance(reason, (TimeoutError, ConnectionError))
    return isinstance(cause, (TimeoutError, ConnectionError))


def _is_retryable_detail_failure(exc: BaseException) -> bool:
    """Detail retries follow typed HTTP semantics plus business retries.

    - ``CnncAuthUnavailable`` (and the provider's ``CnncAuthError``): a
      **tick-level auth outage**, explicitly retryable and auth-paused.  It must
      never be classified as a deterministic per-row failure: a global 401 must
      not convert every touched DETAIL row into a terminal failure.
    - ``DetailRequestError``: decided by its HTTP status via
      ``is_retryable_detail_http_status`` (None/408/429/5xx/403/412 retryable;
      other 4xx deterministic and terminal).
    - ``DetailBusinessRetryRequired`` (NOT_FOUND / DETAIL_REQUEST_FAILED /
      DETAIL_PARSE_FAILED): retryable business failure.
    - ``RuntimeConfigurationError``: deterministic misconfiguration, straight
      to terminal.
    - Everything else (TimeoutError, URLError, ...) stays retryable.
    """
    from app.services.incremental_audit_runtime import (
        CnncAuthUnavailable,
        RuntimeConfigurationError,
    )

    if isinstance(exc, CnncAuthUnavailable):
        return True
    if isinstance(exc, customer_price_semantics.DetailRequestError):
        return bool(exc.retryable)
    if isinstance(exc, DetailBusinessRetryRequired):
        return True
    if isinstance(exc, RuntimeConfigurationError):
        return False
    return True


def _is_auth_outage_failure(exc: BaseException) -> bool:
    """``True`` for a tick-level CNNC auth outage (not a per-row data failure).

    Both the runtime wrapper ``CnncAuthUnavailable`` and the provider-side alias
    ``CnncAuthError`` (raised directly by DETAIL's refresh/verify path) are the
    same credential condition; the single classification lives in
    ``app.services.cnnc_auth_outage`` so workflow/closeout/status cannot drift.
    """
    return is_auth_outage_exception(exc)


def _model_retry_backoff_seconds(attempts: int) -> float:
    """Exponential durable-attempt spacing: 60s, 120s, 240s, capped at 300s."""
    if attempts <= 0:
        return 0.0
    return min(60.0 * (2 ** (attempts - 1)), 300.0)


def _durable_retry_backoff_blocks_claim(
    work: Mapping[str, Any], wall_clock: Callable[[], datetime]
) -> bool:
    """True while a RETRYABLE_FAILED stage row is still inside its backoff window.

    The due time is derived entirely from durable state (``updated_at`` plus a
    schedule over ``attempts``), so the spacing survives process restarts and
    needs no schema change.  A wall clock behind the durable failure timestamp
    proves no trustworthy elapsed time; the row stays immediately claimable so
    offline fixed-clock contracts keep their historic behaviour.
    """
    if str(work["state"]) != "RETRYABLE_FAILED":
        return False
    attempts = int(work["attempts"])
    if attempts <= 0:
        return False
    try:
        failed_at = datetime.fromisoformat(str(work["updated_at"]))
    except (TypeError, ValueError):
        return False
    now = wall_clock().astimezone(UTC)
    if now < failed_at:
        return False
    return now < failed_at + timedelta(seconds=_model_retry_backoff_seconds(attempts))


def _config_for_policy(config: "TickConfig", policy: SameProductPolicy) -> "TickConfig":
    """Adopt the pinned policy's bounded model parameters for this pass."""
    if not policy.is_binary:
        if config.matching_policy is LEGACY_POLICY:
            return config
        return replace(config, matching_policy=LEGACY_POLICY)
    bound = policy if policy.model_name else policy.with_model(config.model_name)
    # WP2: the policy may only pick a value at or below the code hard
    # ceiling; the shared helper is the same source the startup log reports.
    # ``model_worker_limit`` is a separate execution cap used by the offline
    # lab when its virtual clock already books aggregate throughput.
    policy_bound = policy_concurrency_bound(bound)
    assert policy_bound is not None  # binary branch above
    effective_concurrency = policy_bound
    if config.model_worker_limit is not None:
        effective_concurrency = min(
            effective_concurrency, int(config.model_worker_limit)
        )
    return replace(
        config,
        matching_policy=bound,
        model_name=bound.model_name or config.model_name,
        model_prompt_version=BINARY_PROMPT_VERSION,
        model_schema_version=BINARY_SCHEMA_VERSION,
        model_batch_size=bound.batch_size,
        model_max_concurrency=effective_concurrency,
        model_max_attempts=bound.max_attempts,
        model_max_elapsed_seconds=bound.max_elapsed_seconds,
        model_timeout_seconds=bound.request_timeout_seconds,
    )


def _model_result_markers(config: "TickConfig", row: Mapping[str, Any]) -> dict[str, str]:
    """Locally generated markers proving *which* input produced a success.

    Computed by the orchestrator from the input it actually sent - never read
    from the model - and validated by the finalizer before any row is
    published.  Legacy runs get an empty mapping so their persisted shape is
    unchanged.
    """
    policy: SameProductPolicy = config.matching_policy
    if not policy.is_binary:
        return {}
    attributes = collect_customer_attributes(row)
    return {
        "_matching_contract_hash": policy.contract_hash,
        "_matching_model": config.model_name,
        "_model_input_fingerprint": model_input_fingerprint(
            policy,
            config.model_name,
            str(row.get("queryStr") or "").strip(),
            str(row.get("skuName") or "").strip(),
            attributes,
        ),
    }


def _model_cache_attributes_key(config: "TickConfig", row: Mapping[str, Any]) -> str | None:
    """Attribute component of the MODEL cache key, new policy only.

    Legacy must keep the production-original key (no attribute component) so a
    pre-deploy SUCCESS stays reusable (audit fix 4).
    """
    if not config.matching_policy.is_binary:
        return None
    return customer_attribute_cache_key(collect_customer_attributes(row))


def _model_markers_are_valid(config: "TickConfig", row: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """Do persisted markers prove this result belongs to the current input?"""
    policy: SameProductPolicy = config.matching_policy
    if not policy.is_binary:
        return True
    markers = _model_result_markers(config, row)
    return (
        result.get("_matching_contract_hash") == markers["_matching_contract_hash"]
        and result.get("_matching_model") == markers["_matching_model"]
        and result.get("_model_input_fingerprint") == markers["_model_input_fingerprint"]
    )


def _is_rate_limited(exc: BaseException) -> bool:
    """A 429 (or a durable-breaker refusal) stops new dispatch in this tick.

    The durable breaker itself is written by the model execution gate at the
    HTTP boundary, so it is already in effect for every entry point; this
    helper only decides whether the current tick stops claiming new batches.
    """
    cause: BaseException = exc
    if isinstance(cause, ModelCallRetryExhaustedError) and isinstance(
        cause.last_cause, BaseException
    ):
        cause = cause.last_cause
    if isinstance(cause, ModelRateLimitedError):
        return True
    return isinstance(cause, error.HTTPError) and cause.code == 429


class AttributeEvidenceRequired(RuntimeError):
    """A binary-policy row's Detail result carries no verified attribute evidence.

    Raised at the Detail boundary so the row stays in a bounded *technical*
    state (retryable -> terminal).  It must never fall through to a title-only
    model call and must never become a business ``NOT_SAME``.
    """


#: Detail business states that legitimately need no attribute evidence: the
#: authoritative customer snapshot proved this document does not exist.
ATTRIBUTE_EVIDENCE_EXEMPT_DETAIL_STATUSES = frozenset({"CUSTOMER_NOT_FOUND"})


def _detail_callback_for_policy(
    callback: Callable[[Mapping[str, Any], float], Any] | None,
    policy: SameProductPolicy,
) -> Callable[[Mapping[str, Any], float], Any] | None:
    """Wrap the Detail callback with the new policy's attribute admission rule."""
    if callback is None or not policy.is_binary:
        return callback

    def checked(row: Mapping[str, Any], timeout: float) -> Any:
        result = callback({**row, "matchingPolicy": policy.policy_version}, timeout)
        if not isinstance(result, Mapping):
            raise AttributeEvidenceRequired("detail result is not a mapping")
        status = str(result.get("customerPriceStatus") or "")
        if status in ATTRIBUTE_EVIDENCE_EXEMPT_DETAIL_STATUSES:
            return result
        if not attribute_evidence_is_verified(result):
            raise AttributeEvidenceRequired(
                f"no verified attribute evidence for detail status {status or 'UNKNOWN'}"
            )
        return result

    return checked


def _model_items_with_retry_backlog(
    store: DailyAuditStore,
    token: LeaseToken,
    current_items: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Keep same-day retryable MODEL work claimable across later snapshots."""
    result = list(current_items)
    current_ids = {int(item["id"]) for item in current_items}
    retryable = store.list_stage_work(
        token, stage="MODEL", states={"RETRYABLE_FAILED"}
    )
    for work in retryable:
        item_id = int(work["audit_item_id"])
        if item_id in current_ids:
            continue
        item = store.get_audit_item(item_id)
        if item is None:
            raise ValueError(f"retryable MODEL work has no audit item: {work['id']}")
        item["row"] = json.loads(str(item["row_json"]))
        result.append(item)
    return result


def _stage_model_batches(
    store: DailyAuditStore,
    token: LeaseToken,
    items: Sequence[Mapping[str, Any]],
    config: TickConfig,
    callback: Callable[[Sequence[Mapping[str, Any]], float], Mapping[int, Any]],
    budget: TickBudget,
    counters: dict[str, int],
    wall_clock: Callable[[], datetime] | None = None,
) -> None:
    """Claim/reuse durable MODEL work and make at most one HTTP call per batch.

    WP2 deadlines (all three are enforced in the monitor loop, never only in a
    ``finally`` that a hung worker can make unreachable):

    * per-task: a batch that outlives ``granted + tolerance`` is abandoned,
      settled as a retryable ``ModelSettleDeadlineExceeded`` and its late result
      is never published (sequence tombstone);
    * global: new dispatches stop at ``model_phase_deadline`` (usable tick
      window minus the heavy-work reserve and a small join grace);
    * join: threads are joined with a real-clock bound only; Python threads
      cannot be force-killed, so a still-running worker keeps its gate slot
      until its socket timeout expires while the tick returns.

    Durable claims, lease renewals and completion/failure writes always happen
    on the calling thread.  When ``config.model_max_concurrency`` exceeds one,
    the per-batch HTTP callbacks fan out over explicit worker threads; each
    batch is claimed before dispatch and checkpointed by the caller as it
    settles, so SQLite stays single-writer and no worker ever touches the store.
    """
    fixed_wall_clock = wall_clock or (lambda: datetime.now(UTC))
    # Usable model window: never grant the heavy-work reserve tail, and keep a
    # small grace for settlement/checkpoint writes inside the tick budget.
    usable_seconds = max(0.0, budget.remaining() - budget.reserve_seconds)
    if usable_seconds <= 0.0:
        return
    join_grace = min(MODEL_PHASE_JOIN_GRACE_SECONDS, usable_seconds * 0.1)
    model_phase_deadline = budget.monotonic() + max(0.0, usable_seconds - join_grace)
    # Real-clock hard bound: an injected/frozen monotonic clock must never turn
    # a hung provider call into an unbounded tick.
    real_started = time.monotonic()
    real_hard_deadline = real_started + usable_seconds + join_grace + 5.0
    run_dir = Path(str(getattr(store, "path", "state.sqlite3"))).parent
    gate = get_gate()
    # Single in-process concurrency authority: the tick's effective value can
    # only lower the code hard ceiling configured elsewhere.
    gate.configure(limit=config.model_max_concurrency)

    def _batch_key(claimed_groups: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]]) -> str:
        work_ids = sorted(
            int(work["id"]) for group in claimed_groups for _item, work in group
        )
        payload = "|".join(
            [
                config.business_date,
                config.model_name,
                config.model_prompt_version,
                config.model_schema_version,
                *[str(work_id) for work_id in work_ids],
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _batch_row_count(
        claimed_groups: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]],
    ) -> int:
        return sum(len(group) for group in claimed_groups)

    def _write_batch_audit(
        batch_key: str,
        row_count: int,
        started_at: float,
        outcome: str,
        counts: Mapping[str, int],
    ) -> None:
        try:
            gate.write_batch_audit(
                ModelScope(
                    source="tick",
                    business_date=config.business_date,
                    batch_key=batch_key,
                    row_count=row_count,
                    run_dir=run_dir,
                    model_name=config.model_name,
                ),
                outcome=outcome,
                duration_ms=max(0.0, (time.monotonic() - started_at) * 1000.0),
                counts=counts,
            )
        except Exception:  # noqa: BLE001 - audit is observability, never control flow
            pass

    # Coarse per-tick persistence timers (monitoring only; never control flow).
    # Reported in the tick counters, so the dashboard can show the latest run's
    # model claim/complete cost without adding any per-row telemetry write.
    persist_claim_ms = 0.0
    persist_settle_ms = 0.0
    persist_batches = 0

    grouped: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = {}
    entries: list[tuple[int, str, str]] = []
    fingerprints: dict[int, str] = {}
    for item in items:
        fingerprint = model_fingerprint(
            item["row"], config.model_name, config.model_prompt_version, config.model_schema_version,
            attributes_key=_model_cache_attributes_key(config, item["row"]),
        )
        entries.append((int(item["id"]), "MODEL", fingerprint))
        fingerprints[int(item["id"])] = fingerprint
    # One batched transaction for ensure+reuse keeps hundreds of rows from
    # paying one fsync commit each; the lease-owning thread stays the only
    # writer.
    if not entries or not budget.can_start_heavy():
        return
    ensured = store.ensure_stage_work_batch(token, entries)
    reuse_ids = [
        int(work["id"])
        for item_id, work in ensured.items()
        if work["state"] != "SUCCESS"
    ]
    reused = store.reuse_successful_stage_work_batch(token, reuse_ids) if reuse_ids else {}
    for item in items:
        item_id = int(item["id"])
        work = ensured[item_id]
        reused_work = reused.get(int(work["id"]))
        if reused_work is not None:
            work = reused_work
        if work["state"] == "SUCCESS" and config.matching_policy.is_binary:
            # Reused SUCCESS must prove it belongs to this exact input.  A stale
            # or marker-less result is invalidated so this pass recomputes it
            # within the bounded budget instead of blocking every later
            # finalize (audit fix 4).
            persisted = _decoded_result_dict(work)
            if not isinstance(persisted, Mapping) or not _model_markers_are_valid(
                config, item["row"], persisted
            ):
                store.invalidate_stage_work(
                    token,
                    int(work["id"]),
                    reason="model result markers missing or stale for the current input",
                )
                work = store.get_stage_work(int(work["id"])) or work
        if work["state"] != "SUCCESS":
            grouped.setdefault(fingerprints[item_id], []).append((item, work))

    def claim_batch_groups(
        batch: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]],
    ) -> list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]]:
        """Claim one whole model batch in a single transaction.

        Claiming group-by-group made dispatch pacing dominate a 1,000-row model
        phase (one fsync transaction per candidate).  The durable checks are
        unchanged: every candidate is backoff-filtered first, then claimed with
        one ``claim_stage_work_batch`` transaction, and groups that did not win
        a claim are dropped.
        """
        pair_by_work_id: dict[int, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
        eligible_ids: list[int] = []
        seen_ids: set[int] = set()
        for group in batch:
            for item, work in group:
                work_id = int(work["id"])
                if work_id in seen_ids:
                    # Exact duplicate snapshot members share one durable audit
                    # item: claim/complete it exactly once, never twice.
                    continue
                seen_ids.add(work_id)
                if _durable_retry_backoff_blocks_claim(
                    work, wall_clock or (lambda: datetime.now(UTC))
                ):
                    continue
                pair_by_work_id[work_id] = (item, work)
                eligible_ids.append(work_id)
        if not eligible_ids:
            return []
        claim_started = time.perf_counter()
        claimed_rows = store.claim_stage_work_batch(
            token,
            eligible_ids,
            max_attempts=config.model_max_attempts,
            max_elapsed_seconds=config.model_max_elapsed_seconds,
            # Lease validation + extension ride the same immediate transaction
            # as the claim.  The MODEL hot path (batch size 1) therefore pays
            # claim -> complete (2 commits) instead of claim -> renew ->
            # complete (3 commits); fencing is unchanged.
            renew_lease_ttl=max(1, budget.remaining() + budget.reserve_seconds),
        )
        nonlocal persist_claim_ms
        persist_claim_ms += (time.perf_counter() - claim_started) * 1000.0
        claimed_by_id = {int(row["id"]): row for row in claimed_rows}
        claimed_groups: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = []
        emitted: set[int] = set()
        for group in batch:
            claimed_group: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
            for _item, work in group:
                work_id = int(work["id"])
                if work_id in claimed_by_id and work_id not in emitted:
                    emitted.add(work_id)
                    claimed_group.append((pair_by_work_id[work_id][0], claimed_by_id[work_id]))
            if claimed_group:
                claimed_groups.append(claimed_group)
        return claimed_groups

    def settle_batch(
        claimed_groups: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]],
        elapsed: float,
        outcome: tuple[str, Any],
        granted_timeout: float,
    ) -> dict[str, int]:
        nonlocal persist_settle_ms, persist_batches
        settle_started = time.perf_counter()
        kind, payload = outcome
        counts = {"success": 0, "retryable": 0, "terminal": 0, "late": 0}
        late_retryable = False
        if kind == "error":
            exc = payload
            # A worker abandoned at its per-task/global deadline is a
            # *retryable* technical failure: the provider may have answered,
            # only our deadline was missed.  It becomes terminal only when the
            # durable attempts/elapsed budget is spent.
            if isinstance(exc, ModelSettleDeadlineExceeded):
                retryable = True
                error_text = f"MODEL_SETTLE_DEADLINE: {_safe_error(exc)}"
            else:
                retryable = _is_retryable_model_failure(exc)
                error_text = _safe_error(exc)
            failures: list[tuple[int, float, str, bool]] = []
            for group in claimed_groups:
                for _item, work in group:
                    failures.append((int(work["id"]), elapsed, error_text, retryable))
                    counts["retryable" if retryable else "terminal"] += 1
            if failures:
                store.fail_stage_work_batch(
                    token,
                    failures,
                    max_attempts=config.model_max_attempts,
                    max_elapsed_seconds=config.model_max_elapsed_seconds,
                )
        else:
            results = payload
            completions: list[tuple[int, Any]] = []
            overruns: list[tuple[int, float, str, bool]] = []
            completed_ids: set[int] = set()
            overrun_ids: set[int] = set()
            for index, group in enumerate(claimed_groups):
                for _item, work in group:
                    work_id = int(work["id"])
                    if work_id in completed_ids or work_id in overrun_ids:
                        # Exact duplicate snapshot members share one durable
                        # audit item: settle it exactly once.
                        continue
                    if elapsed > granted_timeout + MODEL_DEADLINE_TOLERANCE_SECONDS:
                        # Late result: never accepted as SUCCESS (audit fix 3),
                        # but classified retryable so a later tick recovers it.
                        overruns.append((
                            work_id, elapsed,
                            "MODEL_LATE_RESPONSE: model callback returned after its granted deadline",
                            True,
                        ))
                        overrun_ids.add(work_id)
                        counts["late"] += 1
                        counts["retryable"] += 1
                        late_retryable = True
                    elif float(work["elapsed_seconds"]) + elapsed > config.model_max_elapsed_seconds:
                        overruns.append((work_id, elapsed, "stage callback exceeded elapsed limit", False))
                        overrun_ids.add(work_id)
                        counts["terminal"] += 1
                    else:
                        result = {
                            **results[index],
                            "_customer_attributes_key": customer_attribute_cache_key(collect_customer_attributes(_item["row"])),
                            **_model_result_markers(config, _item["row"]),
                        }
                        completions.append((work_id, result))
                        completed_ids.add(work_id)
                        counts["success"] += 1
            if completions:
                store.complete_stage_work_batch(token, completions)
            if overruns:
                store.fail_stage_work_batch(
                    token, overruns,
                    max_attempts=config.model_max_attempts,
                    max_elapsed_seconds=config.model_max_elapsed_seconds,
                )
        if late_retryable:
            counters["model_late_results"] = counters.get("model_late_results", 0) + 1
        counters["model_attempts"] = counters.get("model_attempts", 0) + 1
        counters["model_batches"] = counters.get("model_batches", 0) + 1
        if counts["success"]:
            counters["model_success_batches"] = counters.get("model_success_batches", 0) + 1
        persist_settle_ms += (time.perf_counter() - settle_started) * 1000.0
        persist_batches += 1
        return counts

    def dispatch_callback(claimed_groups: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]], timeout: float) -> tuple[str, Any]:
        try:
            results = callback([group[0][0]["row"] for group in claimed_groups], timeout)
            expected_indexes = set(range(len(claimed_groups)))
            if not isinstance(results, Mapping) or set(results) != expected_indexes:
                raise ValueError("model_batch must return exactly one result for every request index")
            return ("ok", results)
        except Exception as exc:  # settled by the caller on the main thread
            return ("error", exc)

    groups = list(grouped.values())
    batches = [
        groups[start:start + config.model_batch_size]
        for start in range(0, len(groups), config.model_batch_size)
    ]
    if not batches:
        return
    concurrency = max(1, min(int(config.model_max_concurrency), len(batches)))
    concurrency = min(concurrency, HARD_MODEL_MAX_CONCURRENCY)

    def _dispatch_with_scope(
        claimed_groups: list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]],
        timeout: float,
    ) -> tuple[str, Any]:
        batch_key = _batch_key(claimed_groups)
        with model_scope(
            source="tick",
            business_date=config.business_date,
            batch_key=batch_key,
            row_count=_batch_row_count(claimed_groups),
            run_dir=run_dir,
            deadline_monotonic=model_phase_deadline,
            model_name=config.model_name,
        ):
            return dispatch_callback(claimed_groups, timeout)

    if concurrency == 1:
        for batch in batches:
            if time.monotonic() >= real_hard_deadline:
                break
            if budget.monotonic() >= model_phase_deadline or not budget.can_start_heavy():
                break
            claimed_groups = claim_batch_groups(batch)
            if not claimed_groups:
                continue
            stage_remaining = min(
                config.model_max_elapsed_seconds - float(work["elapsed_seconds"])
                for group in claimed_groups for _item, work in group
            )
            timeout = budget.callback_timeout(
                config.effective_model_timeout_seconds,
                stage_remaining,
                reserve_seconds=budget.reserve_seconds,
            )
            if timeout <= 0.0:
                # No HTTP request may be made; return the durable claim to a
                # retryable state instead of leaving it CLAIMED forever.
                settle_batch(
                    claimed_groups,
                    0.0,
                    (
                        "error",
                        ModelBudgetExhausted(
                            "model phase budget exhausted before dispatch"
                        ),
                    ),
                    0.0,
                )
                break
            started_monotonic = budget.monotonic()
            started_real = time.monotonic()
            batch_key = _batch_key(claimed_groups)
            row_count = _batch_row_count(claimed_groups)
            outcome = _dispatch_with_scope(claimed_groups, timeout)
            elapsed = budget.monotonic() - started_monotonic
            counts = settle_batch(claimed_groups, elapsed, outcome, timeout)
            _write_batch_audit(
                batch_key,
                row_count,
                started_real,
                "ok" if outcome[0] == "ok" else "error",
                counts,
            )
            if outcome[0] == "error" and _is_rate_limited(outcome[1]):
                # 429 (or a durable-breaker refusal): stop dispatching new
                # batches in this tick; the durable breaker decides when the
                # next tick may probe.  Inflight requests settle normally.
                counters["model_rate_limited"] = counters.get("model_rate_limited", 0) + 1
                return
        return

    max_inflight = 0
    inflight: dict[
        int,
        tuple[
            list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]],
            float,
            float,
            float,
            str,
            int,
        ],
    ] = {}
    completed: dict[int, tuple[str, Any]] = {}
    abandoned: set[int] = set()
    completed_lock = threading.Lock()
    completed_event = threading.Event()
    # ThreadPoolExecutor's idle-semaphore heuristic under-spawns workers when
    # dispatches are paced by main-thread claim transactions, silently halving
    # real concurrency against a slow provider.  Explicit worker threads keep
    # the concurrency bound exact.
    work_queue: queue.SimpleQueue[
        tuple[
            int,
            list[list[tuple[Mapping[str, Any], Mapping[str, Any]]]],
            float,
            str,
            int,
        ]
        | None
    ] = queue.SimpleQueue()
    fatal_error: list[BaseException] = []

    def batch_worker() -> None:
        while True:
            entry = work_queue.get()
            if entry is None:
                return
            sequence, claimed_groups, timeout, batch_key, row_count = entry
            try:
                with model_scope(
                    source="tick",
                    business_date=config.business_date,
                    batch_key=batch_key,
                    row_count=row_count,
                    run_dir=run_dir,
                    deadline_monotonic=model_phase_deadline,
                    model_name=config.model_name,
                ):
                    outcome = dispatch_callback(claimed_groups, timeout)
            except BaseException as exc:  # re-raised on the lease-owning thread
                with completed_lock:
                    fatal_error.append(exc)
                completed_event.set()
                return
            with completed_lock:
                completed[sequence] = outcome
            completed_event.set()

    workers = [
        threading.Thread(target=batch_worker, name="model-batch-worker", daemon=True)
        for _ in range(concurrency)
    ]
    batch_index = 0
    try:
        for worker in workers:
            worker.start()
        sequence = 0
        while True:
            now_monotonic = budget.monotonic()
            now_real = time.monotonic()
            while (
                batch_index < len(batches)
                and len(inflight) < concurrency
                and now_monotonic < model_phase_deadline
                and now_real < real_hard_deadline
                and budget.can_start_heavy()
            ):
                batch = batches[batch_index]
                batch_index += 1
                claimed_groups = claim_batch_groups(batch)
                if not claimed_groups:
                    continue
                stage_remaining = min(
                    config.model_max_elapsed_seconds - float(work["elapsed_seconds"])
                    for group in claimed_groups for _item, work in group
                )
                timeout = budget.callback_timeout(
                    config.effective_model_timeout_seconds,
                    stage_remaining,
                    reserve_seconds=budget.reserve_seconds,
                )
                if timeout <= 0.0:
                    # Never leave a claimed batch undispatched: settle it as a
                    # retryable budget technical failure (no HTTP was sent).
                    settle_batch(
                        claimed_groups,
                        0.0,
                        (
                            "error",
                            ModelBudgetExhausted(
                                "model phase budget exhausted before dispatch"
                            ),
                        ),
                        0.0,
                    )
                    batch_index = len(batches)
                    break
                started_monotonic = budget.monotonic()
                started_real = time.monotonic()
                batch_key = _batch_key(claimed_groups)
                row_count = _batch_row_count(claimed_groups)
                work_queue.put((sequence, claimed_groups, timeout, batch_key, row_count))
                inflight[sequence] = (
                    claimed_groups,
                    started_monotonic,
                    started_real,
                    timeout,
                    batch_key,
                    row_count,
                )
                sequence += 1
                max_inflight = max(max_inflight, len(inflight))
                now_monotonic = budget.monotonic()
                now_real = time.monotonic()

            if inflight:
                completed_event.wait(timeout=0.05)
                completed_event.clear()
            with completed_lock:
                if fatal_error:
                    raise fatal_error[0]
                ready = sorted(completed)
                outcomes = [(item, completed.pop(item)) for item in ready]
            for item, outcome in outcomes:
                entry_state = inflight.pop(item, None)
                if entry_state is None:
                    # Tombstone: this sequence was already abandoned at its
                    # deadline; its late result must never be published.
                    continue
                (
                    claimed_groups,
                    started_monotonic,
                    started_real,
                    granted_timeout,
                    batch_key,
                    row_count,
                ) = entry_state
                elapsed = budget.monotonic() - started_monotonic
                counts = settle_batch(claimed_groups, elapsed, outcome, granted_timeout)
                _write_batch_audit(
                    batch_key,
                    row_count,
                    started_real,
                    "ok" if outcome[0] == "ok" else "error",
                    counts,
                )
                if outcome[0] == "error" and _is_rate_limited(outcome[1]):
                    # 429: stop dispatching new batches; inflight ones settle.
                    counters["model_rate_limited"] = counters.get("model_rate_limited", 0) + 1
                    batch_index = len(batches)

            # Per-task deadline sweep.  Checked in the monitor loop (not only in
            # a ``finally``), so a worker that ignores its granted timeout can
            # never make the tick wait forever.  Both the injected budget clock
            # and the real clock bound the wait.
            now_monotonic = budget.monotonic()
            now_real = time.monotonic()
            for item in list(inflight):
                (
                    claimed_groups,
                    started_monotonic,
                    started_real,
                    granted_timeout,
                    batch_key,
                    row_count,
                ) = inflight[item]
                elapsed_budget = now_monotonic - started_monotonic
                elapsed_real = now_real - started_real
                if (
                    elapsed_budget
                    > granted_timeout + MODEL_DEADLINE_TOLERANCE_SECONDS
                    or elapsed_real
                    > granted_timeout + MODEL_DEADLINE_TOLERANCE_SECONDS
                ):
                    del inflight[item]
                    abandoned.add(item)
                    deadline_elapsed = max(0.0, min(elapsed_budget, elapsed_real))
                    counts = settle_batch(
                        claimed_groups,
                        deadline_elapsed,
                        (
                            "error",
                            ModelSettleDeadlineExceeded(
                                "model worker exceeded its per-task deadline"
                            ),
                        ),
                        granted_timeout,
                    )
                    counters["model_abandoned"] = counters.get("model_abandoned", 0) + 1
                    counters["model_settle_timeouts"] = (
                        counters.get("model_settle_timeouts", 0) + 1
                    )
                    _write_batch_audit(
                        batch_key, row_count, started_real, "abandoned", counts
                    )

            now_monotonic = budget.monotonic()
            now_real = time.monotonic()
            if now_monotonic >= model_phase_deadline or now_real >= real_hard_deadline:
                # Global deadline: no new dispatch; already-inflight batches are
                # still settled (or abandoned by the per-task sweep above).
                batch_index = len(batches)
            if batch_index >= len(batches) and not inflight:
                break
    finally:
        for _worker in workers:
            work_queue.put(None)
        # Real-clock join only: never let an injected/frozen budget clock turn
        # this into an unbounded wait.  Python threads cannot be force-killed;
        # a still-running worker keeps its provider connection and gate slot
        # until its socket timeout expires, but it can never write durable
        # state (only this thread does) nor publish its late result.
        join_deadline_real = time.monotonic() + 0.5
        for worker in workers:
            worker.join(
                timeout=max(0.0, min(0.5, join_deadline_real - time.monotonic()))
            )
        with completed_lock:
            # Late completions for abandoned sequences are dropped here; they
            # are never handed to settle_batch.
            for stale_sequence in list(completed):
                if stale_sequence in abandoned or stale_sequence not in inflight:
                    completed.pop(stale_sequence, None)
        for item, entry_state in list(inflight.items()):
            (
                claimed_groups,
                started_monotonic,
                started_real,
                granted_timeout,
                batch_key,
                row_count,
            ) = entry_state
            elapsed = max(0.0, budget.monotonic() - started_monotonic)
            counts = settle_batch(
                claimed_groups,
                elapsed,
                (
                    "error",
                    ModelSettleDeadlineExceeded(
                        "model worker did not settle before the join deadline"
                    ),
                ),
                max(0.0, granted_timeout),
            )
            inflight.pop(item, None)
            counters["model_abandoned"] = counters.get("model_abandoned", 0) + 1
            counters["model_settle_timeouts"] = counters.get("model_settle_timeouts", 0) + 1
            _write_batch_audit(batch_key, row_count, started_real, "abandoned", counts)
    counters["model_max_inflight"] = max(counters.get("model_max_inflight", 0), max_inflight)
    counters["model_claim_ms"] = counters.get("model_claim_ms", 0) + int(round(persist_claim_ms))
    counters["model_complete_ms"] = counters.get("model_complete_ms", 0) + int(round(persist_settle_ms))
    counters["model_persist_ms"] = (
        counters.get("model_persist_ms", 0)
        + int(round(persist_claim_ms + persist_settle_ms))
    )
    counters["model_persist_batches"] = counters.get("model_persist_batches", 0) + persist_batches
    quota_io = provider_quota_io_stats()
    counters["provider_quota_read_retries"] = int(quota_io.get("read_retries", 0))
    counters["provider_quota_read_failures"] = int(quota_io.get("read_failures", 0))
    counters["provider_quota_write_retries"] = int(quota_io.get("write_retries", 0))
    counters["provider_quota_write_failures"] = int(quota_io.get("write_failures", 0))


def _crawl_anchor_utc(value: object) -> datetime | None:
    """Parse a durable ``pending_since`` anchor, or ``None`` if unusable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _crawl_orphan_source_row(
    crawl: Mapping[str, Any],
    rows_by_identity: Mapping[tuple[str, str, str, str, str], Mapping[str, Any]],
) -> tuple[Mapping[str, Any] | None, str]:
    """Recover a usable source row for an unbound pending crawl.

    Prefers the current authoritative snapshot row (matched on the durable
    crawl identity) and otherwise the durable crawl columns themselves.  The
    durable fallback lets pre-migration rows without ``source_row_json`` still
    be planned/submitted instead of raising and wedging the whole tick.  It
    deliberately omits ``__crawl_required`` so the production planner resolves
    the mall through the existing URL->mall mapping and never re-uses a stale
    persisted mall policy that the durable row does not carry.
    """
    raw = crawl.get("source_row_json")
    if raw:
        try:
            decoded = json.loads(str(raw))
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, Mapping) and decoded:
            return decoded, "snapshot_json"
    key = (
        str(crawl.get("mall_key") or ""),
        str(crawl.get("source_id") or ""),
        str(crawl.get("sku_id") or ""),
        str(crawl.get("exact_url") or "").strip(),
        str(crawl.get("backend_version") or ""),
    )
    current = rows_by_identity.get(key)
    if current is not None:
        return current, "current_snapshot"
    backend = str(crawl.get("backend_version") or "")
    if backend not in {"legacy-v1", "batch-url-v1"}:
        return None, "unrecoverable"
    source_id = str(crawl.get("source_id") or "")
    return (
        {
            "vCommodityId": source_id,
            "documentId": source_id,
            "skuId": str(crawl.get("sku_id") or ""),
            "extLink": str(crawl.get("exact_url") or ""),
            "__crawl_backend_version": backend,
            "__crawl_mall_key": str(crawl.get("mall_key") or ""),
        },
        "durable_columns",
    )


def _eligible_crawl_rows_by_identity(
    eligible_items: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str, str, str, str], Mapping[str, Any]]:
    """Index current snapshot rows by the durable crawl identity tuple."""
    rows: dict[tuple[str, str, str, str, str], Mapping[str, Any]] = {}
    for item in eligible_items:
        row = item.get("row") if isinstance(item, Mapping) else None
        if not isinstance(row, Mapping):
            continue
        mall = str(row.get("__crawl_mall_key") or "")
        source = str(row.get("vCommodityId") or row.get("documentId") or "")
        sku = str(row.get("skuId") or "")
        url = str(row.get("extLink") or "").strip()
        backend = str(row.get("__crawl_backend_version") or "")
        if not (mall and source and sku and url and backend):
            continue
        rows.setdefault((mall, source, sku, url, backend), row)
    return rows


def _record_crawl_budget_stop(
    store: DailyAuditStore,
    token: LeaseToken,
    counters: dict[str, int],
    wall_clock: Callable[[], datetime],
    stage: str,
) -> None:
    """Record an explicit budget-short submit delay (never silent).

    Only called on the exhausted-budget path (rare), so the extra read-only
    listing is bounded to those passes.  ``members`` counts durable ready crawl
    rows left unbound or linked to an undispatched SUBMIT_INTENT job.
    """
    counters["crawl_submit_defer_reason_budget_insufficient"] = (
        counters.get("crawl_submit_defer_reason_budget_insufficient", 0) + 1
    )
    counters["crawl_submit_deferred_budget_passes"] = (
        counters.get("crawl_submit_deferred_budget_passes", 0) + 1
    )
    counters["crawl_submit_budget_stop_" + stage] = (
        counters.get("crawl_submit_budget_stop_" + stage, 0) + 1
    )
    try:
        crawls = store.list_crawl_work(token)
        intents = store.list_remote_jobs(token, states={"SUBMIT_INTENT"})
    except Exception:  # noqa: BLE001 - observability must never mask the budget stop
        return
    intent_ids = {int(job["id"]) for job in intents}
    deferred = [
        crawl
        for crawl in crawls
        if (
            crawl.get("remote_job_id") is None
            and str(crawl.get("state")) in {"PENDING", "RETRYABLE_FAILED"}
        )
        or (
            crawl.get("remote_job_id") is not None
            and int(crawl["remote_job_id"]) in intent_ids
        )
    ]
    counters["crawl_submit_deferred_budget_members"] = len(deferred)
    counters["crawl_submit_deferred_budget_intents"] = len(intents)
    now = wall_clock().astimezone(UTC)
    ages = [
        max(0.0, (now - anchor).total_seconds())
        for anchor in (
            _crawl_anchor_utc(crawl.get("pending_since")) for crawl in deferred
        )
        if anchor is not None and anchor <= now
    ]
    if ages:
        counters["crawl_submit_oldest_pending_age_seconds"] = max(
            counters.get("crawl_submit_oldest_pending_age_seconds", 0),
            int(round(max(ages))),
        )


def _crawl_submit_flush_reason(
    crawls: Sequence[Mapping[str, Any]],
    now: datetime,
    config: TickConfig,
) -> str | None:
    """Why pending crawl work must be submitted now, or ``None`` to defer it.

    Pure policy seam: only the release decision lives here.  Grouping and
    slicing remain with the existing planner/adapter so different malls or
    source identities can never be merged by this logic.

    Same-tick mode (the production default) never returns ``None``: every ready
    member is released in the pass that sees it.  Cross-tick holding exists
    only when a caller explicitly opts in with
    ``crawl_submit_same_tick_only=False``.
    """
    if not config.crawl_submit_aggregation_enabled:
        return "disabled"
    if config.crawl_submit_same_tick_only:
        # The caller may relabel this to historical_pending/age_unknown when
        # the combined set contains rows that predate this pass.
        return "same_tick"
    cutoff = config.cutoff_utc
    if cutoff is not None and now >= cutoff - timedelta(
        seconds=config.crawl_submit_cutoff_lead_seconds
    ):
        return "near_cutoff"
    counts: dict[str, int] = {}
    for crawl in crawls:
        mall = str(crawl.get("mall_key") or "")
        counts[mall] = counts.get(mall, 0) + 1
    if counts and max(counts.values()) >= int(config.crawl_submit_target_members):
        return "batch_target"
    if (
        config.crawl_submit_low_flow_threshold_members > 0
        and sum(counts.values()) <= int(config.crawl_submit_low_flow_threshold_members)
    ):
        return "low_flow"
    for crawl in crawls:
        raw = crawl.get("pending_since")
        if not raw:
            # Pre-migration / externally-created pending work has no anchor;
            # submit it immediately instead of deferring with unknown age.
            return "age_unknown"
        try:
            anchored = datetime.fromisoformat(str(raw)).astimezone(UTC)
        except (TypeError, ValueError):
            return "age_unknown"
        if anchored > now:
            # A clock behind the durable anchor cannot prove elapsed wait;
            # flush instead of holding the item indefinitely.
            return "age_unknown"
        if (now - anchored).total_seconds() >= config.crawl_submit_max_wait_seconds:
            return "max_wait"
    return None


def _submit(
    store: DailyAuditStore,
    token: LeaseToken,
    eligible_items: Sequence[Mapping[str, Any]],
    config: TickConfig,
    deps: TickDependencies,
    budget: TickBudget,
    counters: dict[str, int],
) -> bool:
    """Plan and dispatch crawl work; report whether the pass ran to completion.

    Returns ``True`` only when the submit capability was wired, the remote-stall
    gate allowed planning, and the planning loop finished without a budget
    stop — i.e. the planner had a full execution opportunity for the items it
    was given.  The caller persists that evidence as the durable
    ``submit_pass_snapshot_id`` metric so status can tell a still-pending
    planning window from a proven unplannable row.
    """
    if deps.submit_crawl is None:
        return False
    if not budget.can_start_heavy():
        _record_crawl_budget_stop(
            store, token, counters, deps.wall_clock, "before_planning"
        )
        return False
    # The gate must run before any claim: a claimed submission that is then
    # abandoned would durably burn post_attempted evidence as SUBMIT_UNKNOWN.
    gate_reason = deps.submit_gate() if deps.submit_gate is not None else None
    if gate_reason:
        counters["submit_paused"] = counters.get("submit_paused", 0) + 1
        return False

    # Small callers/tests may supply a partial counter mapping, while the
    # normal tick always passes _empty_counters().  Never let a valid dispatch
    # crash after the durable claim merely because one of these keys is absent.
    for counter_name in ("crawl_submitted", "submit_unknown", "submit_not_attempted"):
        counters.setdefault(counter_name, 0)

    def dispatch(job: Mapping[str, Any], crawls: Sequence[Mapping[str, Any]]) -> bool:
        """Dispatch one durable intent; ``False`` means budget ran out first."""
        if not budget.can_start_heavy():
            return False
        claim = store.claim_remote_submission(token, int(job["id"]))
        if claim is None:
            return True
        store.renew_lease(token, max(1, budget.remaining() + budget.reserve_seconds))
        try:
            result = deps.submit_crawl(claim, crawls, budget.callback_timeout(config.external_timeout_seconds))
        except SubmitNotAttemptedError as exc:
            # Provably pre-send: the burned claim may retreat because no POST
            # could have started; the next tick reclaims the same intent.
            store.release_remote_submission_claim(token, int(job["id"]), _safe_error(exc))
            counters["submit_not_attempted"] += 1
            return True
        except Exception as exc:
            store.mark_submit_unknown(token, int(job["id"]), _safe_error(exc))
            counters["submit_unknown"] += 1
            return True
        remote_identity = str(result.get("remote_identity") or result.get("task_id") or "")
        if not remote_identity:
            store.mark_submit_unknown(token, int(job["id"]), "submit response had no remote identity")
            counters["submit_unknown"] += 1
            return True
        state = str(result.get("state", "SUBMITTED"))
        store.reconcile_remote_job(token, int(job["id"]), remote_identity=remote_identity, state=state, result=result)
        if state != "PRIORITY_PENDING":
            store.advance_crawl_work_for_job(token, int(job["id"]), state)
        counters["crawl_submitted"] += 1
        return True

    # An interrupted tick may have committed its immutable intent and all
    # crawl bindings before it claimed POST dispatch. Resume that exact intent;
    # never rebuild a template or send a second logical job.
    for pending_intent in store.list_remote_jobs(token, states={"SUBMIT_INTENT"}):
        if not budget.can_start_heavy():
            _record_crawl_budget_stop(
                store, token, counters, deps.wall_clock, "before_dispatch"
            )
            return False
        bound = store.crawl_work_for_job(int(pending_intent["id"]))
        if bound and not dispatch(pending_intent, bound):
            _record_crawl_budget_stop(
                store, token, counters, deps.wall_clock, "during_dispatch"
            )
            return False
    if deps.plan_crawl is None:
        return True
    if not budget.can_start_heavy():
        _record_crawl_budget_stop(
            store, token, counters, deps.wall_clock, "before_planning"
        )
        return False
    store.renew_lease(token, max(1, budget.remaining() + budget.reserve_seconds))
    pending_anchor = deps.wall_clock().astimezone(UTC).isoformat(timespec="seconds")
    pass_anchor = _crawl_anchor_utc(pending_anchor) or deps.wall_clock().astimezone(UTC)
    plans = deps.plan_crawl(eligible_items, budget.callback_timeout(config.external_timeout_seconds))
    # Phase 1: materialise the durable crawl intent for every proposal member.
    # This happens every pass (also while aggregation defers), so pending work
    # and its pending_since anchor survive process restarts.
    pending_entries: list[
        tuple[CrawlPlan, tuple[CrawlMember, ...], list[Mapping[str, Any]]]
    ] = []
    for plan in plans:
        if not budget.can_start_heavy():
            _record_crawl_budget_stop(
                store, token, counters, deps.wall_clock, "during_materialize"
            )
            return False
        crawls: list[Mapping[str, Any]] = []
        pending_members: list[CrawlMember] = []
        seen_crawl_ids: set[int] = set()
        for member in plan.members:
            if not budget.can_start_heavy():
                _record_crawl_budget_stop(
                    store, token, counters, deps.wall_clock, "during_materialize"
                )
                return False
            fingerprint = crawl_fingerprint(member.row, member.mall_key, config.business_date, member.backend_version)
            crawl = store.ensure_crawl_work(
                token, member.mall_key, member.sku_id, member.exact_url, member.backend_version, fingerprint, source_id=member.source_id,
                pending_since=pending_anchor,
                source_row=member.row,
            )
            reused_crawl = store.reuse_successful_crawl_work(token, int(crawl["id"]))
            if reused_crawl is not None:
                crawl = reused_crawl
            if (
                int(crawl["id"]) not in seen_crawl_ids
                and crawl["remote_job_id"] is None
                and crawl["state"] in {"PENDING", "RETRYABLE_FAILED"}
            ):
                crawls.append(crawl)
                seen_crawl_ids.add(int(crawl["id"]))
                pending_members.append(member)
        if not crawls:
            continue
        pending_entries.append((plan, tuple(pending_members), crawls))

    entries_to_dispatch = pending_entries
    if config.crawl_submit_aggregation_enabled:
        combined_crawls: list[Mapping[str, Any]] = []
        combined_members: list[CrawlMember] = []
        seen_combined: set[int] = set()
        for _plan, members, crawls in pending_entries:
            for member, crawl in zip(members, crawls):
                crawl_id = int(crawl["id"])
                if crawl_id in seen_combined:
                    continue
                seen_combined.add(crawl_id)
                combined_members.append(member)
                combined_crawls.append(crawl)
        # Recovery invariant: a deferred pending crawl must not become
        # unreachable when its source row later changes or disappears from the
        # current snapshot.  Scan every unbound pending crawl for this run and
        # include it in the same release decision using the durable source-row
        # snapshot captured by ensure_crawl_work.  This closes the stranding
        # path that used to leave crawl_work PENDING forever and block closeout.
        # Historical rows from older versions may lack source_row_json; they
        # are recovered from the current snapshot row or the durable crawl
        # columns rather than raising and wedging the whole tick.
        rows_by_identity = _eligible_crawl_rows_by_identity(eligible_items)
        for crawl in store.list_crawl_work(
            token, states={"PENDING", "RETRYABLE_FAILED"}
        ):
            if crawl.get("remote_job_id") is not None:
                continue
            crawl_id = int(crawl["id"])
            if crawl_id in seen_combined:
                continue
            source_row, source_origin = _crawl_orphan_source_row(
                crawl, rows_by_identity
            )
            if source_row is None:
                # Unrecoverable legacy/malformed pending row: fail closed and
                # visible.  Nothing silently vanishes from the planner.
                raise ValueError(
                    "deferred crawl work has no recoverable source row: crawl_id=%d"
                    % crawl_id
                )
            if source_origin == "current_snapshot":
                counters["crawl_submit_orphan_source_row_missing"] = (
                    counters.get("crawl_submit_orphan_source_row_missing", 0) + 1
                )
            elif source_origin == "durable_columns":
                counters["crawl_submit_orphan_source_row_missing"] = (
                    counters.get("crawl_submit_orphan_source_row_missing", 0) + 1
                )
                counters["crawl_submit_orphan_source_row_synthesized"] = (
                    counters.get("crawl_submit_orphan_source_row_synthesized", 0) + 1
                )
            seen_combined.add(crawl_id)
            combined_crawls.append(crawl)
            combined_members.append(
                CrawlMember(
                    mall_key=str(crawl["mall_key"]),
                    source_id=str(crawl["source_id"]),
                    sku_id=str(crawl["sku_id"]),
                    exact_url=str(crawl["exact_url"]),
                    backend_version=str(crawl["backend_version"]),
                    row=source_row,
                )
            )
            counters["crawl_submit_orphan_pending"] = (
                counters.get("crawl_submit_orphan_pending", 0) + 1
            )
        if not combined_crawls:
            return True
        historical_members = sum(
            1
            for crawl in combined_crawls
            if (
                (anchor := _crawl_anchor_utc(crawl.get("pending_since"))) is None
                or anchor < pass_anchor
            )
        )
        counters["crawl_submit_historical_members"] = historical_members
        reason = _crawl_submit_flush_reason(
            combined_crawls, deps.wall_clock().astimezone(UTC), config
        )
        if reason == "same_tick":
            # Same-tick is still the release decision; the label distinguishes
            # rows that were already pending before this pass (older deploy /
            # budget-short earlier tick) so monitoring can separate backlog
            # drain from fresh same-pass work.  Both flush immediately.
            if any(
                _crawl_anchor_utc(crawl.get("pending_since")) is None
                for crawl in combined_crawls
            ):
                reason = "age_unknown"
            elif historical_members:
                reason = "historical_pending"
        if reason is None:
            counters["crawl_submit_deferred_members"] = (
                counters.get("crawl_submit_deferred_members", 0) + len(combined_crawls)
            )
            counters["crawl_submit_deferred_passes"] = (
                counters.get("crawl_submit_deferred_passes", 0) + 1
            )
            counters["crawl_submit_pending_peak"] = max(
                counters.get("crawl_submit_pending_peak", 0), len(combined_crawls)
            )
            deferred_now = deps.wall_clock().astimezone(UTC)
            deferred_ages = [
                max(0.0, (deferred_now - anchor).total_seconds())
                for anchor in (
                    _crawl_anchor_utc(crawl.get("pending_since"))
                    for crawl in combined_crawls
                )
                if anchor is not None and anchor <= deferred_now
            ]
            if deferred_ages:
                counters["crawl_submit_deferred_oldest_age_seconds"] = max(
                    counters.get("crawl_submit_deferred_oldest_age_seconds", 0),
                    int(round(max(deferred_ages))),
                )
                counters["crawl_submit_oldest_pending_age_seconds"] = max(
                    counters.get("crawl_submit_oldest_pending_age_seconds", 0),
                    int(round(max(deferred_ages))),
                )
            return True
        flush_now = deps.wall_clock().astimezone(UTC)
        waits_ms = [
            int(round(max(0.0, (flush_now - anchor).total_seconds()) * 1000))
            for anchor in (
                _crawl_anchor_utc(crawl.get("pending_since"))
                for crawl in combined_crawls
            )
            if anchor is not None and anchor <= flush_now
        ]
        counters["crawl_submit_wait_rows"] = len(waits_ms)
        counters["crawl_submit_wait_sum_ms"] = sum(waits_ms)
        counters["crawl_submit_wait_max_ms"] = max(waits_ms) if waits_ms else 0
        # "Active aggregation wait" is the wait attributable to the cross-tick
        # fill policy.  In same-tick mode (including historical/budget drains)
        # the policy never holds work, so this is a real measured zero.  It is
        # non-zero only for the explicit legacy opt-in mode.
        policy_held = reason not in {"same_tick", "historical_pending", "age_unknown"}
        counters["crawl_submit_active_aggregation_wait_rows"] = (
            len(waits_ms) if policy_held else 0
        )
        counters["crawl_submit_active_aggregation_wait_sum_ms"] = (
            sum(waits_ms) if policy_held else 0
        )
        counters["crawl_submit_active_aggregation_wait_max_ms"] = (
            (max(waits_ms) if waits_ms else 0) if policy_held else 0
        )
        counters["crawl_submit_oldest_pending_age_seconds"] = 0
        counters["crawl_submit_flush_events"] = (
            counters.get("crawl_submit_flush_events", 0) + 1
        )
        counters["crawl_submit_flushed_members"] = (
            counters.get("crawl_submit_flushed_members", 0) + len(combined_crawls)
        )
        counters["crawl_submit_flush_reason_" + reason] = (
            counters.get("crawl_submit_flush_reason_" + reason, 0) + 1
        )
        # Re-plan exactly the pending members so slices aggregate across the
        # snapshot-wide chunk numbering instead of producing one tiny task per
        # original slice.  The existing planner still owns mall/source grouping
        # and the adapter still slices at <=100.
        item_by_row_id = {id(item["row"]): item for item in eligible_items}
        pending_items = [
            item_by_row_id.get(id(member.row), {"row": member.row})
            for member in combined_members
        ]
        replanned = deps.plan_crawl(
            pending_items, budget.callback_timeout(config.external_timeout_seconds)
        )
        crawl_by_identity: dict[tuple[str, str, str, str, str], Mapping[str, Any]] = {}
        for crawl in combined_crawls:
            key = (
                str(crawl["mall_key"]),
                str(crawl["source_id"]),
                str(crawl["sku_id"]),
                str(crawl["exact_url"]).strip(),
                str(crawl["backend_version"]),
            )
            if key in crawl_by_identity:
                raise ValueError("duplicate crawl work identity in pending aggregation set")
            crawl_by_identity[key] = crawl
        entries_to_dispatch = []
        assigned: set[int] = set()
        for new_plan in replanned:
            new_members = tuple(new_plan.members)
            new_crawls: list[Mapping[str, Any]] = []
            for member in new_members:
                key = (
                    str(member.mall_key),
                    str(member.source_id),
                    str(member.sku_id),
                    str(member.exact_url).strip(),
                    str(member.backend_version),
                )
                crawl = crawl_by_identity.get(key)
                if crawl is None or int(crawl["id"]) in assigned:
                    raise ValueError(
                        "crawl submit aggregation planner did not preserve the exact pending set"
                    )
                assigned.add(int(crawl["id"]))
                new_crawls.append(crawl)
            entries_to_dispatch.append((new_plan, new_members, new_crawls))
        if assigned != {int(crawl["id"]) for crawl in combined_crawls}:
            raise ValueError(
                "crawl submit aggregation planner did not cover every pending crawl member"
            )
    elif not pending_entries:
        return True

    for plan, pending_members, crawls in entries_to_dispatch:
        if not budget.can_start_heavy():
            _record_crawl_budget_stop(
                store, token, counters, deps.wall_clock, "before_dispatch"
            )
            return False
        if deps.finalize_crawl_plan is None:
            # A full proposal is safe only when it already equals the durable
            # request multiset. Otherwise old members could leak into a new
            # template before the submit callback sees the filtered crawls.
            proposal_ids = {(member.mall_key, member.source_id, member.sku_id, member.exact_url.strip(), member.backend_version) for member in plan.members}
            pending_ids = {(member.mall_key, member.source_id, member.sku_id, member.exact_url.strip(), member.backend_version) for member in pending_members}
            if proposal_ids != pending_ids or len(plan.members) != len(pending_members):
                continue
        else:
            plan = deps.finalize_crawl_plan(plan, tuple(pending_members), budget.callback_timeout(config.external_timeout_seconds))
            if tuple(plan.members) != tuple(pending_members):
                raise ValueError("finalize_crawl_plan must preserve the exact pending member sequence")
            # Plan finalization may write a local immutable template.  Do not
            # turn that local work into a durable remote intent once the tick
            # has crossed its heavy-work reserve; the next tick can reuse it.
            if not budget.can_start_heavy():
                _record_crawl_budget_stop(
                    store, token, counters, deps.wall_clock, "during_materialize"
                )
                return False
        job = store.prepare_remote_intent(
            token, plan.logical_key, plan.task_name, plan.payload_hash, mall_key=plan.mall_key,
            input_path=plan.input_path, result_path=plan.result_path, payload_json=plan.payload_json,
        )
        crawls = store.link_crawl_work_batch_to_remote_job(token, [int(crawl["id"]) for crawl in crawls], int(job["id"]))
        if not dispatch(job, crawls):
            _record_crawl_budget_stop(
                store, token, counters, deps.wall_clock, "during_dispatch"
            )
            return False
    return True


def _decoded_result_dict(row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Decode a stage_work ``result_json`` into a dict, or None when absent/broken."""
    try:
        decoded = json.loads(str(row.get("result_json") or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _backlog(
    store: DailyAuditStore,
    token: LeaseToken,
    snapshot_items: Sequence[Mapping[str, Any]] | None = None,
    *,
    binary_policy: bool = False,
) -> dict[str, int]:
    stages = store.list_stage_work(token)
    crawls = store.list_crawl_work(token)
    jobs = store.list_remote_jobs(token)
    jobs_by_id = {int(job["id"]): job for job in jobs}
    replacements_by_old = {
        int(row["old_remote_job_id"]): int(row["new_remote_job_id"])
        for row in store.list_remote_replacements(token.run_id)
    }
    linked_job_ids = {
        int(work["remote_job_id"])
        for work in crawls
        if work.get("remote_job_id") is not None
    }
    crawls_by_remote_job: dict[int, list[Mapping[str, Any]]] = {}
    for work in crawls:
        if work.get("remote_job_id") is not None:
            crawls_by_remote_job.setdefault(int(work["remote_job_id"]), []).append(work)
    local_closed_job_ids = {
        job_id
        for job_id, crawl_rows in crawls_by_remote_job.items()
        if remote_job_is_closed_by_local_fallback(
            crawl_rows, remote_job=jobs_by_id.get(job_id)
        )
    }

    def _remote_blocks(job: Mapping[str, Any]) -> bool:
        job_id = int(job["id"])
        return job_id not in linked_job_ids or job_id not in local_closed_job_ids

    remote_pending = 0
    remote_unknown = 0
    remote_manual = 0
    remote_intent = 0
    orphan_referenced_job_ids = sorted(
        job_id for job_id in linked_job_ids if job_id not in jobs_by_id
    )
    remote_invalid = len(orphan_referenced_job_ids)
    for job in jobs:
        if not _remote_blocks(job):
            continue
        job_id = int(job["id"])
        replacement_id = replacements_by_old.get(job_id)
        outcome = finalize_remote_job_outcome(
            job,
            replacement_new_job_id=replacement_id,
            replacement_exists_in_run=(
                replacement_id is not None and replacement_id in jobs_by_id
            ),
        )
        if outcome == REMOTE_JOB_OUTCOME_ACCEPTED:
            continue
        if outcome in {"remote_priority_pending", "remote_awaiting_remote"}:
            remote_pending += 1
        elif outcome == "remote_submit_unknown":
            remote_unknown += 1
        elif outcome == "remote_manual":
            remote_manual += 1
        elif outcome == "remote_intent":
            remote_intent += 1
        else:
            remote_invalid += 1
    # DETAIL rows are only re-scoped when the caller passes an authoritative
    # snapshot.  ``None`` means "no authoritative snapshot this pass"
    # (drain/harvest/sweep or no-snapshot fallback) and keeps the historical
    # whole-run DETAIL view; ``[]`` is a real authoritative snapshot that is
    # legitimately empty, so its DETAIL scope is empty too — rows dropped from
    # it must not pollute the backlog.  MODEL rows always count in full —
    # _model_items_with_retry_backlog deliberately reclaims same-day retryable
    # MODEL work across snapshots.
    scope_detail_to_current = snapshot_items is not None
    current_item_ids = (
        {int(item["id"]) for item in snapshot_items} if snapshot_items is not None else set()
    )
    def _in_current_detail_scope(work: Mapping[str, Any]) -> bool:
        return (
            not scope_detail_to_current
            or int(work["audit_item_id"]) in current_item_ids
        )

    def _is_stage_pending(work: Mapping[str, Any]) -> bool:
        return work["state"] in {
            "PENDING",
            "CLAIMED",
            "RETRYABLE_FAILED",
            "RECOVERED_PENDING_REVIEW",
        }

    detail_pending = sum(
        work["stage"] == "DETAIL" and _is_stage_pending(work) and _in_current_detail_scope(work)
        for work in stages
    )
    model_pending = sum(
        work["stage"] == "MODEL" and _is_stage_pending(work)
        for work in stages
    )
    customer_price_missing = 0
    customer_price_failed = 0
    customer_price_invalid = 0
    customer_absent_skipped = 0
    absent_item_ids: set[int] = set()
    customer_price_success_blockers = 0
    for work in stages:
        if work["stage"] != "DETAIL" or not _in_current_detail_scope(work):
            continue
        state = customer_price_semantics.customer_price_business_state(
            work.get("state"), _decoded_result_dict(work), work.get("error_text")
        )
        if state.key in {customer_price_semantics.MISSING, customer_price_semantics.MISSING_PROVEN}:
            # MISSING_PROVEN (no detail identity / price not provided) still
            # blocks and is folded into the missing family gate.
            customer_price_missing += 1
        elif state.key == customer_price_semantics.FAILED:
            customer_price_failed += 1
        elif state.key == customer_price_semantics.INVALID:
            customer_price_invalid += 1
        elif state.key == customer_price_semantics.CUSTOMER_ABSENT_SKIPPED:
            # 2026-09-11 business authorization: authoritative customer query
            # succeeded and the documentId is absent — a non-blocking skip,
            # tracked for observability only.
            customer_absent_skipped += 1
            absent_item_ids.add(int(work["audit_item_id"]))
        if (
            work["state"] == "SUCCESS"
            and state.key in {
                customer_price_semantics.MISSING,
                customer_price_semantics.MISSING_PROVEN,
                customer_price_semantics.FAILED,
                customer_price_semantics.INVALID,
            }
        ):
            # Cross-view anti-double-count: a TERMINAL-stage blocker is already
            # carried by detail_terminal, so only SUCCESS-stage business
            # blockers are additive here (MISSING cannot occur on SUCCESS but
            # is kept in the set defensively).  CUSTOMER_ABSENT_SKIPPED is
            # deliberately excluded: it never blocks.
            customer_price_success_blockers += 1
    established = {(int(work["audit_item_id"]), str(work["stage"])) for work in stages}
    missing_stages = sum(
        (audit_item_id, stage) not in established
        for audit_item_id in current_item_ids
        for stage in ("DETAIL", "MODEL")
        if not (binary_policy and stage == "MODEL" and audit_item_id in absent_item_ids)
    )
    return {
        "stage_pending": missing_stages + detail_pending + model_pending,
        "detail_terminal": sum(
            work["stage"] == "DETAIL"
            and work["state"] == "TERMINAL_FAILED"
            and _in_current_detail_scope(work)
            for work in stages
        ),
        "model_terminal": sum(
            work["stage"] == "MODEL" and work["state"] == "TERMINAL_FAILED"
            for work in stages
        ),
        "customer_price_missing": customer_price_missing,
        "customer_price_failed": customer_price_failed,
        "customer_price_invalid": customer_price_invalid,
        "customer_absent_skipped": customer_absent_skipped,
        "customer_price_success_blockers": customer_price_success_blockers,
        "crawl_pending": sum(work["state"] in {"PENDING", "RUNNING", "RETRYABLE_FAILED", "SUBMITTED", "EXPORTED", "SUBMIT_UNKNOWN"} for work in crawls),
        "remote_pending": remote_pending,
        "remote_unknown": remote_unknown,
        "remote_manual": remote_manual,
        "remote_intent": remote_intent,
        "remote_invalid": remote_invalid,
    }


def _final_remote_check_for_local_fallback(
    store: DailyAuditStore,
    token: LeaseToken,
    deps: TickDependencies,
    budget: TickBudget,
    candidates: Sequence[Mapping[str, Any]],
    *,
    typed: bool = False,
) -> set[int] | dict[int, str]:
    """Perform one final read-only remote query and persist exact prices only."""
    if deps.harvest is None or not candidates:
        return {} if typed else set()
    candidate_ids = {int(candidate["id"]) for candidate in candidates}
    outcomes = {crawl_id: "REMOTE_CHECK_FAILED" for crawl_id in candidate_ids}
    job_ids = sorted({
        int(candidate["remote_job_id"])
        for candidate in candidates
        if candidate.get("remote_job_id") is not None
    })
    jobs: list[dict[str, Any]] = []
    for job_id in job_ids:
        job = store.get_remote_job(job_id)
        if job is not None and (
            deps.harvest_accepts is None or deps.harvest_accepts(job)
        ):
            jobs.append({**job, "crawl_work": store.crawl_work_for_job(job_id)})
    if not jobs:
        return outcomes if typed else set()
    # Priority-pending harvest can perform a controlled write. A final safety
    # check must never use that path to decide whether a local child may run.
    if typed:
        jobs = [job for job in jobs if str(job.get("state")) != "PRIORITY_PENDING"]
        if not jobs:
            return outcomes
    result = deps.harvest(jobs, budget.callback_timeout(30.0)) or {}
    for job in jobs:
        job_id = int(job["id"])
        evidence = result.get(job_id) if job_id in result else result.get(str(job_id))
        job_candidates = [candidate for candidate in candidates if int(candidate["remote_job_id"]) == job_id]
        if typed and isinstance(evidence, Mapping):
            if evidence.get("manual_error"):
                error = str(evidence["manual_error"]).lower()
                if "exact sql result identity matched 0 of" in error:
                    for candidate in job_candidates:
                        if str(candidate.get("state")) == "MANUAL_REQUIRED" and "exact sql result identity matched 0 of" in str(candidate.get("error_text") or "").lower():
                            outcomes[int(candidate["id"])] = "SAFE_FOR_LOCAL"
            elif str(evidence.get("reconcile_status") or "") == "NOT_FOUND":
                from app.services.submit_reconcile_policy import submit_absence_ready

                for candidate in job_candidates:
                    outcomes[int(candidate["id"])] = (
                        "SAFE_FOR_LOCAL" if submit_absence_ready(candidate)
                        and not str(evidence.get("reconcile_diagnostic") or "").strip()
                        else "SUBMIT_IDENTITY_UNCERTAIN"
                    )
            elif (
                str(evidence.get("state") or "") == "TERMINAL_FAILED"
                and not evidence.get("retryable_error")
            ):
                crawl_results = evidence.get("crawl_results")
                if isinstance(crawl_results, Mapping):
                    for candidate in job_candidates:
                        exact = crawl_results.get(int(candidate["id"]))
                        if exact is None:
                            exact = crawl_results.get(str(candidate["id"]))
                        if isinstance(exact, Mapping) and (exact.get("terminal") or exact.get("no_result")):
                            outcomes[int(candidate["id"])] = "SAFE_FOR_LOCAL"
            elif _is_successful_remote_price_check(evidence):
                for candidate in job_candidates:
                    outcomes[int(candidate["id"])] = "SAFE_FOR_LOCAL"
                if str(evidence.get("state")) in {"RUNNING", "EXPORTED"}:
                    for candidate in job_candidates:
                        if str(candidate.get("eligible_reason")) == "TERMINAL_REMOTE_FAILURE":
                            outcomes[int(candidate["id"])] = "REMOTE_STILL_ACTIVE"
                crawl_results = evidence.get("crawl_results")
                if isinstance(crawl_results, Mapping):
                    for raw_id, crawl_result in crawl_results.items():
                        crawl_id = int(raw_id)
                        if crawl_id in outcomes and isinstance(crawl_result, Mapping) and (crawl_result.get("no_result") or crawl_result.get("terminal")):
                            outcomes[crawl_id] = "SAFE_FOR_LOCAL"
        if not _is_successful_remote_price_check(evidence):
            continue
        crawl_results = evidence.get("crawl_results")
        if not isinstance(crawl_results, Mapping):
            continue
        for raw_id, crawl_result in crawl_results.items():
            crawl_id = int(raw_id)
            if (
                crawl_id not in candidate_ids
                or not isinstance(crawl_result, Mapping)
                or not valid_page_price_result(crawl_result)
            ):
                continue
            try:
                store.complete_crawl_work(token, crawl_id, crawl_result)
                if typed:
                    outcomes[crawl_id] = "REMOTE_RESULT_WON"
            except RemoteIntentConflict:
                try:
                    store.complete_terminal_crawl_from_final_remote_check(
                        token, crawl_id, job_id, crawl_result
                    )
                    if typed:
                        outcomes[crawl_id] = "REMOTE_RESULT_WON"
                except (RemoteIntentConflict, ValueError):
                    continue
    if typed:
        return outcomes
    return {
        int(job["id"])
        for job in jobs
        if _is_successful_remote_price_check(
            result.get(int(job["id"]))
            if int(job["id"]) in result
            else result.get(str(job["id"]))
        )
    }


_DRAIN_REMOTE_STATES = {
    "PRIORITY_PENDING",
    "SUBMITTED",
    "RUNNING",
    "EXPORTED",
    "SUBMIT_UNKNOWN",
}


def _remote_drain_progress(
    store: DailyAuditStore,
    token: LeaseToken,
) -> tuple[tuple[Any, ...], dict[str, int]]:
    jobs = store.list_remote_jobs(token)
    crawls = store.list_crawl_work(token)
    signature = (
        tuple(
            (
                int(job["id"]),
                str(job["state"]),
                str(job.get("export_path") or ""),
                str(job.get("result_json") or ""),
                str(job.get("error_text") or ""),
            )
            for job in jobs
        ),
        tuple(
            (
                int(crawl["id"]),
                str(crawl["state"]),
                int(crawl["remote_job_id"]) if crawl.get("remote_job_id") is not None else None,
                bool(crawl.get("result_json")),
                str(crawl.get("error_text") or ""),
            )
            for crawl in crawls
        ),
    )
    return signature, _backlog(store, token)


def run_existing_remote_drain(
    store: DailyAuditStore,
    process_lock: ProcessLock,
    config: TickConfig,
    deps: TickDependencies,
    *,
    max_iterations: int = 1000,
) -> TickSummary:
    """Drain only durable remote work; never discover, stage, plan, or submit."""
    if max_iterations <= 0:
        raise ValueError("drain max_iterations must be positive")
    counters = _empty_counters()
    counters.update({"drain_iterations": 0, "drain_completed": 0})
    trace: list[str] = []
    run = store.get_run(config.business_date)
    if run is None:
        return TickSummary("DRAIN_NO_EXISTING_RUN", tuple(trace), counters, {}, None)
    now = deps.wall_clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("wall_clock must return an explicit-timezone datetime")
    cutoff = config.cutoff_utc
    if cutoff is not None and now.astimezone(UTC) < cutoff:
        return TickSummary("DRAIN_NOT_READY", tuple(trace), counters, {}, None)
    try:
        process_lock.acquire()
    except LeaseUnavailable:
        return TickSummary("ALREADY_RUNNING", tuple(trace), counters, {}, None)

    token: LeaseToken | None = None
    try:
        try:
            token = store.acquire_lease(
                config.business_date,
                f"drain-{id(process_lock)}",
                max(
                    5,
                    config.lease_ttl_seconds,
                    config.runtime_budget_seconds + config.heavy_work_reserve_seconds,
                ),
                allow_unexpired_takeover=True,
                process_lock=process_lock,
            )
        except LeaseUnavailable:
            return TickSummary("ALREADY_RUNNING", tuple(trace), counters, {}, None)
        run = store.get_run(config.business_date)
        assert run is not None
        if run["state"] == "FINALIZED":
            _, backlog = _remote_drain_progress(store, token)
            return TickSummary(
                "ALREADY_FINALIZED",
                ("noop:already_finalized",),
                counters,
                backlog,
                run["frozen_snapshot_id"],
            )
        if cutoff is not None and run["frozen_snapshot_id"] is None:
            _, backlog = _remote_drain_progress(store, token)
            return TickSummary(
                "DRAIN_SNAPSHOT_NOT_READY", tuple(trace), counters, backlog, None
            )

        budget = TickBudget(
            deps.monotonic(),
            config.runtime_budget_seconds,
            config.heavy_work_reserve_seconds,
            deps.monotonic,
        )
        trace.append("recover_submit_unknown")
        counters["recovered_submit_unknown"] = store.recover_ambiguous_remote_submissions(
            token
        )
        # WP3: reconcile rows stranded by a job-level terminal write whose
        # per-crawl completion never landed.  Runs before the drain loop so a
        # terminal job that is no longer harvestable cannot hide them.
        _reconcile_terminal_job_crawl_rows_or_record(store, token, counters)
        before_signature, before_backlog = _remote_drain_progress(store, token)
        completed_before = sum(
            job["state"] == "COMPLETED" for job in store.list_remote_jobs(token)
        )
        stop_reason = "drained"

        while before_backlog["remote_pending"] or before_backlog["remote_unknown"]:
            if counters["drain_iterations"] >= max_iterations:
                stop_reason = "max_iterations"
                break
            available = budget.remaining() - budget.reserve_seconds
            if available <= 0:
                stop_reason = "deadline"
                break
            iteration_budget = TickBudget(
                deps.monotonic(), available, 0, deps.monotonic
            )
            trace.append("drain_batch")
            _harvest(store, token, deps, iteration_budget, counters, config)
            counters["drain_iterations"] += 1
            after_signature, after_backlog = _remote_drain_progress(store, token)
            if not after_backlog["remote_pending"] and not after_backlog["remote_unknown"]:
                before_signature, before_backlog = after_signature, after_backlog
                break
            if after_signature == before_signature:
                stop_reason = "no_progress"
                before_signature, before_backlog = after_signature, after_backlog
                break
            before_signature, before_backlog = after_signature, after_backlog

        completed_after = sum(
            job["state"] == "COMPLETED" for job in store.list_remote_jobs(token)
        )
        counters["drain_completed"] = completed_after - completed_before
        trace.extend((f"stop:{stop_reason}", "checkpoint"))
        backlog = before_backlog
        if backlog["remote_manual"] or backlog["remote_invalid"]:
            outcome = "MANUAL_REVIEW_REQUIRED"
        elif backlog["remote_unknown"]:
            outcome = "WAITING_REMOTE_RECONCILIATION"
        elif backlog["remote_pending"]:
            outcome = {
                "deadline": "BUDGET_EXHAUSTED",
                "max_iterations": "DRAIN_MAX_ITERATIONS",
                "no_progress": "DRAIN_NO_PROGRESS",
            }.get(stop_reason, "WAITING_REMOTE")
        elif backlog["remote_intent"]:
            # Backlog still distinguishes remote_intent separately; the public
            # outcome stays in the established waiting-remote vocabulary so
            # existing callers/contracts remain compatible and never see
            # DRAINED while an intent is still pending.
            outcome = "WAITING_REMOTE"
        else:
            outcome = "DRAINED"
        store.update_daily_metrics(token, counters)
        final_run = store.get_run(config.business_date)
        return TickSummary(
            outcome,
            tuple(trace),
            counters,
            backlog,
            final_run["frozen_snapshot_id"] if final_run else None,
        )
    except Exception as exc:
        if token is None:
            return TickSummary("FAILED", tuple(trace), counters, {}, None, _safe_error(exc))
        try:
            _, backlog = _remote_drain_progress(store, token)
        except BaseException:
            backlog = {}
        return TickSummary("FAILED", tuple(trace), counters, backlog, None, _safe_error(exc))
    finally:
        if token is not None:
            store.release_lease(token)
        process_lock.release()


def run_harvest_only(
    store: DailyAuditStore,
    process_lock: ProcessLock,
    config: TickConfig,
    deps: TickDependencies,
) -> TickSummary:
    """Sweep already-submitted remote jobs exactly once; never create or finalize.

    This is the daytime quarter-hour counterpart of the drain: one existing
    :func:`_harvest` sweep over the durable eligible set, so a finished remote
    job is exported and ingested without waiting for the next hourly tick.
    Discovery, staging, planning, submission and finalization do not exist on
    this path. Proven terminal failures may use the already-authorized local
    fallback, but this path never creates a new remote job or finalizes.
    """
    counters = _empty_counters()
    trace: list[str] = []
    run = store.get_run(config.business_date)
    if run is None:
        return TickSummary("HARVEST_NO_EXISTING_RUN", tuple(trace), counters, {}, None)
    now = deps.wall_clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("wall_clock must return an explicit-timezone datetime")
    try:
        process_lock.acquire()
    except LeaseUnavailable:
        return TickSummary("ALREADY_RUNNING", tuple(trace), counters, {}, None)

    token: LeaseToken | None = None
    try:
        try:
            token = store.acquire_lease(
                config.business_date,
                f"harvest-{id(process_lock)}",
                max(
                    5,
                    config.lease_ttl_seconds,
                    config.runtime_budget_seconds + config.heavy_work_reserve_seconds,
                ),
                allow_unexpired_takeover=True,
                process_lock=process_lock,
            )
        except LeaseUnavailable:
            return TickSummary("ALREADY_RUNNING", tuple(trace), counters, {}, None)
        run = store.get_run(config.business_date)
        assert run is not None
        if run["state"] == "FINALIZED":
            _, backlog = _remote_drain_progress(store, token)
            return TickSummary(
                "ALREADY_FINALIZED",
                ("noop:already_finalized",),
                counters,
                backlog,
                run["frozen_snapshot_id"],
            )
        trace.append("recover_submit_unknown")
        counters["recovered_submit_unknown"] = store.recover_ambiguous_remote_submissions(
            token
        )
        # WP3 bounded recovery sweep: terminal remote job + leftover crawl row.
        _reconcile_terminal_job_crawl_rows_or_record(store, token, counters)
        eligible = store.list_remote_jobs(token, states=_HARVESTABLE_REMOTE_STATES)
        if not eligible and deps.local_fallback is None:
            trace.append("noop:nothing_eligible")
            backlog = _backlog(store, token)
            return TickSummary(
                "HARVEST_NOTHING_ELIGIBLE",
                tuple(trace),
                counters,
                backlog,
                run["frozen_snapshot_id"],
            )
        budget = TickBudget(
            deps.monotonic(),
            config.runtime_budget_seconds,
            config.heavy_work_reserve_seconds,
            deps.monotonic,
        )
        local_fallback_metrics: dict[str, Any] = {}
        if eligible:
            trace.append("harvest")
            _harvest(store, token, deps, budget, counters, config)
        if deps.local_fallback is not None and deps.harvest is not None and budget.can_start_heavy():
            trace.append("local_fallback")
            fallback_now = deps.wall_clock()
            fallback_tick_id = fallback_now.astimezone(UTC).isoformat(timespec="seconds")
            local_fallback_metrics = run_incremental_local_fallback(
                store, token, now=fallback_now, tick_id=fallback_tick_id,
                final_remote_check=lambda candidates: _final_remote_check_for_local_fallback(
                    store, token, deps, budget, candidates, typed=True,
                ),
                execute=lambda claims: _execute_local_fallback_with_budget(
                    deps, budget, claims, fallback_tick_id,
                ),
                execution_budget_seconds=lambda: max(0.0, budget.remaining() - budget.reserve_seconds),
            )
            counters["local_fallback_pending"] = int(local_fallback_metrics["pending"])
            counters["local_fallback_running"] = int(local_fallback_metrics["running"])
            counters["local_fallback_success"] = int(local_fallback_metrics["success"])
            counters["local_fallback_failed"] = int(local_fallback_metrics["failed"])
        trace.append("checkpoint")
        backlog = _backlog(store, token)
        if backlog["remote_manual"] or backlog["remote_invalid"]:
            outcome = "MANUAL_REVIEW_REQUIRED"
        elif backlog["remote_unknown"]:
            outcome = "WAITING_REMOTE_RECONCILIATION"
        elif backlog["remote_pending"]:
            outcome = "WAITING_REMOTE"
        elif backlog["remote_intent"]:
            outcome = "WAITING_REMOTE"
        else:
            outcome = "HARVESTED"
        counters["crawl_running"] = backlog["crawl_pending"]
        store.update_daily_metrics(token, {**counters, "local_fallback": local_fallback_metrics})
        final_run = store.get_run(config.business_date)
        return TickSummary(
            outcome,
            tuple(trace),
            counters,
            backlog,
            final_run["frozen_snapshot_id"] if final_run else None,
        )
    except Exception as exc:
        if token is None:
            return TickSummary("FAILED", tuple(trace), counters, {}, None, _safe_error(exc))
        try:
            _, backlog = _remote_drain_progress(store, token)
        except BaseException:
            backlog = {}
        return TickSummary("FAILED", tuple(trace), counters, backlog, None, _safe_error(exc))
    finally:
        if token is not None:
            store.release_lease(token)
        process_lock.release()


def run_incremental_tick(
    store: DailyAuditStore,
    process_lock: ProcessLock,
    config: TickConfig,
    deps: TickDependencies,
    *,
    finalize: bool = False,
    skip_opening_harvest: bool = False,
    skip_discovery: bool = False,
) -> TickSummary:
    """Run one bounded tick; it never starts a daemon or waits for submitted jobs.

    ``skip_opening_harvest`` and ``skip_discovery`` are narrow phase controls for
    the evening closeout orchestrator, which paces source observations and full
    remote sweeps itself.  The defaults keep ordinary tick/finalize behaviour:
    every tick sweeps eligible remote jobs once and discovers the source when
    the run is not frozen.
    """
    counters = _empty_counters()
    trace: list[str] = []
    model_phase_cm = None
    cutoff = config.cutoff_utc
    now = deps.wall_clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("wall_clock must return an explicit-timezone datetime")
    if finalize and cutoff is not None and now.astimezone(UTC) < cutoff:
        return TickSummary("FINALIZE_NOT_READY", tuple(trace), counters, {}, None)
    try:
        process_lock.acquire()
    except LeaseUnavailable:
        return TickSummary("ALREADY_RUNNING", tuple(trace), counters, {}, None)

    token: LeaseToken | None = None
    snapshot_items: Sequence[Mapping[str, Any]] | None = None
    try:
        # Read the run *before* anything can create it: only a run created by
        # this invocation may select the new policy.  The process lock is
        # already held, so no other writer can race this read.
        existing_run = store.get_run(config.business_date)
        created_in_this_invocation = existing_run is None
        store.ensure_run(config.business_date, cutoff_at=cutoff.isoformat(timespec="seconds") if cutoff else None)
        try:
            token = store.acquire_lease(
                config.business_date, f"tick-{id(process_lock)}",
                max(5, config.lease_ttl_seconds, config.runtime_budget_seconds + config.heavy_work_reserve_seconds),
                allow_unexpired_takeover=True,
                process_lock=process_lock,
            )
        except LeaseUnavailable:
            return TickSummary("ALREADY_RUNNING", tuple(trace), counters, {}, None)
        run = store.get_run(config.business_date)
        assert run is not None
        if run["state"] == "FINALIZED":
            return TickSummary(
                "ALREADY_FINALIZED",
                ("noop:already_finalized",),
                counters,
                {},
                run["frozen_snapshot_id"],
            )
        # Resolve and durably pin this batch's matching contract before any
        # stage work, then adopt the pinned policy's bounded run parameters.
        policy = resolve_run_policy(
            config.matching_policy,
            existing_run,
            created_in_this_invocation=created_in_this_invocation,
        )
        pin_same_product_contract(
            store,
            token,
            policy,
            created_in_this_invocation=created_in_this_invocation,
        )
        config = _config_for_policy(config, policy)
        if policy.is_binary:
            trace.append("matching_policy:attributes_binary_v1")
        budget = TickBudget(deps.monotonic(), config.runtime_budget_seconds, config.heavy_work_reserve_seconds, deps.monotonic)
        trace.append("recover")
        counters["recovered_stage_claims"] = store.recover_claimed_stage_work(token)
        counters["recovered_submit_unknown"] = store.recover_ambiguous_remote_submissions(token)
        # WP3: reconcile terminal-job leftover crawl rows before scheduling more
        # work, so a crash-window row is resolved on the very next tick.
        _reconcile_terminal_job_crawl_rows_or_record(store, token, counters)
        if config.runtime_budget_seconds == 0:
            # A zero-budget pass never reaches _submit; record the crawl
            # budget stop explicitly so the dashboard does not report a real 0
            # for delayed pending work.  No submit capability remains untouched.
            if deps.submit_crawl is not None:
                _record_crawl_budget_stop(
                    store, token, counters, deps.wall_clock, "before_planning"
                )
            trace.append("checkpoint")
            backlog = _backlog(store, token)
            store.update_daily_metrics(token, counters)
            return TickSummary("BUDGET_EXHAUSTED", tuple(trace), counters, backlog, None)
        trace.append("harvest")
        swept_remote_jobs: set[int] = set()
        checked_remote_jobs: set[int] = set()
        opening_harvest_limited = False
        if skip_opening_harvest:
            trace.append("harvest_deferred")
        else:
            opening_budget = budget
            if config.matching_policy.is_binary and deps.model_batch is not None:
                # Leave time for discovery and the local model even when many
                # remote jobs need a slow priority/readback sweep.
                available = max(0.0, budget.remaining() - budget.reserve_seconds)
                opening_budget = TickBudget(
                    budget.monotonic(), min(90.0, available / 2), 0.0, budget.monotonic
                )
                opening_harvest_limited = True
            swept_remote_jobs = _harvest_or_record(
                store, token, deps, opening_budget, counters, config,
                checked_job_ids=checked_remote_jobs,
            )
        if not budget.can_start_heavy():
            # Opening harvest consumed the usable window before discovery/
            # submit.  Ready/pending crawl work is budget-delayed; record it
            # explicitly rather than leaving the budget counters at zero.
            if deps.submit_crawl is not None:
                _record_crawl_budget_stop(
                    store, token, counters, deps.wall_clock, "before_planning"
                )
            trace.append("checkpoint")
            backlog = _backlog(store, token)
            store.update_daily_metrics(token, counters)
            frozen = store.get_run(config.business_date)
            return TickSummary(
                "BUDGET_EXHAUSTED", tuple(trace), counters, backlog,
                frozen["frozen_snapshot_id"] if frozen else None,
            )

        run = store.get_run(config.business_date)
        assert run is not None
        snapshot: Mapping[str, Any] | None = None
        if run["frozen_snapshot_id"] is not None:
            snapshot = store.get_snapshot(int(run["frozen_snapshot_id"]))
        elif skip_discovery:
            # A sweep-only pass: no new observation, so there are no snapshot
            # items to preprocess this pass.  Durable pending work (remote
            # submissions, stage retry backlog) still advances.
            trace.append("discover_deferred")
        else:
            trace.append("discover")
            discovered = deps.discover(
                budget.callback_timeout(config.snapshot_discovery_timeout_seconds)
            )
            if not discovered.complete:
                return TickSummary("DISCOVERY_INCOMPLETE", tuple(trace), counters, _backlog(store, token), None)
            observed = _coerce_observed(discovered.observed_at)
            ingested = store.ingest_snapshot(
                token, list(discovered.rows), observed.isoformat(timespec="seconds"),
                source_fingerprints=discovered.source_fingerprints, customer_fingerprints=discovered.customer_fingerprints,
                headers=discovered.headers, evidence=discovered.evidence,
            )
            snapshot = ingested["snapshot"]
            counters["today_discovered"] = int(ingested["member_count"])
            counters["delta_new"] = int(ingested["status_counts"].get("NEW", 0))
            counters["delta_changed"] = int(ingested["status_counts"].get("CHANGED", 0))
            if deps.prewarm_intake is not None and discovered.prewarm_rows is not None:
                # Issue #9 sidecar gate: enqueue only; failure is a counter.
                # ``prewarm_rows`` ``None`` = this discoverer has no prewarm
                # channel: skip intake (fail-open) and NEVER fall back to the
                # SaaS-joined ``rows`` — the sidecar channel is customer-only.
                try:
                    deps.prewarm_intake(config.business_date, discovered.prewarm_rows)
                    counters["prewarm_intake_ok"] = counters.get("prewarm_intake_ok", 0) + 1
                except Exception:  # noqa: BLE001 - never fail the tick
                    counters["prewarm_intake_failures"] = counters.get("prewarm_intake_failures", 0) + 1
        snapshot_id = int(snapshot["id"]) if snapshot is not None else None
        items: Sequence[Mapping[str, Any]] = (
            store.ordered_snapshot_items(snapshot_id) if snapshot_id is not None else ()
        )
        # ``None`` = this pass has no authoritative snapshot (drain/harvest/
        # sweep-only) and the backlog keeps its whole-run fallback view;
        # ``[]`` = the authoritative snapshot is legitimately empty, which must
        # scope the DETAIL backlog to nothing instead of silently degrading to
        # the whole run.  ``items`` stays a plain sequence for the stage loops.
        snapshot_items = items if snapshot_id is not None else None

        # WP2 hard pre-model reservation: every path that has MODEL-eligible
        # work (binary batch AND legacy single) holds a model window.  Submission
        # and Detail may never consume it; the model phase then starts with at
        # least the reserved tail (unless a non-punctual pre-model callback
        # overran it, in which case a minimum window is still guaranteed).
        pre_model_budget = budget
        model_work_present = bool(items) and (
            deps.model_batch is not None or deps.model is not None
        )
        if model_work_present:
            available = max(0.0, budget.remaining() - budget.reserve_seconds)
            # Reserve half of the usable window for the model phase as soon as
            # that window can fund at least the minimum model grant.  Earlier
            # this required 2x the minimum, which silently disabled the hard
            # reservation on normal 60s ticks and let a slow DETAIL backlog eat
            # the whole tick (models-ready rows then never ran).  Only truly
            # unusable windows keep the historical "Detail gets the remainder".
            if available >= MODEL_PHASE_MIN_GRANT_SECONDS:
                reserved_for_model = min(MODEL_PHASE_RESERVE_SECONDS, available / 2)
                pre_model_budget = replace(
                    budget, total_seconds=budget.total_seconds - reserved_for_model
                )
                counters["model_reserved_seconds"] = int(reserved_for_model)
                if available < MODEL_PHASE_RESERVE_SECONDS:
                    counters["model_reservation_short"] = 1
        trace.append("submit")
        # Always call _submit: it owns the explicit budget-stop accounting when
        # pre_model_budget cannot start heavy (and is a no-op when no submit
        # capability is wired).  The old outer ``can_start_heavy() and _submit``
        # short-circuit made a budget-short skip look like a real zero delay.
        if _submit(
            store, token, items, config, deps, pre_model_budget, counters
        ):
            counters["submit_pass_snapshot_id"] = snapshot_id or 0

        trace.append("detail")
        if deps.detail is not None and snapshot_id is not None:
            # Legacy durable-state compatibility, scoped to THIS tick's
            # authoritative snapshot (the frozen snapshot when the run is
            # already frozen, otherwise the snapshot just ingested): rows
            # checkpointed as SUCCESS while actually carrying a retryable
            # business failure are given back their attempt budget exactly
            # once.  Invalid-SUCCESS rows outside the current snapshot
            # membership are never requeued — a historical row nobody will
            # process this tick must not be flipped to PENDING where it would
            # pollute the durable backlog forever.  Idempotent and bounded.
            counters["detail_business_requeued"] = store.requeue_invalid_business_success_details(
                token, snapshot_id
            )
        for item in items:
            if not pre_model_budget.can_start_heavy():
                break
            if not _stage(
                store, token, item, "DETAIL", detail_fingerprint(item["row"], config.business_date, config.detail_schema_version),
                _detail_callback_for_policy(deps.detail, config.matching_policy), pre_model_budget, config.external_timeout_seconds, config.detail_max_attempts, config.detail_max_elapsed_seconds, counters,
                retry_classifier=_is_retryable_detail_failure,
            ):
                continue
        trace.append("model")
        # WP2 unified gate scope: every model call in this phase (binary batch
        # worker threads set their own per-batch scope; the legacy single path
        # inherits this one) is attributed to the tick, shares the process-wide
        # concurrency hard ceiling and the durable 429 breaker, and carries the
        # model-phase deadline so the gate itself refuses over-budget calls.
        model_run_dir = Path(str(getattr(store, "path", "state.sqlite3"))).parent
        model_deadline_monotonic = (
            budget.started_at
            + budget.total_seconds
            - budget.reserve_seconds
            - MODEL_PHASE_JOIN_GRACE_SECONDS
        )
        model_phase_cm = model_scope(
            source="tick",
            business_date=config.business_date,
            run_dir=model_run_dir,
            deadline_monotonic=model_deadline_monotonic,
            model_name=config.model_name,
        )
        model_phase_cm.__enter__()
        model_items = _model_items_with_retry_backlog(store, token, items)
        # Consume successful DETAIL evidence on a copy: never overwrite the
        # persisted discovery snapshot or attach another document's values.
        detail_results = {
            int(work["audit_item_id"]): _decoded_result_dict(work) or {}
            for work in store.list_stage_work(token, stage="DETAIL", states={"SUCCESS"})
        }
        model_items = [
            {**item, "row": {**item["row"], "customerAttributes": collect_customer_attributes(item["row"], detail_results[int(item["id"])])}}
            if "customerAttributes" in detail_results.get(int(item["id"]), {}) else item
            for item in model_items
        ]
        if config.matching_policy.is_binary:
            # The new policy consumes the exact merged list+detail copy, so a
            # row whose Detail evidence is not SUCCESS never reaches the model -
            # an empty list-attribute set is not proof of "no attributes".
            model_items = [
                {
                    **item,
                    "row": {
                        **item["row"],
                        "matchingPolicy": config.matching_policy.policy_version,
                        "matchingModel": config.model_name,
                    },
                }
                for item in model_items
            ]
            # Attribute admission: only a Detail success that carries verified
            # attribute evidence (legal empty arrays included) may run the model.
            # Everything else stays in a technical state - never a title-only
            # judgement and never a business NOT_SAME (audit fix 2).
            model_items = [
                item
                for item in model_items
                if attribute_evidence_is_verified(detail_results.get(int(item["id"])))
            ]
        else:
            model_items = [item for item in model_items if not item["row"].get("customerAttributes") or int(item["id"]) in detail_results]
        if deps.model_batch is not None:
            _stage_model_batches(store, token, model_items, config, deps.model_batch, budget, counters, deps.wall_clock)
        else:
            for item in model_items:
                if not budget.can_start_heavy():
                    break
                _stage(
                    store, token, item, "MODEL",
                    model_fingerprint(
                        item["row"], config.model_name, config.model_prompt_version, config.model_schema_version,
                        attributes_key=_model_cache_attributes_key(config, item["row"]),
                    ),
                    deps.model, budget, config.effective_model_timeout_seconds, config.model_max_attempts, config.model_max_elapsed_seconds, counters,
                    retry_classifier=_is_retryable_model_failure,
                    retry_backoff=True,
                    wall_clock=deps.wall_clock,
                    result_markers=lambda row: _model_result_markers(config, row),
                )
        if (
            (counters["crawl_submitted"] or opening_harvest_limited)
            and budget.can_start_heavy()
            and store.list_remote_jobs(token, states=_HARVESTABLE_REMOTE_STATES)
        ):
            trace.append("post_harvest")
            # Check jobs not visited before the model, including new submissions.
            swept_remote_jobs.update(_harvest_or_record(
                store, token, deps, budget, counters, config,
                skip_job_ids=swept_remote_jobs,
                checked_job_ids=checked_remote_jobs,
            ))
        if deps.remote_recovery_probe is not None and budget.can_start_heavy():
            # Tail-position recovery: core intake (discovery/detail/model/
            # submit/post-harvest) has already claimed its budget, and every
            # recovery callback receives a timeout intersected with the
            # tick's live remaining budget so the sweep can never starve it.
            trace.append("running_recovery")

            def _budget_recovery_probe(job: Mapping[str, Any]) -> Mapping[str, Any] | None:
                return deps.remote_recovery_probe(
                    job, budget.callback_timeout(RECOVERY_CALLBACK_TIMEOUT_SECONDS)
                )

            def _budget_recovery_restart(
                job: Mapping[str, Any], resume_phase: str | None
            ) -> Mapping[str, Any]:
                return deps.remote_recovery_restart(
                    job, resume_phase, budget.callback_timeout(RECOVERY_CALLBACK_TIMEOUT_SECONDS)
                )

            recovery_counters = run_running_recovery_pass(
                store,
                token,
                probe_remote=_budget_recovery_probe,
                restart_remote=(
                    _budget_recovery_restart if deps.remote_recovery_restart is not None else None
                ),
                now=deps.wall_clock(),
                can_start=lambda: budget.can_start_heavy(),
                accept_job=deps.remote_recovery_accepts or deps.harvest_accepts,
            )
            for key, value in recovery_counters.items():
                counters[key] = counters.get(key, 0) + int(value)
        local_fallback_metrics: dict[str, Any] = {}
        if (
            deps.local_fallback is not None
            and deps.harvest is not None
            and budget.can_start_heavy()
        ):
            trace.append("local_fallback")
            fallback_now = deps.wall_clock()
            fallback_tick_id = fallback_now.astimezone(UTC).isoformat(timespec="seconds")
            local_fallback_metrics = run_incremental_local_fallback(
                store,
                token,
                now=fallback_now,
                tick_id=fallback_tick_id,
                final_remote_check=lambda candidates: _final_remote_check_for_local_fallback(
                    store, token, deps, budget, candidates, typed=True
                ),
                execute=lambda claims: _execute_local_fallback_with_budget(
                    deps, budget, claims, fallback_tick_id
                ),
                checked_remote_job_ids=checked_remote_jobs,
                execution_budget_seconds=lambda: max(0.0, budget.remaining() - budget.reserve_seconds),
            )
            counters["local_fallback_pending"] = int(local_fallback_metrics["pending"])
            counters["local_fallback_running"] = int(local_fallback_metrics["running"])
            counters["local_fallback_success"] = int(local_fallback_metrics["success"])
            counters["local_fallback_failed"] = int(local_fallback_metrics["failed"])
        trace.append("checkpoint")
        backlog = _backlog(store, token, snapshot_items, binary_policy=config.matching_policy.is_binary)
        waiting_source_count = False
        if finalize and run["frozen_snapshot_id"] is None:
            if snapshot is None:
                # A sweep-only pass observed nothing new; freezing is decided by
                # a pass that actually carries an authoritative observation.
                waiting_source_count = True
            else:
                try:
                    evidence = json.loads(str(snapshot.get("evidence_json") or "{}"))
                except (TypeError, ValueError, json.JSONDecodeError):
                    evidence = {}
                saas_count = evidence.get("saas_count")
                customer_count = evidence.get("customer_count")
                valid_saas_count = (
                    isinstance(saas_count, int)
                    and not isinstance(saas_count, bool)
                    and saas_count >= 0
                )
                valid_customer_count = (
                    isinstance(customer_count, int)
                    and not isinstance(customer_count, bool)
                    and customer_count >= 0
                )
                if valid_saas_count:
                    counters["saas_count"] = saas_count
                if valid_customer_count:
                    counters["customer_count"] = customer_count
                if valid_saas_count and valid_customer_count:
                    counters["source_count_gap"] = customer_count - saas_count
                # An observation whose two sides could not be proven coherent
                # (cross-side offset outside the declared bound) may advance
                # work, but it must never be frozen as the authoritative
                # snapshot: freeze is fail-closed on the evidence marker.
                observation_provable = (
                    evidence.get("snapshot_observation_provable", True) is not False
                )
                if (
                    valid_saas_count
                    and observation_provable
                    and int(snapshot["row_count"]) == saas_count
                    and source_stability_seconds(store, config.business_date, snapshot)
                    + 1e-9
                    >= config.source_stability_seconds
                ):
                    run = store.freeze_snapshot(token, snapshot_id)
                else:
                    waiting_source_count = True
        # detail_terminal now also demands human review: an exhausted detail
        # retry budget means the row's customer-price baseline is provably
        # unresolved (MISSING or FAILED), never an auto-closable state.  Any
        # blocking customer-price business state (SUCCESS-stage
        # INVALID/MISSING_PROVEN included) blocks the same way — finalize
        # would refuse these rows, so the tick must not report COMPLETED.
        # CUSTOMER_ABSENT_SKIPPED stays out (2026-09-11 business authorization:
        # authoritative customer query succeeded, documentId absent = nothing
        # to process this round).  RETRYING/PENDING stay out: they are already
        # carried by stage_pending and surface as PENDING_RETRY, not manual
        # review.
        customer_price_manual_blockers = (
            backlog["customer_price_missing"]
            + backlog["customer_price_failed"]
            + backlog["customer_price_invalid"]
        )
        if (
            backlog["model_terminal"]
            or backlog["remote_manual"]
            or backlog["remote_invalid"]
            or backlog["detail_terminal"]
            or customer_price_manual_blockers
        ):
            outcome = "MANUAL_REVIEW_REQUIRED"
        elif backlog["remote_unknown"]:
            outcome = "WAITING_REMOTE_RECONCILIATION"
        elif waiting_source_count:
            outcome = "WAITING_SOURCE_COUNT"
        elif backlog["remote_pending"]:
            outcome = "WAITING_REMOTE"
        elif not budget.can_start_heavy() and (backlog["stage_pending"] or backlog["crawl_pending"]):
            outcome = "BUDGET_EXHAUSTED"
        elif backlog["remote_intent"]:
            outcome = "WAITING_REMOTE"
        elif backlog["stage_pending"] or backlog["crawl_pending"]:
            outcome = "PENDING_RETRY"
        else:
            outcome = "COMPLETED"
        counters["crawl_running"] = backlog["crawl_pending"]
        # final_pending mirrors status.computed_pending: the coarse technical
        # work sum, plus detail_terminal, plus the SUCCESS-stage customer-price
        # business blockers.  The customer_price_* / customer_absent_skipped
        # buckets are cross-cut views of the same detail rows and stay out of
        # the sum (TERMINAL-stage blockers are already carried by
        # detail_terminal; SUCCESS-stage blocking ones are added back exactly
        # once via customer_price_success_blockers), so nothing is
        # double-counted.
        final_pending = (
            sum(
                value for key, value in backlog.items()
                if key not in {
                    "detail_terminal",
                    "customer_price_missing",
                    "customer_price_failed",
                    "customer_price_invalid",
                    "customer_absent_skipped",
                    "customer_price_success_blockers",
                }
            )
            + backlog["detail_terminal"]
            + backlog["customer_price_success_blockers"]
        )
        store.update_daily_metrics(
            token,
            {
                **counters,
                "final_pending": final_pending,
                "local_fallback": local_fallback_metrics,
                # WP2: durable, measurable model execution evidence.  These
                # counters are what make the day's completion boundary auditable
                # (attempts, durable diagnostics, effective config and source).
                "model_diagnostics": {
                    key: int(counters.get(key, 0))
                    for key in (
                        "model_attempts",
                        "model_batches",
                        "model_success_batches",
                        "model_max_inflight",
                        "model_rate_limited",
                        "model_abandoned",
                        "model_settle_timeouts",
                        "model_late_results",
                        "model_reserved_seconds",
                        "model_reservation_short",
                    )
                },
                "model_effective_config": {
                    "effective_concurrency": int(config.model_max_concurrency),
                    "worker_limit": config.model_worker_limit,
                    "hard_ceiling": int(HARD_MODEL_MAX_CONCURRENCY),
                    "batch_size": int(config.model_batch_size),
                    "request_timeout_seconds": float(config.effective_model_timeout_seconds),
                    "max_attempts": int(config.model_max_attempts),
                    "max_elapsed_seconds": float(config.model_max_elapsed_seconds),
                    "reserve_seconds": float(budget.reserve_seconds),
                    "policy": config.matching_policy.policy_version,
                    "model": config.model_name,
                    "batch_path": deps.model_batch is not None,
                },
            },
        )
        final_run = store.get_run(config.business_date)
        return TickSummary(outcome, tuple(trace), counters, backlog, final_run["frozen_snapshot_id"] if final_run else None)
    except Exception as exc:
        if type(exc).__name__ in {"CnncAuthUnavailable", "CnncAuthError"}:
            # Issue #55 F2: a tick-level CNNC auth outage is now visible in the
            # durable metrics even though the pass ends FAILED; status/closeout
            # classify the persisted error as a manual re-authentication wait.
            counters["detail_auth_unavailable"] = (
                counters.get("detail_auth_unavailable", 0) + 1
            )
        if token is not None:
            # WP2: a failed tick must still persist its model diagnostics
            # (rate-limited/abandoned/late counters), otherwise the failure is
            # invisible in the durable metrics that operators and status read.
            try:
                store.update_daily_metrics(
                    token,
                    {
                        **counters,
                        "model_diagnostics": {
                            key: int(counters.get(key, 0))
                            for key in (
                                "model_attempts",
                                "model_batches",
                                "model_success_batches",
                                "model_max_inflight",
                                "model_rate_limited",
                                "model_abandoned",
                                "model_settle_timeouts",
                                "model_late_results",
                            )
                        },
                        "model_tick_failed": type(exc).__name__,
                    },
                )
            except BaseException:  # noqa: BLE001 - never mask the tick failure
                pass
        if token is None:
            return TickSummary("FAILED", tuple(trace), counters, {}, None, _safe_error(exc))
        try:
            return TickSummary(
                "FAILED", tuple(trace), counters,
                _backlog(store, token, snapshot_items, binary_policy=config.matching_policy.is_binary),
                None, _safe_error(exc),
            )
        except BaseException:
            return TickSummary("FAILED", tuple(trace), counters, {}, None, _safe_error(exc))
    finally:
        if model_phase_cm is not None:
            try:
                model_phase_cm.__exit__(None, None, None)
            except BaseException:  # noqa: BLE001 - scope cleanup is best effort
                pass
        if token is not None:
            store.release_lease(token)
        process_lock.release()
