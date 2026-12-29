"""Fix06 frozen formal-writer header gold drift and positional masking."""

from __future__ import annotations

import copy
import json

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from app.services import early_audit_export as early
from app.services.early_closeout_contract import (
    EarlyCloseoutContractError,
    frozen_header_layout,
    load_writer_header_gold,
    validate_writer_header_gold,
)
from scripts import audit_saas_excel_file as writer
from tests.test_fix06_early_closeout import DAY, _build_day, _export


def test_runtime_appended_constant_single_change_fails_gold(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    monkeypatch.setattr(writer, "RESULT_APPENDED_COLUMNS", list(writer.RESULT_APPENDED_COLUMNS[:-1]))
    with pytest.raises(early.EarlyExportError) as caught:
        _export(root)
    assert caught.value.code == "EARLY_WRITER_HEADER_GOLD_MISMATCH"


def test_writer_actual_header_single_change_fails_gold(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    original = early.write_audit_workbook

    def mutate(path, headers, rows, enriched, response, **kwargs):
        original(path, headers, rows, enriched, response, **kwargs)
        workbook = load_workbook(path, data_only=False)
        workbook["record_results"].cell(1, 2).value = "漂移列"
        workbook.save(path)
        workbook.close()

    monkeypatch.setattr(early, "write_audit_workbook", mutate)
    with pytest.raises(early.EarlyExportError) as caught:
        _export(root)
    assert caught.value.code == "EARLY_WRITER_HEADER_GOLD_MISMATCH"


def test_constant_and_actual_header_both_change_still_fail_frozen_gold(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    monkeypatch.setattr(writer, "RESULT_APPENDED_COLUMNS", list(writer.RESULT_APPENDED_COLUMNS) + ["临时新列"])
    original = early.write_audit_workbook

    def mutate(path, headers, rows, enriched, response, **kwargs):
        original(path, headers, rows, enriched, response, **kwargs)
        workbook = load_workbook(path, data_only=False)
        workbook["record_results"].cell(1, workbook["record_results"].max_column).value = "临时新列"
        workbook.save(path)
        workbook.close()

    monkeypatch.setattr(early, "write_audit_workbook", mutate)
    with pytest.raises(early.EarlyExportError) as caught:
        _export(root)
    assert caught.value.code == "EARLY_WRITER_HEADER_GOLD_MISMATCH"


@pytest.mark.parametrize("mutation", ["missing", "extra", "reordered", "duplicate"])
def test_frozen_gold_structural_tamper_is_rejected(mutation):
    gold = load_writer_header_gold()
    altered = copy.deepcopy(gold)
    if mutation == "missing":
        altered["appended_display_headers"].pop()
        altered["sample_display_headers"] = (
            altered["sample_base_display_headers"] + altered["appended_display_headers"]
        )
    elif mutation == "extra":
        altered["appended_display_headers"].append("额外列")
        altered["sample_display_headers"] = (
            altered["sample_base_display_headers"] + altered["appended_display_headers"]
        )
    elif mutation == "reordered":
        altered["appended_display_headers"][0], altered["appended_display_headers"][1] = (
            altered["appended_display_headers"][1],
            altered["appended_display_headers"][0],
        )
        altered["sample_display_headers"] = (
            altered["sample_base_display_headers"] + altered["appended_display_headers"]
        )
    else:
        altered["appended_display_headers"][1] = altered["appended_display_headers"][0]
        altered["sample_display_headers"] = (
            altered["sample_base_display_headers"] + altered["appended_display_headers"]
        )
    with pytest.raises(EarlyCloseoutContractError):
        validate_writer_header_gold(altered, expected_sha256=None)


def test_tampered_gold_file_hash_fails_even_if_json_parses(tmp_path):
    gold = load_writer_header_gold()
    gold["appended_display_headers"][0] = "换位/改名"
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(gold, ensure_ascii=False, indent=2), encoding="utf-8")
    with pytest.raises(EarlyCloseoutContractError) as caught:
        load_writer_header_gold(path)
    assert caught.value.code in {"EARLY_HEADER_GOLD_HASH_MISMATCH", "EARLY_HEADER_GOLD_INVALID"}


def test_same_display_name_base_and_appended_are_masked_by_position_not_name():
    source_headers = list(writer.SAAS_PENDING_HEADERS) + ["是否价格指数管控"]
    layout = frozen_header_layout(source_headers)
    target = "是否价格指数管控"
    original_index = layout.display_headers.index(target) + 1
    appended_index = layout.display_headers.index(target, len(layout.base_headers)) + 1
    assert original_index != appended_index
    assert layout.display_headers[original_index - 1] == layout.display_headers[appended_index - 1]
    workbook = Workbook()
    summary = workbook.active
    summary.title = "summary"
    summary.append(["总记录数", "输出时间"])
    summary.append([1, ""])
    sheet = workbook.create_sheet("record_results")
    sheet.append(list(layout.display_headers))
    sheet.cell(2, original_index).value = "ORIGINAL_BASE"
    sheet.cell(2, appended_index).value = "APPENDED_TEMP"
    sheet.cell(2, original_index).fill = PatternFill("solid", fgColor="FFFFC7CE")
    sheet.cell(2, appended_index).fill = PatternFill("solid", fgColor="FFFFFF00")
    early.mask_incomplete_rows(
        workbook, ["C"], source_headers=source_headers
    )
    assert sheet.cell(2, original_index).value == "ORIGINAL_BASE"
    assert sheet.cell(2, original_index).fill.fill_type is None
    assert sheet.cell(2, appended_index).value is None
    assert sheet.cell(2, appended_index).fill.fill_type is None
    workbook.close()
