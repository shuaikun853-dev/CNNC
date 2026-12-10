"""RED/GREEN: price plausibility review (no global price cap).

Scope A findings 10/12/14 (recon R4): a page/crawl price that is a 100x-style
unit/scale anomaly must become a persisted MANUAL-REVIEW state (价格异常待复核),
never a silent "成功" that drives REJECT_BOTH.  The format gate
(``valid_page_price_result``) stays format-only: plausibility is a separate
dimension, so missing-price accounting / completeness are not touched.
"""
from __future__ import annotations

import json
from decimal import Decimal

from openpyxl import load_workbook

from app.services.price_review import (
    DEFAULT_DOCUMENT_MEDIAN_LIMIT,
    DEFAULT_MIN_DOCUMENT_SAMPLE,
    DEFAULT_RATIO_LIMIT,
    classify_price_review,
    document_price_distribution,
)
from app.services.saas_audit_core import build_records
from app.workflows.work_01_saas_approval_json_audit import (
    audit_saas_approval_records,
)
from scripts.audit_saas_excel_file import (
    _display_header,
    _display_value,
    apply_crawl_results_to_rows,
    run_main,
    write_audit_workbook,
)


def _attrs(*pairs):
    return [{"propName": name, "propValue": value} for name, value in pairs]


_115281_ATTRS = _attrs(
    ("品牌", "宝克"),
    ("名称", "中性笔"),
    ("型号", "PC1888"),
    ("包装规格", "12支/盒"),
    ("销售单位", "盒"),
    ("单位换算系数", "1:12"),
    ("基本计量单位名称", "个"),
)

_PACKAGING_ATTRS = _attrs(("包装规格", "12支/盒"), ("销售单位", "盒"))


def _pending_row(**overrides):
    row = {
        "vCommodityId": "doc-1",
        "queryStr": "阀门 DN20",
        "skuName": "阀门 DN20",
        "skuId": "100237336261",
        "vendorName": "comix",
        "shopName": "comix",
        "price": "16.93",
        "extLink": "https://www.example.com/product-A",
        "modelAuditResult": "1",
        "isMatch": "1",
        "createTime": "2026-12-01 00:00:00",
        "updateTime": "2026-12-01 00:00:00",
    }
    row.update(overrides)
    return row


def _write_json(tmp_path, name, rows):
    path = tmp_path / name
    payload = {"rspCode": "0000", "count": len(rows), "rows": rows, "success": True}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _run_workbook(tmp_path, row, customer_price="9.00"):
    saas_path = _write_json(tmp_path, "saas.json", [row])
    cust_path = _write_json(
        tmp_path,
        "customer.json",
        [
            {
                "documentId": row["vCommodityId"],
                "fourCategoryId": "06049901",
                "fourCategoryName": "其他",
                "referencePrice": customer_price,
            }
        ],
    )
    out = tmp_path / "out.xlsx"
    result = run_main(
        output_xlsx=out,
        input_saas_json=saas_path,
        input_customer_json=cust_path,
    )
    return out, result


def _record_result(*, page_price, saas_price, customer_price, attributes=(), **row_overrides):
    row = _pending_row(
        price=str(saas_price),
        customerPrice=str(customer_price),
        customerAttributes=list(attributes),
        **row_overrides,
    )
    records = build_records([row], [{}])
    response = audit_saas_approval_records(records, use_model=False, use_crawl_result=False)
    return records, response.record_results[0]


# ---------------------------------------------------------------------------
# pure classification
# ---------------------------------------------------------------------------


def test_valid_page_price_result_has_no_global_price_cap():
    """Constraint: no global price ceiling.  A high price is only implausible
    relative to evidence (SaaS / customer / same document), never by itself."""
    decision = classify_price_review(
        page_price=Decimal("5000"),
        page_price_status="OK",
        saas_price=Decimal("5100"),
        customer_price=Decimal("5200"),
        document_distribution=document_price_distribution(
            [Decimal("4900"), Decimal("5000"), Decimal("5100")]
        ),
    )
    assert decision.status == "OK"
    assert decision.review_required is False
    assert decision.evidence  # evidence is still persisted for auditability


def test_comix_3271_43_vs_saas_16_93_is_ratio_anomaly_review():
    decision = classify_price_review(
        page_price=Decimal("3271.43"),
        page_price_status="OK",
        saas_price=Decimal("16.93"),
        customer_price=Decimal("9.00"),
        page_price_source="batch_sql:comix",
    )
    assert decision.status == "RATIO_ANOMALY"
    assert decision.review_required is True
    assert decision.metrics["ratio_vs_saas"] > DEFAULT_RATIO_LIMIT
    assert decision.metrics["ratio_vs_customer"] > DEFAULT_RATIO_LIMIT
    joined = "；".join(decision.evidence)
    assert "batch_sql:comix" in joined
    assert "ratio_vs_saas" in joined
    assert "price_review.thresholds" in joined
    assert "价格异常待复核" in decision.reason


def test_comix_3571_43_vs_saas_39_57_is_ratio_anomaly_review():
    decision = classify_price_review(
        page_price=Decimal("3571.43"),
        page_price_status="OK",
        saas_price=Decimal("39.57"),
        customer_price=Decimal("13.50"),
        page_price_source="batch_sql:comix",
    )
    assert decision.status == "RATIO_ANOMALY"
    assert decision.review_required is True
    assert decision.metrics["ratio_vs_saas"] > DEFAULT_RATIO_LIMIT


def test_same_document_distribution_anomaly_is_review():
    distribution = document_price_distribution(
        [Decimal("20.00"), Decimal("21.00"), Decimal("19.50"), Decimal("20.50"), Decimal("20.25")]
    )
    decision = classify_price_review(
        page_price=Decimal("1500"),
        page_price_status="OK",
        saas_price=Decimal("1600"),
        customer_price=Decimal("1700"),
        document_distribution=distribution,
    )
    assert decision.status == "DOCUMENT_DISTRIBUTION_ANOMALY"
    assert decision.review_required is True
    assert distribution.sample_count == 5
    assert decision.metrics["document_sample"] >= DEFAULT_MIN_DOCUMENT_SAMPLE
    assert decision.metrics["document_ratio"] > DEFAULT_DOCUMENT_MEDIAN_LIMIT


def test_normal_price_is_ok_and_not_reviewed():
    decision = classify_price_review(
        page_price=Decimal("90"),
        page_price_status="OK",
        saas_price=Decimal("95"),
        customer_price=Decimal("100"),
        document_distribution=document_price_distribution(
            [Decimal("88"), Decimal("90"), Decimal("92"), Decimal("95"), Decimal("89")]
        ),
    )
    assert decision.status == "OK"
    assert decision.review_required is False
    assert "比值" not in decision.reason


def test_anomaly_evidence_persists_source_ratio_distribution_and_flags():
    decision = classify_price_review(
        page_price=Decimal("3271.43"),
        page_price_status="OK",
        saas_price=Decimal("16.93"),
        customer_price=Decimal("9.00"),
        document_distribution=document_price_distribution(
            [Decimal("16.00"), Decimal("17.00"), Decimal("18.00"), Decimal("16.50"), Decimal("17.50")]
        ),
        page_price_source="batch_sql:comix",
    )
    metrics = decision.metrics
    assert metrics["page_price"] == Decimal("3271.43")
    assert metrics["saas_price"] == Decimal("16.93")
    assert metrics["customer_price"] == Decimal("9.00")
    assert metrics["page_price_source"] == "batch_sql:comix"
    assert metrics["flags"]
    joined = "；".join(decision.evidence)
    for marker in (
        "price_review.page_price=",
        "price_review.ratio_vs_saas=",
        "price_review.document_sample=",
        "price_review.anomaly_score=",
        "price_review.flags=",
    ):
        assert marker in joined, marker


# ---------------------------------------------------------------------------
# incremental workflow path: overlay page price drives the narrative columns
# ---------------------------------------------------------------------------


def _overlay_row(**overrides):
    row = _pending_row(
        price="2.00",
        customerPrice="33.50",
        customerAttributes=list(_115281_ATTRS),
        queryStr="宝克 中性笔 PC1888 12支/盒 销售单位：盒 （中性笔） （计量单位：个）",
        skuName="宝克 PC1888中性笔 黑色签字水笔0.7mm粗头办公学习写字用",
        __page_price_value=Decimal("20.25"),
        __page_price_status="OK",
        __page_price_source="batch_sql:lxwl",
    )
    row.update(overrides)
    return row


def test_incremental_overlay_page_price_recomputes_narrative_columns():
    row = _pending_row(
        price="16.93",
        customerPrice="9.00",
        __page_price_value=Decimal("3271.43"),
        __page_price_status="OK",
        __page_price_source="batch_sql:comix",
    )
    records = build_records([row], [{}])
    assert records[0].page_actual_price == Decimal("3271.43")
    assert records[0].pagePriceSource == "batch_sql:comix"

    result = audit_saas_approval_records(
        records, use_model=False, use_crawl_result=False
    ).record_results[0]
    assert result.price_check == "RATIO_ANOMALY"
    assert result.price_vs_customer_check == "PAGE_PRICE_UNDER_REVIEW"
    assert result.primary_action.value == "MANUAL_CHECK"
    assert "REJECT" not in result.primary_action.value
    assert "缺少页面实际价格" not in result.reason
    joined = "；".join(result.evidence)
    assert "batch_sql:comix" in joined
    assert "ratio_vs_saas" in joined


def test_incremental_115281_narrative_uses_unit_basis_not_missing_price():
    row = _overlay_row()
    records = build_records([row], [{}])
    result = audit_saas_approval_records(
        records, use_model=False, use_crawl_result=False
    ).record_results[0]
    assert result.price_check == "UNIT_MISMATCH"
    assert result.price_vs_customer_check == "PAGE_PRICE_UNDER_REVIEW"
    assert result.primary_action.value == "MANUAL_CHECK"
    assert "缺少页面实际价格" not in result.reason
    joined = "；".join(result.evidence)
    assert "1:12" in joined
    assert "24.00" in joined
    assert "PRICE_UNDER_REVIEW" not in result.reason


# ---------------------------------------------------------------------------
# full STEP_1 workbook path: the writer recomputes the same operation
# ---------------------------------------------------------------------------


def _row_cells(ws):
    headers = [str(cell.value or "") for cell in ws[1]]
    return headers


def _cell_value(ws, headers, column):
    return ws.cell(row=2, column=headers.index(_display_header(column)) + 1).value


def test_workbook_ratio_outlier_row_columns_agree_manual_review_not_reject(tmp_path):
    row = _pending_row()
    out, result = _run_workbook(tmp_path, row, customer_price="9.00")
    apply_crawl_results_to_rows(
        result["rows"],
        result["enriched"],
        result["audit_response"],
        crawl_results_by_url={
            row["extLink"]: {
                "page_price_value": Decimal("3271.43"),
                "page_price_status": "OK",
                "page_price_source": "batch_sql:comix",
            }
        },
        crawler_process_failed=False,
    )
    write_audit_workbook(
        out, result["headers"], result["rows"], result["enriched"], result["audit_response"]
    )
    workbook = load_workbook(str(out))
    ws = workbook["record_results"]
    headers = _row_cells(ws)
    assert _cell_value(ws, headers, "final_decision") == _display_value("MANUAL_REVIEW")
    assert _cell_value(ws, headers, "price_check") == _display_value("RATIO_ANOMALY")
    assert _cell_value(ws, headers, "page_vs_customer_check") == _display_value(
        "PAGE_PRICE_UNDER_REVIEW"
    )
    assert _cell_value(ws, headers, "price_changed") == _display_value("PRICE_UNDER_REVIEW")
    reason = str(_cell_value(ws, headers, "reason"))
    evidence = str(_cell_value(ws, headers, "evidence"))
    assert "缺少页面实际价格" not in reason
    assert "比值" in reason
    assert "客户价格为空" not in evidence
    assert "batch_sql:comix" in evidence
    assert "ratio_vs_saas" in evidence
    whole_row = " ".join(
        str(ws.cell(row=2, column=index).value or "") for index in range(1, len(headers) + 1)
    )
    assert "REJECT_BOTH" not in whole_row
    assert "建议驳回" not in whole_row
    workbook.close()


def test_workbook_115281_unit_basis_columns_not_bare_price_change_reject(tmp_path):
    row = _pending_row(
        vCommodityId="doc-115281",
        price="2.00",
        queryStr="宝克 中性笔 PC1888 12支/盒 销售单位：盒 （中性笔） （计量单位：个）",
        skuName="宝克 PC1888中性笔 黑色签字水笔0.7mm粗头办公学习写字用",
        extLink="https://www.example.com/product-115281",
    )
    out, result = _run_workbook(tmp_path, row, customer_price="33.50")
    # Detail-stage verified attributes are projected onto the enriched row.
    result["enriched"][0]["customerAttributes"] = list(_115281_ATTRS)
    apply_crawl_results_to_rows(
        result["rows"],
        result["enriched"],
        result["audit_response"],
        crawl_results_by_url={
            row["extLink"]: {
                "page_price_value": Decimal("20.25"),
                "page_price_status": "OK",
                "page_price_source": "batch_sql:lxwl",
            }
        },
        crawler_process_failed=False,
    )
    write_audit_workbook(
        out, result["headers"], result["rows"], result["enriched"], result["audit_response"]
    )
    workbook = load_workbook(str(out))
    ws = workbook["record_results"]
    headers = _row_cells(ws)
    assert _cell_value(ws, headers, "final_decision") == _display_value("MANUAL_REVIEW")
    assert _cell_value(ws, headers, "price_check") == _display_value("UNIT_MISMATCH")
    assert _cell_value(ws, headers, "price_changed") == _display_value("PRICE_UNDER_REVIEW")
    assert _cell_value(ws, headers, "page_vs_customer_check") == _display_value(
        "PAGE_PRICE_UNDER_REVIEW"
    )
    reason = str(_cell_value(ws, headers, "reason"))
    evidence = str(_cell_value(ws, headers, "evidence"))
    assert "缺少页面实际价格" not in reason
    assert "单位" in reason
    assert "1:12" in evidence
    assert "24.00" in evidence
    whole_row = " ".join(
        str(ws.cell(row=2, column=index).value or "") for index in range(1, len(headers) + 1)
    )
    assert "REJECT_PRICE_CHANGED" not in whole_row
    assert "建议驳回" not in whole_row
    workbook.close()
