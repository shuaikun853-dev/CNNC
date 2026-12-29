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
import sqlite3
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


def _seed_frozen(
    tmp_path: Path,
    rows: list[dict],
    *,
    crawl_rows: bool = True,
    reuse_membership: bool = False,
):
    runtime_root = tmp_path / "runtime"
    store = DailyAuditStore(
        runtime_root / DATE / "state.sqlite3",
        reuse_snapshot_membership=reuse_membership,
    )
    store.ensure_run(DATE, cutoff_at=f"{DATE}T10:00:00+00:00")
    token = store.acquire_lease(DATE, "seed", 60)
    headers = [name for name in rows[0] if not name.startswith("__")]
    snapshot = store.ingest_snapshot(
        token,
        rows,
        f"{DATE}T10:01:00+00:00",
        headers=headers,
        evidence={"observed_count": len(rows), "saas_count": len(rows)},
    )["snapshot"]
    if reuse_membership:
        reused = store.ingest_snapshot(
            token,
            rows,
            f"{DATE}T10:02:00+00:00",
            headers=headers,
            evidence={"observed_count": len(rows), "saas_count": len(rows)},
        )["snapshot"]
        assert reused.get("membership_source_id") == snapshot["id"]
        snapshot = reused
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
    valid = {**_success_crawl(), "remote_job_id": 1}
    local = {**_success_crawl(source="本地兜底:comix"), "remote_job_id": 1}
    pending = {"id": 2, "remote_job_id": 1, "state": "PENDING", "result_json": None}
    terminal = {"id": 2, "remote_job_id": 1, "state": "TERMINAL_FAILED", "result_json": None}
    invalid = {
        "id": 2, "remote_job_id": 1, "state": "SUCCESS",
        "result_json": json.dumps({"page_price_status": "OK", "page_price_value": "0"}),
    }
    missing = {
        "id": 2, "remote_job_id": 1, "state": "SUCCESS",
        "result_json": json.dumps({"page_price_status": "OK", "page_price_value": None}),
    }
    manual = _closure_proof_job("MANUAL_REQUIRED")

    assert remote_job_is_closed_by_local_fallback([valid], remote_job=manual) is True
    assert remote_job_is_closed_by_local_fallback([valid, local], remote_job=manual) is True
    assert remote_job_is_closed_by_linked_success([valid], remote_job=manual) is True
    # Missing job context/status is unknown and therefore fail-closed.
    assert remote_job_is_closed_by_linked_success([valid]) is False
    for bad in (pending, terminal, invalid, missing):
        assert remote_job_is_closed_by_linked_success([valid, bad], remote_job=manual) is False
        assert remote_job_is_closed_by_local_fallback([valid, bad], remote_job=manual) is False
    assert remote_job_is_closed_by_linked_success([], remote_job=manual) is False
    assert remote_job_is_closed_by_linked_success(
        [valid], remote_job={**manual, "state": "RUNNING"}
    ) is False
    # The old pure-state call has no durable job identity, so it cannot authorize
    # the newly generalized remote-price closure (legacy local-fallback evidence
    # remains explicitly covered by the next test).
    assert remote_job_is_closed_by_linked_success([valid], remote_state="MANUAL_REQUIRED") is False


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
    # Work from a private copy so SQLite's read-only WAL shared-memory file
    # handling can never mutate the archived evidence itself.
    isolated_runtime = tmp_path / "historical-runtime"
    shutil.copytree(COPY_RUNTIME, isolated_runtime)
    status = _status(isolated_runtime)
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
    scratch = tmp_path / "historical-finalize" / DATE / "state.sqlite3"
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


# ---- 4. 2026-12-21 second independent audit: explicit closure contract -----


def _closure_proof_job(state: str, *, job_id: int = 1) -> dict:
    return {
        "id": job_id,
        "state": state,
        "post_attempted": 1,
        "remote_identity": "mall|remote-task|remote-number",
    }


def _success_crawl(*, job_id: int = 1, source: str = "batch_sql:comix") -> dict:
    return {
        "id": 1,
        "remote_job_id": job_id,
        "state": "SUCCESS",
        "result_json": json.dumps(_price(source=source)),
    }


def test_remote_closure_uses_explicit_allow_list_and_complete_identity_proof():
    valid = _success_crawl()
    manual = _closure_proof_job("MANUAL_REQUIRED")
    assert remote_job_is_closed_by_linked_success([valid], remote_job=manual) is True
    # The legacy local-fallback authorization still closes only the three
    # states pinned by pre-remediation regression contracts, and only with
    # explicit valid local-fallback crawl evidence.
    local = _success_crawl(source="本地兜底:comix")
    for state in ("SUBMITTED", "SUBMIT_UNKNOWN", "MANUAL_REQUIRED"):
        assert remote_job_is_closed_by_linked_success(
            [local], remote_job=_closure_proof_job(state)
        ) is True
        assert remote_job_is_closed_by_linked_success(
            [valid], remote_job=_closure_proof_job(state)
        ) is (state == "MANUAL_REQUIRED")
    # Every other known state, plus empty/unknown states, stays blocking even
    # when every linked crawl contains a valid exact remote price.
    for state in (
        "SUBMIT_INTENT", "PRIORITY_PENDING", "RUNNING", "EXPORTED",
        "COMPLETED", "SUPERSEDED", "RECOVERY_EXHAUSTED", "", "UNKNOWN_STATE",
    ):
        assert remote_job_is_closed_by_linked_success(
            [valid], remote_job=_closure_proof_job(state)
        ) is False
    # Missing job rows / missing status / empty evidence are unknown, never
    # inferred as closable.  An orphan or cross-job link cannot be closed.
    assert remote_job_is_closed_by_linked_success([valid]) is False
    assert remote_job_is_closed_by_linked_success(
        [valid], remote_state=""
    ) is False
    assert remote_job_is_closed_by_linked_success(
        [valid], remote_job=None, remote_state="MANUAL_REQUIRED"
    ) is False
    assert remote_job_is_closed_by_linked_success([], remote_job=manual) is False
    assert remote_job_is_closed_by_linked_success(
        [{**valid, "remote_job_id": 999}], remote_job=manual
    ) is False
    # A MANUAL_REQUIRED job cannot use the newly generalized closure without
    # durable POST and remote-identity evidence.
    for bad_job in (
        {**manual, "post_attempted": 0},
        {**manual, "remote_identity": None},
        {**manual, "remote_identity": "  "},
    ):
        assert remote_job_is_closed_by_linked_success([valid], remote_job=bad_job) is False


@pytest.mark.parametrize(
    "state,readiness_bucket,blocker_bucket,direct_code",
    [
        ("SUBMIT_INTENT", "remote_intent", "remote_intent", "REMOTE_INTENT"),
        ("SUBMIT_UNKNOWN", "remote_submit_unknown", "remote_unknown", "REMOTE_UNKNOWN"),
        ("PRIORITY_PENDING", "remote_priority_pending", "remote_pending", "REMOTE_PENDING"),
    ],
)
def test_all_success_batch_prices_do_not_bypass_remote_gates(
    tmp_path, state, readiness_bucket, blocker_bucket, direct_code
):
    """B2: the generalized job-88 closure must not swallow unresolved states."""
    rows = [_row(f"v-{state}", f"sku-{state}", f"https://comix.example/{state}.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / state, rows)
    job_id = _new_job(store, key=f"comix:{state}", state="MANUAL_REQUIRED")
    _link_and_complete(store, job_id=job_id, crawl_ids=[int(crawls[f"v-{state}"]["id"])])
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE remote_jobs SET state=? WHERE id=?", (state, job_id))

    token = store.acquire_lease(DATE, "guard-remote-state", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)

    assert store.get_remote_job(job_id)["state"] == state
    assert built.readiness.ready is False
    assert built.artifact is None
    assert getattr(built.readiness, readiness_bucket) == 1
    status = _status(runtime_root)
    assert status["final"]["pending"] == 1
    assert status["final"]["blocker_summary"][blocker_bucket] == 1
    assert status["final"]["readiness"][readiness_bucket] == 1
    reasons = {reason["code"]: reason for reason in status["final"]["direct_reasons"]}
    assert reasons[direct_code]["count"] == 1
    projected = project_remote_jobs(store.path, DATE)[0]
    assert projected["state"] == state
    assert projected["closure_resolution"] is None
    assert projected["state_cn"] != "采集结果已齐全"


# ---- 5. 2026-12-21 second audit: customer-absent effective scope ----------


@pytest.mark.parametrize("customer_status", ["CUSTOMER_NOT_FOUND", "LOOKUP_FAILED"])
def test_customer_absent_with_link_is_exempt_in_finalize_and_status_projection(
    tmp_path, customer_status
):
    """B4: a proven customer absence is not a missing page price in either view."""
    rows = [_row("v-absent", "sku-absent", "https://comix.example/absent.html")]
    runtime_root, store, _snapshot, _crawls = _seed_frozen(tmp_path / customer_status, rows)
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE stage_work SET result_json=? WHERE stage='DETAIL' AND state='SUCCESS'",
            (
                json.dumps({
                    "customerPrice": None,
                    "customerPriceStatus": customer_status,
                    "customerPriceSource": "DETAIL_REFERENCE_INFOS",
                    "customerPriceWarning": "",
                    "customerPriceEvidence": "authoritative customer snapshot absent",
                }),
            ),
        )

    token = store.acquire_lease(DATE, "absent-effective-scope", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)

    assert built.readiness.ready is True
    assert built.artifact is not None
    assert built.readiness.page_price_required_rows == 0
    assert built.readiness.missing_page_price_rows == 0
    assert built.readiness.customer_absent_skipped == 1
    assert [row.get("__crawl_required") for row in built.artifact.frozen_rows] == [False]

    status = _status(runtime_root)
    final = status["final"]
    assert final["readiness"]["ready"] is True
    assert final["pending"] == final["computed_pending"] == 0
    assert final["page_price_required_rows"] == 0
    assert final["missing_page_price_rows"] == 0
    assert final["frozen_missing_page_price_rows"] == 0
    assert final["readiness"]["page_price_required_rows"] == 0
    assert final["readiness"]["missing_page_price_rows"] == 0
    assert final["blocker_summary"]["customer_absent_skipped"] == 1
    assert final["direct_reasons"] == []
    assert status["crawl"]["unplanned"] == 0


@pytest.mark.parametrize(
    "result",
    [
        {
            "customerPrice": None,
            "customerPriceStatus": "DETAIL_REQUEST_SKIPPED",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
        },
        {
            "customerPrice": None,
            "customerPriceStatus": "NOT_PROVIDED",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
        },
        {
            "customerPrice": "10.00",
            "customerPriceStatus": "CUSTOMER_NOT_FOUND",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
        },
        {
            "customerPrice": None,
            "customerPriceStatus": "DETAIL_REQUEST_FAILED",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
        },
    ],
)
def test_non_authoritative_absence_or_failed_customer_evidence_is_not_exempt(tmp_path, result):
    """Only CUSTOMER_ABSENT_SKIPPED is exempt; unknown/failed/contradictory stays blocking."""
    rows = [_row("v-blocked", "sku-blocked", "https://comix.example/blocked.html")]
    runtime_root, store, _snapshot, _crawls = _seed_frozen(tmp_path / "non-absent", rows)
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE stage_work SET result_json=? WHERE stage='DETAIL' AND state='SUCCESS'",
            (json.dumps(result),),
        )
    token = store.acquire_lease(DATE, "non-absent-effective-scope", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)

    assert built.readiness.ready is False
    assert built.artifact is None
    assert built.readiness.page_price_required_rows == 1
    assert built.readiness.missing_page_price_rows == 1
    status = _status(runtime_root)
    final = status["final"]
    assert final["page_price_required_rows"] == 1
    assert final["missing_page_price_rows"] == 1
    assert final["readiness"]["ready"] is False
    assert final["pending"] >= 1
    assert "MISSING_PAGE_PRICE_ROWS" in {
        reason["code"] for reason in final["direct_reasons"]
    }


# ---- 6. 2026-12-21 second audit: job-86 scope identity attribution --------


def _manual_performance(status: dict, runtime_root: Path, tmp_path: Path) -> dict:
    from app.services.performance_monitor import build_performance_snapshot

    return build_performance_snapshot(
        business_date=DATE,
        runtime_root=runtime_root,
        status=status,
        auth_data_dir=tmp_path / "no-auth",
    )


def _link_without_completing(store: DailyAuditStore, job_id: int, crawl_ids: list[int]) -> None:
    token = store.acquire_lease(DATE, f"link-only-{job_id}", 60)
    try:
        store.link_crawl_work_batch_to_remote_job(token, crawl_ids, job_id)
    finally:
        store.release_lease(token)


def _performance_manual_group(section: dict, *, job_id: int | None = None) -> dict:
    for group in section["groups"]:
        if group.get("type") != "remote":
            continue
        if job_id is None or job_id in (group.get("job_ids") or []):
            return group
    raise AssertionError(f"no remote manual group for job {job_id}: {section['groups']}")


def test_job86_manual_task_with_17_pending_rows_is_in_frozen_scope_and_deduplicated(tmp_path):
    """B1 historical shape: one MANUAL task affects 17 pending crawls, not 18."""
    rows = [
        _row(f"zjmi-{index}", f"zjmi-sku-{index}", f"https://zjmi.example/item-{index}.html")
        for index in range(17)
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "job86", rows)
    job_id = _new_job(store, key="zjmi:job86", state="MANUAL_REQUIRED", error="row is not highest priority")
    _link_without_completing(store, job_id, [int(crawls[row["vCommodityId"]]["id"]) for row in rows])

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 17
    assert final["readiness"]["crawl_pending"] == 17
    assert final["readiness"]["crawl_pending_blocked"] == 17
    assert final["readiness"]["remote_manual"] == 1
    assert final["blocker_summary"]["crawl_pending"] == 17
    assert final["blocker_summary"]["remote_manual"] == 0
    assert final["overlap"]["remote_blocking_jobs_overlapping_row_blockers"] == 1
    assert final["readiness"]["ready"] is False

    attribution = final["blocker_attribution"]
    entry = next(item for item in attribution["jobs"] if item["job_id"] == job_id)
    assert entry["in_scope"] is True
    assert entry["state"] == "MANUAL_REQUIRED"
    assert entry["role"] == "overlap_row"
    assert entry["affected_rows"] == 17
    assert entry["blocked_rows"] == 17
    assert entry["blocking_buckets"] == ["crawl_pending"]
    assert attribution["manual"] == {
        "blocker_units": 1,
        "remote_job_count": 1,
        "remote_job_ids": [job_id],
        "pending_blocking_job_count": 1,
        "pending_blocking_job_ids": [job_id],
        "affected_rows": 17,
        "blocked_rows": 17,
        "pending_rows_blocked": 17,
    }

    reason = next(item for item in final["direct_reasons"] if item["code"] == "CRAWL_PENDING")
    assert reason["count"] == 17
    assert "需要人工处理" in reason["message"]
    assert "不是正常等待" in reason["message"]
    assert "不得自动重发" in reason["message"]
    assert reason["details"]["manual_remote_job_count"] == 1
    assert reason["details"]["pending_rows_blocked_by_manual_remote"] == 17
    assert "18" not in reason["message"]

    performance = _manual_performance(status, runtime_root, tmp_path)
    section = performance["manual_blockers"]
    assert section["scoped_manual_total"] == 1
    assert section["scoped_manual_job_count"] == 1
    assert section["scoped_manual_affected_rows"] == 17
    assert section["scoped_manual_pending_rows_blocked"] == 17
    assert section["scoped_remote_manual"] == 0
    assert section["excluded"]["out_of_scope"] == 0
    group = _performance_manual_group(section, job_id=job_id)
    assert group["scope"] == "deduplicated_overlap"
    assert group["scope"] != "excluded_out_of_scope"
    assert group["count"] == 1
    assert group["job_ids"] == [job_id]
    assert group["deduplicated_into"] == "crawl"
    assert group["deduplicated_row_buckets"] == ["crawl_pending"]
    assert group["deduplicated_buckets"] == ["crawl_pending"]
    assert group["affected_business_rows"] == 17
    assert group["blocking_business_rows"] == 17
    assert "MANUAL_REQUIRED 任务 1 个" in section["summary"]
    assert "影响业务行 17 条" in section["summary"]
    assert "待采集行被其阻塞 17 条" in section["summary"]
    assert "final.pending=17" in section["summary"]
    assert performance["bottleneck"]["code"] == "manual_review"
    assert "MANUAL_REQUIRED" in performance["bottleneck"]["text"]
    assert "需要人工处理" in performance["bottleneck"]["text"]


def test_manual_task_with_partial_success_and_one_pending_row_reports_all_affected_rows(tmp_path):
    rows = [
        _row(f"v-part-{index}", f"sku-part-{index}", f"https://comix.example/part-{index}.html")
        for index in range(3)
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "partial", rows)
    job_id = _new_job(store, key="comix:partial-manual", state="MANUAL_REQUIRED")
    _link_without_completing(store, job_id, [int(crawls[row["vCommodityId"]]["id"]) for row in rows])
    token = store.acquire_lease(DATE, "partial-success", 60)
    try:
        for index in range(2):
            store.complete_crawl_work(token, int(crawls[rows[index]["vCommodityId"]]["id"]), _price())
    finally:
        store.release_lease(token)

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 1
    assert final["blocker_summary"]["crawl_pending"] == 1
    assert final["blocker_summary"]["remote_manual"] == 0
    assert final["readiness"]["remote_manual"] == 1
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == job_id)
    assert entry["in_scope"] is True and entry["role"] == "overlap_row"
    assert entry["affected_rows"] == 3 and entry["blocked_rows"] == 1
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=job_id)
    assert group["count"] == 1
    assert group["affected_business_rows"] == 3
    assert group["blocking_business_rows"] == 1
    assert group["scope"] == "deduplicated_overlap"
    assert section["scoped_manual_job_count"] == 1
    assert section["scoped_manual_pending_rows_blocked"] == 1


def test_manual_task_with_all_success_closes_without_rewriting_state_and_is_not_out_of_scope(tmp_path):
    rows = [
        _row(f"v-all-{index}", f"sku-all-{index}", f"https://comix.example/all-{index}.html")
        for index in range(2)
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "all-success", rows)
    job_id = _new_job(store, key="comix:all-success", state="MANUAL_REQUIRED")
    _link_and_complete(store, job_id=job_id, crawl_ids=[int(crawls[row["vCommodityId"]]["id"]) for row in rows])

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == final["computed_pending"] == 0
    assert final["readiness"]["ready"] is True
    assert final["blocker_summary"]["remote_manual"] == 0
    assert status["remote"]["manual"] == 0
    assert store.get_remote_job(job_id)["state"] == "MANUAL_REQUIRED"
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == job_id)
    assert entry["in_scope"] is True and entry["role"] == "closed_by_success"
    assert entry["closed_by_success"] is True
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=job_id)
    assert group["scope"] == "excluded_stale_closed"
    assert section["scoped_manual_total"] == 0
    assert section["scoped_manual_job_count"] == 0
    assert section["excluded"]["stale_closed"] == 1
    assert section["excluded"]["out_of_scope"] == 0


def test_mixed_in_scope_and_out_of_scope_manual_jobs_are_classified_by_identity_not_count(tmp_path):
    rows = [_row("v-scope", "sku-scope", "https://zjmi.example/scope.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "mixed", rows)
    scoped_job = _new_job(store, key="zjmi:scoped", state="MANUAL_REQUIRED")
    _link_without_completing(store, scoped_job, [int(crawls["v-scope"]["id"])])
    outside_job = _new_job(store, key="jd:prewarm", state="MANUAL_REQUIRED")
    token = store.acquire_lease(DATE, "out-of-scope", 60)
    try:
        outside = store.ensure_crawl_work(
            token, "jd", "prewarm-sku", "https://item.jd.com/prewarm.html",
            "legacy-v1", "prewarm-fp", source_id="prewarm:1",
        )
        store.link_crawl_work_to_remote_job(token, int(outside["id"]), outside_job)
    finally:
        store.release_lease(token)

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 1
    entries = {item["job_id"]: item for item in final["blocker_attribution"]["jobs"]}
    assert entries[scoped_job]["in_scope"] is True
    assert entries[scoped_job]["role"] == "overlap_row"
    assert entries[outside_job]["in_scope"] is False
    assert entries[outside_job]["role"] == "proven_out_of_scope"
    assert final["blocker_attribution"]["manual"]["remote_job_ids"] == [scoped_job]
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    scoped_group = _performance_manual_group(section, job_id=scoped_job)
    outside_group = _performance_manual_group(section, job_id=outside_job)
    assert scoped_group["scope"] == "deduplicated_overlap"
    assert scoped_group["counted_in_scoped_total"] is False
    assert outside_group["scope"] == "excluded_out_of_scope"
    assert outside_group["counted_in_scoped_total"] is False
    assert section["scoped_manual_total"] == 1
    assert section["scoped_manual_job_count"] == 1
    assert section["excluded"]["out_of_scope"] == 1


def test_one_manual_task_overlapping_two_primary_buckets_is_counted_once_with_both_buckets(tmp_path):
    rows = [
        _row("v-pending", "sku-pending", "https://zjmi.example/pending.html"),
        _row("v-terminal", "sku-terminal", "https://zjmi.example/terminal.html"),
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "multi-bucket", rows)
    job_id = _new_job(store, key="zjmi:multi-bucket", state="MANUAL_REQUIRED")
    ids = [int(crawls[row["vCommodityId"]]["id"]) for row in rows]
    _link_without_completing(store, job_id, ids)
    token = store.acquire_lease(DATE, "fail-terminal-row", 60)
    try:
        store.fail_crawl_work(token, int(crawls["v-terminal"]["id"]), "crawler task failed", retryable=False)
    finally:
        store.release_lease(token)

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 2
    assert final["blocker_summary"]["crawl_pending"] == 1
    assert final["blocker_summary"]["crawl_manual"] == 1
    assert final["blocker_summary"]["remote_manual"] == 0
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == job_id)
    assert entry["blocking_buckets"] == ["crawl_manual", "crawl_pending"]
    assert entry["affected_rows"] == 2 and entry["blocked_rows"] == 2
    assert final["blocker_attribution"]["manual"]["remote_job_count"] == 1
    assert final["blocker_attribution"]["manual"]["blocker_units"] == 1
    assert final["blocker_attribution"]["manual"]["pending_rows_blocked"] == 1
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=job_id)
    assert group["scope"] == "deduplicated_overlap"
    assert group["deduplicated_buckets"] == ["crawl_manual", "crawl_pending"]
    assert group["affected_business_rows"] == 2
    assert group["blocking_business_rows"] == 2
    assert section["scoped_manual_total"] == 1
    assert section["scoped_manual_affected_rows"] == 2


def test_only_out_of_scope_manual_job_is_not_counted_as_frozen_manual_blocker(tmp_path):
    rows = [_row("v-ok", "sku-ok", "https://comix.example/ok.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "outside-only", rows)
    token = store.acquire_lease(DATE, "ok-crawl", 60)
    try:
        store.complete_crawl_work(token, int(crawls["v-ok"]["id"]), _price())
    finally:
        store.release_lease(token)
    outside_job = _new_job(store, key="jd:prewarm-only", state="MANUAL_REQUIRED")
    token = store.acquire_lease(DATE, "outside-only", 60)
    try:
        outside = store.ensure_crawl_work(
            token, "jd", "prewarm-only-sku", "https://item.jd.com/outside-only.html",
            "legacy-v1", "outside-only-fp", source_id="prewarm:outside",
        )
        store.link_crawl_work_to_remote_job(token, int(outside["id"]), outside_job)
    finally:
        store.release_lease(token)
    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 0 and final["readiness"]["ready"] is True
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == outside_job)
    assert entry["in_scope"] is False and entry["role"] == "proven_out_of_scope"
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=outside_job)
    assert group["scope"] == "excluded_out_of_scope"
    assert section["scoped_manual_total"] == 0
    assert section["scoped_manual_job_count"] == 0
    assert section["scoped_manual_affected_rows"] == 0
    assert section["excluded"]["out_of_scope"] == 1


def test_unattributable_manual_job_is_unknown_not_out_of_scope(tmp_path):
    rows = [_row("v-incomplete", "sku-incomplete", "https://zjmi.example/incomplete.html")]
    runtime_root, store, _snapshot, _crawls = _seed_frozen(tmp_path / "incomplete", rows)
    # A manual job with no linked crawl cannot be proven to belong to or be
    # outside the frozen snapshot.
    orphan_manual = _new_job(store, key="zjmi:no-linked-crawl", state="MANUAL_REQUIRED")
    status = _status(runtime_root)
    entry = next(item for item in status["final"]["blocker_attribution"]["jobs"] if item["job_id"] == orphan_manual)
    assert entry["in_scope"] is False
    assert entry["role"] == "unattributed"
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=orphan_manual)
    assert group["scope"] == "run_level_unattributed"
    assert group["scope"] != "excluded_out_of_scope"
    assert section["excluded"]["out_of_scope"] == 0


def test_missing_crawl_required_evidence_marks_scope_attribution_incomplete(tmp_path):
    rows = [_row("v-corroboration", "sku-corroboration", "https://zjmi.example/corroboration.html")]
    runtime_root, store, snapshot, _crawls = _seed_frozen(tmp_path / "evidence-missing", rows)
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        item = connection.execute(
            "SELECT id, row_json FROM audit_items WHERE run_id=(SELECT run_id FROM snapshots WHERE id=?)",
            (int(snapshot["id"]),),
        ).fetchone()
        document = json.loads(item[1])
        document.pop("__crawl_required")
        connection.execute(
            "UPDATE audit_items SET row_json=? WHERE id=?",
            (json.dumps(document, ensure_ascii=False), int(item[0])),
        )
    outside_job = _new_job(store, key="jd:corroboration-outside", state="MANUAL_REQUIRED")
    token = store.acquire_lease(DATE, "evidence-missing-outside", 60)
    try:
        outside = store.ensure_crawl_work(
            token, "jd", "outside-sku", "https://item.jd.com/corroboration-outside.html",
            "legacy-v1", "corroboration-outside-fp", source_id="prewarm:corroboration",
        )
        store.link_crawl_work_to_remote_job(token, int(outside["id"]), outside_job)
    finally:
        store.release_lease(token)
    status = _status(runtime_root)
    attribution = status["final"]["blocker_attribution"]
    assert attribution["evidence_complete"] is False
    entry = next(item for item in attribution["jobs"] if item["job_id"] == outside_job)
    assert entry["in_scope"] is False
    assert entry["role"] == "unattributed"
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=outside_job)
    assert group["scope"] == "run_level_unattributed"
    assert group["scope"] != "excluded_out_of_scope"


def test_incomplete_crawl_identity_is_fail_closed_in_status_projection_and_finalize(tmp_path):
    """An empty SKU component must never match a successful crawl by accident."""
    rows = [_row("v-empty-sku", "sku-before-corruption", "https://zjmi.example/empty-sku.html")]
    runtime_root, store, snapshot, crawls = _seed_frozen(tmp_path / "incomplete-tuple", rows)
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        item = connection.execute(
            "SELECT id, row_json FROM audit_items WHERE run_id=(SELECT run_id FROM snapshots WHERE id=?)",
            (int(snapshot["id"]),),
        ).fetchone()
        document = json.loads(item[1])
        document["skuId"] = ""
        connection.execute(
            "UPDATE audit_items SET row_json=? WHERE id=?",
            (json.dumps(document, ensure_ascii=False), int(item[0])),
        )
        connection.execute(
            "UPDATE crawl_work SET sku_id='' WHERE id=?",
            (int(crawls["v-empty-sku"]["id"]),),
        )
    token = store.acquire_lease(DATE, "empty-identity-success", 60)
    try:
        store.complete_crawl_work(token, int(crawls["v-empty-sku"]["id"]), _price())
    finally:
        store.release_lease(token)

    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == final["computed_pending"] == 1
    assert final["blocker_summary"]["crawl_unplanned"] == 1
    assert final["readiness"]["crawl_unplanned"] == 1
    assert final["readiness"]["ready"] is False
    assert final["page_price_required_rows"] == 1
    assert final["missing_page_price_rows"] == 1
    assert status["crawl"]["unplanned"] == 1
    assert final["blocker_attribution"]["evidence_complete"] is False
    codes = {reason["code"] for reason in final["direct_reasons"]}
    assert {"CRAWL_UNPLANNED", "MISSING_PAGE_PRICE_ROWS"} <= codes

    token = store.acquire_lease(DATE, "incomplete-finalize", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)
    assert built.readiness.ready is False
    assert built.artifact is None
    assert built.readiness.crawl_unplanned == 1
    assert built.readiness.missing_page_price_rows == 1


def test_replaced_manual_task_is_not_resurrected_and_new_job_owns_current_pending_rows(tmp_path):
    rows = [_row("v-replace", "sku-replace", "https://comix.example/replace.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "replacement", rows)
    old_job = _new_job(store, key="comix:old-manual", state="MANUAL_REQUIRED")
    _link_without_completing(store, old_job, [int(crawls["v-replace"]["id"])])
    token = store.acquire_lease(DATE, "replace", 60)
    try:
        result = store.supersede_remote_job_to_replacement(
            token,
            old_job_id=old_job,
            replacement_logical_key="comix:old-manual#rebuild#r2",
            replacement_task_name="task-comix-rebuild-r2",
            replacement_payload_hash="payload-rebuild-r2",
            replacement_input_path="run/replacement-input.xlsx",
            replacement_result_path="run/replacement-result.xlsx",
            replacement_payload_json={"requests": [{"sku_id": "sku-replace"}]},
            mall_key="comix",
            action_id="replacement-action-r2",
            reason="manual rebuild",
            old_batch_number="old-batch",
            new_batch_number="new-batch",
            stop_evidence={"stop": "confirmed"},
            eligible_crawl_ids=[int(crawls["v-replace"]["id"])],
        )
        new_job_id = int(result["new_job"]["id"])
    finally:
        store.release_lease(token)

    status = _status(runtime_root)
    final = status["final"]
    assert store.get_remote_job(old_job)["state"] == "SUPERSEDED"
    entries = {item["job_id"]: item for item in final["blocker_attribution"]["jobs"]}
    assert entries[old_job]["role"] == "superseded_by_replacement"
    assert entries[new_job_id]["in_scope"] is True
    assert final["pending"] == 1
    assert final["blocker_summary"]["crawl_pending"] == 1
    assert final["blocker_summary"]["remote_intent"] == 0
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    assert section["scoped_manual_job_count"] == 0
    assert all(old_job not in (group.get("job_ids") or []) for group in section["groups"])
    assert all(group["scope"] != "excluded_out_of_scope" for group in section["groups"])


# ---- R3 2026-12-22: business-row identity vs audit-item/job identity ---------


def _append_duplicate_rows(n: int, base: str = "dup") -> list[dict]:
    row = _row(
        f"v-{base}",
        f"sku-{base}",
        f"https://comix.example/{base}.html",
    )
    return [dict(row) for _ in range(n)]


@pytest.mark.parametrize("row_count", [2, 10])
def test_r3_duplicate_frozen_rows_one_manual_job_counts_every_business_row(
    tmp_path, row_count
):
    runtime_root, store, _snapshot, crawls = _seed_frozen(
        tmp_path / f"duplicate-{row_count}", _append_duplicate_rows(row_count)
    )
    job_id = _new_job(store, key="comix:duplicate-manual", state="MANUAL_REQUIRED")
    _link_without_completing(
        store, job_id, [int(crawls["v-dup"]["id"])]
    )
    status = _status(runtime_root)
    assert status["counts"]["discovered"] == row_count
    assert status["counts"]["unique_items"] == 1
    final = status["final"]
    assert final["pending"] == row_count
    assert final["blocker_summary"]["crawl_pending"] == row_count
    assert final["readiness"]["crawl_pending"] == row_count
    assert final["readiness"]["crawl_pending_blocked"] == row_count
    assert final["readiness"]["remote_manual"] == 1
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == job_id)
    assert entry["in_scope"] is True and entry["role"] == "overlap_row"
    assert entry["affected_rows"] == row_count
    assert entry["blocked_rows"] == row_count
    assert entry["blocking_buckets"] == ["crawl_pending"]
    assert final["blocker_attribution"]["manual"] == {
        "blocker_units": 1,
        "remote_job_count": 1,
        "remote_job_ids": [job_id],
        "pending_blocking_job_count": 1,
        "pending_blocking_job_ids": [job_id],
        "affected_rows": row_count,
        "blocked_rows": row_count,
        "pending_rows_blocked": row_count,
    }
    reason = next(item for item in final["direct_reasons"] if item["code"] == "CRAWL_PENDING")
    assert reason["count"] == row_count
    assert f"{row_count} 条受 1 个 MANUAL_REQUIRED" in reason["message"]
    assert reason["details"]["manual_remote_job_count"] == 1
    assert reason["details"]["pending_rows_blocked_by_manual_remote"] == row_count
    performance = _manual_performance(status, runtime_root, tmp_path)
    section = performance["manual_blockers"]
    assert section["scoped_manual_total"] == 1
    assert section["scoped_manual_job_count"] == 1
    assert section["scoped_manual_affected_rows"] == row_count
    assert section["scoped_manual_pending_rows_blocked"] == row_count
    group = _performance_manual_group(section, job_id=job_id)
    assert group["count"] == 1 and group["job_ids"] == [job_id]
    assert group["affected_business_rows"] == row_count
    assert group["blocking_business_rows"] == row_count
    assert f"影响业务行 {row_count} 条" in section["summary"]
    assert f"待采集行被其阻塞 {row_count} 条" in section["summary"]
    assert f"final.pending={row_count}" in section["summary"]
    assert performance["bottleneck"]["code"] == "manual_review"


def test_r3_duplicate_rows_and_distinct_items_sharing_one_job_count_three_rows_two_items(tmp_path):
    rows = _append_duplicate_rows(2, "shared") + [
        _row("v-shared-second", "sku-shared-second", "https://comix.example/shared-second.html")
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "shared-job", rows)
    job_id = _new_job(store, key="comix:shared-job", state="MANUAL_REQUIRED")
    _link_without_completing(
        store,
        job_id,
        [int(crawls["v-shared"]["id"]), int(crawls["v-shared-second"]["id"])],
    )
    status = _status(runtime_root)
    assert status["counts"]["discovered"] == 3 and status["counts"]["unique_items"] == 2
    final = status["final"]
    assert final["pending"] == 3
    manual = final["blocker_attribution"]["manual"]
    assert manual["remote_job_count"] == 1
    assert manual["affected_rows"] == manual["blocked_rows"] == manual["pending_rows_blocked"] == 3
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == job_id)
    assert entry["affected_rows"] == entry["blocked_rows"] == 3
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    group = _performance_manual_group(section, job_id=job_id)
    assert group["count"] == 1
    assert group["affected_business_rows"] == group["blocking_business_rows"] == 3
    assert section["scoped_manual_job_count"] == 1
    assert section["scoped_manual_affected_rows"] == 3


def test_r3_membership_reuse_keeps_duplicate_business_rows_distinct_for_manual_counts(tmp_path):
    runtime_root, store, snapshot, crawls = _seed_frozen(
        tmp_path / "reused-membership",
        _append_duplicate_rows(3, "membership"),
        reuse_membership=True,
    )
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        member_rows = connection.execute(
            """SELECT row_ordinal, audit_item_id FROM snapshot_members
               WHERE snapshot_id=? ORDER BY row_ordinal""",
            (int(snapshot["membership_source_id"]),),
        ).fetchall()
        first_snapshot_id = connection.execute(
            "SELECT id FROM snapshots ORDER BY id LIMIT 1"
        ).fetchone()[0]
    assert snapshot["membership_source_id"] == first_snapshot_id
    assert [row[0] for row in member_rows] == [0, 1, 2]
    assert len({row[1] for row in member_rows}) == 1
    job_id = _new_job(store, key="comix:membership-reuse", state="MANUAL_REQUIRED")
    _link_without_completing(store, job_id, [int(crawls["v-membership"]["id"])])
    status = _status(runtime_root)
    assert status["counts"]["discovered"] == 3 and status["counts"]["unique_items"] == 1
    manual = status["final"]["blocker_attribution"]["manual"]
    assert manual["remote_job_count"] == 1
    assert manual["affected_rows"] == manual["blocked_rows"] == manual["pending_rows_blocked"] == 3
    assert status["final"]["pending"] == 3


def test_r3_all_success_duplicate_rows_reuse_price_and_manual_closure_does_not_count_manual(
    tmp_path,
):
    runtime_root, store, _snapshot, crawls = _seed_frozen(
        tmp_path / "duplicate-closed", _append_duplicate_rows(4, "closed")
    )
    job_id = _new_job(store, key="comix:duplicate-closed", state="MANUAL_REQUIRED")
    _link_and_complete(
        store,
        job_id=job_id,
        crawl_ids=[int(crawls["v-closed"]["id"])],
    )
    status = _status(runtime_root)
    assert status["counts"]["discovered"] == 4 and status["counts"]["unique_items"] == 1
    final = status["final"]
    assert final["pending"] == 0 and final["readiness"]["ready"] is True
    assert final["blocker_attribution"]["manual"]["remote_job_count"] == 0
    entry = next(item for item in final["blocker_attribution"]["jobs"] if item["job_id"] == job_id)
    assert entry["role"] == "closed_by_success"
    assert entry["affected_rows"] == 4 and entry["blocked_rows"] == 0
    assert store.get_remote_job(job_id)["state"] == "MANUAL_REQUIRED"


def test_r3_terminal_failed_crawl_contributes_every_duplicate_business_row(tmp_path):
    runtime_root, store, _snapshot, crawls = _seed_frozen(
        tmp_path / "duplicate-terminal", _append_duplicate_rows(2, "terminal")
    )
    crawl_id = int(crawls["v-terminal"]["id"])
    import sqlite3
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE crawl_work SET state='TERMINAL_FAILED', error_text='harmless terminal fixture' WHERE id=?",
            (crawl_id,),
        )
    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 2
    assert final["blocker_summary"]["crawl_manual"] == 2
    assert final["blocker_attribution"]["manual"]["blocker_units"] == 2
    contributions = final["blocker_attribution"]["terminal_crawl_contributions"]
    assert contributions == [{"crawl_id": crawl_id, "business_rows": 2}]
    reason = next(item for item in final["direct_reasons"] if item["code"] == "CRAWL_TERMINAL")
    assert reason["count"] == 2
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    assert section["scoped_manual_total"] == 2
    crawl_group = next(group for group in section["groups"] if group["type"] == "crawl")
    assert crawl_group["count"] == 2
    assert crawl_group["crawl_ids"] == [crawl_id]


def test_r3_duplicate_rows_with_manual_job_and_distinct_terminal_failure_report_two_buckets(tmp_path):
    rows = _append_duplicate_rows(2, "mixed-category") + [
        _row("v-terminal-other", "sku-terminal-other", "https://comix.example/terminal-other.html")
    ]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "duplicate-mixed", rows)
    job_id = _new_job(store, key="comix:duplicate-mixed", state="MANUAL_REQUIRED")
    _link_without_completing(store, job_id, [int(crawls["v-mixed-category"]["id"])])
    terminal_id = int(crawls["v-terminal-other"]["id"])
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE crawl_work SET state='TERMINAL_FAILED', error_text='harmless terminal fixture' WHERE id=?",
            (terminal_id,),
        )
    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 3
    assert final["blocker_summary"]["crawl_pending"] == 2
    assert final["blocker_summary"]["crawl_manual"] == 1
    manual = final["blocker_attribution"]["manual"]
    assert manual["remote_job_count"] == 1
    # manual summary spans both causes: two pending rows from the remote job
    # plus the separate crawl-terminal row; final.pending stays 3 unique rows.
    assert manual["affected_rows"] == 3
    assert manual["blocked_rows"] == 2
    assert manual["pending_rows_blocked"] == 2
    assert manual["blocker_units"] == 2  # one crawl_manual unit + one overlapping manual task
    reasons = {item["code"]: item for item in final["direct_reasons"]}
    assert reasons["CRAWL_PENDING"]["count"] == 2
    assert reasons["CRAWL_TERMINAL"]["count"] == 1


def test_r3_one_frozen_row_may_identify_two_manual_jobs_without_double_counting_rows(tmp_path):
    runtime_root, store, _snapshot, crawls = _seed_frozen(
        tmp_path / "one-row-two-jobs",
        [_row("v-two-jobs", "sku-two-jobs", "https://comix.example/two-jobs.html")],
    )
    token = store.acquire_lease(DATE, "second-crawl-same-identity", 60)
    try:
        second = store.ensure_crawl_work(
            token,
            "guangbo",
            "sku-two-jobs",
            "https://comix.example/two-jobs.html",
            "legacy-v1",
            "crawl-fp-second",
            source_id="v-two-jobs",
        )
    finally:
        store.release_lease(token)
    job_a = _new_job(store, key="comix:two-jobs-a", state="MANUAL_REQUIRED")
    job_b = _new_job(store, key="guangbo:two-jobs-b", state="MANUAL_REQUIRED")
    _link_without_completing(store, job_a, [int(crawls["v-two-jobs"]["id"])])
    _link_without_completing(store, job_b, [int(second["id"])])
    status = _status(runtime_root)
    final = status["final"]
    assert final["pending"] == 1
    assert final["blocker_summary"]["crawl_pending"] == 1
    manual = final["blocker_attribution"]["manual"]
    assert manual["remote_job_count"] == 2
    assert set(manual["remote_job_ids"]) == {job_a, job_b}
    assert manual["affected_rows"] == manual["blocked_rows"] == manual["pending_rows_blocked"] == 1
    entries = {entry["job_id"]: entry for entry in final["blocker_attribution"]["jobs"]}
    assert entries[job_a]["affected_rows"] == entries[job_b]["affected_rows"] == 1
    assert entries[job_a]["blocked_rows"] == entries[job_b]["blocked_rows"] == 1


# ---- R3 2026-12-22: strict durable POST evidence type/value -----------------


@pytest.mark.parametrize(
    "value",
    [0, 2, -1, 3, None, "", " ", "bad", "2", "1", 1.0, 2.0, False, [], {}],
)
def test_r3_remote_closure_rejects_every_noncanonical_post_attempted_value(value):
    job = {**_closure_proof_job("MANUAL_REQUIRED"), "post_attempted": value}
    assert remote_job_is_closed_by_linked_success([_success_crawl()], remote_job=job) is False


def test_r3_canonical_integer_one_is_the_only_remote_post_evidence_and_completed_uses_same_rule():
    from app.services.page_price_semantics import finalize_remote_job_outcome

    job = _closure_proof_job("COMPLETED")
    assert remote_job_is_closed_by_linked_success([_success_crawl()], remote_job=job) is False
    assert finalize_remote_job_outcome(job) == "accepted"
    # DailyAuditStore's historical mapping API returns canonical SQLite 1 as
    # bool True; the raw sqlite/status mapping returns int 1.  Both are valid.
    assert finalize_remote_job_outcome({**job, "post_attempted": True}) == "accepted"
    assert remote_job_is_closed_by_linked_success(
        [_success_crawl()], remote_job=_closure_proof_job("MANUAL_REQUIRED")
    ) is True
    for bad in (0, 2, -1, None, "", "bad", 2.5, 1.0, False):
        invalid = {**job, "post_attempted": bad}
        assert finalize_remote_job_outcome(invalid) == "remote_invalid"
    # The explicitly authorized local-fallback exception is separate from
    # remote-post evidence; it neither proves remote reconciliation nor opens
    # COMPLETED/RUNNING states with malformed markers.
    local = _success_crawl(source="本地兜底:comix")
    for state in ("SUBMITTED", "SUBMIT_UNKNOWN", "MANUAL_REQUIRED"):
        for bad in (2, -1, "", None):
            assert remote_job_is_closed_by_linked_success(
                [local],
                remote_job={**_closure_proof_job(state), "post_attempted": bad},
            ) is True
    for state in ("COMPLETED", "RUNNING", "EXPORTED", "PRIORITY_PENDING"):
        assert remote_job_is_closed_by_linked_success(
            [local], remote_job={**_closure_proof_job(state), "post_attempted": 2}
        ) is False


@pytest.mark.parametrize(
    "state,value,backlog_bucket",
    [
        ("MANUAL_REQUIRED", 0, "remote_manual"),
        ("MANUAL_REQUIRED", 2, "remote_manual"),
        ("MANUAL_REQUIRED", -1, "remote_manual"),
        ("MANUAL_REQUIRED", "", "remote_manual"),
        ("MANUAL_REQUIRED", "bad", "remote_manual"),
        ("COMPLETED", 0, "remote_invalid"),
        ("COMPLETED", 2, "remote_invalid"),
        ("COMPLETED", -1, "remote_invalid"),
        ("COMPLETED", "", "remote_invalid"),
        ("COMPLETED", "bad", "remote_invalid"),
        ("COMPLETED", 2.5, "remote_invalid"),
    ],
)
def test_r3_invalid_post_attempted_blocks_real_formal_status_dashboard_and_backlog(
    tmp_path, state, value, backlog_bucket
):
    rows = [_row("v-post", "sku-post", "https://comix.example/post.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "post-evidence", rows)
    job_id = _new_job(store, key="comix:post-evidence", state="MANUAL_REQUIRED")
    _link_and_complete(
        store, job_id=job_id, crawl_ids=[int(crawls["v-post"]["id"])]
    )
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE remote_jobs SET state=?, post_attempted=? WHERE id=?",
            (state, value, job_id),
        )
    persisted = store.get_remote_job(job_id)
    assert persisted["state"] == state
    assert persisted["post_attempted"] is not True
    assert persisted["post_attempted"] != 1
    token = store.acquire_lease(DATE, "post-evidence-build", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
        from app.workflows.incremental_price_audit import _backlog

        backlog = _backlog(store, token)
    finally:
        store.release_lease(token)
    assert built.readiness.ready is False
    assert built.artifact is None
    if state == "COMPLETED":
        assert built.readiness.remote_invalid == 1
        assert backlog["remote_invalid"] == 1
    else:
        assert built.readiness.remote_manual == 1
        assert backlog["remote_manual"] == 1
    assert backlog[backlog_bucket] >= 1
    status = _status(runtime_root)
    assert status["final"]["pending"] >= 1
    assert status["final"]["readiness"]["ready"] is False
    reason_codes = {item["code"] for item in status["final"]["direct_reasons"]}
    assert ("REMOTE_INVALID" if state == "COMPLETED" else "REMOTE_MANUAL") in reason_codes
    projected = project_remote_jobs(store.path, DATE)[0]
    assert projected["closure_resolution"] is None
    assert projected["state_cn"] != "采集结果已齐全"
    section = _manual_performance(status, runtime_root, tmp_path)["manual_blockers"]
    if state == "MANUAL_REQUIRED":
        assert section["scoped_manual_job_count"] >= 1
    else:
        # COMPLETED is a remote-invalid blocker, not a MANUAL_REQUIRED task.
        assert section["scoped_manual_job_count"] == 0


def test_r3_completed_with_canonical_post_one_still_produces_formal_artifact(tmp_path):
    rows = [_row("v-complete", "sku-complete", "https://comix.example/complete.html")]
    runtime_root, store, _snapshot, crawls = _seed_frozen(tmp_path / "complete-valid", rows)
    job_id = _new_job(store, key="comix:complete-valid", state="COMPLETED")
    _link_and_complete(store, job_id=job_id, crawl_ids=[int(crawls["v-complete"]["id"])])
    assert store.get_remote_job(job_id)["post_attempted"] == 1
    token = store.acquire_lease(DATE, "complete-valid-build", 60)
    try:
        built = build_frozen_audit_artifact(store, token, output_identity="daily-final-20261217")
    finally:
        store.release_lease(token)
    assert built.readiness.ready is True
    assert built.artifact is not None
    assert _status(runtime_root)["final"]["pending"] == 0
