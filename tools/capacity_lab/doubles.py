"""Scripted doubles for the six external boundaries of the STEP_1 chain.

Boundary map (production seam -> double in this module):

1. SaaS snapshot        ``TickDependencies.discover`` / ``CnncSaasSnapshotAdapter``
2. customer snapshot    folded into ``discover`` (customer_count) / adapter side
3. DETAIL               ``TickDependencies.detail``
4. crawler task create  ``TickDependencies.plan_crawl/finalize_crawl_plan/submit_crawl``
5. remote harvest       ``TickDependencies.harvest``
6. model provider       ``TickDependencies.model_batch`` (and ``model``)

Wire-level scenarios additionally use :class:`FakeSnapshotTransport`, a fake
urllib opener that feeds the *real* ``CnncSaasSnapshotAdapter`` so snapshot
drift / replay / duplicate / truncation are exercised against production code
instead of a re-implementation.

All latency is virtual (see ``clock.py``); the only real sleeps are the tiny
ones used by the explicit "worker hang" experiment.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib import error as urllib_error
from uuid import uuid4

from app.workflows.incremental_price_audit import (
    CrawlMember,
    CrawlPlan,
    DiscoveredState,
    TickDependencies,
)

try:  # product helpers used for exact fingerprints; optional for smoke runs
    from app.services.saas_audit_core import customer_fingerprint, source_fingerprint
except Exception:  # pragma: no cover - import-shape fallback
    customer_fingerprint = None  # type: ignore
    source_fingerprint = None  # type: ignore

try:
    from app.services.same_product_match_policy import SameProductPolicy
    from app.services.same_product_match_policy import (
        MAX_CONCURRENCY as HARD_MODEL_MAX_CONCURRENCY,
    )
except Exception:  # pragma: no cover - import-shape fallback
    SameProductPolicy = None  # type: ignore
    HARD_MODEL_MAX_CONCURRENCY = 256

BINARY_POLICY_VERSION = "attributes_binary_v1"
SAAS_HEADERS: tuple[str, ...] = (
    "__crawl_backend_version", "__crawl_mall_key", "__crawl_mall_source_id",
    "__crawl_required", "commentNum", "createTime", "customerPrice",
    "customer_lookup_status", "documentId", "extLink", "fourCategoryId",
    "fourCategoryName", "isMatch", "list_reference_price", "modelAuditResult",
    "pageActualPrice", "price", "queryStr", "sassVCommodityName", "shopName",
    "skuId", "skuName", "updateTime", "vCommodityId", "vendorName",
)

# Verified DETAIL evidence shape accepted by the attributes_binary_v1
# admission rule (see app/services/customer_match_attributes.py).
CUSTOMER_ATTRIBUTES: tuple[dict[str, str], ...] = (
    {"propName": "品牌", "propValue": "offline-brand"},
    {"propName": "型号", "propValue": "OFFLINE-1"},
    {"propName": "名称", "propValue": "offline-item"},
)


def verified_detail(row: dict) -> dict:
    document_id = str(row.get("vCommodityId") or row.get("documentId") or "")
    category_id = str(row.get("fourCategoryId") or "")
    return {
        "attributeEvidence": {
            "verified": True,
            "rule_version": "offline-capacity-v1",
            "documentId": document_id,
            "fourCategoryId": category_id,
            "containers": [
                {"source": 0, "field": "specs", "count": len(CUSTOMER_ATTRIBUTES)},
            ],
            "rawItemCount": len(CUSTOMER_ATTRIBUTES),
            "empty": False,
        },
        "attributeStatus": "VERIFIED",
        "attributeSource": "DETAIL",
        "customerAttributes": [dict(item) for item in CUSTOMER_ATTRIBUTES],
        "rawAttributeSources": [
            {"source": 0, "field": "specs", "items": [dict(item) for item in CUSTOMER_ATTRIBUTES]},
        ],
        "customerPrice": "33.50000",
        "customerPriceStatus": "FOUND",
        "customerPriceSource": "DETAIL_SINGLE_REFERENCE",
        "customerPriceWarning": "",
        "customerPriceEvidence": "参考价1=33.50000",
    }


def model_result() -> dict:
    return {
        "match_result": "SAME",
        "confidence": 0.95,
        "model_match": "exact",
        "reason": "offline capacity lab: same product",
    }


def crawl_price_result(mall_key: str) -> dict:
    return {
        "comment_count": 0,
        "page_price_source": f"batch_sql:{mall_key}",
        "page_price_status": "OK",
        "page_price_value": "9.50",
        "page_title": f"offline page price ({mall_key})",
    }


def build_binary_policy(
    *,
    max_concurrency: int = 12,
    batch_size: int = 1,
    request_timeout_seconds: float = 180.0,
) -> object | None:
    """Return the pinned binary policy at or below the production hard ceiling.

    The old implementation swallowed every constructor error and defaulted to
    256, which let the lab run a policy the product loader would reject.  The
    hard ceiling now lives on ``SameProductPolicy`` itself, so this helper
    deliberately lets ``SameProductPolicyError`` propagate: a lab configuration
    above the ceiling must fail before any measurement starts.
    """
    if SameProductPolicy is None:
        return None
    return SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        enabled=True,
        selected=True,
        effective_business_date="2026-11-24",
        request_timeout_seconds=float(request_timeout_seconds),
        max_concurrency=int(max_concurrency),
        batch_size=int(batch_size),
        max_attempts=3,
        max_elapsed_seconds=300.0,
        model_name="injected-title-match",
        config_sha256="offline-capacity-lab",
    )


@dataclass
class LatencyProfile:
    """Boundary latency parameters for the capacity plan.

    Defaults are the conservative measured upper bounds from
    ``R6_capacity.md`` §2/§3 (2026-12-04 production evidence). They are
    *offline plan inputs*, not live provider measurements.

    Model timing is an **aggregate throughput projection**: the engine runs one
    worker, and every call charges ``model_seconds / model_concurrency`` of
    virtual time, so N calls cost ``N * L / C``.  This is exactly the throughput
    of C concurrent calls under the configured latency, but it is not a real
    parallel-execution measurement and must never be labelled as one.  The
    candidate default C is the product's 256 code hard ceiling; a value above
    256 is only expressible as an explicit ``unverified_sensitivity`` (the
    constructor rejects it otherwise and the candidate verdict excludes it).  A
    value below 256 is a historical/alternative assumption, not a product
    contract.
    """

    label: str = "measured-upper-bound (C=256 aggregate throughput projection)"
    snapshot_seconds: float = 6.0
    detail_seconds: float = 5.22  # 4.72 s inferred latency + 0.5 s fixed interval
    submit_seconds: float = 11.35  # 47 submits / 533 s tick upper bound
    harvest_per_job_seconds: float = 2.14  # 15 jobs / 32.05 s harvest-only tick
    model_seconds: float = 4.965  # 4 x 573.475 s / 462 calls (R6 §3.3)
    model_concurrency: int = 256
    model_timing_mode: str = "aggregate_throughput_projection"
    unverified_sensitivity: bool = False
    remote_round_trip_seconds: float = 900.0  # fastest observed remote batch <=15 min
    scheduler_slot_seconds: float = 180.0  # 3-minute trigger grid

    def __post_init__(self) -> None:
        if (
            isinstance(self.model_concurrency, bool)
            or not isinstance(self.model_concurrency, int)
            or self.model_concurrency < 1
        ):
            raise ValueError("model_concurrency must be a positive integer")
        if self.model_timing_mode != "aggregate_throughput_projection":
            raise ValueError(
                "only the aggregate throughput projection is implemented; "
                "a real parallel-worker simulation would have to charge full "
                "latency L per request and schedule wall clock separately"
            )
        if (
            self.model_concurrency > HARD_MODEL_MAX_CONCURRENCY
            and not self.unverified_sensitivity
        ):
            raise ValueError(
                f"model_concurrency={self.model_concurrency} exceeds the product "
                f"hard ceiling {HARD_MODEL_MAX_CONCURRENCY}; mark it as an "
                "unverified sensitivity to use it, and never as the candidate profile"
            )


@dataclass
class BoundaryExternalState:
    """Mutable state of the fake *external world* that outlives the tick process.

    Why this exists (Issue #55 P4 all-day incremental simulation): the tick is a
    finite process that may be killed/restarted, but the remote crawler system
    is not.  A task created before the crash still exists remotely, and a job
    submitted before the crash can still be harvested afterwards.  If a restart
    also reset the doubles' in-memory view, the simulation would either re-POST
    already-created tasks (a duplicate the real system must never see) or lose
    every in-flight remote job (the day could never finish).

    ``BoundaryHarness`` accepts an optional shared instance and aliases its
    mutable remote containers, so a fresh harness after a simulated process
    restart observes exactly the same external world as the killed one:

    * ``submitted_task_names`` / ``post_attempts`` -- one POST per task name;
      a repeated POST is counted as a duplicate attempt and rejected;
    * ``submitted_crawl_identities`` -- the planner never re-proposes an exact
      crawl identity that was already created remotely;
    * ``submit_times`` -- submission happens at virtual time T, so the remote
      round-trip readiness is still ``T + remote_round_trip_seconds`` after the
      restart;
    * ``completed_jobs`` -- a remote job that already completed stays complete;
    * cumulative counters that must survive a process restart.

    The local durable authority stays the SQLite store; this object models only
    what the real remote boundary would remember.
    """

    submitted_task_names: list[str] = field(default_factory=list)
    submitted_crawl_identities: set[tuple[str, str, str, str, str, str]] = field(default_factory=set)
    submit_times: dict[str, float] = field(default_factory=dict)
    identity_by_task: dict[str, str] = field(default_factory=dict)
    completed_jobs: set[str] = field(default_factory=set)
    post_attempts: dict[str, int] = field(default_factory=dict)
    duplicate_task_attempts: int = 0
    # A completed remote job may be observed again after a restart; the engine
    # must not record the same harvest result twice.  ``duplicate_harvest_evidence``
    # proves the simulation would have caught a repeated COMPLETED evidence.
    harvest_complete_evidence: int = 0
    duplicate_harvest_evidence: int = 0


@dataclass
class FaultPlan:
    """Explicit fault-injection switches used by the scenario suite."""

    # discovery / snapshot
    discovery_complete: bool = True
    discovery_row_drop: int = 0  # honest saas_count, rows short -> input loss
    discovery_raise: str | None = None  # e.g. "SnapshotConsistencyDrift"
    # DETAIL
    detail_fail_first: int = 0  # raise TimeoutError N times
    detail_fail_always: bool = False
    detail_429_first: bool = False
    # crawler create
    submit_fail_first: bool = False  # response lost after a successful POST
    submit_fail_always: bool = False
    # remote harvest
    harvest_timeout_first: bool = False
    harvest_long_running_sweeps: int = 0
    harvest_lost_result: bool = False
    harvest_manual_error: bool = False
    # model
    model_429_first: bool = False
    model_429_always: bool = False
    model_late_success: bool = False
    model_hang_real_seconds: float = 0.0
    # budget
    budget_zeros: bool = False


class BoundaryHarness:
    """The six boundary doubles plus their observable state.

    It exposes a ``TickDependencies`` built from the callbacks and records
    everything the scenarios assert on (calls, duplicates, remote states,
    result payloads).
    """

    CRAWL_SLICE_SIZE = 100  # production batch adapter slice size

    def __init__(
        self,
        shape,
        clock,
        metrics,
        *,
        profile: LatencyProfile | None = None,
        faults: FaultPlan | None = None,
        business_date: str = "2026-12-04",
        model_concurrency: int | None = None,
        external: BoundaryExternalState | None = None,
    ) -> None:
        self.shape = shape
        self.clock = clock
        self.metrics = metrics
        self.profile = profile or LatencyProfile()
        self.faults = faults or FaultPlan()
        self.business_date = business_date
        self.model_concurrency = int(model_concurrency or self.profile.model_concurrency)
        # Optional shared external world (see BoundaryExternalState); ``None``
        # keeps the original fully-instance-local behaviour for every existing
        # capacity run and fault scenario.
        self.external = external

        self._lock = threading.Lock()
        # fingerprint caches (computed once: 12k rows must not be hashed per tick)
        self._source_fps: list[str | None] = []
        self._customer_fps: list[str | None] = []
        for row in shape.rows:
            self._source_fps.append(source_fingerprint(dict(row)) if source_fingerprint else None)
            self._customer_fps.append(customer_fingerprint(dict(row)) if customer_fingerprint else None)

        # boundary state
        self.discoveries: list[str] = []
        self.detail_rows: list[str] = []
        self.detail_fail_count = 0
        self.model_calls = 0
        self.model_results: list[dict] = []
        # Real-thread observation of the model boundary's in-flight callbacks.
        # With the lab's serial projection mode this peaks at 1; it is a real
        # measurement of this harness boundary, never the C=256 aggregate
        # throughput projection (which books L/C of virtual time per call).
        self._inflight_lock = threading.Lock()
        self._model_inflight = 0
        self.model_inflight_peak = 0
        self.plan_calls = 0
        self.submit_attempts: list[str] = []
        if external is None:
            self.submitted_task_names: list[str] = []
            self.submitted_crawl_identities: set[tuple[str, str, str, str, str, str]] = set()
            self.submit_times: dict[str, float] = {}
            self.identity_by_task: dict[str, str] = {}
            self.completed_jobs: set[str] = set()
            self.post_attempts: dict[str, int] = {}
        else:
            # Alias the external world's containers: a fresh harness after a
            # simulated restart sees the remote tasks/jobs it already created.
            self.submitted_task_names = external.submitted_task_names
            self.submitted_crawl_identities = external.submitted_crawl_identities
            self.submit_times = external.submit_times
            self.identity_by_task = external.identity_by_task
            self.completed_jobs = external.completed_jobs
            self.post_attempts = external.post_attempts
        self.duplicate_task_attempts = 0
        self.harvest_calls = 0
        self.harvest_jobs = 0
        self.harvest_sweeps = 0
        self.lost_result_emitted = False
        self._submit_failed_once = False
        self._harvest_failed_once = False
        self._detail_failed = 0
        self._model_called_once = False
        self._model_429_emitted = False

    # ------------------------------------------------------------------
    # 1/2. snapshot (SaaS + customer)
    # ------------------------------------------------------------------
    def discover(self, timeout: float):
        self.metrics.add_stage("snapshot", self.profile.snapshot_seconds)
        self.clock.advance(self.profile.snapshot_seconds)
        self.discoveries.append(self.clock.wall().isoformat())
        if self.faults.discovery_raise:
            from app.services.cnnc_saas_snapshot_adapter import SnapshotConsistencyDrift

            raise SnapshotConsistencyDrift("saas", self.faults.discovery_raise)
        rows = list(self.shape.rows)
        source_fps = list(self._source_fps)
        customer_fps = list(self._customer_fps)
        if self.faults.discovery_row_drop:
            drop = min(int(self.faults.discovery_row_drop), max(0, len(rows) - 1))
            rows = rows[:-drop] if drop else rows
            source_fps = source_fps[:-drop] if drop else source_fps
            customer_fps = customer_fps[:-drop] if drop else customer_fps
        evidence = {
            "saas_count": len(self.shape.rows),
            "customer_count": len(self.shape.customer_documents),
            "observed_count": len(rows),
        }
        return DiscoveredState(
            observed_at=self.clock.wall(),
            headers=SAAS_HEADERS,
            rows=rows,
            source_fingerprints=source_fps,
            customer_fingerprints=customer_fps,
            complete=bool(self.faults.discovery_complete),
            evidence=evidence,
        )

    # ------------------------------------------------------------------
    # 3. DETAIL
    # ------------------------------------------------------------------
    def detail(self, row, timeout: float):
        self.metrics.add_stage("detail", self.profile.detail_seconds)
        self.clock.advance(min(self.profile.detail_seconds, max(0.0, float(timeout) or self.profile.detail_seconds)))
        self.detail_rows.append(str(row.get("vCommodityId") or ""))
        if self.faults.detail_fail_always:
            raise TimeoutError("offline DETAIL timeout (persistent)")
        if self._detail_failed < int(self.faults.detail_fail_first):
            self._detail_failed += 1
            raise TimeoutError("offline DETAIL timeout")
        if self.faults.detail_429_first and not getattr(self, "_detail_429_done", False):
            self._detail_429_done = True
            raise urllib_error.HTTPError("https://detail.invalid", 429, "rate limited", None, None)
        return verified_detail(dict(row))

    # ------------------------------------------------------------------
    # 6. model provider
    # ------------------------------------------------------------------
    def _model_latency(self) -> float:
        concurrency = max(1, int(self.model_concurrency))
        return float(self.profile.model_seconds) / concurrency

    def model(self, row, timeout: float):
        return self.model_batch([row], timeout)[0]

    def model_batch(self, batch, timeout: float):
        with self._inflight_lock:
            self._model_inflight += 1
            if self._model_inflight > self.model_inflight_peak:
                self.model_inflight_peak = self._model_inflight
        try:
            return self._model_batch(batch, timeout)
        finally:
            with self._inflight_lock:
                self._model_inflight -= 1

    def _model_batch(self, batch, timeout: float):
        count = len(batch)
        self.model_calls += count
        self.metrics.add_stage("model", self.profile.model_seconds * count / max(1, self.model_concurrency))
        if self.faults.model_hang_real_seconds:
            # Real block beyond the granted deadline, then settle late.
            time.sleep(float(self.faults.model_hang_real_seconds))
        if self.faults.model_late_success:
            self.clock.advance(float(timeout) + 9.0)
        else:
            for _ in range(count):
                self.clock.advance(self._model_latency())
        if self.faults.model_429_always or (
            self.faults.model_429_first and not self._model_429_emitted
        ):
            self._model_429_emitted = True
            raise urllib_error.HTTPError("https://model.invalid", 429, "rate limited", None, None)
        result = model_result()
        self.model_results.append(result)
        return {index: dict(result) for index in range(count)}

    # ------------------------------------------------------------------
    # 4. crawler task creation
    # ------------------------------------------------------------------
    @staticmethod
    def _member_identity(member: CrawlMember) -> tuple[str, str, str, str, str, str]:
        # Production CrawlRequest.identity includes mall_source_id; omit it and
        # two source identities sharing the same URL/SKU would be deduplicated
        # against each other.
        return (
            str(member.mall_key),
            str((member.row or {}).get("__crawl_mall_source_id") or ""),
            str(member.source_id),
            str(member.sku_id),
            str(member.exact_url).strip(),
            str(member.backend_version),
        )

    def plan_crawl(self, items, timeout: float):
        self.plan_calls += 1
        # Production groups by (mall_key, mall_source_id, mall_name) before
        # slicing at 100 URLs (app/services/batch_zhaoshang_adapter.py).  The
        # old lab grouped by mall_key only, which merged distinct source
        # identities and under-counted jobs whenever one mall had more than one
        # source/name.  Keep the exact production key here.
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        for item in items:
            row = item.get("row") or {}
            mall = str(row.get("__crawl_mall_key") or "")
            source_id = str(row.get("__crawl_mall_source_id") or "")
            mall_name = str(row.get("shopName") or "")
            url = str(row.get("extLink") or "").strip()
            if not mall or not url:
                continue
            grouped.setdefault((mall, source_id, mall_name), []).append(item)
        plans: list[CrawlPlan] = []
        for mall, mall_source_id, mall_name in sorted(grouped):
            members_all: list[CrawlMember] = []
            seen: set[tuple[str, str, str, str, str, str]] = set()
            for item in grouped[(mall, mall_source_id, mall_name)]:
                row = item.get("row") or {}
                member = CrawlMember(
                    mall_key=mall,
                    source_id=str(row.get("vCommodityId") or ""),
                    sku_id=str(row.get("skuId") or ""),
                    exact_url=str(row.get("extLink") or "").strip(),
                    backend_version=str(row.get("__crawl_backend_version") or "batch-url-v1"),
                    row=dict(row),
                )
                identity = self._member_identity(member)
                if identity in seen or identity in self.submitted_crawl_identities:
                    continue
                seen.add(identity)
                members_all.append(member)
            # Production batch adapter slices one mall task at <=100 URLs; one
            # remote job per slice. This is what makes the submit/harvest cost
            # scale with rows instead of malls.
            for chunk_start in range(0, len(members_all), self.CRAWL_SLICE_SIZE):
                members = members_all[chunk_start:chunk_start + self.CRAWL_SLICE_SIZE]
                if not members:
                    continue
                payload = {
                    "mall": mall,
                    "mall_source_id": mall_source_id,
                    "mall_name": mall_name,
                    "contract_version": "offline-capacity-lab-v1",
                    "slice_start": chunk_start,
                    "members": [list(self._member_identity(m)) for m in members],
                }
                payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
                compact = self.business_date.replace("-", "")
                task_name = f"offline-audit-{compact}-{mall}-{payload_hash[:12]}"
                plans.append(
                    CrawlPlan(
                        mall_key=mall,
                        logical_key=f"{mall}:{payload_hash}",
                        task_name=task_name,
                        payload_hash=payload_hash,
                        payload_json=payload,
                        members=tuple(members),
                    )
                )
        return plans

    def finalize_crawl_plan(self, plan: CrawlPlan, members, timeout: float) -> CrawlPlan:
        return replace(plan, members=tuple(members))

    def submit_crawl(self, job, crawls, timeout: float):
        self.metrics.add_stage("submit", self.profile.submit_seconds)
        self.clock.advance(self.profile.submit_seconds)
        self.submit_attempts.append(str(job.get("task_name") or ""))
        task_name = str(job.get("task_name") or "")
        payload = job.get("payload_json")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        source_by_member: dict[tuple[str, str, str, str, str], str] = {}
        for member in (payload or {}).get("members") or []:
            if isinstance(member, (list, tuple)) and len(member) >= 6:
                source_by_member[
                    (str(member[0]), str(member[2]), str(member[3]), str(member[4]).strip(), str(member[5]))
                ] = str(member[1])
        for crawl in crawls:
            key = (
                str(crawl.get("mall_key") or ""),
                str(crawl.get("source_id") or ""),
                str(crawl.get("sku_id") or ""),
                str(crawl.get("exact_url") or "").strip(),
                str(crawl.get("backend_version") or ""),
            )
            self.submitted_crawl_identities.add(
                (key[0], source_by_member.get(key, ""), *key[1:])
            )
        with self._lock:
            self.post_attempts[task_name] = self.post_attempts.get(task_name, 0) + 1
        if task_name in self.submitted_task_names:
            self.duplicate_task_attempts += 1
            if self.external is not None:
                self.external.duplicate_task_attempts += 1
            raise RuntimeError("offline lab: duplicate remote create blocked")
        if self.faults.submit_fail_always:
            raise RuntimeError("offline lab: crawler backend unavailable")
        # A real POST happens before the response can be lost.
        self.submitted_task_names.append(task_name)
        identity = f"{job.get('mall_key')}|{task_name}|{uuid4().hex[:8]}"
        self.identity_by_task[task_name] = identity
        self.submit_times[identity] = self.clock.now()
        if self.faults.submit_fail_first and not self._submit_failed_once:
            self._submit_failed_once = True
            raise TimeoutError("offline lab: submit response lost after POST")
        return {"remote_identity": identity, "state": "SUBMITTED"}

    # ------------------------------------------------------------------
    # 5. remote harvest
    # ------------------------------------------------------------------
    def _identity_for(self, job) -> str:
        identity = str(job.get("remote_identity") or "")
        if identity:
            return identity
        return self.identity_by_task.get(str(job.get("task_name") or ""), "")

    def harvest(self, jobs, timeout: float):
        self.harvest_calls += 1
        self.harvest_sweeps += 1
        count = len(jobs)
        self.harvest_jobs += count
        self.metrics.add_stage("harvest", self.profile.harvest_per_job_seconds * count, calls=1)
        self.clock.advance(self.profile.harvest_per_job_seconds * count)
        if self.faults.harvest_timeout_first and not self._harvest_failed_once:
            self._harvest_failed_once = True
            raise TimeoutError("offline lab: harvest poll timeout")
        out: dict[int, dict] = {}
        for job in jobs:
            job_id = int(job["id"])
            identity = self._identity_for(job)
            crawls = list(job.get("crawl_work") or [])
            submitted_at = self.submit_times.get(identity)
            if self.faults.harvest_long_running_sweeps:
                # keep RUNNING for N sweeps even when the round-trip is done
                if self.harvest_sweeps <= int(self.faults.harvest_long_running_sweeps):
                    out[job_id] = {"state": "RUNNING", "remote_identity": identity}
                    continue
            if submitted_at is None or self.clock.now() - submitted_at < self.profile.remote_round_trip_seconds:
                out[job_id] = {"state": "RUNNING", "remote_identity": identity}
                continue
            if self.faults.harvest_manual_error:
                out[job_id] = {"state": "RUNNING", "remote_identity": identity, "manual_error": "offline manual error"}
                continue
            crawl_results: dict[int, dict] = {}
            omit = False
            if self.faults.harvest_lost_result and not self.lost_result_emitted and crawls:
                omit = True
                self.lost_result_emitted = True
            for position, crawl in enumerate(crawls):
                if omit and position == 0:
                    continue
                crawl_results[int(crawl["id"])] = crawl_price_result(str(crawl.get("mall_key") or ""))
            if self.external is not None:
                # Repeated harvest evidence for an already-completed remote job
                # would be a duplicate result observation; the engine must only
                # record the first authoritative one (it stops claiming terminal
                # jobs), so this stays 0 on a correct run.
                self.external.harvest_complete_evidence += 1
                if identity in self.completed_jobs:
                    self.external.duplicate_harvest_evidence += 1
            self.completed_jobs.add(identity)
            out[job_id] = {
                "state": "COMPLETED",
                "remote_identity": identity,
                "crawl_results": crawl_results,
                "export_path": f"/offline/exports/{identity.replace('|', '_')}.xlsx",
                "result": {"offline": True},
                "elapsed_seconds": self.profile.harvest_per_job_seconds * count,
            }
        return out

    # ------------------------------------------------------------------
    def next_remote_ready_seconds(self) -> float | None:
        """Seconds until the earliest still-pending remote job can complete."""
        pending = [
            submitted for identity, submitted in self.submit_times.items()
            if identity not in self.completed_jobs
        ]
        if not pending:
            return None
        ready_at = min(pending) + float(self.profile.remote_round_trip_seconds)
        return max(0.0, ready_at - self.clock.now())

    def dependencies(self) -> TickDependencies:
        return TickDependencies(
            discover=self.discover,
            harvest=self.harvest,
            detail=self.detail,
            model=self.model,
            model_batch=self.model_batch,
            plan_crawl=self.plan_crawl,
            finalize_crawl_plan=self.finalize_crawl_plan,
            submit_crawl=self.submit_crawl,
            monotonic=self.clock.now,
            wall_clock=self.clock.wall,
        )


# ----------------------------------------------------------------------
# Wire-level fake transport for the REAL CnncSaasSnapshotAdapter
# ----------------------------------------------------------------------
class _FakeHeaders:
    def get_content_charset(self):
        return "utf-8"


class _FakeResponse:
    headers = _FakeHeaders()

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeSnapshotTransport:
    """Fake urllib opener that scripts the SaaS and customer pages separately.

    ``saas_script`` / ``customer_script`` entries are either a response payload
    mapping or an exception instance to raise. Each scripted entry serves one
    HTTP request for that side; when the script is exhausted the last entry is
    repeated. Side is detected from the request URL used by the adapter's curl
    configs (saas: ``sameAudit/queryAll``; customer: ``...DocumentModel/query``).
    """

    def __init__(self, saas_script, customer_script):
        self.saas_script = list(saas_script)
        self.customer_script = list(customer_script)
        self.requests: list[object] = []
        self.timeouts: list[float] = []
        self.side_counts = {"saas": 0, "customer": 0}

    def _pop(self, script):
        if not script:
            raise AssertionError("offline fake transport script is exhausted")
        event = script[0] if len(script) == 1 else script.pop(0)
        return event

    def side_of(self, request) -> str:
        url = str(getattr(request, "full_url", "") or "")
        if "sameAudit/queryAll" in url:
            return "saas"
        return "customer"

    def open(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        side = self.side_of(request)
        self.side_counts[side] += 1
        script = self.saas_script if side == "saas" else self.customer_script
        event = self._pop(script)
        if isinstance(event, BaseException):
            raise event
        return _FakeResponse(event)


def saas_config() -> dict:
    return {
        "url": "https://saasportal.iio.com/improxy/saas/iio2/sameAudit/queryAll",
        "method": "POST",
        "headers": [],
        "cookie": "",
        "data": json.dumps({"tenantId": "188605", "commodityPoolId": "222"}),
    }


def customer_config() -> dict:
    return {
        "url": "https://one.cnncecp.com/emp/onecode/improxy/iio2/quasiStandardCommodityDocumentModel/query",
        "method": "POST",
        "headers": [],
        "cookie": "",
        "data": json.dumps({"sassCheckStatuss": ["0"]}),
    }


def ok_payload(rows, count):
    return {"rspCode": "0000", "count": count, "rows": rows}


def build_adapter(transport: FakeSnapshotTransport, *, policy=None, clock=None):
    """Instantiate the *real* SaaS snapshot adapter with the fake transport."""
    from app.services.cnnc_saas_snapshot_adapter import CnncSaasSnapshotAdapter, SnapshotFetchPolicy

    kwargs: dict[str, object] = {"opener": transport}
    if clock is not None:
        kwargs["monotonic"] = clock.now
        kwargs["sleep"] = clock.sleep
    if policy is not None:
        kwargs["policy"] = policy
    return CnncSaasSnapshotAdapter(saas_config(), customer_config(), **kwargs)


def snapshot_policy(*, page_size: int = 200, max_elapsed_seconds: float = 180.0):
    from app.services.cnnc_saas_snapshot_adapter import SnapshotFetchPolicy

    return SnapshotFetchPolicy(page_size=page_size, max_elapsed_seconds=max_elapsed_seconds)
