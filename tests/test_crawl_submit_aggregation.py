"""Crawler task aggregation: fewer small tasks without losing/merging work."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.services.daily_audit_store import DailyAuditStore
from app.workflows.incremental_price_audit import (
    CrawlMember,
    CrawlPlan,
    TickBudget,
    TickConfig,
    TickDependencies,
    _empty_counters,
    _submit,
)

DATE = "2026-08-11"


@dataclass
class Clock:
    value: float = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@dataclass
class State:
    now: datetime = field(default_factory=lambda: datetime(2026, 8, 11, 10, 0, tzinfo=UTC))
    submitted: list[dict] = field(default_factory=list)
    plan_calls: int = 0

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def _row(v: str, mall: str = "mall-a", source: str = "src-a", sku: str | None = None) -> dict:
    sku = sku or f"sku-{v}"
    return {
        "vCommodityId": v,
        "documentId": v,
        "skuId": sku,
        "extLink": f"https://shop.example/{mall}/{v}",
        "fourCategoryId": "cat",
        "list_reference_price": "10",
        "queryStr": "title",
        "skuName": "title",
        "mall_key": mall,
        "__crawl_required": True,
        "__crawl_mall_key": mall,
        "__crawl_mall_source_id": source,
        "__crawl_backend_version": "batch-url-v1",
    }


def _deps(state: State) -> TickDependencies:
    def plan(items, timeout):
        state.plan_calls += 1
        groups: dict[str, list[CrawlMember]] = {}
        for item in items:
            row = item["row"]
            if not row.get("__crawl_required"):
                continue
            mall = row["__crawl_mall_key"]
            groups.setdefault(mall, []).append(
                CrawlMember(
                    mall_key=mall,
                    source_id=row["vCommodityId"],
                    sku_id=row["skuId"],
                    exact_url=row["extLink"],
                    backend_version="batch-url-v1",
                    row=row,
                )
            )
        return [
            CrawlPlan(
                mall_key=mall,
                logical_key=f"proposal:{mall}:{len(members)}",
                task_name="",
                payload_hash="",
                members=tuple(members),
            )
            for mall, members in groups.items()
        ]

    def finalize(plan, members, timeout):
        skus = [member.sku_id for member in members]
        key = "|".join(skus)
        return CrawlPlan(
            mall_key=plan.mall_key,
            logical_key=f"{plan.mall_key}:{hashlib.sha256(key.encode()).hexdigest()}",
            task_name=f"task-{plan.mall_key}-{len(members)}",
            payload_hash=hashlib.sha256(key.encode()).hexdigest(),
            payload_json={"mall": plan.mall_key, "skus": skus},
            members=tuple(members),
        )

    def submit(job, crawls, timeout):
        state.submitted.append({"job_id": int(job["id"]), "crawls": len(crawls)})
        return {
            "remote_identity": f"remote-{int(job['id'])}",
            "state": "SUBMITTED",
        }

    return TickDependencies(
        discover=lambda timeout: None,  # type: ignore[arg-type,return-value]
        plan_crawl=plan,
        finalize_crawl_plan=finalize,
        submit_crawl=submit,
        wall_clock=lambda: state.now,
    )


def _config(
    *,
    enabled: bool = True,
    # These tests pin the explicit legacy cross-tick fill mode so the opt-in
    # aggregation capability stays covered.  Production defaults to same-tick;
    # see tests/test_crawl_same_tick_submit_20261218.py.
    same_tick_only: bool = False,
    target: int = 3,
    max_wait: float = 600.0,
    cutoff_lead: float = 60.0,
    cutoff: datetime | None = None,
    low_flow: int = 0,
) -> TickConfig:
    return TickConfig(
        business_date=DATE,
        runtime_budget_seconds=720,
        heavy_work_reserve_seconds=120,
        lease_ttl_seconds=1440,
        cutoff_at=cutoff or datetime(2026, 8, 11, 23, 0, tzinfo=UTC),
        crawl_submit_aggregation_enabled=enabled,
        crawl_submit_same_tick_only=same_tick_only,
        crawl_submit_target_members=target,
        crawl_submit_max_wait_seconds=max_wait,
        crawl_submit_cutoff_lead_seconds=cutoff_lead,
        crawl_submit_low_flow_threshold_members=low_flow,
    )


class Harness:
    def __init__(self, tmp_path):
        self.store = DailyAuditStore(tmp_path / "state.sqlite3")
        self.store.ensure_run(DATE)
        self.token = self.store.acquire_lease(DATE, "aggregation-test", 1440)
        self.clock = Clock()
        self.state = State()
        self.rows: list[dict] = []
        self.items: list[dict] = []

    def add_rows(self, rows: list[dict]) -> None:
        self.rows.extend(rows)
        observed = self.state.now.isoformat(timespec="seconds")
        ingested = self.store.ingest_snapshot(
            self.token,
            self.rows,
            observed,
            source_fingerprints=[f"src-{r['vCommodityId']}" for r in self.rows],
            customer_fingerprints=[f"cust-{r['vCommodityId']}" for r in self.rows],
            headers=["vCommodityId"],
        )
        self.items = self.store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))

    def replace_rows(self, rows: list[dict]) -> None:
        """Publish a new snapshot whose row set is exactly ``rows``."""
        self.rows = list(rows)
        self.add_rows([])

    def submit(self, config: TickConfig) -> dict:
        counters: dict[str, int] = _empty_counters()
        budget = TickBudget(self.clock.value, 720.0, 120.0, self.clock)
        result = _submit(
            self.store,
            self.token,
            self.items,
            config,
            _deps(self.state),
            budget,
            counters,
        )
        self.clock.advance(1.0)
        return {"result": result, "counters": counters}


def _jobs(store, token):
    return store.list_remote_jobs(token)


def _crawls(store, token):
    return store.list_crawl_work(token)


def test_aggregation_defers_small_batches_and_flushes_at_target(tmp_path):
    h = Harness(tmp_path)
    config = _config(target=3, max_wait=3600)
    h.add_rows([_row("doc-1")])
    first = h.submit(config)
    assert first["result"] is True
    assert first["counters"].get("crawl_submitted", 0) == 0
    assert _jobs(h.store, h.token) == []
    pending = _crawls(h.store, h.token)
    assert len(pending) == 1 and pending[0]["state"] == "PENDING"
    assert pending[0]["pending_since"] == "2026-08-11T10:00:00+00:00"

    h.state.advance(300)
    h.add_rows([_row("doc-2"), _row("doc-3")])
    second = h.submit(config)
    assert second["result"] is True
    assert second["counters"].get("crawl_submitted", 0) == 1
    jobs = _jobs(h.store, h.token)
    assert len(jobs) == 1
    linked = [c for c in _crawls(h.store, h.token) if c["remote_job_id"] == int(jobs[0]["id"])]
    assert len(linked) == 3
    assert all(c["mall_key"] == "mall-a" for c in linked)

    # Re-running the same pass must not create a duplicate task for the bound work.
    third = h.submit(config)
    assert third["counters"].get("crawl_submitted", 0) == 0
    assert len(_jobs(h.store, h.token)) == 1


def test_aggregation_max_wait_flushes_an_old_small_batch(tmp_path):
    h = Harness(tmp_path)
    config = _config(target=100, max_wait=600, cutoff_lead=60)
    h.add_rows([_row("doc-1")])
    assert h.submit(config)["counters"].get("crawl_submitted", 0) == 0
    h.state.advance(599)
    assert h.submit(config)["counters"].get("crawl_submitted", 0) == 0
    h.state.advance(2)
    flushed = h.submit(config)
    assert flushed["counters"].get("crawl_submitted", 0) == 1
    jobs = _jobs(h.store, h.token)
    assert len(jobs) == 1
    crawls = _crawls(h.store, h.token)
    assert sum(1 for c in crawls if c["remote_job_id"] == int(jobs[0]["id"])) == 1


def test_aggregation_flushes_everything_near_cutoff(tmp_path):
    h = Harness(tmp_path)
    cutoff = datetime(2026, 8, 11, 10, 20, tzinfo=UTC)
    config = _config(target=100, max_wait=3600, cutoff_lead=300, cutoff=cutoff)
    h.add_rows([_row("doc-1")])
    assert h.submit(config)["counters"].get("crawl_submitted", 0) == 0
    h.state.now = datetime(2026, 8, 11, 10, 14, 59, tzinfo=UTC)
    assert h.submit(config)["counters"].get("crawl_submitted", 0) == 0
    h.state.now = datetime(2026, 8, 11, 10, 15, 0, tzinfo=UTC)
    assert h.submit(config)["counters"].get("crawl_submitted", 0) == 1
    assert len(_jobs(h.store, h.token)) == 1


def test_aggregation_never_merges_different_malls(tmp_path):
    h = Harness(tmp_path)
    config = _config(target=2, max_wait=3600)
    h.add_rows([_row("doc-a1", "mall-a", "src-a"), _row("doc-b1", "mall-b", "src-b")])
    assert h.submit(config)["counters"].get("crawl_submitted", 0) == 0
    h.state.advance(60)
    h.add_rows(
        [
            _row("doc-a2", "mall-a", "src-a"),
            _row("doc-b2", "mall-b", "src-b"),
        ]
    )
    flushed = h.submit(config)
    assert flushed["counters"].get("crawl_submitted", 0) == 2
    jobs = _jobs(h.store, h.token)
    assert len(jobs) == 2
    by_mall: dict[str, set[int]] = {}
    for job in jobs:
        by_mall.setdefault(str(job["mall_key"]), set()).add(int(job["id"]))
    assert set(by_mall) == {"mall-a", "mall-b"}
    assert all(len(ids) == 1 for ids in by_mall.values())
    crawl_by_job: dict[int, list[str]] = {}
    for crawl in _crawls(h.store, h.token):
        crawl_by_job.setdefault(int(crawl["remote_job_id"]), []).append(str(crawl["mall_key"]))
    for mall, ids in by_mall.items():
        job_id = next(iter(ids))
        assert len(crawl_by_job[job_id]) == 2
        assert set(crawl_by_job[job_id]) == {mall}


def test_aggregation_disabled_keeps_eager_single_row_submission(tmp_path):
    h = Harness(tmp_path)
    config = _config(enabled=False, target=100, max_wait=3600)
    h.add_rows([_row("doc-1")])
    result = h.submit(config)
    assert result["counters"].get("crawl_submitted", 0) == 1
    assert len(_jobs(h.store, h.token)) == 1


def test_low_flow_pending_is_submitted_immediately_instead_of_waiting_for_target(tmp_path):
    """Low traffic cannot fill a useful slice soon -> timely single submit."""
    h = Harness(tmp_path)
    config = _config(target=100, max_wait=3600, low_flow=200)
    h.add_rows([_row("doc-1")])
    result = h.submit(config)
    assert result["counters"].get("crawl_submitted", 0) == 1
    assert not result["counters"].get("crawl_submit_deferred_passes")
    assert len(_jobs(h.store, h.token)) == 1


def test_deferred_pending_crawl_survives_row_changing_in_later_snapshot(tmp_path):
    """A deferred crawl must not be stranded when its snapshot row disappears."""
    h = Harness(tmp_path)
    config = _config(target=100, max_wait=3600, low_flow=0)
    h.add_rows([_row("doc-1")])
    first = h.submit(config)
    assert first["counters"].get("crawl_submitted", 0) == 0
    first_crawl = _crawls(h.store, h.token)[0]
    assert first_crawl["state"] == "PENDING"
    assert first_crawl["remote_job_id"] is None
    assert first_crawl["source_row_json"]

    # Next snapshot no longer contains doc-1 (removed or link changed); a new
    # row appears instead.  The deferred pending crawl must remain reachable.
    h.state.advance(60)
    h.replace_rows([_row("doc-2")])
    second = h.submit(config)
    assert second["counters"].get("crawl_submitted", 0) == 0
    assert second["counters"].get("crawl_submit_orphan_pending", 0) == 1
    pending_ids = {
        int(c["id"])
        for c in _crawls(h.store, h.token)
        if c["remote_job_id"] is None and c["state"] == "PENDING"
    }
    assert int(first_crawl["id"]) in pending_ids

    h.state.advance(3600)
    third = h.submit(config)
    assert third["counters"].get("crawl_submitted", 0) == 1
    jobs = _jobs(h.store, h.token)
    assert len(jobs) == 1
    linked = [c for c in _crawls(h.store, h.token) if c["remote_job_id"] == int(jobs[0]["id"])]
    assert {int(c["id"]) for c in linked} == pending_ids
    assert all(c["state"] == "SUBMITTED" for c in linked)


def test_ensure_crawl_work_sets_pending_since_once_and_resets_on_new_fingerprint(tmp_path):
    h = Harness(tmp_path)
    first = h.store.ensure_crawl_work(
        h.token,
        "mall-a",
        "sku-1",
        "https://shop.example/mall-a/doc-1",
        "batch-url-v1",
        "fp-1",
        source_id="doc-1",
        pending_since="2026-08-11T10:00:00+00:00",
    )
    assert first["pending_since"] == "2026-08-11T10:00:00+00:00"
    again = h.store.ensure_crawl_work(
        h.token,
        "mall-a",
        "sku-1",
        "https://shop.example/mall-a/doc-1",
        "batch-url-v1",
        "fp-1",
        source_id="doc-1",
        pending_since="2026-08-11T10:05:00+00:00",
    )
    assert again["pending_since"] == "2026-08-11T10:00:00+00:00"
    reset = h.store.ensure_crawl_work(
        h.token,
        "mall-a",
        "sku-1",
        "https://shop.example/mall-a/doc-1",
        "batch-url-v1",
        "fp-2",
        source_id="doc-1",
        pending_since="2026-08-11T10:05:00+00:00",
    )
    assert reset["pending_since"] == "2026-08-11T10:05:00+00:00"
    assert reset["state"] == "PENDING"
