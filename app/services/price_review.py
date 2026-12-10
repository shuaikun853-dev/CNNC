"""Pure price-plausibility and sale-unit-basis review decisions (Scope A).

Two independent dimensions are kept apart on purpose (recon R4 A-02/A-03/A-11):

* ``page_price_status`` keeps meaning "the crawl produced a usable value";
  plausibility is *not* smuggled into it, so missing-price counting and the
  completeness state machine are untouched.
* ``price_review`` answers "is that value trustworthy enough to drive a
  business reject?".  A 100x-style unit/scale anomaly or a box-vs-piece unit
  ambiguity becomes a ``review_required`` decision with persisted evidence
  (source, ratios, same-document distribution, anomaly score/flags).  It never
  repairs, caps or auto-rejects a price and it never applies a global ceiling.

The module is pure: no I/O, no environment, no workbook objects.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from app.services.saas_audit_core import (
    compute_final_decision,
    compute_over_30_check,
    compute_price_changed,
    compute_saas_price_vs_customer,
)

PRICE_REVIEW_VERSION = "price-review-v1"

DEFAULT_RATIO_LIMIT = Decimal("50")
DEFAULT_DOCUMENT_MEDIAN_LIMIT = Decimal("50")
DEFAULT_MIN_DOCUMENT_SAMPLE = 5
DEFAULT_PRICE_CHANGED_TOLERANCE = Decimal("0.01")

# review status vocabulary (display names live in the Excel writer)
STATUS_OK = "OK"
STATUS_RATIO_ANOMALY = "RATIO_ANOMALY"
STATUS_DOCUMENT_DISTRIBUTION_ANOMALY = "DOCUMENT_DISTRIBUTION_ANOMALY"
STATUS_UNIT_MISMATCH = "UNIT_MISMATCH"
STATUS_UNIT_UNKNOWN = "UNIT_UNKNOWN"
STATUS_NO_PAGE_PRICE = "NO_PAGE_PRICE"

#: short aliases used by callers/tests
RATIO_ANOMALY = STATUS_RATIO_ANOMALY
DOCUMENT_DISTRIBUTION_ANOMALY = STATUS_DOCUMENT_DISTRIBUTION_ANOMALY
UNIT_MISMATCH = STATUS_UNIT_MISMATCH
UNIT_UNKNOWN = STATUS_UNIT_UNKNOWN

PAGE_PRICE_UNDER_REVIEW = "PAGE_PRICE_UNDER_REVIEW"
PRICE_UNDER_REVIEW = "PRICE_UNDER_REVIEW"
FINAL_MANUAL_REVIEW = "MANUAL_REVIEW"

# bands used to decide whether the 1:1 comparison and the unit-normalized
# comparison tell the same story; disagreement is a review, never an auto reject.
_BAND_UNCHANGED = "UNCHANGED"
_BAND_WITHIN_30 = "WITHIN_30"
_BAND_BEYOND_30 = "BEYOND_30"
_BAND_RATIO_ANOMALY = "RATIO_ANOMALY"

_PIECE_UNITS = "枚片张支个只把根贴粒颗卷份双对台本册"
_PACKAGE_UNITS = "盒箱包套袋罐瓶桶提"
_PACK_DENOMINATOR_RE = re.compile(
    rf"(\d+)\s*[{_PIECE_UNITS}]\s*[/每]\s*[{_PACKAGE_UNITS}]"
)
_PACK_SUFFIX_RE = re.compile(rf"(\d+)\s*[{_PIECE_UNITS}]\s*装")
_FACTOR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[:：]\s*(\d+(?:\.\d+)?)")
_PLAIN_COUNT_RE = re.compile(r"^\s*(\d+)\s*$")

SALE_UNIT_NAMES = ("销售单位", "销售单位名称")
BASE_UNIT_NAMES = ("基本计量单位名称", "基本计量单位", "计量单位")
PACKAGING_NAMES = ("包装规格",)
CONVERSION_NAMES = ("单位换算系数", "换算系数")


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _fmt(value: Decimal | None) -> str:
    return "" if value is None else format(value, "f")


def _attributes_map(attributes: Sequence[Mapping[str, Any]] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in attributes or ():
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("propName") or "").strip()
        if not name:
            continue
        value = item.get("propValue")
        result.setdefault(name, str(value).strip() if value is not None else "")
    return result


def _first_value(attributes: Mapping[str, str], names: Sequence[str]) -> str:
    for name in names:
        value = attributes.get(name)
        if value:
            return value
    return ""


def _parse_pack_count(text: str) -> int | None:
    if not text:
        return None
    normalized = str(text)
    for pattern in (_PACK_DENOMINATOR_RE, _PACK_SUFFIX_RE):
        match = pattern.search(normalized)
        if match:
            try:
                value = int(match.group(1))
            except ValueError:
                continue
            if value > 1:
                return value
    return None


def _parse_conversion_factor(text: str) -> int | None:
    if not text:
        return None
    match = _FACTOR_RE.search(str(text))
    if match:
        try:
            sale_side = Decimal(match.group(1))
            base_side = Decimal(match.group(2))
        except InvalidOperation:
            return None
        if sale_side > 0 and base_side > 0 and base_side > sale_side and base_side == base_side.to_integral_value():
            value = int(base_side / sale_side)
            return value if value > 1 else None
        return None
    plain = _PLAIN_COUNT_RE.match(str(text))
    if plain:
        value = int(plain.group(1))
        return value if value > 1 else None
    return None


@dataclass(frozen=True)
class SaleUnitContext:
    """The recorded sale-unit basis of one customer row."""

    packaging_spec: str = ""
    sale_unit: str = ""
    base_unit: str = ""
    pack_size: int | None = None
    factor_text: str = ""
    proven: bool = False
    source: str = ""

    def summary(self) -> str:
        parts: list[str] = []
        if self.packaging_spec:
            parts.append(f"包装规格={self.packaging_spec}")
        if self.sale_unit:
            parts.append(f"销售单位={self.sale_unit}")
        if self.base_unit:
            parts.append(f"基本单位={self.base_unit}")
        if self.pack_size:
            parts.append(f"1:{self.pack_size}")
        if self.factor_text:
            parts.append(f"换算系数={self.factor_text}")
        return "；".join(parts)


def parse_sale_unit_context(
    customer_attributes: Sequence[Mapping[str, Any]] | None,
) -> SaleUnitContext:
    """Parse ``包装规格 / 销售单位 / 单位换算系数 / 基本计量单位名称``.

    Multi-piece pricing is *proven* only when a real pack count can be derived
    (from the conversion factor or from the packaging spec); a bare sale unit
    alone never triggers the unit path.
    """
    attributes = _attributes_map(customer_attributes)
    packaging_spec = _first_value(attributes, PACKAGING_NAMES)
    sale_unit = _first_value(attributes, SALE_UNIT_NAMES)
    base_unit = _first_value(attributes, BASE_UNIT_NAMES)
    factor_text = _first_value(attributes, CONVERSION_NAMES)
    pack_size = _parse_conversion_factor(factor_text)
    source = "单位换算系数" if pack_size is not None else ""
    if pack_size is None:
        pack_size = _parse_pack_count(packaging_spec)
        if pack_size is not None:
            source = "包装规格"
    if pack_size is None:
        pack_size = _parse_pack_count(_first_value(attributes, SALE_UNIT_NAMES))
        if pack_size is not None:
            source = "销售单位"
    # A recorded sale unit that differs from the base unit is already proven
    # multi-unit pricing; the exact factor may still be unknown (UNIT_UNKNOWN).
    unit_basis_differs = bool(sale_unit and base_unit and sale_unit != base_unit)
    proven = pack_size is not None or unit_basis_differs
    return SaleUnitContext(
        packaging_spec=packaging_spec,
        sale_unit=sale_unit,
        base_unit=base_unit,
        pack_size=pack_size,
        factor_text=factor_text,
        proven=proven,
        source=source,
    )


@dataclass(frozen=True)
class DocumentPriceDistribution:
    """Same-document page-price distribution used for plausibility review."""

    document_id: str = ""
    prices: tuple[Decimal, ...] = ()
    sample_count: int = 0
    median: Decimal | None = None
    minimum: Decimal | None = None
    maximum: Decimal | None = None


def document_price_distribution(
    prices: Sequence[Any], *, document_id: str = ""
) -> DocumentPriceDistribution:
    values: list[Decimal] = []
    for raw in prices:
        value = _decimal(raw)
        if value is None or value <= 0:
            continue
        values.append(value)
    if not values:
        return DocumentPriceDistribution(document_id=str(document_id or ""))
    ordered = sorted(values)
    middle = len(ordered) // 2
    median = (
        ordered[middle]
        if len(ordered) % 2
        else (ordered[middle - 1] + ordered[middle]) / Decimal("2")
    )
    return DocumentPriceDistribution(
        document_id=str(document_id or ""),
        prices=tuple(values),
        sample_count=len(values),
        median=median,
        minimum=ordered[0],
        maximum=ordered[-1],
    )


def build_document_price_distributions(
    items: Sequence[tuple[str, Decimal | None]],
) -> dict[str, DocumentPriceDistribution]:
    grouped: dict[str, list[Decimal]] = {}
    for document_id, price in items:
        key = str(document_id or "").strip()
        value = _decimal(price)
        if not key or value is None or value <= 0:
            continue
        grouped.setdefault(key, []).append(value)
    return {
        document_id: document_price_distribution(prices, document_id=document_id)
        for document_id, prices in grouped.items()
    }


@dataclass(frozen=True)
class ReviewThresholds:
    ratio_limit: Decimal = DEFAULT_RATIO_LIMIT
    document_median_limit: Decimal = DEFAULT_DOCUMENT_MEDIAN_LIMIT
    min_document_sample: int = DEFAULT_MIN_DOCUMENT_SAMPLE
    price_changed_tolerance: Decimal = DEFAULT_PRICE_CHANGED_TOLERANCE


DEFAULT_THRESHOLDS = ReviewThresholds()


@dataclass(frozen=True)
class UnitPriceComparison:
    """1:1 vs unit-normalized comparison evidence for one row."""

    status: str
    review_required: bool
    basis: str = ""
    raw_ratio: Decimal | None = None
    normalized_page_price: Decimal | None = None
    normalized_saas_price: Decimal | None = None
    normalized_delta: Decimal | None = None
    raw_band: str = ""
    normalized_band: str = ""
    evidence: tuple[str, ...] = ()


def _price_band(
    delta: Decimal | None, thresholds: ReviewThresholds
) -> str:
    if delta is None:
        return _BAND_UNCHANGED
    absolute = abs(delta)
    if absolute <= thresholds.price_changed_tolerance:
        return _BAND_UNCHANGED
    if absolute <= Decimal("0.30"):
        return _BAND_WITHIN_30
    if absolute <= thresholds.ratio_limit:
        return _BAND_BEYOND_30
    return _BAND_RATIO_ANOMALY


def normalized_price_comparison(
    *,
    saas_price: Decimal | None,
    page_price: Decimal | None,
    unit_context: SaleUnitContext,
    thresholds: ReviewThresholds | None = None,
) -> UnitPriceComparison:
    """Compare page price against the SaaS price on the sale-unit basis.

    When the recorded packaging proves a multi-piece pack (``1:12``), the SaaS
    price is normalized to the sale unit (``2.00/支 × 12 = 24.00/盒``).  The
    1:1 comparison is still computed as evidence; when the two bases disagree
    about the price relationship the comparison becomes ``UNIT_MISMATCH`` and
    requires human review — it is never silently reported as a 1:1 result.
    """
    thresholds = thresholds or DEFAULT_THRESHOLDS
    if not unit_context.proven:
        return UnitPriceComparison(status=STATUS_OK, review_required=False)
    if unit_context.pack_size is None:
        return UnitPriceComparison(
            status=STATUS_UNIT_UNKNOWN,
            review_required=True,
            basis=unit_context.summary(),
            evidence=(
                f"price_review.unit.status={STATUS_UNIT_UNKNOWN}",
                f"price_review.unit.context={unit_context.summary()}",
            ),
        )
    pack = Decimal(unit_context.pack_size)
    saas = _decimal(saas_price)
    page = _decimal(page_price)
    normalized_saas = saas * pack if saas is not None and saas > 0 else None
    raw_ratio = (
        page / saas if page is not None and saas is not None and saas > 0 else None
    )
    normalized_delta = (
        (page - normalized_saas) / normalized_saas
        if page is not None and normalized_saas is not None and normalized_saas > 0
        else None
    )
    raw_delta = (
        (page - saas) / saas
        if page is not None and saas is not None and saas > 0
        else None
    )
    raw_band = _price_band(raw_delta, thresholds)
    normalized_band = _price_band(normalized_delta, thresholds)
    mismatch = raw_band != normalized_band
    unit_label = unit_context.sale_unit or "销售单位"
    basis = (
        f"按{unit_label}归一(1:{unit_context.pack_size})；"
        f"页面={_fmt(page)}/{unit_label}；"
        f"SaaS={_fmt(saas)}×{unit_context.pack_size}={_fmt(normalized_saas)}/{unit_label}；"
        f"归一后差异={_fmt((normalized_delta or Decimal(0)) * 100)}%"
    )
    evidence: list[str] = [
        f"price_review.unit.status={STATUS_UNIT_MISMATCH if mismatch else 'NORMALIZED'}",
        f"price_review.unit.context={unit_context.summary()}",
        f"price_review.unit.basis={basis}",
        f"price_review.unit.raw_ratio={_fmt(raw_ratio)}",
        f"price_review.unit.raw_band={raw_band}",
        f"price_review.unit.normalized_saas_price={_fmt(normalized_saas)}",
        f"price_review.unit.normalized_delta={_fmt(normalized_delta)}",
        f"price_review.unit.normalized_band={normalized_band}",
    ]
    return UnitPriceComparison(
        status=STATUS_UNIT_MISMATCH if mismatch else STATUS_OK,
        review_required=mismatch,
        basis=basis,
        raw_ratio=raw_ratio,
        normalized_page_price=page,
        normalized_saas_price=normalized_saas,
        normalized_delta=normalized_delta,
        raw_band=raw_band,
        normalized_band=normalized_band,
        evidence=tuple(evidence),
    )


@dataclass(frozen=True)
class PriceReviewDecision:
    status: str
    review_required: bool
    reason: str = ""
    evidence: tuple[str, ...] = ()
    metrics: Mapping[str, Any] = field(default_factory=dict)
    unit_context: SaleUnitContext | None = None
    unit_comparison: UnitPriceComparison | None = None


def _threshold_evidence(thresholds: ReviewThresholds) -> str:
    return (
        "price_review.thresholds="
        f"ratio_limit={_fmt(thresholds.ratio_limit)};"
        f"document_median_limit={_fmt(thresholds.document_median_limit)};"
        f"min_document_sample={thresholds.min_document_sample};"
        f"price_change_tolerance={_fmt(thresholds.price_changed_tolerance)}"
    )


def _base_evidence(
    *,
    status: str,
    page_price: Decimal | None,
    saas_price: Decimal | None,
    customer_price: Decimal | None,
    page_price_source: str,
    thresholds: ReviewThresholds,
) -> list[str]:
    return [
        f"price_review.version={PRICE_REVIEW_VERSION}",
        f"price_review.status={status}",
        f"price_review.page_price={_fmt(page_price)}",
        f"price_review.saas_price={_fmt(saas_price)}",
        f"price_review.customer_price={_fmt(customer_price)}",
        f"price_review.source={page_price_source or 'UNKNOWN'}",
        _threshold_evidence(thresholds),
    ]


def classify_price_review(
    *,
    page_price: Any,
    page_price_status: str = "OK",
    saas_price: Any = None,
    customer_price: Any = None,
    customer_attributes: Sequence[Mapping[str, Any]] | None = None,
    document_distribution: DocumentPriceDistribution | None = None,
    page_price_source: str = "",
    thresholds: ReviewThresholds | None = None,
) -> PriceReviewDecision:
    """Classify one page price into a review state without ever capping it.

    Precedence: unit basis (most specific) → ratio anomaly → same-document
    distribution anomaly → OK.  Any non-OK status carries ``review_required``
    and enough evidence to reconstruct the decision later.
    """
    thresholds = thresholds or DEFAULT_THRESHOLDS
    page = _decimal(page_price)
    saas = _decimal(saas_price)
    customer = _decimal(customer_price)
    source = str(page_price_source or "").strip()
    if page is None or page <= 0 or str(page_price_status or "").strip() != "OK":
        return PriceReviewDecision(
            status=STATUS_NO_PAGE_PRICE,
            review_required=False,
            evidence=tuple(
                _base_evidence(
                    status=STATUS_NO_PAGE_PRICE,
                    page_price=page,
                    saas_price=saas,
                    customer_price=customer,
                    page_price_source=source,
                    thresholds=thresholds,
                )
            ),
            metrics={
                "version": PRICE_REVIEW_VERSION,
                "page_price": page,
                "page_price_status": str(page_price_status or ""),
                "review_required": False,
                "flags": [],
            },
        )

    unit_context = parse_sale_unit_context(customer_attributes)
    comparison = normalized_price_comparison(
        saas_price=saas,
        page_price=page,
        unit_context=unit_context,
        thresholds=thresholds,
    )
    evidence = _base_evidence(
        status=STATUS_OK,
        page_price=page,
        saas_price=saas,
        customer_price=customer,
        page_price_source=source,
        thresholds=thresholds,
    )
    evidence.extend(comparison.evidence)

    ratio_vs_saas = page / saas if saas is not None and saas > 0 else None
    ratio_vs_customer = (
        page / customer if customer is not None and customer > 0 else None
    )
    ratios = [ratio for ratio in (ratio_vs_saas, ratio_vs_customer) if ratio is not None]
    flags: list[str] = ["PAGE_PRICE_PRESENT"]
    anomalies: list[Decimal] = []

    def _decision(status: str, reason: str, extra: Sequence[str] = ()) -> PriceReviewDecision:
        evidence.extend(extra)
        evidence.append(f"price_review.ratio_vs_saas={_fmt(ratio_vs_saas)}")
        evidence.append(f"price_review.ratio_vs_customer={_fmt(ratio_vs_customer)}")
        if document_distribution is not None:
            evidence.append(
                f"price_review.document_sample={document_distribution.sample_count}"
            )
            evidence.append(
                f"price_review.document_median={_fmt(document_distribution.median)}"
            )
        evidence.append(f"price_review.flags={','.join(flags)}")
        if anomalies:
            evidence.append(f"price_review.anomaly_score={_fmt(max(anomalies))}")
        metrics = {
            "version": PRICE_REVIEW_VERSION,
            "status": status,
            "review_required": True,
            "page_price": page,
            "saas_price": saas,
            "customer_price": customer,
            "page_price_source": source or "UNKNOWN",
            "ratio_vs_saas": ratio_vs_saas,
            "ratio_vs_customer": ratio_vs_customer,
            "document_sample": (
                document_distribution.sample_count if document_distribution else 0
            ),
            "document_median": (
                document_distribution.median if document_distribution else None
            ),
            "document_ratio": document_ratio,
            "unit_pack_size": unit_context.pack_size,
            "unit_basis": comparison.basis,
            "anomaly_score": max(anomalies) if anomalies else None,
            "flags": tuple(flags),
            "thresholds": {
                "ratio_limit": thresholds.ratio_limit,
                "document_median_limit": thresholds.document_median_limit,
                "min_document_sample": thresholds.min_document_sample,
            },
        }
        return PriceReviewDecision(
            status=status,
            review_required=True,
            reason=reason,
            evidence=tuple(evidence),
            metrics=metrics,
            unit_context=unit_context,
            unit_comparison=comparison,
        )

    anomalies: list[Decimal] = []
    document_ratio: Decimal | None = None
    # 1) sale-unit basis: never a silent 1:1 box-vs-piece comparison.
    if comparison.review_required:
        if comparison.status == STATUS_UNIT_UNKNOWN:
            flags.append("UNIT_UNKNOWN")
            return _decision(
                STATUS_UNIT_UNKNOWN,
                "计价单位未知待复核：客户侧存在多件包装计价但无法确定换算系数，"
                "禁止静默按1:1比较，建议人工复核后再决定",
            )
        flags.append("UNIT_BASIS_MISMATCH")
        anomalies.append(
            (comparison.raw_ratio or Decimal(0))
            / max(comparison.normalized_saas_price or Decimal(1), Decimal(1))
        )
        return _decision(
            STATUS_UNIT_MISMATCH,
            "计价单位口径冲突待复核：包装换算后与1:1比较的结论不一致"
            f"（{comparison.basis}），建议人工复核后再决定",
        )

    # 2) ratio anomaly against SaaS price / customer price.
    for ratio in ratios:
        if ratio > thresholds.ratio_limit:
            if "RATIO_EXCEEDED" not in flags:
                flags.append("RATIO_EXCEEDED")
            anomalies.append(ratio / thresholds.ratio_limit)
    if "RATIO_EXCEEDED" in flags:
        return _decision(
            STATUS_RATIO_ANOMALY,
            "价格异常待复核(比值)：页面价格与SaaS/客户价的比例超过合理性阈值"
            f"（SaaS比值={_fmt(ratio_vs_saas)}，客户价比值={_fmt(ratio_vs_customer)}），"
            "建议人工复核后再决定",
        )

    # 3) same-document price distribution anomaly.
    if document_distribution is not None and document_distribution.median:
        if document_distribution.sample_count >= thresholds.min_document_sample:
            document_ratio = page / document_distribution.median
            if document_ratio > thresholds.document_median_limit:
                flags.append("DOCUMENT_DISTRIBUTION_EXCEEDED")
                anomalies.append(document_ratio / thresholds.document_median_limit)
                return _decision(
                    STATUS_DOCUMENT_DISTRIBUTION_ANOMALY,
                    "价格异常待复核(同文档分布)：页面价格显著偏离同单据有效价格中位数"
                    f"（样本={document_distribution.sample_count}，"
                    f"中位数={_fmt(document_distribution.median)}，"
                    f"比值={_fmt(document_ratio)}），建议人工复核后再决定",
                    (
                        f"price_review.document_sample={document_distribution.sample_count}",
                        f"price_review.document_median={_fmt(document_distribution.median)}",
                        f"price_review.document_ratio={_fmt(document_ratio)}",
                    ),
                )

    evidence.append(f"price_review.ratio_vs_saas={_fmt(ratio_vs_saas)}")
    evidence.append(f"price_review.ratio_vs_customer={_fmt(ratio_vs_customer)}")
    evidence.append(f"price_review.flags={','.join(flags)}")
    return PriceReviewDecision(
        status=STATUS_OK,
        review_required=False,
        reason="",
        evidence=tuple(evidence),
        metrics={
            "version": PRICE_REVIEW_VERSION,
            "status": STATUS_OK,
            "review_required": False,
            "page_price": page,
            "saas_price": saas,
            "customer_price": customer,
            "page_price_source": source or "UNKNOWN",
            "ratio_vs_saas": ratio_vs_saas,
            "ratio_vs_customer": ratio_vs_customer,
            "document_sample": (
                document_distribution.sample_count if document_distribution else 0
            ),
            "document_median": (
                document_distribution.median if document_distribution else None
            ),
            "document_ratio": None,
            "unit_pack_size": unit_context.pack_size,
            "unit_basis": comparison.basis,
            "anomaly_score": None,
            "flags": tuple(flags),
            "thresholds": {
                "ratio_limit": thresholds.ratio_limit,
                "document_median_limit": thresholds.document_median_limit,
                "min_document_sample": thresholds.min_document_sample,
            },
        },
        unit_context=unit_context,
        unit_comparison=comparison,
    )


@dataclass(frozen=True)
class PriceColumns:
    """One consistent set of price columns for the workbook/audit narrative."""

    columns: Mapping[str, str]
    price_review: PriceReviewDecision
    review_required: bool


def compute_price_columns(
    *,
    saas_price: Any,
    page_price: Any,
    page_price_status: str,
    customer_price: Any,
    customer_attributes: Sequence[Mapping[str, Any]] | None = None,
    document_distribution: DocumentPriceDistribution | None = None,
    page_price_source: str = "",
    thresholds: ReviewThresholds | None = None,
) -> PriceColumns:
    """Compute price check / reason source columns and the final decision once.

    This is the single place both the incremental audit response and the Excel
    writer take their price columns from, so a row can never show a stale
    "缺少页面实际价格" narrative next to a fresh page price plus REJECT decision.
    """
    thresholds = thresholds or DEFAULT_THRESHOLDS
    decision = classify_price_review(
        page_price=page_price,
        page_price_status=page_price_status,
        saas_price=saas_price,
        customer_price=customer_price,
        customer_attributes=customer_attributes,
        document_distribution=document_distribution,
        page_price_source=page_price_source,
        thresholds=thresholds,
    )
    saas_vs_customer, _saas_evidence = compute_saas_price_vs_customer(
        customer_price=_decimal(customer_price), saas_price=_decimal(saas_price)
    )
    if decision.review_required:
        columns = {
            "price_check": decision.status,
            "page_vs_customer_check": PAGE_PRICE_UNDER_REVIEW,
            "over_30pct": "",
            "saas_price_vs_customer": saas_vs_customer,
            "price_changed": PRICE_UNDER_REVIEW,
            "final_decision": FINAL_MANUAL_REVIEW,
        }
        return PriceColumns(
            columns=columns, price_review=decision, review_required=True
        )

    page_vs_customer, over_30 = compute_over_30_check(
        customer_price=_decimal(customer_price),
        page_price=_decimal(page_price),
        page_price_status=page_price_status,
    )
    comparison = decision.unit_comparison
    if (
        comparison is not None
        and comparison.status == STATUS_OK
        and comparison.normalized_saas_price is not None
        and comparison.normalized_delta is not None
    ):
        price_changed = (
            "UNCHANGED"
            if abs(comparison.normalized_delta) <= thresholds.price_changed_tolerance
            else "CHANGED"
        )
        _changed_evidence = comparison.basis
    else:
        price_changed, _changed_evidence = compute_price_changed(
            saas_price=_decimal(saas_price),
            page_price=_decimal(page_price),
            page_price_status=page_price_status,
            tolerance_ratio=thresholds.price_changed_tolerance,
        )
    columns = {
        "price_check": "MATCH" if page_vs_customer else "",
        "page_vs_customer_check": page_vs_customer,
        "over_30pct": over_30,
        "saas_price_vs_customer": saas_vs_customer,
        "price_changed": price_changed,
        "final_decision": compute_final_decision(
            saas_vs_customer_status=saas_vs_customer,
            price_changed_status=price_changed,
            over_30pct_value=over_30,
        ),
    }
    # ``price_check`` is derived by the caller from the classic JSON-vs-page
    # consistency rule; only the review status overrides a row's price check.
    columns.pop("price_check", None)
    return PriceColumns(columns=columns, price_review=decision, review_required=False)
