"""2026-11-05 事故回归:开场的 harvest 持久化冲突不得吞掉当天最后一次 discover。

事故链:
- 09:00/10:00 tick 因 CnncAuthError 未取得快照;
- 10:35 客户预爬把 crawl_work/remote_jobs 写进当天 run;
- 10:45 起每个 tick 都在 harvest 阶段抛 RemoteIntentConflict,
  而 run_incremental_tick 的顺序是 harvest → discover,异常直接终止整轮,
  于是 discover 再也没执行过,当天 snapshots=0,看板数量只能显示“—”。

契约:单个 job/crawl 的 durable 对账冲突只记录诊断计数,
不得阻止本轮的 discover/ingest 与后续阶段;受影响 job 仍保持 pending,
finalize 门禁不变,因此不存在“吞掉冲突后错误出表”的风险。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from app.services.daily_audit_store import (
    DailyAuditStore,
    ProcessLock,
    RemoteIntentConflict,
)
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    run_incremental_tick,
)

BUSINESS_DATE = "2026-08-11"


class _Clock:
    value = 0.0

    def monotonic(self) -> float:
        return self.value


def _row(v: str = "doc-1", sku: str = "sku-1") -> dict:
    return {
        "vCommodityId": v,
        "documentId": v,
        "skuId": sku,
        "extLink": " https://shop.example/item ",
        "fourCategoryId": "cat",
        "list_reference_price": "10",
        "queryStr": "title",
        "skuName": "title",
        "mall_key": "mall-a",
    }


def _config(clock: _Clock) -> TickConfig:
    return TickConfig(
        business_date=BUSINESS_DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=10,
        lease_ttl_seconds=90,
    )


def _healthy_detail(_row, _timeout):
    return {
        "customerPrice": "10",
        "customerPriceStatus": "FOUND",
        "customerPriceSource": "DETAIL_REFERENCE_INFOS",
        "customerPriceWarning": "",
        "customerPriceEvidence": "reference price 1 = 10",
    }


def _deps(clock: _Clock, rows, *, harvest) -> TickDependencies:
    def discover(_timeout):
        return DiscoveredState(
            observed_at=datetime(2026, 8, 11, 10, 1, tzinfo=UTC),
            headers=["vCommodityId"],
            rows=rows,
            source_fingerprints=[
                f"source-{row['vCommodityId']}-{row['skuId']}" for row in rows
            ],
            customer_fingerprints=[
                f"customer-{row['fourCategoryId']}-{row['list_reference_price']}"
                for row in rows
            ],
            evidence={"saas_count": len(rows), "customer_count": len(rows)},
            prewarm_rows=None,
        )

    return TickDependencies(
        discover=discover,
        detail=_healthy_detail,
        model=lambda _row, _timeout: {"match_result": "SAME"},
        harvest=harvest,
        monotonic=clock.monotonic,
        wall_clock=lambda: datetime(2026, 8, 11, 10, 2, tzinfo=UTC),
    )


def test_opening_harvest_conflict_still_ingests_snapshot(tmp_path):
    clock = _Clock()
    rows = [_row("doc-1"), _row("doc-2", "sku-2")]

    def conflicting_harvest(_jobs, _timeout):
        raise RemoteIntentConflict("successful crawl evidence is immutable")

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "run.lock"),
        _config(clock),
        _deps(clock, rows, harvest=conflicting_harvest),
    )

    # 冲突被记录,但本轮 discover 仍然落地了权威快照。
    assert summary.outcome != "FAILED"
    assert summary.counters["harvest_conflicts"] == 1
    snapshots = store.list_snapshots(BUSINESS_DATE)
    assert len(snapshots) == 1
    assert int(snapshots[0]["row_count"]) == 2


def _seed_success_crawl(store: DailyAuditStore, *, result: dict) -> tuple[int, int]:
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "seed", 60)
    try:
        job = store.prepare_remote_intent(
            token, "job-1", "task-1", "payload-1", mall_key="mall-a"
        )
        store.claim_remote_submission(token, job["id"])
        store.reconcile_remote_job(
            token, job["id"], remote_identity="remote-1", state="RUNNING"
        )
        crawl = store.ensure_crawl_work(
            token,
            "mall-a",
            "sku-1",
            "https://shop.example/item",
            "legacy-v1",
            "fingerprint-1",
            source_id="doc-1",
        )
        store.link_crawl_work_to_remote_job(token, crawl["id"], job["id"])
        store.complete_crawl_work(token, crawl["id"], result)
        return int(job["id"]), int(crawl["id"])
    finally:
        store.release_lease(token)


def test_reharvest_changed_success_evidence_is_ignored_not_fatal(tmp_path):
    # 2026-11-05 的真凶:批量 SQL 的价格/评论数在两次收割间变化,
    # 已 SUCCESS 的行再次 complete 时触发 “successful crawl evidence is immutable”。
    # 首个成功证据必须保留,后到差异只计入 late_remote_ignored,不得打断 sweep。
    clock = _Clock()
    result_a = {
        "page_price_source": "batch_sql:mall-a",
        "page_price_value": "10.00",
        "page_sku_id": "sku-1",
    }
    result_b = {**result_a, "page_price_value": "11.00"}

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    job_id, crawl_id = _seed_success_crawl(store, result=result_a)

    def refreshed_harvest(_jobs, _timeout):
        return {
            job_id: {
                "state": "RUNNING",
                "remote_identity": "remote-1",
                "crawl_results": {crawl_id: result_b},
            }
        }

    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "run.lock"),
        _config(clock),
        _deps(clock, [_row()], harvest=refreshed_harvest),
    )

    assert summary.outcome != "FAILED"
    assert summary.counters["late_remote_ignored"] == 1
    assert summary.counters.get("harvest_conflicts", 0) == 0
    row = store.get_crawl_work(crawl_id)
    assert row["state"] == "SUCCESS"
    assert json.loads(row["result_json"]) == result_a
