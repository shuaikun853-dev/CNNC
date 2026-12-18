"""Regression contracts for the 2026-12-17 final-blocker recovery (P0).

Covers:
* stale remote state closes when every linked crawl SUCCESS has a valid exact
  price (job 88), while pending/terminal/invalid/missing crawls still block;
* final.pending / final.blocker_summary describe the frozen-snapshot finalizer
  scope only (customer-prewarm residue excluded) and de-duplicate the guangbo
  crawl-44 + remote-job-4 identity;
* force-closeout still refuses crawl_terminal;
* the historical 2026-12-17 isolated copy projects the exact remaining
  blockers (13 frozen crawl blockers, 13 snapshot-external failed links).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.dashboard_projection import project_remote_jobs
from app.services.incremental_audit_status import collect_runtime_status
from app.services.page_price_semantics import (
    remote_job_is_closed_by_linked_success,
    remote_job_is_closed_by_local_fallback,
)
from app.workflows.incremental_price_audit_finalize import (
    ForceFinalizeRejected,
    build_frozen_audit_artifact,
    materialize_forced_frozen_daily_run,
)


DATE = "2026-12-17"
EVIDENCE_ROOT = Path(r"E:\_zcode_tmp\cnnc-final-fix-20261218")
COPY_DB = EVIDENCE_ROOT / "prod-2026-12-17-copy.sqlite3"
COPY_RUNTIME = EVIDENCE_ROOT / "p0-runtime"


def _row(v: str, sku: str, url: str) -> dict:
    return {
        "vCommodityId": v,
        "documentId": v,
        "skuId": sku,
        "extLink": url,
        "queryStr": "客户标题",
        "sassVCommodityName": "客户标题",
        "skuName": "互联网标题",
        "vendorName": "商城",
        "shopName": "店铺",
        "price": "10",
        "fourCategoryId": "cat-1",
        "fourCategoryName": "分类",
        "list_reference_price": "10",
        "customer_lookup_status": "MATCHED",
        "__crawl_required": True,
    }


def _price(value: str = "12.30", source: str = "batch_sql:comix") -> dict:
    return {
        "page_price_value": value,
        "page_price_status": "OK",
        "page_price_source": source,
        "page_sku_id": "sku",
    }


def _seed_frozen(tmp_path: Path, rows: list[dict], *, crawl_rows: bool = True):
    runtime_root = tmp_path / "runtime"
    store = DailyAuditStore(runtime_root / DATE / "state.sqlite3")
    store.ensure_run(DATE, cutoff_at=f"{DATE}T10:00:00+00:00")
    token = store.acquire_lease(DATE, "seed", 60)
    snapshot = store.ingest_snapshot(
        token,
        rows,
        f"{DATE}T10:01:00+00:00",
        headers=[name for name in rows[0] if not name.startswith("__")],
        evidence={"observed_count": len(rows), "saas_count": len(rows)},
    )["snapshot"]
    store.freeze_snapshot(token, snapshot["id"])
    items = list({item["id"]: item for item in store.ordered_snapshot_items(snapshot["id"])}.values())
    for item in items:
        detail = store.ensure_stage_work(token, item["id"], "DETAIL", f"detail-{item['id']}")
        store.claim_stage_work(token, detail["id"], max_attempts=3, max_elapsed_seconds=300)
        store.complete_stage_work(token, detail["id"], {
            "customerPrice": "10",
            "customerPriceStatus": "FOUND",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
            "customerPriceWarning": "",
            "customerPriceEvidence": "customer=10",
        })
        model = store.ensure_stage_work(token, item["id"], "MODEL", f"model-{item['id']}")
        store.claim_stage_work(token, model["id"], max_attempts=1, max_elapsed_seconds=300)
        store.complete_stage_work(token, model["id"], {
            "match_result": "SAME", "confidence": 0.95, "model_match": "exact", "reason": "一致",
        })
    crawls: dict[str, dict] = {}
    if crawl_rows:
        for row in rows:
            url = row["extLink"]
            mall = (
                "zkh" if "zkh.com" in url
                else "guangbo" if "guangbo.net" in url
                else "comix" if "comix" in url
                else "nbdeli" if "nbdeli" in url
                else "jd" if "jd.com" in url
                else "mall"
            )
            crawls[row["vCommodityId"]] = store.ensure_crawl_work(
                token, mall, row["skuId"], url, "legacy-v1",
                f"crawl-fp-{row['vCommodityId']}", source_id=row["vCommodityId"],
            )
    store.release_lease(token)
    return runtime_root, store, snapshot, crawls


def _new_job(store: DailyAuditStore, *, key: str, state: str = "MANUAL_REQUIRED", error: str | None = None):
    token = store.acquire_lease(DATE, f"job-{key}", 60)
    try:
        job = store.prepare_remote_intent(
            token, key, f"task-{key}", f"payload-{key}",
            mall_key=key.split(":")[0], payload_json={"requests": [{"sku_id": key}]},
        )
        job_id = int(job["id"])
        store.claim_remote_submission(token, job_id)
        store.reconcile_remote_job(
            token, job_id, remote_identity=f"{key}|task-{job_id}|number-{job_id}",
            state="SUBMITTED",
        )
        if state == "COMPLETED":
            store.reconcile_remote_job(
                token, job_id, remote_identity=f"{key}|task-{job_id}|number-{job_id}",
                state="COMPLETED",
            )
        elif state == "MANUAL_REQUIRED":
            store.mark_remote_manual(token, job_id, error or "row is not highest priority")
        elif state == "RUNNING":
            store.reconcile_remote_job(
                token, job_id, remote_identity=f"{key}|task-{job_id}|number-{job_id}",
                state="RUNNING",
            )
        elif state == "COMPLETED_NO_IDENTITY":
            import sqlite3
            with sqlite3.connect(store.path) as connection:
                connection.execute(
                    "UPDATE remote_jobs SET state='COMPLETED', remote_identity=NULL WHERE id=?",
                    (job_id,),
                )
        return job_id
    finally:
        store.release_lease(token)


def _link_and_complete(store: DailyAuditStore, *, job_id: int, crawl_ids: list[int], price: dict | None = None):
    token = store.acquire_lease(DATE, f"link-{job_id}", 60)
    try:
        store.link_crawl_work_batch_to_remote_job(token, crawl_ids, job_id)
        for crawl_id in crawl_ids:
            store.complete_crawl_work(token, crawl_id, dict(price or _price()))
    finally:
        store.release_lease(token)


def _status(runtime_root: Path) -> dict:
    return collect_runtime_status(business_date=DATE, runtime_root=runtime_root)


# ---- 1. generalized all-linked-success closure (job 88) ---------------------


def test_all_linked_crawl_success_closes_stale_manual_job(tmp_path):
    rows = [
        _row("v-1", "sku-1", "https://comix.example/1.html"),
        _row("v-2", "sku-2", "https://comix.example/2.html"),
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path, rows)
    job_id = _new_job(store, key="comix:job88", state="MANUAL_REQUIRED", error="row is not highest priority")
    _link_and_complete(
        store, job_id=job_id,
        crawl_ids=[int(crawls["v-1"]["id"]), int(crawls["v-2"]["id"])],
    )
    token = store.acquire_lease(DATE, "assert-close", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
        # The remote row keeps its historical MANUAL_REQUIRED value ...
        assert store.get_remote_job(job_id)["state"] == "MANUAL_REQUIRED"
    finally:
        store.release_lease(token)

    # ... but complete valid exact-price evidence closes it for finalize/status.
    assert built.readiness.ready is True
    assert built.readiness.remote_manual == 0
    assert built.artifact is not None
    status = _status(runtime_root)
    assert status["final"]["pending"] == 0
    assert status["final"]["readiness"]["remote_manual"] == 0
    assert status["final"]["readiness"]["crawl_terminal"] == 0
    assert status["final"]["direct_reasons"] == []
    assert status["remote"]["manual"] == 0  # no stale manual job counted anywhere


def test_legacy_closure_name_is_generalized_and_empty_or_incomplete_never_closes():
    valid = {"state": "SUCCESS", "result_json": json.dumps(_price())}
    local = {"state": "SUCCESS", "result_json": json.dumps(_price(source="本地兜底:comix"))}
    pending = {"state": "PENDING", "result_json": None}
    terminal = {"state": "TERMINAL_FAILED", "result_json": None}
    invalid = {"state": "SUCCESS", "result_json": json.dumps({"page_price_status": "OK", "page_price_value": "0"})}
    missing = {"state": "SUCCESS", "result_json": json.dumps({"page_price_status": "OK", "page_price_value": None})}

    assert remote_job_is_closed_by_local_fallback([valid]) is True  # remote batch_sql source
    assert remote_job_is_closed_by_local_fallback([valid, local]) is True
    assert remote_job_is_closed_by_linked_success([valid]) is True
    for bad in (pending, terminal, invalid, missing):
        assert remote_job_is_closed_by_linked_success([valid, bad]) is False
        assert remote_job_is_closed_by_local_fallback([valid, bad]) is False
    assert remote_job_is_closed_by_linked_success([]) is False
    assert remote_job_is_closed_by_linked_success([valid], remote_state="RUNNING") is False
    assert remote_job_is_closed_by_linked_success([valid], remote_state="MANUAL_REQUIRED") is True


@pytest.mark.parametrize("bad_case", ["pending", "terminal", "invalid_price", "missing_price"])
def test_any_non_success_or_invalid_linked_crawl_keeps_blocking(tmp_path, bad_case):
    rows = [
        _row("v-1", "sku-1", "https://comix.example/1.html"),
        _row("v-2", "sku-2", "https://comix.example/2.html"),
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path, rows)
    job_id = _new_job(store, key="comix:partial")
    token = store.acquire_lease(DATE, "partial", 60)
    try:
        store.link_crawl_work_batch_to_remote_job(
            token, [int(crawls["v-1"]["id"]), int(crawls["v-2"]["id"])], job_id
        )
        store.complete_crawl_work(token, int(crawls["v-1"]["id"]), _price())
        second = int(crawls["v-2"]["id"])
        if bad_case == "pending":
            pass  # stays PENDING
        elif bad_case == "terminal":
            store.fail_crawl_work(token, second, "crawler task failed", retryable=False)
        elif bad_case == "invalid_price":
            store.complete_crawl_work(
                token, second,
                {"page_price_value": "0", "page_price_status": "OK", "page_price_source": "batch_sql:comix"},
            )
        elif bad_case == "missing_price":
            store.complete_crawl_work(
                token, second,
                {"page_price_value": None, "page_price_status": "OK", "page_price_source": "batch_sql:comix"},
            )
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)

    assert built.readiness.ready is False
    assert built.artifact is None
    status = _status(runtime_root)
    assert status["final"]["pending"] == 1  # one blocked frozen row, not crawl+remote twice
    assert status["final"]["readiness"]["remote_manual"] == 1
    assert status["final"]["overlap"]["remote_blocking_jobs_overlapping_row_blockers"] == 1
    if bad_case == "pending":
        assert status["final"]["readiness"]["crawl_pending"] == 1
    elif bad_case == "terminal":
        assert status["final"]["readiness"]["crawl_terminal"] == 1
    else:
        assert status["final"]["readiness"]["crawl_invalid_price"] == 1


# ---- 2. frozen-scope counts: prewarm residue excluded, overlap deduped ------


def _seed_full_production_shape(tmp_path: Path):
    """13 frozen crawl blockers + 9 prewarm manual jobs in the 12-17 shape."""
    rows = []
    # 12 zkh terminal rows (the 12 already_failed remote rows).
    for index in range(12):
        rows.append(_row(f"zkh-doc-{index}", f"ZKH-{index}", f"https://www.zkh.com/item/ZKH-{index}.html"))
    # 1 guangbo row (crawl 44) that overlaps remote job 4.
    rows.append(_row("744995463542366208", "goods_3855629", "https://btob.guangbo.net/goods_3855629.htm"))
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path, rows)

    # 3 COMPLETED zkh remote jobs owning the 12 TERMINAL_FAILED crawls.
    zkh_job_ids = []
    for group in range(3):
        job_id = _new_job(store, key=f"zkh:job-{group}", state="COMPLETED")
        zkh_job_ids.append(job_id)
        token = store.acquire_lease(DATE, f"zkh-terminal-{group}", 60)
        try:
            ids = [int(crawls[f"zkh-doc-{index}"]["id"]) for index in range(group * 4, group * 4 + 4)]
            store.link_crawl_work_batch_to_remote_job(token, ids, job_id)
            for crawl_id in ids:
                store.fail_crawl_work(token, crawl_id, "crawler task failed before an exact SQL result was found", retryable=False)
        finally:
            store.release_lease(token)

    # guangbo job 4: 2 SUCCESS siblings + 1 MANUAL_REQUIRED crawl (crawl 44).
    guangbo_job = _new_job(store, key="guangbo:job4", state="SUBMITTED")
    token = store.acquire_lease(DATE, "guangbo-rows", 60)
    try:
        crawl44 = int(crawls["744995463542366208"]["id"])
        store.link_crawl_work_to_remote_job(token, crawl44, guangbo_job)
        store.fail_crawl_work(token, crawl44, "local fallback: UNKNOWN: 缺商品编号", retryable=False)
        import sqlite3
        with sqlite3.connect(store.path) as connection:
            connection.execute("UPDATE crawl_work SET state='MANUAL_REQUIRED' WHERE id=?", (crawl44,))
        sibling_ids = []
        for index in range(2):
            sibling = store.ensure_crawl_work(
                token, "guangbo", f"goods_sibling_{index}",
                f"https://btob.guangbo.net/goods_sibling_{index}.htm", "legacy-v1",
                f"guangbo-sibling-{index}", source_id="744995463542366208",
            )
            sibling_ids.append(int(sibling["id"]))
        store.link_crawl_work_batch_to_remote_job(token, sibling_ids, guangbo_job)
        for sibling_id in sibling_ids:
            store.complete_crawl_work(token, sibling_id, _price("1471.88", "batch_sql:guangbo"))
        store.mark_remote_manual(token, guangbo_job, "")
    finally:
        store.release_lease(token)

    # 7 customer-prewarm MANUAL jobs out of frozen scope:
    # 4 with PRIORITY_PENDING crawls, 3 with all-success crawls (stale, close).
    for index in range(4):
        job_id = _new_job(store, key=f"jd:prewarm-{index}")
        token = store.acquire_lease(DATE, f"prewarm-pending-{index}", 60)
        try:
            crawl = store.ensure_crawl_work(
                token, "jd", f"zhpq-pending-{index}", f"https://item.jd.com/prewarm-{index}.html",
                "legacy-v1", f"prewarm-pending-{index}", source_id=f"prewarm:{index}",
            )
            store.link_crawl_work_to_remote_job(token, int(crawl["id"]), job_id)
            store.advance_crawl_work_for_job(token, job_id, "PRIORITY_PENDING")
        finally:
            store.release_lease(token)
    for index in range(3):
        job_id = _new_job(store, key=f"nbdeli:prewarm-{index}")
        token = store.acquire_lease(DATE, f"prewarm-success-{index}", 60)
        try:
            crawl = store.ensure_crawl_work(
                token, "nbdeli", f"zhpq-success-{index}", f"https://b2b.nbdeli.com/prewarm-{index}",
                "legacy-v1", f"prewarm-success-{index}", source_id=f"prewarm:success:{index}",
            )
            store.link_crawl_work_to_remote_job(token, int(crawl["id"]), job_id)
            store.complete_crawl_work(token, int(crawl["id"]), _price("99.00", "batch_sql:nbdeli"))
        finally:
            store.release_lease(token)
    return runtime_root, store


def test_prewarm_only_manual_jobs_do_not_inflate_final_pending(tmp_path):
    rows = [_row("v-1", "sku-1", "https://comix.example/1.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path, rows)
    job_id = _new_job(store, key="comix:ready", state="COMPLETED")
    token = store.acquire_lease(DATE, "ready", 60)
    try:
        store.link_crawl_work_to_remote_job(token, int(crawls["v-1"]["id"]), job_id)
        store.complete_crawl_work(token, int(crawls["v-1"]["id"]), _price())
    finally:
        store.release_lease(token)

    # 3 prewarm-only manual jobs: 2 with PRIORITY_PENDING crawls, 1 all-success.
    for index in range(2):
        prewarm_job = _new_job(store, key=f"jd:prewarm-only-{index}")
        token = store.acquire_lease(DATE, f"pw-{index}", 60)
        try:
            crawl = store.ensure_crawl_work(
                token, "jd", f"zhpq-{index}", f"https://item.jd.com/pw-{index}.html",
                "legacy-v1", f"pw-{index}", source_id=f"prewarm:{index}",
            )
            store.link_crawl_work_to_remote_job(token, int(crawl["id"]), prewarm_job)
            store.advance_crawl_work_for_job(token, prewarm_job, "PRIORITY_PENDING")
        finally:
            store.release_lease(token)
    stale_job = _new_job(store, key="nbdeli:prewarm-stale")
    token = store.acquire_lease(DATE, "pw-stale", 60)
    try:
        crawl = store.ensure_crawl_work(
            token, "nbdeli", "zhpq-stale", "https://b2b.nbdeli.com/pw-stale",
            "legacy-v1", "pw-stale", source_id="prewarm:stale",
        )
        store.link_crawl_work_to_remote_job(token, int(crawl["id"]), stale_job)
        store.complete_crawl_work(token, int(crawl["id"]), _price("77.00", "batch_sql:nbdeli"))
    finally:
        store.release_lease(token)

    token = store.acquire_lease(DATE, "ready-final", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)
    assert built.readiness.ready is True
    assert built.artifact is not None

    status = _status(runtime_root)
    assert status["final"]["pending"] == 0
    assert status["final"]["scope"]["basis"] == "frozen_snapshot"
    assert status["final"]["direct_reasons"] == []
    assert status["final"]["blocker_summary"]["crawl_manual"] == 0
    assert status["final"]["blocker_summary"]["remote_manual"] == 0
    # Operational run-level view stays truthful: 2 stale PRIORITY_PENDING jobs
    # remain manual at run level; the all-success one closed (3 -> 2).
    assert status["remote"]["manual"] == 2
    assert status["final"]["run_level_pending"] == 2


def test_real_historical_shape_counts_13_unique_blockers_and_force_rejects(tmp_path):
    runtime_root, store = _seed_full_production_shape(tmp_path)

    token = store.acquire_lease(DATE, "proof", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)
    assert built.readiness.ready is False
    assert built.artifact is None
    assert built.readiness.crawl_terminal == 13
    assert built.readiness.remote_manual == 1  # job 4 only; job 88-style stale closed
    assert built.readiness.missing_page_price_rows == 13

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 13
    assert final["computed_pending"] == 13
    assert final["run_level_pending"] == 18  # 13 crawl + 5 run-level manual remote
    assert final["scope"] == {
        "basis": "frozen_snapshot",
        "snapshot_id": final["scope"]["snapshot_id"],
        "deduplicated": True,
        "run_level_basis": "run_level",
    }
    assert final["blocker_summary"]["crawl_manual"] == 13
    assert final["blocker_summary"]["remote_manual"] == 0  # job 4 overlaps crawl 44
    technical_keys = (
        "detail_pending", "detail_terminal", "model_pending", "model_terminal",
        "crawl_pending", "crawl_unplanned", "crawl_planning_pending",
        "crawl_unknown", "crawl_manual", "crawl_invalid_price", "remote_intent",
        "remote_pending", "remote_unknown", "remote_manual", "remote_invalid",
        "customer_price_success_blockers",
    )
    assert sum(final["blocker_summary"][key] for key in technical_keys) == final["pending"]
    assert final["readiness"]["crawl_terminal"] == 13
    assert final["readiness"]["remote_manual"] == 1
    assert final["overlap"]["remote_blocking_jobs_overlapping_row_blockers"] == 1
    assert final["readiness"]["ready"] is False
    assert status["remote"]["manual"] == 5  # job 4 + 4 PRIORITY_PENDING prewarm jobs
    reasons = {reason["code"]: reason for reason in final["direct_reasons"]}
    assert reasons["CRAWL_TERMINAL"]["count"] == 13
    assert reasons["CRAWL_TERMINAL"]["details"]["by_mall"] == {"guangbo": 1, "zkh": 12}
    assert reasons["CRAWL_TERMINAL"]["details"]["by_state"] == {
        "MANUAL_REQUIRED": 1, "TERMINAL_FAILED": 12,
    }
    assert "force-closeout" in reasons["CRAWL_TERMINAL"]["message"]
    assert reasons["MISSING_PAGE_PRICE_ROWS"]["count"] == 13

    output = tmp_path / "formal.xlsx"
    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output,
            max_incomplete=30,
        )
    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.crawl_terminal == 13
    assert "crawl_terminal" in str(excinfo.value)
    assert not output.exists()


def test_running_or_unproven_result_cannot_be_closed_by_successful_crawl(tmp_path):
    for state, bucket in (("RUNNING", "remote_pending"), ("COMPLETED_NO_IDENTITY", "remote_invalid")):
        rows = [_row(f"v-{state}", f"sku-{state}", f"https://comix.example/{state}.html")]
        runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / state, rows)
        job_id = _new_job(store, key=f"comix:{state}", state=state)
        _link_and_complete(store, job_id=job_id, crawl_ids=[int(crawls[f"v-{state}"]["id"])])
        token = store.acquire_lease(DATE, f"guard-{state}", 60)
        try:
            built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
        finally:
            store.release_lease(token)
        assert built.readiness.ready is False
        assert getattr(built.readiness, bucket) == 1
        status = _status(runtime_root)
        assert status["final"]["readiness"][bucket] == 1
        assert status["final"]["pending"] == 1


# ---- 2b. dashboard projection labels: no local-fallback claim without evidence --


def _projected_job(tmp_path: Path, *, state: str, sources: tuple[str, ...], error: str = "") -> dict:
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "projection", 60)
    try:
        job = store.prepare_remote_intent(
            token, "comix:projection", "task-projection", "payload-projection",
            mall_key="comix", payload_json={"requests": [{"sku_id": "x"}]},
        )
        job_id = int(job["id"])
        identity = f"comix|task-{job_id}|number-{job_id}"
        store.claim_remote_submission(token, job_id)
        store.reconcile_remote_job(token, job_id, remote_identity=identity, state="SUBMITTED")
        if state == "RUNNING":
            store.reconcile_remote_job(token, job_id, remote_identity=identity, state="RUNNING")
        elif state == "MANUAL_REQUIRED":
            store.mark_remote_manual(token, job_id, error or "row is not highest priority")
        crawl_ids = []
        for index in range(len(sources)):
            crawl = store.ensure_crawl_work(
                token, "comix", f"sku-{index}", f"https://comix.example/{index}.html",
                "legacy-v1", f"proj-{index}", source_id=f"doc-{index}",
            )
            crawl_ids.append(int(crawl["id"]))
        store.link_crawl_work_batch_to_remote_job(token, crawl_ids, job_id)
        for crawl_id, source in zip(crawl_ids, sources):
            store.complete_crawl_work(
                token, crawl_id,
                {"page_price_value": "12.30", "page_price_status": "OK", "page_price_source": source},
            )
    finally:
        store.release_lease(token)
    return project_remote_jobs(store.path, DATE)[0]


def test_dashboard_projection_all_success_remote_evidence_is_not_local_fallback(tmp_path):
    """Job-88 shape: 16/16 batch_sql prices close the stale job without any
    local-fallback evidence; the projection must not label/decorate it as
    '本地兜底已完成' and must not publish a local_resolution block."""
    job = _projected_job(
        tmp_path, state="MANUAL_REQUIRED",
        sources=("batch_sql:comix", "batch_sql:comix"),
    )
    assert job["state"] == "MANUAL_REQUIRED"  # historical remote row untouched
    assert job["state_cn"] == "采集结果已齐全"
    assert "本地兜底" not in job["state_cn"]
    assert job["pill"] == "ok"
    assert job["local_resolution"] is None
    assert job["closure_resolution"]["kind"] == "crawl_results_complete"
    assert job["closure_resolution"]["label"] == "采集结果已齐全"
    assert "未使用本地兜底" in job["closure_resolution"]["tooltip"]
    assert "本地兜底已完成" not in job["closure_resolution"]["tooltip"]


def test_dashboard_projection_local_fallback_case_keeps_truthful_label(tmp_path):
    job = _projected_job(
        tmp_path, state="MANUAL_REQUIRED",
        sources=("本地兜底:comix", "招商局"),
    )
    assert job["state_cn"] == "本地兜底已完成"
    assert job["pill"] == "ok"
    assert job["local_resolution"]["mall_keys"] == ["comix"]
    assert job["closure_resolution"]["kind"] == "local_fallback"
    assert job["closure_resolution"]["label"] == "本地兜底已完成"


def test_dashboard_projection_running_all_success_is_not_closed(tmp_path):
    job = _projected_job(tmp_path, state="RUNNING", sources=("batch_sql:comix",))
    assert job["state_cn"] == "执行中"
    assert job["pill"] == "run"
    assert job["local_resolution"] is None
    assert job["closure_resolution"] is None


# ---- 3. historical 2026-12-17 isolated-copy verification --------------------


@pytest.mark.skipif(
    not (COPY_DB.is_file() and COPY_RUNTIME.is_dir()),
    reason="isolated 2026-12-17 copy evidence is not present on this machine",
)
def test_historical_2026_12_17_isolated_copy_exact_remaining_blockers(tmp_path):
    status = _status(COPY_RUNTIME)
    final = status["final"]
    assert status["state"] == "FINALIZING"
    assert status["frozen_snapshot_id"] == 22
    assert final["pending"] == 13
    assert final["run_level_pending"] == 18
    assert final["blocker_summary"]["crawl_manual"] == 13
    assert final["blocker_summary"]["remote_manual"] == 0
    assert final["readiness"]["crawl_terminal"] == 13
    assert final["readiness"]["remote_manual"] == 1
    assert final["overlap"]["remote_blocking_jobs_overlapping_row_blockers"] == 1
    assert final["missing_page_price_rows"] == 26
    assert final["frozen_missing_page_price_rows"] == 13
    assert final["failed_customer_link_rows"] == 13
    assert final["appended_failed_customer_link_rows"] == 13
    assert final["page_price_required_rows"] == 1377
    assert final["force_closeout_limit"] == 30
    assert status["remote"]["manual"] == 5
    reasons = {reason["code"]: reason for reason in final["direct_reasons"]}
    assert reasons["CRAWL_TERMINAL"]["details"]["by_mall"] == {"guangbo": 1, "zkh": 12}
    assert reasons["APPENDED_FAILED_CUSTOMER_LINK_ROWS"]["count"] == 13

    # Readiness on a scratch copy of the same DB agrees with the status scope.
    scratch = tmp_path / DATE / "state.sqlite3"
    scratch.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(COPY_DB, scratch)
    store = DailyAuditStore(scratch)
    token = store.acquire_lease(DATE, "hist-readiness", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)
    assert built.readiness.ready is False
    assert built.readiness.crawl_terminal == 13
    assert built.readiness.remote_manual == 1
    assert built.readiness.missing_page_price_rows == 13
    assert built.artifact is None
