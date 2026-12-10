"""RED/GREEN: unit-aware price comparison + deterministic packaging contract.

Scope A findings 11/13 (recon R4):
* `单位换算系数` (1:12) must be consumed; a box/box-sale row must never be
  silently compared 1:1 with a per-piece SaaS price.  For lxwl SKU 115281
  (SaaS 2.00, page 20.25 box price, factor 1:12) the columns must state the
  normalized unit basis and the row must not be a bare price-change reject.
* 宝克 PC1888 12支/盒 / 销售单位=盒 is a required identity dimension.  A model
  SAME whose reason ignores packaging must be vetoed deterministically when
  the mall title does not prove the packaging quantity.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.schemas.workflow import SaasSameProductApprovalItem
from app.services.price_review import (
    UNIT_MISMATCH,
    UNIT_UNKNOWN,
    classify_price_review,
    compute_price_columns,
    normalized_price_comparison,
    parse_sale_unit_context,
)
from app.services.title_match_hard_rules import evaluate_binary_contract_guard
from app.services.title_match_model_adapter import TitleMatchModelResult
from app.workflows.work_01_saas_approval_json_audit import (
    audit_saas_approval_item,
    audit_saas_approval_records,
)
import app.workflows.work_01_saas_approval_json_audit as audit_mod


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

_115281_QUERY = "宝克 中性笔 PC1888 12支/盒 销售单位：盒 （中性笔） （计量单位：个）"
_MALL_TITLE_NO_PACKAGING = "宝克 PC1888中性笔 黑色签字水笔0.7mm粗头办公学习写字用"
_MALL_TITLE_WITH_PACKAGING = "宝克 PC1888中性笔 黑色 12支/盒 0.7mm"


# ---------------------------------------------------------------------------
# Sale-unit context parsing (单位换算系数 1:12)
# ---------------------------------------------------------------------------


def test_parse_sale_unit_context_from_115281_attributes():
    context = parse_sale_unit_context(_115281_ATTRS)
    assert context.packaging_spec == "12支/盒"
    assert context.sale_unit == "盒"
    assert context.base_unit == "个"
    assert context.pack_size == 12
    assert context.proven is True
    assert "1:12" in context.summary()


def test_parse_sale_unit_context_without_packaging_is_not_proven():
    context = parse_sale_unit_context([{"propName": "品牌", "propValue": "宝克"}])
    assert context.proven is False
    assert context.pack_size is None


# ---------------------------------------------------------------------------
# Unit-aware comparison: normalized basis, never a silent 1:1
# ---------------------------------------------------------------------------


def test_unit_factor_normalizes_saas_price_to_sale_unit_basis():
    comparison = normalized_price_comparison(
        saas_price=Decimal("2.00"),
        page_price=Decimal("20.25"),
        unit_context=parse_sale_unit_context(_115281_ATTRS),
    )
    assert comparison.status == UNIT_MISMATCH
    assert comparison.review_required is True
    assert comparison.normalized_saas_price == Decimal("24.00")
    assert comparison.normalized_page_price == Decimal("20.25")
    assert comparison.raw_ratio == Decimal("10.125")
    assert abs(comparison.normalized_delta) == Decimal("0.15625")
    assert "盒" in comparison.basis
    assert "1:12" in comparison.basis


def test_115281_comparison_is_manual_review_not_bare_price_change_reject():
    columns = compute_price_columns(
        saas_price=Decimal("2.00"),
        page_price=Decimal("20.25"),
        page_price_status="OK",
        customer_price=Decimal("33.50"),
        customer_attributes=_115281_ATTRS,
        page_price_source="batch_sql:lxwl",
    )
    assert columns.review_required is True
    assert columns.columns["final_decision"] == "MANUAL_REVIEW"
    assert columns.columns["price_changed"] == "PRICE_UNDER_REVIEW"
    assert columns.columns["page_vs_customer_check"] == "PAGE_PRICE_UNDER_REVIEW"
    assert columns.price_review is not None
    assert columns.price_review.status == UNIT_MISMATCH
    joined = "；".join(columns.price_review.evidence)
    assert "1:12" in joined
    assert "24.00" in joined
    assert "盒" in joined


def test_unit_unknown_goes_to_manual_review_not_reject():
    unknown_attrs = _attrs(("销售单位", "盒"), ("基本计量单位名称", "个"))
    decision = classify_price_review(
        page_price=Decimal("20.25"),
        page_price_status="OK",
        saas_price=Decimal("2.00"),
        customer_price=Decimal("33.50"),
        customer_attributes=unknown_attrs,
    )
    assert decision.status == UNIT_UNKNOWN
    assert decision.review_required is True
    assert "单位" in decision.reason


def test_single_piece_units_stay_one_to_one():
    columns = compute_price_columns(
        saas_price=Decimal("12.00"),
        page_price=Decimal("12.00"),
        page_price_status="OK",
        customer_price=Decimal("20.00"),
        customer_attributes=_attrs(("包装规格", "1个/盒"), ("销售单位", "个")),
    )
    assert columns.review_required is False
    assert columns.columns["price_changed"] == "UNCHANGED"
    assert columns.columns["final_decision"] == "PASS"


# ---------------------------------------------------------------------------
# Deterministic packaging contract guard (binary model path)
# ---------------------------------------------------------------------------


def test_binary_contract_guard_vetoes_missing_packaging_quantity():
    reason = evaluate_binary_contract_guard(
        _115281_QUERY, _MALL_TITLE_NO_PACKAGING, _115281_ATTRS
    )
    assert reason is not None
    assert "包装" in reason
    assert "12" in reason


def test_binary_contract_guard_keeps_packaging_expressed_same():
    assert (
        evaluate_binary_contract_guard(
            _115281_QUERY, _MALL_TITLE_WITH_PACKAGING, _115281_ATTRS
        )
        is None
    )


def test_binary_contract_guard_uses_customer_attribute_when_title_omits_it():
    reason = evaluate_binary_contract_guard(
        "宝克 中性笔 PC1888",
        _MALL_TITLE_NO_PACKAGING,
        _115281_ATTRS,
    )
    assert reason is not None
    assert "包装" in reason


def test_binary_contract_guard_no_packaging_evidence_never_vetoes():
    assert (
        evaluate_binary_contract_guard(
            "阀门 DN20",
            "阀门 DN20 内丝球阀",
            [{"propName": "品牌", "propValue": "某品牌"}],
        )
        is None
    )


def _binary_item(**overrides):
    data = {
        "vCommodityId": "doc-115281",
        "queryStr": _115281_QUERY,
        "skuName": _MALL_TITLE_NO_PACKAGING,
        "skuId": "sku-115281",
        "vendorName": "lxwl",
        "shopName": "lxwl",
        "price": "2.00",
        "extLink": "https://www.example.com/115281",
        "matchingPolicy": "attributes_binary_v1",
        "attributeStatus": "VERIFIED",
        "customerAttributes": list(_115281_ATTRS),
        "modelAuditResult": "1",
        "isMatch": "1",
        "createTime": "2026-12-01 00:00:00",
        "updateTime": "2026-12-01 00:00:00",
    }
    data.update(overrides)
    return SaasSameProductApprovalItem(**data)


def test_binary_model_same_ignoring_packaging_cannot_stay_same():
    item = _binary_item()
    result = audit_saas_approval_item(
        item,
        use_model=False,
        use_link_audit=False,
        use_crawl_result=False,
        title_model_result=TitleMatchModelResult(
            match_result="SAME",
            confidence=0.95,
            reason="品牌为宝克，型号PC1888，名称中性笔，书写粗细0.7mm均一致，符合同款条件",
        ),
    )
    assert result.title_match_result == "NOT_SAME"
    joined = "；".join(result.evidence) + "；" + result.reason
    assert "包装" in joined
    assert result.primary_action.value == "REJECT"


def test_binary_model_same_with_packaging_expressed_stays_same():
    item = _binary_item(skuName=_MALL_TITLE_WITH_PACKAGING)
    result = audit_saas_approval_item(
        item,
        use_model=False,
        use_link_audit=False,
        use_crawl_result=False,
        title_model_result=TitleMatchModelResult(
            match_result="SAME", confidence=0.95, reason="型号与包装一致"
        ),
    )
    assert result.title_match_result == "SAME"


def test_binary_path_records_enforce_packaging_guard_via_precomputed_results():
    """The real binary incremental/full path hands precomputed model results to
    audit_saas_approval_records; the deterministic guard must run there."""
    item = _binary_item()
    precomputed = {
        audit_mod._title_model_cache_key(item): TitleMatchModelResult(
            match_result="SAME",
            confidence=0.95,
            reason="型号一致",
        )
    }
    response = audit_saas_approval_records(
        [item],
        use_model=False,
        use_link_audit=False,
        use_crawl_result=False,
        precomputed_title_model_results=precomputed,
    )
    assert response.record_results[0].title_match_result == "NOT_SAME"
    assert "包装" in "；".join(response.record_results[0].evidence)


# ---------------------------------------------------------------------------
# Adapter-level guard: direct binary-model consumers must not receive an
# unguarded SAME either (calibration/tools/tests bypass the audit layer).
# ---------------------------------------------------------------------------


def _binary_adapter_request():
    from app.services import title_match_model_adapter as adapter_mod
    from app.services.same_product_match_policy import BINARY_POLICY_VERSION

    return adapter_mod, adapter_mod.TitleMatchModelRequest(
        query_str=_115281_QUERY,
        sku_name=_MALL_TITLE_NO_PACKAGING,
        customer_attributes=_115281_ATTRS,
        policy_version=BINARY_POLICY_VERSION,
    )


def test_binary_adapter_vetoes_model_same_that_ignores_packaging(monkeypatch):
    """The binary adapter itself must fail closed on packaging, not only the
    audit layer: a direct caller receiving SAME would publish a wrong identity."""
    import json

    adapter_mod, request = _binary_adapter_request()
    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://example.invalid/v1/chat/completions")
    monkeypatch.setattr(
        adapter_mod,
        "_post_model_payload",
        lambda payload, timeout_seconds=None: json.dumps(
            {"是否同款": "是同款", "原因": "品牌型号名称一致"}, ensure_ascii=False
        ),
    )

    result = adapter_mod.call_title_match_model(request)

    assert result.match_result == "NOT_SAME"
    assert "包装" in result.reason
    assert result.binary_guard_version == adapter_mod.BINARY_CONTRACT_GUARD_VERSION


def test_binary_adapter_keeps_same_when_packaging_is_expressed(monkeypatch):
    import json

    adapter_mod, request = _binary_adapter_request()
    request = request.model_copy(update={"sku_name": _MALL_TITLE_WITH_PACKAGING})
    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://example.invalid/v1/chat/completions")
    monkeypatch.setattr(
        adapter_mod,
        "_post_model_payload",
        lambda payload, timeout_seconds=None: json.dumps(
            {"是否同款": "是同款", "原因": "型号与包装一致 12支/盒"}, ensure_ascii=False
        ),
    )

    result = adapter_mod.call_title_match_model(request)

    assert result.match_result == "SAME"
    assert result.binary_guard_version == adapter_mod.BINARY_CONTRACT_GUARD_VERSION


_SINGLE_PIECE_ATTRS = _attrs(
    ("品牌", "砂威"),
    ("名称", "砂轮切割片"),
    ("型号", "41-WA/F300R8BF"),
    ("包装规格", "1片/片"),
    ("销售单位", "片"),
    ("附件", "不含"),
)


def test_single_piece_packaging_is_the_base_unit_not_a_packaging_requirement():
    """`1片/片` / 销售单位=片 is the base unit: it must not veto ordinary titles.

    Only a real multi-piece multiplier (12支/盒) makes mall packaging evidence
    mandatory; otherwise most normal single-piece products would fail closed.
    """
    assert (
        evaluate_binary_contract_guard(
            "砂威 砂轮切割片", "砂威 替代款 砂轮切割片 400*3.2*32mm", _SINGLE_PIECE_ATTRS
        )
        is None
    )
    # The real multi-pack requirement still fails closed.
    assert (
        evaluate_binary_contract_guard(
            "宝克 中性笔 PC1888 12支/盒", _MALL_TITLE_NO_PACKAGING, _115281_ATTRS
        )
        is not None
    )

