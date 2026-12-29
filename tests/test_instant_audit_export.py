"""E1 immediate snapshot export: read-only capture, identity, idempotency, atomic publish."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook
from openpyxl.styles import PatternFill

from app.services import instant_audit_export as exp
from app.services import delivery_namespace as dn
from app.services.audit_deliveries import load_delivery_bytes, verify_snapshot_delivery
from app.services.cnnc_file_identity import (
    SNAPSHOT_SHEET, inspect_audit_workbook,
)
from app.services.saas_audit_core import detail_fingerprint, model_fingerprint, crawl_fingerprint
from app.services.customer_match_attributes import collect_customer_attributes
from app.services.incremental_audit_runtime import _configured_model_name, TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
from scripts import approve_saas_audit_excel as approve
from scripts import reject_saas_audit_excel as reject
from scripts.audit_saas_excel_file import SAAS_PENDING_HEADERS, _display_header


DAY = "2026-12-21"
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def _evidence(count, *, provable=True, source="incremental-runtime"):
    return {
        "source_label": source,
        "saas_count": count,
        "customer_count": count,
        "saas_content_digest": "a" * 64,
        "customer_content_digest": "b" * 64,
        "snapshot_observation_provable": provable,
        "unverifiable_total": True,
        "consistency_basis": "count+page_payload_digest+boundary_overlap",
        "pages": [
            {"side": "saas", "page": 1, "row_count": count, "count": count, "payload_digest": "s" * 64},
            {"side": "customer", "page": 1, "row_count": count, "count": count, "payload_digest": "c" * 64},
        ],
    }


def _row(idx, *, title="TITLE", url="https://example.test/item", **overrides):
    row = {
        "vCommodityId": str(1000 + idx),
        "documentId": str(2000 + idx),
        "queryStr": "客户标题",
        "sassVCommodityName": "SaaS名称",
        "skuId": "SKU-" + str(idx),
        "skuName": title,
        "vendorName": "合成供应商",
        "shopName": "合成店铺",
        "price": "10.50",
        "pageActualPrice": "",
        "extLink": url if url else "",
        "commentNum": 0,
        "createTime": "2026-12-20 10:00:00",
        "updateTime": "2026-12-21 10:00:00",
        "modelAuditResult": "1",
        "isMatch": "1",
        "__crawl_required": False,
    }
    row.update(overrides)
    return row


def _complete_stage(store, token, item_id, stage, result):
    work = store.ensure_stage_work(token, item_id, stage, detail_fingerprint(json.loads(store.get_audit_item(item_id)["row_json"]), DAY) if stage == "DETAIL" else model_fingerprint(
            json.loads(store.get_audit_item(item_id)["row_json"]), _configured_model_name(), TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION))
    work_id = int(work["id"])
    store.claim_stage_work(token, work_id, max_attempts=5, max_elapsed_seconds=100)
    store.complete_stage_work(token, work_id, result)


def _complete_crawl(store, token, row, result, *, mall=None, backend=None):
    mall_key = mall if mall is not None else str(row.get("__crawl_mall_key") or "")
    backend_version = backend if backend is not None else str(row.get("__crawl_backend_version") or "")
    work = store.ensure_crawl_work(
        token,
        mall_key,
        str(row["skuId"]),
        str(row["extLink"]),
        backend_version,
        crawl_fingerprint(row, mall_key, DAY, backend_version),
        source_id=str(row["vCommodityId"]),
    )
    store.complete_crawl_work(token, int(work["id"]), result)
    return work


def _build(tmp_path, rows=None, *, complete=True, freeze=False, evidence=None, attributes=False, observed_at="2026-12-21T09:50:00+00:00"):
    root = tmp_path / "runtime"
    paths = runtime_paths(DAY, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DAY)
    token = store.acquire_lease(DAY, "synthetic-test", 10000)
    rows = [_row(1), _row(2)] if rows is None else rows
    snap = store.ingest_snapshot(
        token, rows, observed_at,
        headers=SAAS_PENDING_HEADERS,
        customer_fingerprints=["customer-fp-%d" % i for i in range(len(rows))],
        evidence=_evidence(len(rows)) if evidence is None else evidence,
    )
    snapshot_id = int(snap["snapshot"]["id"])
    seen_items: set[int] = set()
    for member in store.snapshot_members(snapshot_id):
        item_id = int(member["audit_item_id"])
        if item_id in seen_items:
            continue
        seen_items.add(item_id)
        audit_row = json.loads(store.get_audit_item(item_id)["row_json"])
        detail = {"customerPrice": "99.89", "customerPriceStatus": "FOUND"}
        if attributes:
            stored_attributes = collect_customer_attributes(audit_row)
            detail.update(
                attributeStatus="VERIFIED" if stored_attributes else "VERIFIED_EMPTY",
                attributeEvidence={
                    "verified": True,
                    "rule_version": "exact-name-groups-v1",
                    "documentId": str(audit_row.get("vCommodityId") or audit_row.get("documentId") or ""),
                    "fourCategoryId": str(audit_row.get("fourCategoryId") or ""),
                    "containers": [{"source": 0, "field": "specs", "count": 0}],
                    "rawItemCount": 0,
                    "empty": True,
                    "detailEmpty": True,
                    "mergedItemCount": len(stored_attributes),
                },
                customerAttributes=stored_attributes,
                attributeSource="DETAIL+LIST" if stored_attributes else "DETAIL",
            )
        _complete_stage(store, token, item_id, "DETAIL", detail)
        if complete:
            _complete_stage(store, token, item_id, "MODEL", {"match_result": "SAME"})
    if freeze:
        store.freeze_snapshot(token, snapshot_id)
    store.release_lease(token)
    return root, store, snapshot_id


def _export(root, key="key-1", **kwargs):
    kwargs.setdefault("now", NOW)
    return exp.create_instant_snapshot_export(
        business_date=DAY, runtime_root=root, idempotency_key=key, **kwargs
    )


def test_export_writes_new_identity_snapshot_with_real_row_status_and_hash(tmp_path):
    rows = [
        _row(1, title="=1+1"),
        _row(2),
    ]
    root, store, snapshot_id = _build(tmp_path, rows)
    # Make the second row's MODEL incomplete with a real, bounded reason.
    paths = runtime_paths(DAY, root)
    token = store.acquire_lease(DAY, "synthetic-test-2", 10000)
    item_id = int(store.ordered_snapshot_items(snapshot_id)[1]["id"])
    # Reset that row's MODEL by requeueing it, then leave it pending.
    for work in [
        w for w in store.list_stage_work(token, stage="MODEL")
        if int(w["audit_item_id"]) == item_id
    ]:
        store.invalidate_stage_work(token, int(work["id"]), reason="synthetic")
    store.release_lease(token)
    result = _export(root)
    export_id = result["export_id"]
    assert result["reused"] is False
    record = result["record"]
    assert record["row_count"] == 2
    assert record["completed_count"] == 1 and record["incomplete_count"] == 1
    assert record["membership_source_id"] == snapshot_id
    assert any("MODEL" in reason for reason in record["reason_counts"])
    path = paths.run_dir / record["workbook_relative_path"]
    assert path.is_file()
    assert record["workbook_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    wb = load_workbook(path, data_only=False)
    try:
        assert "record_results" not in wb.sheetnames
        assert "record_results_v2" not in wb.sheetnames
        assert SNAPSHOT_SHEET in wb.sheetnames and "说明" in wb.sheetnames
        assert "当前快照 · 不可审批" in str(wb["说明"]["A1"].value)
        sheet = wb[SNAPSHOT_SHEET]
        assert sheet.max_row == 3
        assert str(sheet.cell(2, len(SAAS_PENDING_HEADERS) + 3).value) == "99.89"
        assert sheet.cell(2, len(SAAS_PENDING_HEADERS) + 5).value == "同款"
        assert sheet.cell(3, len(SAAS_PENDING_HEADERS) + 5).value is None
        assert sheet.cell(2, SAAS_PENDING_HEADERS.index("extLink") + 1).hyperlink.target == rows[0]["extLink"]
        assert sheet["F2"].value == "=1+1" and sheet["F2"].data_type == "s"
        status_col = len(SAAS_PENDING_HEADERS) + 1
        assert {sheet.cell(2, status_col).value, sheet.cell(3, status_col).value} == {"已完成", "未完成"}
        assert "MODEL" in str(sheet.cell(3, status_col + 1).value)
    finally:
        wb.close()
    identity = inspect_audit_workbook(path)
    assert identity.kind == "progress_snapshot" and identity.approval_allowed is False
    with pytest.raises(ValueError, match="FORMAL_ACTION_NOT_REGISTERED"):
        approve.load_approve_candidates(path)
    with pytest.raises(ValueError, match="FORMAL_ACTION_NOT_REGISTERED"):
        reject.load_reject_candidates(path)
    verified = verify_snapshot_delivery(export_id, DAY, root)
    assert verified["available"] is True
    assert verified["workbook_sha256"] == record["workbook_sha256"]
    # Captured membership/duplicate/fingerprint metadata survives in registry.
    assert len(record["rows"]) == 2
    for item in record["rows"]:
        assert item["membership_source_id"] == snapshot_id
        assert "row_ordinal" in item and "duplicate_ordinal" in item
        assert item["source_fingerprint"] and item["customer_fingerprint"]
        assert set(item["stage_fingerprints"]) == {"DETAIL", "MODEL"}


def test_missing_or_untrusted_snapshot_is_unavailable_but_real_zero_row_works(tmp_path):
    root = tmp_path / "empty-runtime"
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="missing")
    assert raised.value.code == "NO_TRUSTED_SNAPSHOT"
    assert not (root / DAY / "instant_exports" / "registry").exists()
    # A complete, provable zero-row snapshot is a real empty result, not fake data.
    root0, store0, sid0 = _build(tmp_path / "zero", rows=[], observed_at="2026-12-21T09:55:00+00:00")
    zero = _export(root0, key="zero")
    assert zero["record"]["row_count"] == 0
    assert zero["record"]["completed_count"] == 0 and zero["record"]["incomplete_count"] == 0
    wb = load_workbook(runtime_paths(DAY, root0).run_dir / zero["record"]["workbook_relative_path"])
    try:
        assert wb[SNAPSHOT_SHEET].max_row == 1
    finally:
        wb.close()
    # Unprovable evidence is refused rather than turned into a snapshot.
    root1, _, _ = _build(tmp_path / "untrusted", evidence=_evidence(2, provable=False))
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root1, key="untrusted")
    assert raised.value.code == "NO_TRUSTED_SNAPSHOT"


def test_idempotent_replay_returns_same_registered_file_new_key_is_new_export(tmp_path):
    root, store, snapshot_id = _build(tmp_path)
    first = _export(root, key="same-key")
    path = runtime_paths(DAY, root).run_dir / first["record"]["workbook_relative_path"]
    before = path.read_bytes()
    again = _export(root, key="same-key")
    assert again["reused"] is True and again["export_id"] == first["export_id"]
    assert path.read_bytes() == before
    commits = runtime_paths(DAY, root).run_dir / "instant_exports" / "commits"
    assert len(list(commits.glob("exp_*.json"))) == 1
    other = _export(root, key="another-key")
    assert other["export_id"] != first["export_id"] and other["reused"] is False
    assert len(list(commits.glob("exp_*.json"))) == 2
    damaged = before + b"damaged"
    path.write_bytes(damaged)
    with pytest.raises(exp.InstantExportError) as exc:
        _export(root, key="same-key")
    assert exc.value.code == "REGISTERED_EXPORT_UNAVAILABLE"
    assert path.read_bytes() == damaged
    assert len(list(commits.glob("exp_*.json"))) == 2


def test_read_transaction_is_released_before_render_and_later_commit_does_not_mix_rows(
    tmp_path, monkeypatch
):
    root, store, snapshot_id = _build(tmp_path, [_row(1)], freeze=False)
    paths = runtime_paths(DAY, root)
    original_write = exp._write_workbook
    committed = []

    def write_and_commit_during_render(path, captured, now):
        # Simulated production stand-in commits a new version while old rows render.
        token = store.acquire_lease(DAY, "writer-during-render", 10000)
        new_rows = [_row(1), _row(2), _row(3, title="NEW VERSION")]
        snap = store.ingest_snapshot(
            token, new_rows, "2026-12-21T09:59:59+00:00",
            headers=SAAS_PENDING_HEADERS, evidence=_evidence(3),
        )
        committed.append(int(snap["snapshot"]["id"]))
        store.release_lease(token)
        original_write(path, captured, now)

    monkeypatch.setattr(exp, "_write_workbook", write_and_commit_during_render)
    result = _export(root, key="critical")
    assert committed and committed[0] != snapshot_id
    assert result["record"]["row_count"] == 1
    assert result["record"]["source_snapshot_id"] == snapshot_id
    wb = load_workbook(paths.run_dir / result["record"]["workbook_relative_path"], data_only=True)
    try:
        assert wb[SNAPSHOT_SHEET].max_row == 2  # header + original one row; no mixed new rows
    finally:
        wb.close()
    # The later snapshot really committed and remains readable.
    assert store.latest_snapshot(DAY)["id"] == committed[0]


def test_disk_failure_and_timeout_never_publish_registry_and_retry_works(tmp_path, monkeypatch):
    root, store, snapshot_id = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    original_write = exp._write_workbook
    monkeypatch.setattr(exp, "_write_workbook", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        _export(root, key="retry-after-disk")
    assert not commits.exists() or not list(commits.glob("exp_*.json"))
    monkeypatch.setattr(exp, "_write_workbook", original_write)
    def slow_write(path, captured, now):
        original_write(path, captured, now)
        time.sleep(0.2)
    monkeypatch.setattr(exp, "_write_workbook", slow_write)
    with pytest.raises(exp.InstantExportError) as timed:
        _export(root, key="timeout-key", timeout_seconds=0.05)
    assert timed.value.code == "EXPORT_TIMEOUT"
    assert not commits.exists() or not list(commits.glob("exp_*.json"))
    monkeypatch.setattr(exp, "_write_workbook", original_write)
    # No final file was registered; a retry with same key is a real first publication.
    good = _export(root, key="retry-after-disk")
    assert good["export_id"] and good["reused"] is False
    assert verify_snapshot_delivery(good["export_id"], DAY, root)["available"] is True


def test_snapshot_paints_only_completed_final_not_same_rows_on_f(tmp_path):
    root, store, snapshot_id = _build(
        tmp_path, [_row(1), _row(2), _row(3)], complete=False
    )
    token = store.acquire_lease(DAY, "synthetic-model", 10000)
    items = store.ordered_snapshot_items(snapshot_id)
    for index, match in ((0, "NOT_SAME"), (1, "SAME"), (2, "NOT_SAME")):
        _complete_stage(
            store, token, int(items[index]["id"]), "MODEL",
            {"match_result": match},
        )
    # Row 3 has an intermediate NOT_SAME but its stage is no longer successful/final.
    row3_work = [
        w for w in store.list_stage_work(token, stage="MODEL")
        if int(w["audit_item_id"]) == int(items[2]["id"])
    ][0]
    store.invalidate_stage_work(token, int(row3_work["id"]), reason="synthetic stale")
    store.release_lease(token)
    result = _export(root, key="snapshot-fill")
    record = result["record"]
    assert record["completed_count"] == 2 and record["incomplete_count"] == 1
    wb = load_workbook(runtime_paths(DAY, root).run_dir / record["workbook_relative_path"], data_only=False)
    try:
        ws = wb[SNAPSHOT_SHEET]
        for row_index, expected in ((2, True), (3, False), (4, False)):
            fill = ws.cell(row_index, 6).fill
            rgb = str(fill.fgColor.rgb or "")
            assert (fill.fill_type == "solid" and rgb == "FFFFEB9C") is expected
        assert ws.cell(4, len(SAAS_PENDING_HEADERS) + 1).value == "未完成"
    finally:
        wb.close()


def test_shared_f_title_header_validator_rejects_drift(tmp_path):
    from app.services.audit_display_v2 import FormalV2HeaderDrift, validate_f_title_header
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append([_display_header(h) for h in SAAS_PENDING_HEADERS])
    validate_f_title_header(ws)
    ws.cell(1, 6).value = "互联网标题改名"
    with pytest.raises(FormalV2HeaderDrift):
        validate_f_title_header(ws)
    wb.close()


def test_crawl_price_requires_exact_source_and_valid_price(tmp_path):
    rows = [
        _row(
            i,
            skuId="sku",
            __crawl_required=True,
            __crawl_mall_key="mall",
            __crawl_backend_version="v1",
        )
        for i in range(1, 4)
    ]
    root, store, _ = _build(tmp_path, rows)
    token = store.acquire_lease(DAY, "price-fixture", 10000)
    for row, value in zip(rows, ("23.47", "NaN")):
        work = store.ensure_crawl_work(
            token, "mall", row["skuId"], row["extLink"], "v1",
            crawl_fingerprint(row, "mall", DAY, "v1"), source_id=row["vCommodityId"])
        store.complete_crawl_work(token, work["id"], {"page_price_status": "OK", "page_price_value": value})
    store.release_lease(token)
    record = _export(root)["record"]
    assert record["completed_count"] == 1
    wb = load_workbook(runtime_paths(DAY, root).run_dir / record["workbook_relative_path"])
    try:
        sheet = wb[SNAPSHOT_SHEET]
        assert [sheet.cell(i, len(SAAS_PENDING_HEADERS) + 4).value for i in (2, 3, 4)] == ["23.47", None, None]
        assert "NO_VALID_PRICE" in sheet.cell(3, len(SAAS_PENDING_HEADERS) + 2).value
        assert "UNPLANNED" in sheet.cell(4, len(SAAS_PENDING_HEADERS) + 2).value
    finally:
        wb.close()


@pytest.mark.parametrize("verified", [True, False])
def test_snapshot_uses_pinned_attributes_binary_schema_and_rejects_stale_markers(tmp_path, verified):
    from app.services.same_product_match_policy import pin_same_product_contract
    from app.workflows.incremental_price_audit import (
        BINARY_PROMPT_VERSION, BINARY_SCHEMA_VERSION, _model_result_markers, _model_cache_attributes_key,
    )
    rows = [dict(_row(i), customerAttributes=[{"propName":"型号","propValue":"A"}]) for i in (1, 2)]
    root, store, sid = _build(tmp_path, rows, complete=False, attributes=verified)
    token = store.acquire_lease(DAY, "pinned-binary", 10000)
    policy = exp.load_same_product_policy(exp.Path(exp.__file__).resolve().parents[2], DAY).with_model("offline-model")
    pin_same_product_contract(store, token, policy, created_in_this_invocation=True)
    config = exp.TickConfig(business_date=DAY, matching_policy=policy, model_name="offline-model",
                            model_prompt_version=BINARY_PROMPT_VERSION, model_schema_version=BINARY_SCHEMA_VERSION)
    for index, item in enumerate(store.ordered_snapshot_items(sid)):
        row = dict(rows[index], customerAttributes=exp.collect_customer_attributes(rows[index], {}))
        fp = model_fingerprint(row, config.model_name, BINARY_PROMPT_VERSION, BINARY_SCHEMA_VERSION,
                               attributes_key=_model_cache_attributes_key(config, row))
        work = store.ensure_stage_work(token, item["id"], "MODEL", fp)
        store.claim_stage_work(token, work["id"], max_attempts=2, max_elapsed_seconds=60)
        result = dict(_model_result_markers(config, row), match_result="NOT_SAME")
        if index:
            result["_model_input_fingerprint"] = "stale"
        store.complete_stage_work(token, work["id"], result)
    store.release_lease(token)
    record = _export(root)["record"]
    if not verified:
        assert record["completed_count"] == 0 and record["reason_counts"] == {"ATTRIBUTE_EVIDENCE_UNVERIFIED": 2}
        assert all(not row["final_title_match_result"] for row in record["rows"])
        return
    assert record["completed_count"] == 1 and record["reason_counts"] == {"MODEL_INPUT_MISMATCH": 1}
    assert record["rows"][0]["final_title_match_result"] == "NOT_SAME"
    assert record["rows"][1]["final_title_match_result"] == ""


@pytest.mark.parametrize("defect", ["missing_page_number", "duplicate_page", "missing_side"])
def test_snapshot_rejects_missing_or_duplicate_page_numbers(tmp_path, defect):
    evidence = _evidence(2)
    if defect == "missing_page_number":
        evidence["pages"][0]["page"] = 2
    elif defect == "duplicate_page":
        evidence["pages"].append(dict(evidence["pages"][0]))
    else:
        evidence["pages"] = [page for page in evidence["pages"] if page["side"] != "customer"]
    root, _, _ = _build(tmp_path, evidence=evidence)
    with pytest.raises(exp.InstantExportError) as error:
        _export(root)
    assert error.value.code == "NO_TRUSTED_SNAPSHOT"


def test_duplicate_rows_preserve_multiplicity_and_frozen_membership_wins(tmp_path):
    root, store, snapshot_id = _build(tmp_path, [_row(1), _row(1)])
    result = _export(root, key="duplicate-rows")
    record = result["record"]
    assert record["row_count"] == 2
    assert record["completed_count"] == 2 and record["incomplete_count"] == 0
    assert [
        (row["row_ordinal"], row["duplicate_ordinal"], row["vCommodityId"])
        for row in record["rows"]
    ] == [(0, 0, "1001"), (1, 1, "1001")]
    wb = load_workbook(
        runtime_paths(DAY, root).run_dir / record["workbook_relative_path"], data_only=True
    )
    try:
        sheet = wb[SNAPSHOT_SHEET]
        assert sheet.max_row == 3
        assert [sheet.cell(r, 1).value for r in (2, 3)] == ["1001", "1001"]
    finally:
        wb.close()

    frozen_root, _, frozen_id = _build(tmp_path / "frozen", [_row(1)], freeze=True)
    frozen = _export(frozen_root, key="frozen-members")["record"]
    assert frozen["selection"] == "frozen"
    assert frozen["source_snapshot_id"] == frozen_id
    assert frozen["membership_source_id"] == frozen_id


def test_same_business_id_changed_input_cannot_reuse_old_detail_or_model(tmp_path):
    root, store, first_id = _build(tmp_path, [_row(1, title="OLD TITLE")])
    token = store.acquire_lease(DAY, "changed-input", 10000)
    snap = store.ingest_snapshot(
        token,
        [_row(1, title="NEW TITLE")],
        "2026-12-21T09:59:00+00:00",
        headers=SAAS_PENDING_HEADERS,
        evidence=_evidence(1),
    )
    second_id = int(snap["snapshot"]["id"])
    second_item = int(store.snapshot_members(second_id)[0]["audit_item_id"])
    store.release_lease(token)
    assert second_id != first_id and second_item != int(store.snapshot_members(first_id)[0]["audit_item_id"])

    stale = _export(root, key="changed-input-before-new-stages")["record"]
    assert stale["source_snapshot_id"] == second_id
    assert stale["completed_count"] == 0 and stale["incomplete_count"] == 1
    assert stale["rows"][0]["final_title_match_result"] == ""
    assert "DETAIL_" in stale["rows"][0]["reason"]

    token = store.acquire_lease(DAY, "complete-changed-input", 10000)
    _complete_stage(
        store, token, second_item, "DETAIL",
        {"customerPrice": "88.88", "customerPriceStatus": "FOUND"},
    )
    _complete_stage(store, token, second_item, "MODEL", {"match_result": "NOT_SAME"})
    store.release_lease(token)
    fresh = _export(root, key="changed-input-after-new-stages")["record"]
    assert fresh["completed_count"] == 1 and fresh["incomplete_count"] == 0
    assert fresh["rows"][0]["final_title_match_result"] == "NOT_SAME"
    assert fresh["rows"][0]["customer_price"] == "88.88"


def test_different_products_sharing_sku_and_full_url_keep_their_own_crawl_price(tmp_path):
    shared_url = "https://example.test/shared?sku=1&seller=2"
    policy = {
        "__crawl_required": True,
        "__crawl_mall_key": "mall-a",
        "__crawl_backend_version": "v1",
    }
    rows = [
        _row(1, url=shared_url, skuId="shared-sku", **policy),
        _row(2, url=shared_url, skuId="shared-sku", **policy),
    ]
    root, store, _ = _build(tmp_path, rows)
    token = store.acquire_lease(DAY, "shared-crawl", 10000)
    for row, price in zip(rows, ("23.47", "88.66"), strict=True):
        _complete_crawl(
            store, token, row,
            {"page_price_status": "OK", "page_price_value": price},
        )
    store.release_lease(token)
    record = _export(root, key="shared-key")["record"]
    assert record["completed_count"] == 2
    assert [row["vCommodityId"] for row in record["rows"]] == ["1001", "1002"]
    assert [row["page_price"] for row in record["rows"]] == ["23.47", "88.66"]
    assert all(row["skuId"] == "shared-sku" for row in record["rows"])


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("wrong_product", "CRAWL_UNPLANNED_OR_AMBIGUOUS"),
        ("wrong_sku", "CRAWL_UNPLANNED_OR_AMBIGUOUS"),
        ("wrong_url", "CRAWL_UNPLANNED_OR_AMBIGUOUS"),
        ("wrong_mall", "CRAWL_UNPLANNED_OR_AMBIGUOUS"),
        ("wrong_backend", "CRAWL_UNPLANNED_OR_AMBIGUOUS"),
        ("missing_policy", "CRAWL_POLICY_MISSING"),
    ],
)
def test_crawl_match_requires_product_sku_full_url_mall_and_backend(
    tmp_path, case, expected_reason
):
    base = _row(
        1,
        url="https://example.test/exact?offer=7",
        skuId="sku-exact",
        __crawl_required=True,
        __crawl_mall_key="mall-a",
        __crawl_backend_version="v1",
    )
    row = dict(base)
    candidate = dict(base)
    if case == "missing_policy":
        row.pop("__crawl_mall_key")
        row.pop("__crawl_backend_version")
    elif case == "wrong_product":
        candidate["vCommodityId"] = "foreign-product"
    elif case == "wrong_sku":
        candidate["skuId"] = "foreign-sku"
    elif case == "wrong_url":
        candidate["extLink"] = "https://example.test/not-the-exact-url"
    elif case == "wrong_mall":
        candidate["__crawl_mall_key"] = "mall-b"
    elif case == "wrong_backend":
        candidate["__crawl_backend_version"] = "v2"
    root, store, _ = _build(tmp_path, [row])
    token = store.acquire_lease(DAY, "crawl-key", 10000)
    _complete_crawl(
        store, token, candidate,
        {"page_price_status": "OK", "page_price_value": "12.34"},
    )
    store.release_lease(token)
    record = _export(root, key=case)["record"]
    assert record["completed_count"] == 0 and record["incomplete_count"] == 1
    assert record["rows"][0]["page_price"] is None
    assert expected_reason in record["rows"][0]["reason"]
    assert record["reason_counts"].get(expected_reason) == 1


def test_crawl_price_distinguishes_empty_invalid_and_legitimate_zero(tmp_path):
    cases = [
        ("positive", {"page_price_status": "OK", "page_price_value": "23.47"}, True, "23.47"),
        ("zero_number", {"page_price_status": "PRICE_IS_ZERO", "page_price_value": 0}, True, "0"),
        ("zero_text", {"page_price_status": "PRICE_IS_ZERO", "page_price_value": "0.00"}, True, "0"),
        ("empty_text", {"page_price_status": "OK", "page_price_value": ""}, False, None),
        ("missing_value", {"page_price_status": "OK"}, False, None),
        ("nan", {"page_price_status": "OK", "page_price_value": "NaN"}, False, None),
        ("negative", {"page_price_status": "OK", "page_price_value": "-1"}, False, None),
        ("zero_as_ok", {"page_price_status": "OK", "page_price_value": "0"}, False, None),
        ("nonzero_as_zero", {"page_price_status": "PRICE_IS_ZERO", "page_price_value": "1"}, False, None),
    ]
    rows = [
        _row(
            index,
            __crawl_required=True,
            __crawl_mall_key="mall-a",
            __crawl_backend_version="v1",
        )
        for index in range(1, len(cases) + 1)
    ]
    root, store, _ = _build(tmp_path, rows)
    token = store.acquire_lease(DAY, "price-semantics", 10000)
    for row, (_name, result, _valid, _expected) in zip(rows, cases, strict=True):
        _complete_crawl(store, token, row, result)
    store.release_lease(token)
    record = _export(root, key="price-semantics")["record"]
    wb = load_workbook(
        runtime_paths(DAY, root).run_dir / record["workbook_relative_path"], data_only=True
    )
    try:
        sheet = wb[SNAPSHOT_SHEET]
        page_col = len(SAAS_PENDING_HEADERS) + 4
        for index, ((name, _result, valid, expected), row_record) in enumerate(
            zip(cases, record["rows"], strict=True), start=2
        ):
            if valid:
                assert row_record["completion_status"] == "completed", name
                assert Decimal(str(row_record["page_price"])) == Decimal(str(expected))
                assert sheet.cell(index, page_col).value is not None
                assert Decimal(str(sheet.cell(index, page_col).value)) == Decimal(str(expected))
            else:
                assert row_record["completion_status"] == "incomplete", name
                assert row_record["page_price"] is None
                assert "CRAWL_SUCCESS_NO_VALID_PRICE" in row_record["reason"]
                assert sheet.cell(index, page_col).value is None
    finally:
        wb.close()


@pytest.mark.parametrize(
    "corruption",
    ["foreign_document", "foreign_category", "inconsistent_attributes", "bad_container_count"],
)
def test_attribute_evidence_must_prove_the_exact_row_and_consistent_inputs(tmp_path, corruption):
    from app.services.same_product_match_policy import pin_same_product_contract
    from app.workflows.incremental_price_audit import (
        BINARY_PROMPT_VERSION,
        BINARY_SCHEMA_VERSION,
        _model_cache_attributes_key,
        _model_result_markers,
    )

    row = _row(
        1,
        fourCategoryId="cat-1",
        customerAttributes=[{"propName": "型号", "propValue": "A"}],
    )
    root, store, snapshot_id = _build(
        tmp_path, [row], complete=False, attributes=True
    )
    token = store.acquire_lease(DAY, "binary-attributes", 10000)
    policy = exp.load_same_product_policy(
        exp.Path(exp.__file__).resolve().parents[2], DAY
    ).with_model("offline-model")
    pin_same_product_contract(store, token, policy, created_in_this_invocation=True)
    config = exp.TickConfig(
        business_date=DAY,
        matching_policy=policy,
        model_name="offline-model",
        model_prompt_version=BINARY_PROMPT_VERSION,
        model_schema_version=BINARY_SCHEMA_VERSION,
    )
    item = store.ordered_snapshot_items(snapshot_id)[0]
    detail_work = [
        work for work in store.list_stage_work(token, stage="DETAIL")
        if int(work["audit_item_id"]) == int(item["id"])
    ][0]
    original_result = json.loads(detail_work["result_json"])
    corrupted = json.loads(detail_work["result_json"])
    if corruption == "foreign_document":
        corrupted["attributeEvidence"]["documentId"] = "someone-elses-product"
    elif corruption == "foreign_category":
        corrupted["attributeEvidence"]["fourCategoryId"] = "cat-foreign"
    elif corruption == "inconsistent_attributes":
        corrupted["customerAttributes"] = []
        corrupted["attributeEvidence"]["mergedItemCount"] = 0
    else:
        corrupted["attributeEvidence"]["rawItemCount"] = 99
    store.invalidate_stage_work(token, int(detail_work["id"]), reason="synthetic corrupt")
    store.claim_stage_work(token, int(detail_work["id"]), max_attempts=5, max_elapsed_seconds=100)
    store.complete_stage_work(token, int(detail_work["id"]), corrupted)

    audit_row = json.loads(store.get_audit_item(item["id"])["row_json"])
    model_row = {
        **audit_row,
        "customerAttributes": collect_customer_attributes(audit_row, original_result),
    }
    fingerprint = model_fingerprint(
        model_row,
        config.model_name,
        BINARY_PROMPT_VERSION,
        BINARY_SCHEMA_VERSION,
        attributes_key=_model_cache_attributes_key(config, model_row),
    )
    work = store.ensure_stage_work(token, int(item["id"]), "MODEL", fingerprint)
    store.claim_stage_work(token, int(work["id"]), max_attempts=5, max_elapsed_seconds=100)
    result = dict(_model_result_markers(config, model_row), match_result="NOT_SAME")
    store.complete_stage_work(token, int(work["id"]), result)
    store.release_lease(token)
    record = _export(root, key=corruption)["record"]
    assert record["completed_count"] == 0 and record["incomplete_count"] == 1
    assert record["reason_counts"] == {"ATTRIBUTE_EVIDENCE_UNVERIFIED": 1}
    assert record["rows"][0]["final_title_match_result"] == ""
    assert record["rows"][0]["page_price"] is None


def test_request_capture_render_and_completion_times_are_calibrated(tmp_path):
    root, _, _ = _build(tmp_path)
    base = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    captured = base + timedelta(milliseconds=120)
    rendered = base + timedelta(milliseconds=650)
    completed = base + timedelta(seconds=1, milliseconds=50)
    ticks = iter((captured, rendered, completed))
    result = exp.create_instant_snapshot_export(
        business_date=DAY,
        runtime_root=root,
        idempotency_key="calibrated-time",
        now=base,
        clock=lambda: next(ticks),
    )
    record = result["record"]
    assert record["requested_at"] == "2026-12-21T10:00:00.000+00:00"
    assert record["captured_at"] == exp._iso_now(captured)
    assert record["rendered_at"] == exp._iso_now(rendered)
    assert record["completed_at"] == exp._iso_now(completed)
    assert record["requested_at"] < record["captured_at"] < record["rendered_at"] < record["completed_at"]
    wb = load_workbook(runtime_paths(DAY, root).run_dir / record["workbook_relative_path"], data_only=False)
    try:
        info = wb["说明"]
        values = {
            str(info.cell(row, 1).value or ""): info.cell(row, 2).value
            for row in range(1, info.max_row + 1)
        }
        assert values["数据整理完成时间"] == record["rendered_at"]
        assert values["数据整理完成时间"] != record["completed_at"]
    finally:
        wb.close()
    registry = json.loads(
        (runtime_paths(DAY, root).run_dir / record["workbook_relative_path"]).with_name("record.json").read_text(encoding="utf-8")
    )
    assert registry["requested_at"] == record["requested_at"]
    assert registry["captured_at"] == record["captured_at"]
    assert registry["rendered_at"] == record["rendered_at"]
    assert registry["completed_at"] == record["completed_at"]
    replay = _export(root, key="calibrated-time")
    assert replay["reused"] is True
    assert replay["record"]["completed_at"] == record["completed_at"]


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("registry_timeout", "EXPORT_TIMEOUT"),
        ("name_conflict", "EXPORT_NAME_CONFLICT"),
        ("registry_disk_failure", "EXPORT_REGISTRY_WRITE_FAILED"),
    ],
)
def test_registration_failure_leaves_no_download_and_never_overwrites_existing(
    tmp_path, monkeypatch, failure, expected_code
):
    from app.services.audit_deliveries import latest_snapshot_delivery, load_delivery_bytes

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    export_root = paths.run_dir / "instant_exports"
    commits_dir = export_root / "commits"
    keep = _export(root, key="keep-existing")
    keep_path = paths.run_dir / keep["record"]["workbook_relative_path"]
    keep_record_path = keep_path.with_name("record.json")
    keep_bytes = keep_path.read_bytes()
    keep_record_bytes = keep_record_path.read_bytes()
    original_uuid = exp.uuid4
    original_fsync = exp.os.fsync
    original_write = exp._write_workbook
    triggered = {"called": False}
    conflict_name = None
    if failure == "name_conflict":
        conflict_name = "exp_" + "c" * 32
        sentinel_path = commits_dir / f"{conflict_name}.json"
        sentinel = (
            b'{"pre_existing":"must-remain-byte-identical","idempotency_key_sha256":"'
            + b"0" * 64 + b'"}'
        )
        sentinel_path.write_bytes(sentinel)
        monkeypatch.setattr(exp, "uuid4", lambda: SimpleNamespace(hex="c" * 32))
    else:
        if failure == "registry_timeout":
            def faulty_fsync(fd):
                triggered["called"] = True
                original_fsync(fd)
                time.sleep(2.2)
        else:
            def faulty_fsync(_fd):
                triggered["called"] = True
                raise OSError("simulated registry disk full")

        def arm_registry_fault(path, captured, now):
            # Arm only after the export lock is owned; ProcessLock itself uses
            # os.fsync for its metadata and must not be affected by this fault.
            original_write(path, captured, now)
            monkeypatch.setattr(exp.os, "fsync", faulty_fsync)

        monkeypatch.setattr(exp, "_write_workbook", arm_registry_fault)
    timeout = 2.0 if failure == "registry_timeout" else 10.0
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="must-fail", timeout_seconds=timeout)
    assert raised.value.code == expected_code
    if failure != "name_conflict":
        assert triggered["called"] is True
    assert keep_path.read_bytes() == keep_bytes
    assert keep_record_path.read_bytes() == keep_record_bytes
    assert verify_snapshot_delivery(keep["export_id"], DAY, root)["available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    expected_commits = {keep["export_id"] + ".json"}
    if conflict_name:
        sentinel_path = commits_dir / f"{conflict_name}.json"
        expected_commits.add(sentinel_path.name)
        assert sentinel_path.read_bytes() == sentinel
    assert {path.name for path in commits_dir.glob("exp_*.json")} == expected_commits
    assert not [path for path in export_root.iterdir() if ".tmp" in path.name]
    assert not list((export_root / "registry").glob("exp_*.json")) if (export_root / "registry").exists() else True

    # A file in the retired unregistered namespace is still never downloadable.
    unregistered_id = "exp_" + "f" * 32
    files_dir = export_root / "files"
    files_dir.mkdir(exist_ok=True)
    (files_dir / f"{unregistered_id}.xlsx").write_bytes(keep_bytes)
    unregistered = verify_snapshot_delivery(unregistered_id, DAY, root)
    assert unregistered["available"] is False
    assert unregistered["reason_code"] == "SNAPSHOT_NOT_REGISTERED"
    assert load_delivery_bytes("snapshot", unregistered_id, DAY, root)[0] is None

    monkeypatch.setattr(exp, "uuid4", original_uuid)
    monkeypatch.setattr(exp.os, "fsync", original_fsync)
    monkeypatch.setattr(exp, "_write_workbook", original_write)
    retried = _export(root, key="must-fail")
    assert retried["reused"] is False
    assert verify_snapshot_delivery(retried["export_id"], DAY, root)["available"] is True


def test_readback_rejects_missing_hyperlink_before_registration(tmp_path, monkeypatch):
    root, _, _ = _build(tmp_path, [_row(1)])
    original_write = exp._write_workbook

    def strip_link(path, captured, now):
        original_write(path, captured, now)
        wb = load_workbook(path, data_only=False)
        try:
            sheet = wb[SNAPSHOT_SHEET]
            link_col = list(captured["headers"]).index("extLink") + 1
            sheet.cell(2, link_col).hyperlink = None
            wb.save(path)
        finally:
            wb.close()

    monkeypatch.setattr(exp, "_write_workbook", strip_link)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="lost-link")
    assert raised.value.code == "EXPORT_LINK_MISMATCH"
    paths = runtime_paths(DAY, root)
    registry = paths.run_dir / "instant_exports" / "registry"
    assert not list(registry.glob("exp_*.json"))
    files = paths.run_dir / "instant_exports" / "files"
    assert not list(files.glob("*.xlsx"))


def test_r4_registry_link_completing_after_deadline_cannot_publish_or_return_success(
    tmp_path, monkeypatch
):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="keep-before-late-link")
    keep_bytes = (paths.run_dir / keep["record"]["workbook_relative_path"]).read_bytes()
    original_link = os.link
    delayed = []

    def link_after_deadline(source, target, *args, **kwargs):
        target_path = Path(target)
        if target_path.parent == commits:
            delayed.append(target_path.name)
            time.sleep(0.65)
        return original_link(source, target, *args, **kwargs)

    monkeypatch.setattr(exp.os, "link", link_after_deadline)
    with pytest.raises(exp.InstantExportError) as raised:
        late = _export(root, key="late-registry-link", timeout_seconds=0.5)
        pytest.fail(f"late registry link returned success: {late['export_id']}")
    assert raised.value.code == "EXPORT_TIMEOUT"
    assert delayed and delayed[0].startswith("exp_") and delayed[0].endswith(".json")
    assert {p.name for p in commits.glob("exp_*.json")} == {keep["export_id"] + ".json"}
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert verify_snapshot_delivery(keep["export_id"], DAY, root)["available"] is True
    assert verify_snapshot_delivery(delayed[0][:-5], DAY, root)["available"] is False
    assert (paths.run_dir / keep["record"]["workbook_relative_path"]).read_bytes() == keep_bytes
    monkeypatch.setattr(exp.os, "link", original_link)
    retried = _export(root, key="late-registry-link", timeout_seconds=10.0)
    assert retried["reused"] is False and retried["export_id"] != delayed[0][:-5]
    assert verify_snapshot_delivery(retried["export_id"], DAY, root)["available"] is True


class _ManualMono:
    def __init__(self, value=1000.0):
        self._value = float(value)
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self._value

    def advance(self, seconds):
        with self._lock:
            self._value += float(seconds)


def _test_repo_root():
    return str(Path(__file__).resolve().parents[1])


def _child_env():
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def _run_child_json(code, *args):
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, *map(str, args)],
        cwd=_test_repo_root(), env=_child_env(), capture_output=True,
        text=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, proc.stderr
    return json.loads(lines[-1])


READER_CODE = """
import json, sys
from app.services.audit_deliveries import verify_snapshot_delivery, latest_snapshot_delivery, load_delivery_bytes
root, day, old, new = sys.argv[1:5]
new_check = verify_snapshot_delivery(new, day, root)
latest = latest_snapshot_delivery(day, root)
data, _ = load_delivery_bytes("snapshot", new, day, root)
old_check = verify_snapshot_delivery(old, day, root)
print(json.dumps({
    "new_available": new_check.get("available"),
    "new_reason": new_check.get("reason_code"),
    "new_download": data is not None,
    "latest_available": latest.get("available"),
    "latest_id": latest.get("delivery_id"),
    "latest_reason": latest.get("reason_code"),
    "old_available": old_check.get("available"),
}, ensure_ascii=True))
"""


def test_r4_manual_clock_link_completion_aborts_and_same_key_retry_publishes(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, snapshot_id = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="manual-keep", timeout_seconds=10.0)
    keep_path = paths.run_dir / keep["record"]["workbook_relative_path"]
    keep_bytes = keep_path.read_bytes()
    mono = _ManualMono()
    original_link = os.link
    hits = []

    def link_then_exceed_deadline(source, target, *args, **kwargs):
        target_path = Path(target)
        if (
            target_path.parent == commits
            and target_path.name.startswith("exp_")
            and target_path.name != keep["export_id"] + ".json"
        ):
            hits.append(target_path.name)
            result = original_link(source, target, *args, **kwargs)
            mono.advance(5.5)  # the completed system call is now past the 5.0s deadline
            return result
        return original_link(source, target, *args, **kwargs)

    monkeypatch.setattr(exp.os, "link", link_then_exceed_deadline)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="manual-late", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    assert len(hits) == 1
    rejected_id = hits[0][:-5]
    assert rejected_id != keep["export_id"]
    assert reject_marker_state(paths, rejected_id) == "QUARANTINED"
    assert {p.name for p in commits.glob("exp_*.json")} == {keep["export_id"] + ".json"}
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0] == keep_bytes
    assert verify_snapshot_delivery(rejected_id, DAY, root)["available"] is False
    assert not [p for p in (paths.run_dir / "instant_exports").rglob("*.tmp")]
    monkeypatch.setattr(exp.os, "link", original_link)
    retried = _export(
        root, key="manual-late", timeout_seconds=10.0, now=NOW + timedelta(seconds=1)
    )
    assert retried["reused"] is False and retried["export_id"] != rejected_id
    assert retried["record"]["source_snapshot_id"] == snapshot_id
    assert verify_snapshot_delivery(retried["export_id"], DAY, root)["available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == retried["export_id"]


def reject_marker_state(paths, export_id):
    """Read-only test view: public commit, private pending, quarantined, or absent."""

    export_root = paths.run_dir / "instant_exports"
    commit = export_root / "commits" / f"{export_id}.json"
    if commit.exists():
        return "COMMITTED" if verify_snapshot_delivery(export_id, DAY, paths.run_dir.parent)["available"] else "INVALID_COMMIT"
    for label, root in (
        ("PRIVATE_PENDING", export_root / "attempts"),
        ("QUARANTINED", paths.run_dir / "quarantine" / "instant_exports" / "attempts"),
    ):
        if not root.is_dir():
            continue
        for owner_path in root.rglob("owner.json"):
            try:
                owner = json.loads(owner_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(owner, dict) and owner.get("export_id") == export_id:
                return label
    return "ABSENT"


def test_r4_paused_after_registry_link_is_invisible_to_independent_reader(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery, load_delivery_bytes

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="paused-keep", timeout_seconds=10.0)
    keep_bytes = load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0]
    assert keep_bytes
    mono = _ManualMono()
    original_link = os.link
    entered = threading.Event()
    release = threading.Event()
    record_name = {"name": None}
    outcome = {}

    def link_then_pause(source, target, *args, **kwargs):
        target_path = Path(target)
        if target_path.parent == commits and target_path.name.startswith("exp_"):
            result = original_link(source, target, *args, **kwargs)
            record_name["name"] = target_path.name
            entered.set()
            if not release.wait(15):
                raise OSError("test reader pause timed out")
            return result
        return original_link(source, target, *args, **kwargs)

    def writer():
        try:
            outcome["result"] = _export(
                root, key="paused-new", timeout_seconds=5.0, monotonic=mono
            )
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    monkeypatch.setattr(exp.os, "link", link_then_pause)
    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        assert entered.wait(8), "writer never reached the registry link"
        assert record_name["name"] is not None
        # The public-looking record really exists and the blocking link call has
        # not returned yet while the independent interpreter reads.
        assert (commits / record_name["name"]).is_file()
        new_id = record_name["name"][:-5]
        snapshot = _run_child_json(READER_CODE, root, DAY, keep["export_id"], new_id)
        assert snapshot["new_available"] is False
        assert snapshot["new_download"] is False
        assert snapshot["new_reason"] == "SNAPSHOT_PUBLICATION_IN_PROGRESS"
        assert snapshot["old_available"] is True
        assert snapshot["latest_id"] == keep["export_id"] and snapshot["latest_available"] is True
        assert not (
            snapshot["latest_available"] and snapshot["latest_id"] == new_id
        ), snapshot
        assert snapshot["latest_id"] != new_id or not snapshot["latest_available"]
        mono.advance(6.0)
    finally:
        release.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    error = outcome.get("error")
    assert isinstance(error, exp.InstantExportError), outcome
    assert error.code == "EXPORT_TIMEOUT"
    new_id = record_name["name"][:-5]
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert verify_snapshot_delivery(new_id, DAY, root)["available"] is False
    assert load_delivery_bytes("snapshot", new_id, DAY, root)[0] is None
    assert load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0] == keep_bytes
    assert (commits / record_name["name"]).exists() is False
    # Only the earlier committed try remains in attempts; the timed-out try moved out.
    assert len(list((paths.run_dir / "instant_exports" / "attempts").rglob("workbook.xlsx"))) == 1
    assert reject_marker_state(paths, new_id) == "QUARANTINED"


CRASH_CODE = """
import os, sys
from datetime import datetime, timezone
from pathlib import Path
from app.services import instant_audit_export as exp
from app.services.incremental_audit_runtime import runtime_paths
root, day, key = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
paths = runtime_paths(day, root)
commits = (paths.run_dir / "instant_exports" / "commits").resolve()
original_link = os.link
def crash_after_link(source, target, *args, **kwargs):
    result = original_link(source, target, *args, **kwargs)
    target_path = Path(target)
    if target_path.parent == commits and target_path.name.startswith("exp_"):
        os._exit(91)
    return result
os.link = crash_after_link
exp.create_instant_snapshot_export(
    business_date=day, runtime_root=root, idempotency_key=key, timeout_seconds=20.0
)
os._exit(92)
"""


def test_r4_crash_after_public_commit_is_recoverable_and_same_key_reused(tmp_path):
    from app.services.audit_deliveries import latest_snapshot_delivery, load_delivery_bytes

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="crash-keep", timeout_seconds=10.0)
    before = {p.name for p in commits.glob("exp_*.json")}
    proc = subprocess.run(
        [sys.executable, "-B", "-c", CRASH_CODE, str(root), DAY, "crashed-key"],
        cwd=_test_repo_root(), env=_child_env(), capture_output=True,
        text=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 91, (proc.returncode, proc.stdout, proc.stderr)
    added = {p.name for p in commits.glob("exp_*.json")} - before
    assert len(added) == 1
    crashed_id = next(iter(added))[:-5]
    assert reject_marker_state(paths, crashed_id) == "COMMITTED"
    # The public atomic commit is the whole decision: it survives parent death
    # and is downloadable without any second process or late confirmation.
    snapshot = _run_child_json(READER_CODE, root, DAY, keep["export_id"], crashed_id)
    assert snapshot["new_available"] is True and snapshot["new_download"] is True
    assert snapshot["new_reason"] == "VERIFIED_REGISTERED_SNAPSHOT"
    assert snapshot["latest_id"] == crashed_id and snapshot["latest_available"] is True
    assert snapshot["old_available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == crashed_id
    assert verify_snapshot_delivery(crashed_id, DAY, root, fresh=True)["available"] is True
    assert load_delivery_bytes("snapshot", crashed_id, DAY, root)[0] is not None
    # Same-key restart finds the one positive commit and returns that same file.
    retried = _export(
        root, key="crashed-key", timeout_seconds=20.0, now=NOW + timedelta(seconds=1)
    )
    assert retried["reused"] is True and retried["export_id"] == crashed_id
    assert len(list(commits.glob("exp_*.json"))) == 2


CRASH_BEFORE_COMMIT_CODE = """
import json, os, sys
from pathlib import Path
from app.services import instant_audit_export as exp
from app.services.incremental_audit_runtime import runtime_paths
root, day, key, observation = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
commits = (runtime_paths(day, root).run_dir / "instant_exports" / "commits").resolve()
clock = [1000.0]
original_link = os.link
def die_before_public_link(source, target, *args, **kwargs):
    target_path = Path(target)
    if target_path.parent == commits and target_path.name.startswith("exp_"):
        observation.write_text(json.dumps({
            "phase": "before_public_link", "export_id": target_path.stem,
            "deadline": 1010.0, "deadline_exceeded": clock[0] >= 1010.0,
        }), encoding="utf-8")
        os._exit(93)
    return original_link(source, target, *args, **kwargs)
os.link = die_before_public_link
exp.create_instant_snapshot_export(
    business_date=day, runtime_root=root, idempotency_key=key,
    timeout_seconds=10.0, monotonic=lambda: clock[0],
)
os._exit(92)
"""


def test_r4_crash_before_public_commit_is_hidden_and_retry_quarantines(tmp_path):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    export_root = paths.run_dir / "instant_exports"
    keep = _export(root, key="before-commit-keep", timeout_seconds=10.0)
    observation = tmp_path / "before-commit-crash.json"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", CRASH_BEFORE_COMMIT_CODE,
         str(root), DAY, "before-commit-key", str(observation)],
        cwd=_test_repo_root(), env=_child_env(), capture_output=True,
        text=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 93, (proc.returncode, proc.stdout, proc.stderr)
    crash = json.loads(observation.read_text(encoding="utf-8"))
    assert crash["phase"] == "before_public_link"
    crashed_id = crash["export_id"]
    assert reject_marker_state(paths, crashed_id) == "PRIVATE_PENDING"
    assert not (export_root / "commits" / f"{crashed_id}.json").exists()
    # Fresh reader sees only the previous available snapshot; private staging is invisible.
    snapshot = _run_child_json(READER_CODE, root, DAY, keep["export_id"], crashed_id)
    assert snapshot["new_available"] is False and snapshot["new_download"] is False
    assert snapshot["latest_id"] == keep["export_id"] and snapshot["latest_available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("snapshot", crashed_id, DAY, root)[0] is None
    # The next writer proves ownership, quarantines the residue, and safely retries.
    retried = _export(
        root, key="before-commit-key", timeout_seconds=10.0, now=NOW + timedelta(seconds=1)
    )
    assert retried["reused"] is False and retried["export_id"] != crashed_id
    assert verify_snapshot_delivery(retried["export_id"], DAY, root)["available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == retried["export_id"]
    assert reject_marker_state(paths, crashed_id) == "QUARANTINED"
    quarantined = paths.run_dir / "quarantine" / "instant_exports" / "attempts"
    assert quarantined.is_dir() and any(p.name.endswith(".xlsx") for p in quarantined.rglob("*"))


def _wait_publication_idle(paths, timeout=15.0):
    from app.services.audit_deliveries import _delivery_gate_active_for_paths

    until = time.monotonic() + timeout
    while _delivery_gate_active_for_paths(paths):
        if time.monotonic() >= until:
            raise AssertionError("publication gate did not become idle")
        time.sleep(0.02)


def test_r4_post_link_validation_crossing_deadline_is_rolled_back_while_alive(tmp_path, monkeypatch):
    from app.services import audit_deliveries as deliveries
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    export_root = paths.run_dir / "instant_exports"
    commits = export_root / "commits"
    keep = _export(root, key="post-link-late-keep", timeout_seconds=10.0)
    mono = _ManualMono()
    original_verify = deliveries.verify_snapshot_delivery
    hits = []

    def verify_then_exceed_deadline(*args, **kwargs):
        result = original_verify(*args, **kwargs)
        if kwargs.get("_publication_gate_held") and not hits:
            hits.append(result["delivery_id"])
            mono.advance(5.5)
        return result

    monkeypatch.setattr(deliveries, "verify_snapshot_delivery", verify_then_exceed_deadline)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="post-link-late", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    assert len(hits) == 1
    rejected_id = hits[0]
    assert reject_marker_state(paths, rejected_id) == "QUARANTINED"
    assert {p.name for p in commits.glob("exp_*.json")} == {keep["export_id"] + ".json"}
    assert verify_snapshot_delivery(rejected_id, DAY, root)["available"] is False
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert not list(export_root.rglob("*.tmp"))
    _wait_publication_idle(paths)


EXPORT_CHILD_CODE = """
import json, os, sys, time
from app.services.instant_audit_export import create_instant_snapshot_export
root, day, key, go = sys.argv[1:5]
while not os.path.exists(go):
    time.sleep(0.01)
try:
    result = create_instant_snapshot_export(
        business_date=day, runtime_root=root, idempotency_key=key, timeout_seconds=30.0
    )
    record = result["record"]
    print("RESULT=" + json.dumps({
        "export_id": result["export_id"], "reused": result["reused"],
        "workbook_sha256": record["workbook_sha256"],
        "row_count": record["row_count"], "source_snapshot_id": record["source_snapshot_id"],
    }))
except BaseException as exc:
    print("ERROR=" + type(exc).__name__ + ":" + str(exc))
    sys.exit(2)
"""


def _parallel_exports(root, day, keys, go_path):
    children = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", EXPORT_CHILD_CODE, str(root), day, key, str(go_path)],
            cwd=_test_repo_root(), env=_child_env(), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        for key in keys
    ]
    go_path.write_text("go", encoding="ascii")
    results = []
    for child in children:
        stdout, stderr = child.communicate(timeout=90)
        assert child.returncode == 0, (child.returncode, stdout, stderr)
        result_lines = [line[7:] for line in stdout.splitlines() if line.startswith("RESULT=")]
        assert result_lines, (stdout, stderr)
        results.append(json.loads(result_lines[-1]))
    return results


def test_r4_same_key_concurrent_requests_publish_exactly_one_export(tmp_path):
    from app.services.audit_deliveries import latest_snapshot_delivery, load_delivery_bytes

    root, _, snapshot_id = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    results = _parallel_exports(root, DAY, ["same-concurrent", "same-concurrent"], tmp_path / "go")
    assert len({item["export_id"] for item in results}) == 1
    assert sorted(item["reused"] for item in results) == [False, True]
    export_id = results[0]["export_id"]
    commits = paths.run_dir / "instant_exports" / "commits"
    assert [p.name for p in commits.glob("exp_*.json")] == [export_id + ".json"]
    assert len(list((paths.run_dir / "instant_exports" / "attempts").rglob("workbook.xlsx"))) == 1
    verified = verify_snapshot_delivery(export_id, DAY, root, fresh=True)
    assert verified["available"] is True and verified["snapshot_id"] == snapshot_id
    data, _ = load_delivery_bytes("snapshot", export_id, DAY, root)
    assert data is not None and hashlib.sha256(data).hexdigest() == results[0]["workbook_sha256"]
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == export_id


def test_r4_different_key_concurrent_requests_both_publish_without_mixing(tmp_path):
    from app.services.audit_deliveries import load_delivery_bytes

    root, _, snapshot_id = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    results = _parallel_exports(root, DAY, ["tab-a", "tab-b"], tmp_path / "go")
    assert len({item["export_id"] for item in results}) == 2
    assert all(item["reused"] is False for item in results)
    assert all(item["row_count"] == 2 and item["source_snapshot_id"] == snapshot_id for item in results)
    commits = paths.run_dir / "instant_exports" / "commits"
    assert len(list(commits.glob("exp_*.json"))) == 2
    assert len(list((paths.run_dir / "instant_exports" / "attempts").rglob("workbook.xlsx"))) == 2
    for item in results:
        verified = verify_snapshot_delivery(item["export_id"], DAY, root, fresh=True)
        assert verified["available"] is True
        assert verified["workbook_sha256"] == item["workbook_sha256"]
        assert verified["row_count"] == 2 and verified["snapshot_id"] == snapshot_id
        data, _ = load_delivery_bytes("snapshot", item["export_id"], DAY, root)
        assert data is not None and hashlib.sha256(data).hexdigest() == item["workbook_sha256"]


def test_r4_private_staging_crossing_deadline_is_never_committed(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="commit-marker-keep", timeout_seconds=10.0)
    mono = _ManualMono()
    original_write = dn.write_exclusive_bytes
    hits = []

    def stage_then_exceed_deadline(path, data):
        result = original_write(path, data)
        if path.name == "record.json" and not hits:
            hits.append(json.loads(data.decode("utf-8"))["export_id"])
            mono.advance(5.5)  # record persisted, but its common budget was exhausted
        return result

    monkeypatch.setattr(dn, "write_exclusive_bytes", stage_then_exceed_deadline)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="private-stage-late", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    assert len(hits) == 1
    rejected_id = hits[0]
    assert reject_marker_state(paths, rejected_id) == "QUARANTINED"
    assert {p.name for p in commits.glob("exp_*.json")} == {keep["export_id"] + ".json"}
    assert verify_snapshot_delivery(rejected_id, DAY, root)["available"] is False
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert not [p for p in (paths.run_dir / "instant_exports").rglob("*.tmp")]


def test_r4_registry_link_disk_full_keeps_previous_export_downloadable(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="disk-full-keep", timeout_seconds=10.0)
    keep_bytes = load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0]
    original_link = os.link

    def disk_full_on_registry_link(source, target, *args, **kwargs):
        if Path(target).parent == commits:
            raise OSError(28, "simulated disk full at final registry link")
        return original_link(source, target, *args, **kwargs)

    monkeypatch.setattr(exp.os, "link", disk_full_on_registry_link)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="disk-full-new", timeout_seconds=10.0)
    assert raised.value.code == "EXPORT_REGISTRY_WRITE_FAILED"
    assert {p.name for p in commits.glob("exp_*.json")} == {keep["export_id"] + ".json"}
    assert len(list((paths.run_dir / "instant_exports" / "attempts").rglob("workbook.xlsx"))) == 1
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0] == keep_bytes
    assert not [p for p in (paths.run_dir / "instant_exports").rglob("*.tmp")]


def test_r4_idempotent_revalidation_budget_expiry_returns_timeout_without_hiding_export(
    tmp_path, monkeypatch
):
    from app.services import audit_deliveries as deliveries

    root, _, _ = _build(tmp_path)
    existing = _export(root, key="reuse-budget", timeout_seconds=10.0)
    mono = _ManualMono()
    original_verify = deliveries.verify_snapshot_delivery

    def slow_same_key_verification(*args, **kwargs):
        result = original_verify(*args, **kwargs)
        mono.advance(5.5)
        return result

    monkeypatch.setattr(deliveries, "verify_snapshot_delivery", slow_same_key_verification)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="reuse-budget", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    monkeypatch.setattr(deliveries, "verify_snapshot_delivery", original_verify)
    assert verify_snapshot_delivery(existing["export_id"], DAY, root, fresh=True)["available"] is True
    replayed = _export(root, key="reuse-budget", timeout_seconds=10.0)
    assert replayed["reused"] is True and replayed["export_id"] == existing["export_id"]


def _legacy_parts_from(root, source, *, completed_at: str | None = None):
    """Build a pre-v2 disk fixture without touching any retired public path yet."""

    paths = runtime_paths(DAY, root)
    export_id = source["export_id"]
    record = dict(source["record"])
    workbook_bytes = (paths.run_dir / record["workbook_relative_path"]).read_bytes()
    record["schema_version"] = 1
    record.pop("attempt_id", None)
    record.pop("delivery_format", None)
    record["workbook_relative_path"] = f"instant_exports/files/{export_id}.xlsx"
    if completed_at is not None:
        record["completed_at"] = completed_at
    record_bytes = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return export_id, record, workbook_bytes, record_bytes


def _install_legacy_parts(root: Path, parts) -> tuple[Path, Path, bytes, bytes]:
    export_id, _record, workbook_bytes, record_bytes = parts
    paths = runtime_paths(DAY, root)
    files = paths.run_dir / "instant_exports" / "files"
    registry = paths.run_dir / "instant_exports" / "registry"
    files.mkdir(parents=True, exist_ok=True)
    registry.mkdir(parents=True, exist_ok=True)
    workbook = files / f"{export_id}.xlsx"
    record_path = registry / f"{export_id}.json"
    workbook.write_bytes(workbook_bytes)
    record_path.write_bytes(record_bytes)
    return workbook, record_path, workbook_bytes, record_bytes


def _install_legacy_from_export(root, key, *, completed_at=None):
    source = _export(root, key=key)
    parts = _legacy_parts_from(root, source, completed_at=completed_at)
    workbook, record_path, workbook_bytes, record_bytes = _install_legacy_parts(root, parts)
    export_id = parts[0]
    (runtime_paths(DAY, root).run_dir / "instant_exports" / "commits" / f"{export_id}.json").unlink()
    return source, export_id, workbook, record_path, workbook_bytes, record_bytes


def test_r4_conflict_and_recovery_preserve_legacy_snapshot_path_bytes_idempotency(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    _source, old_id, old_wb, old_registry, old_wb_bytes, old_reg_bytes = _install_legacy_from_export(
        root, "legacy-keep", completed_at="2026-12-21T10:01:00.000+00:00"
    )
    assert verify_snapshot_delivery(old_id, DAY, root, fresh=True)["available"] is True
    assert load_delivery_bytes("snapshot", old_id, DAY, root)[0] == old_wb_bytes
    original_uuid = exp.uuid4
    monkeypatch.setattr(exp, "uuid4", lambda: SimpleNamespace(hex=old_id[4:]))
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="conflicting-new-key")
    assert raised.value.code == "EXPORT_NAME_CONFLICT"
    # The legacy file, registration and old idempotency key survive the conflict.
    assert old_wb.read_bytes() == old_wb_bytes
    assert old_registry.read_bytes() == old_reg_bytes
    assert not (commits / f"{old_id}.json").exists()
    assert verify_snapshot_delivery(old_id, DAY, root, fresh=True)["available"] is True
    assert load_delivery_bytes("snapshot", old_id, DAY, root)[0] == old_wb_bytes
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == old_id
    monkeypatch.setattr(exp, "uuid4", original_uuid)
    reused = _export(root, key="legacy-keep")
    assert reused["reused"] is True and reused["export_id"] == old_id
    # A later successful export and repeated recovery scans never claim legacy files.
    newer = _export(root, key="after-conflict", now=NOW + timedelta(hours=1))
    assert newer["reused"] is False and newer["export_id"] != old_id
    assert verify_snapshot_delivery(newer["export_id"], DAY, root)["available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == newer["export_id"]
    again = _export(root, key="repeat-recovery", now=NOW + timedelta(hours=2))
    assert again["reused"] is False
    assert old_wb.read_bytes() == old_wb_bytes and old_registry.read_bytes() == old_reg_bytes
    assert verify_snapshot_delivery(old_id, DAY, root, fresh=True)["available"] is True
    assert load_delivery_bytes("snapshot", old_id, DAY, root)[0] == old_wb_bytes
    assert _export(root, key="legacy-keep")["reused"] is True
    snapshot = _run_child_json(READER_CODE, root, DAY, old_id, newer["export_id"])
    assert snapshot["old_available"] is True and snapshot["new_available"] is True
    assert snapshot["new_download"] is True
    assert not (paths.run_dir / "instant_exports" / "delivery_tx" / f"{old_id}.json").exists()


@pytest.mark.parametrize("occupied", ["registry", "files", "delivery_tx"])
def test_r4_conflict_never_claims_existing_registry_workbook_or_transaction(tmp_path, monkeypatch, occupied):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    export_root = paths.run_dir / "instant_exports"
    keep = _export(root, key="occupied-keep")
    forced = "exp_" + "a" * 32
    target = export_root / occupied / (f"{forced}.xlsx" if occupied == "files" else f"{forced}.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    sentinel = (
        b'{"pre_existing":"must-remain-byte-identical","idempotency_key_sha256":"'
        + b"0" * 64 + b'"}'
    )
    target.write_bytes(sentinel)
    monkeypatch.setattr(exp, "uuid4", lambda: SimpleNamespace(hex="a" * 32))
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="occupied-new")
    assert raised.value.code == "EXPORT_NAME_CONFLICT"
    assert target.read_bytes() == sentinel
    assert not (export_root / "commits" / f"{forced}.json").exists()
    assert verify_snapshot_delivery(keep["export_id"], DAY, root)["available"] is True
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]


def test_r4_legacy_namespace_created_during_check_race_wins_unchanged(tmp_path, monkeypatch):
    donor_root, _, _ = _build(tmp_path / "donor")
    donor = _export(donor_root, key="race-donor")
    parts = _legacy_parts_from(donor_root, donor, completed_at="2099-01-02T00:00:00.000+00:00")
    old_id = parts[0]
    root, _, _ = _build(tmp_path / "target")
    paths = runtime_paths(DAY, root)
    export_root = paths.run_dir / "instant_exports"
    commits = export_root / "commits"
    keep = _export(root, key="race-keep")
    original_link = os.link
    original_uuid = exp.uuid4
    raced = []

    def create_legacy_then_link(source, target, *args, **kwargs):
        target_path = Path(target)
        if target_path.parent == commits and target_path.name == old_id + ".json" and not raced:
            raced.append(_install_legacy_parts(root, parts))
        return original_link(source, target, *args, **kwargs)

    monkeypatch.setattr(exp.os, "link", create_legacy_then_link)
    monkeypatch.setattr(exp, "uuid4", lambda: SimpleNamespace(hex=old_id[4:]))
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="race-loser")
    assert raised.value.code == "EXPORT_NAME_CONFLICT"
    assert len(raced) == 1
    workbook, record_path, workbook_bytes, record_bytes = raced[0]
    assert workbook.read_bytes() == workbook_bytes and record_path.read_bytes() == record_bytes
    assert not (commits / f"{old_id}.json").exists()
    assert verify_snapshot_delivery(old_id, DAY, root, fresh=True)["available"] is True
    assert load_delivery_bytes("snapshot", old_id, DAY, root)[0] == workbook_bytes
    assert verify_snapshot_delivery(keep["export_id"], DAY, root)["available"] is True
    monkeypatch.setattr(exp.os, "link", original_link)
    monkeypatch.setattr(exp, "uuid4", original_uuid)
    newer = _export(root, key="race-after", now=NOW + timedelta(seconds=1))
    assert verify_snapshot_delivery(newer["export_id"], DAY, root)["available"] is True
    assert workbook.read_bytes() == workbook_bytes and record_path.read_bytes() == record_bytes


def test_r4_replaced_orphan_is_not_claimed_and_recovery_is_idempotent(tmp_path):
    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    export_root = paths.run_dir / "instant_exports"
    keep = _export(root, key="orphan-keep")
    observation = tmp_path / "orphan.json"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", CRASH_BEFORE_COMMIT_CODE,
         str(root), DAY, "orphan-key", str(observation)],
        cwd=_test_repo_root(), env=_child_env(), capture_output=True,
        text=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 93, (proc.returncode, proc.stdout, proc.stderr)
    crashed_id = json.loads(observation.read_text(encoding="utf-8"))["export_id"]
    orphan = next(
        owner.parent for owner in (export_root / "attempts").glob("*/owner.json")
        if json.loads(owner.read_text(encoding="utf-8")).get("export_id") == crashed_id
    )
    workbook = orphan / "workbook.xlsx"
    replaced = b"third party replaced this private file"
    workbook.write_bytes(replaced)
    assert _export(root, key="orphan-key", now=NOW + timedelta(seconds=1))["reused"] is False
    assert workbook.read_bytes() == replaced
    assert orphan.is_dir()
    assert verify_snapshot_delivery(keep["export_id"], DAY, root)["available"] is True
    assert _export(root, key="orphan-again", now=NOW + timedelta(seconds=2))["reused"] is False
    assert workbook.read_bytes() == replaced and orphan.is_dir()
    assert not list((paths.run_dir / "quarantine").rglob("*" + crashed_id + "*")) if (paths.run_dir / "quarantine").exists() else True


def test_r4_fix03_confirmed_tx_is_pending_not_promoted_or_moved(tmp_path):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    keep = _export(root, key="tx-keep")
    _source, old_id, old_wb, old_registry, old_wb_bytes, old_reg_bytes = _install_legacy_from_export(
        root, "ambiguous-confirmed", completed_at="2099-01-03T00:00:00.000+00:00"
    )
    tx = paths.run_dir / "instant_exports" / "delivery_tx" / f"{old_id}.json"
    tx.parent.mkdir(parents=True, exist_ok=True)
    tx.write_text('{"schema_version":1,"export_id":"%s","business_date":"%s","state":"CONFIRMED"}' % (old_id, DAY), encoding="utf-8")
    checked = verify_snapshot_delivery(old_id, DAY, root, fresh=True)
    assert checked["available"] is False
    assert checked["reason_code"] == "SNAPSHOT_LEGACY_PUBLICATION_UNVERIFIED"
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("snapshot", old_id, DAY, root)[0] is None
    newer = _export(root, key="tx-after", now=NOW + timedelta(seconds=1))
    assert newer["reused"] is False and newer["export_id"] != old_id
    assert old_wb.read_bytes() == old_wb_bytes and old_registry.read_bytes() == old_reg_bytes
    assert tx.is_file()
    assert verify_snapshot_delivery(old_id, DAY, root)["reason_code"] == "SNAPSHOT_LEGACY_PUBLICATION_UNVERIFIED"


def test_r4_invalid_v2_commit_never_falls_back_to_legacy_for_same_id(tmp_path):
    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    exported = _export(root, key="tamper-commit")
    export_id = exported["export_id"]
    parts = _legacy_parts_from(root, exported)
    _install_legacy_parts(root, parts)
    commit_path = paths.run_dir / "instant_exports" / "commits" / f"{export_id}.json"
    commit = json.loads(commit_path.read_text(encoding="utf-8"))
    commit.pop("record_sha256")
    commit_path.write_text(json.dumps(commit), encoding="utf-8")
    checked = verify_snapshot_delivery(export_id, DAY, root, fresh=True)
    assert checked["available"] is False
    assert checked["reason_code"] == "SNAPSHOT_COMMIT_INVALID"
    assert load_delivery_bytes("snapshot", export_id, DAY, root)[0] is None


def test_r4_timeout_revocation_stays_fail_closed_if_unlink_and_move_fail(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="revoke-keep", timeout_seconds=10.0)
    mono = _ManualMono()
    original_link = os.link
    original_unlink = Path.unlink
    original_replace = os.replace
    hits = []

    def link_then_late(source, target, *args, **kwargs):
        result = original_link(source, target, *args, **kwargs)
        if Path(target).parent == commits and not hits:
            hits.append(Path(target).stem)
            mono.advance(5.5)
        return result

    def refuse_unlink(self, *args, **kwargs):
        if hits and self == commits / f"{hits[0]}.json":
            raise PermissionError("injected: unlink unavailable during rollback")
        return original_unlink(self, *args, **kwargs)

    def refuse_move(source, target, *args, **kwargs):
        if hits and Path(source) == commits / f"{hits[0]}.json":
            raise PermissionError("injected: move unavailable during rollback")
        return original_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(exp.os, "link", link_then_late)
    monkeypatch.setattr(Path, "unlink", refuse_unlink)
    monkeypatch.setattr(exp.os, "replace", refuse_move)
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="revoke-fail-closed", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    rejected_id = hits[0]
    assert verify_snapshot_delivery(rejected_id, DAY, root, fresh=True)["available"] is False
    assert verify_snapshot_delivery(rejected_id, DAY, root, fresh=True)["reason_code"] == "SNAPSHOT_PUBLICATION_REVOKED"
    assert list((paths.run_dir / "instant_exports" / "revocations").glob("att_*.json"))
    assert load_delivery_bytes("snapshot", rejected_id, DAY, root)[0] is None
    assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    monkeypatch.setattr(exp.os, "link", original_link)
    monkeypatch.setattr(Path, "unlink", original_unlink)
    monkeypatch.setattr(exp.os, "replace", original_replace)
    retried = _export(root, key="revoke-fail-closed", timeout_seconds=10.0)
    assert retried["reused"] is False and retried["export_id"] != rejected_id
    assert verify_snapshot_delivery(retried["export_id"], DAY, root)["available"] is True


def test_r4_existing_v2_commit_stays_downloadable_during_same_id_conflict(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="same-id-keep")
    keep_bytes = load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0]
    assert keep_bytes
    original_link = os.link
    entered = threading.Event()
    release = threading.Event()
    outcome = {}

    def pause_conflicting_link(source, target, *args, **kwargs):
        target_path = Path(target)
        if target_path.parent == commits and target_path.name == keep["export_id"] + ".json":
            entered.set()
            assert release.wait(15)
        return original_link(source, target, *args, **kwargs)

    def writer():
        try:
            _export(root, key="same-id-conflict")
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    monkeypatch.setattr(exp.os, "link", pause_conflicting_link)
    monkeypatch.setattr(exp, "uuid4", lambda: SimpleNamespace(hex=keep["export_id"][4:]))
    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        assert entered.wait(8)
        # Gate is held for the failed new attempt, but the old committed attempt
        # is not the tentative one and must remain available/downloadable/latest.
        assert verify_snapshot_delivery(keep["export_id"], DAY, root, fresh=True)["available"] is True
        assert load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0] == keep_bytes
        assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    finally:
        release.set()
        thread.join(timeout=20)
    assert isinstance(outcome.get("error"), exp.InstantExportError)
    assert outcome["error"].code == "EXPORT_NAME_CONFLICT"
    assert load_delivery_bytes("snapshot", keep["export_id"], DAY, root)[0] == keep_bytes


class _WinExclusiveHandle:
    """Real Windows handle with explicit share mode; denies what share omits."""

    def __init__(self, path: Path, share: int, *, directory: bool = False):
        if os.name != "nt":
            pytest.skip("Windows file sharing semantics required")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
            wt.DWORD, wt.DWORD, wt.HANDLE,
        ]
        kernel.CreateFileW.restype = wt.HANDLE
        kernel.CloseHandle.argtypes = [wt.HANDLE]
        kernel.CloseHandle.restype = wt.BOOL
        self._close = kernel.CloseHandle
        flags = 0x02000000 if directory else 0  # FILE_FLAG_BACKUP_SEMANTICS
        handle = kernel.CreateFileW(
            str(path), 0x80000000, share, None, 3, flags, None
        )
        if handle in (None, 0, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle

    def close(self) -> None:
        if getattr(self, "handle", None):
            self._close(self.handle)
            self.handle = None


def test_r4_p1_locked_commit_and_attempt_dir_never_timeout_with_visible_export(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="p1-keep", timeout_seconds=10.0)
    mono = _ManualMono(1000.0)
    original_link = os.link
    holds: list[_WinExclusiveHandle] = []
    locked: list[str] = []

    def link_then_hold_and_expire(source, target, *args, **kwargs):
        result = original_link(source, target, *args, **kwargs)
        target_path = Path(target)
        if not holds and target_path.parent == commits and target_path.name != keep["export_id"] + ".json":
            locked.append(target_path.stem)
            holds.append(_WinExclusiveHandle(target_path, 1))  # read only, no write/delete
            holds.append(_WinExclusiveHandle(Path(source).parent, 3, directory=True))  # no rename/delete
            mono.advance(5.5)
        return result

    monkeypatch.setattr(exp.os, "link", link_then_hold_and_expire)
    try:
        with pytest.raises(exp.InstantExportError) as raised:
            _export(root, key="p1-key", timeout_seconds=5.0, monotonic=mono)
        assert raised.value.code == "EXPORT_TIMEOUT"
        rejected = locked[0]
        checked = verify_snapshot_delivery(rejected, DAY, root, fresh=True)
        assert checked["available"] is False
        assert checked["reason_code"] == "SNAPSHOT_PUBLICATION_REVOKED"
        assert load_delivery_bytes("snapshot", rejected, DAY, root)[0] is None
        assert latest_snapshot_delivery(DAY, root)["delivery_id"] == keep["export_id"]
        commit_payload = json.loads((commits / f"{rejected}.json").read_bytes())
        assert (paths.run_dir / "instant_exports" / "revocations" / f"{commit_payload['attempt_id']}.json").is_file()
        # The revoked commit is visible garbage only to its tombstone; same-key retry must be new.
        retried = _export(root, key="p1-key", timeout_seconds=10.0, now=NOW + timedelta(seconds=1))
        assert retried["reused"] is False and retried["export_id"] != rejected
        assert verify_snapshot_delivery(retried["export_id"], DAY, root, fresh=True)["available"] is True
        assert latest_snapshot_delivery(DAY, root)["delivery_id"] == retried["export_id"]
    finally:
        for hold in holds:
            hold.close()


@pytest.mark.parametrize("locked_name", ["record", "commit"])
def test_r4_p2_unreadable_existing_registration_refuses_duplicate_until_released(
    tmp_path, locked_name
):
    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    first = _export(root, key="same-locked-key", timeout_seconds=10.0)
    commit_path = paths.run_dir / "instant_exports" / "commits" / f"{first['export_id']}.json"
    commit = json.loads(commit_path.read_text(encoding="utf-8"))
    record_path = paths.run_dir / "instant_exports" / "attempts" / commit["attempt_id"] / "record.json"
    handle = _WinExclusiveHandle(commit_path if locked_name == "commit" else record_path, 0)
    try:
        with pytest.raises(exp.InstantExportError) as raised:
            _export(root, key="same-locked-key", timeout_seconds=10.0)
        assert raised.value.code == "EXPORT_REGISTRY_UNVERIFIABLE"
        assert raised.value.status == 503
        assert [p.name for p in (paths.run_dir / "instant_exports" / "commits").glob("exp_*.json")] == [first["export_id"] + ".json"]
    finally:
        handle.close()
    replayed = _export(root, key="same-locked-key", timeout_seconds=10.0)
    assert replayed["reused"] is True and replayed["export_id"] == first["export_id"]
    assert load_delivery_bytes("snapshot", first["export_id"], DAY, root)[0] is not None


@pytest.mark.parametrize("tamper", ["other_hash", "uppercase_hash"])
def test_r4_p2_one_damaged_commit_binding_field_still_blocks_same_key_duplicate(
    tmp_path, tamper
):
    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    first = _export(root, key="binding-key", timeout_seconds=10.0)
    commit_path = paths.run_dir / "instant_exports" / "commits" / f"{first['export_id']}.json"
    original = commit_path.read_bytes()
    changed = json.loads(original.decode("utf-8"))
    if tamper == "other_hash":
        changed["idempotency_key_sha256"] = "f" * 64
    else:
        changed["idempotency_key_sha256"] = changed["idempotency_key_sha256"].upper()
    commit_path.write_bytes(json.dumps(changed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    assert verify_snapshot_delivery(first["export_id"], DAY, root, fresh=True)["available"] is False
    assert load_delivery_bytes("snapshot", first["export_id"], DAY, root)[0] is None
    attempts = paths.run_dir / "instant_exports" / "attempts"
    attempt_names = sorted(p.name for p in attempts.iterdir() if p.is_dir())
    with pytest.raises(exp.InstantExportError) as raised:
        _export(root, key="binding-key", timeout_seconds=10.0)
    assert raised.value.code == "REGISTERED_EXPORT_UNAVAILABLE"
    assert raised.value.status == 409
    assert [p.name for p in (paths.run_dir / "instant_exports" / "commits").glob("exp_*.json")] == [first["export_id"] + ".json"]
    assert sorted(p.name for p in attempts.iterdir() if p.is_dir()) == attempt_names
    commit_path.write_bytes(original)
    replayed = _export(root, key="binding-key", timeout_seconds=10.0)
    assert replayed["reused"] is True and replayed["export_id"] == first["export_id"]
    assert load_delivery_bytes("snapshot", first["export_id"], DAY, root)[0] is not None


def test_r4_p3_stage_timings_are_distinct_and_externally_reconciled(tmp_path):
    root, _, _ = _build(tmp_path)
    started = time.perf_counter()
    result = _export(root, key="timing-honest", timeout_seconds=10.0)
    external_ms = (time.perf_counter() - started) * 1000.0
    timings = result["record"]["timings_ms"]
    three = {k: timings[k] for k in ("pre_register_ms", "register_ms", "total_server_ms")}
    assert all(value > 0 for value in three.values())
    assert len(set(three.values())) == 3
    assert three["total_server_ms"] >= three["pre_register_ms"]
    assert three["total_server_ms"] >= three["register_ms"]
    assert abs(three["total_server_ms"] - (three["pre_register_ms"] + three["register_ms"])) <= 0.003
    assert three["total_server_ms"] <= round(external_ms, 3) + 0.001
    paths = runtime_paths(DAY, root)
    commit = json.loads((paths.run_dir / "instant_exports" / "commits" / f"{result['export_id']}.json").read_text(encoding="utf-8"))
    stored = json.loads((paths.run_dir / "instant_exports" / "attempts" / commit["attempt_id"] / "record.json").read_text(encoding="utf-8"))
    assert stored["timings_ms"]["pre_register_ms"] == three["pre_register_ms"]
    # The immutable pre-commit record cannot know future durations; only the returned view adds them.
    assert "register_ms" not in stored["timings_ms"]
    assert "total_server_ms" not in stored["timings_ms"]


def test_r4_unrevocable_late_commit_returns_success_instead_of_contradictory_timeout(tmp_path, monkeypatch):
    from app.services.audit_deliveries import latest_snapshot_delivery

    root, _, _ = _build(tmp_path)
    paths = runtime_paths(DAY, root)
    commits = paths.run_dir / "instant_exports" / "commits"
    keep = _export(root, key="unrevocable-keep", timeout_seconds=10.0)
    mono = _ManualMono(1000.0)
    original_link = os.link
    holds: list[_WinExclusiveHandle] = []

    def link_then_lock_and_expire(source, target, *args, **kwargs):
        result = original_link(source, target, *args, **kwargs)
        target_path = Path(target)
        if not holds and target_path.parent == commits and target_path.name != keep["export_id"] + ".json":
            holds.append(_WinExclusiveHandle(target_path, 1))
            holds.append(_WinExclusiveHandle(Path(source).parent, 3, directory=True))
            mono.advance(5.5)
        return result

    monkeypatch.setattr(exp.os, "link", link_then_lock_and_expire)
    monkeypatch.setattr(dn, "revoke_attempt", lambda *a, **k: False)
    try:
        result = _export(
            root, key="unrevocable-key", timeout_seconds=5.0, monotonic=mono,
            now=NOW + timedelta(seconds=1),
        )
        assert result["reused"] is False and mono() >= 1005.0
        assert verify_snapshot_delivery(result["export_id"], DAY, root, fresh=True)["available"] is True
        assert load_delivery_bytes("snapshot", result["export_id"], DAY, root)[0] is not None
        assert latest_snapshot_delivery(DAY, root)["delivery_id"] == result["export_id"]
        assert _export(root, key="unrevocable-key", timeout_seconds=10.0)["reused"] is True
    finally:
        for hold in holds:
            hold.close()
