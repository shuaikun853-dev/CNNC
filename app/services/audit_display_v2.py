"""Display-only formal_final_v2 writer + final NOT_SAME F-cell fill rule (C2).

Production default stays the legacy writer.  This module only produces the
separately identified ``record_results_v2`` layout in isolated tests/runs.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from openpyxl import load_workbook
from openpyxl.styles import PatternFill

from app.services.cnnc_file_identity import (
    FORMAL_V2_SHEET,
    KIND_FORMAL_FINAL_V2,
    bind_workbook_identity,
)
from scripts.audit_saas_excel_file import (
    _display_header,
    _display_value,
    write_audit_workbook,
)


F_TITLE_HEADER = "互联网标题"
NOT_SAME_FILL_ARGB = "FFFFEB9C"
TITLE_RESULT_HEADER = _display_header("title_match_result")


class FormalV2HeaderDrift(ValueError):
    code = "FORMAL_V2_TITLE_HEADER_DRIFT"


def should_paint_title_not_same(*, completed: bool, title_match_result: Any) -> bool:
    return bool(completed) and str(title_match_result or "").strip() == "NOT_SAME"


def paint_title_cell(cell: Any) -> None:
    cell.fill = PatternFill(
        fill_type="solid",
        start_color=NOT_SAME_FILL_ARGB,
        end_color=NOT_SAME_FILL_ARGB,
        fgColor=NOT_SAME_FILL_ARGB,
    )


def validate_f_title_header(sheet: Any) -> int:
    headers = [str(sheet.cell(1, c).value or "").strip() for c in range(1, int(sheet.max_column) + 1)]
    matches = [i + 1 for i, h in enumerate(headers) if h == F_TITLE_HEADER]
    if len(matches) != 1 or matches[0] != 6:
        raise FormalV2HeaderDrift(
            "F column header must be the single 互联网标题 column (observed positions: %r)" % matches
        )
    return 6


def _result_column(sheet: Any) -> int:
    columns = [c for c in range(1, int(sheet.max_column) + 1) if str(sheet.cell(1, c).value or "").strip() == TITLE_RESULT_HEADER]
    if len(columns) != 1:
        raise FormalV2HeaderDrift("title_match_result header is missing or duplicated")
    return columns[0]


def write_formal_final_v2(
    output_path: Path | str,
    headers: list[str],
    rows: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    audit_response: Any,
    *,
    control: Any | None = None,
    not_same_highlight: Any | None = None,
    business_date: str = "",
) -> None:
    """Generate a fresh formal_final_v2 workbook; never overwrite a legacy final.

    Legacy risk colours and old optional conclusion-column highlighting are
    produced first by the unchanged legacy writer.  We then rename the main
    sheet, paint *only* F for final NOT_SAME rows and embed identity.  No legacy
    ``record_results`` compatibility sheet is left behind.
    """

    output_path = Path(output_path)
    if output_path.suffix.lower() != ".xlsx":
        raise ValueError("formal_final_v2 must be an .xlsx workbook (no macros)")
    if output_path.exists():
        raise FileExistsError(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging = output_path.with_name(f".{output_path.stem}.{uuid4().hex}.v2stage.xlsx")
    try:
        write_audit_workbook(
            staging,
            headers,
            rows,
            enriched,
            audit_response,
            control=control,
            not_same_highlight=not_same_highlight,
        )
        workbook = load_workbook(staging, data_only=False, read_only=False)
        try:
            if "record_results" not in workbook.sheetnames:
                raise FormalV2HeaderDrift("legacy writer did not produce record_results for conversion")
            sheet = workbook["record_results"]
            validate_f_title_header(sheet)
            result_col = _result_column(sheet)
            # Titles/values are literal text.  openpyxl would otherwise treat a
            # source title beginning with "=" as a formula and lose it on a
            # data_only re-open.  Convert any such cell to an explicit string.
            for row_cells in sheet.iter_rows():
                for cell in row_cells:
                    if getattr(cell, "data_type", "") == "f":
                        cell.value = str(cell.value)
                        cell.data_type = "s"
            records = list(audit_response.record_results)
            if len(records) != len(rows) or len(records) != sheet.max_row - 1:
                raise FormalV2HeaderDrift("audit result count differs from written rows")
            for row_index, record in enumerate(records, 2):
                verdict = getattr(record, "title_match_result", None)
                if (sheet.cell(row_index, result_col).value or "") != (_display_value(verdict) or ""):
                    raise FormalV2HeaderDrift("written title verdict does not match source")
                if should_paint_title_not_same(completed=True, title_match_result=verdict):
                    paint_title_cell(sheet.cell(row_index, 6))
            sheet.title = FORMAL_V2_SHEET
            if "record_results" in workbook.sheetnames:
                raise FormalV2HeaderDrift("record_results compatibility sheet survived rename")
            bind_workbook_identity(
                workbook,
                KIND_FORMAL_FINAL_V2,
                business_date=business_date,
                producer_version="formal-audit-writer-v2",
            )
            workbook.save(str(staging))
        finally:
            workbook.close()
        os.link(staging, output_path)  # atomic create, never replace an existing final
    finally:
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass


def validate_formal_final_v2_fill(path: Path | str, *, records=None) -> None:
    workbook = load_workbook(path, data_only=True, read_only=False)
    try:
        if FORMAL_V2_SHEET not in workbook.sheetnames or "record_results" in workbook.sheetnames:
            raise FormalV2HeaderDrift("formal_final_v2 layout is not isolated")
        sheet = workbook[FORMAL_V2_SHEET]
        validate_f_title_header(sheet)
        result_col = _result_column(sheet)
        for row_index in range(2, int(sheet.max_row) + 1):
            displayed = sheet.cell(row_index, result_col).value
            if records is not None:
                verdict = records[row_index - 2].title_match_result
                if (_display_value(verdict) or "") != (displayed or ""):
                    raise FormalV2HeaderDrift("title verdict changed after rendering")
                should = should_paint_title_not_same(completed=True, title_match_result=verdict)
            else:
                should = displayed == _display_value("NOT_SAME")
            actual = sheet.cell(row_index, 6).fill
            rgb = str(actual.fgColor.rgb or "")
            solid = str(actual.fill_type or "") == "solid"
            if should and not (solid and rgb == NOT_SAME_FILL_ARGB):
                raise FormalV2HeaderDrift(
                    f"row {row_index} final NOT_SAME must have solid {NOT_SAME_FILL_ARGB} on F"
                )
            if not should and solid and rgb == NOT_SAME_FILL_ARGB:
                raise FormalV2HeaderDrift(
                    f"row {row_index} is not a final NOT_SAME but has the v2 F highlight"
                )
        if len(getattr(sheet, "conditional_formatting", [])) != 0:
            raise FormalV2HeaderDrift("conditional formatting is forbidden for v2 fill")
    finally:
        workbook.close()


__all__ = [
    "F_TITLE_HEADER",
    "FormalV2HeaderDrift",
    "NOT_SAME_FILL_ARGB",
    "paint_title_cell",
    "should_paint_title_not_same",
    "validate_f_title_header",
    "validate_formal_final_v2_fill",
    "write_formal_final_v2",
]
