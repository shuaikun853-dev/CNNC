"""Read-only shared closeout projection used by formal finalize and early export.

This module owns the authoritative per-row evidence decoding and business
projection.  It performs no database, network, file or lease writes.  The
formal finalize wrapper supplies its existing DailyAuditStore/LeaseToken
adapter; the early closeout exporter supplies a one-transaction read-only
SQLite source.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Mapping, Sequence

from app.schemas.workflow import (
    SaasSameProductApprovalAuditResponse,
    SaasSameProductApprovalAuditResult,
    WorkflowAction,
)
from app.services.completion_integrity import business_skip_reason_code
from app.services.customer_match_attributes import (
    collect_customer_attributes,
    customer_attribute_cache_key,
)
from app.services.customer_price_semantics import (
    CUSTOMER_ABSENT_SKIPPED,
    CustomerPriceBusinessState,
    customer_price_business_state,
    decode_business_error,
    effective_page_price_required,
    sanitize_customer_price_text,
)
from app.services.page_price_semantics import (
    build_final_page_price_projection,
    classify_finalize_crawl,
    classify_finalize_remote_jobs,
    crawl_identity,
    crawl_identity_complete,
    finalize_remote_job_outcome,
    remote_job_is_closed_by_local_fallback,
    valid_page_price_result,
)
from app.services.saas_audit_core import (
    build_records,
    crawl_fingerprint as _crawl_fingerprint,
    detail_fingerprint,
    model_fingerprint,
    normalize_cell_str,
    parse_decimal,
)
from app.services.title_match_model_adapter import (
    BINARY_PROMPT_VERSION,
    BINARY_SCHEMA_VERSION,
    TITLE_MATCH_PROMPT_VERSION,
    TITLE_MATCH_SCHEMA_VERSION,
    TitleMatchModelResult,
)
from app.workflows.work_01_saas_approval_json_audit import (
    audit_saas_approval_records,
)


FAILED_LINK_STATUS_TEXT = "爬取失败"
MODEL_INPUT_FINGERPRINT_KEY = "_model_input_fingerprint"
MATCHING_CONTRACT_HASH_KEY = "_matching_contract_hash"
MATCHING_MODEL_KEY = "_matching_model"
CUSTOMER_ABSENT_SKIP_REASON = "客户侧权威快照当前无此单据，本轮无需处理"


class ProjectionBlocked(RuntimeError):
    """Formal finalize's exact blocking message, raised only in strict mode."""

    def __init__(self, message: str, *, counts: Mapping[str, Any] | None = None) -> None:
        self.counts = dict(counts or {})
        super().__init__(message)


def decode_frozen_json(value: object, expected: type, field: str) -> Any:
    import json

    try:
        decoded = json.loads(str(value or ""))
    except (TypeError, ValueError) as exc:
        raise ProjectionBlocked(f"frozen {field} is not valid JSON") from exc
    if not isinstance(decoded, expected):
        raise ProjectionBlocked(f"frozen {field} has the wrong JSON shape")
    return decoded


def detail_failure(error_text: object) -> dict[str, Any]:
    text = normalize_cell_str(error_text)
    status, warning = decode_business_error(text)
    if not status:
        status = "DETAIL_REQUEST_FAILED"
        warning = sanitize_customer_price_text(text) or "ExternalError"
    return {
        "customerPrice": None,
        "customerPriceStatus": status,
        "customerPriceSource": "",
        "customerPriceWarning": f"增量详情阶段失败：{warning}",
        "customerPriceEvidence": "",
    }


def accumulate_customer_price_state(counts: dict[str, int], state: CustomerPriceBusinessState) -> None:
    if state.key in {"PENDING", "RETRYING"}:
        counts["customer_price_pending"] += 1
    elif state.key in {"MISSING", "MISSING_PROVEN"}:
        counts["customer_price_missing"] += 1
    elif state.key == "FAILED":
        counts["customer_price_failed"] += 1
    elif state.key == "INVALID":
        counts["customer_price_invalid"] += 1
    elif state.key == CUSTOMER_ABSENT_SKIPPED:
        counts["customer_absent_skipped"] += 1


def model_key(row: Mapping[str, Any]) -> tuple[str, ...]:
    base = tuple(
        normalize_cell_str(row.get(name))
        for name in ("queryStr", "skuName", "modelAuditResult", "isMatch")
    )
    policy = normalize_cell_str(row.get("matchingPolicy")) or "legacy"
    if policy == "legacy":
        return base
    return base + (
        customer_attribute_cache_key(collect_customer_attributes(row)),
        policy,
    )


def _model_fingerprint_for_row(
    row: Mapping[str, Any],
    policy: Any,
    *,
    model_name: str,
    early: bool,
) -> str | None:
    if not early:
        return None
    if policy.is_binary:
        prompt = BINARY_PROMPT_VERSION
        schema = BINARY_SCHEMA_VERSION
        attr_key = customer_attribute_cache_key(collect_customer_attributes(row))
    else:
        prompt = TITLE_MATCH_PROMPT_VERSION
        schema = TITLE_MATCH_SCHEMA_VERSION
        attr_key = None
    return model_fingerprint(row, model_name, prompt, schema, attributes_key=attr_key)


@dataclass
class RowClassification:
    ordinal: int
    item_id: int
    row: dict[str, Any]
    enriched: dict[str, Any]
    price_state: CustomerPriceBusinessState
    role: str = "C"
    reasons: tuple[str, ...] = ()
    model_skipped: bool = False
    qualified_page_price: Decimal | None = None
    qualified_page_price_status: str = ""
    qualified_page_price_source: str = ""
    required: bool = False


@dataclass
class ProjectionClassification:
    run: Mapping[str, Any]
    snapshot: Mapping[str, Any]
    headers: Sequence[str]
    evidence: Mapping[str, Any]
    items: Sequence[Mapping[str, Any]]
    rows: list[dict[str, Any]]
    enriched: list[dict[str, Any]]
    price_states: list[CustomerPriceBusinessState]
    model_skipped_ordinals: set[int]
    model_results: dict[tuple[str, ...], TitleMatchModelResult]
    business_skips: list[dict[str, Any]]
    unrecorded_business_skips: int
    missing_record_ids: list[str]
    counts: dict[str, Any]
    classifications: list[RowClassification]
    crawls_by_key: dict[tuple[str, str, str], list[Mapping[str, Any]]]
    crawl_fingerprint_candidates: dict[int, list[Mapping[str, Any]]]
    qualifying_page_prices: dict[int, tuple[Decimal | None, str, str]] = field(default_factory=dict)


def _crawl_candidates_for_row(
    row: Mapping[str, Any],
    crawl_candidates: list[Mapping[str, Any]],
    *,
    business_date: str,
    early: bool,
) -> tuple[list[Mapping[str, Any]], str]:
    if not early:
        return list(crawl_candidates), ""
    row_mall = str(row.get("__crawl_mall_key") or "").strip()
    row_backend = str(row.get("__crawl_backend_version") or "").strip()
    required_flag = bool(row.get("__crawl_required", bool(str(row.get("extLink") or "").strip())))
    if not row_mall or not row_backend:
        return ([] if required_flag else []), "CRAWL_POLICY_MISSING"
    expected = _crawl_fingerprint(row, row_mall, business_date, row_backend)
    return [
        candidate
        for candidate in crawl_candidates
        if str(candidate.get("mall_key") or "").strip() == row_mall
        and str(candidate.get("backend_version") or "").strip() == row_backend
        and str(candidate.get("fingerprint") or "") == expected
    ], ""


def classify_projection_rows(
    source: Any,
    *,
    business_date: str,
    run: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    headers: Sequence[str],
    evidence: Mapping[str, Any],
    matching_policy: Any,
    strict: bool = True,
    early: bool = False,
    review_mode: bool = False,
) -> ProjectionClassification:
    """Classify each frozen row using formal finalize predicates.

    ``strict=True`` preserves the formal finalizer's exception behaviour.
    ``early=True`` is the read-only A/C view: missing, pending, terminal,
    stale, malformed and mismatched evidence becomes a C reason instead of an
    exception.  The formal path never enables the extra early checks, so its
    outputs and exceptions stay byte-for-byte on the original branch.
    """

    if early and strict:
        raise ValueError("early classification is a non-strict read-only view")
    items = source.ordered_snapshot_items(int(snapshot["id"]))
    details = {int(row["audit_item_id"]): row for row in source.list_stage_work(stage="DETAIL")}
    models = {int(row["audit_item_id"]): row for row in source.list_stage_work(stage="MODEL")}
    crawls_by_key: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for crawl in source.list_crawl_work():
        key = (
            normalize_cell_str(crawl.get("source_id")),
            normalize_cell_str(crawl.get("sku_id")),
            normalize_cell_str(crawl.get("exact_url")),
        )
        crawls_by_key.setdefault(key, []).append(crawl)
    remote_jobs = {int(job["id"]): job for job in source.list_remote_jobs()}
    crawls_by_remote_job: dict[int, list[Mapping[str, Any]]] = {}
    for crawl_rows in crawls_by_key.values():
        for crawl in crawl_rows:
            if crawl.get("remote_job_id") is not None:
                crawls_by_remote_job.setdefault(int(crawl["remote_job_id"]), []).append(crawl)
    local_closed_remote_job_ids = {
        job_id
        for job_id, crawl_rows in crawls_by_remote_job.items()
        if remote_job_is_closed_by_local_fallback(crawl_rows, remote_job=remote_jobs.get(job_id))
    }
    replacements_by_old = {
        int(replacement["old_remote_job_id"]): replacement
        for replacement in source.list_remote_replacements(int(run["id"]))
    }

    counts: dict[str, Any] = {
        "frozen_rows": len(items),
        "page_price_required_rows": 0,
        "missing_page_price_rows": 0,
        "detail_pending": 0,
        "detail_terminal": 0,
        "model_pending": 0,
        "model_terminal": 0,
        "crawl_pending": 0,
        "crawl_terminal": 0,
        "crawl_unplanned": 0,
        "crawl_invalid_price": 0,
        "crawl_no_result": 0,
        "remote_pending": 0,
        "remote_manual": 0,
        "remote_invalid": 0,
        "crawl_awaiting_remote": 0,
        "crawl_submit_unknown": 0,
        "crawl_pending_waiting_submit": 0,
        "crawl_pending_awaiting_priority": 0,
        "crawl_pending_blocked": 0,
        "remote_awaiting_remote": 0,
        "remote_intent": 0,
        "remote_submit_unknown": 0,
        "remote_priority_pending": 0,
        "customer_price_pending": 0,
        "customer_price_missing": 0,
        "customer_price_failed": 0,
        "customer_price_invalid": 0,
        "customer_absent_skipped": 0,
        "remote_incomplete_jobs": 0,
        "remote_unresolved_tasks": 0,
        "unaccounted_input_rows": 0,
        "input_scope_proven": True,
        "business_skip_rows": 0,
    }
    relevant_remote_job_ids: set[int] = set()
    rows: list[dict[str, Any]] = []
    enriched: list[dict[str, Any]] = []
    business_skips: list[dict[str, Any]] = []
    unrecorded_business_skips = 0
    missing_record_ids: list[str] = []
    price_states: list[CustomerPriceBusinessState] = []
    model_results: dict[tuple[str, str, str, str], TitleMatchModelResult] = {}
    model_skipped_ordinals: set[int] = set()
    classifications: list[RowClassification] = []
    qualifying_page_prices: dict[int, tuple[Decimal | None, str, str]] = {}

    def block(message: str) -> None:
        raise ProjectionBlocked(message, counts=counts)

    for ordinal, item in enumerate(items):
        item_id = int(item["id"])
        row = dict(item["row"])
        row["__source_fingerprint"] = item["source_fingerprint"]
        if matching_policy.is_binary:
            row["matchingPolicy"] = matching_policy.policy_version
        early_reasons: list[str] = []
        if early and item.get("_early_row_corrupt"):
            early_reasons.append("OBSERVED_ROW_CORRUPT")
        detail = details.get(item_id)
        detail_invalid = False
        if early and detail is not None and detail.get("state") == "SUCCESS":
            try:
                if str(detail.get("fingerprint") or "") != detail_fingerprint(row, business_date):
                    early_reasons.append("DETAIL_FINGERPRINT_MISMATCH")
                    detail_invalid = True
            except (TypeError, ValueError):
                early_reasons.append("DETAIL_FINGERPRINT_INVALID")
                detail_invalid = True
        if detail is None or detail["state"] in {"PENDING", "CLAIMED", "RETRYABLE_FAILED"}:
            counts["detail_pending"] += 1
            early_reasons.append("DETAIL_" + str((detail or {}).get("state") or "NOT_RECORDED"))
            info = {}
            price_state = customer_price_business_state(
                detail["state"] if detail is not None else None, None, ""
            )
        elif detail["state"] == "TERMINAL_FAILED":
            counts["detail_terminal"] += 1
            early_reasons.append("DETAIL_TERMINAL_FAILED")
            info = detail_failure(detail.get("error_text"))
            price_state = customer_price_business_state(
                detail["state"], None, detail.get("error_text")
            )
        elif detail["state"] == "SUCCESS":
            try:
                info = decode_frozen_json(detail.get("result_json"), dict, "detail result")
            except ProjectionBlocked:
                if strict:
                    raise
                info = {}
                detail_invalid = True
                early_reasons.append("DETAIL_RESULT_INVALID")
            if "customerPrice" in info:
                info = {**info, "customerPrice": parse_decimal(info.get("customerPrice"))}
            if detail_invalid and not info:
                price_state = CustomerPriceBusinessState("INVALID", "", "SUCCESS", True, "MANUAL_REVIEW")
            else:
                price_state = customer_price_business_state(
                    detail["state"], info, detail.get("error_text")
                )
        else:
            counts["detail_pending"] += 1
            early_reasons.append("DETAIL_" + str(detail.get("state") or "UNKNOWN"))
            info = {}
            price_state = customer_price_business_state(detail["state"], None, "")
        accumulate_customer_price_state(counts, price_state)
        if price_state.blocking and detail is not None and detail.get("state") == "SUCCESS":
            early_reasons.append("CUSTOMER_" + price_state.key)
        elif detail is None or detail.get("state") != "SUCCESS":
            early_reasons.append("CUSTOMER_" + price_state.key) if early else None
        enriched.append(info)
        if "customerAttributes" in info:
            row["customerAttributes"] = collect_customer_attributes(row, info)
        price_states.append(price_state)

        model = models.get(item_id)
        model_skipped = False
        parsed_model: TitleMatchModelResult | None = None
        if model is None and matching_policy.is_binary and price_state.key == CUSTOMER_ABSENT_SKIPPED:
            model_skipped_ordinals.add(ordinal)
            model_skipped = True
        elif model is None or model["state"] in {"PENDING", "CLAIMED", "RETRYABLE_FAILED"}:
            counts["model_pending"] += 1
            early_reasons.append("MODEL_" + str((model or {}).get("state") or "NOT_RECORDED"))
        elif model["state"] == "TERMINAL_FAILED":
            counts["model_terminal"] += 1
            early_reasons.append("MODEL_TERMINAL_FAILED")
        elif model["state"] == "SUCCESS":
            try:
                persisted = decode_frozen_json(model.get("result_json"), dict, "model result")
            except ProjectionBlocked:
                if strict:
                    raise
                persisted = None
                early_reasons.append("MODEL_RESULT_INVALID")
            if persisted is not None:
                persisted = dict(persisted)
                marker = persisted.pop("_customer_attributes_key", None)
                input_fingerprint = persisted.pop(MODEL_INPUT_FINGERPRINT_KEY, None)
                persisted_contract = persisted.pop(MATCHING_CONTRACT_HASH_KEY, None)
                persisted_model = persisted.pop(MATCHING_MODEL_KEY, None)
                attributes = collect_customer_attributes(row)
                expected_attr_key = customer_attribute_cache_key(attributes)
                attribute_mismatch = (marker is not None and marker != expected_attr_key) or (attributes and marker is None)
                if attribute_mismatch:
                    counts["model_pending"] += 1
                    if strict:
                        block("persisted model attributes differ from current inputs; rerun model")
                    early_reasons.append("MODEL_ATTRIBUTE_EVIDENCE_MISMATCH")
                    persisted = None
                elif matching_policy.is_binary:
                    from app.services.same_product_match_policy import model_input_fingerprint

                    if persisted_model != matching_policy.model_name:
                        counts["model_pending"] += 1
                        if strict:
                            block(
                                "persisted model result was produced by another model than the "
                                "pinned contract requires"
                            )
                        early_reasons.append("MODEL_CONTRACT_MODEL_MISMATCH")
                        persisted = None
                    elif persisted_contract != matching_policy.contract_hash:
                        counts["model_pending"] += 1
                        if strict:
                            block(
                                "persisted model result was produced under another matching contract; "
                                "rerun model before publishing this snapshot"
                            )
                        early_reasons.append("MODEL_CONTRACT_MISMATCH")
                        persisted = None
                    else:
                        expected_fingerprint = model_input_fingerprint(
                            matching_policy,
                            matching_policy.model_name,
                            normalize_cell_str(row.get("queryStr")),
                            normalize_cell_str(row.get("skuName")),
                            attributes,
                        )
                        if input_fingerprint != expected_fingerprint:
                            counts["model_pending"] += 1
                            if strict:
                                block("persisted model result does not match the actual model input of this row")
                            early_reasons.append("MODEL_INPUT_FINGERPRINT_MISMATCH")
                            persisted = None
                if persisted is not None and early:
                    model_name = str(matching_policy.model_name or "")
                    if not model_name:
                        try:
                            from app.services.incremental_audit_runtime import _configured_model_name

                            model_name = _configured_model_name()
                        except Exception:
                            model_name = ""
                    try:
                        expected_row_fp = _model_fingerprint_for_row(
                            row, matching_policy, model_name=model_name, early=True
                        )
                    except Exception:
                        expected_row_fp = None
                        early_reasons.append("MODEL_FINGERPRINT_INVALID")
                    if expected_row_fp is None or str(model.get("fingerprint") or "") != expected_row_fp:
                        early_reasons.append("MODEL_FINGERPRINT_MISMATCH")
                        persisted = None
                if persisted is not None:
                    try:
                        parsed_model = TitleMatchModelResult.model_validate(persisted)
                    except Exception:
                        if strict:
                            raise
                        early_reasons.append("MODEL_RESULT_INVALID")
                        parsed_model = None
                    if parsed_model is not None:
                        key = model_key(row)
                        previous = model_results.get(key)
                        if previous is not None and previous != parsed_model:
                            if strict:
                                block("one model fingerprint produced conflicting persisted results")
                            early_reasons.append("MODEL_FINGERPRINT_CONFLICT")
                        else:
                            model_results[key] = parsed_model
        else:
            counts["model_pending"] += 1
            early_reasons.append("MODEL_" + str(model.get("state") or "UNKNOWN"))

        crawl_candidates = (
            crawls_by_key.get(crawl_identity(row), [])
            if crawl_identity_complete(row)
            else []
        )
        required = effective_page_price_required(row, price_state)
        if early:
            crawl_candidates, policy_reason = _crawl_candidates_for_row(
                row,
                crawl_candidates,
                business_date=business_date,
                early=True,
            )
            if policy_reason and required:
                early_reasons.append(policy_reason)
        if not required:
            reason_code = (
                CUSTOMER_ABSENT_SKIPPED
                if price_state.key == CUSTOMER_ABSENT_SKIPPED
                else business_skip_reason_code(row)
            )
            skip, recorded = _business_skip(row, reason_code=reason_code)
            business_skips.append(skip)
            if not recorded:
                unrecorded_business_skips += 1
        if required:
            relevant_remote_job_ids.update(
                int(crawl["remote_job_id"])
                for crawl in crawl_candidates
                if crawl.get("remote_job_id") is not None
                and int(crawl["remote_job_id"]) not in local_closed_remote_job_ids
            )
        crawl_decision = classify_finalize_crawl(
            crawl_candidates,
            required=required,
            remote_jobs=remote_jobs,
        )
        review_selected = crawl_decision.selected
        review_status = crawl_decision.review_status
        review_price: Decimal | None = None
        review_reason = crawl_decision.reason
        if crawl_decision.kind == "SUCCESS":
            review_price = parse_decimal(crawl_decision.price_value)
            row["__page_price_value"] = review_price
            row["__page_price_status"] = crawl_decision.price_status
            row["__page_price_source"] = crawl_decision.price_source
        elif crawl_decision.kind == "NO_RESULT":
            row["__page_price_value"] = None
            row["__page_price_status"] = "NO_RESULT"
            row["__page_price_source"] = crawl_decision.price_source
        for counter in crawl_decision.counters:
            counts[counter] += 1
        if required and crawl_decision.kind != "SUCCESS":
            reason_map = {
                "PENDING": "CRAWL_PENDING",
                "TERMINAL": "CRAWL_TERMINAL_FAILED",
                "UNPLANNED": "CRAWL_UNPLANNED",
                "INVALID_PRICE": "CRAWL_INVALID_PRICE",
                "NO_RESULT": "CRAWL_NO_RESULT",
            }
            early_reasons.append(reason_map.get(crawl_decision.kind, "CRAWL_" + crawl_decision.kind))
        if crawl_decision.kind in {"PENDING", "TERMINAL"}:
            if review_selected is not None:
                remote_job_id = int(review_selected.get("remote_job_id") or 0)
                remote_job = remote_jobs.get(remote_job_id)
                try:
                    conflict_reason = _conflicting_export_price_reason(remote_job, review_selected)
                except Exception:
                    if strict:
                        raise
                    conflict_reason = ""
                    early_reasons.append("CRAWL_RESULT_EVIDENCE_INVALID")
                if conflict_reason:
                    review_reason = conflict_reason
                    if early:
                        early_reasons.append("CRAWL_EXPORT_PRICE_CONFLICT")
            if not review_reason and review_selected is not None:
                remote_job_id = int(review_selected.get("remote_job_id") or 0)
                remote_job = remote_jobs.get(remote_job_id)
                review_reason = normalize_cell_str(
                    remote_job.get("error_text") if remote_job else ""
                )
            if not review_reason and review_selected is not None:
                review_reason = f"crawl state={review_selected['state']}"
        if required:
            counts["page_price_required_rows"] += 1
            if review_status != "SUCCESS":
                counts["missing_page_price_rows"] += 1
                missing_id = _record_id_for(
                    row.get("vCommodityId") or row.get("documentId"),
                    row.get("skuId"),
                    row.get("extLink"),
                )
                if missing_id:
                    missing_record_ids.append(missing_id)
        if review_mode:
            if review_status == "MANUAL_REVIEW":
                row["__page_price_value"] = None
                row["__page_price_status"] = "MANUAL_REVIEW"
                row["__page_price_source"] = ""
            row["__review_result_status"] = review_status
            row["__review_price_result"] = review_price
            row["__review_exception_reason"] = review_reason
            row["__review_remote_job_id"] = (
                int(review_selected.get("remote_job_id") or 0)
                if review_selected is not None and review_selected.get("remote_job_id")
                else None
            )
            row["__review_crawl_work_id"] = (
                int(review_selected["id"]) if review_selected is not None else None
            )
            row["__review_needs_human"] = review_status == "MANUAL_REVIEW"
        if early and crawl_decision.kind == "SUCCESS" and review_price is not None:
            qualifying_page_prices[ordinal] = (
                review_price,
                str(crawl_decision.price_status or ""),
                str(crawl_decision.price_source or ""),
            )
        row["__crawl_required"] = required
        rows.append(row)
        reasons = tuple(dict.fromkeys(early_reasons))
        role = "A" if (early and not reasons) else ("C" if early else "")
        classifications.append(
            RowClassification(
                ordinal=ordinal,
                item_id=item_id,
                row=row,
                enriched=info,
                price_state=price_state,
                role=role,
                reasons=reasons,
                model_skipped=model_skipped,
                qualified_page_price=(
                    qualifying_page_prices.get(ordinal, (None, "", ""))[0]
                ),
                qualified_page_price_status=qualifying_page_prices.get(
                    ordinal, (None, "", "")
                )[1],
                qualified_page_price_source=qualifying_page_prices.get(
                    ordinal, (None, "", "")
                )[2],
                required=required,
            )
        )

    remote_counts = classify_finalize_remote_jobs(
        relevant_remote_job_ids,
        remote_jobs,
        {
            int(old_id): int(replacement["new_remote_job_id"])
            for old_id, replacement in replacements_by_old.items()
        },
    )
    counts.update(remote_counts.as_counts())
    return ProjectionClassification(
        run=run,
        snapshot=snapshot,
        headers=headers,
        evidence=evidence,
        items=items,
        rows=rows,
        enriched=enriched,
        price_states=price_states,
        model_skipped_ordinals=model_skipped_ordinals,
        model_results=model_results,
        business_skips=business_skips,
        unrecorded_business_skips=unrecorded_business_skips,
        missing_record_ids=missing_record_ids,
        counts=counts,
        classifications=classifications,
        crawls_by_key=crawls_by_key,
        crawl_fingerprint_candidates={},
        qualifying_page_prices=qualifying_page_prices,
    )


def classify_early_row_state(
    source: Any,
    *,
    business_date: str,
    run: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    headers: Sequence[str],
    evidence: Mapping[str, Any],
    matching_policy: Any,
) -> ProjectionClassification:
    """Read-only shared completion view used by early closeout.

    B is not a separate completion rule: it is applied only when the official
    failed-customer-link overlay/append replaces the classified A/C row.
    """

    return classify_projection_rows(
        source,
        business_date=business_date,
        run=run,
        snapshot=snapshot,
        headers=headers,
        evidence=evidence,
        matching_policy=matching_policy,
        strict=False,
        early=True,
        review_mode=False,
    )


def _business_skip(row: Mapping[str, Any], *, reason_code: str) -> dict[str, Any]:
    from app.services.completion_integrity import record_id_for

    record_id = record_id_for(
        row.get("vCommodityId") or row.get("documentId"),
        row.get("skuId"),
        row.get("extLink"),
    )
    if not record_id:
        return ({"reason_code": reason_code, "record_id": ""}, False)
    return (
        {
            "record_id": record_id,
            "document_id": normalize_cell_str(row.get("vCommodityId") or row.get("documentId")),
            "sku_id": normalize_cell_str(row.get("skuId")),
            "ext_url": normalize_cell_str(row.get("extLink")),
            "reason_code": reason_code,
        },
        True,
    )


def _record_id_for(document_id: Any, sku_id: Any, ext_link: Any) -> str:
    from app.services.completion_integrity import record_id_for

    return record_id_for(document_id, sku_id, ext_link)


def _conflicting_export_price_reason(remote_job: Mapping[str, Any] | None, crawl: Mapping[str, Any] | None) -> str:
    from app.workflows.incremental_price_audit_finalize import _conflicting_export_price_reason as formal_conflict

    return formal_conflict(remote_job, crawl)


def project_customer_absent_results(
    audit_response: Any,
    price_states: list[CustomerPriceBusinessState],
    enriched: list[dict[str, Any]],
    model_skipped_ordinals: set[int],
) -> SaasSameProductApprovalAuditResponse:
    record_results = audit_response.record_results
    if not (len(record_results) == len(price_states) == len(enriched)):
        raise ValueError(
            "customer-absent projection requires 1:1 alignment: "
            f"record_results={len(record_results)} "
            f"price_states={len(price_states)} enriched={len(enriched)}"
        )
    projected: list[SaasSameProductApprovalAuditResult] = []
    touched_groups: set[str] = set()
    for ordinal, (result, price_state, info) in enumerate(zip(record_results, price_states, enriched)):
        if price_state.key != CUSTOMER_ABSENT_SKIPPED:
            projected.append(result)
            continue
        touched_groups.add(result.vCommodityId)
        evidence = list(result.evidence)
        for key in ("customerPriceStatus", "customerPriceWarning", "customerPriceEvidence"):
            value = normalize_cell_str(info.get(key))
            if value:
                evidence.append(f"{key}={value}")
        updates = {
            "price_vs_customer_check": CUSTOMER_ABSENT_SKIPPED,
            "primary_action": WorkflowAction.NO_ACTION,
            "suggested_actions": [WorkflowAction.NO_ACTION],
            "needs_human_approval": False,
            "execution_allowed": False,
            "executed": False,
            "reason": CUSTOMER_ABSENT_SKIP_REASON,
            "evidence": evidence,
        }
        if ordinal in model_skipped_ordinals:
            updates["title_match_result"] = CUSTOMER_ABSENT_SKIPPED
            evidence[:] = [item for item in evidence if not item.startswith(("title_model.reason=", "title_model.risk="))]
            evidence.append(f"title_model.reason={CUSTOMER_ABSENT_SKIP_REASON}")
        projected.append(result.model_copy(update=updates))
    summary = dict(audit_response.summary)
    summary["manual_check_count"] = sum(
        1 for result in projected if result.primary_action == WorkflowAction.MANUAL_CHECK
    )
    summary["customer_price_missing_count"] = sum(
        1 for result in projected if result.price_vs_customer_check == "CUSTOMER_PRICE_MISSING"
    )
    summary["customer_absent_skipped_count"] = sum(
        1 for result in projected if result.price_vs_customer_check == CUSTOMER_ABSENT_SKIPPED
    )
    if model_skipped_ordinals:
        summary["model_unavailable_count"] = sum(
            1 for result in projected if result.title_match_result == "MODEL_UNAVAILABLE"
        )
    if touched_groups:
        grouped: dict[str, list[SaasSameProductApprovalAuditResult]] = {}
        for result in projected:
            grouped.setdefault(result.vCommodityId, []).append(result)
        for v_commodity_id in touched_groups:
            group_results = grouped.get(v_commodity_id, [])
            summary[f"group.{v_commodity_id}.manual_check_count"] = sum(
                1 for result in group_results if result.primary_action == WorkflowAction.MANUAL_CHECK
            )
            summary[f"group.{v_commodity_id}.customer_absent_skipped_count"] = sum(
                1 for result in group_results if result.price_vs_customer_check == CUSTOMER_ABSENT_SKIPPED
            )
    return audit_response.model_copy(update={"record_results": projected, "summary": summary})


def build_formal_response(
    rows: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    price_states: list[CustomerPriceBusinessState],
    model_skipped_ordinals: set[int],
    model_results: Mapping[tuple[str, ...], TitleMatchModelResult],
) -> SaasSameProductApprovalAuditResponse:
    records = build_records(rows, enriched)
    response = audit_saas_approval_records(
        records,
        use_model=True,
        use_link_audit=True,
        use_crawl_result=False,
        precomputed_title_model_results=dict(model_results),
    )
    return project_customer_absent_results(response, price_states, enriched, model_skipped_ordinals)


def failed_customer_link_native_row(
    headers: Sequence[str], failed: Mapping[str, Any]
) -> dict[str, Any]:
    from app.workflows.incremental_price_audit_finalize import _failed_customer_link_native_row as formal_row

    return formal_row(headers, failed)


def failed_customer_link_record(failed: Mapping[str, Any]) -> SaasSameProductApprovalAuditResult:
    from app.workflows.incremental_price_audit_finalize import _failed_customer_link_record as formal_record

    return formal_record(failed)


def numeric_customer_price(info: Mapping[str, Any]) -> dict[str, Any]:
    from app.workflows.incremental_price_audit_finalize import _numeric_customer_price as formal_numeric

    return formal_numeric(info)


def apply_failed_customer_link_projection(
    headers: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    enriched: Sequence[Mapping[str, Any]],
    records: Sequence[Any],
    projection: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any]]:
    """Apply the official failed-link overlay/append to one projected row set."""

    projected_rows = [dict(row) for row in rows]
    projected_enriched = [dict(info) for info in enriched]
    projected_records = list(records)
    for index, failed in projection.failed_by_frozen_index:
        row = dict(projected_rows[index])
        row["__page_price_value"] = None
        row["__page_price_status"] = FAILED_LINK_STATUS_TEXT
        row["__page_price_source"] = ""
        projected_rows[index] = row
        projected_enriched[index] = numeric_customer_price(projected_enriched[index])
        projected_records[index] = failed_customer_link_record(failed)
    for failed in projection.appended_failures:
        projected_rows.append(failed_customer_link_native_row(headers, failed))
        customer = failed.get("customer_evidence")
        projected_enriched.append(
            numeric_customer_price(customer) if isinstance(customer, Mapping) else {}
        )
        projected_records.append(failed_customer_link_record(failed))
    return projected_rows, projected_enriched, projected_records


__all__ = [
    "CUSTOMER_ABSENT_SKIP_REASON",
    "FAILED_LINK_STATUS_TEXT",
    "ProjectionBlocked",
    "ProjectionClassification",
    "RowClassification",
    "accumulate_customer_price_state",
    "apply_failed_customer_link_projection",
    "build_formal_response",
    "classify_early_row_state",
    "classify_projection_rows",
    "decode_frozen_json",
    "detail_failure",
    "failed_customer_link_native_row",
    "failed_customer_link_record",
    "model_key",
    "numeric_customer_price",
    "project_customer_absent_results",
]
