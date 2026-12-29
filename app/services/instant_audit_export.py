"""E1 immediate current-result snapshot export (read-only, isolated, atomic).

This module never constructs DailyAuditStore, never opens a writable SQLite
connection for business state and never calls review/finalize/remote actions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any, Callable, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.services.cnnc_file_identity import (
    KIND_PROGRESS_SNAPSHOT,
    SNAPSHOT_SHEET,
    bind_workbook_identity,
)
from app.services.audit_display_v2 import (
    FormalV2HeaderDrift,
    paint_title_cell,
    should_paint_title_not_same,
    validate_f_title_header,
)
from app.services.delivery_namespace import (
    INSTANT_SNAPSHOT_NAMESPACE,
    acquire_export_lock,
    find_idempotent_delivery,
    publish_delivery_attempt,
    quiesce_and_recover,
)
from app.services.incremental_audit_runtime import (
    runtime_paths, _configured_model_name, TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION,
)
from app.services.page_price_semantics import crawl_identity, decode_crawl_result, valid_page_price_result
from app.services.customer_price_semantics import customer_price_business_state, CUSTOMER_ABSENT_SKIPPED
from app.services.saas_audit_core import crawl_fingerprint, detail_fingerprint, model_fingerprint
from app.services.customer_match_attributes import (
    attribute_evidence_is_verified,
    collect_customer_attributes,
    customer_attribute_cache_key,
)
from app.services.same_product_match_policy import (
    LEGACY_POLICY, SameProductPolicyError, load_same_product_policy, pinned_contract, resolve_run_policy,
)
from app.workflows.incremental_price_audit import TickConfig, _config_for_policy, _model_markers_are_valid, _model_cache_attributes_key
from urllib.parse import urlsplit
from app.services.snapshot_membership import membership_source_id
from scripts.audit_saas_excel_file import _display_header, _format_cell_value


TENANT_ID = "188605"
POOL_ID = "222"
SHANGHAI = ZoneInfo("Asia/Shanghai")
_EXPORT_LOCK_WAIT = 2.0
_TEXT_PREFIX = ("=", "+", "-", "@")
_SECRET_RE = re.compile(r"(?i)(AT-[^\s'\";,]+|Bearer\s+\S+|(?:token|cookie|authorization)\s*[:=]\s*[^\s;,]+)")


class InstantExportError(RuntimeError):
    def __init__(self, code: str, message: str = "", *, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(message or code)


def _iso_now(now: datetime | None = None) -> str:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_hyperlink(value: Any) -> str | None:
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (
        parts.hostname
        and not parts.username
        and not parts.password
        and not any(ord(char) < 32 for char in value)
    ):
        return value
    return None


def _verified_customer_attributes(
    row: Mapping[str, Any], info: Mapping[str, Any]
) -> list[dict[str, Any]] | None:
    """Validate that binary-policy attribute proof belongs to this exact row.

    The shared predicate only checks shape.  A persisted foreign document's
    verified-looking evidence must never become this row's model input.
    """

    if not attribute_evidence_is_verified(info):
        return None
    evidence = info.get("attributeEvidence")
    if not isinstance(evidence, Mapping):
        return None
    expected_document = str(row.get("vCommodityId") or row.get("documentId") or "").strip()
    expected_category = str(row.get("fourCategoryId") or "").strip()
    if str(evidence.get("documentId") or "").strip() != expected_document:
        return None
    if str(evidence.get("fourCategoryId") or "").strip() != expected_category:
        return None
    containers = evidence.get("containers")
    raw_count = evidence.get("rawItemCount")
    if not isinstance(containers, list) or not containers:
        return None
    if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
        return None
    total_count = 0
    for container in containers:
        if not isinstance(container, Mapping):
            return None
        if str(container.get("field") or "") not in {"specs", "materialSpecs"}:
            return None
        count = container.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        total_count += count
    if total_count != raw_count:
        return None
    if evidence.get("empty") is not (raw_count == 0):
        return None
    stored_attributes = info.get("customerAttributes")
    if not isinstance(stored_attributes, list):
        return None
    try:
        normalized = collect_customer_attributes(info, row)
        normalized_key = customer_attribute_cache_key(normalized)
        stored_key = customer_attribute_cache_key(stored_attributes)
    except (TypeError, ValueError):
        return None
    if stored_key != normalized_key:
        return None
    if "mergedItemCount" in evidence:
        merged = evidence.get("mergedItemCount")
        if isinstance(merged, bool) or not isinstance(merged, int) or merged != len(stored_attributes):
            return None
    expected_status = "VERIFIED" if stored_attributes else "VERIFIED_EMPTY"
    if str(info.get("attributeStatus") or "") != expected_status:
        return None
    return normalized


def _parse_evidence(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None
    return None


def _snapshot_is_trusted(evidence: dict[str, Any]) -> tuple[bool, str]:
    if evidence.get("snapshot_observation_provable") is not True:
        return False, "SNAPSHOT_NOT_PROVABLE"
    for flag in ("partial", "failed", "read_failed", "drift", "snapshot_drift", "incomplete"):
        if evidence.get(flag) is True:
            return False, "SNAPSHOT_PARTIAL_OR_DRIFT"
    if evidence.get("complete") is False:
        return False, "SNAPSHOT_INCOMPLETE"
    if str(evidence.get("source_label") or "").strip() != "incremental-runtime":
        return False, "SNAPSHOT_SOURCE_UNKNOWN"
    pages = evidence.get("pages")
    if not isinstance(pages, list) or not pages:
        return False, "SNAPSHOT_PAGES_MISSING"
    for side, count_key in (("saas", "saas_count"), ("customer", "customer_count")):
        count = evidence.get(count_key)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return False, "SNAPSHOT_COUNT_INVALID"
        side_pages = [p for p in pages if isinstance(p, Mapping) and p.get("side") == side]
        if not side_pages:
            return False, "SNAPSHOT_PAGES_MISSING"
        rows = 0
        for number, page in enumerate(side_pages, 1):
            if (
                not isinstance(page.get("row_count"), int)
                or isinstance(page.get("row_count"), bool)
                or page["row_count"] < 0
                or type(page.get("page")) is not int or page["page"] != number
                or type(page.get("count")) is not int or page["count"] != count
                or not isinstance(page.get("payload_digest"), str)
                or not page.get("payload_digest")
            ):
                return False, "SNAPSHOT_PAGE_EVIDENCE_INVALID"
            rows += int(page["row_count"])
        if rows != count:
            return False, "SNAPSHOT_PAGE_COUNT_MISMATCH"
        digest_key = f"{side}_content_digest"
        if not isinstance(evidence.get(digest_key), str) or not evidence.get(digest_key):
            return False, "SNAPSHOT_CONTENT_DIGEST_MISSING"
    return True, ""


def _reason_text(value: Any, limit: int = 180) -> str:
    text = _SECRET_RE.sub("***", str(value or "")).strip()
    return text[:limit]


def _stage_complete(stage: Mapping[str, Any] | None) -> tuple[bool, str]:
    if not stage:
        return False, "STAGE_NOT_RECORDED"
    state = str(stage.get("state") or "").upper()
    if state in {"SUCCESS", "COMPLETED", "SKIPPED", "NOT_APPLICABLE", "COMPLETE"}:
        result = stage.get("result_json")
        if state == "SUCCESS" and isinstance(result, str):
            try:
                parsed = json.loads(result)
                if isinstance(parsed, dict) and (parsed.get("skipped") is True or parsed.get("not_applicable") is True):
                    return True, "STAGE_SKIPPED_" + str(parsed.get("reason_code") or parsed.get("reason") or "BUSINESS_RULE")[:80]
            except (ValueError, TypeError):
                pass
        return True, ""
    detail = _reason_text(stage.get("error_text") or "", 100)
    return False, (f"{state or 'UNKNOWN'}" + (f":{detail}" if detail else ""))


def _snapshot_config(run, business_date):
    policy = LEGACY_POLICY
    if pinned_contract(run):
        try:
            loaded = load_same_product_policy(Path(__file__).resolve().parents[2], business_date)
            policy = resolve_run_policy(loaded, run, created_in_this_invocation=False)
        except SameProductPolicyError as exc:
            raise InstantExportError("MATCHING_CONTRACT_DRIFT", status=409) from exc
    config = TickConfig(business_date=business_date, matching_policy=policy,
                      model_name=policy.model_name or _configured_model_name(),
                      model_prompt_version=TITLE_MATCH_PROMPT_VERSION,
                      model_schema_version=TITLE_MATCH_SCHEMA_VERSION)
    return _config_for_policy(config, policy)


def _capture_rows(connection: sqlite3.Connection, snapshot_id: int, config: TickConfig) -> list[dict[str, Any]]:
    """Materialise one consistent membership + stage view inside the caller's read tx."""

    source_id = membership_source_id(connection, snapshot_id)
    member_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(snapshot_members)")
    }
    row_expr = "COALESCE(m.row_json, i.row_json)" if "row_json" in member_columns else "i.row_json"
    raw_rows = connection.execute(
        f"""SELECT m.row_ordinal, m.duplicate_ordinal, m.audit_item_id,
                   i.v_commodity_id, i.sku_id, i.source_fingerprint,
                   i.customer_fingerprint, {row_expr} AS row_json
            FROM snapshot_members m JOIN audit_items i ON i.id=m.audit_item_id
            WHERE m.snapshot_id=? ORDER BY m.row_ordinal""",
        (source_id,),
    ).fetchall()
    stages: dict[tuple[int, str], dict[str, Any]] = {}
    for row in connection.execute(
        """SELECT w.audit_item_id, w.stage, w.fingerprint, w.state, w.error_text,
                  w.result_json
           FROM stage_work w JOIN audit_items i ON i.id=w.audit_item_id
           JOIN snapshots s ON s.run_id=i.run_id
           WHERE s.id=? AND w.stage IN ('DETAIL','MODEL')""",
        (snapshot_id,),
    ).fetchall():
        stages[(int(row["audit_item_id"]), str(row["stage"]).upper())] = dict(row)
    crawl_rows: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in connection.execute(
        """SELECT id, source_id, sku_id, exact_url, mall_key, backend_version, fingerprint, state, result_json, error_text
           FROM crawl_work WHERE run_id=(SELECT run_id FROM snapshots WHERE id=?)""",
        (snapshot_id,),
    ).fetchall():
        item = dict(row)
        crawl_rows.setdefault(tuple(str(item[k] or "").strip() for k in ("source_id", "sku_id", "exact_url")), []).append(item)
    captured: list[dict[str, Any]] = []
    for raw in raw_rows:
        try:
            row = json.loads(str(raw["row_json"] or "{}"))
        except (ValueError, TypeError):
            row = None
        if not isinstance(row, dict):
            row = {}
            corrupt_row = True
        else:
            corrupt_row = False
        item_id = int(raw["audit_item_id"])
        incomplete_reasons: list[str] = []
        notes: list[str] = []
        if corrupt_row:
            incomplete_reasons.append("OBSERVED_ROW_CORRUPT")
        if not str(raw["v_commodity_id"] or "").strip() or not str(raw["sku_id"] or "").strip():
            incomplete_reasons.append("BUSINESS_KEY_MISSING")
        detail = stages.get((item_id, "DETAIL"))
        ok, reason = _stage_complete(detail)
        if not ok:
            incomplete_reasons.append("DETAIL_" + reason)
        elif reason:
            notes.append("Detail/" + reason)
        info = _parse_evidence((detail or {}).get("result_json")) or {}
        if not ok or detail["fingerprint"] != detail_fingerprint(row, config.business_date):
            if ok:
                incomplete_reasons.append("DETAIL_FINGERPRINT_MISMATCH")
                ok = False
            info = {}
        price_state = customer_price_business_state((detail or {}).get("state"), info, "")
        absent = price_state.key == CUSTOMER_ABSENT_SKIPPED
        if price_state.blocking and ok:
            incomplete_reasons.append("CUSTOMER_" + price_state.key)
        customer_price = info.get("customerPrice") if not price_state.blocking and not absent else None
        model = stages.get((item_id, "MODEL"))
        final_title_match_result = ""
        if absent:
            notes.append(CUSTOMER_ABSENT_SKIPPED)
        elif ok:
            if config.matching_policy.is_binary:
                validated_attributes = _verified_customer_attributes(row, info)
                if validated_attributes is None:
                    incomplete_reasons.append("ATTRIBUTE_EVIDENCE_UNVERIFIED")
                    validated_attributes = None
            else:
                try:
                    validated_attributes = collect_customer_attributes(row, info)
                except (TypeError, ValueError):
                    validated_attributes = None
            if config.matching_policy.is_binary and validated_attributes is None:
                pass
            elif validated_attributes is None:
                incomplete_reasons.append("MODEL_INPUT_INVALID")
            else:
                result = _parse_evidence((model or {}).get("result_json")) or {}
                model_row = {**row, "customerAttributes": validated_attributes}
                if not model or model["state"] != "SUCCESS":
                    incomplete_reasons.append("MODEL_" + str((model or {}).get("state") or "NOT_RECORDED"))
                elif (model.get("fingerprint") != model_fingerprint(
                        model_row, config.model_name, config.model_prompt_version, config.model_schema_version,
                        attributes_key=_model_cache_attributes_key(config, model_row))
                      or not _model_markers_are_valid(config, model_row, result)
                      or (not config.matching_policy.is_binary and result.get("_matching_contract_hash"))):
                    incomplete_reasons.append("MODEL_INPUT_MISMATCH")
                else:
                    verdict = str(result.get("match_result") or result.get("title_match_result") or "")
                    if verdict in {"SAME", "NOT_SAME"} or (verdict == "MANUAL_REVIEW" and not config.matching_policy.is_binary):
                        final_title_match_result = verdict
                    else:
                        incomplete_reasons.append("MODEL_INVALID_OR_UNAVAILABLE")
        page_price = None
        candidate = None
        required = bool(row.get("__crawl_required", bool(str(row.get("extLink") or "").strip())))
        if required and not absent:
            row_mall = str(row.get("__crawl_mall_key") or "").strip()
            row_backend = str(row.get("__crawl_backend_version") or "").strip()
            if not row_mall or not row_backend:
                incomplete_reasons.append("CRAWL_POLICY_MISSING")
            else:
                candidates = [
                    c for c in crawl_rows.get(crawl_identity(row), [])
                    if str(c["mall_key"]).strip() == row_mall
                    and str(c["backend_version"]).strip() == row_backend
                    and c["fingerprint"] == crawl_fingerprint(
                        row, row_mall, config.business_date, row_backend
                    )
                ]
                if len(candidates) != 1:
                    incomplete_reasons.append("CRAWL_UNPLANNED_OR_AMBIGUOUS")
                else:
                    candidate = candidates[0]
                    price_result = decode_crawl_result(candidate)
                    if candidate["state"] != "SUCCESS":
                        incomplete_reasons.append("CRAWL_" + str(candidate["state"]))
                    elif not price_result or not valid_page_price_result(price_result):
                        incomplete_reasons.append("CRAWL_SUCCESS_NO_VALID_PRICE")
                    else:
                        page_price = price_result["page_price_value"]
        completed = not incomplete_reasons
        stage_fingerprints = {
            stage: {
                "fingerprint": str((stages.get((item_id, stage)) or {}).get("fingerprint") or ""),
                "state": str((stages.get((item_id, stage)) or {}).get("state") or ""),
            }
            for stage in ("DETAIL", "MODEL")
        }
        if candidate is not None:
            stage_fingerprints["CRAWL"] = {"fingerprint": candidate["fingerprint"], "state": candidate["state"]}
        captured.append(
            {
                "row_ordinal": int(raw["row_ordinal"]),
                "duplicate_ordinal": int(raw["duplicate_ordinal"]),
                "membership_source_id": int(source_id),
                "audit_item_id": item_id,
                "vCommodityId": str(raw["v_commodity_id"] or ""),
                "skuId": str(raw["sku_id"] or ""),
                "source_fingerprint": str(raw["source_fingerprint"] or ""),
                "customer_fingerprint": str(raw["customer_fingerprint"] or ""),
                "stage_fingerprints": stage_fingerprints,
                "observed_row_json": row,
                "completion_status": "completed" if completed else "incomplete",
                "final_title_match_result": final_title_match_result,
                "customer_price": customer_price,
                "page_price": page_price,
                "reason": "; ".join(incomplete_reasons),
                "notes": "; ".join(n for n in notes if n),
            }
        )
    return captured


def _set_text(cell: Any, value: Any) -> None:
    if isinstance(value, str):
        cell.value = value
        # Literal text even when the source title begins with = + - @.
        cell.data_type = "s"
    elif value is None:
        cell.value = None
    else:
        cell.value = value


def _write_workbook(path: Path, captured: Mapping[str, Any], now: Any) -> None:
    business_date = str(captured["business_date"])
    export_id = str(captured["export_id"])
    rows = captured["rows"]
    completed = captured["completed_count"]
    incomplete = captured["incomplete_count"]
    wb = Workbook()
    info = wb.active
    info.title = "说明"
    info_rows = [
        ("当前快照 · 不可审批", ""),
        ("业务日", business_date),
        ("来源快照 ID", captured["source_snapshot_id"]),
        ("成员来源 ID", captured["membership_source_id"]),
        ("捕获时刻", captured["captured_at"]),
        ("数据版本", captured["data_version"]),
        ("导出 ID", export_id),
        ("总行数", len(rows)),
        ("已完成", completed),
        ("未完成", incomplete),
        ("说明", "本文件是即时当前结果快照，不是正式收口表；新旧审批入口均拒绝。"),
        ("数据整理完成时间", captured.get("rendered_at", "")),
    ]
    for key, value in info_rows:
        info.append([key, value])
    info["A1"].font = Font(bold=True, size=15)
    info.column_dimensions["A"].width = 22
    info.column_dimensions["B"].width = 88
    for row in info.iter_rows(min_col=2, max_col=2):
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    sheet = wb.create_sheet(SNAPSHOT_SHEET)
    source_headers = [str(h) for h in captured["headers"]]
    display_headers = [_display_header(h) for h in source_headers] + ["处理状态", "未完成原因", "客户价", "采集页面价", "标题匹配结果"]
    sheet.append(display_headers)
    validate_f_title_header(sheet)
    header_fill = PatternFill("solid", fgColor="D9E1F2")
    for column in range(1, len(display_headers) + 1):
        cell = sheet.cell(1, column)
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for excel_row, row_in in enumerate(rows, 2):
        raw = row_in["observed_row_json"]
        for index, raw_header in enumerate(source_headers, start=1):
            value = raw.get(raw_header)
            try:
                value = _format_cell_value(value)
            except Exception:  # noqa: BLE001
                pass
            cell = sheet.cell(excel_row, index)
            _set_text(cell, value)
            if raw_header == "extLink":
                safe_link = _safe_hyperlink(value)
                if safe_link:
                    cell.hyperlink = safe_link
        for n, field in enumerate(("customer_price", "page_price", "final_title_match_result"), len(source_headers) + 3):
            _set_text(sheet.cell(excel_row, n), _format_cell_value(row_in[field]))
        sheet.cell(excel_row, len(source_headers) + 1).value = (
            "已完成" if row_in["completion_status"] == "completed" else "未完成"
        )
        reason = row_in["reason"]
        if not reason and row_in.get("notes"):
            reason = "说明：" + str(row_in["notes"])
        _set_text(sheet.cell(excel_row, len(source_headers) + 2), reason)
        if should_paint_title_not_same(
            completed=row_in["completion_status"] == "completed",
            title_match_result=row_in.get("final_title_match_result"),
        ):
            paint_title_cell(sheet.cell(excel_row, 6))
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(display_headers))}{max(sheet.max_row, 1)}"
    for index, header in enumerate(display_headers, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = 24 if index <= len(source_headers) else 18

    identity = bind_workbook_identity(
        wb,
        KIND_PROGRESS_SNAPSHOT,
        business_date=business_date,
        source_snapshot_id=str(captured["source_snapshot_id"]),
        export_id=export_id,
        producer_version="instant-audit-export-v1",
    )
    if identity.approval_allowed or identity.kind != KIND_PROGRESS_SNAPSHOT:
        raise InstantExportError("SNAPSHOT_IDENTITY_INVALID", status=500)
    if callable(now):
        rendered_at = _iso_now(now())
    elif isinstance(now, datetime):
        rendered_at = _iso_now(now)
    else:
        rendered_at = _iso_now()
    captured["rendered_at"] = rendered_at
    for row_index in range(1, int(info.max_row) + 1):
        if str(info.cell(row_index, 1).value or "") == "数据整理完成时间":
            info.cell(row_index, 2).value = rendered_at
            info.cell(row_index, 2).data_type = "s"
            break
    wb.save(str(path))


def _validate_written_file(path: Path, captured: Mapping[str, Any]) -> None:
    wb = load_workbook(path, read_only=False, data_only=False)
    try:
        if "说明" not in wb.sheetnames or SNAPSHOT_SHEET not in wb.sheetnames:
            raise InstantExportError("EXPORT_VALIDATION_FAILED", "sheets missing", status=500)
        if "record_results" in wb.sheetnames or "record_results_v2" in wb.sheetnames:
            raise InstantExportError("EXPORT_IDENTITY_INVALID", status=500)
        sheet = wb[SNAPSHOT_SHEET]
        if int(sheet.max_row) != len(captured["rows"]) + 1:
            raise InstantExportError("EXPORT_ROW_COUNT_MISMATCH", status=500)
        if int(sheet.max_column) != len(captured["headers"]) + 5:
            raise InstantExportError("EXPORT_COLUMN_COUNT_MISMATCH", status=500)
        try:
            validate_f_title_header(sheet)
        except FormalV2HeaderDrift as exc:
            raise InstantExportError("EXPORT_HEADER_MISMATCH", status=500) from exc
        info = wb["说明"]
        info_values = {
            str(info.cell(row_index, 1).value or ""): info.cell(row_index, 2).value
            for row_index in range(1, int(info.max_row) + 1)
        }
        if "当前快照 · 不可审批" not in str(info.cell(1, 1).value or ""):
            raise InstantExportError("EXPORT_IDENTITY_INVALID", status=500)
        if str(info_values.get("导出 ID") or "") != str(captured["export_id"]):
            raise InstantExportError("EXPORT_VALUE_MISMATCH", "export id", status=500)
        if captured.get("rendered_at") and str(info_values.get("数据整理完成时间") or "") != str(captured["rendered_at"]):
            raise InstantExportError("EXPORT_TIME_MISMATCH", status=500)
        headers = [str(header) for header in captured["headers"]]
        try:
            link_col = headers.index("extLink") + 1
        except ValueError:
            link_col = None
        status_col = len(headers) + 1
        reason_col = len(headers) + 2
        completed_on_sheet = 0
        reason_counts_on_sheet: dict[str, int] = {}
        for excel_row, row in enumerate(captured["rows"], 2):
            expected = [_format_cell_value(row["observed_row_json"].get(h)) for h in captured["headers"]]
            expected.extend([
                "已完成" if row["completion_status"] == "completed" else "未完成",
                row["reason"] or ("说明：" + row["notes"] if row["notes"] else ""),
                *(_format_cell_value(row[key]) for key in ("customer_price", "page_price", "final_title_match_result")),
            ])
            for col, value in enumerate(expected, 1):
                cell = sheet.cell(excel_row, col)
                if cell.data_type == "f" or cell.value != (None if value == "" else value):
                    raise InstantExportError("EXPORT_VALUE_MISMATCH", status=500)
                if isinstance(value, str) and value and cell.data_type != "s":
                    raise InstantExportError("EXPORT_CELL_TYPE_MISMATCH", status=500)
            if link_col is not None:
                cell = sheet.cell(excel_row, link_col)
                actual_link = cell.hyperlink.target if cell.hyperlink is not None else None
                if actual_link != _safe_hyperlink(row["observed_row_json"].get("extLink")):
                    raise InstantExportError("EXPORT_LINK_MISMATCH", status=500)
            title = sheet.cell(excel_row, 6)
            yellow = title.fill.fill_type == "solid" and title.fill.fgColor.rgb == "FFFFEB9C"
            if yellow != should_paint_title_not_same(completed=row["completion_status"] == "completed",
                                                    title_match_result=row["final_title_match_result"]):
                raise InstantExportError("EXPORT_STYLE_MISMATCH", status=500)
            status = str(sheet.cell(excel_row, status_col).value or "")
            if status == "已完成":
                completed_on_sheet += 1
            elif status == "未完成":
                primary = str(sheet.cell(excel_row, reason_col).value or "").partition("; ")[0]
                if not primary:
                    raise InstantExportError("EXPORT_REASON_MISSING", status=500)
                reason_counts_on_sheet[primary] = reason_counts_on_sheet.get(primary, 0) + 1
            else:
                raise InstantExportError("EXPORT_VALUE_MISMATCH", "status", status=500)
        expected_reason_counts: dict[str, int] = {}
        for row in captured["rows"]:
            if row["completion_status"] != "completed":
                primary = str(row["reason"] or "").partition("; ")[0]
                if not primary:
                    raise InstantExportError("EXPORT_CLASSIFICATION_MISMATCH", status=500)
                expected_reason_counts[primary] = expected_reason_counts.get(primary, 0) + 1
        if completed_on_sheet != int(captured["completed_count"]):
            raise InstantExportError("EXPORT_CLASSIFICATION_MISMATCH", status=500)
        if len(captured["rows"]) - completed_on_sheet != int(captured["incomplete_count"]):
            raise InstantExportError("EXPORT_CLASSIFICATION_MISMATCH", status=500)
        if reason_counts_on_sheet != expected_reason_counts or sum(reason_counts_on_sheet.values()) != int(captured["incomplete_count"]):
            raise InstantExportError("EXPORT_CLASSIFICATION_MISMATCH", status=500)
    finally:
        wb.close()


def _export_lock(
    paths: Any,
    request_deadline: float,
    *,
    monotonic: Callable[[], float] | None = None,
) -> Any:
    mono = monotonic or time.monotonic
    return acquire_export_lock(
        INSTANT_SNAPSHOT_NAMESPACE,
        paths,
        request_deadline,
        mono,
        error_cls=InstantExportError,
        wait_seconds=_EXPORT_LOCK_WAIT,
        owner={"pid": os.getpid(), "command": "instant-snapshot-export"},
    )


def _legacy_export_namespace_occupied(paths: Any, export_id: str) -> bool:
    """A new business id may not shadow a pre-v2 registry, workbook, or marker."""

    export_root = paths.run_dir / "instant_exports"
    for path in (
        export_root / "registry" / f"{export_id}.json",
        export_root / "files" / f"{export_id}.xlsx",
        export_root / "delivery_tx" / f"{export_id}.json",
    ):
        try:
            os.lstat(path)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True  # cannot prove the historical namespace is free
    return False


_UNCERTAIN_SNAPSHOT_ERRORS = {
    "SNAPSHOT_COMMIT_UNREADABLE",
    "SNAPSHOT_COMMIT_RECORD_MISSING",
    "SNAPSHOT_COMMIT_RECORD_UNREADABLE",
    "SNAPSHOT_REGISTRY_UNREADABLE",
    "SNAPSHOT_FILE_UNREADABLE",
}


def _find_idempotent(
    paths: Any, digest: str, business_date: str | None = None
) -> dict[str, Any] | None:
    if business_date is None:
        return None
    from app.services.audit_deliveries import _load_snapshot_record

    def inspect_candidate(export_id: str) -> tuple[Mapping[str, Any] | None, str]:
        return _load_snapshot_record(
            export_id, business_date, paths.run_dir.parent, fresh=True
        )

    return find_idempotent_delivery(
        INSTANT_SNAPSHOT_NAMESPACE,
        paths,
        key_hash=digest,
        request_fingerprint=INSTANT_SNAPSHOT_NAMESPACE.request_fingerprint(
            business_date, digest
        ),
        business_date=business_date,
        error_cls=InstantExportError,
        inspect_candidate=inspect_candidate,
        revoked_reason="SNAPSHOT_PUBLICATION_REVOKED",
        uncertain_reasons=_UNCERTAIN_SNAPSHOT_ERRORS,
    )


def _quiesce_and_recover(
    paths: Any, business_date: str, mono: Callable[[], float], deadline: float
) -> None:
    from app.services.audit_deliveries import EXPORT_ID_RE

    quiesce_and_recover(
        INSTANT_SNAPSHOT_NAMESPACE,
        paths,
        business_date,
        mono,
        deadline,
        export_id_re=EXPORT_ID_RE,
        error_cls=InstantExportError,
    )


def create_instant_snapshot_export(
    *,
    business_date: str,
    runtime_root: Path | str,
    idempotency_key: str,
    now: datetime | None = None,
    timeout_seconds: float = 10.0,
    clock: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> dict[str, Any]:
    if not str(idempotency_key or "").strip() or len(str(idempotency_key)) > 200:
        raise InstantExportError("BAD_IDEMPOTENCY_KEY", status=400)
    mono = monotonic or time.monotonic
    started_monotonic = mono()
    started_perf = time.perf_counter()
    deadline = started_monotonic + max(0.1, float(timeout_seconds))
    timings: dict[str, float] = {}
    if clock is not None:
        wall_clock = clock
    else:
        anchor = now if now is not None else _utc_now()
        _iso_now(anchor)  # validate timezone before using it as an anchor

        def wall_clock() -> datetime:
            return anchor + timedelta(seconds=mono() - started_monotonic)

    requested_at = _iso_now(now if now is not None else wall_clock())
    key_hash = INSTANT_SNAPSHOT_NAMESPACE.idempotency_key_hash(str(idempotency_key))
    request_fingerprint = INSTANT_SNAPSHOT_NAMESPACE.request_fingerprint(
        business_date, key_hash
    )
    paths = runtime_paths(business_date, runtime_root)
    if not paths.state_path.is_file():
        raise InstantExportError("NO_TRUSTED_SNAPSHOT", "当日尚无可信快照，无法生成当前结果", status=409)
    lock = _export_lock(paths, deadline, monotonic=mono)
    try:
        if mono() >= deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        existing = _find_idempotent(paths, key_hash, business_date)
        if existing is not None:
            # A crashed publication can leave an uncommitted private attempt;
            # wait for any gate holder, recover only provable private ownership,
            # and then re-evaluate the idempotency lookup.
            _quiesce_and_recover(paths, business_date, mono, deadline)
            existing = _find_idempotent(paths, key_hash, business_date)
        if existing is not None:
            if existing.get("request_fingerprint") != request_fingerprint:
                raise InstantExportError("IDEMPOTENCY_CONFLICT", status=409)
            from app.services.audit_deliveries import verify_snapshot_delivery

            if not verify_snapshot_delivery(
                existing.get("export_id", ""), business_date, runtime_root, fresh=True
            ).get("available"):
                raise InstantExportError("REGISTERED_EXPORT_UNAVAILABLE", status=409)
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            return {
                "export_id": existing["export_id"],
                "business_date": business_date,
                "reused": True,
                "download_url": f"/dashboard/api/deliveries/snapshot/{existing['export_id']}?date={business_date}",
                "record": existing,
            }
        if mono() >= deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        # One read transaction: all membership/stage reads see one commit point.
        capture_started = time.perf_counter()
        connection = sqlite3.connect(
            f"file:{paths.state_path.resolve().as_posix()}?mode=ro", uri=True, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN")
            run = connection.execute(
                """SELECT id, state, frozen_snapshot_id, metrics_json FROM daily_runs WHERE business_date=? AND tenant_id=? AND pool_id=?""",
                (business_date, TENANT_ID, POOL_ID),
            ).fetchone()
            captured_at = _iso_now(wall_clock())
            if run is None:
                raise InstantExportError("NO_TRUSTED_SNAPSHOT", status=409)
            frozen_id = run["frozen_snapshot_id"]
            snapshot = None
            selection = "frozen"
            if frozen_id is not None:
                snapshot = connection.execute("SELECT * FROM snapshots WHERE id=?", (int(frozen_id),)).fetchone()
                if snapshot is None or int(snapshot["run_id"]) != int(run["id"]):
                    raise InstantExportError("FROZEN_SNAPSHOT_MISSING", status=409)
            if snapshot is None:
                selection = "latest_trusted"
                candidates = connection.execute(
                    """SELECT s.* FROM snapshots s WHERE s.run_id=?
                       ORDER BY s.observed_at DESC, s.id DESC""",
                    (int(run["id"]),),
                ).fetchall()
                for candidate in candidates:
                    evidence = _parse_evidence(candidate["evidence_json"])
                    trusted, _reason = _snapshot_is_trusted(evidence or {})
                    if trusted and int(candidate["row_count"]) == int((evidence or {}).get("saas_count", -1)):
                        snapshot = candidate
                        break
                if snapshot is None:
                    raise InstantExportError("NO_TRUSTED_SNAPSHOT", "没有完整可信的业务快照", status=409)
            else:
                evidence = _parse_evidence(snapshot["evidence_json"]) or {}
                trusted, reason = _snapshot_is_trusted(evidence)
                if not trusted or int(snapshot["row_count"]) != int(evidence.get("saas_count", -1)):
                    raise InstantExportError("FROZEN_SNAPSHOT_UNTRUSTED", reason or "frozen snapshot evidence invalid", status=409)
            snapshot_id = int(snapshot["id"])
            try:
                headers = json.loads(str(snapshot["headers_json"] or "[]"))
            except (ValueError, TypeError):
                headers = []
            if not isinstance(headers, list) or not headers or not all(isinstance(h, str) and h for h in headers):
                raise InstantExportError("SNAPSHOT_HEADERS_INVALID", status=409)
            captured_rows = _capture_rows(connection, snapshot_id, _snapshot_config(dict(run), business_date))
            if len(captured_rows) != int(snapshot["row_count"]):
                raise InstantExportError("SNAPSHOT_MEMBERSHIP_INCOMPLETE", status=409)
            member_source_id = membership_source_id(connection, snapshot_id)
            connection.commit()
        except sqlite3.Error as exc:
            raise InstantExportError("STATE_READ_FAILED", type(exc).__name__, status=503) from exc
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
        timings["capture_ms"] = round((time.perf_counter() - capture_started) * 1000.0, 3)
        if mono() >= deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        # Keep cleanup/quiescence out of the pre-capture critical path so the
        # read transaction still snapshots membership before a just-started
        # concurrent writer commits.
        _quiesce_and_recover(paths, business_date, mono, deadline)
        export_id = "exp_" + uuid4().hex
        attempt_id = "att_" + secrets.token_hex(16)
        completed_count = sum(1 for r in captured_rows if r["completion_status"] == "completed")
        incomplete_count = len(captured_rows) - completed_count
        reason_counts: dict[str, int] = {}
        for row in captured_rows:
            reason = row["reason"].partition("; ")[0]
            if reason:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
        capture_hash = hashlib.sha256(
            json.dumps(captured_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        if completed_count + incomplete_count != len(captured_rows):
            raise InstantExportError("EXPORT_CLASSIFICATION_MISMATCH", status=500)
        if sum(reason_counts.values()) != incomplete_count:
            raise InstantExportError("EXPORT_CLASSIFICATION_MISMATCH", status=500)
        captured = {
            "export_id": export_id,
            "attempt_id": attempt_id,
            "business_date": business_date,
            "source_snapshot_id": snapshot_id,
            "membership_source_id": member_source_id,
            "selection": selection,
            "headers": headers,
            "rows": captured_rows,
            "completed_count": completed_count,
            "incomplete_count": incomplete_count,
            "captured_at": captured_at,
            "data_version": "snap-" + capture_hash[:20],
        }
        if mono() >= deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        from app.services.audit_deliveries import verify_snapshot_delivery

        def write_workbook(path: Path) -> Mapping[str, Any]:
            _write_workbook(path, captured, wall_clock)
            return {"rendered_at": captured.get("rendered_at")}

        def validate_written_file(path: Path) -> None:
            _validate_written_file(path, captured)

        def build_record(context: Mapping[str, Any]) -> Mapping[str, Any]:
            elapsed_ms = round((mono() - started_monotonic) * 1000.0, 3)
            return {
                "schema_version": 2,
                "delivery_format": INSTANT_SNAPSHOT_NAMESPACE.delivery_format,
                "export_id": export_id,
                "attempt_id": attempt_id,
                "business_date": business_date,
                "tenant_id": TENANT_ID,
                "commodity_pool_id": POOL_ID,
                "status": "REGISTERED",
                "display_version": INSTANT_SNAPSHOT_NAMESPACE.display_version,
                "source_snapshot_id": snapshot_id,
                "membership_source_id": captured["membership_source_id"],
                "selection": selection,
                "captured_at": captured_at,
                "requested_at": requested_at,
                "rendered_at": context["rendered_at"],
                "completed_at": context["completed_at"],
                "data_version": captured["data_version"],
                "row_count": len(captured_rows),
                "completed_count": completed_count,
                "incomplete_count": incomplete_count,
                "reason_counts": reason_counts,
                "capture_sha256": capture_hash,
                "idempotency_key_sha256": key_hash,
                "request_fingerprint": request_fingerprint,
                "workbook_relative_path": INSTANT_SNAPSHOT_NAMESPACE.workbook_relative_path(
                    attempt_id
                ),
                "workbook_sha256": context["workbook_sha256"],
                "rows": [
                    {k: v for k, v in row.items() if k not in {"observed_row_json"}}
                    | {"observed_row_sha256": hashlib.sha256(
                        json.dumps(row["observed_row_json"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
                    ).hexdigest()}
                    for row in captured_rows
                ],
                "elapsed_ms": elapsed_ms,
                "timings_ms": dict(context["timings"]),
            }

        def build_commit(
            context: Mapping[str, Any],
            record: Mapping[str, Any],
            record_digest: str,
        ) -> Mapping[str, Any]:
            return {
                "schema_version": 2,
                "kind": INSTANT_SNAPSHOT_NAMESPACE.commit_kind,
                "delivery_format": INSTANT_SNAPSHOT_NAMESPACE.delivery_format,
                "export_id": export_id,
                "attempt_id": attempt_id,
                "business_date": business_date,
                "tenant_id": TENANT_ID,
                "commodity_pool_id": POOL_ID,
                "record_relative_path": INSTANT_SNAPSHOT_NAMESPACE.record_relative_path(
                    attempt_id
                ),
                "record_sha256": record_digest,
                "workbook_relative_path": record["workbook_relative_path"],
                "workbook_sha256": context["workbook_sha256"],
                "capture_sha256": capture_hash,
                "idempotency_key_sha256": key_hash,
                "request_fingerprint": request_fingerprint,
                "source_snapshot_id": snapshot_id,
                "row_count": len(captured_rows),
                "completed_at": context["completed_at"],
                "requested_at": requested_at,
                "rendered_at": context["rendered_at"],
            }

        timed_record = publish_delivery_attempt(
            INSTANT_SNAPSHOT_NAMESPACE,
            paths=paths,
            runtime_root=runtime_root,
            business_date=business_date,
            export_id=export_id,
            attempt_id=attempt_id,
            requested_at=requested_at,
            deadline=deadline,
            monotonic=mono,
            started_perf=started_perf,
            started_monotonic=started_monotonic,
            timings=timings,
            error_cls=InstantExportError,
            iso_now=lambda: _iso_now(wall_clock()),
            write_workbook=write_workbook,
            validate_written_file=validate_written_file,
            build_record=build_record,
            build_commit=build_commit,
            verify_delivery=verify_snapshot_delivery,
            publication_conflict_guard=lambda: _legacy_export_namespace_occupied(
                paths, export_id
            ),
        )
        return {
            "export_id": export_id,
            "business_date": business_date,
            "reused": False,
            "download_url": f"/dashboard/api/deliveries/snapshot/{export_id}?date={business_date}",
            "record": timed_record,
        }
    finally:
        lock.release()


__all__ = [
    "InstantExportError",
    "create_instant_snapshot_export",
]
