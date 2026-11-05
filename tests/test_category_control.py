# -*- coding: utf-8 -*-
"""价格指数管控（公告附件1 品类表）判定与出表标红的回归测试。

覆盖：
- 配置读取：缺文件即未启用；非法 overrides / mark_scope / 颜色必须报错。
- 判定口径：6 位小类映射、主表 / Sheet2 回退、未知品类、空编码。
- 双向覆盖：空白改“是”、原“是”改“否”。
- 出表：两列写入、否行标红、mark_scope=cell 只标该两列、无类目行不标红。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

from app.services import category_control
from app.services.category_control import (
    CategoryControlError,
    CategoryControlIndex,
    build_index,
    load_category_control,
    load_config,
    reset_cache,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_catalog(path: Path, *, include_sheet2: bool = True) -> Path:
    """造一张最小公告品类表：主表 2 个品类（一个“是”一个空白），Sheet2 多一个只有它有的品类。"""
    workbook = Workbook()
    main = workbook.active
    main.title = "通用物资价格指数管控品类表"
    main.append(["序号", "分类", "大类代码", "大类名称", "中类代码", "中类名称", "小类代码", "小类名称", "已有标品数", "是否价格指数管控", ""])
    main.append([1, "MRO", "24", "电子工业产品及元器件", "2417", "音频产品", "241799", "其他音频产品", 68, "是", ""])
    main.append([2, "MRO", "15", "泵及泵配件", "1505", "往复泵", "150599", "往复泵配件", 27, None, ""])
    if include_sheet2:
        sheet2 = workbook.create_sheet("Sheet2")
        sheet2.append(["序号", "分类", "大类代码", "大类名称", "中类代码", "中类名称", "小类代码", "小类名称", "是否价格指数管控"])
        sheet2.append([1, "MRO", "07", "油漆涂料", "0701", "涂料", "070102", "防水涂料", None])
    workbook.save(str(path))
    workbook.close()
    return path


def _write_config(path: Path, catalog: Path | None, **overrides) -> Path:
    payload = {
        "enabled": True,
        "catalog_xlsx": str(catalog) if catalog else "",
        "include_sheet2": True,
        "mark_scope": "row",
        "fail_fill_color": "FF9999",
        "overrides": {},
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _clear_cache():
    reset_cache()
    yield
    reset_cache()


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def test_missing_config_keeps_feature_off(tmp_path):
    config = load_config(tmp_path / "nope.json")
    assert config.enabled is False
    assert config.catalog_xlsx is None
    control = load_category_control(tmp_path / "nope.json")
    assert control.active is False
    assert control.warning == ""


def test_invalid_override_rejected(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    bad = _write_config(tmp_path / "cfg.json", catalog, overrides={"241799": "也许"})
    with pytest.raises(CategoryControlError):
        load_config(bad)


def test_invalid_mark_scope_rejected(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    bad = _write_config(tmp_path / "cfg.json", catalog, mark_scope="everywhere")
    with pytest.raises(CategoryControlError):
        load_config(bad)


def test_invalid_color_rejected(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    bad = _write_config(tmp_path / "cfg.json", catalog, fail_fill_color="红色")
    with pytest.raises(CategoryControlError):
        load_config(bad)


def test_load_category_control_degrades_when_catalog_missing(tmp_path):
    config_path = _write_config(tmp_path / "cfg.json", tmp_path / "缺失的品类表.xlsx")
    control = load_category_control(config_path)
    assert control.active is False
    assert "不存在" in control.warning


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def test_resolve_follows_catalog_flag(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    index = CategoryControlIndex.load(catalog, include_sheet2=True, overrides={})
    yes = index.resolve("24179901")
    assert (yes.controlled, yes.note, yes.small_code) == ("是", "价格指数管控", "241799")
    assert (yes.big_name, yes.mid_name, yes.small_name) == ("电子工业产品及元器件", "音频产品", "其他音频产品")
    no = index.resolve("15059901")
    assert (no.controlled, no.note) == ("否", "非价格指数管控")


def test_resolve_falls_back_to_sheet2(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    index = CategoryControlIndex.load(catalog, include_sheet2=True, overrides={})
    decision = index.resolve("07010201")
    assert (decision.controlled, decision.small_name, decision.source) == ("否", "防水涂料", "Sheet2")


def test_resolve_unknown_and_empty(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    index = CategoryControlIndex.load(catalog, include_sheet2=True, overrides={})
    unknown = index.resolve("99999901")
    assert (unknown.controlled, unknown.note) == ("否", "品类不在管控表")
    empty = index.resolve("")
    assert (empty.controlled, empty.note) == ("否", "品类编码缺失")


def test_override_promotes_blank_to_yes_and_demotes_yes_to_no(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    index = CategoryControlIndex.load(
        catalog, include_sheet2=True, overrides={"150599": "是", "241799": "否"}
    )
    promoted = index.resolve("15059901")
    assert (promoted.controlled, promoted.note, promoted.source) == ("是", "人工改为是", "人工配置")
    demoted = index.resolve("24179901")
    assert (demoted.controlled, demoted.note, demoted.source) == ("否", "人工改为否", "人工配置")


def test_override_by_four_level_code(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    index = CategoryControlIndex.load(catalog, include_sheet2=True, overrides={"15059901": "是"})
    assert index.resolve("15059901").controlled == "是"
    # 同小类的其他四级不受 8 位覆盖影响
    assert index.resolve("15059902").controlled == "否"


def test_build_index_caches_same_catalog(tmp_path):
    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    config_path = _write_config(tmp_path / "cfg.json", catalog)
    config = load_config(config_path)
    first = build_index(config)
    second = build_index(config)
    assert first is second


# ---------------------------------------------------------------------------
# 出表
# ---------------------------------------------------------------------------


def _audit_response():
    return SimpleNamespace(summary={"total_records": 3}, record_results=[])


def _enriched():
    return [
        {
            "customerPrice": None,
            "customerPriceStatus": "NOT_PROVIDED",
            "customerPriceSource": "",
            "customerPriceWarning": "",
            "customerPriceEvidence": "",
        }
        for _ in range(3)
    ]


def _rows():
    return [
        {"documentId": "D1", "queryStr": "可推送", "extLink": "", "price": "10.00", "fourCategoryId": "24179901"},
        {"documentId": "D2", "queryStr": "不可推送", "extLink": "", "price": "20.00", "fourCategoryId": "15059901"},
        {"documentId": "D3", "queryStr": "没有类目", "extLink": "", "price": "30.00", "fourCategoryId": ""},
    ]


HEADERS = ["documentId", "queryStr", "extLink", "price", "fourCategoryId"]


def _write(tmp_path, *, control, mark_scope="row", color="FF9999"):
    from scripts.audit_saas_excel_file import write_audit_workbook

    catalog = _build_catalog(tmp_path / "catalog.xlsx")
    config_path = _write_config(
        tmp_path / "cfg.json", catalog, mark_scope=mark_scope, fail_fill_color=color
    )
    control = load_category_control(config_path)
    output = tmp_path / "out.xlsx"
    write_audit_workbook(output, list(HEADERS), _rows(), _enriched(), _audit_response(), control=control)
    return load_workbook(str(output))


def _row_by_doc(ws, doc: str) -> int:
    headers = {str(c.value): c.column for c in ws[1]}
    doc_col = headers["文档ID"]
    for row in range(2, ws.max_row + 1):
        if ws.cell(row=row, column=doc_col).value == doc:
            return row
    raise AssertionError(f"未找到 {doc}")


def _fill(cell) -> str:
    fill = cell.fill
    if fill is None or fill.fill_type is None:
        return ""
    color = fill.start_color
    return str(getattr(color, "rgb", "") or "")[-6:]


def test_writer_adds_control_columns_and_marks_no_rows_red(tmp_path):
    workbook = _write(tmp_path, control=None)
    sheet = workbook["record_results"]
    headers = [str(c.value) for c in sheet[1]]
    assert "是否价格指数管控" in headers
    assert "管控说明" in headers

    included = headers.index("是否价格指数管控") + 1
    note = headers.index("管控说明") + 1

    yes_row = _row_by_doc(sheet, "D1")
    assert sheet.cell(row=yes_row, column=included).value == "是"
    assert _fill(sheet.cell(row=yes_row, column=included)) == ""
    assert _fill(sheet.cell(row=yes_row, column=1)) == ""

    no_row = _row_by_doc(sheet, "D2")
    assert sheet.cell(row=no_row, column=included).value == "否"
    assert sheet.cell(row=no_row, column=note).value == "非价格指数管控"
    assert _fill(sheet.cell(row=no_row, column=included)) == "FF9999"
    # 整行标红
    assert _fill(sheet.cell(row=no_row, column=1)) == "FF9999"

    # 没有四级类目ID的行：结论是“否”，但不标红
    blank_row = _row_by_doc(sheet, "D3")
    assert sheet.cell(row=blank_row, column=included).value == "否"
    assert sheet.cell(row=blank_row, column=note).value == "品类编码缺失"
    assert _fill(sheet.cell(row=blank_row, column=1)) == ""

    summary = workbook["summary"]
    values = {str(summary.cell(row=1, column=c).value): summary.cell(row=2, column=c).value
              for c in range(1, summary.max_column + 1)}
    assert values["价格指数管控可推送数量"] == 1
    assert values["价格指数管控直接推送失败数量"] == 2
    workbook.close()


def test_writer_mark_scope_cell_only_colors_control_columns(tmp_path):
    workbook = _write(tmp_path, control=None, mark_scope="cell")
    sheet = workbook["record_results"]
    headers = [str(c.value) for c in sheet[1]]
    included = headers.index("是否价格指数管控") + 1
    no_row = _row_by_doc(sheet, "D2")
    assert _fill(sheet.cell(row=no_row, column=included)) == "FF9999"
    assert _fill(sheet.cell(row=no_row, column=1)) == ""
    workbook.close()


def test_writer_uses_configured_color(tmp_path):
    workbook = _write(tmp_path, control=None, color="FF0000")
    sheet = workbook["record_results"]
    no_row = _row_by_doc(sheet, "D2")
    assert _fill(sheet.cell(row=no_row, column=1)) == "FF0000"
    workbook.close()


def test_writer_without_control_leaves_columns_empty(tmp_path):
    from scripts.audit_saas_excel_file import write_audit_workbook

    output = tmp_path / "legacy.xlsx"
    control = category_control.CategoryControl(None, None, warning="")
    write_audit_workbook(output, list(HEADERS), _rows(), _enriched(), _audit_response(), control=control)
    workbook = load_workbook(str(output))
    sheet = workbook["record_results"]
    headers = [str(c.value) for c in sheet[1]]
    included = headers.index("是否价格指数管控") + 1
    assert sheet.cell(row=2, column=included).value in (None, "")
    summary = workbook["summary"]
    labels = {str(summary.cell(row=1, column=c).value) for c in range(1, summary.max_column + 1)}
    assert "价格指数管控" in labels
    workbook.close()
