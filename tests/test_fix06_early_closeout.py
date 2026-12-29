"""Fix06 early closeout: shared projection, A/B/C masking, summary and distribution."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest
from openpyxl import load_workbook

from app.services import early_audit_export as early
from app.services.audit_deliveries import (
    latest_early_closeout_delivery,
    load_delivery_bytes,
    verify_early_closeout_delivery,
)
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import (
    TITLE_MATCH_PROMPT_VERSION,
    TITLE_MATCH_SCHEMA_VERSION,
    _configured_model_name,
    runtime_paths,
)
from app.services.saas_audit_core import (
    crawl_fingerprint,
    detail_fingerprint,
    model_fingerprint,
)
from scripts.audit_saas_excel_file import (
    RESULT_APPENDED_COLUMNS,
    SAAS_PENDING_HEADERS,
    _display_header,
)


DAY = "2026-12-21"
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _evidence(count: int) -> dict:
    return {
        "source_label": "incremental-runtime",
        "saas_count": count,
        "customer_count": count,
        "saas_content_digest": "a" * 64,
        "customer_content_digest": "b" * 64,
        "snapshot_observation_provable": True,
        "unverifiable_total": True,
        "consistency_basis": "count+page_payload_digest+boundary_overlap",
        "pages": [
            {"side": "saas", "page": 1, "row_count": count, "count": count, "payload_digest": "s" * 64},
            {"side": "customer", "page": 1, "row_count": count, "count": count, "payload_digest": "c" * 64},
        ],
    }


def _row(
    idx: int,
    *,
    document_id: str | None = None,
    title: str = "TITLE",
    price: str = "10",
    url: str | None = None,
    crawl: bool = False,
) -> dict:
    return {
        "vCommodityId": document_id or str(1000 + idx),
        "documentId": document_id or str(1000 + idx),
        "queryStr": "客户标题",
        "sassVCommodityName": "SaaS名称",
        "skuId": "SKU-" + str(idx),
        "skuName": title,
        "vendorName": "合成供应商",
        "shopName": "合成店铺",
        "price": price,
        "pageActualPrice": "",
        "extLink": url if url is not None else f"https://example.test/{idx}",
        "commentNum": 0,
        "createTime": "2026-12-20 10:00:00",
        "updateTime": "2026-12-21 10:00:00",
        "modelAuditResult": "1",
        "isMatch": "1",
        "__crawl_required": bool(crawl),
        **(
            {
                "__crawl_mall_key": "mall",
                "__crawl_backend_version": "legacy-v1",
            }
            if crawl
            else {}
        ),
    }


def _complete_stage(store, token, item_id: int, stage: str, result: dict, fingerprint: str | None = None) -> None:
    if fingerprint is None:
        row = json.loads(store.get_audit_item(item_id)["row_json"])
        if stage == "DETAIL":
            fingerprint = detail_fingerprint(row, DAY)
        else:
            fingerprint = model_fingerprint(
                row,
                _configured_model_name(),
                TITLE_MATCH_PROMPT_VERSION,
                TITLE_MATCH_SCHEMA_VERSION,
            )
    work = store.ensure_stage_work(token, item_id, stage, fingerprint)
    store.claim_stage_work(token, int(work["id"]), max_attempts=5, max_elapsed_seconds=100)
    store.complete_stage_work(token, int(work["id"]), result)


def _build_day(
    tmp_path: Path,
    rows: list[dict] | None = None,
    *,
    freeze: bool = True,
    crawl_prices: dict[str, str] | None = None,
    model_complete: bool = True,
) -> tuple[Path, DailyAuditStore, int]:
    root = tmp_path / "runtime"
    paths = runtime_paths(DAY, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DAY)
    token = store.acquire_lease(DAY, "fix06-test", 10000)
    rows = rows if rows is not None else [_row(1), _row(2)]
    snapshot = store.ingest_snapshot(
        token,
        rows,
        "2026-12-21T09:50:00+00:00",
        headers=SAAS_PENDING_HEADERS,
        customer_fingerprints=["customer-fp-%d" % index for index in range(len(rows))],
        evidence=_evidence(len(rows)),
    )["snapshot"]
    snapshot_id = int(snapshot["id"])
    seen_items: set[int] = set()
    for member in store.snapshot_members(snapshot_id):
        item_id = int(member["audit_item_id"])
        if item_id in seen_items:
            continue
        seen_items.add(item_id)
        item = store.ordered_snapshot_items(snapshot_id)
        audit_row = next(entry["row"] for entry in item if int(entry["id"]) == item_id)
        _complete_stage(
            store,
            token,
            item_id,
            "DETAIL",
            {"customerPrice": "20", "customerPriceStatus": "FOUND"},
        )
        if model_complete:
            _complete_stage(
                store,
                token,
                item_id,
                "MODEL",
                {"match_result": "SAME", "confidence": 0.95, "model_match": "exact", "reason": "一致"},
            )
        if audit_row.get("__crawl_required"):
            price = (crawl_prices or {}).get(str(audit_row.get("skuId")), "10")
            crawl_row = dict(audit_row)
            mall = str(crawl_row["__crawl_mall_key"])
            backend = str(crawl_row["__crawl_backend_version"])
            result = {
                "page_price_value": price,
                "page_price_status": "PRICE_IS_ZERO" if str(price) == "0" else "OK",
                "page_price_source": "合成采集",
            }
            crawl = store.ensure_crawl_work(
                token,
                mall,
                str(crawl_row["skuId"]),
                str(crawl_row["extLink"]),
                backend,
                crawl_fingerprint(crawl_row, mall, DAY, backend),
                source_id=str(crawl_row["vCommodityId"]),
            )
            store.complete_crawl_work(token, int(crawl["id"]), result)
    if freeze:
        store.freeze_snapshot(token, snapshot_id)
    store.release_lease(token)
    return root, store, snapshot_id


def _export(root: Path, key: str = "key-1", **kwargs):
    kwargs.setdefault("now", NOW)
    return early.create_early_closeout_export(
        business_date=DAY,
        runtime_root=root,
        idempotency_key=key,
        **kwargs,
    )


def _invalidate_model(store: DailyAuditStore, snapshot_id: int, ordinal: int) -> None:
    token = store.acquire_lease(DAY, "fix06-invalidate", 10000)
    try:
        item_id = int(store.ordered_snapshot_items(snapshot_id)[ordinal]["id"])
        for work in store.list_stage_work(token, stage="MODEL"):
            if int(work["audit_item_id"]) == item_id:
                store.invalidate_stage_work(token, int(work["id"]), reason="fix06 synthetic pending")
    finally:
        store.release_lease(token)


def _summary(workbook) -> dict:
    sheet = workbook["summary"]
    return {
        str(sheet.cell(1, column).value): sheet.cell(2, column).value
        for column in range(1, int(sheet.max_column) + 1)
    }


def test_early_export_uses_formal_record_results_only_and_verifies(tmp_path):
    root, _store, snapshot_id = _build_day(tmp_path)
    result = _export(root)
    assert result["delivery_kind"] == "early_closeout"
    assert result["attention"] == "临时提前出表"
    assert result["counts"] == {"A": 2, "B": 0, "C": 0, "total": 2}
    assert result["download_url"].startswith("/dashboard/api/deliveries/early/")
    assert not (runtime_paths(DAY, root).run_dir / "instant_exports").exists()
    verified = verify_early_closeout_delivery(
        result["export_id"], DAY, root, _include_private=True
    )
    assert verified["available"] and verified["kind"] == "early_closeout"
    workbook_path = Path(verified["_file_path"])
    assert _sha(workbook_path) == result["workbook_sha256"]
    workbook = load_workbook(workbook_path, data_only=False)
    try:
        assert workbook.sheetnames == ["summary", "record_results"]
        assert "_cnnc_file_identity" not in workbook.sheetnames
        assert "说明" not in workbook.sheetnames
        assert "当前结果" not in workbook.sheetnames
        headers = [workbook["record_results"].cell(1, column).value for column in range(1, workbook["record_results"].max_column + 1)]
        assert headers[-len(RESULT_APPENDED_COLUMNS):] == [
            _display_header(column) for column in RESULT_APPENDED_COLUMNS
        ]
        assert _summary(workbook)["总记录数"] == 2
    finally:
        workbook.close()
    data, verified_download = load_delivery_bytes("early", result["export_id"], DAY, root)
    assert data == workbook_path.read_bytes()
    assert verified_download["workbook_sha256"] == result["workbook_sha256"]
    latest = latest_early_closeout_delivery(DAY, root)
    assert latest["available"] and latest["delivery_id"] == result["export_id"]
    assert not (runtime_paths(DAY, root).run_dir / "formal_manifest.json").exists()


def test_early_export_idempotency_and_new_key_do_not_touch_legacy_root(tmp_path, monkeypatch):
    root, _store, _snapshot_id = _build_day(tmp_path)
    # An old-root-looking same raw key must never hit or be overwritten.
    old_root = runtime_paths(DAY, root).run_dir / "instant_exports"
    (old_root / "commits").mkdir(parents=True, exist_ok=True)
    (old_root / "commits" / ("exp_" + "a" * 32 + ".json")).write_text(
        json.dumps({"idempotency_key_sha256": hashlib.sha256(b"key-1").hexdigest()}),
        encoding="utf-8",
    )
    first = _export(root)
    replay = _export(root)
    assert replay["reused"] is True and replay["export_id"] == first["export_id"]
    second = _export(root, key="key-2")
    assert second["export_id"] != first["export_id"]
    old_names = {path.name for path in (old_root / "commits").iterdir()}
    assert old_names == {"exp_" + "a" * 32 + ".json"}


def test_c_rows_mask_only_appended_values_and_fills_preserving_base_text_and_links(tmp_path):
    rows = [
        _row(1, title="=1+1"),
        _row(2, title="=2+2"),
    ]
    root, store, snapshot_id = _build_day(tmp_path, rows)
    _invalidate_model(store, snapshot_id, 1)
    result = _export(root)
    assert result["counts"] == {"A": 1, "B": 0, "C": 1, "total": 2}
    verified = verify_early_closeout_delivery(result["export_id"], DAY, root, _include_private=True)
    workbook = load_workbook(verified["_file_path"], data_only=False)
    try:
        sheet = workbook["record_results"]
        base_count = len(SAAS_PENDING_HEADERS)
        # C row: base values survive (including literal '=' text and safe link),
        # while every appended column is empty and every fill is cleared.
        title_index = SAAS_PENDING_HEADERS.index("skuName") + 1
        link_index = SAAS_PENDING_HEADERS.index("extLink") + 1
        assert sheet.cell(3, title_index).value == "=2+2"
        assert sheet.cell(3, title_index).data_type == "f"
        assert sheet.cell(3, link_index).hyperlink is None
        assert sheet.cell(3, link_index).value == rows[1]["extLink"]
        assert all(
            sheet.cell(3, column).value is None
            for column in range(base_count + 1, sheet.max_column + 1)
        )
        assert all(
            str(sheet.cell(3, column).fill.fill_type or "").lower() in {"", "none"}
            for column in range(1, sheet.max_column + 1)
        )
        summary = _summary(workbook)
        assert summary["总记录数"] == 2
        assert summary["人工核查数量"] == 1
    finally:
        workbook.close()


def test_shared_projection_distribution_includes_qualified_c_page_prices_once(tmp_path):
    # Seven rows on one document.  The A-only median of [10, 10, 11, 12, 600]
    # makes 600 > 50x median (DOCUMENT_DISTRIBUTION_ANOMALY).  Two C rows with
    # valid current page price 100 move the median to 12 => exactly 50x, normal.
    rows = []
    A_prices = [10, 10, 11, 12, 600]
    for index, price in enumerate(A_prices, start=1):
        rows.append(
            _row(
                index,
                document_id="DOC-SAME",
                price="20",
                url=f"https://example.test/same-{index}",
                crawl=True,
            )
        )
    for index in (6, 7):
        rows.append(
            _row(
                index,
                document_id="DOC-SAME",
                price="20",
                url=f"https://example.test/same-{index}",
                crawl=True,
            )
        )
    prices = {f"SKU-{index}": str(price) for index, price in enumerate(A_prices, start=1)}
    prices.update({"SKU-6": "100", "SKU-7": "100"})
    root, store, snapshot_id = _build_day(tmp_path, rows, crawl_prices=prices)
    _invalidate_model(store, snapshot_id, 5)
    _invalidate_model(store, snapshot_id, 6)
    result = _export(root)
    assert result["counts"] == {"A": 5, "B": 0, "C": 2, "total": 7}
    verified = verify_early_closeout_delivery(result["export_id"], DAY, root, _include_private=True)
    workbook = load_workbook(verified["_file_path"], data_only=False)
    try:
        sheet = workbook["record_results"]
        headers = [sheet.cell(1, column).value for column in range(1, sheet.max_column + 1)]
        def col(raw):
            return headers.index(_display_header(raw)) + 1
        outlier_row = 2  # first row has page price 10, row 5 (600) is index 4 -> excel row 6
        # The high-price A row (600) is no longer a same-document anomaly.
        price_check_values = [
            str(sheet.cell(row, col("price_check")).value or "")
            for row in range(2, 7)
        ]
        assert all("同文档分布" not in value for value in price_check_values)
        assert all(
            "DOCUMENT_DISTRIBUTION" not in str(sheet.cell(row, col("evidence")).value or "")
            for row in range(2, 7)
        )
        # C rows' appended values were masked, despite contributing samples.
        for row in (7, 8):
            assert all(
                sheet.cell(row, col(raw)).value is None
                for raw in RESULT_APPENDED_COLUMNS
            )
        # A row 600 has page price 600 and retained the same-document conclusion
        # as computed once with A+C samples (no manual-review reason).
        assert str(sheet.cell(6, col("page_price_value")).value) == "600"
        assert "同文档分布" not in str(sheet.cell(6, col("reason")).value or "")
    finally:
        workbook.close()

    # Independent formal core: A-only would mark the high row anomalous; the
    # explicit A+C sample set gives the same non-anomalous conclusion as export.
    from app.services.closeout_projection import classify_projection_rows
    from app.services.read_only_audit_source import ReadOnlyAuditSource
    from app.workflows.work_01_saas_approval_json_audit import (
        audit_saas_approval_records,
        get_page_actual_price,
    )
    source = ReadOnlyAuditSource.capture(DAY, root)
    props = classify_projection_rows(
        source,
        business_date=DAY,
        run=source.run,
        snapshot=source.snapshot,
        headers=source.headers,
        evidence=source.evidence,
        matching_policy=early._resolve_early_policy(source.run, DAY),
        strict=False,
        early=True,
    )
    a_indices = [i for i, c in enumerate(props.classifications) if c.role == "A"]
    from app.services.closeout_projection import build_records
    records_a = build_records(
        [props.rows[i] for i in a_indices],
        [props.enriched[i] for i in a_indices],
    )
    precomputed = {}
    for record, row in zip(records_a, [props.rows[i] for i in a_indices]):
        precomputed[early._title_model_cache_key(record)] = props.model_results[
            early._projection_model_key(row)
        ]
    a_only = audit_saas_approval_records(
        records_a,
        use_model=True,
        use_link_audit=True,
        use_crawl_result=False,
        precomputed_title_model_results=precomputed,
    )
    c_samples = [
        (str(props.rows[i].get("vCommodityId") or ""), props.classifications[i].qualified_page_price)
        for i in range(len(props.rows))
        if props.classifications[i].role == "C"
    ]
    ac = audit_saas_approval_records(
        records_a,
        use_model=True,
        use_link_audit=True,
        use_crawl_result=False,
        precomputed_title_model_results=precomputed,
        page_price_samples=[
            (record.vCommodityId, get_page_actual_price(record)) for record in records_a
        ] + c_samples,
    )
    assert a_only.record_results[4].price_check == "DOCUMENT_DISTRIBUTION_ANOMALY"
    assert ac.record_results[4].price_check != "DOCUMENT_DISTRIBUTION_ANOMALY"


def test_failed_link_overlay_and_append_are_b_roles_not_a_stats(tmp_path, monkeypatch):
    rows = [_row(1), _row(2)]
    root, _store, _snapshot_id = _build_day(tmp_path, rows)
    failures = [
        {
            "document_id": str(rows[0]["documentId"]),
            "original_url": str(rows[0]["extLink"]),
            "mall": "mall",
            "mall_name": "合成商城",
            "reason": "任务终态失败",
            "last_task_name": "task-overlay",
            "job_state": "MANUAL_REQUIRED",
            "last_time": "2026-12-21T09:00:00+00:00",
            "redispatch_links_used": 2,
            "customer_evidence": {
                "customerTitle": "客户标题",
                "fourCategoryId": "01010101",
                "customerPrice": "20",
                "customerPriceStatus": "FOUND",
            },
        },
        {
            "document_id": "NEW-DOC",
            "original_url": "https://example.test/new-failed",
            "mall": "mall",
            "mall_name": "合成商城",
            "reason": "无采集结果",
            "last_task_name": "task-append",
            "job_state": "MANUAL_REQUIRED",
            "last_time": "2026-12-21T09:01:00+00:00",
            "redispatch_links_used": 0,
            "customer_evidence": {
                "customerTitle": "未入库客户标题",
                "fourCategoryId": "02020202",
                "customerPrice": "30",
                "customerPriceStatus": "FOUND",
            },
        },
    ]
    called = {"count": 0}

    def fake_failed_rows(business_date, runtime_root, mappings):
        called["count"] += 1
        assert business_date == DAY and Path(runtime_root) == root
        return failures

    import app.services.customer_prewarm_lifecycle as lifecycle
    monkeypatch.setattr(lifecycle, "failed_customer_link_rows", fake_failed_rows)
    result = _export(root)
    assert result["counts"] == {"A": 1, "B": 2, "C": 0, "total": 3}
    assert called["count"] == 1
    verified = verify_early_closeout_delivery(result["export_id"], DAY, root, _include_private=True)
    workbook = load_workbook(verified["_file_path"], data_only=False)
    try:
        sheet = workbook["record_results"]
        headers = [sheet.cell(1, column).value for column in range(1, sheet.max_column + 1)]
        def col(raw):
            return headers.index(_display_header(raw)) + 1
        # Overlay B keeps official failure reason/evidence and action.
        assert str(sheet.cell(2, col("page_price_status")).value) == "爬取失败"
        assert str(sheet.cell(2, col("primary_action")).value) == "无操作"
        assert "爬取失败：" in str(sheet.cell(2, col("reason")).value)
        assert "failed_remote_task=task-overlay" in str(sheet.cell(2, col("evidence")).value)
        # Appended B is at the end and preserves the official failure projection.
        assert "爬取失败：" in str(sheet.cell(4, col("reason")).value)
        assert "failed_remote_task=task-append" in str(sheet.cell(4, col("evidence")).value)
        # B cells keep their official fills (not C's cleared mask).
        assert any(
            str(sheet.cell(2, column).fill.fill_type or "").lower() == "solid"
            for column in range(1, sheet.max_column + 1)
        )
        summary = _summary(workbook)
        assert summary["总记录数"] == 3
        assert summary["建议通过数量"] == 0
        assert summary["建议驳回数量"] == 0
    finally:
        workbook.close()

    # include_failed_customer_links=False must not even read the supplemental source.
    called["count"] = 0
    result2 = _export(root, key="no-failed", include_failed_customer_links=False)
    assert result2["counts"] == {"A": 2, "B": 0, "C": 0, "total": 2}
    assert called["count"] == 0


def test_read_only_transaction_closes_before_later_changes_and_main_file_is_not_written(tmp_path):
    root, store, snapshot_id = _build_day(tmp_path)
    state_path = runtime_paths(DAY, root).state_path
    before = state_path.read_bytes()
    from app.services.read_only_audit_source import ReadOnlyAuditSource
    from app.services.closeout_projection import classify_projection_rows

    source = ReadOnlyAuditSource.capture(DAY, root)
    assert state_path.read_bytes() == before
    _invalidate_model(store, snapshot_id, 1)
    # The captured in-memory view still has two complete A rows even though the
    # main DB changed after the one read transaction closed.
    projection = classify_projection_rows(
        source,
        business_date=DAY,
        run=source.run,
        snapshot=source.snapshot,
        headers=source.headers,
        evidence=source.evidence,
        matching_policy=early._resolve_early_policy(source.run, DAY),
        strict=False,
        early=True,
    )
    assert [entry.role for entry in projection.classifications] == ["A", "A"]
    # A fresh export sees the later state and classifies the changed row as C.
    result = _export(root, key="after-change")
    assert result["counts"] == {"A": 1, "B": 0, "C": 1, "total": 2}


def test_missing_supplemental_failed_link_store_is_read_only_empty(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    state_path = runtime_paths(DAY, root).state_path
    before = state_path.read_bytes()
    result = _export(root, key="missing-failed-store")
    assert result["counts"]["B"] == 0
    assert state_path.read_bytes() == before
    assert not (root / "customer_prewarm.sqlite3").exists()


def test_early_summary_a_only_optional_zero_and_disabled_price_index(monkeypatch):
    from types import SimpleNamespace
    from app.schemas.workflow import WorkflowAction

    class Decision:
        def __init__(self, controlled="", source=""):
            self.controlled = controlled
            self.source = source

    class ActiveControl:
        active = True
        warning = ""
        config = SimpleNamespace(mark_scope="row", fail_fill_color="FF9999")

        def resolve(self, category):
            return Decision("是", "") if category == "c1" else Decision("否", "")

    monkeypatch.setattr(early, "_resolve_price_index_control", lambda _: ActiveControl())
    headers = [
        "总记录数", "建议通过数量", "人工核查数量", "建议驳回数量",
        "客户价高于30%数量", "客户价FOUND数量", "客户价SINGLE数量",
        "客户价缺失数量", "客户价请求失败数量", "价格不一致数量",
        "价格指数管控可推送数量", "价格指数管控直接推送失败数量",
        "价格指数管控人工覆盖数量", "输出时间",
    ]
    records = [
        SimpleNamespace(
            primary_action=WorkflowAction.APPROVE,
            price_vs_customer_check="HIGHER_THAN_CUSTOMER_PRICE_30",
            price_check="MATCH",
        ),
        SimpleNamespace(
            primary_action=WorkflowAction.MANUAL_CHECK,
            price_vs_customer_check="WITHIN_THRESHOLD",
            price_check="MISMATCH",
        ),
        # B/C rows deliberately carry tempting A-like values; they must not count.
        SimpleNamespace(
            primary_action=WorkflowAction.REJECT,
            price_vs_customer_check="HIGHER_THAN_CUSTOMER_PRICE_30",
            price_check="MISMATCH",
        ),
        None,
    ]
    roles = ["A", "A", "B", "C"]
    enriched = [
        {"customerPriceStatus": "FOUND"},
        {"customerPriceStatus": "DETAIL_REQUEST_FAILED"},
        {"customerPriceStatus": "FOUND"},
        {"customerPriceStatus": "FOUND"},
    ]
    rows = [{"fourCategoryId": "c1"}, {"fourCategoryId": "c2"}, {"fourCategoryId": "c1"}, {}]
    values = early._early_summary_values(
        headers=headers, roles=roles, records=records, rows=rows, enriched=enriched
    )
    assert values["总记录数"] == 4
    assert values["建议通过数量"] == 1
    assert values["人工核查数量"] == 1
    assert values["建议驳回数量"] == 0
    assert values["客户价高于30%数量"] == 1
    assert values["客户价FOUND数量"] == 1
    assert values["客户价SINGLE数量"] == 0
    assert values["客户价缺失数量"] == 0
    assert values["客户价请求失败数量"] == 1
    assert values["价格不一致数量"] == 1
    assert values["价格指数管控可推送数量"] == 1
    assert values["价格指数管控直接推送失败数量"] == 1
    assert values["价格指数管控人工覆盖数量"] == 0

    class DisabledControl:
        active = False
        warning = "缺少公告表"
        config = None

    monkeypatch.setattr(early, "_resolve_price_index_control", lambda _: DisabledControl())
    disabled = early._early_summary_values(
        headers=["总记录数", "价格指数管控"],
        roles=["A"],
        records=[SimpleNamespace(primary_action=WorkflowAction.APPROVE, price_vs_customer_check="", price_check="")],
        rows=[{}],
        enriched=[{"customerPriceStatus": "FOUND"}],
    )
    assert disabled["价格指数管控"] == "未启用（缺少公告表）"


_CUSTOMER_PRICE_KEYS = (
    "客户价FOUND数量",
    "客户价SINGLE数量",
    "客户价缺失数量",
    "客户价请求失败数量",
)


def _summary_price_counts(enriched_statuses, *, roles=None):
    from types import SimpleNamespace

    from app.schemas.workflow import WorkflowAction

    roles = roles or ["A"] * len(enriched_statuses)
    record = SimpleNamespace(
        primary_action=WorkflowAction.APPROVE,
        price_vs_customer_check="WITHIN_THRESHOLD",
        price_check="MATCH",
    )
    return early._early_summary_values(
        headers=["总记录数", *_CUSTOMER_PRICE_KEYS],
        roles=roles,
        records=[record] * len(enriched_statuses),
        rows=[{}] * len(enriched_statuses),
        enriched=[{"customerPriceStatus": status} for status in enriched_statuses],
    )


@pytest.mark.parametrize(
    ("status", "expected_key"),
    [
        ("FOUND", "客户价FOUND数量"),
        ("FOUND_SINGLE_REFERENCE", "客户价SINGLE数量"),
        ("NOT_PROVIDED", "客户价缺失数量"),
        ("DETAIL_REQUEST_SKIPPED", "客户价缺失数量"),
        ("NOT_FOUND", "客户价缺失数量"),
        ("DETAIL_PARSE_FAILED", "客户价缺失数量"),
        ("DETAIL_REQUEST_FAILED", "客户价请求失败数量"),
    ],
)
def test_customer_price_status_has_exactly_one_summary_bucket_and_b_c_do_not_pollute(
    monkeypatch, status, expected_key
):
    from types import SimpleNamespace

    monkeypatch.setattr(
        early,
        "_resolve_price_index_control",
        lambda _: SimpleNamespace(active=False, warning="", config=None),
    )
    values = _summary_price_counts(
        [status, status, status], roles=["A", "B", "C"]
    )
    assert values["总记录数"] == 3
    for key in _CUSTOMER_PRICE_KEYS:
        assert values[key] == (1 if key == expected_key else 0), (status, key)
    assert sum(values[key] for key in _CUSTOMER_PRICE_KEYS) == 1


def test_every_customer_price_status_is_counted_once_and_b_c_are_excluded(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        early,
        "_resolve_price_index_control",
        lambda _: SimpleNamespace(active=False, warning="", config=None),
    )
    statuses = [
        "FOUND",
        "FOUND_SINGLE_REFERENCE",
        "NOT_PROVIDED",
        "DETAIL_REQUEST_SKIPPED",
        "NOT_FOUND",
        "DETAIL_PARSE_FAILED",
        "DETAIL_REQUEST_FAILED",
    ]
    values = _summary_price_counts(
        [*statuses, "FOUND", "DETAIL_REQUEST_FAILED", "NOT_FOUND"],
        roles=[*(["A"] * len(statuses)), "B", "C", "C"],
    )
    assert values["客户价FOUND数量"] == 1
    assert values["客户价SINGLE数量"] == 1
    assert values["客户价缺失数量"] == 4
    assert values["客户价请求失败数量"] == 1
    assert sum(values[key] for key in _CUSTOMER_PRICE_KEYS) == len(statuses)
