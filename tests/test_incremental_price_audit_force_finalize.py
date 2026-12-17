"""RED-first tests for the guarded force-finalize command.

Force-finalize publishes the formal daily workbook from the frozen snapshot
while tolerating a bounded number of already-submitted Zhaoshang remote
long-tail items.  It must never fabricate crawl evidence, must reject every
non-long-tail blocker, and must stay idempotent and immutable after publish.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.services.daily_audit_store import DailyAuditStore, FrozenSnapshotConflict, ProcessLock
from app.services.completion_integrity import MissingPriceException, missing_price_records_sha256
from app.services.page_price_semantics import valid_page_price_result
from app.services.incremental_audit_runtime import (
    run_force_finalize_command,
    run_runtime_command,
)
from app.services.incremental_audit_status import collect_runtime_status
from app.services.incremental_audit_materializer import LegacyWorkbookMaterializer
from app.workflows.incremental_price_audit_finalize import (
    ForceFinalizeRejected,
    build_frozen_audit_artifact,
    materialize_forced_frozen_daily_run,
    materialize_frozen_daily_run,
)
from scripts.audit_saas_excel_file import RESULT_APPENDED_COLUMNS


DATE = "2026-08-24"
NO_RESULT_REASON = "legacy export missing safe skuId / exact URL result"


def _row(v="v-1", sku="sku-1", url="https://shop.example/item", **extra):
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
        "__crawl_required": bool(url),
        **extra,
    }


def _seed_force(tmp_path: Path, *, rows=None, freeze=True):
    """Frozen run with completed Detail/Model and crawl work left PENDING."""
    rows = list(rows or [_row(), _row("v-2", "sku-2", "https://shop.example/other")])
    runtime_root = tmp_path / "runtime"
    run_dir = runtime_root / DATE
    run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(run_dir / "state.sqlite3")
    store.ensure_run(DATE, cutoff_at=f"{DATE}T10:00:00+00:00")
    token = store.acquire_lease(DATE, "seed", 60)
    # Mirror the real source export: audit-appended columns are never part of
    # the frozen header matrix the final writer preserves positionally.
    source_headers = [
        name for name in rows[0]
        if not name.startswith("__") and name not in RESULT_APPENDED_COLUMNS
    ]
    snapshot = store.ingest_snapshot(
        token,
        rows,
        f"{DATE}T10:01:00+00:00",
        headers=source_headers,
        evidence={"observed_count": len(rows), "saas_count": len(rows)},
    )["snapshot"]
    if freeze:
        store.freeze_snapshot(token, snapshot["id"])
    for item in {item["id"]: item for item in store.ordered_snapshot_items(snapshot["id"])}.values():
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
    crawls = []
    for row in rows:
        if row.get("__crawl_required"):
            crawls.append(store.ensure_crawl_work(
                token, "mall", row["skuId"], row["extLink"], "legacy-v1",
                f"crawl-fp-{row['skuId']}",
                source_id=row["vCommodityId"],
            ))
    store.release_lease(token)
    return store, snapshot, crawls


def _link_inflight_job(store, tmp_path, crawls, *, index=0, remote_state="SUBMITTED", crawl_state="SUBMITTED"):
    """Bind crawls to a durable remote job already submitted to Zhaoshang."""
    token = store.acquire_lease(DATE, "link", 60)
    job = store.prepare_remote_intent(
        token,
        f"mall:hash-{index}",
        f"daily-{DATE.replace('-', '')}-mall-{index}",
        f"payload-{index}",
        mall_key="mall",
        result_path=str(tmp_path / f"result-{index}.xlsx"),
        payload_json=[{"sku_id": crawl["sku_id"], "url": crawl["exact_url"]} for crawl in crawls],
    )
    store.claim_remote_submission(token, int(job["id"]))
    store.reconcile_remote_job(
        token,
        int(job["id"]),
        remote_identity=f"mall|task-id-{index}|task-number-{index}",
        state=remote_state,
    )
    for crawl in crawls:
        store.link_crawl_work_to_remote_job(token, int(crawl["id"]), int(job["id"]))
    if crawl_state is not None:
        store.advance_crawl_work_for_job(token, int(job["id"]), crawl_state)
    store.release_lease(token)
    return store.get_remote_job(int(job["id"]))


def _complete_crawl(store, crawl, value="9.5"):
    token = store.acquire_lease(DATE, "complete", 60)
    store.complete_crawl_work(token, crawl["id"], {
        "page_price_value": value, "page_price_status": "OK", "page_price_source": "招商局",
    })
    store.release_lease(token)


def _complete_no_result_crawl(store, tmp_path, crawl, *, index=0):
    token = store.acquire_lease(DATE, "no-result", 60)
    job = store.prepare_remote_intent(
        token,
        f"mall:no-result-{index}",
        f"daily-{DATE.replace('-', '')}-no-result-{index}",
        f"payload-no-result-{index}",
        result_path=str(tmp_path / f"no-result-{index}.xlsx"),
    )
    store.claim_remote_submission(token, int(job["id"]))
    store.reconcile_remote_job(
        token,
        int(job["id"]),
        remote_identity=f"mall|task-id-nr-{index}|task-number-nr-{index}",
        state="COMPLETED",
        result={"https://other/item": {"price": "12.30"}},
    )
    store.link_crawl_work_to_remote_job(token, int(crawl["id"]), int(job["id"]))
    store.fail_crawl_work(token, int(crawl["id"]), NO_RESULT_REASON, retryable=False)
    store.complete_crawl_work_without_result(token, int(crawl["id"]), reason=NO_RESULT_REASON)
    store.release_lease(token)


def _settle_no_result(store, tmp_path, crawls):
    """Settle every crawl as a terminal NO_RESULT row (missing price, no remote gap).

    WP6: a missing-price row is a *terminal* row without a valid page price.  An
    unfinished PENDING/SUBMITTED crawl is a technical blocker, never a CWX gap,
    so CWX fixtures must settle the crawl work explicitly.
    """
    for index, crawl in enumerate(crawls):
        _complete_no_result_crawl(store, tmp_path, crawl, index=index)


def _exception_from_build(store, built):
    """Exception covering exactly the artifact's authoritative missing identities."""
    ids = list(built.missing_record_ids)
    records = []
    for record_id in ids:
        document, sku, url = record_id.split("|", 2)
        records.append(
            {
                "record_id": record_id,
                "document_id": document,
                "sku_id": sku,
                "ext_url": url,
                "reason_code": "PREWARM_FAILED_LINK",
            }
        )
    sha = missing_price_records_sha256(records)
    return MissingPriceException(
        approved_by="业务审批-张三",
        approved_at="2026-12-09T21:00:00+08:00",
        reason="业务批准:该批缺价行由补采失败链接造成,允许以例外发布",
        frozen_snapshot_id=int(built.frozen_snapshot_id),
        business_date=DATE,
        max_missing_price_rows=len(records),
        records=tuple(records),
        manifest_sha256=sha,
    )


def _metrics(store) -> dict:
    return json.loads(store.get_run(DATE)["metrics_json"] or "{}")


def _crawl_has_valid_price(crawl) -> bool:
    try:
        result = json.loads(str(crawl.get("result_json") or "{}"))
    except (TypeError, ValueError):
        return False
    return isinstance(result, dict) and valid_page_price_result(result)


def _failed_link_row(index):
    return {
        "mall": "comix",
        "mall_name": "齐心商城",
        "original_url": f"https://comix.example/failed-{index}",
        "document_id": f"DOC-FAILED-{index}",
        "document_ids": [f"DOC-FAILED-{index}"],
        "reason": "终端失败",
        "last_task_name": f"task-{index}",
        "last_time": f"{DATE}T10:00:00+00:00",
        "job_state": "MANUAL_REQUIRED",
        "remote_job_id": 1000 + index,
        "candidate_id": 1000 + index,
        "redispatch_links_used": 1,
        "owning_day": DATE,
        "customer_evidence": {},
    }


def _exception_for_missing(store, *, approved_by="业务审批-张三", append_rows=()):
    """Build the WP6 operator exception covering exactly the current missing rows.

    Test helper only: production code never auto-generates an exception.  The
    same deterministic list is rebuilt on both the publish and retry attempts.
    """
    token = store.acquire_lease(DATE, "exception-probe", 60)
    try:
        run = store.get_run(DATE)
        snapshot_id = int(run["frozen_snapshot_id"])
        items = store.ordered_snapshot_items(snapshot_id)
        crawls = store.list_crawl_work(token)
    finally:
        store.release_lease(token)
    crawls_by_key = {}
    for crawl in crawls:
        key = (
            str(crawl["source_id"] or "").strip(),
            str(crawl["sku_id"] or "").strip(),
            str(crawl["exact_url"] or "").strip(),
        )
        crawls_by_key.setdefault(key, []).append(crawl)
    records = []
    for item in items:
        row = dict(item["row"])
        required = bool(
            row.get("__crawl_required", bool(str(row.get("extLink") or "").strip()))
        )
        if not required:
            continue
        key = (
            str(row.get("vCommodityId") or "").strip(),
            str(row.get("skuId") or "").strip(),
            str(row.get("extLink") or "").strip(),
        )
        if any(_crawl_has_valid_price(crawl) for crawl in crawls_by_key.get(key, [])):
            continue
        records.append(
            {
                "record_id": f"{key[0]}|{key[1]}|{key[2]}",
                "document_id": key[0],
                "sku_id": key[1],
                "ext_url": key[2],
                "reason_code": "PREWARM_FAILED_LINK",
            }
        )
    for failure in append_rows:
        records.append(
            {
                "record_id": f"{failure['document_id']}||{failure['original_url']}",
                "document_id": str(failure["document_id"]),
                "sku_id": "",
                "ext_url": str(failure["original_url"]),
                "reason_code": "PREWARM_FAILED_LINK",
            }
        )
    sha = missing_price_records_sha256(records)
    return MissingPriceException(
        approved_by=approved_by,
        approved_at="2026-12-09T21:00:00+08:00",
        reason="业务批准:该批缺价行由补采失败链接造成,允许以例外发布",
        frozen_snapshot_id=snapshot_id,
        business_date=DATE,
        max_missing_price_rows=len(records),
        records=tuple(records),
        manifest_sha256=sha,
    )


# Case 1: force finalize publishes through the WP6 evaluator.  A missing-price
# gap requires the operator exception (CWX); remote/unaccounted gaps are never
# tolerated, so the legacy "in-flight remote long tail" premise is invalid.
def test_force_finalize_publishes_formal_workbook_with_force_audit(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"
    exception = _exception_for_missing(store)

    publication = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=2,
        missing_price_exception=exception,
    )

    assert publication.already_finalized is False
    assert publication.state == "COMPLETE_WITH_EXCEPTIONS"
    assert publication.counts["missing_price_rows"] == 2
    assert publication.counts["remote_incomplete"] == 0
    assert publication.forced_incomplete_count == 2
    assert publication.remote_incomplete_job_count == 0
    assert publication.blocker_count == 2
    assert publication.exception_sha256 == f"sha256:{exception.manifest_sha256}"
    assert publication.materialization is not None
    assert publication.materialization.output_path == output.resolve()
    assert output.is_file()
    assert output.with_name(output.name + ".manifest.json").is_file()
    run = store.get_run(DATE)
    assert run["state"] == "FINALIZED"
    assert run["final_output_path"] == str(output.resolve())
    assert run["final_manifest_hash"] == publication.materialization.manifest_sha256
    metrics = _metrics(store)
    assert {key: metrics[key] for key in (
        "finalized_rows", "final_missing_page_price_rows",
        "final_frozen_missing_page_price_rows", "final_failed_customer_link_rows",
        "final_appended_failed_customer_link_rows", "final_page_price_required_rows",
    )} == {
        "finalized_rows": 2,
        "final_missing_page_price_rows": 2,
        "final_frozen_missing_page_price_rows": 2,
        "final_failed_customer_link_rows": 0,
        "final_appended_failed_customer_link_rows": 0,
        "final_page_price_required_rows": 2,
    }
    assert metrics["force_finalize"] is True
    assert metrics["forced"] is True
    assert metrics["final_state"] == "COMPLETE_WITH_EXCEPTIONS"
    assert metrics["completeness"]["state"] == "COMPLETE_WITH_EXCEPTIONS"
    assert metrics["completeness"]["counts"]["missing_price_rows"] == 2
    assert metrics["completeness"]["counts"]["remote_incomplete"] == 0
    assert metrics["completeness"]["exception"]["record_count"] == 2
    assert metrics["completeness"]["counts_snapshot_id"] == run["frozen_snapshot_id"]
    assert metrics["forced_incomplete_count"] == 2
    assert metrics["forced_incomplete_item_count"] == 2
    assert metrics["remote_incomplete_job_count"] == 0
    assert metrics["blocker_count"] == 2
    assert metrics["force_finalize_max_incomplete"] == 2
    assert metrics["force_finalize_actual_incomplete"] == 2
    assert metrics["force_finalize_at"]
    assert metrics["frozen_snapshot_id"] == run["frozen_snapshot_id"]
    assert metrics["frozen_row_count"] == 2
    assert metrics["force_finalize_incomplete_tasks"] == []
    manifest = json.loads(
        output.with_name(output.name + ".manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["schema_version"] == 2
    assert manifest["completeness"]["state"] == "COMPLETE_WITH_EXCEPTIONS"


def test_force_publish_then_final_commit_failure_recovers_without_rewriting(tmp_path, monkeypatch):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"
    exception = _exception_for_missing(store)

    def crash(*_args, **_kwargs):
        raise SystemExit("injected force final DB failure")

    monkeypatch.setattr(store, "update_daily_metrics", crash)
    monkeypatch.setattr(store, "commit_finalization", crash, raising=False)
    with pytest.raises(SystemExit, match="injected force final DB failure"):
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=2,
            expected_missing_page_price_rows=2,
            missing_price_exception=exception,
        )
    published = output.read_bytes()
    manifest_path = output.with_name(output.name + ".manifest.json")
    manifest = manifest_path.read_bytes()
    interrupted = store.get_run(DATE)
    assert interrupted["state"] == "FINALIZING"
    assert interrupted["final_manifest_hash"] is None
    assert "forced" not in _metrics(store)
    assert "final_missing_page_price_rows" not in _metrics(store)

    monkeypatch.undo()
    recovered = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=2,
        expected_missing_page_price_rows=2,
        missing_price_exception=exception,
    )
    assert recovered.already_finalized is False
    assert recovered.materialization is not None and recovered.materialization.reused is True
    assert output.read_bytes() == published
    assert manifest_path.read_bytes() == manifest
    assert store.get_run(DATE)["state"] == "FINALIZED"
    assert _metrics(store)["final_state"] == "COMPLETE_WITH_EXCEPTIONS"


def test_force_retry_after_evidence_drift_blocks_without_rewriting(tmp_path, monkeypatch):
    """WP6 I-4/T16: idempotent retry may only re-commit the intent's evidence.

    The old test asserted that drifted evidence was committed under the published
    metrics; the state machine now fail-closes with
    FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT instead.
    """
    failures = []
    monkeypatch.setattr(
        "app.services.customer_prewarm_lifecycle.failed_customer_link_rows",
        lambda *_args, **_kwargs: list(failures),
    )
    store, _snapshot, crawls = _seed_force(tmp_path)
    for crawl in crawls:
        _complete_crawl(store, crawl, "9.5")
    failures.extend([_failed_link_row(0), _failed_link_row(1)])
    exception = _exception_for_missing(store, append_rows=list(failures))
    output = tmp_path / "formal.xlsx"

    original_commit = store.commit_finalization

    def crash(*_args, **_kwargs):
        raise SystemExit("injected final DB failure")

    store.commit_finalization = crash
    with pytest.raises(SystemExit):
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=2,
            expected_missing_page_price_rows=2,
            missing_price_exception=exception,
        )
    store.commit_finalization = original_commit
    published = output.read_bytes()
    # Evidence drifts: a third appended failed-link row appears, so the rebuilt
    # missing count (3) no longer equals the published intent (2).
    failures.append(_failed_link_row(2))
    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=2,
            expected_missing_page_price_rows=2,
            missing_price_exception=exception,
        )
    assert excinfo.value.reason_code == "FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT"
    assert store.get_run(DATE)["state"] == "FINALIZING"
    assert output.read_bytes() == published


# Business example (WP6 change): an in-flight remote job is a frozen-count gap
# and can NEVER be excused, even when the missing-price rows are covered by an
# operator exception.  The old test asserted force published 10 missing rows +
# 1 in-flight job; that is exactly the "silently accepted gap" WP6 forbids.
def test_force_finalize_item_budget_is_not_consumed_by_remote_jobs(tmp_path):
    rows = [_row(f"v-{index}", f"sku-{index}", f"https://shop.example/item-{index}") for index in range(1, 11)]
    store, _snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _link_inflight_job(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"
    exception = _exception_for_missing(store)

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
            missing_price_exception=exception,
        )

    assert excinfo.value.reason_code == "REMOTE_INCOMPLETE_LIMIT_EXCEEDED"
    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert store.get_run(DATE)["state"] != "FINALIZED"
    assert not output.exists()


# Case 2: missing-price rows above the threshold must be refused without an
# operator exception (remote gaps are separately never excusable).
def test_force_finalize_rejects_when_incomplete_exceeds_max(tmp_path):
    rows = [_row(f"v-{index}", f"sku-{index}", f"https://shop.example/item-{index}") for index in range(1, 12)]
    store, _snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _settle_no_result(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_INCOMPLETE_LIMIT_EXCEEDED"
    assert excinfo.value.reason_code == "MISSING_PRICE_THRESHOLD_EXCEEDED"
    assert excinfo.value.readiness is not None
    assert excinfo.value.readiness.missing_page_price_rows == 11
    assert excinfo.value.readiness.remote_awaiting_remote == 0
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


# Case 3: a single model_terminal blocker must never be tolerated.
def test_force_finalize_rejects_model_terminal(tmp_path):
    store, snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    token = store.acquire_lease(DATE, "break-model", 60)
    item = store.ordered_snapshot_items(snapshot["id"])[0]
    model = next(
        row for row in store.list_stage_work(token, stage="MODEL")
        if row["audit_item_id"] == item["id"]
    )
    store.ensure_stage_work(token, item["id"], "MODEL", model["fingerprint"] + "-changed")
    assert store.claim_stage_work(token, model["id"], max_attempts=1, max_elapsed_seconds=1) is not None
    store.fail_stage_work(
        token, model["id"], elapsed_seconds=2, error="ModelTerminalError",
        retryable=False, max_attempts=1, max_elapsed_seconds=1,
    )
    store.release_lease(token)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.model_terminal == 1
    assert not output.exists()


# Case 4: remote_unknown (SUBMIT_UNKNOWN) must be refused.
def test_force_finalize_rejects_remote_unknown(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    job = _link_inflight_job(store, tmp_path, crawls)
    token = store.acquire_lease(DATE, "unknown", 60)
    store.mark_submit_unknown(token, int(job["id"]), "submit dispatch interrupted")
    store.release_lease(token)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.remote_submit_unknown == 1
    assert not output.exists()


# Case 5: remote MANUAL_REQUIRED must be refused.
def test_force_finalize_rejects_remote_manual(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    job = _link_inflight_job(store, tmp_path, crawls)
    token = store.acquire_lease(DATE, "manual", 60)
    store.mark_remote_manual(token, int(job["id"]), "remote task requires manual intervention")
    store.release_lease(token)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.remote_manual == 1
    assert not output.exists()


def test_operator_force_closeout_never_excuses_remote_manual(tmp_path):
    """WP6 change: a missing-price exception can never cover a remote gap, so
    the old "accept remote manual" force path is now a hard refusal."""
    store, _snapshot, crawls = _seed_force(tmp_path)
    job = _link_inflight_job(store, tmp_path, crawls)
    token = store.acquire_lease(DATE, "manual", 60)
    store.mark_remote_manual(token, int(job["id"]), "remote task requires manual intervention")
    store.release_lease(token)
    output = tmp_path / "formal.xlsx"
    exception = _exception_for_missing(store)

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "finalize.lock"),
            DATE,
            output,
            max_incomplete=20,
            accept_unresolved_crawl=True,
            expected_missing_page_price_rows=2,
            missing_price_exception=exception,
        )

    assert excinfo.value.reason_code == "UNRESOLVED_REMOTE_TASKS_LIMIT_EXCEEDED"
    assert excinfo.value.readiness.remote_manual == 1
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


def test_operator_force_closeout_rejects_stale_missing_price_count(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "finalize.lock"),
            DATE,
            output,
            max_incomplete=20,
            accept_unresolved_crawl=True,
            expected_missing_page_price_rows=1,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_STALE_MISSING_PRICE_COUNT"
    assert excinfo.value.readiness.missing_page_price_rows == 2
    assert not output.exists()


def test_operator_force_closeout_counts_no_result_and_unresolved_rows_but_not_zero_price(tmp_path):
    rows = [
        _row("v-ok", "sku-ok", "https://shop.example/ok"),
        _row("v-zero", "sku-zero", "https://shop.example/zero"),
        _row("v-none", "sku-none", "https://shop.example/none"),
        _row("v-manual", "sku-manual", "https://shop.example/manual"),
    ]
    store, _snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _complete_crawl(store, crawls[0], "9.5")
    token = store.acquire_lease(DATE, "zero", 60)
    store.complete_crawl_work(token, crawls[1]["id"], {
        "page_price_value": "0",
        "page_price_status": "PRICE_IS_ZERO",
        "page_price_source": "招商局",
    })
    store.release_lease(token)
    _complete_no_result_crawl(store, tmp_path, crawls[2], index=2)
    job = _link_inflight_job(store, tmp_path, [crawls[3]], index=3)
    token = store.acquire_lease(DATE, "manual", 60)
    store.mark_remote_manual(token, int(job["id"]), "manual")
    store.release_lease(token)

    token = store.acquire_lease(DATE, "inspect", 60)
    built = build_frozen_audit_artifact(
        store, token, output_identity="inspect", tolerate_pending=True,
    )
    store.release_lease(token)

    assert built.readiness.page_price_required_rows == 4
    assert built.readiness.missing_page_price_rows == 2


def test_operator_force_closeout_rejects_more_than_twenty_missing_price_rows(tmp_path):
    rows = [
        _row(f"v-{index}", f"sku-{index}", f"https://shop.example/{index}")
        for index in range(21)
    ]
    store, _snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _settle_no_result(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "finalize.lock"),
            DATE,
            output,
            max_incomplete=20,
            accept_unresolved_crawl=True,
            expected_missing_page_price_rows=21,
        )

    assert excinfo.value.error_type == "MISSING_PRICE_LIMIT_EXCEEDED"
    assert excinfo.value.reason_code == "MISSING_PRICE_THRESHOLD_EXCEEDED"
    assert excinfo.value.readiness.missing_page_price_rows == 21
    assert not output.exists()


def test_force_closeout_limit_uses_failed_link_projection(tmp_path, monkeypatch):
    rows = [
        _row(f"v-{index}", f"sku-{index}", f"https://shop.example/{index}")
        for index in range(7)
    ]
    store, _snapshot, crawls = _seed_force(tmp_path, rows=rows)
    for index, crawl in enumerate(crawls):
        _complete_no_result_crawl(store, tmp_path, crawl, index=index)
    failures = [
        {
            "mall": "comix",
            "mall_name": "齐心商城",
            "original_url": f"https://comix.example/failed-{index}",
            "document_id": f"DOC-FAILED-{index}",
            "document_ids": [f"DOC-FAILED-{index}"],
            "reason": "终端失败",
            "last_task_name": f"task-{index}",
            "last_time": f"{DATE}T10:00:00+00:00",
            "job_state": "MANUAL_REQUIRED",
            "remote_job_id": 1000 + index,
            "candidate_id": 1000 + index,
            "redispatch_links_used": 1,
            "owning_day": DATE,
            "customer_evidence": {},
        }
        for index in range(14)
    ]
    monkeypatch.setattr(
        "app.services.customer_prewarm_lifecycle.failed_customer_link_rows",
        lambda *_args, **_kwargs: failures,
    )
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "projection-limit.lock"),
            DATE,
            output,
            max_incomplete=20,
            accept_unresolved_crawl=True,
        )

    assert excinfo.value.error_type == "MISSING_PRICE_LIMIT_EXCEEDED"
    assert excinfo.value.readiness is not None
    assert excinfo.value.readiness.frozen_missing_page_price_rows == 7
    assert excinfo.value.readiness.failed_customer_link_rows == 14
    assert excinfo.value.readiness.missing_page_price_rows == 21
    assert not output.exists()


# Case 6: crawl-level SUBMIT_UNKNOWN must be refused.
def test_force_finalize_rejects_crawl_submit_unknown(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    job = _link_inflight_job(store, tmp_path, crawls, crawl_state=None)
    token = store.acquire_lease(DATE, "crawl-unknown", 60)
    store.advance_crawl_work_for_job(token, int(job["id"]), "SUBMIT_UNKNOWN")
    store.release_lease(token)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.crawl_submit_unknown == 2
    assert not output.exists()


# Case 7: no frozen snapshot yet must be refused outright.
def test_force_finalize_requires_frozen_snapshot(tmp_path):
    store, _snapshot, _crawls = _seed_force(tmp_path, freeze=False)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_NOT_FROZEN"
    assert not output.exists()


# Case 8: an active production writer must be refused.
def test_force_finalize_rejects_while_production_writer_active(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"
    busy = ProcessLock(tmp_path / "finalize.lock")
    busy.acquire(owner={"command": "closeout"})

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_PRODUCTION_WRITER_ACTIVE"
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"
    busy.release()


# Case 9: rerunning the identical command must be idempotent (CWX durable state).
def test_force_finalize_is_idempotent_after_success(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    output = tmp_path / "formal.xlsx"
    exception = _exception_for_missing(store)
    first = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        missing_price_exception=exception,
    )
    published = output.read_bytes()
    metrics_before = store.get_run(DATE)["metrics_json"]

    second = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        missing_price_exception=exception,
    )

    assert second.already_finalized is True
    assert second.forced is True
    assert second.state == "COMPLETE_WITH_EXCEPTIONS"
    assert second.forced_incomplete_count == 2
    assert second.remote_incomplete_job_count == 0
    assert second.blocker_count == 2
    assert second.exception_sha256 == f"sha256:{exception.manifest_sha256}"
    assert second.frozen_snapshot_id == first.frozen_snapshot_id
    assert second.output_path == output.resolve()
    assert output.read_bytes() == published
    assert store.get_run(DATE)["metrics_json"] == metrics_before


# Case 10: every frozen row stays in the workbook; unfinished rows keep the
# existing "no crawl result" semantics instead of fabricated prices.
def test_force_finalize_workbook_covers_whole_frozen_snapshot(tmp_path):
    rows = [
        _row("v-1", "sku-1", "https://shop.example/one"),
        _row("v-2", "sku-2", "https://shop.example/two"),
        _row("v-3", "sku-3", "https://shop.example/three"),
        _row("v-4", "sku-4", "https://shop.example/four"),
    ]
    store, _snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _complete_crawl(store, crawls[0], "9.5")
    _complete_no_result_crawl(store, tmp_path, crawls[1], index=1)
    _complete_no_result_crawl(store, tmp_path, crawls[2], index=2)
    _complete_no_result_crawl(store, tmp_path, crawls[3], index=3)
    output = tmp_path / "formal.xlsx"
    exception = _exception_for_missing(store)

    publication = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        missing_price_exception=exception,
    )

    assert publication.state == "COMPLETE_WITH_EXCEPTIONS"
    assert publication.forced_incomplete_count == 3  # v-2 NO_RESULT + 2 pending rows
    assert publication.remote_incomplete_job_count == 0
    assert publication.blocker_count == 3
    workbook = load_workbook(output, read_only=True, data_only=True)
    try:
        sheet = workbook["record_results"]
        matrix = list(sheet.iter_rows(values_only=True))
    finally:
        workbook.close()
    headers = [str(value) for value in matrix[0]]
    data_rows = matrix[1:]
    assert len(data_rows) == 4  # the workbook still covers the entire frozen snapshot
    v_index = next(index for index, header in enumerate(headers) if header in {"vCommodityId", "SaaS商品ID"})
    assert [row[v_index] for row in data_rows] == ["v-1", "v-2", "v-3", "v-4"]
    price_index = headers.index("爬取页面价格")
    status_index = headers.index("页面价格状态")
    assert str(data_rows[0][price_index]).strip() == "9.5"
    assert data_rows[0][status_index] == "成功"
    assert not data_rows[1][price_index]  # NO_RESULT keeps its blank price
    assert data_rows[1][status_index] == "无采集结果"
    for pending_row in data_rows[2:]:
        assert not pending_row[price_index]  # no fabricated price
        assert pending_row[status_index] in {"待爬取", "招商局处理", "无采集结果"}


# Section 9: late evidence after force finalize must not rewrite the published final.
def test_late_remote_completion_never_rewrites_published_final(tmp_path, monkeypatch):
    failures = []
    monkeypatch.setattr(
        "app.services.customer_prewarm_lifecycle.failed_customer_link_rows",
        lambda *_args, **_kwargs: list(failures),
    )
    store, _snapshot, crawls = _seed_force(tmp_path)
    for crawl in crawls:
        _complete_crawl(store, crawl, "9.5")
    output = tmp_path / "formal.xlsx"
    materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
    )
    assert _metrics(store)["final_state"] == "COMPLETE"
    published = output.read_bytes()
    committed_metrics = _metrics(store)

    # A late failed-link evidence row appears after the publication; the frozen
    # final (workbook, metrics, state) must stay byte-identical.
    failures.append(_failed_link_row(0))
    replayed = materialize_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output,
    )
    assert replayed.materialization is not None and replayed.materialization.reused is True
    assert output.read_bytes() == published
    assert _metrics(store) == committed_metrics
    rerun = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
    )
    assert rerun.already_finalized is True
    assert rerun.state == "COMPLETE"
    assert output.read_bytes() == published

    replayed = materialize_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output,
    )
    assert replayed.materialization is not None and replayed.materialization.reused is True
    assert replayed.readiness.missing_page_price_rows == committed_metrics["final_missing_page_price_rows"]
    assert output.read_bytes() == published
    assert _metrics(store) == committed_metrics
    rerun = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
    )
    assert rerun.already_finalized is True
    assert output.read_bytes() == published


# Ordinary finalize keeps refusing a day that only force-finalize may publish.
def test_ordinary_finalize_still_blocks_the_same_snapshot(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    token = store.acquire_lease(DATE, "readiness", 60)
    built = build_frozen_audit_artifact(store, token, output_identity=f"daily-final-{DATE.replace('-', '')}")
    store.release_lease(token)

    assert built.readiness.ready is False  # unchanged ordinary finalize semantics
    assert built.readiness.crawl_pending == 2
    assert built.readiness.remote_pending == 1
    assert built.artifact is None


# ---- Customer-price gates (plan §6, matrix D force half) -------------------


def _rework_detail(store, item_id, *, result=None, error=None):
    """Replace one DETAIL row's durable evidence with a new outcome."""
    token = store.acquire_lease(DATE, "rework-detail", 60)
    detail = next(
        row for row in store.list_stage_work(token, stage="DETAIL")
        if row["audit_item_id"] == item_id
    )
    detail = store.ensure_stage_work(
        token, item_id, "DETAIL", str(detail["fingerprint"]) + "-rework"
    )
    claimed = store.claim_stage_work(
        token, detail["id"], max_attempts=1, max_elapsed_seconds=300
    )
    assert claimed is not None
    if error is not None:
        store.fail_stage_work(
            token, detail["id"], elapsed_seconds=1, error=error, retryable=True,
            max_attempts=1, max_elapsed_seconds=1,
        )
    else:
        store.complete_stage_work(token, detail["id"], result)
    store.release_lease(token)


def _proven_absent_result(status):
    return {
        "customerPrice": None,
        "customerPriceStatus": status,
        "customerPriceSource": "",
        "customerPriceWarning": "authoritative customer export has no such document",
        "customerPriceEvidence": "",
    }


@pytest.mark.parametrize(
    ("rework", "expected_blocker", "expected_count"),
    [
        (
            {"error": "customerPriceStatus=NOT_FOUND；详情接口未返回有效参考价"},
            "customer_price_missing",
            1,
        ),
        (
            {"error": "TimeoutError"},
            "customer_price_failed",
            1,
        ),
        (
            {"result": {**_proven_absent_result("DETAIL_REQUEST_FAILED"), "customerPriceWarning": "rspCode=500"}},
            "customer_price_failed",
            1,
        ),
        (
            {"result": {
                "customerPrice": "0",
                "customerPriceStatus": "FOUND",
                "customerPriceSource": "DETAIL_REFERENCE_INFOS",
                "customerPriceWarning": "",
                "customerPriceEvidence": "参考价1=0",
            }},
            "customer_price_invalid",
            1,
        ),
    ],
)
def test_force_finalize_never_tolerates_unresolved_customer_price(
    tmp_path, rework, expected_blocker, expected_count
):
    store, snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    item = store.ordered_snapshot_items(snapshot["id"])[0]
    _rework_detail(store, item["id"], **rework)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert getattr(excinfo.value.readiness, expected_blocker) == expected_count
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


@pytest.mark.parametrize("status", ["CUSTOMER_NOT_FOUND", "LOOKUP_FAILED"])
def test_force_finalize_tolerates_customer_absent_skip(tmp_path, status):
    """2026-09-11 business authorization (rewritten from the round-2
    never-tolerate ruling): the round's authoritative customer query succeeded
    and the documentId is absent — a non-blocking skip, so an otherwise clean
    day with only customer-absent rows force-finalizes (and would ordinary-
    finalize too).  LOOKUP_FAILED is the legacy spelling of the same outcome."""
    store, snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    for item in store.ordered_snapshot_items(snapshot["id"]):
        _rework_detail(store, item["id"], result=_proven_absent_result(status))
    output = tmp_path / "formal.xlsx"

    publication = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
    )

    assert publication.readiness.customer_absent_skipped == 2
    assert publication.readiness.customer_price_missing == 0
    assert publication.forced is True
    assert output.exists()
    assert store.get_run(DATE)["state"] == "FINALIZED"


def test_force_finalize_still_rejects_contradictory_price_evidence(tmp_path):
    """Companion guard: customer-absent rows never unlock other blockers —
    a contradictory INVALID price still blocks force-finalize."""
    store, snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    for item in store.ordered_snapshot_items(snapshot["id"]):
        _rework_detail(store, item["id"], result={
            "customerPrice": "0",
            "customerPriceStatus": "FOUND",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
            "customerPriceWarning": "",
            "customerPriceEvidence": "参考价1=0",
        })
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=10,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.customer_price_invalid == 2
    assert excinfo.value.readiness.customer_absent_skipped == 0
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


def test_force_finalize_mixed_ready_and_customer_absent_day_publishes(tmp_path):
    """Mixed day (slice T10): 100 READY rows + 3 customer-absent skip rows.
    The absent rows are a non-blocking skip, so the day force-finalizes
    (with the ordinary remote long tail tolerated) and the skip rows never
    appear as blockers."""
    rows = [_row(f"v-{i}", f"sku-{i}", f"https://shop.example/{i}") for i in range(100)]
    rows += [
        _row(f"v-absent-{i}", f"sku-absent-{i}", f"https://shop.example/absent-{i}")
        for i in range(3)
    ]
    store, snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _settle_no_result(store, tmp_path, crawls)
    for item in store.ordered_snapshot_items(snapshot["id"]):
        if str(item["row"]["vCommodityId"]).startswith("v-absent-"):
            _rework_detail(store, item["id"], result=_proven_absent_result("CUSTOMER_NOT_FOUND"))
    output = tmp_path / "formal.xlsx"
    token = store.acquire_lease(DATE, "prebuild", 60)
    try:
        built = build_frozen_audit_artifact(
            store, token, output_identity="prebuild", tolerate_pending=True,
            include_failed_customer_links=True,
        )
    finally:
        store.release_lease(token)
    exception = _exception_from_build(store, built)

    publication = materialize_forced_frozen_daily_run(
        store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=103,
        missing_price_exception=exception,
    )

    assert publication.readiness.customer_absent_skipped == 3
    assert publication.readiness.customer_price_missing == 0
    assert publication.readiness.customer_price_failed == 0
    assert publication.readiness.customer_price_invalid == 0
    assert publication.state == "COMPLETE_WITH_EXCEPTIONS"
    assert output.exists()
    assert store.get_run(DATE)["state"] == "FINALIZED"


def test_force_finalize_mixed_day_with_detail_request_failure_stays_blocked(tmp_path):
    """Mixed day (slice T11): customer-absent skips never unlock technical
    failures — one DETAIL_REQUEST_FAILED row keeps the day
    FORCE_FINALIZE_BLOCKED."""
    rows = [_row(f"v-{i}", f"sku-{i}", f"https://shop.example/{i}") for i in range(100)]
    rows += [
        _row(f"v-absent-{i}", f"sku-absent-{i}", f"https://shop.example/absent-{i}")
        for i in range(3)
    ]
    store, snapshot, crawls = _seed_force(tmp_path, rows=rows)
    _link_inflight_job(store, tmp_path, crawls)
    items = store.ordered_snapshot_items(snapshot["id"])
    for item in items:
        if str(item["row"]["vCommodityId"]).startswith("v-absent-"):
            _rework_detail(store, item["id"], result=_proven_absent_result("CUSTOMER_NOT_FOUND"))
    _rework_detail(
        store,
        items[0]["id"],
        error="customerPriceStatus=DETAIL_REQUEST_FAILED；rspCode=500",
    )
    output = tmp_path / "formal.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output, max_incomplete=103,
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness.customer_price_failed == 1
    assert excinfo.value.readiness.customer_absent_skipped == 3
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


# CLI wiring: missing-price gap requires the operator exception file.
def test_cli_force_finalize_outputs_json_and_exit_zero(tmp_path, capsys):
    from scripts.incremental_price_audit import main

    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    exception_path = tmp_path / "missing_price_exception.json"
    exception_path.write_text(
        json.dumps(exception.as_dict(), ensure_ascii=False), encoding="utf-8"
    )

    code = main([
        "force-finalize",
        "--business-date", DATE,
        "--runtime-root", str(tmp_path / "runtime"),
        "--max-incomplete", "10",
        "--missing-price-exception", str(exception_path),
        "--expected-exception-sha256", exception.manifest_sha256,
        "--expected-exception-count", str(len(exception.records)),
    ])

    assert code == 0
    # Degraded optional configuration (e.g. the price-index category workbook is
    # absent on a CI runner) is reported on stdout before the JSON payload.  The
    # CLI contract is the final JSON object; parse that rather than requiring
    # stdout to contain nothing else.
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    payload = json.loads(lines[-1])
    assert payload["business_date"] == DATE
    assert payload["outcome"] == "FORCE_FINALIZED"
    assert payload["state"] == "COMPLETE_WITH_EXCEPTIONS"
    assert payload["counts"]["missing_price_rows"] == 2
    assert payload["counts"]["remote_incomplete"] == 0
    assert payload["exception_sha256"] == f"sha256:{exception.manifest_sha256}"
    assert payload["frozen_snapshot_id"] == store.get_run(DATE)["frozen_snapshot_id"]
    assert payload["frozen_row_count"] == 2
    assert payload["forced_incomplete_count"] == 2
    assert payload["remote_incomplete_job_count"] == 0
    assert payload["blocker_count"] == 2
    assert payload["manifest_recorded"] is True
    assert payload["finalized"] is True
    assert Path(payload["output_path"]).is_file()


def test_cli_force_finalize_failure_reports_error_type_and_exit_two(tmp_path, capsys):
    from scripts.incremental_price_audit import main

    _seed_force(tmp_path, freeze=False)

    code = main([
        "force-finalize",
        "--business-date", DATE,
        "--runtime-root", str(tmp_path / "runtime"),
        "--max-incomplete", "10",
    ])

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_type"] == "FORCE_FINALIZE_NOT_FROZEN"


# Production-writer mutual exclusion, direction 1: while force-finalize is
# inside its critical section, a real closeout must be refused entry.
def test_closeout_cannot_enter_while_force_finalize_holds_production_lock(tmp_path, monkeypatch):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    runtime_root = tmp_path / "runtime"
    lock_path = runtime_root / DATE / "incremental_price_audit.lock"
    original_materialize = LegacyWorkbookMaterializer.materialize
    probe: dict = {}

    def probing_materialize(self, artifact, output_path, *, completeness=None):
        # Runs inside force-finalize's critical section: readiness is already
        # validated, the final writer is about to publish.  A closeout arriving
        # now must hit the production writer lock and be refused entry.
        result = run_runtime_command("closeout", business_date=DATE, runtime_root=runtime_root)
        probe["outcome"] = result.tick.outcome
        probe["lock_conflict"] = result.lock_conflict
        return original_materialize(self, artifact, output_path, completeness=completeness)

    monkeypatch.setattr(LegacyWorkbookMaterializer, "materialize", probing_materialize)
    publication = materialize_forced_frozen_daily_run(
        store, ProcessLock(lock_path), DATE, runtime_root / DATE / "formal.xlsx", max_incomplete=10,
        missing_price_exception=exception,
    )

    assert publication.forced is True
    assert probe["outcome"] == "ALREADY_RUNNING"
    assert probe["lock_conflict"] is not None
    assert probe["lock_conflict"]["requested"] == "closeout"
    assert store.get_run(DATE)["state"] == "FINALIZED"


# Production-writer mutual exclusion, direction 2: while a closeout owns the
# same per-day production writer lock, force-finalize must refuse to run.
def test_force_finalize_refused_while_closeout_holds_production_lock(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    runtime_root = tmp_path / "runtime"
    closeout_lock = ProcessLock(runtime_root / DATE / "incremental_price_audit.lock")
    closeout_lock.acquire(owner={
        "business_date": DATE,
        "pid": os.getpid(),
        "command": "closeout",
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "invocation": "scheduler",
    })

    result = run_force_finalize_command(
        business_date=DATE, runtime_root=runtime_root, max_incomplete=10,
    )

    assert result["outcome"] == "FORCE_FINALIZE_PRODUCTION_WRITER_ACTIVE"
    assert result["error_type"] == "FORCE_FINALIZE_PRODUCTION_WRITER_ACTIVE"
    assert store.get_run(DATE)["state"] != "FINALIZED"
    assert not (runtime_root / DATE / "saas_audit_final_20260824.xlsx").exists()
    closeout_lock.release()


# Status semantics after a forced finalize: durable crawl/remote work keeps its
# real in-flight states, but status reports the day as forced-finalized and
# never prompts rerunning finalize or delivering the day again.
def test_status_after_forced_finalize_reports_done_without_rerun_prompts(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    runtime_root = tmp_path / "runtime"
    result = run_force_finalize_command(
        business_date=DATE, runtime_root=runtime_root, max_incomplete=10,
        missing_price_exception=exception,
    )
    assert result["outcome"] == "FORCE_FINALIZED"
    assert result["state"] == "COMPLETE_WITH_EXCEPTIONS"

    status = collect_runtime_status(business_date=DATE, runtime_root=runtime_root)

    assert status["state"] == "FINALIZED"
    assert status["final"]["finalized"] is True
    assert status["final"]["forced"] is True
    assert status["final"]["state"] == "COMPLETE_WITH_EXCEPTIONS"
    assert status["final"]["legacy"] is False
    assert status["final"]["completeness"]["counts"]["missing_price_rows"] == 2
    assert status["final"]["thresholds"]["max_missing_price_rows"] == 0
    assert status["final"]["exception"]["record_count"] == 2
    assert status["final"]["manifest_recorded"] is True
    assert status["final"]["output_exists"] is True
    assert status["final"]["output_path"].endswith("saas_audit_final_20260824.xlsx")
    # ...while next_actions no longer suggest any rerun/delivery work.
    assert status["next_actions"] == ["none; published with approved missing-price exceptions"]
