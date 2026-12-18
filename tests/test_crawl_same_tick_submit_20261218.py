# -*- coding: utf-8 -*-
"""Same-tick crawl submission policy (2026-12-18).

Production policy: every crawl member that is ready in a submit pass is
aggregated by mall through the existing planner/slicer and submitted in that
same pass.  There is no intentional cross-tick hold to fill a 100-member slice
or for low flow; only an explicitly exhausted tick budget may delay ready work,
and that delay is counted under ``crawl_submit_deferred_budget_*`` /
``crawl_submit_defer_reason_budget_insufficient``.

These tests exercise the pure submit pass (``_submit``) with a production-like
mall/source/shop planner and a <=100 slicer.  No network, no production DB.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.saas_audit_core import crawl_fingerprint
from app.workflows.incremental_price_audit import (
    CrawlMember,
    CrawlPlan,
    DiscoveredState,
    TickBudget,
    TickConfig,
    TickDependencies,
    _crawl_submit_flush_reason,
    _empty_counters,
    _submit,
    run_incremental_tick,
)

DATE = "2026-08-11"
SLICE_SIZE = 100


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
    submitted: list[dict[str, Any]] = field(default_factory=list)
    plan_calls: int = 0
    plan_advance_seconds: float = 0.0
    plan_clock: Clock | None = None

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def _row(
    v: str,
    mall: str = "mall-a",
    source: str = "src-a",
    sku: str | None = None,
    *,
    url: str | None = None,
    shop: str = "Shop A",
) -> dict[str, Any]:
    sku = sku or f"sku-{v}"
    return {
        "vCommodityId": v,
        "documentId": v,
        "skuId": sku,
        "extLink": url or f"https://shop.example/{mall}/{v}",
        "fourCategoryId": "cat",
        "shopName": shop,
        "vendorName": shop,
        "list_reference_price": "10",
        "queryStr": "title",
        "skuName": "title",
        "mall_key": mall,
        "__crawl_required": True,
        "__crawl_mall_key": mall,
        "__crawl_mall_source_id": source,
        "__crawl_backend_version": "batch-url-v1",
    }


def _items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"row": row} for row in rows]


def _member_key(member: CrawlMember) -> tuple[str, str, str, str, str]:
    return (
        str(member.mall_key),
        str(member.source_id),
        str(member.sku_id),
        str(member.exact_url).strip(),
        str(member.backend_version),
    )


def _plan_for(mall: str, members: tuple[CrawlMember, ...]) -> CrawlPlan:
    identities = [_member_key(member) for member in members]
    digest = hashlib.sha256(
        json.dumps(identities, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return CrawlPlan(
        mall_key=mall,
        logical_key=f"{mall}:{digest}",
        task_name=f"task-{mall}-{digest[:12]}",
        payload_hash=digest,
        payload_json={"mall": mall, "members": [list(item) for item in identities]},
        members=members,
    )


def _deps(state: State) -> TickDependencies:
    def plan(items, timeout):
        state.plan_calls += 1
        if state.plan_clock is not None and state.plan_advance_seconds:
            state.plan_clock.advance(state.plan_advance_seconds)
            state.advance(state.plan_advance_seconds)
        groups: dict[tuple[str, str, str], list[CrawlMember]] = {}
        for item in items:
            row = item["row"]
            # Mirror production routing: snapshot rows carry __crawl_required;
            # a recovered durable row may omit it, in which case mall+URL decide.
            if "__crawl_required" in row and not bool(row.get("__crawl_required")):
                continue
            mall = str(row.get("__crawl_mall_key") or "")
            url = str(row.get("extLink") or "").strip()
            if not mall or not url:
                continue
            source = str(row.get("vCommodityId") or row.get("documentId") or "")
            source_id = str(row.get("__crawl_mall_source_id") or "")
            mall_name = str(row.get("shopName") or "")
            member = CrawlMember(
                mall_key=mall,
                source_id=source,
                sku_id=str(row.get("skuId") or ""),
                exact_url=url,
                backend_version=str(row.get("__crawl_backend_version") or "batch-url-v1"),
                row=row,
            )
            groups.setdefault((mall, source_id, mall_name), []).append(member)
        plans: list[CrawlPlan] = []
        for (mall, _source_id, _mall_name), members in sorted(groups.items()):
            for start in range(0, len(members), SLICE_SIZE):
                plans.append(_plan_for(mall, tuple(members[start:start + SLICE_SIZE])))
        return plans

    def finalize(plan, members, timeout):
        if tuple(members) == tuple(plan.members):
            return plan
        return _plan_for(plan.mall_key, tuple(members))

    def submit(job, crawls, timeout):
        state.submitted.append(
            {
                "job_id": int(job["id"]),
                "mall_key": str(job["mall_key"]),
                "task_name": str(job["task_name"]),
                "payload": job.get("payload_json"),
                "crawls": [int(crawl["id"]) for crawl in crawls],
            }
        )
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


def _fingerprint(row: dict[str, Any]) -> str:
    return crawl_fingerprint(
        row,
        str(row["__crawl_mall_key"]),
        DATE,
        str(row["__crawl_backend_version"]),
    )


def _config(**overrides: Any) -> TickConfig:
    values: dict[str, Any] = dict(
        business_date=DATE,
        runtime_budget_seconds=720,
        heavy_work_reserve_seconds=120,
        lease_ttl_seconds=1440,
        cutoff_at=datetime(2026, 8, 11, 23, 0, tzinfo=UTC),
        crawl_submit_aggregation_enabled=True,
        # Production defaults: same-tick; target=100; max_wait=3600;
        # cutoff_lead=3600; low_flow=200 stay only as opt-in legacy knobs.
    )
    values.update(overrides)
    return TickConfig(**values)


class Harness:
    def __init__(self, tmp_path):
        self.db_path = tmp_path / "state.sqlite3"
        self._open()
        self.clock = Clock()
        self.state = State()
        self.rows: list[dict[str, Any]] = []

    def _open(self) -> None:
        self.store = DailyAuditStore(self.db_path)
        self.store.ensure_run(DATE)
        self.token = self.store.acquire_lease(DATE, "same-tick-test", 1440)

    def restart(self) -> None:
        """Drop the store object and reopen the same durable SQLite file."""
        try:
            self.store.release_lease(self.token)
        except Exception:  # noqa: BLE001 - best-effort lab-style restart
            pass
        try:
            self.store.close_pools()
        except Exception:  # noqa: BLE001 - best-effort lab-style restart
            pass
        self._open()

    def add_rows(self, rows: list[dict[str, Any]], *, replace: bool = False) -> None:
        if replace:
            self.rows = list(rows)
        else:
            self.rows.extend(rows)

    def submit(
        self,
        config: TickConfig | None = None,
        *,
        budget: TickBudget | None = None,
        items: list[dict[str, Any]] | None = None,
        advance_after: float = 1.0,
    ) -> dict[str, Any]:
        counters: dict[str, int] = _empty_counters()
        if budget is None:
            budget = TickBudget(self.clock.value, 720.0, 120.0, self.clock)
        result = _submit(
            self.store,
            self.token,
            _items(self.rows) if items is None else items,
            config or _config(),
            _deps(self.state),
            budget,
            counters,
        )
        if advance_after:
            self.state.advance(advance_after)
            self.clock.advance(advance_after)
        return {"result": result, "counters": counters, "budget": budget}


def _crawls(h: Harness) -> list[dict[str, Any]]:
    return h.store.list_crawl_work(h.token)


def _jobs(h: Harness) -> list[dict[str, Any]]:
    return h.store.list_remote_jobs(h.token)


def _expected_slice_count(rows: list[dict[str, Any]]) -> int:
    per_group: dict[tuple[str, str, str], int] = {}
    for row in rows:
        key = (
            str(row["__crawl_mall_key"]),
            str(row["__crawl_mall_source_id"]),
            str(row.get("shopName") or ""),
        )
        per_group[key] = per_group.get(key, 0) + 1
    return sum((count + SLICE_SIZE - 1) // SLICE_SIZE for count in per_group.values())


def _assert_complete_partition(h: Harness, rows: list[dict[str, Any]]) -> None:
    crawls = _crawls(h)
    jobs = _jobs(h)
    expected_identities = {
        (
            str(row["__crawl_mall_key"]),
            str(row["vCommodityId"]),
            str(row["skuId"]),
            str(row["extLink"]).strip(),
            str(row["__crawl_backend_version"]),
        )
        for row in rows
    }
    actual_identities = [
        (
            str(crawl["mall_key"]),
            str(crawl["source_id"]),
            str(crawl["sku_id"]),
            str(crawl["exact_url"]).strip(),
            str(crawl["backend_version"]),
        )
        for crawl in crawls
    ]
    assert len(actual_identities) == len(set(actual_identities))
    assert set(actual_identities) == expected_identities

    linked = [crawl for crawl in crawls if crawl.get("remote_job_id") is not None]
    unbound = [crawl for crawl in crawls if crawl.get("remote_job_id") is None]
    assert unbound == []
    assert len(linked) == len(crawls)
    assert all(str(crawl["state"]) == "SUBMITTED" for crawl in crawls)

    by_job: dict[int, list[dict[str, Any]]] = {}
    for crawl in linked:
        by_job.setdefault(int(crawl["remote_job_id"]), []).append(crawl)
    assert set(by_job) == {int(job["id"]) for job in jobs}
    for job in jobs:
        members = by_job[int(job["id"])]
        assert 1 <= len(members) <= SLICE_SIZE
        assert {str(member["mall_key"]) for member in members} == {str(job["mall_key"])}
        payload = job.get("payload_json")
        if isinstance(payload, str):
            payload = json.loads(payload)
        assert payload["mall"] == str(job["mall_key"])
        assert len(payload["members"]) == len(members)

    task_names = [str(job["task_name"]) for job in jobs]
    assert len(task_names) == len(set(task_names))


# ---------------------------------------------------------------------------
# Config / pure policy
# ---------------------------------------------------------------------------
def test_tick_config_defaults_are_same_tick_aggregation():
    default = TickConfig(business_date=DATE)
    assert default.crawl_submit_aggregation_enabled is False  # legacy/offline eager
    assert default.crawl_submit_same_tick_only is True  # production runtime passes enabled=True

    production_like = TickConfig(
        business_date=DATE,
        crawl_submit_aggregation_enabled=True,
    )
    assert production_like.crawl_submit_same_tick_only is True
    # Even though the old cross-tick knobs retain their historical values, the
    # production default release decision is same-tick.
    assert production_like.crawl_submit_max_wait_seconds == 3600.0
    assert production_like.crawl_submit_target_members == 100
    assert production_like.crawl_submit_low_flow_threshold_members == 200
    now = datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
    assert (
        _crawl_submit_flush_reason(
            [_row("doc-1")], now, production_like
        )
        == "same_tick"
    )


def test_same_tick_reason_is_immediate_even_outside_low_flow_and_target():
    """201 rows, no mall near 100 and total > 200: old policy deferred this."""
    rows = [_row(f"doc-{i}", mall=f"mall-{i % 16}", source=f"src-{i % 16}", shop=f"Shop {i % 16}") for i in range(201)]
    cfg = _config()  # production defaults: target=100, max_wait=3600, low_flow=200
    assert _crawl_submit_flush_reason(rows, datetime(2026, 8, 11, 10, 0, tzinfo=UTC), cfg) == "same_tick"
    assert cfg.crawl_submit_low_flow_threshold_members == 200


def test_legacy_cross_tick_mode_remains_configurable_opt_in():
    cfg = _config(
        crawl_submit_same_tick_only=False,
        crawl_submit_target_members=100,
        crawl_submit_max_wait_seconds=3600,
        crawl_submit_cutoff_lead_seconds=3600,
        crawl_submit_low_flow_threshold_members=0,
    )
    now = datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
    crawls = [{"mall_key": "mall-a", "pending_since": now.isoformat()}]
    assert _crawl_submit_flush_reason(crawls, now + timedelta(seconds=3599), cfg) is None
    assert _crawl_submit_flush_reason(crawls, now + timedelta(seconds=3600), cfg) == "max_wait"


# ---------------------------------------------------------------------------
# Required sizes: aggregate by mall and submit in the SAME tick
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("size", [100, 200, 201, 500, 1000, 6000, 10000])
def test_all_ready_items_submitted_same_tick_for_required_sizes(tmp_path, size):
    h = Harness(tmp_path)
    rows = [
        _row(
            f"doc-{i}",
            mall=f"mall-{i % 16:02d}",
            source=f"src-{i % 16:02d}",
            shop=f"Shop {i % 16:02d}",
        )
        for i in range(size)
    ]
    h.add_rows(rows)
    out = h.submit()  # production-default config
    counters = out["counters"]
    assert out["result"] is True
    assert counters["crawl_submitted"] == _expected_slice_count(rows)
    assert counters["crawl_submit_deferred_members"] == 0
    assert counters["crawl_submit_deferred_passes"] == 0
    assert counters["crawl_submit_deferred_budget_members"] == 0
    assert counters["crawl_submit_deferred_budget_passes"] == 0
    assert counters["crawl_submit_flush_events"] == 1
    assert counters["crawl_submit_flush_reason_same_tick"] == 1
    assert counters["crawl_submit_historical_members"] == 0
    assert counters["crawl_submit_flushed_members"] == len(
        {
            (row["__crawl_mall_key"], row["vCommodityId"], row["skuId"], row["extLink"])
            for row in rows
        }
    )
    assert counters["crawl_submit_active_aggregation_wait_max_ms"] == 0
    assert counters["crawl_submit_active_aggregation_wait_rows"] == 0
    assert counters["crawl_submit_oldest_pending_age_seconds"] == 0
    assert len(_jobs(h)) == _expected_slice_count(rows)
    _assert_complete_partition(h, rows)


# ---------------------------------------------------------------------------
# Edge shapes: multi-mall, single-mall, low flow, burst, near cutoff
# ---------------------------------------------------------------------------
def test_multi_mall_small_batch_never_merges_malls(tmp_path):
    h = Harness(tmp_path)
    rows = [
        _row("a-1", "mall-a", "src-a", shop="A"),
        _row("a-2", "mall-a", "src-a", shop="A"),
        _row("b-1", "mall-b", "src-b", shop="B"),
        _row("c-1", "mall-c", "src-c", shop="C"),
    ]
    h.add_rows(rows)
    out = h.submit()
    assert out["counters"]["crawl_submit_flush_reason_same_tick"] == 1
    assert out["counters"]["crawl_submitted"] == 3
    jobs = _jobs(h)
    assert len(jobs) == 3
    assert {str(job["mall_key"]) for job in jobs} == {"mall-a", "mall-b", "mall-c"}
    _assert_complete_partition(h, rows)


def test_one_large_mall_slices_at_100_and_submits_same_tick(tmp_path):
    h = Harness(tmp_path)
    rows = [_row(f"doc-{i}", "mall-big", "src-big", shop="Big") for i in range(250)]
    h.add_rows(rows)
    out = h.submit()
    assert out["counters"]["crawl_submitted"] == 3
    assert out["counters"]["crawl_submit_deferred_members"] == 0
    jobs = _jobs(h)
    sizes = sorted(
        sum(1 for crawl in _crawls(h) if int(crawl["remote_job_id"]) == int(job["id"]))
        for job in jobs
    )
    assert sizes == [50, 100, 100]
    _assert_complete_partition(h, rows)


def test_steady_low_flow_submits_every_tick_without_cross_tick_wait(tmp_path):
    h = Harness(tmp_path)
    all_rows: list[dict[str, Any]] = []
    per_tick_jobs: list[int] = []
    for tick in range(10):
        rows = [
            _row(f"d-{tick}-{mall}", f"mall-{mall}", f"src-{mall}", shop=f"Shop {mall}")
            for mall in range(3)
        ]
        h.add_rows(rows)
        all_rows.extend(rows)
        out = h.submit()
        assert out["result"] is True
        assert out["counters"]["crawl_submit_deferred_members"] == 0
        assert out["counters"]["crawl_submit_flush_reason_same_tick"] == 1
        assert out["counters"]["crawl_submit_historical_members"] == 0
        assert out["counters"]["crawl_submit_active_aggregation_wait_max_ms"] == 0
        assert out["counters"]["crawl_submit_oldest_pending_age_seconds"] == 0
        per_tick_jobs.append(out["counters"]["crawl_submitted"])
    assert per_tick_jobs == [3] * 10
    assert len(_jobs(h)) == 30
    _assert_complete_partition(h, all_rows)


def test_burst_and_near_cutoff_submit_in_same_tick(tmp_path):
    h = Harness(tmp_path)
    # Cutoff is 10 minutes away and caller keeps a legacy cutoff lead of 3600s:
    # a legacy policy would hold until the lead boundary; same-tick flushes now.
    cutoff = datetime(2026, 8, 11, 10, 10, tzinfo=UTC)
    cfg = _config(cutoff_at=cutoff)
    rows = [
        _row(f"burst-{i}", f"mall-{i % 8}", f"src-{i % 8}", shop=f"Shop {i % 8}")
        for i in range(240)
    ]
    h.add_rows(rows)
    out = h.submit(cfg)
    assert out["counters"]["crawl_submit_flush_reason_same_tick"] == 1
    assert out["counters"].get("crawl_submit_flush_reason_near_cutoff", 0) == 0
    assert out["counters"]["crawl_submitted"] == 8  # 30 per mall, all <100
    assert out["counters"]["crawl_submit_deferred_members"] == 0
    _assert_complete_partition(h, rows)


def test_eligible_to_submit_wait_is_recorded_within_same_tick(tmp_path):
    """Planning advances the wall clock; the wait is visible but still same tick."""
    h = Harness(tmp_path)
    h.state.plan_clock = h.clock
    h.state.plan_advance_seconds = 5.0
    h.add_rows([_row(f"doc-{i}", f"mall-{i % 4}", f"src-{i % 4}") for i in range(40)])
    out = h.submit()
    counters = out["counters"]
    assert counters["crawl_submit_flush_reason_same_tick"] == 1
    assert counters["crawl_submit_deferred_passes"] == 0
    assert counters["crawl_submit_wait_rows"] == 40
    # Eligible at pending_anchor; flush decision after planning consumed 5s
    # (plus the replay-plan call; either way it is bounded, not a tick sleep).
    assert 5000 <= counters["crawl_submit_wait_max_ms"] < 20000
    assert counters["crawl_submit_active_aggregation_wait_max_ms"] == 0


# ---------------------------------------------------------------------------
# Budget shortage: explicit counters, immediate recovery on the next pass
# ---------------------------------------------------------------------------
def test_budget_shortage_is_explicit_and_next_tick_flushes_immediately(tmp_path):
    h = Harness(tmp_path)
    rows = [_row(f"doc-{i}", "mall-a", "src-a") for i in range(3)]
    h.add_rows(rows)

    # A previous pass materialized durable pending work and was interrupted
    # before dispatch (e.g. budget died inside materialization).
    for row in rows:
        h.store.ensure_crawl_work(
            h.token,
            row["__crawl_mall_key"],
            row["skuId"],
            row["extLink"],
            row["__crawl_backend_version"],
            _fingerprint(row),
            source_id=row["vCommodityId"],
            pending_since=(h.state.now - timedelta(seconds=120)).isoformat(timespec="seconds"),
            source_row=row,
        )
    assert len(_crawls(h)) == 3
    assert len(_jobs(h)) == 0

    exhausted = TickBudget(1000.0, 100.0, 100.0, h.clock)  # remaining == reserve
    short = h.submit(budget=exhausted, advance_after=0)
    assert short["result"] is False
    counters = short["counters"]
    assert counters["crawl_submit_deferred_budget_passes"] == 1
    assert counters["crawl_submit_defer_reason_budget_insufficient"] == 1
    assert counters["crawl_submit_budget_stop_before_planning"] == 1
    assert counters["crawl_submit_deferred_budget_members"] == 3
    assert counters["crawl_submit_deferred_budget_intents"] == 0
    assert counters["crawl_submit_oldest_pending_age_seconds"] >= 120
    assert len(_jobs(h)) == 0
    assert all(c["remote_job_id"] is None for c in _crawls(h))

    # Next tick with sufficient budget: historical pending flushes in the same
    # tick, with explicit historical reason and zero active aggregation hold.
    h.state.advance(60)
    recovered = h.submit()
    rc = recovered["counters"]
    assert recovered["result"] is True
    assert rc["crawl_submit_flush_reason_historical_pending"] == 1
    assert rc["crawl_submit_historical_members"] == 3
    assert rc["crawl_submit_deferred_members"] == 0
    assert rc["crawl_submit_active_aggregation_wait_max_ms"] == 0
    assert rc["crawl_submit_wait_rows"] == 3
    assert rc["crawl_submit_wait_max_ms"] >= 180_000
    assert rc["crawl_submit_oldest_pending_age_seconds"] == 0
    assert len(_jobs(h)) == 1
    _assert_complete_partition(h, rows)


def test_budget_shortage_during_materialize_counts_leftover_pending(tmp_path):
    h = Harness(tmp_path)
    rows = [_row("a-1", "mall-a", "src-a"), _row("b-1", "mall-b", "src-b")]
    h.add_rows(rows)
    # Every ensure_crawl_work consumes 200s of the monotonic budget; with a
    # usable window of 180s the first plan materializes and then the pass must
    # stop explicitly before the second plan.
    original = h.store.ensure_crawl_work

    def timed_ensure(*args, **kwargs):
        h.clock.advance(200.0)
        return original(*args, **kwargs)

    h.store.ensure_crawl_work = timed_ensure  # type: ignore[method-assign]
    budget = TickBudget(h.clock.value, 300.0, 120.0, h.clock)
    out = h.submit(budget=budget, advance_after=0)
    assert out["result"] is False
    counters = out["counters"]
    assert counters["crawl_submit_budget_stop_during_materialize"] == 1
    assert counters["crawl_submit_defer_reason_budget_insufficient"] == 1
    assert counters["crawl_submit_deferred_budget_members"] == 1
    assert len(_jobs(h)) == 0
    pending = _crawls(h)
    assert len(pending) == 1 and pending[0]["state"] == "PENDING"
    assert pending[0]["remote_job_id"] is None

    # Same durable file after a process restart: next pass flushes it.
    h.state.advance(60)
    h.restart()
    recovered = h.submit()
    assert recovered["counters"]["crawl_submit_flush_reason_historical_pending"] == 1
    assert recovered["counters"]["crawl_submit_historical_members"] == 1
    assert recovered["counters"]["crawl_submit_active_aggregation_wait_max_ms"] == 0
    # The leftover mall-a row and the freshly materialized mall-b row are
    # aggregated into one job per mall in the same tick (never merged).
    assert len(_jobs(h)) == 2
    _assert_complete_partition(h, rows)


# ---------------------------------------------------------------------------
# Interruption / restart / orphan recovery
# ---------------------------------------------------------------------------
def test_interrupted_materialization_recovers_after_restart_same_tick(tmp_path):
    h = Harness(tmp_path)
    rows = [_row(f"doc-{i}", f"mall-{i % 3}", f"src-{i % 3}") for i in range(6)]
    h.add_rows(rows)
    for row in rows:
        h.store.ensure_crawl_work(
            h.token,
            row["__crawl_mall_key"],
            row["skuId"],
            row["extLink"],
            row["__crawl_backend_version"],
            _fingerprint(row),
            source_id=row["vCommodityId"],
            pending_since=(h.state.now - timedelta(seconds=900)).isoformat(timespec="seconds"),
            source_row=row,
        )
    h.restart()
    out = h.submit()
    counters = out["counters"]
    assert counters["crawl_submit_flush_reason_historical_pending"] == 1
    assert counters["crawl_submit_historical_members"] == 6
    assert counters["crawl_submit_active_aggregation_wait_max_ms"] == 0
    assert counters["crawl_submitted"] == 3
    _assert_complete_partition(h, rows)

    # Re-running after restart must not create duplicate tasks.
    again = h.submit()
    assert again["counters"]["crawl_submitted"] == 0
    assert again["counters"]["crawl_submit_flush_events"] == 0
    assert len(_jobs(h)) == 3
    _assert_complete_partition(h, rows)


def test_orphan_pending_rows_flush_when_source_row_disappears_and_link_changes(tmp_path):
    h = Harness(tmp_path)
    old_rows = [
        _row("gone-1", "mall-a", "src-a", shop="A"),
        _row("changed-2", "mall-b", "src-b", shop="B"),
    ]
    h.add_rows(old_rows)
    for row in old_rows:
        h.store.ensure_crawl_work(
            h.token,
            row["__crawl_mall_key"],
            row["skuId"],
            row["extLink"],
            row["__crawl_backend_version"],
            _fingerprint(row),
            source_id=row["vCommodityId"],
            pending_since=(h.state.now - timedelta(seconds=300)).isoformat(timespec="seconds"),
            source_row=row,
        )
    old_crawls = {int(c["id"]): c for c in _crawls(h)}
    old_ids = set(old_crawls)

    # Next snapshot: gone-1 disappeared; changed-2 has a new URL (new durable
    # crawl identity) and a new row arrived in a third mall.
    changed = _row(
        "changed-2",
        "mall-b",
        "src-b",
        shop="B",
        url="https://shop.example/mall-b/changed-2-new-link",
    )
    new_row = _row("new-3", "mall-c", "src-c", shop="C")
    h.add_rows([changed, new_row], replace=True)
    out = h.submit()
    counters = out["counters"]
    assert out["result"] is True
    assert counters["crawl_submit_orphan_pending"] == 2
    assert counters["crawl_submit_flush_reason_historical_pending"] == 1
    assert counters["crawl_submit_active_aggregation_wait_max_ms"] == 0
    assert counters["crawl_submit_deferred_members"] == 0

    crawls = _crawls(h)
    for old_id in old_ids:
        current = next(c for c in crawls if int(c["id"]) == old_id)
        assert current["remote_job_id"] is not None
        assert current["state"] == "SUBMITTED"
    # The old stale-link pending row is preserved, and the new-link row is a
    # separate durable identity; both are submitted exactly once, no mall merge.
    identities = [
        (
            str(c["mall_key"]),
            str(c["source_id"]),
            str(c["sku_id"]),
            str(c["exact_url"]).strip(),
        )
        for c in crawls
    ]
    assert len(identities) == len(set(identities)) == 4
    assert all(c["remote_job_id"] is not None for c in crawls)
    jobs = _jobs(h)
    assert {str(job["mall_key"]) for job in jobs} == {"mall-a", "mall-b", "mall-c"}
    for crawl in crawls:
        job = next(j for j in jobs if int(j["id"]) == int(crawl["remote_job_id"]))
        assert str(job["mall_key"]) == str(crawl["mall_key"])

    # Every current row identity is also covered.
    current_identities = {
        (
            str(row["__crawl_mall_key"]),
            str(row["vCommodityId"]),
            str(row["skuId"]),
            str(row["extLink"]).strip(),
        )
        for row in (changed, new_row)
    }
    assert current_identities <= set(identities)


def test_historical_pending_without_source_row_json_is_recovered_not_lost(tmp_path):
    """Pre-migration durable row: only columns exist, no source_row_json."""
    h = Harness(tmp_path)
    row = _row("legacy-1", "mall-a", "src-a", shop="A")
    h.store.ensure_crawl_work(
        h.token,
        row["__crawl_mall_key"],
        row["skuId"],
        row["extLink"],
        row["__crawl_backend_version"],
        "fp-legacy-1",
        source_id=row["vCommodityId"],
        pending_since=(h.state.now - timedelta(hours=2)).isoformat(timespec="seconds"),
        source_row=None,
    )
    seeded = _crawls(h)[0]
    assert seeded["source_row_json"] is None

    # Source row is no longer in the current snapshot at all: only the durable
    # columns can recover it.
    h.add_rows([])
    out = h.submit()
    counters = out["counters"]
    assert out["result"] is True
    assert counters["crawl_submit_orphan_pending"] == 1
    assert counters["crawl_submit_orphan_source_row_missing"] == 1
    assert counters["crawl_submit_orphan_source_row_synthesized"] == 1
    assert counters["crawl_submit_flush_reason_historical_pending"] == 1
    assert counters["crawl_submit_active_aggregation_wait_max_ms"] == 0
    assert len(_jobs(h)) == 1
    crawls = _crawls(h)
    assert len(crawls) == 1 and crawls[0]["state"] == "SUBMITTED"
    assert int(crawls[0]["remote_job_id"]) == int(_jobs(h)[0]["id"])


def test_historical_pending_without_anchor_or_source_json_flushes_immediately(tmp_path):
    """Old rows with NULL pending_since are not stranded and not deferred."""
    h = Harness(tmp_path)
    row = _row("ancient-1", "mall-a", "src-a", shop="A")
    h.store.ensure_crawl_work(
        h.token,
        row["__crawl_mall_key"],
        row["skuId"],
        row["extLink"],
        row["__crawl_backend_version"],
        "fp-ancient-1",
        source_id=row["vCommodityId"],
        pending_since=None,
        source_row=None,
    )
    # ensure_crawl_work substitutes the store clock for an absent anchor;
    # force the pre-migration NULL state directly in this disposable lab DB.
    con = sqlite3.connect(h.db_path)
    try:
        con.execute("UPDATE crawl_work SET pending_since=NULL")
        con.commit()
    finally:
        con.close()
    h.add_rows([])
    out = h.submit()
    counters = out["counters"]
    assert out["result"] is True
    assert counters["crawl_submit_flush_reason_age_unknown"] == 1
    assert counters["crawl_submit_deferred_members"] == 0
    assert counters["crawl_submit_orphan_source_row_synthesized"] == 1
    assert counters["crawl_submit_active_aggregation_wait_max_ms"] == 0
    assert len(_jobs(h)) == 1


def test_source_row_missing_with_current_snapshot_uses_snapshot_row(tmp_path):
    h = Harness(tmp_path)
    row = _row("old-1", "mall-a", "src-a", shop="A")
    h.store.ensure_crawl_work(
        h.token,
        row["__crawl_mall_key"],
        row["skuId"],
        row["extLink"],
        row["__crawl_backend_version"],
        _fingerprint(row),
        source_id=row["vCommodityId"],
        pending_since=(h.state.now - timedelta(minutes=5)).isoformat(timespec="seconds"),
        source_row=None,
    )
    h.add_rows([row])
    out = h.submit()
    counters = out["counters"]
    assert counters["crawl_submit_flush_reason_historical_pending"] == 1
    assert counters["crawl_submit_orphan_source_row_synthesized"] == 0
    assert len(_jobs(h)) == 1
    crawls = _crawls(h)
    assert len(crawls) == 1 and crawls[0]["state"] == "SUBMITTED"
    # ensure_crawl_work filled the durable source snapshot on this pass.
    assert crawls[0]["source_row_json"]
    _assert_complete_partition(h, [row])


# ---------------------------------------------------------------------------
# Outer tick budget short-circuit must not look like a real zero delay
# ---------------------------------------------------------------------------
def _tick_deps(
    state: State,
    clock: Clock,
    *,
    discover_advance: float = 0.0,
    discover_calls: list[float] | None = None,
    submit_calls: list[int] | None = None,
) -> TickDependencies:
    """Minimal fake tick dependencies for outer-tick budget tests."""

    def discover(timeout):
        if discover_calls is not None:
            discover_calls.append(timeout)
        clock.advance(discover_advance)
        rows = [_row("fresh-1", "mall-fresh", "src-fresh", shop="Fresh")]
        return DiscoveredState(
            observed_at=state.now,
            headers=["vCommodityId"],
            rows=rows,
            source_fingerprints=[f"src-{row['vCommodityId']}" for row in rows],
            customer_fingerprints=[f"cust-{row['vCommodityId']}" for row in rows],
            complete=True,
            evidence={"saas_count": len(rows), "customer_count": len(rows)},
        )

    def plan(items, timeout):
        raise AssertionError("plan_crawl must not run on a budget-short pass")

    def submit(job, crawls, timeout):
        if submit_calls is not None:
            submit_calls.append(int(job["id"]))
        return {"remote_identity": f"remote-{int(job['id'])}", "state": "SUBMITTED"}

    return TickDependencies(
        discover=discover,
        plan_crawl=plan,
        submit_crawl=submit,
        monotonic=clock,
        wall_clock=lambda: state.now,
    )


def _seed_tick_pending(store, row, *, now, old_seconds: int = 300) -> None:
    token = store.acquire_lease(DATE, "seed-pending", 60)
    try:
        store.ensure_crawl_work(
            token,
            row["__crawl_mall_key"],
            row["skuId"],
            row["extLink"],
            row["__crawl_backend_version"],
            _fingerprint(row),
            source_id=row["vCommodityId"],
            pending_since=(now - timedelta(seconds=old_seconds)).isoformat(timespec="seconds"),
            source_row=row,
        )
    finally:
        store.release_lease(token)


def _inspect_crawls(store):
    token = store.acquire_lease(DATE, "inspect-pending", 60)
    try:
        return store.list_crawl_work(token), store.list_remote_jobs(token)
    finally:
        store.release_lease(token)


def test_tick_outer_submit_skip_records_budget_stop_and_keeps_pending(tmp_path):
    """Reproduce the old silent path: budget is still OK after harvest, then
    discovery consumes it so ``pre_model_budget.can_start_heavy()`` is false at
    the submit line.  The outer tick used to skip ``_submit`` (and its budget
    accounting) entirely; it must now record an explicit budget stop."""
    db_path = tmp_path / "state.sqlite3"
    store = DailyAuditStore(db_path)
    store.ensure_run(DATE)
    state = State()
    clock = Clock()
    pending_row = _row("pending-1", "mall-p", "src-p", shop="P")
    _seed_tick_pending(store, pending_row, now=state.now, old_seconds=300)

    discover_calls: list[float] = []
    submit_calls: list[int] = []
    deps = _tick_deps(
        state,
        clock,
        discover_advance=250.0,
        discover_calls=discover_calls,
        submit_calls=submit_calls,
    )
    config = _config(runtime_budget_seconds=300, heavy_work_reserve_seconds=120)
    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "tick.lock"),
        config,
        deps,
        skip_opening_harvest=True,
    )

    assert "submit" in summary.phase_trace
    assert summary.outcome == "BUDGET_EXHAUSTED"
    counters = summary.counters
    assert counters["crawl_submit_defer_reason_budget_insufficient"] == 1
    assert counters["crawl_submit_deferred_budget_passes"] == 1
    assert counters["crawl_submit_budget_stop_before_planning"] == 1
    assert counters["crawl_submit_deferred_budget_members"] == 1
    assert counters["crawl_submit_oldest_pending_age_seconds"] >= 300
    # No policy hold occurred; the only delay is the explicit budget stop.
    assert counters["crawl_submit_deferred_members"] == 0
    assert counters.get("submit_pass_snapshot_id", 0) == 0
    assert discover_calls == [180.0]
    assert submit_calls == []

    crawls, jobs = _inspect_crawls(store)
    assert len(crawls) == 1
    assert crawls[0]["state"] == "PENDING"
    assert crawls[0]["remote_job_id"] is None
    assert jobs == []


def test_tick_zero_budget_records_budget_stop_when_submit_capable(tmp_path):
    """The runtime_budget_seconds==0 early exit also bypasses _submit."""
    store = DailyAuditStore(tmp_path / "zero.sqlite3")
    store.ensure_run(DATE)
    state = State()
    clock = Clock()
    pending_row = _row("pending-2", "mall-p", "src-p", shop="P")
    _seed_tick_pending(store, pending_row, now=state.now, old_seconds=400)

    discover_calls: list[float] = []
    deps = _tick_deps(
        state, clock, discover_calls=discover_calls, submit_calls=[]
    )
    config = _config(runtime_budget_seconds=0, heavy_work_reserve_seconds=120)
    summary = run_incremental_tick(
        store, ProcessLock(tmp_path / "zero.lock"), config, deps
    )

    assert summary.outcome == "BUDGET_EXHAUSTED"
    counters = summary.counters
    assert counters["crawl_submit_defer_reason_budget_insufficient"] == 1
    assert counters["crawl_submit_deferred_budget_passes"] == 1
    assert counters["crawl_submit_budget_stop_before_planning"] == 1
    assert counters["crawl_submit_deferred_budget_members"] == 1
    assert counters["crawl_submit_oldest_pending_age_seconds"] >= 400
    assert discover_calls == []

    crawls, jobs = _inspect_crawls(store)
    assert len(crawls) == 1
    assert crawls[0]["state"] == "PENDING" and crawls[0]["remote_job_id"] is None
    assert jobs == []


def test_tick_zero_budget_without_submit_capability_leaves_budget_counters_zero(tmp_path):
    """No submit capability: the early exit must not invent a crawl delay."""
    store = DailyAuditStore(tmp_path / "no-cap.sqlite3")
    store.ensure_run(DATE)
    state = State()
    clock = Clock()
    pending_row = _row("pending-3", "mall-p", "src-p", shop="P")
    _seed_tick_pending(store, pending_row, now=state.now, old_seconds=400)

    deps = _tick_deps(state, clock)
    deps.submit_crawl = None
    deps.plan_crawl = None
    config = _config(runtime_budget_seconds=0, heavy_work_reserve_seconds=120)
    summary = run_incremental_tick(
        store, ProcessLock(tmp_path / "no-cap.lock"), config, deps
    )

    assert summary.outcome == "BUDGET_EXHAUSTED"
    counters = summary.counters
    assert counters["crawl_submit_defer_reason_budget_insufficient"] == 0
    assert counters["crawl_submit_deferred_budget_passes"] == 0
    assert counters["crawl_submit_budget_stop_before_planning"] == 0
    assert counters["crawl_submit_deferred_budget_members"] == 0
    crawls, _jobs = _inspect_crawls(store)
    assert len(crawls) == 1 and crawls[0]["state"] == "PENDING"
