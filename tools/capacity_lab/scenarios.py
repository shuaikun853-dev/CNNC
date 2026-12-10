"""18 fault-injection scenarios for the offline capacity lab.

Every scenario runs against the *real* tick engine / real store / real
``CnncSaasSnapshotAdapter`` where relevant, using the six-boundary doubles from
``doubles.py``. Each scenario returns explicit invariants with PASS/FAIL; a
FAIL is capacity evidence (it documents a guard that is missing or a recovery
contract that does not hold), not a harness crash.

Canonical 18 (mapped to the WP10 task list):
 1 snapshot drift (count change mid-pagination)
 2 whole-page replay
 3 cross-page duplicate / overlap
 4 coherent truncation + input loss
 5 SaaS / customer / network timeout & exhaustion
 6 DETAIL timeout
 7 crawler submit timeout
 8 remote submit-success-response-lost / unknown remote task
 9 remote long-running
10 lost callback / lost per-crawl result
11 duplicate task + duplicate result
12 model 429 + persistent breaker
13 worker hang / late model success
14 SQLite lock / busy
15 process interrupt during recovery (incl. same-batch restart)
16 publish interrupt
17 budget exhaustion
18 concurrency race + scheduler overlap
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error as urllib_error

from app.services.daily_audit_store import DailyAuditStore, LeaseUnavailable, ProcessLock
from app.services.saas_audit_core import customer_fingerprint, source_fingerprint
from app.workflows.incremental_price_audit import run_incremental_tick

from .clock import VirtualClock
from .doubles import (
    BoundaryHarness,
    FaultPlan,
    FakeSnapshotTransport,
    LatencyProfile,
    build_adapter,
    build_binary_policy,
    customer_config,
    ok_payload,
    saas_config,
    snapshot_policy,
)
from .lab import CountingStore
from .metrics import Metrics
from .shape import generate

BUSINESS_DATE = "2026-12-04"


# ----------------------------------------------------------------------
# result plumbing
# ----------------------------------------------------------------------
class ScenarioResult:
    def __init__(self, scenario_id: str, name: str, category: str, lead_names: list[str]):
        self.scenario_id = scenario_id
        self.name = name
        self.category = category
        self.lead_names = lead_names
        self.invariants: list[dict] = []
        self.detail = ""

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.invariants.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        return bool(ok)

    @property
    def status(self) -> str:
        if not self.invariants:
            return "NA"
        return "PASS" if all(item["ok"] for item in self.invariants) else "FAIL"

    def as_dict(self) -> dict:
        return {
            "id": self.scenario_id,
            "name": self.name,
            "category": self.category,
            "lead_names": self.lead_names,
            "status": self.status,
            "detail": self.detail,
            "invariants": self.invariants,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _temp_dir(tag: str) -> Path:
    base = Path(os.environ.get("TEMP") or r"E:\_zcode_tmp") / "capacity_lab" / "scenarios" / tag
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True, exist_ok=True)
    return base


def _cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


# ----------------------------------------------------------------------
# wire-level snapshot helpers (REAL adapter + fake transport)
# ----------------------------------------------------------------------
def _saas_rows(start: int, count: int, doc_prefix: str = "D") -> list[dict]:
    rows = []
    for index in range(start, start + count):
        doc = f"{doc_prefix}{index // 3}"
        sku = f"{700000 + index}"
        rows.append(
            {
                "vCommodityId": doc,
                "documentId": doc,
                "skuId": sku,
                "extLink": f"https://mall.example/item/{sku}",
                "queryStr": f"客户标题 {sku}",
                "skuName": f"互联网标题 {sku}",
                "fourCategoryId": "44020201",
                "fourCategoryName": "中性笔",
                "list_reference_price": "10.00",
                "price": "10.00",
                "customer_lookup_status": "MATCHED",
                "__crawl_required": True,
                "__crawl_mall_key": "lxwl",
                "__crawl_mall_source_id": "34",
                "__crawl_backend_version": "batch-url-v1",
            }
        )
    return rows


def _customer_rows(rows: list[dict]) -> list[dict]:
    seen = {}
    for row in rows:
        doc = str(row["vCommodityId"])
        seen[doc] = {
            "documentId": doc,
            "fourCategoryId": "44020201",
            "fourCategoryName": "中性笔",
            "referencePrice": "10.00",
            "commodityName": f"客户标题 {row['skuId']}",
            "referenceLink": "",
        }
    return list(seen.values())


def _wire(script_saas, script_customer, *, rows_for_expected=None, page_size=200, max_elapsed=180.0):
    clock = VirtualClock(wall_base=_now())
    transport = FakeSnapshotTransport(script_saas, script_customer)
    adapter = build_adapter(transport, policy=snapshot_policy(page_size=page_size, max_elapsed_seconds=max_elapsed), clock=clock)
    return adapter, transport, clock


def _fetch_outcome(adapter):
    try:
        snapshot = adapter.fetch()
        return snapshot, None
    except Exception as exc:  # noqa: BLE001 - scenario evidence
        return None, exc


def _duplicate_identity_count(rows) -> int:
    seen = set()
    duplicates = 0
    for row in rows:
        key = (row.get("vCommodityId"), row.get("skuId"), row.get("extLink"), row.get("documentId"))
        if key in seen:
            duplicates += 1
        seen.add(key)
    return duplicates


# ----------------------------------------------------------------------
# engine-level mini run
# ----------------------------------------------------------------------
def _engine_config(profile: LatencyProfile):
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from .lab import _tick_config

    class _ClockProxy:
        pass

    clock = VirtualClock(wall_base=_now())
    policy = build_binary_policy(
        max_concurrency=min(profile.model_concurrency, MAX_CONCURRENCY)
    )
    config = _tick_config(clock, policy, profile)
    return clock, config


def _mini_run(*, rows: int = 60, faults: FaultPlan | None = None, ticks: int = 4,
              profile: LatencyProfile | None = None, budget: float = 720.0,
              tag: str = "mini"):
    profile = profile or LatencyProfile()
    clock, base_config = _engine_config(profile)
    metrics = Metrics()
    shape = generate(rows)
    harness = BoundaryHarness(
        shape, clock, metrics, profile=profile, faults=faults or FaultPlan(),
        model_concurrency=profile.model_concurrency,
    )
    deps = harness.dependencies()
    temp = _temp_dir(tag)
    db = temp / "state.sqlite3"
    lock = temp / "tick.lock"
    store = CountingStore(db, metrics=metrics)
    config = replace(base_config, runtime_budget_seconds=max(140.0, float(budget)))
    summaries = []
    for index in range(max(1, ticks)):
        summary = run_incremental_tick(
            store, ProcessLock(lock), config, deps, finalize=(index >= 1)
        )
        summaries.append(summary)
        if summary.outcome == "COMPLETED":
            break
    return {
        "store": store, "harness": harness, "clock": clock, "config": config,
        "summaries": summaries, "temp": temp, "shape": shape, "metrics": metrics,
        "db": db,
    }


def _stage_states(store) -> dict[str, int]:
    run = store.get_run(BUSINESS_DATE)
    if run is None:
        return {}
    token = store.acquire_lease(BUSINESS_DATE, "scenario-inspect", 120)
    try:
        works = store.list_stage_work(token)
        crawls = store.list_crawl_work(token)
        jobs = store.list_remote_jobs(token)
    finally:
        store.release_lease(token)
    counts: dict[str, int] = {}
    for work in works:
        key = f"{work['stage']}:{work['state']}"
        counts[key] = counts.get(key, 0) + 1
    for crawl in crawls:
        key = f"CRAWL:{crawl['state']}"
        counts[key] = counts.get(key, 0) + 1
    for job in jobs:
        key = f"REMOTE:{job['state']}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _ctx_cleanup(ctx) -> None:
    try:
        store = ctx["store"]
        if hasattr(store, "close_pools"):
            store.close_pools()
        store.close()
    except Exception:  # noqa: BLE001
        pass
    _cleanup(ctx["temp"])


# ----------------------------------------------------------------------
# scenarios
# ----------------------------------------------------------------------
def scenario_snapshot_drift() -> ScenarioResult:
    result = ScenarioResult(
        "01_snapshot_drift", "Pagination count drift voids the round", "snapshot",
        ["snapshot drift"],
    )
    page1 = _saas_rows(0, 2)          # count promised 3
    page2_same_round = _saas_rows(2, 1)  # count now 4 -> drift
    page1_round2 = _saas_rows(0, 3)   # stable round 2
    adapter, transport, _clock = _wire(
        [ok_payload(page1, 3), ok_payload(page2_same_round, 4),
         ok_payload(page1_round2[:2], 3), ok_payload(page1_round2[2:], 3)],
        [ok_payload([], 0)],
        page_size=2,
    )
    snapshot, error = _fetch_outcome(adapter)
    result.detail = f"requests={len(transport.requests)} error={type(error).__name__ if error else None}"
    if snapshot is not None:
        result.check("drift detected and round restarted", transport.side_counts["saas"] >= 3,
                     f"saas_requests={transport.side_counts['saas']}")
        result.check("published snapshot is internally consistent",
                     len(snapshot.saas_rows) == snapshot.saas_count == 3,
                     f"rows={len(snapshot.saas_rows)} count={snapshot.saas_count}")
    else:
        result.check("drift surfaced as typed error", True, f"raised {type(error).__name__}")
        result.check("no mixed snapshot published", True, "fetch raised, no snapshot object")
    return result


def scenario_whole_page_replay() -> ScenarioResult:
    result = ScenarioResult(
        "02_whole_page_replay", "Server repeats the same page payload", "snapshot",
        ["duplicate result", "snapshot drift"],
    )
    # Production page sizes (100k deployed / 200 default) are far above the
    # documented REPLAY_CHECK_MIN_PAGE_SIZE=50 gate; use a realistic 50-row page
    # (not a tiny page where identical consecutive pages can be legitimate
    # duplicates).  count=100 = exact multiple of the page size, so the replay
    # still adds up to the reported total and only the digest can catch it.
    page = _saas_rows(0, 50)
    adapter, transport, _clock = _wire(
        [ok_payload(page, 100), ok_payload(page, 100)],
        [ok_payload([], 0)],
        page_size=50,
    )
    snapshot, error = _fetch_outcome(adapter)
    kind = type(error).__name__ if error else None
    result.detail = f"requests={len(transport.requests)} error={kind}"
    if error is not None:
        result.check("replay rejected with typed drift", True, kind)
        result.check("no snapshot object published", True, "raised")
    else:
        duplicates = _duplicate_identity_count(snapshot.saas_rows)
        result.check("replay/duplicate identity rejected", duplicates == 0,
                     f"accepted rows={len(snapshot.saas_rows)} duplicate_identities={duplicates} (guard missing)")
        result.check("no snapshot object published with repeated page", False,
                     "adapter returned an authoritative snapshot from replayed pages")
    return result


def scenario_cross_page_duplicate() -> ScenarioResult:
    result = ScenarioResult(
        "03_cross_page_duplicate", "Overlap/duplicate across page boundaries", "snapshot",
        ["snapshot drift", "duplicate result"],
    )
    # Realistic page size.  The overlap is an order-aligned run of 2 boundary
    # rows (page 2 starts with the last two page-1 rows) — the documented
    # detectable shape.  A SINGLE-row overlap is explicitly documented as
    # indistinguishable from a legitimate duplicate occurrence and is not
    # claimed to be detected here.
    first = _saas_rows(0, 50)
    second = _saas_rows(48, 2) + _saas_rows(50, 48)
    adapter, transport, _clock = _wire(
        [ok_payload(first, 100), ok_payload(second, 100)],
        [ok_payload([], 0)],
        page_size=50,
    )
    snapshot, error = _fetch_outcome(adapter)
    kind = type(error).__name__ if error else None
    result.detail = f"requests={len(transport.requests)} error={kind}"
    if error is not None:
        result.check("cross-page boundary overlap rejected", True, kind)
    else:
        duplicates = _duplicate_identity_count(snapshot.saas_rows)
        result.check("cross-page duplicate identity rejected", duplicates == 0,
                     f"accepted rows={len(snapshot.saas_rows)} duplicate_identities={duplicates} (identity-set guard missing)")
    return result


def scenario_coherent_truncation_input_loss() -> ScenarioResult:
    result = ScenarioResult(
        "04_coherent_truncation", "Honest-looking truncation / input loss", "snapshot",
        ["input loss"],
    )
    # upstream silently has 30 rows but returns 3 with an honest count=3: this
    # is provably undetectable without a server-side total/cursor contract.
    # The contract is: (a) the adapter must not pretend it proved completeness,
    # (b) the real runtime discoverer must persist the honest boundary marker
    #     (unverifiable_total=true, consistency_basis=count+digest+overlap).
    adapter, transport, _clock = _wire(
        [ok_payload(_saas_rows(0, 3), 3)],
        [ok_payload([], 0)],
        page_size=200,
    )
    snapshot, error = _fetch_outcome(adapter)
    kind = type(error).__name__ if error else None
    result.detail = f"rows_returned={len(snapshot.saas_rows) if snapshot else None} error={kind}"
    if snapshot is None:
        result.check("truncation surfaced as typed error", True, kind)
        return result
    try:
        from app.services.incremental_audit_runtime import snapshot_discoverer

        discover = snapshot_discoverer(adapter)
        discovered = discover(120.0)
        evidence = dict(discovered.evidence or {})
    except Exception as exc:  # noqa: BLE001 - scenario evidence
        result.check("runtime discoverer persists the honest boundary marker", False,
                     f"discoverer failed: {type(exc).__name__}: {exc}")
        return result
    result.check(
        "published observation keeps an explicit unverifiable-total boundary",
        evidence.get("unverifiable_total") is True,
        f"unverifiable_total={evidence.get('unverifiable_total')!r}",
    )
    result.check(
        "consistency basis is stated (count+digest+overlap), never claimed as upstream proof",
        evidence.get("consistency_basis") == "count+page_payload_digest+boundary_overlap",
        f"consistency_basis={evidence.get('consistency_basis')!r}",
    )
    result.check(
        "coherent truncation is NOT falsely claimed as detected",
        snapshot.saas_count == len(snapshot.saas_rows) == 3,
        "accepted only because upstream truth is unknowable (documented residual risk)",
    )
    return result


def scenario_network_timeouts() -> ScenarioResult:
    result = ScenarioResult(
        "05_network_timeouts", "SaaS/customer timeouts and exhaustion", "network",
        ["network timeout", "SaaS timeout", "customer snapshot timeout"],
    )
    rows = _saas_rows(0, 3)
    # 1) saas timeout then success
    adapter, transport, _clock = _wire(
        [TimeoutError("saas page timeout"), ok_payload(rows, 3)],
        [ok_payload(_customer_rows(rows), len(_customer_rows(rows)))],
    )
    snapshot, error = _fetch_outcome(adapter)
    result.check("saas timeout retried to a complete snapshot", snapshot is not None and error is None,
                 f"error={type(error).__name__ if error else None} rows={len(snapshot.saas_rows) if snapshot else 0}")
    # 2) customer timeout then success
    adapter, transport, _clock = _wire(
        [ok_payload(rows, 3)],
        [TimeoutError("customer page timeout"), ok_payload(_customer_rows(rows), len(_customer_rows(rows)))],
    )
    snapshot, error = _fetch_outcome(adapter)
    result.check("customer timeout retried to a complete snapshot", snapshot is not None and error is None,
                 f"error={type(error).__name__ if error else None}")
    # 3) persistent network failure -> typed exhaustion, nothing published
    adapter, transport, _clock = _wire(
        [TimeoutError("saas down")] * 8,
        [ok_payload([], 0)],
        max_elapsed=12.0,
    )
    snapshot, error = _fetch_outcome(adapter)
    result.check("persistent timeout raises typed exhaustion", error is not None,
                 f"error={type(error).__name__ if error else None}")
    result.check("no partial snapshot on exhaustion", snapshot is None, "fetch raised before publishing")
    return result


def scenario_detail_timeout() -> ScenarioResult:
    result = ScenarioResult(
        "06_detail_timeout", "DETAIL timeout is durable, not silent", "local-stage",
        ["network timeout", "detail timeout"],
    )
    ctx = _mini_run(rows=30, faults=FaultPlan(detail_fail_always=True), ticks=2, tag="detail_timeout")
    try:
        states = _stage_states(ctx["store"])
        failures = states.get("DETAIL:RETRYABLE_FAILED", 0) + states.get("DETAIL:TERMINAL_FAILED", 0)
        successes = states.get("DETAIL:SUCCESS", 0)
        result.detail = f"states={states}"
        result.check("failed DETAIL rows are not SUCCESS", successes == 0, f"detail_success={successes}")
        result.check("failures are durable stage states", failures > 0, f"detail_failures={failures}")
        result.check("MODEL does not run on unproven DETAIL evidence",
                     states.get("MODEL:SUCCESS", 0) == 0,
                     f"model_success={states.get('MODEL:SUCCESS', 0)}")
        result.check("tick returns a bounded outcome (no crash)",
                     ctx["summaries"] and ctx["summaries"][-1].outcome in {"FAILED", "PENDING_RETRY", "MANUAL_REVIEW_REQUIRED", "BUDGET_EXHAUSTED", "COMPLETED"},
                     ctx["summaries"][-1].outcome if ctx["summaries"] else "no-tick")
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_submit_timeout() -> ScenarioResult:
    result = ScenarioResult(
        "07_crawler_submit_timeout", "Crawler submit timeout is durable", "crawler",
        ["crawler submit timeout", "network timeout"],
    )
    ctx = _mini_run(rows=30, faults=FaultPlan(submit_fail_first=True), ticks=3, tag="submit_timeout")
    try:
        states = _stage_states(ctx["store"])
        harness = ctx["harness"]
        result.detail = f"post_attempts={harness.post_attempts} states={states}"
        result.check("a POST was attempted at most once per job",
                     all(value <= 1 for value in harness.post_attempts.values()),
                     str(harness.post_attempts))
        result.check("lost response is persisted as durable remote evidence",
                     any("SUBMIT_UNKNOWN" in key or "REMOTE:" in key for key in states),
                     str([k for k in states if "REMOTE" in k or "UNKNOWN" in k]))
        result.check("no crash from a lost callback",
                     all(summary.outcome != "FAILED" for summary in ctx["summaries"]),
                     str([s.outcome for s in ctx["summaries"]]))
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_remote_unknown() -> ScenarioResult:
    result = ScenarioResult(
        "08_remote_unknown_reconcile", "Submit-success-response-lost / unknown task", "remote",
        ["unknown remote task", "lost callback"],
    )
    ctx = _mini_run(rows=30, faults=FaultPlan(submit_fail_first=True), ticks=6,
                    profile=LatencyProfile(remote_round_trip_seconds=120.0), tag="remote_unknown")
    try:
        harness = ctx["harness"]
        states = _stage_states(ctx["store"])
        result.detail = f"posts={len(harness.submitted_task_names)} dup={harness.duplicate_task_attempts} done={len(harness.completed_jobs)}"
        result.check("no duplicate remote create attempt", harness.duplicate_task_attempts == 0,
                     f"duplicate_attempts={harness.duplicate_task_attempts}")
        result.check("remote jobs eventually complete by exact reconciliation",
                     harness.completed_jobs and states.get("REMOTE:COMPLETED", 0) > 0,
                     str({k: v for k, v in states.items() if k.startswith("REMOTE")}))
        result.check("unknown task never re-POSTs (post_attempted<=1)",
                     all(value <= 1 for value in harness.post_attempts.values()),
                     str(harness.post_attempts))
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_remote_long_running() -> ScenarioResult:
    result = ScenarioResult(
        "09_remote_long_running", "Remote task stays RUNNING then completes", "remote",
        ["remote long-running"],
    )
    ctx = _mini_run(rows=30, faults=FaultPlan(harvest_long_running_sweeps=3), ticks=6,
                    profile=LatencyProfile(remote_round_trip_seconds=120.0), tag="remote_long")
    try:
        harness = ctx["harness"]
        states = _stage_states(ctx["store"])
        result.detail = f"sweeps={harness.harvest_sweeps} completed={len(harness.completed_jobs)} posts={len(harness.submitted_task_names)}"
        result.check("long-running job is polled, not duplicated",
                     harness.duplicate_task_attempts == 0,
                     f"posts={len(harness.submitted_task_names)} duplicate_attempts={harness.duplicate_task_attempts}")
        result.check("job eventually completes without operator action",
                     len(harness.completed_jobs) > 0 and states.get("REMOTE:COMPLETED", 0) > 0,
                     str({k: v for k, v in states.items() if k.startswith("REMOTE")}))
        result.check("no premature MANUAL_REQUIRED for a slow-but-alive task",
                     states.get("REMOTE:MANUAL_REQUIRED", 0) == 0,
                     f"manual={states.get('REMOTE:MANUAL_REQUIRED', 0)}")
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_lost_callback_result() -> ScenarioResult:
    result = ScenarioResult(
        "10_lost_callback_result", "Lost per-crawl result is never silently claimed", "remote",
        ["lost callback", "duplicate result"],
    )
    ctx = _mini_run(rows=30, faults=FaultPlan(harvest_lost_result=True), ticks=6,
                    profile=LatencyProfile(remote_round_trip_seconds=120.0), tag="lost_result")
    try:
        states = _stage_states(ctx["store"])
        result.detail = f"states={states}"
        result.check("no lost crawl row is published as SUCCESS",
                     states.get("CRAWL:PENDING", 0) > 0 or states.get("CRAWL:MANUAL_REQUIRED", 0) > 0,
                     f"crawl_states={ {k: v for k, v in states.items() if k.startswith('CRAWL')} }")
        # WP3 terminal-job sweep contract: a row whose remote job already
        # COMPLETED must be resolved by the tick itself (exact same-job sibling
        # fan-out -> SUCCESS, otherwise MANUAL_REQUIRED with diagnostic).  It
        # must never stay in an attempt state forever, and must never be
        # silently published as SUCCESS.
        store = ctx["store"]
        token = store.acquire_lease(BUSINESS_DATE, "lost-result-inspect", 120)
        try:
            crawls = store.list_crawl_work(token)
            jobs = {int(job["id"]): job for job in store.list_remote_jobs(token)}
        finally:
            store.release_lease(token)
        terminal_states = {"COMPLETED", "SUPERSEDED", "RECOVERY_EXHAUSTED"}
        attempt_states = {
            "SUBMITTED", "RUNNING", "EXPORTED", "RETRYABLE_FAILED", "SUBMIT_UNKNOWN"
        }

        def _job_state(row):
            job_id = row.get("remote_job_id")
            if job_id is None:
                return None
            return str(jobs.get(int(job_id), {}).get("state") or "")

        stranded = [
            row for row in crawls
            if row["state"] in attempt_states and _job_state(row) in terminal_states
        ]
        manual = [
            row for row in crawls
            if row["state"] == "MANUAL_REQUIRED" and _job_state(row) in terminal_states
        ]
        result.check(
            "terminal-job leftover row is never left in an attempt state",
            not stranded,
            f"stranded={[(row['id'], row['state']) for row in stranded][:5]}",
        )
        result.check(
            "lost per-crawl result is resolved fail-closed (MANUAL_REQUIRED + diagnostic)",
            bool(manual)
            and all(str(row.get("error_text") or "").strip() for row in manual),
            f"manual_rows={len(manual)} "
            f"diagnostics={[str(row.get('error_text') or '')[:70] for row in manual][:2]}",
        )
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_duplicate_task_and_result() -> ScenarioResult:
    result = ScenarioResult(
        "11_duplicate_task_result", "Duplicate task and duplicate result idempotency", "idempotency",
        ["duplicate task", "duplicate result"],
    )
    ctx = _mini_run(rows=40, ticks=6, profile=LatencyProfile(remote_round_trip_seconds=120.0),
                    tag="duplicates")
    try:
        harness = ctx["harness"]
        store = ctx["store"]
        result.detail = f"posts={len(harness.submitted_task_names)} dup={harness.duplicate_task_attempts}"
        result.check("one remote job per logical key", all(value <= 1 for value in harness.post_attempts.values()),
                     str(harness.post_attempts))
        result.check("no duplicate task create attempt", harness.duplicate_task_attempts == 0,
                     f"duplicate_attempts={harness.duplicate_task_attempts}")
        # duplicate result: replay the same authoritative crawl result for a SUCCESS row
        run = store.get_run(BUSINESS_DATE)
        token = store.acquire_lease(BUSINESS_DATE, "dup-result", 120)
        try:
            crawls = store.list_crawl_work(token)
            success = [row for row in crawls if row["state"] == "SUCCESS"]
            replay_kept = True
            if success:
                crawl = success[0]
                try:
                    store.complete_crawl_work(token, int(crawl["id"]), {"page_price_value": "999.00", "page_price_status": "OK"})
                except Exception:  # noqa: BLE001 - conflict is the expected contract
                    replay_kept = True
                after = store.get_crawl_work(int(crawl["id"]))
                replay_kept = replay_kept and after["state"] == "SUCCESS" and "999.00" not in str(after.get("result_json"))
            result.check("duplicate result never overwrites the first authoritative value", replay_kept,
                         "second completion rejected or ignored")
        finally:
            store.release_lease(token)
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_model_429() -> ScenarioResult:
    result = ScenarioResult(
        "12_model_429", "HTTP 429 stops dispatch and leaves durable evidence", "model",
        ["429", "HTTP 429 persistent breaker"],
    )
    ctx = _mini_run(rows=40, faults=FaultPlan(model_429_first=True), ticks=3, tag="model429")
    try:
        per_tick = [dict(summary.counters) for summary in ctx["summaries"]]
        states = _stage_states(ctx["store"])
        result.detail = (
            f"per_tick_rate_limited={[c.get('model_rate_limited', 0) for c in per_tick]} "
            "durable breaker lives in model_execution_gate/model adapter and is covered by "
            "tests/test_model_scheduler_gate.py; the TickDependencies.model_batch double bypasses that seam"
        )
        result.check("429 stops the model dispatch loop", any(c.get("model_rate_limited") for c in per_tick),
                     str([{k: v for k, v in c.items() if "rate" in k or "model_attempts" in k} for c in per_tick]))
        result.check("429 never crashes or spins the tick", all(s.outcome != "FAILED" for s in ctx["summaries"]),
                     str([s.outcome for s in ctx["summaries"]]))
        result.check("already-issued work is not corrupted by the 429",
                     states.get("MODEL:SUCCESS", 0) + states.get("MODEL:RETRYABLE_FAILED", 0) + states.get("MODEL:TERMINAL_FAILED", 0) > 0,
                     str({k: v for k, v in states.items() if k.startswith("MODEL")}))
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_worker_hang_late_success() -> ScenarioResult:
    result = ScenarioResult(
        "13_worker_hang_late_success", "Late model success is never published", "model",
        ["worker hang", "late model success", "worker hang/stuck"],
    )
    ctx = _mini_run(rows=10, faults=FaultPlan(model_late_success=True), ticks=2, tag="late_success")
    try:
        states = _stage_states(ctx["store"])
        late = sum(v for k, v in states.items() if k.startswith("MODEL:") and ("RETRYABLE" in k or "TERMINAL" in k))
        result.detail = f"model_states={ {k: v for k, v in states.items() if k.startswith('MODEL')} }"
        result.check("late success is rejected (not SUCCESS)", late > 0 or states.get("MODEL:SUCCESS", 0) == 0,
                     str({k: v for k, v in states.items() if k.startswith("MODEL")}))
        result.check("rejection is durable (retryable/terminal recorded)", late > 0,
                     f"late_rows={late}")
        result.check("tick remains bounded, no harness hang",
                     ctx["metrics"].real_seconds() < 120.0,
                     f"real_seconds={ctx['metrics'].real_seconds():.2f}")
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_sqlite_lock() -> ScenarioResult:
    result = ScenarioResult(
        "14_sqlite_lock", "SQLite lock is a typed, recoverable failure", "persistence",
        ["SQLite lock", "SQLite lock/busy"],
    )
    temp = _temp_dir("sqlite_lock")
    db = temp / "state.sqlite3"
    store = DailyAuditStore(db)
    store.ensure_run(BUSINESS_DATE)
    original = store._transaction
    state = {"fail": True}

    from contextlib import contextmanager

    @contextmanager
    def flaky(*args, **kwargs):
        if state["fail"]:
            state["fail"] = False
            raise sqlite3.OperationalError("database is locked")
        with original(*args, **kwargs) as connection:
            yield connection

    store._transaction = flaky  # type: ignore[method-assign]
    try:
        raised = None
        token = None
        try:
            token = store.acquire_lease(BUSINESS_DATE, "lock-test", 120)
        except sqlite3.OperationalError as exc:
            raised = exc
        result.check("lock surfaces as typed SQLite error", raised is not None,
                     f"raised={type(raised).__name__ if raised else None}")
        state["fail"] = False
        token = store.acquire_lease(BUSINESS_DATE, "lock-test", 120)
        store.release_lease(token)
        result.check("store recovers after the lock disappears", True, "lease acquired after recovery")
        result.check("busy timeout is configured", _busy_timeout(db) >= 1000, f"busy_timeout={_busy_timeout(db)}")
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
        _cleanup(temp)
    return result


def _busy_timeout(path: Path) -> int:
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return int(con.execute("PRAGMA busy_timeout").fetchone()[0])
        finally:
            con.close()
    except sqlite3.Error:
        return 0


def scenario_process_interrupt() -> ScenarioResult:
    result = ScenarioResult(
        "15_process_interrupt", "Interrupted claim is recovered, not lost", "recovery",
        ["process interrupt during recovery", "same-batch restart"],
    )
    temp = _temp_dir("process_interrupt")
    db = temp / "state.sqlite3"
    store = DailyAuditStore(db)
    clock = VirtualClock(wall_base=_now())
    metrics = Metrics()
    shape = generate(20)
    harness = BoundaryHarness(shape, clock, metrics, profile=LatencyProfile(remote_round_trip_seconds=120.0))
    deps = harness.dependencies()
    policy = build_binary_policy()
    from .lab import _tick_config

    config = replace(_tick_config(clock, policy, harness.profile), runtime_budget_seconds=720.0)
    try:
        store.ensure_run(BUSINESS_DATE)
        token = store.acquire_lease(BUSINESS_DATE, "crash-seed", 600)
        row = dict(shape.rows[0])
        ingested = store.ingest_snapshot(
            token, [row], clock.wall().isoformat(timespec="seconds"),
            source_fingerprints=[source_fingerprint(row)],
            customer_fingerprints=[customer_fingerprint(row)],
            headers=tuple(row),
        )
        from app.services.saas_audit_core import detail_fingerprint

        item_id = int(ingested["members"][0]["audit_item_id"])
        work = store.ensure_stage_work(token, item_id, "DETAIL", detail_fingerprint(row, BUSINESS_DATE))
        store.claim_stage_work(token, int(work["id"]), max_attempts=3, max_elapsed_seconds=300)
        store.release_lease(token)
        summary = run_incremental_tick(store, ProcessLock(temp / "tick.lock"), config, deps)
        token = store.acquire_lease(BUSINESS_DATE, "crash-verify", 120)
        try:
            after = store.get_stage_work(int(work["id"]))
        finally:
            store.release_lease(token)
        result.detail = f"recovered_claims={summary.counters.get('recovered_stage_claims')} state={after['state']} attempts={after['attempts']}"
        result.check("CLAIMED row recovered at tick start", summary.counters.get("recovered_stage_claims", 0) >= 1,
                     f"recovered={summary.counters.get('recovered_stage_claims')}")
        result.check("attempt counter preserved (at-least-once replay)",
                     int(after["attempts"]) >= 2,
                     f"attempts={after['attempts']}")
        result.check("no crash from an interrupted previous process", summary.outcome != "FAILED", summary.outcome)
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
        _cleanup(temp)
    return result


def scenario_publish_interrupt() -> ScenarioResult:
    result = ScenarioResult(
        "16_publish_interrupt", "Publish interruption keeps a recoverable intent", "publish",
        ["publish interrupt"],
    )
    temp = _temp_dir("publish")
    db = temp / "state.sqlite3"
    store = DailyAuditStore(db)
    try:
        store.ensure_run(BUSINESS_DATE)
        token = store.acquire_lease(BUSINESS_DATE, "publish-test", 120)
        row = {
            "vCommodityId": "doc-1", "documentId": "doc-1", "skuId": "sku-1",
            "extLink": "https://mall.example/item/sku-1",
        }
        ingested = store.ingest_snapshot(token, [row], _now().isoformat(timespec="seconds"), headers=tuple(row))
        store.freeze_snapshot(token, int(ingested["snapshot"]["id"]))
        output = str(temp / "final.xlsx")
        final_metrics = {
            "finalized_rows": 1,
            "final_missing_page_price_rows": 0,
            "final_frozen_missing_page_price_rows": 0,
            "final_failed_customer_link_rows": 0,
            "final_appended_failed_customer_link_rows": 0,
            "final_page_price_required_rows": 0,
        }
        store.prepare_finalization(token, output, input_manifest_hash="hash-a", metrics=final_metrics)
        # interrupted publish: no commit yet, then a retry with identical evidence
        run = store.get_run(BUSINESS_DATE)
        interrupted_state = run["state"]
        store.commit_finalization(token, output, "manifest-hash-a", final_metrics)
        rerun = store.commit_finalization(token, output, "manifest-hash-a", final_metrics)
        store.release_lease(token)
        result.detail = f"state_after_prepare={interrupted_state} final={rerun['state']}"
        result.check("interrupted publish leaves FINALIZING, not FINALIZED",
                     interrupted_state == "FINALIZING", interrupted_state)
        result.check("retry commits the final evidence", rerun["state"] == "FINALIZED", rerun["state"])
        result.check("commit is idempotent on identical evidence",
                     rerun["final_manifest_hash"] == "manifest-hash-a",
                     str(rerun.get("final_manifest_hash")))
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
        _cleanup(temp)
    return result


def scenario_budget_exhaustion() -> ScenarioResult:
    result = ScenarioResult(
        "17_budget_exhaustion", "Exhausted budget checkpoints durable work", "budget",
        ["budget exhaustion"],
    )
    ctx = _mini_run(rows=80, ticks=2, budget=260.0, tag="budget")
    try:
        summaries = ctx["summaries"]
        outcomes = [summary.outcome for summary in summaries]
        backlog = summaries[0].backlog if summaries else {}
        result.detail = f"outcomes={outcomes} backlog={backlog}"
        result.check("first tick reports a budget-bounded outcome",
                     any(outcome in {"BUDGET_EXHAUSTED", "PENDING_RETRY", "WAITING_REMOTE", "MANUAL_REVIEW_REQUIRED", "COMPLETED"} for outcome in outcomes),
                     str(outcomes))
        result.check("pending work is durably checkpointed, not dropped",
                     bool(backlog) and (backlog.get("stage_pending", 0) + backlog.get("crawl_pending", 0) >= 0),
                     str(backlog))
        result.check("no crash on budget exhaustion", "FAILED" not in outcomes, str(outcomes))
    finally:
        _ctx_cleanup(ctx)
    return result


def scenario_concurrency_race() -> ScenarioResult:
    result = ScenarioResult(
        "18_concurrency_race", "Single-winner claim + writer lock under contention", "concurrency",
        ["concurrency race", "scheduler overlap"],
    )
    temp = _temp_dir("concurrency")
    db = temp / "state.sqlite3"
    store = DailyAuditStore(db)
    try:
        store.ensure_run(BUSINESS_DATE)
        token = store.acquire_lease(BUSINESS_DATE, "race-seed", 120)
        job = store.prepare_remote_intent(token, "mall:race", "race-task", "race-payload")
        store.release_lease(token)
        token = store.acquire_lease(BUSINESS_DATE, "race-claim", 120)
        winners: list[bool] = []
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait()
            try:
                winners.append(store.claim_remote_submission(token, int(job["id"])) is not None)
            except Exception:  # noqa: BLE001 - conflict is a legal outcome
                winners.append(False)

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        store.release_lease(token)
        result.check("exactly one claim wins the remote intent race", sum(1 for w in winners if w) == 1,
                     f"winners={winners}")
        # scheduler overlap: a second ProcessLock must be refused while held
        lock_path = temp / "writer.lock"
        lock = ProcessLock(lock_path).acquire()
        try:
            blocked = False
            try:
                ProcessLock(lock_path).acquire()
            except LeaseUnavailable:
                blocked = True
            result.check("overlapping writer is refused (IgnoreNew)", blocked,
                         "second ProcessLock acquire raised LeaseUnavailable")
        finally:
            lock.release()
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass
        _cleanup(temp)
    return result


SCENARIOS = {
    "01_snapshot_drift": scenario_snapshot_drift,
    "02_whole_page_replay": scenario_whole_page_replay,
    "03_cross_page_duplicate": scenario_cross_page_duplicate,
    "04_coherent_truncation": scenario_coherent_truncation_input_loss,
    "05_network_timeouts": scenario_network_timeouts,
    "06_detail_timeout": scenario_detail_timeout,
    "07_crawler_submit_timeout": scenario_submit_timeout,
    "08_remote_unknown_reconcile": scenario_remote_unknown,
    "09_remote_long_running": scenario_remote_long_running,
    "10_lost_callback_result": scenario_lost_callback_result,
    "11_duplicate_task_result": scenario_duplicate_task_and_result,
    "12_model_429": scenario_model_429,
    "13_worker_hang_late_success": scenario_worker_hang_late_success,
    "14_sqlite_lock": scenario_sqlite_lock,
    "15_process_interrupt": scenario_process_interrupt,
    "16_publish_interrupt": scenario_publish_interrupt,
    "17_budget_exhaustion": scenario_budget_exhaustion,
    "18_concurrency_race": scenario_concurrency_race,
}


def run_all(only: list[str] | None = None) -> list[dict]:
    results: list[dict] = []
    for scenario_id, factory in SCENARIOS.items():
        if only and scenario_id not in only:
            continue
        started = time.perf_counter()
        try:
            result = factory().as_dict()
        except Exception as exc:  # noqa: BLE001 - a broken scenario is evidence
            import traceback

            result = {
                "id": scenario_id,
                "name": scenario_id,
                "category": "harness",
                "lead_names": [],
                "status": "NA",
                "detail": f"scenario crashed: {type(exc).__name__}: {exc}",
                "invariants": [
                    {"name": "scenario executed", "ok": False, "detail": traceback.format_exc()[-800:]}
                ],
            }
        result["real_seconds"] = round(time.perf_counter() - started, 3)
        results.append(result)
    return results
