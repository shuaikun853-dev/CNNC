"""C2 display-only formal_final_v2: final NOT_SAME F fill, cache separation, recovery."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from openpyxl import load_workbook
from openpyxl.styles import PatternFill

from app.schemas.workflow import SaasSameProductApprovalAuditResponse, SaasSameProductApprovalAuditResult, WorkflowAction
from app.services.audit_display_v2 import (
    FormalV2HeaderDrift,
    NOT_SAME_FILL_ARGB,
    should_paint_title_not_same,
    validate_formal_final_v2_fill,
    write_formal_final_v2,
)
from app.services.cnnc_file_identity import inspect_audit_workbook
from app.services.incremental_audit_materializer import (
    ArtifactConflictError,
    FormalV2WorkbookMaterializer,
    FrozenAuditArtifact,
    LegacyWorkbookMaterializer,
    MaterializationValidationError,
    materializer_for_display_version,
)
from scripts.audit_saas_excel_file import (
    SAAS_PENDING_HEADERS,
    _display_header,
    write_audit_workbook,
)


def _result(idx, match, formula_titles=True):
    return SaasSameProductApprovalAuditResult(
        vCommodityId="v" + str(idx),
        skuId="sku" + str(idx),
        queryStr="客户标题",
        skuName=("" if idx == 4 else (("=" if formula_titles else "") + "互联网标题" + str(idx))),
        title_match_result=match,
        title_match_confidence=0.9,
        primary_action=WorkflowAction.MANUAL_CHECK,
        evidence=["title_model.reason=原提示" + str(idx)],
    )


def _row(idx, *, title=None):
    return {
        "vCommodityId": "v" + str(idx),
        "documentId": "d" + str(idx),
        "queryStr": "客户标题",
        "sassVCommodityName": "SaaS名称" + str(idx),
        "skuId": "sku" + str(idx),
        "skuName": ("=互联网标题" + str(idx)) if title is None else title,
        "vendorName": "合成供应商",
        "shopName": "合成店铺",
        "price": "200" if idx == 3 else "20",
        "pageActualPrice": "",
        "extLink": "https://example.test/" + str(idx),
        "commentNum": 1,
        "createTime": "2026-12-20 10:00:00",
        "updateTime": "2026-12-21 10:00:00",
        "modelAuditResult": "1",
        "isMatch": "1",
    }


def _fixture(matches, formula_titles=True):
    matches = list(matches)
    rows = [
        _row(i + 1, title=("" if i + 1 == 4 else (("=" if formula_titles else "") + "互联网标题" + str(i + 1))))
        for i in range(len(matches))
    ]
    enriched = [{"customerPrice": "100" if i == 2 else "50", "customerPriceStatus": "FOUND"} for i in range(len(matches))]
    response = SaasSameProductApprovalAuditResponse(
        total_records=len(matches), summary={},
        record_results=[_result(i + 1, m, formula_titles=formula_titles) for i, m in enumerate(matches)]
    )
    return rows, enriched, response


def _artifact(matches=("NOT_SAME", "SAME", "NOT_SAME", "NOT_SAME", "MODEL_UNAVAILABLE", ""), *, formula_titles=True):
    rows, enriched, response = _fixture(matches, formula_titles=formula_titles)
    return FrozenAuditArtifact(
        business_date="2026-12-21", tenant_id="188605", commodity_pool_id="222",
        output_identity="daily-final-20261221", frozen_snapshot_id="snap-c2",
        frozen_snapshot_hash="frozen-hash-c2", frozen_snapshot_evidence={"count": len(rows)},
        headers=SAAS_PENDING_HEADERS, frozen_rows=rows, enriched_rows=enriched,
        audit_response=response,
    )


def _fills(path, sheet_name="record_results_v2"):
    wb = load_workbook(path, data_only=False)
    try:
        ws = wb[sheet_name]
        headers = [str(c.value or "") for c in ws[1]]
        result_col = headers.index(_display_header("title_match_result")) + 1
        return [
            {
                "title": ws.cell(r, 6).value,
                "fill": ws.cell(r, 6).fill,
                "rgb": str(ws.cell(r, 6).fill.fgColor.rgb or ""),
                "title_result": ws.cell(r, result_col).value,
                "row": r,
            }
            for r in range(2, ws.max_row + 1)
        ], ws
    except Exception:
        wb.close()
        raise


def test_only_final_not_same_paints_exact_f_solid_and_preserves_other_cells(tmp_path):
    artifact = _artifact()
    legacy_path = tmp_path / "legacy_reference" / "final.xlsx"
    legacy_path.parent.mkdir(parents=True)
    write_audit_workbook(
        legacy_path,
        list(artifact.headers),
        [dict(row) for row in artifact.frozen_rows],
        [dict(row) for row in artifact.enriched_rows],
        artifact.audit_response,
    )
    out = tmp_path / "final_v2.xlsx"
    result = FormalV2WorkbookMaterializer().materialize(artifact, out)
    assert result.row_count == 6
    wb = load_workbook(out, data_only=False)
    legacy_wb = load_workbook(legacy_path, data_only=False)
    try:
        assert "record_results" not in wb.sheetnames
        assert "record_results_v2" in wb.sheetnames
        ws = wb["record_results_v2"]
        legacy_ws = legacy_wb["record_results"]
        headers = [str(c.value or "") for c in ws[1]]
        assert headers[5] == "互联网标题"
        result_col = headers.index("标题匹配结果") + 1
        reason_col = headers.index(_display_header("title_match_reason")) + 1
        link_col = headers.index("互联网链接") + 1
        raw_not_same_rows = [
            r for r in range(2, ws.max_row + 1)
            if artifact.audit_response.record_results[r - 2].title_match_result == "NOT_SAME"
        ]
        displayed_not_same_rows = [
            r for r in range(2, ws.max_row + 1)
            if ws.cell(r, result_col).value == "非同款"
        ]
        assert raw_not_same_rows == displayed_not_same_rows
        assert len(raw_not_same_rows) > 0
        painted_rows = [
            r for r in range(2, ws.max_row + 1)
            if ws.cell(r, 6).fill.fill_type == "solid"
            and str(ws.cell(r, 6).fill.fgColor.rgb or "") == NOT_SAME_FILL_ARGB
        ]
        assert painted_rows == raw_not_same_rows
        for r in range(2, ws.max_row + 1):
            final = str(ws.cell(r, result_col).value or "")
            fill = ws.cell(r, 6).fill
            rgb = str(fill.fgColor.rgb or "")
            if artifact.audit_response.record_results[r - 2].title_match_result == "NOT_SAME":
                assert final == "非同款"
                assert fill.fill_type == "solid"
                assert rgb == NOT_SAME_FILL_ARGB
            else:
                assert not (fill.fill_type == "solid" and rgb == NOT_SAME_FILL_ARGB)
            # Formula-like titles remain literal strings and the original prompt/value columns survive.
            if ws.cell(r, 6).value not in (None, ""):
                assert ws.cell(r, 6).data_type == "s"
            assert ws.cell(r, link_col).value == artifact.frozen_rows[r - 2]["extLink"]
            assert ws.cell(r, link_col).hyperlink is None
            assert str(ws.cell(r, reason_col).value or "").startswith("原提示")
            # Every cell outside the intentional F highlight is byte-for-byte
            # equivalent in stored value/type/fill/link to the unchanged legacy
            # writer, including risk colours on the over-30% row.
            for column in range(1, ws.max_column + 1):
                if column == 6:
                    continue
                current = ws.cell(r, column)
                baseline = legacy_ws.cell(r, column)
                assert current.value == baseline.value
                if current.value is not None or baseline.value is not None:
                    assert current.data_type == baseline.data_type
                assert current.fill.fill_type == baseline.fill.fill_type
                assert str(current.fill.fgColor.rgb or "") == str(baseline.fill.fgColor.rgb or "")
                assert getattr(current.hyperlink, "target", None) == getattr(
                    baseline.hyperlink, "target", None
                )
        assert not [
            cell.coordinate
            for row in ws.iter_rows()
            for cell in row
            if cell.data_type == "f"
        ]
        # Over-30% row remains a risk-colored row outside F; F is the intentional highlight.
        assert ws.cell(4, 1).fill.fill_type == "solid"
        assert str(ws.cell(4, 1).fill.fgColor.rgb or "") != NOT_SAME_FILL_ARGB
        assert ws.freeze_panes == "A2" and ws.auto_filter.ref
        assert len(list(ws.conditional_formatting)) == 0
    finally:
        legacy_wb.close()
        wb.close()
    identity = inspect_audit_workbook(out)
    assert identity.kind == "formal_final_v2" and identity.approval_allowed is False
    validate_formal_final_v2_fill(out)
    # Old approval loaders reject both directions before any auth path.
    from scripts import approve_saas_audit_excel, reject_saas_audit_excel
    with pytest.raises(ValueError, match="NEW_FORMAT_APPROVAL_FORBIDDEN"):
        approve_saas_audit_excel.load_approve_candidates(out)
    with pytest.raises(ValueError, match="NEW_FORMAT_APPROVAL_FORBIDDEN"):
        reject_saas_audit_excel.load_reject_candidates(out)


def test_header_drift_raises_and_never_guesses_column(tmp_path):
    rows, enriched, response = _fixture(["NOT_SAME"])
    headers = list(SAAS_PENDING_HEADERS)
    headers[5] = "标题改名"
    out = tmp_path / "bad_header.xlsx"
    with pytest.raises(FormalV2HeaderDrift):
        write_formal_final_v2(out, headers, rows, enriched, response)
    assert not out.exists()


def test_old_legacy_output_and_new_v2_never_share_cache_or_overwrite(tmp_path):
    artifact = _artifact(formula_titles=False)
    legacy_path = tmp_path / "final.xlsx"
    legacy = LegacyWorkbookMaterializer().materialize(artifact, legacy_path)
    legacy_bytes = legacy_path.read_bytes()
    legacy_manifest = json.loads(legacy.manifest_path.read_text(encoding="utf-8"))
    assert "display_version" not in legacy_manifest
    with pytest.raises(ArtifactConflictError):
        FormalV2WorkbookMaterializer().materialize(artifact, legacy_path)
    assert legacy_path.read_bytes() == legacy_bytes  # old formal never rewritten
    v2 = materializer_for_display_version("formal_final_v2").materialize(
        artifact, tmp_path / "final_v2.xlsx"
    )
    assert v2.input_manifest_sha256 != legacy.input_manifest_sha256
    assert v2.workbook_sha256 != legacy.workbook_sha256
    manifest = json.loads(v2.manifest_path.read_text(encoding="utf-8"))
    assert manifest["display_version"] == "formal_final_v2"
    assert manifest["writer_contract_version"] == "formal-workbook-v2"
    assert manifest["workbook_sha256"] == v2.workbook_sha256
    assert hashlib.sha256(v2.output_path.read_bytes()).hexdigest() == v2.workbook_sha256
    # Legacy path also refuses v2 bytes if someone tries to reuse same cache slot.
    with pytest.raises(ArtifactConflictError):
        LegacyWorkbookMaterializer().materialize(artifact, v2.output_path)


def test_v2_cache_reuse_recovery_validation_and_tamper_rejection(tmp_path):
    artifact = _artifact()
    output = tmp_path / "final_v2.xlsx"
    materializer = FormalV2WorkbookMaterializer()
    first = materializer.materialize(artifact, output)
    original = output.read_bytes()
    second = materializer.materialize(artifact, output)
    assert second.reused is True and second.workbook_sha256 == first.workbook_sha256
    assert output.read_bytes() == original
    # Missing sidecar recovery must validate v2 identity/display and recreate v2 manifest.
    first.manifest_path.unlink()
    recovered = materializer.materialize(artifact, output)
    assert recovered.reused is True and recovered.recovered_sidecar is True
    assert recovered.manifest_sha256 == first.manifest_sha256
    assert json.loads(recovered.manifest_path.read_text(encoding="utf-8"))["display_version"] == "formal_final_v2"
    # A legacy sidecar (no display_version) cannot be accepted as v2 cache.
    manifest = json.loads(recovered.manifest_path.read_text(encoding="utf-8"))
    legacy_like = {k: v for k, v in manifest.items() if k != "display_version"}
    recovered.manifest_path.write_text(json.dumps(legacy_like, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ArtifactConflictError):
        materializer.materialize(artifact, output)
    assert output.read_bytes() == original
    # Removing the F fill after publish is detected on reuse/validation and never silently re-signed.
    from openpyxl import load_workbook
    wb = load_workbook(output)
    try:
        wb["record_results_v2"].cell(2, 6).fill = PatternFill(fill_type=None)
        wb.save(output)
    finally:
        wb.close()
    tampered = output.read_bytes()
    with pytest.raises((ArtifactConflictError, MaterializationValidationError)):
        materializer.materialize(artifact, output)
    assert output.read_bytes() == tampered


def test_snapshot_rules_only_completed_and_final_and_same_result_object_does_not_affect_fill():
    assert should_paint_title_not_same(completed=True, title_match_result="NOT_SAME") is True
    assert should_paint_title_not_same(completed=False, title_match_result="NOT_SAME") is False
    for value in ("SAME", "MODEL_UNAVAILABLE", "", None, "not_same ", "NOT_SAME "):
        assert should_paint_title_not_same(completed=True, title_match_result=value) == (value == "NOT_SAME ")
    # "NOT_SAME " is stripped by the rule (same as text normalization); SAME/technical failures are never painted.
    assert should_paint_title_not_same(completed=True, title_match_result="SAME") is False
    assert should_paint_title_not_same(completed=True, title_match_result="MODEL_UNAVAILABLE") is False


def test_review_writer_renamed_reject_blocked_before_auth_and_approve_matches_reference(
    tmp_path, monkeypatch
):
    from scripts import approve_saas_audit_excel, reject_saas_audit_excel
    from app.workflows.incremental_price_audit_finalize import _write_review_workbook

    original = tmp_path / "original_review.xlsx"
    _write_review_workbook(original, _artifact(formula_titles=False))
    book = load_workbook(original)
    book["record_results"]["F2"].fill = PatternFill("solid", fgColor="FFFFFF00")
    assert str(book["record_results"]["F2"].fill.fgColor.rgb) == "FFFFFF00"
    book.save(original)
    book.close()
    renamed = tmp_path / "only-the-name-changed.xlsx"
    original.replace(renamed)
    assert not original.exists() and renamed.exists()

    identity = inspect_audit_workbook(renamed)
    assert identity.kind == "legacy_review"
    assert identity.evidence == "review_marker"
    assert identity.approval_allowed is True

    # Reference production baseline selected exactly these five legacy-approve
    # candidates (F2 yellow is excluded).  Its manifest digest is pinned so a
    # 改名 cannot add/remove a candidate or change the locked action set.
    approved = approve_saas_audit_excel.load_approve_candidates(renamed)
    assert [(item.v_commodity_id, item.sku_id) for item in approved] == [
        ("v2", "sku2"),
        ("v3", "sku3"),
        ("v4", "sku4"),
        ("v5", "sku5"),
        ("v6", "sku6"),
    ]
    assert len(approved) == 5
    assert approve_saas_audit_excel.candidate_manifest_sha256(approved) == (
        "3e9062630f7b03f5e648fee597282e5e631d137524c89e95062bd8a02edea7bf"
    )

    with pytest.raises(ValueError, match="REVIEW_NOT_FINAL"):
        reject_saas_audit_excel.load_reject_candidates(renamed)

    calls = {"curl": 0, "auth": 0}

    def forbidden(*_args, **_kwargs):
        calls["curl"] += 1
        raise AssertionError("review reject must stop before reading cURL")

    class ForbiddenAuth:
        def __init__(self, *_args, **_kwargs):
            calls["auth"] += 1
            raise AssertionError("review reject must stop before authentication")

    monkeypatch.setattr(reject_saas_audit_excel, "load_curl_command", forbidden)
    monkeypatch.setattr(reject_saas_audit_excel, "AuthManager", ForbiddenAuth)
    with pytest.raises(ValueError, match="REVIEW_NOT_FINAL"):
        reject_saas_audit_excel.run_main(
            [
                "--input-xlsx",
                str(renamed),
                "--curl-file",
                str(tmp_path / "must-not-be-read.curl"),
            ]
        )
    assert calls == {"curl": 0, "auth": 0}
