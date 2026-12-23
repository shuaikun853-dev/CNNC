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
import stat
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
from app.services.daily_audit_store import ProcessLock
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
) -> ProcessLock:
    mono = monotonic or time.monotonic
    lock_path = paths.run_dir / "instant_exports" / ".export.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_deadline = min(request_deadline, mono() + _EXPORT_LOCK_WAIT)
    while True:
        if mono() >= request_deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        lock = ProcessLock(lock_path)
        try:
            return lock.acquire(owner={"pid": os.getpid(), "command": "instant-snapshot-export"})
        except Exception as exc:  # LeaseUnavailable
            now = mono()
            if now >= request_deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504) from exc
            if now >= lock_deadline:
                raise InstantExportError("EXPORT_BUSY", "已有即时出表正在进行，请稍后重试", status=429) from exc
            time.sleep(min(0.03, max(0.001, min(request_deadline, lock_deadline) - now)))


def _publication_gate(
    paths: Any,
    deadline: float,
    monotonic: Callable[[], float],
    *,
    owner: Mapping[str, Any],
) -> ProcessLock:
    from app.services.audit_deliveries import _snapshot_delivery_gate_path_for_paths

    gate = ProcessLock(_snapshot_delivery_gate_path_for_paths(paths))
    while True:
        if monotonic() >= deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        try:
            return gate.acquire(owner=owner)
        except Exception as exc:  # bounded wait for a cross-process reader gate
            now = monotonic()
            if now >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504) from exc
            time.sleep(min(0.02, max(0.001, deadline - now)))


_ATTEMPT_RE = re.compile(r"^att_[0-9a-f]{32}$")
_ATTEMPT_FILES = {"owner.json", "workbook.xlsx", "record.json", "commit.json"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _write_exclusive_bytes(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _regular_info(path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _REPARSE
        or getattr(info, "st_nlink", 1) not in (1, 2)
    ):
        return None
    return info


def _owned_file_identity(path: Path) -> dict[str, Any]:
    info = _regular_info(path)
    if info is None:
        raise OSError(f"not an ordinary private attempt file: {path.name}")
    data = path.read_bytes()
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "device": int(getattr(info, "st_dev", 0)),
        "inode": int(getattr(info, "st_ino", 0)),
    }


def _write_owner(attempt_dir: Path, owner: Mapping[str, Any]) -> None:
    raw = _json_bytes(owner)
    temp = attempt_dir / f".owner.{secrets.token_hex(8)}.new"
    try:
        _write_exclusive_bytes(temp, raw)
        os.replace(temp, attempt_dir / "owner.json")
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _record_owner_file(owner: dict[str, Any], attempt_dir: Path, name: str) -> None:
    owner.setdefault("files", {})[name] = _owned_file_identity(attempt_dir / name)
    _write_owner(attempt_dir, owner)


def _owner_manifest_for_attempt(run_dir: Path, attempt_id: str) -> dict[str, Any] | None:
    """Return ownership only when directory and every file identity still match."""

    if not _ATTEMPT_RE.fullmatch(attempt_id):
        return None
    attempt_dir = run_dir / "instant_exports" / "attempts" / attempt_id
    try:
        directory_info = os.lstat(attempt_dir)
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or getattr(directory_info, "st_file_attributes", 0) & _REPARSE
        ):
            return None
        entries = {entry.name for entry in attempt_dir.iterdir()}
    except OSError:
        return None
    if not entries or not entries.issubset(_ATTEMPT_FILES) or "owner.json" not in entries:
        return None
    owner_path = attempt_dir / "owner.json"
    if _regular_info(owner_path) is None:
        return None
    try:
        owner = json.loads(owner_path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(owner, dict):
        return None
    if (
        type(owner.get("schema_version")) is not int
        or owner.get("schema_version") != 2
        or owner.get("kind") != "instant_snapshot_attempt_owner"
        or owner.get("attempt_id") != attempt_id
        or not isinstance(owner.get("nonce"), str)
        or len(str(owner.get("nonce") or "")) != 32
    ):
        return None
    directory_identity = owner.get("directory_identity")
    if not isinstance(directory_identity, dict) or (
        directory_identity.get("device"), directory_identity.get("inode")
    ) != (int(getattr(directory_info, "st_dev", 0)), int(getattr(directory_info, "st_ino", 0))):
        return None
    files = owner.get("files")
    if not isinstance(files, dict) or not files:
        return None
    expected_entries = set(files) | {"owner.json"}
    if entries != expected_entries:
        return None
    for name, recorded in files.items():
        if name not in _ATTEMPT_FILES or name == "owner.json" or not isinstance(recorded, dict):
            return None
        path = attempt_dir / name
        info = _regular_info(path)
        if info is None:
            return None
        if (
            int(getattr(info, "st_dev", 0)),
            int(getattr(info, "st_ino", 0)),
            int(info.st_size),
        ) != (recorded.get("device"), recorded.get("inode"), recorded.get("size")):
            return None
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() != recorded.get("sha256"):
                return None
        except OSError:
            return None
    return owner


def _quarantine_owned_attempt(run_dir: Path, attempt_id: str) -> int:
    """Move one whole private attempt only after re-proving recorded ownership."""

    if _owner_manifest_for_attempt(run_dir, attempt_id) is None:
        return 0
    attempt_dir = run_dir / "instant_exports" / "attempts" / attempt_id
    parent = run_dir / "quarantine" / "instant_exports" / "attempts"
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    destination = parent / f"{attempt_id}.{secrets.token_hex(8)}"
    # Revalidate immediately before the rename; unknown/replaced ownership is left untouched.
    if _owner_manifest_for_attempt(run_dir, attempt_id) is None:
        return 0
    try:
        os.replace(attempt_dir, destination)
        return 1
    except OSError:
        return 0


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


def _recover_unfinished_exports(paths: Any, business_date: str) -> int:
    """Writer-only cleanup of dead v2 private attempts; never touches old/public files."""

    from app.services.audit_deliveries import (
        EXPORT_ID_RE,
        _delivery_gate_active_for_paths,
        _snapshot_commit_path_for_paths,
    )

    if _delivery_gate_active_for_paths(paths):
        return 0
    attempts = paths.run_dir / "instant_exports" / "attempts"
    if not attempts.is_dir():
        return 0
    try:
        names = sorted(path.name for path in attempts.iterdir())
    except OSError:
        return 0
    moved = 0
    for attempt_id in names:
        attempt_dir = attempts / attempt_id
        owner_path = attempt_dir / "owner.json"
        owner_info = _regular_info(owner_path)
        if owner_info is None:
            continue
        try:
            quick_owner = json.loads(owner_path.read_bytes().decode("utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if not isinstance(quick_owner, dict):
            continue
        quick_export_id = str(quick_owner.get("export_id") or "")
        if not EXPORT_ID_RE.fullmatch(quick_export_id):
            continue
        # Committed attempts are immutable live history: skip before hashing their
        # (potentially large) workbook on every later export.
        if os.path.lexists(_snapshot_commit_path_for_paths(paths, quick_export_id)):
            continue
        owner = _owner_manifest_for_attempt(paths.run_dir, attempt_id)
        if owner is None or owner.get("business_date") != business_date:
            continue
        export_id = str(owner.get("export_id") or "")
        if export_id != quick_export_id:
            continue
        # The lightweight check above is revalidated against the full owner
        # manifest; any public commit marker keeps the whole attempt untouched.
        moved += _quarantine_owned_attempt(paths.run_dir, attempt_id)
    return moved


def _quiesce_and_recover(
    paths: Any, business_date: str, mono: Callable[[], float], deadline: float
) -> None:
    from app.services.audit_deliveries import _delivery_gate_active_for_paths

    while _delivery_gate_active_for_paths(paths):
        if mono() >= deadline:
            raise InstantExportError("EXPORT_TIMEOUT", status=504)
        time.sleep(0.02)
    _recover_unfinished_exports(paths, business_date)
    if mono() >= deadline:
        raise InstantExportError("EXPORT_TIMEOUT", status=504)


_UNCERTAIN_SNAPSHOT_ERRORS = {
    "SNAPSHOT_COMMIT_UNREADABLE",
    "SNAPSHOT_COMMIT_RECORD_MISSING",
    "SNAPSHOT_COMMIT_RECORD_UNREADABLE",
    "SNAPSHOT_REGISTRY_UNREADABLE",
    "SNAPSHOT_FILE_UNREADABLE",
}


def _write_revocation_marker(
    paths: Any, export_id: str, attempt_id: str, business_date: str, reason: str
) -> bool:
    """Durably tombstone this exact attempt outside the public commit directory."""

    from app.services.audit_deliveries import _snapshot_revocation_path_for_attempt

    marker = _snapshot_revocation_path_for_attempt(paths, attempt_id)
    payload = {
        "schema_version": 2,
        "kind": "instant_snapshot_revocation",
        "export_id": export_id,
        "attempt_id": attempt_id,
        "business_date": business_date,
        "reason": reason,
    }
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        _write_exclusive_bytes(marker, _json_bytes(payload))
    except FileExistsError:
        pass
    except OSError:
        pass
    try:
        os.lstat(marker)
        return True
    except OSError:
        return False


def _timed_record_view(
    record: Mapping[str, Any],
    timings: Mapping[str, float],
    registration_started: float,
    started_perf: float,
) -> dict[str, Any]:
    """Return timing observations without mutating the immutable staged record."""

    finished = time.perf_counter()
    observed = dict(timings)
    observed["register_ms"] = round((finished - registration_started) * 1000.0, 3)
    observed["total_server_ms"] = round((finished - started_perf) * 1000.0, 3)
    return {**dict(record), "timings_ms": observed}


def _find_idempotent(paths: Any, digest: str, business_date: str | None = None) -> dict[str, Any] | None:
    if business_date is None:
        return None
    from app.services.audit_deliveries import (
        EXPORT_ID_RE,
        _load_snapshot_record,
        _snapshot_path_present,
    )

    ids: set[str] = set()
    request_fingerprint = hashlib.sha256(
        f"{business_date}|{TENANT_ID}|{POOL_ID}|snapshot|{digest}".encode("utf-8")
    ).hexdigest()
    for directory in (
        paths.run_dir / "instant_exports" / "commits",
        paths.run_dir / "instant_exports" / "registry",
    ):
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503) from exc
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE
        ):
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        try:
            entries = list(directory.iterdir())
        except OSError as exc:
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503) from exc
        for path in entries:
            if not path.name.endswith(".json") or not path.name.startswith("exp_"):
                continue
            export_id = path.name[:-5]
            if EXPORT_ID_RE.fullmatch(export_id):
                ids.add(export_id)
    for export_id in sorted(ids):
        commit_path = paths.run_dir / "instant_exports" / "commits" / f"{export_id}.json"
        registry_path = paths.run_dir / "instant_exports" / "registry" / f"{export_id}.json"
        lookup_path = commit_path if _snapshot_path_present(commit_path) else registry_path
        try:
            lookup_info = os.lstat(lookup_path)
            if (
                not stat.S_ISREG(lookup_info.st_mode)
                or getattr(lookup_info, "st_file_attributes", 0) & _REPARSE
            ):
                raise OSError("lookup path is not an ordinary file")
            candidate = json.loads(lookup_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503) from exc
        if not isinstance(candidate, dict):
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        candidate_key = candidate.get("idempotency_key_sha256")
        candidate_fingerprint = candidate.get("request_fingerprint")
        key_valid = (
            isinstance(candidate_key, str)
            and re.fullmatch(r"[0-9a-f]{64}", candidate_key) is not None
        )
        fingerprint_valid = (
            isinstance(candidate_fingerprint, str)
            and re.fullmatch(r"[0-9a-f]{64}", candidate_fingerprint) is not None
        )
        if not key_valid and not fingerprint_valid:
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        # Both are durable bindings of the same idempotency request. If one was
        # damaged or rewritten, the other must still prevent a duplicate; never
        # identify a candidate by a single mutable-looking field alone.
        same_key = (
            (key_valid and candidate_key == digest)
            or (fingerprint_valid and candidate_fingerprint == request_fingerprint)
        )
        if not same_key:
            continue
        record, error = _load_snapshot_record(
            export_id, business_date, paths.run_dir.parent, fresh=True
        )
        if error == "SNAPSHOT_PUBLICATION_REVOKED":
            continue
        if error in _UNCERTAIN_SNAPSHOT_ERRORS:
            raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        if record is None:
            raise InstantExportError("REGISTERED_EXPORT_UNAVAILABLE", status=409)
        if record.get("idempotency_key_sha256") == digest:
            return record
        raise InstantExportError("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
    return None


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
    key_hash = hashlib.sha256(str(idempotency_key).encode("utf-8")).hexdigest()
    request_fingerprint = hashlib.sha256(
        f"{business_date}|{TENANT_ID}|{POOL_ID}|snapshot|{key_hash}".encode("utf-8")
    ).hexdigest()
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
        export_root = paths.run_dir / "instant_exports"
        attempts_dir = export_root / "attempts"
        commits_dir = export_root / "commits"
        revocations_dir = export_root / "revocations"
        try:
            attempts_dir.mkdir(parents=True, exist_ok=True)
            commits_dir.mkdir(parents=True, exist_ok=True)
            revocations_dir.mkdir(parents=True, exist_ok=True)
            attempt_dir = attempts_dir / attempt_id
            attempt_dir.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise InstantExportError("EXPORT_NAME_CONFLICT", status=409) from exc
        except OSError as exc:
            raise InstantExportError("EXPORT_PUBLISH_FAILED", status=503) from exc
        workbook_path = attempt_dir / "workbook.xlsx"
        record_path = attempt_dir / "record.json"
        commit_path = attempt_dir / "commit.json"
        from app.services.audit_deliveries import (
            _snapshot_commit_path_for_paths,
            verify_snapshot_delivery,
        )

        public_commit_path = _snapshot_commit_path_for_paths(paths, export_id)
        owner: dict[str, Any] = {
            "schema_version": 2,
            "kind": "instant_snapshot_attempt_owner",
            "attempt_id": attempt_id,
            "export_id": export_id,
            "business_date": business_date,
            "tenant_id": TENANT_ID,
            "commodity_pool_id": POOL_ID,
            "nonce": secrets.token_hex(16),
            "created_pid": os.getpid(),
            "files": {},
        }
        committed = False
        public_commit_created = False
        gate: ProcessLock | None = None
        try:
            try:
                _write_exclusive_bytes(attempt_dir / "owner.json", _json_bytes(owner))
            except OSError as exc:
                raise InstantExportError("EXPORT_PUBLISH_FAILED", status=503) from exc
            render_started = time.perf_counter()
            _write_workbook(workbook_path, captured, wall_clock)
            timings["render_write_ms"] = round((time.perf_counter() - render_started) * 1000.0, 3)
            try:
                _record_owner_file(owner, attempt_dir, "workbook.xlsx")
            except OSError as exc:
                raise InstantExportError("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            readback_started = time.perf_counter()
            _validate_written_file(workbook_path, captured)
            workbook_raw = workbook_path.read_bytes()
            workbook_hash = hashlib.sha256(workbook_raw).hexdigest()
            timings["reopen_validate_hash_ms"] = round((time.perf_counter() - readback_started) * 1000.0, 3)
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            completed_at = _iso_now(wall_clock())
            captured["completed_at"] = completed_at
            registration_started = time.perf_counter()
            timings["pre_register_ms"] = round((registration_started - started_perf) * 1000.0, 3)
            record = {
                "schema_version": 2,
                "delivery_format": "instant_snapshot_commit_v2",
                "export_id": export_id,
                "attempt_id": attempt_id,
                "business_date": business_date,
                "tenant_id": TENANT_ID,
                "commodity_pool_id": POOL_ID,
                "status": "REGISTERED",
                "display_version": "progress_snapshot_v1",
                "source_snapshot_id": snapshot_id,
                "membership_source_id": captured["membership_source_id"],
                "selection": selection,
                "captured_at": captured_at,
                "requested_at": requested_at,
                "rendered_at": captured["rendered_at"],
                "completed_at": completed_at,
                "data_version": captured["data_version"],
                "row_count": len(captured_rows),
                "completed_count": completed_count,
                "incomplete_count": incomplete_count,
                "reason_counts": reason_counts,
                "capture_sha256": capture_hash,
                "idempotency_key_sha256": key_hash,
                "request_fingerprint": request_fingerprint,
                "workbook_relative_path": f"instant_exports/attempts/{attempt_id}/workbook.xlsx",
                "workbook_sha256": workbook_hash,
                "rows": [
                    {k: v for k, v in row.items() if k not in {"observed_row_json"}}
                    | {"observed_row_sha256": hashlib.sha256(
                        json.dumps(row["observed_row_json"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
                    ).hexdigest()}
                    for row in captured_rows
                ],
                "elapsed_ms": round((mono() - started_monotonic) * 1000.0, 3),
                "timings_ms": dict(timings),
            }
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            record_raw = _json_bytes(record)
            try:
                _write_exclusive_bytes(record_path, record_raw)
                _record_owner_file(owner, attempt_dir, "record.json")
            except OSError as exc:
                raise InstantExportError("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
            record_digest = hashlib.sha256(record_raw).hexdigest()
            commit_payload = {
                "schema_version": 2,
                "kind": "instant_snapshot_commit",
                "delivery_format": "instant_snapshot_commit_v2",
                "export_id": export_id,
                "attempt_id": attempt_id,
                "business_date": business_date,
                "tenant_id": TENANT_ID,
                "commodity_pool_id": POOL_ID,
                "record_relative_path": f"instant_exports/attempts/{attempt_id}/record.json",
                "record_sha256": record_digest,
                "workbook_relative_path": record["workbook_relative_path"],
                "workbook_sha256": workbook_hash,
                "capture_sha256": capture_hash,
                "idempotency_key_sha256": key_hash,
                "request_fingerprint": request_fingerprint,
                "source_snapshot_id": snapshot_id,
                "row_count": len(captured_rows),
                "completed_at": completed_at,
                "requested_at": requested_at,
                "rendered_at": captured["rendered_at"],
            }
            try:
                _write_exclusive_bytes(commit_path, _json_bytes(commit_payload))
                directory_info = os.lstat(attempt_dir)
                owner["directory_identity"] = {
                    "device": int(getattr(directory_info, "st_dev", 0)),
                    "inode": int(getattr(directory_info, "st_ino", 0)),
                }
                _record_owner_file(owner, attempt_dir, "commit.json")
            except OSError as exc:
                raise InstantExportError("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            gate = _publication_gate(
                paths, deadline, mono,
                owner={
                    "pid": os.getpid(),
                    "command": "instant-snapshot-export",
                    "business_date": business_date,
                    "export_id": export_id,
                    "attempt_id": attempt_id,
                },
            )
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            # Never link a candidate whose private ownership/files changed after staging.
            if _owner_manifest_for_attempt(paths.run_dir, attempt_id) is None:
                raise InstantExportError("EXPORT_PUBLISH_FAILED", status=503)
            if _legacy_export_namespace_occupied(paths, export_id):
                raise InstantExportError("EXPORT_NAME_CONFLICT", status=409)
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            try:
                os.link(commit_path, public_commit_path)
            except FileExistsError as exc:
                raise InstantExportError("EXPORT_NAME_CONFLICT", status=409) from exc
            except OSError as exc:
                raise InstantExportError("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
            public_commit_created = True
            # The legacy namespace is retired, but a raced historical creator
            # must still win without its public files being shadowed or moved.
            if _legacy_export_namespace_occupied(paths, export_id):
                raise InstantExportError("EXPORT_NAME_CONFLICT", status=409)
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            verified = verify_snapshot_delivery(
                export_id, business_date, runtime_root, fresh=True,
                _publication_gate_held=True,
            )
            if (
                not verified.get("available")
                or str(verified.get("workbook_sha256") or "").lower() != workbook_hash
            ):
                raise InstantExportError("EXPORT_PUBLISH_FAILED", status=503)
            if mono() >= deadline:
                raise InstantExportError("EXPORT_TIMEOUT", status=504)
            committed = True
            return {
                "export_id": export_id,
                "business_date": business_date,
                "reused": False,
                "download_url": f"/dashboard/api/deliveries/snapshot/{export_id}?date={business_date}",
                "record": _timed_record_view(
                    record, timings, registration_started, started_perf
                ),
            }
        except BaseException as exc:
            revocation_written = False
            if gate is not None and not committed and public_commit_created:
                revocation_written = _write_revocation_marker(
                    paths, export_id, attempt_id, business_date,
                    "EXPORT_TIMEOUT" if isinstance(exc, InstantExportError) and exc.code == "EXPORT_TIMEOUT" else "EXPORT_FAILED",
                )
                revoked = False
                try:
                    # Only remove the exact inode published by this invocation;
                    # a colliding replacement is never touched.
                    if os.path.samefile(public_commit_path, commit_path):
                        public_commit_path.unlink(missing_ok=True)
                        revoked = not os.path.lexists(public_commit_path)
                except OSError:
                    pass
                if not revoked:
                    try:
                        if os.path.samefile(public_commit_path, commit_path):
                            revoked_dir = paths.run_dir / "quarantine" / "instant_exports" / "revoked"
                            revoked_dir.mkdir(parents=True, exist_ok=True)
                            os.replace(
                                public_commit_path,
                                revoked_dir / f"{export_id}.{secrets.token_hex(8)}.json",
                            )
                            revoked = not os.path.lexists(public_commit_path)
                    except OSError:
                        pass
                if not revoked and not revocation_written:
                    try:
                        if os.path.samefile(public_commit_path, commit_path):
                            # Last fail-closed option: make our public commit fact
                            # invalid in place. A replaced inode is never modified.
                            with commit_path.open("wb") as stream:
                                stream.write(b'{"revoked":true}')
                                stream.flush()
                                os.fsync(stream.fileno())
                    except OSError:
                        pass
            if not committed:
                if (
                    isinstance(exc, InstantExportError)
                    and exc.code == "EXPORT_TIMEOUT"
                    and gate is not None
                    and public_commit_created
                    and not revocation_written
                ):
                    # If every durable revocation mechanism failed and the
                    # atomic commit is still valid, it is a real commit. Never
                    # report a contradictory timeout for a downloadable result.
                    try:
                        still = verify_snapshot_delivery(
                            export_id, business_date, runtime_root, fresh=True,
                            _publication_gate_held=True,
                        )
                    except Exception:  # noqa: BLE001 - unknown must not become success
                        still = {}
                    if (
                        still.get("available")
                        and str(still.get("workbook_sha256") or "").lower() == workbook_hash
                    ):
                        committed = True
                        return {
                            "export_id": export_id,
                            "business_date": business_date,
                            "reused": False,
                            "download_url": f"/dashboard/api/deliveries/snapshot/{export_id}?date={business_date}",
                            "record": _timed_record_view(
                                record, timings, registration_started, started_perf
                            ),
                        }
                try:
                    _quarantine_owned_attempt(paths.run_dir, attempt_id)
                except OSError:
                    pass
            raise
        finally:
            if gate is not None:
                gate.release()
    finally:
        lock.release()

__all__ = [
    "InstantExportError",
    "create_instant_snapshot_export",
]
