"""Embedded identity gate: new layouts never downgrade after copy/rename."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.styles import PatternFill

from app.services import cnnc_file_identity as identity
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


def _new_layout_workbook(kind: str) -> Workbook:
    workbook = Workbook()
    workbook.active.title = "说明"
    sheet_name = (
        identity.SNAPSHOT_SHEET
        if kind == identity.KIND_PROGRESS_SNAPSHOT
        else identity.FORMAL_V2_SHEET
    )
    sheet = workbook.create_sheet(sheet_name)
    sheet.append(HEADERS)
    sheet.append(
        ["101", None, None, None, "sku-clear", "clear title", None, None, None,
         None, None, None, None, None, "1", "1"]
    )
    return workbook


def _legacy_gold(tmp_path: Path) -> Path:
    path = tmp_path / "legacy_gold.xlsx"
    workbook = Workbook()
    workbook.active.title = "summary"
    sheet = workbook.create_sheet("record_results")
    sheet.append(HEADERS)
    rows = [
        ["101", None, None, None, "sku-clear", "clear title", None, None, None, None, None, None, None, None, "1", "1"],
        ["102", None, None, None, "sku-red", "red title", None, None, None, None, None, None, None, None, "1", "1"],
        ["103", None, None, None, "sku-yellow", "yellow title", None, None, None, None, None, None, None, None, "1", "1"],
    ]
    for row in rows:
        sheet.append(row)
    sheet["F3"].fill = PatternFill("solid", fgColor="FFFFC7CE")
    sheet["F4"].fill = PatternFill("solid", fgColor="FFFFFF00")
    workbook.save(path)
    return path


@pytest.mark.parametrize(
    "kind,sheet_name",
    [
        (identity.KIND_PROGRESS_SNAPSHOT, identity.SNAPSHOT_SHEET),
        (identity.KIND_FORMAL_FINAL_V2, identity.FORMAL_V2_SHEET),
    ],
)
def test_bind_new_layout_identity_and_reject_both_legacy_actions(
    tmp_path: Path, kind: str, sheet_name: str
):
    path = tmp_path / "another-name.xlsx"
    workbook = _new_layout_workbook(kind)
    bound = identity.bind_workbook_identity(
        workbook, kind, business_date="2026-12-21", export_id="exp-test"
    )
    assert bound.kind == kind
    assert bound.layout_sheet == sheet_name
    assert bound.approval_allowed is False
    workbook.save(path)

    # No sidecar exists.  Rename/copy must preserve the embedded marker.
    renamed = tmp_path / "正式收口_改名.xlsx"
    renamed.write_bytes(path.read_bytes())
    classified = identity.inspect_audit_workbook(renamed)
    assert classified.kind == kind
    assert classified.evidence == "embedded_marker"
    assert classified.approval_allowed is False
    for action in (approve.load_approve_candidates, reject.load_reject_candidates):
        with pytest.raises(ValueError, match="FORMAL_ACTION_NOT_REGISTERED"):
            action(renamed)


def test_snapshot_cannot_get_legacy_compatibility_sheet():
    workbook = _new_layout_workbook(identity.KIND_PROGRESS_SNAPSHOT)
    workbook.create_sheet(identity.LEGACY_SHEET).append(HEADERS)
    with pytest.raises(identity.WorkbookIdentityError) as raised:
        identity.bind_workbook_identity(workbook, identity.KIND_PROGRESS_SNAPSHOT)
    assert raised.value.code == "MIXED_IDENTITY_LAYOUT"

    # Even a malformed marker cannot turn a mixed layout into a trusted file.
    with pytest.raises(
        identity.WorkbookIdentityError,
        match="MIXED_IDENTITY_LAYOUT|IDENTITY_MARKER_MISSING",
    ):
        identity.inspect_audit_workbook(workbook)


def test_formal_v2_never_contains_legacy_record_results():
    workbook = _new_layout_workbook(identity.KIND_FORMAL_FINAL_V2)
    workbook.create_sheet(identity.LEGACY_SHEET).append(HEADERS)
    with pytest.raises(identity.WorkbookIdentityError) as raised:
        identity.bind_workbook_identity(workbook, identity.KIND_FORMAL_FINAL_V2)
    assert raised.value.code == "MIXED_IDENTITY_LAYOUT"


def test_missing_or_conflicting_marker_fails_closed(tmp_path: Path):
    path = tmp_path / "当前快照.xlsx"
    workbook = _new_layout_workbook(identity.KIND_PROGRESS_SNAPSHOT)
    workbook.save(path)
    with pytest.raises(identity.WorkbookIdentityError) as raised:
        identity.inspect_audit_workbook(path)
    assert raised.value.code == "IDENTITY_MARKER_MISSING"
    with pytest.raises(ValueError, match="FORMAL_ACTION_NOT_REGISTERED"):
        approve.load_approve_candidates(path)

    conflicting = _new_layout_workbook(identity.KIND_PROGRESS_SNAPSHOT)
    identity.bind_workbook_identity(conflicting, identity.KIND_PROGRESS_SNAPSHOT)
    conflicting[identity.IDENTITY_SHEET]["B2"] = identity.KIND_FORMAL_FINAL_V2
    conflicting_path = tmp_path / "conflict.xlsx"
    conflicting.save(conflicting_path)
    with pytest.raises(identity.WorkbookIdentityError) as raised:
        identity.inspect_audit_workbook(conflicting_path)
    assert raised.value.code in {
        "IDENTITY_SCHEMA_CONFLICT",
        "LAYOUT_MARKER_CONFLICT",
        "DISPLAY_VERSION_CONFLICT",
    }


def test_unknown_and_corrupt_files_fail_closed(tmp_path: Path):
    workbook = Workbook()
    workbook.active.append(["hello"])
    unknown = tmp_path / "unknown.xlsx"
    workbook.save(unknown)
    with pytest.raises(identity.WorkbookIdentityError) as raised:
        identity.inspect_audit_workbook(unknown)
    assert raised.value.code == "IDENTITY_UNKNOWN"

    corrupt = tmp_path / "corrupt.xlsx"
    corrupt.write_bytes(b"not-a-zip-workbook")
    with pytest.raises(identity.WorkbookIdentityError) as raised:
        identity.inspect_audit_workbook(corrupt)
    assert raised.value.code == "WORKBOOK_UNREADABLE"


def test_legacy_gold_candidates_counts_hashes_and_reauthorization_are_unchanged(
    tmp_path: Path,
):
    from tests.test_fix06_approval_gate import _register

    path = _legacy_gold(tmp_path)
    root = tmp_path / "registration_runtime"
    _register(root, day="2026-12-21", workbook_bytes=path.read_bytes())
    approved = approve.load_approve_candidates(path, runtime_root=root)
    rejected = reject.load_reject_candidates(path, runtime_root=root)
    assert [item.as_payload_item() for item in approved] == [
        {"vCommodityId": "101", "skuId": "sku-clear", "modelAuditResult": "1"}
    ]
    assert [item.as_payload_item() for item in rejected] == [
        {"vCommodityId": "102", "skuId": "sku-red", "modelAuditResult": "1"},
        {"vCommodityId": "103", "skuId": "sku-yellow", "modelAuditResult": "1"},
    ]
    approve_digest = approve.candidate_manifest_sha256(approved)
    reject_digest = reject.candidate_manifest_sha256(rejected)
    assert approve_digest == "36ba99fb4594eef9368a1b8ddc2729d6fd07699599d5ca0bc9333f94e3cd461d"
    assert reject_digest == "09b2ad18e771458c0b7b25e7dc49839ddd039780c3ad24ebb47950f852227efa"
    approve.validate_execution_confirmation(
        approved, expected_count=1, expected_sha256=approve_digest
    )
    reject.validate_execution_confirmation(
        rejected, expected_count=2, expected_sha256=reject_digest
    )
    with pytest.raises(ValueError, match="changed"):
        approve.validate_execution_confirmation(
            approved, expected_count=2, expected_sha256=approve_digest
        )
    with pytest.raises(ValueError, match="changed"):
        reject.validate_execution_confirmation(
            rejected, expected_count=2, expected_sha256="0" * 64
        )


def test_six_digit_legacy_fill_is_not_silently_promoted(tmp_path: Path):
    from tests.test_fix06_approval_gate import _register

    path = tmp_path / "six-digit.xlsx"
    workbook = Workbook()
    workbook.active.title = "summary"
    sheet = workbook.create_sheet("record_results")
    sheet.append(HEADERS)
    sheet.append(
        ["101", None, None, None, "sku-red", "red title", None, None, None,
         None, None, None, None, None, "1", "1"]
    )
    # openpyxl reads this back as 00FFC7CE, which is intentionally not the
    # historical approval/rejection boundary FFFFC7CE.
    sheet["F2"].fill = PatternFill("solid", fgColor="FFC7CE")
    workbook.save(path)
    from openpyxl import load_workbook

    reopened = load_workbook(path, data_only=True)
    assert reopened["record_results"]["F2"].fill.fgColor.rgb == "00FFC7CE"
    # The six-digit input keeps its existing meaning: it is not promoted to
    # the historical FFFFC7CE reject boundary, while the legacy approve rule
    # (not red/yellow) still classifies it exactly as before.
    root = tmp_path / "registration_runtime"
    _register(root, day="2026-12-21", workbook_bytes=path.read_bytes())
    assert approve.load_approve_candidates(path, runtime_root=root)[0].sku_id == "sku-red"
    with pytest.raises(ValueError, match="no reject candidates"):
        reject.load_reject_candidates(path, runtime_root=root)


@pytest.mark.parametrize("kind", [identity.KIND_PROGRESS_SNAPSHOT, identity.KIND_FORMAL_FINAL_V2])
def test_new_layout_stops_before_any_cURL_or_auth_constructor(tmp_path, monkeypatch, kind):
    path = tmp_path / "renamed_formal.xlsx"
    workbook = _new_layout_workbook(kind)
    identity.bind_workbook_identity(workbook, kind)
    workbook.save(path)
    calls = {"curl": 0, "auth": 0, "open": 0}

    def forbidden(*_args, **_kwargs):
        calls["curl"] += 1
        raise AssertionError("must not leave the workbook identity gate")

    class ForbiddenAuth:
        def __init__(self, *_args, **_kwargs):
            calls["auth"] += 1
            raise AssertionError("must not construct authentication")

    for module in (approve, reject):
        monkeypatch.setattr(module, "load_curl_command", forbidden)
        monkeypatch.setattr(module, "AuthManager", ForbiddenAuth)
        with pytest.raises(ValueError, match="FORMAL_ACTION_NOT_REGISTERED"):
            module.run_main(["--input-xlsx", str(path), "--curl-file", str(tmp_path / "x.curl")])
    assert calls == {"curl": 0, "auth": 0, "open": 0}
