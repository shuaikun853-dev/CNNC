"""P0 red tests: old approval loaders must reject new/mixed workbook identities.

These tests deliberately use only the public loader/run_main APIs and synthetic
workbooks under pytest's tmp_path.  No cURL, credential, network or production
runtime path is read.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import PatternFill

from scripts import approve_saas_audit_excel as approve
from scripts import reject_saas_audit_excel as reject


HEADERS = [
    "SaaS商品ID",
    "文档ID",
    "客户标题",
    "SaaS商品名称",
    "SKU编号",
    "互联网标题",
    "供应商",
    "店铺名称",
    "SaaS价格",
    "页面实际价格",
    "互联网链接",
    "评论数",
    "创建时间",
    "更新时间",
    "模型审核结果",
    "是否匹配",
]


def _legacy_workbook(
    path: Path,
    *,
    extra_v2: bool = False,
    extra_snapshot: bool = False,
    fake_snapshot_marker: bool = False,
) -> None:
    workbook = Workbook()
    workbook.active.title = "summary"
    sheet = workbook.create_sheet("record_results")
    sheet.append(HEADERS)
    sheet.append(
        ["101", None, None, None, "sku-clear", "clear title", None, None, None,
         None, None, None, None, None, "1", "1"]
    )
    sheet.append(
        ["102", None, None, None, "sku-red", "red title", None, None, None,
         None, None, None, None, None, "1", "1"]
    )
    sheet["F3"].fill = PatternFill("solid", fgColor="FFFFC7CE")
    if extra_v2:
        v2 = workbook.create_sheet("record_results_v2")
        v2.append(HEADERS)
        v2.append(
            ["201", None, None, None, "v2-sku", "v2 title", None, None, None,
             None, None, None, None, None, "1", "1"]
        )
    if extra_snapshot:
        snapshot = workbook.create_sheet("当前结果")
        snapshot.append(HEADERS)
        snapshot.append(
            ["301", None, None, None, "snapshot-sku", "snapshot title", None, None,
             None, None, None, None, None, None, "1", "1"]
        )
    if fake_snapshot_marker:
        marker = workbook.create_sheet("_cnnc_file_identity")
        marker.append(["key", "value"])
        marker.append(["identity_kind", "progress_snapshot"])
        marker.append(["schema_version", "cnnc.progress_snapshot.v1"])
        marker.append(["display_version", "progress_snapshot.v1"])
        marker.append(["approval_policy", "forbidden"])
        marker.sheet_state = "veryHidden"
    workbook.save(path)


@pytest.mark.parametrize(
    "loader",
    [
        lambda path: approve.load_approve_candidates(path),
        lambda path: reject.load_reject_candidates(path),
    ],
    ids=["approve", "reject"],
)
def test_legacy_loaders_reject_mixed_legacy_and_v2_layout(tmp_path, loader):
    path = tmp_path / "audit.xlsx"
    _legacy_workbook(path, extra_v2=True)

    with pytest.raises(ValueError):
        loader(path)


@pytest.mark.parametrize("with_marker", [False, True], ids=["marker-removed", "marker-conflict"])
def test_legacy_loaders_reject_snapshot_layout_even_after_rename(tmp_path, with_marker):
    path = tmp_path / "formal_final.xlsx"
    _legacy_workbook(path, extra_v2=False, extra_snapshot=True)
    # A snapshot with its marker deleted still must not become a legacy final.
    if with_marker:
        _legacy_workbook(path, fake_snapshot_marker=True)

    with pytest.raises(ValueError):
        approve.load_approve_candidates(path)
    with pytest.raises(ValueError):
        reject.load_reject_candidates(path)


def test_preview_of_new_layout_stops_before_curl_or_auth(tmp_path, monkeypatch):
    path = tmp_path / "snapshot.xlsx"
    _legacy_workbook(path, extra_v2=True)
    calls = {"curl": 0, "auth": 0}

    def forbidden_curl(*_args, **_kwargs):
        calls["curl"] += 1
        raise AssertionError("cURL must not be read before workbook identity is accepted")

    class ForbiddenAuth:
        def __init__(self, *_args, **_kwargs):
            calls["auth"] += 1
            raise AssertionError("auth must not be constructed for a rejected workbook")

    monkeypatch.setattr(approve, "load_curl_command", forbidden_curl)
    monkeypatch.setattr(approve, "AuthManager", ForbiddenAuth)
    with pytest.raises(ValueError):
        approve.run_main(["--input-xlsx", str(path), "--curl-file", str(tmp_path / "missing.curl")])
    assert calls == {"curl": 0, "auth": 0}

    monkeypatch.setattr(reject, "load_curl_command", forbidden_curl)
    monkeypatch.setattr(reject, "AuthManager", ForbiddenAuth)
    with pytest.raises(ValueError):
        reject.run_main(["--input-xlsx", str(path), "--curl-file", str(tmp_path / "missing.curl")])
    assert calls == {"curl": 0, "auth": 0}
