"""Second-audit regression: packaging rule, detail-only evidence, file entry.

Three fixes:

1. packaging quantity / sales unit are presented first and the frozen prompt
   states the box-vs-piece rule (prompt contract moved to v2);
2. a list-level ``specs`` array can no longer substitute for missing detail
   attribute evidence;
3. the normal one-shot file entry selects the new policy, fetches/verifies
   detail attributes (even with an existing price), and never calls the model
   without verified evidence.

All tests are offline: injected transports only.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from app.services import saas_audit_core
from app.services import title_match_model_adapter as adapter
from app.services.customer_match_attributes import (
    AttributeEvidenceError,
    attribute_evidence_is_verified,
    verify_detail_attribute_evidence,
)
from app.schemas.workflow import SaasSameProductApprovalItem
from app.services.incremental_audit_runtime import _detail_worker
from app.services.same_product_match_policy import (
    BINARY_INSTRUCTION_SHA256,
    BINARY_POLICY_VERSION,
    BINARY_PROMPT_CONTRACT_TAG,
    BINARY_PROMPT_HASH,
    build_binary_prompt_text,
    load_same_product_policy,
    model_input_fingerprint,
)
from app.workflows.incremental_price_audit import TickConfig, _model_cache_attributes_key
from scripts.audit_saas_excel_file import (
    _resolve_file_entry_policy,
    build_records,
    enrich_rows_with_customer_price,
    run_audit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DATE = "2026-11-24"
MODEL = "offline-test"

#: Prompt hash of the previous release (packaging rule absent).  Kept to prove
#: that a prompt change moves the cache key and invalidates old evidence.
OLD_PROMPT_HASH = "sha256:0224f623718458463c5a79ce8b2c6c416691751f8e6c889f1026ac39654d3a2d"
OLD_INSTRUCTION_SHA256 = "50b33bc9a629c531c3211a7363b6f5ecbbf9f4789dfac26e905d3967c9b0cd13"

REAL_QUERY = "3M 砂纸打磨片 236U 100片/盒 销售单位：盒 （砂纸打磨片\\Φ125 120目） （计量单位：个）"
REAL_SKU_PIECE = "3M 236U 背绒打磨片 5寸 120目 计价单位:片"
ATTRS = [
    {"propName": "品牌", "propValue": "3M"},
    {"propName": "名称", "propValue": "砂纸打磨片"},
    {"propName": "型号", "propValue": "236U"},
    {"propName": "规格", "propValue": "Φ125"},
    {"propName": "粒度", "propValue": "120目"},
    {"propName": "包装规格", "propValue": "100片/盒"},
    {"propName": "销售单位", "propValue": "盒"},
]
LIST_SPECS = [{"propName": "品牌", "propValue": "list-only"}]
LIST_ROW = {
    "documentId": "doc-1",
    "fourCategoryId": "cat-1",
    "matchingPolicy": BINARY_POLICY_VERSION,
    "specs": LIST_SPECS,
}


# ---------------------------------------------------------------------------
# Fix 1: packaging evidence priority and contract move
# ---------------------------------------------------------------------------
def test_prompt_contract_moved_and_states_the_packaging_rule() -> None:
    assert BINARY_INSTRUCTION_SHA256 != OLD_INSTRUCTION_SHA256
    assert BINARY_PROMPT_HASH != OLD_PROMPT_HASH
    assert BINARY_PROMPT_CONTRACT_TAG.endswith("packaging-unit-priority-v2")
    from app.services.same_product_match_policy import _BINARY_INSTRUCTION

    assert "100片/盒" in _BINARY_INSTRUCTION
    assert "计价口径" in _BINARY_INSTRUCTION
    assert "普通单件单位别称不单独判否" in _BINARY_INSTRUCTION


def test_packaging_group_is_presented_before_technical_specs() -> None:
    prompt = build_binary_prompt_text(REAL_QUERY, REAL_SKU_PIECE, ATTRS)
    body = json.loads(prompt.split("\n", 1)[1])
    assert list(body["中核商品"]["属性"]) == ["技术身份", "包装与销售配置", "技术规格"]
    assert body["中核商品"]["属性"]["包装与销售配置"] == [
        {"propName": "包装规格", "propValue": "100片/盒"},
        {"propName": "销售单位", "propValue": "盒"},
    ]
    assert body["商城商品"]["标题"] == REAL_SKU_PIECE
    # The packaging group appears before the technical specs in the raw JSON.
    assert prompt.index('"包装与销售配置"') < prompt.index('"技术规格"')


def test_prompt_change_invalidates_the_old_model_cache_key(tmp_path: Path) -> None:
    policy = load_same_product_policy(REPO_ROOT, DATE).with_model(MODEL)
    row = {
        "queryStr": REAL_QUERY,
        "skuName": REAL_SKU_PIECE,
        "customerAttributes": ATTRS,
        "matchingPolicy": policy.policy_version,
    }
    attributes_key = saas_audit_core.customer_attribute_cache_key(
        saas_audit_core.collect_customer_attributes(row)
    )
    old_key = saas_audit_core.model_fingerprint(row, MODEL, OLD_PROMPT_HASH, "s1", attributes_key=attributes_key)
    new_key = saas_audit_core.model_fingerprint(
        row, MODEL, adapter.BINARY_PROMPT_VERSION, "s1", attributes_key=attributes_key
    )
    assert old_key != new_key
    # The durable stage key is what actually changes, so an old SUCCESS cannot
    # be reused: a different fingerprint resets the row to PENDING.
    config = TickConfig(business_date=DATE, matching_policy=policy, model_name=MODEL)
    assert _model_cache_attributes_key(config, row) == attributes_key
    # The model identity is part of the actual-input fingerprint: another model
    # can never reuse the same evidence.
    assert model_input_fingerprint(
        policy, MODEL, REAL_QUERY, REAL_SKU_PIECE, ATTRS
    ) != model_input_fingerprint(policy, "another-model", REAL_QUERY, REAL_SKU_PIECE, ATTRS)


# ---------------------------------------------------------------------------
# Fix 2: detail-only attribute verification
# ---------------------------------------------------------------------------
def test_list_specs_cannot_substitute_for_missing_detail_container() -> None:
    payload = {"rspCode": "0000", "data": {"documentId": "doc-1", "fourCategoryId": "cat-1", "referencePrice": "25"}}
    with pytest.raises(AttributeEvidenceError, match="no specs/materialSpecs"):
        verify_detail_attribute_evidence(
            payload, LIST_ROW, document_id="doc-1", category_id="cat-1"
        )


def test_list_specs_cannot_substitute_for_unknown_detail_container() -> None:
    payload = {
        "rspCode": "0000",
        "data": {
            "documentId": "doc-1",
            "fourCategoryId": "cat-1",
            "referencePrice": "25",
            "unknownSpecifications": [{"propName": "型号", "propValue": "B"}],
        },
    }
    with pytest.raises(AttributeEvidenceError, match="no specs/materialSpecs"):
        verify_detail_attribute_evidence(
            payload, LIST_ROW, document_id="doc-1", category_id="cat-1"
        )


def test_detail_legal_empty_array_is_verified_and_merges_the_list_row() -> None:
    payload = {
        "rspCode": "0000",
        "data": {
            "documentId": "doc-1",
            "fourCategoryId": "cat-1",
            "referencePrice": "25",
            "specs": [],
            "materialSpecs": [],
        },
    }
    evidence = verify_detail_attribute_evidence(
        payload, LIST_ROW, document_id="doc-1", category_id="cat-1"
    )
    assert evidence["attributeStatus"] == "VERIFIED"
    assert evidence["attributeSource"] == "DETAIL+LIST"
    assert evidence["customerAttributes"] == LIST_SPECS
    assert evidence["attributeEvidence"]["detailEmpty"] is True
    assert evidence["attributeEvidence"]["listContainers"] == [
        {"field": "specs", "count": 1}
    ]
    assert evidence["rawAttributeSources"][0]["field"] == "specs"
    assert evidence["rawListAttributeSources"][0]["items"] == LIST_SPECS
    assert attribute_evidence_is_verified(evidence)


def test_worker_rejects_list_only_evidence_and_keeps_raw_detail() -> None:
    worker = _detail_worker({}, request_interval_seconds=0.0)
    row = {**LIST_ROW, "customerPrice": "25"}
    payload = {"rspCode": "0000", "data": {"documentId": "doc-1", "fourCategoryId": "cat-1", "referencePrice": "25"}}
    with patch(
        "app.services.incremental_audit_runtime.call_detail_api",
        return_value={"ok": True, "payload": payload},
    ) as transport:
        with pytest.raises(AttributeEvidenceError):
            worker(row, 5)
    assert transport.call_count == 1


# ---------------------------------------------------------------------------
# Fix 3: one-shot file entry
# ---------------------------------------------------------------------------
def _detail_payload(document_id: str = "doc-1", **extra):
    data = {
        "documentId": document_id,
        "fourCategoryId": "cat-1",
        "referencePrice": "40",
        "specs": [{"propName": "型号", "propValue": "236U"}],
        "materialSpecs": [],
    }
    data.update(extra)
    return {"rspCode": "0000", "data": data}


def _file_row(**extra):
    row = {
        "documentId": "doc-1",
        "fourCategoryId": "cat-1",
        "queryStr": REAL_QUERY,
        "skuName": REAL_SKU_PIECE,
        "matchingPolicy": BINARY_POLICY_VERSION,
    }
    row.update(extra)
    return row


def test_file_entry_fetches_detail_even_with_an_existing_price() -> None:
    row = _file_row(customerPrice="25")
    with patch(
        "scripts.audit_saas_excel_file.call_detail_api", return_value={"ok": True, "payload": _detail_payload()}
    ) as transport:
        enriched = enrich_rows_with_customer_price([row], {}, "documentId", "fourCategoryId")
    assert transport.call_count == 1
    assert enriched[0]["customerPriceStatus"] == "EXISTS"
    assert str(enriched[0]["customerPrice"]) == "25"
    assert attribute_evidence_is_verified(enriched[0])


def test_file_entry_legacy_keeps_skipping_detail_for_an_existing_price() -> None:
    row = _file_row(customerPrice="25", matchingPolicy="legacy")
    with patch("scripts.audit_saas_excel_file.call_detail_api") as transport:
        enriched = enrich_rows_with_customer_price([row], {}, "documentId", "fourCategoryId")
    assert transport.call_count == 0
    assert enriched[0]["customerPriceStatus"] == "EXISTS"
    assert "attributeStatus" not in enriched[0]


def test_file_entry_shared_detail_cache_does_not_cross_row_prices() -> None:
    rows = [
        _file_row(customerPrice="25", skuId="sku-1"),
        _file_row(customerPrice="31", skuId="sku-2"),
        _file_row(skuId="sku-3"),
    ]
    with patch(
        "scripts.audit_saas_excel_file.call_detail_api", return_value={"ok": True, "payload": _detail_payload()}
    ) as transport:
        enriched = enrich_rows_with_customer_price(rows, {}, "documentId", "fourCategoryId")
    assert transport.call_count == 1  # same document/category shares the detail call
    assert str(enriched[0]["customerPrice"]) == "25"
    assert str(enriched[1]["customerPrice"]) == "31"
    assert str(enriched[2]["customerPrice"]) == "40"  # detail price for the row without one
    assert all(attribute_evidence_is_verified(info) for info in enriched)


def test_file_entry_detail_failure_stays_technical_and_skips_the_model() -> None:
    row = _file_row(customerPrice="25")
    with patch(
        "scripts.audit_saas_excel_file.call_detail_api", return_value={"ok": False, "error": "offline"}
    ):
        enriched = enrich_rows_with_customer_price([row], {}, "documentId", "fourCategoryId")
    assert enriched[0]["attributeStatus"] == "UNVERIFIED"
    records = build_records([row], enriched)
    assert records[0].attributeStatus == "UNVERIFIED"
    assert records[0].customerAttributes == []
    assert str(records[0].customerPrice) == "25"
    with patch("app.workflows.work_01_saas_approval_json_audit.call_title_match_model") as model_call:
        response = run_audit(records, use_model=True)
    assert model_call.call_count == 0
    assert response.record_results[0].title_match_result == "MODEL_UNAVAILABLE"


def test_file_entry_runs_the_shared_binary_prompt_and_attributes() -> None:
    row = _file_row()
    with patch(
        "scripts.audit_saas_excel_file.call_detail_api", return_value={"ok": True, "payload": _detail_payload()}
    ):
        enriched = enrich_rows_with_customer_price([row], {}, "documentId", "fourCategoryId")
    records = build_records([row], enriched)
    assert records[0].matchingPolicy == BINARY_POLICY_VERSION
    assert records[0].attributeStatus == "VERIFIED"
    assert records[0].customerAttributes
    captured: list[adapter.TitleMatchModelRequest] = []

    def fake_call(request, *args, **kwargs):
        captured.append(request)
        return adapter.TitleMatchModelResult(match_result="NOT_SAME", reason="包装数量未体现")

    with patch(
        "app.workflows.work_01_saas_approval_json_audit.call_title_match_model", side_effect=fake_call
    ):
        response = run_audit(records, use_model=True)
    assert len(captured) == 1
    assert captured[0].policy_version == BINARY_POLICY_VERSION
    assert captured[0].customer_attributes
    prompt = adapter.build_binary_prompt(captured[0])
    assert '"包装与销售配置"' in prompt
    assert prompt.index('"包装与销售配置"') < prompt.index('"技术规格"')
    assert response.record_results[0].title_match_result == "NOT_SAME"


def test_file_entry_policy_resolution(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "scripts.audit_saas_excel_file.ROOT", REPO_ROOT, raising=False
    )
    assert _resolve_file_entry_policy("legacy", DATE) is None
    policy = _resolve_file_entry_policy("attributes_binary_v1", DATE)
    assert policy is not None and policy.is_binary
    # Before the effective date the explicit choice is refused instead of
    # silently degrading to title-only matching.
    with pytest.raises(ValueError, match="not effective"):
        _resolve_file_entry_policy("attributes_binary_v1", "2026-11-23")
    assert _resolve_file_entry_policy("auto", "2026-11-23") is None


def test_file_entry_legacy_audit_unchanged_without_model_evidence() -> None:
    legacy = SaasSameProductApprovalItem(
        vCommodityId="v-1", skuId="s-1", queryStr=REAL_QUERY, skuName=REAL_SKU_PIECE, matchingPolicy="legacy"
    )
    captured: list[adapter.TitleMatchModelRequest] = []

    def fake_call(request, *args, **kwargs):
        captured.append(request)
        return adapter.TitleMatchModelResult(match_result="SAME", reason="legacy path")

    with patch(
        "app.workflows.work_01_saas_approval_json_audit.call_title_match_model", side_effect=fake_call
    ):
        response = run_audit([legacy], use_model=True)
    assert len(captured) == 1
    assert captured[0].policy_version == "legacy"
    assert response.record_results[0].title_match_result == "SAME"


def test_run_main_binary_checkpoints_and_writes_formal_workbook(tmp_path, monkeypatch):
    from openpyxl import Workbook, load_workbook
    from app.services.title_match_checkpoint import load_title_model_checkpoint
    from app.services.title_match_calibration import CALIBRATED_MODEL
    from scripts import audit_saas_excel_file as cli

    book = Workbook()
    sheet = book.active
    sheet.append(["documentId", "vCommodityId", "fourCategoryId", "skuId", "queryStr",
                  "skuName", "customerPrice", "modelAuditResult"])
    sheet.append(["doc-1", "doc-1", "cat-1", "sku-1", REAL_QUERY, REAL_SKU_PIECE, 25, "1"])
    sheet.append(["doc-2", "doc-2", "cat-1", "sku-2", REAL_QUERY, REAL_SKU_PIECE, 31, "1"])
    input_xlsx = tmp_path / "binary_input.xlsx"
    book.save(input_xlsx)
    book.close()
    output = tmp_path / "binary_output.xlsx"
    monkeypatch.setattr(cli, "load_curl_file", lambda _: {})
    monkeypatch.setattr(cli, "call_detail_api", lambda _curl, doc, _cat, **kw:
                        {"ok": True, "payload": _detail_payload()} if doc == "doc-1" else {"ok": False})
    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "offline")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", CALIBRATED_MODEL)
    wire = json.dumps({"是否同款": "不是同款", "原因": "盒和片的计价口径冲突"}, ensure_ascii=False)

    with patch.object(adapter, "_post_model_payload", return_value=wire) as model:
        obtained = cli.run_main(output, input_xlsx=input_xlsx, curl_file=tmp_path / "offline.curl",
                                use_model=True, same_product_policy=BINARY_POLICY_VERSION, business_date=DATE)
    assert model.call_count == 1
    assert [row.title_match_result for row in obtained["audit_response"].record_results] == [
        "NOT_SAME", "MODEL_UNAVAILABLE"
    ]
    checkpoint = tmp_path / "binary_output_title_model_checkpoint"
    restored = load_title_model_checkpoint(checkpoint)
    assert [result.match_result for result in restored.values()] == ["NOT_SAME"]
    workbook = load_workbook(output, read_only=True)
    assert workbook["record_results"].max_row == 3
    workbook.close()

    from app.services.title_match_checkpoint import TitleModelCheckpointError, _sha

    result_file = checkpoint / "results.jsonl"
    entry = json.loads(result_file.read_text(encoding="utf-8"))
    entry.pop("sha256")
    entry["result"]["reason"] = "与原始模型回包不一致"
    entry["sha256"] = _sha(entry)
    result_file.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    with pytest.raises(TitleModelCheckpointError, match="differs from its raw model response"):
        load_title_model_checkpoint(checkpoint)


def test_file_entry_shared_detail_keeps_list_attributes_row_local() -> None:
    rows = [
        _file_row(customerPrice="25", skuId="sku-1", specs=[{"propName": "颜色", "propValue": "白"}]),
        _file_row(customerPrice="31", skuId="sku-2", specs=[{"propName": "颜色", "propValue": "黑"}]),
    ]
    with patch(
        "scripts.audit_saas_excel_file.call_detail_api", return_value={"ok": True, "payload": _detail_payload()}
    ) as transport:
        enriched = enrich_rows_with_customer_price(rows, {}, "documentId", "fourCategoryId")
    records = build_records(rows, enriched)
    assert transport.call_count == 1
    assert [[a["propValue"] for a in record.customerAttributes if a["propName"] == "颜色"]
            for record in records] == [["白"], ["黑"]]
    assert [str(record.customerPrice) for record in records] == ["25", "31"]


def test_file_entry_requires_model_when_binary_policy_is_selected(tmp_path):
    from scripts.audit_saas_excel_file import run_main

    output = tmp_path / "should_not_exist.xlsx"
    with pytest.raises(ValueError, match="--use-model"):
        run_main(output, input_xlsx=tmp_path / "unused.xlsx",
                 same_product_policy=BINARY_POLICY_VERSION, business_date=DATE)
    assert not output.exists()
