"""Fix06 live FINALIZED registration gate for legacy approve/reject loaders."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill

from app.services import formal_action_gate as gate
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
from scripts import approve_saas_audit_excel as approve
from scripts import reject_saas_audit_excel as reject


DAY = "2026-12-21"


def _workbook_bytes(*, red_fill: bool = True, unmarked: bool = False, marker: str = "") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "record_results"
    ws.append(["SaaS商品ID", "SKU编号", "互联网标题", "模型审核结果", "客户价"])
    ws.append(["v-red", "sku-red", "红行", "1", "10"])
    ws.append(["v-clear", "sku-clear", "正常行" + marker, "1", "20"])
    if red_fill:
        ws.cell(2, 3).fill = PatternFill("solid", fgColor="FFFFC7CE")
    wb.save("unused.xlsx") if False else None
    import io

    stream = io.BytesIO()
    wb.save(stream)
    wb.close()
    return stream.getvalue()


def _register(
    root: Path,
    *,
    day: str,
    workbook_bytes: bytes | None = None,
    state: str = "FINALIZED",
    tenant_id: str = "188605",
    pool_id: str = "222",
) -> Path:
    paths = runtime_paths(day, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(day)
    output_dir = paths.run_dir / "final_output"
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / "final.xlsx"
    output.write_bytes(workbook_bytes if workbook_bytes is not None else _workbook_bytes())
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 2,
        "business_date": day,
        "scope": {"tenant_id": "188605", "commodity_pool_id": "222"},
        "frozen_snapshot_id": "1",
        "workbook_sha256": digest,
        "row_count": 2,
    }
    manifest_path = output.with_name(output.name + ".manifest.json")
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    connection = sqlite3.connect(paths.state_path)
    try:
        connection.execute(
            """UPDATE daily_runs SET state=?, tenant_id=?, pool_id=?,
                      frozen_snapshot_id=1, final_output_path=?,
                      final_manifest_hash=?, metrics_json='{}'
               WHERE business_date=?""",
            (state, tenant_id, pool_id, str(output), manifest_sha, day),
        )
        connection.commit()
    finally:
        connection.close()
    return output


def test_live_enumeration_skips_empty_and_unrelated_dates_and_verifies_real_final(tmp_path):
    root = tmp_path / "runtime"
    output = _register(root, day=DAY)
    paths = runtime_paths(DAY, root)
    (paths.run_dir.parent / "2026-12-22").mkdir(parents=True, exist_ok=True)
    (paths.run_dir.parent / "2026-02-31").mkdir(parents=True, exist_ok=True)
    (paths.run_dir.parent / "unrelated").mkdir(parents=True, exist_ok=True)
    (paths.run_dir.parent / "unrelated" / "note.txt").write_text("ignore", encoding="utf-8")
    found = list(gate.iter_registered_formal_deliveries(root))
    assert len(found) == 1
    assert found[0]["business_date"] == DAY
    assert found[0]["workbook_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()


def test_nonfinalized_wrong_scope_no_run_are_not_candidates(tmp_path):
    root = tmp_path / "runtime"
    _register(root, day=DAY, state="RUNNING")
    assert list(gate.iter_registered_formal_deliveries(root)) == []
    root2 = tmp_path / "runtime2"
    _register(root2, day=DAY, tenant_id="999999")
    assert list(gate.iter_registered_formal_deliveries(root2)) == []
    root3 = tmp_path / "runtime3"
    paths = runtime_paths(DAY, root3)
    paths.run_dir.mkdir(parents=True)
    DailyAuditStore(paths.state_path).ensure_run(DAY)
    assert list(gate.iter_registered_formal_deliveries(root3)) == []


_INVALID_REASON = {
    "corrupt_db": "FORMAL_ACTION_STATE_UNREADABLE",
    "bad_schema": "FORMAL_ACTION_STATE_UNREADABLE",
    "missing_output": "REGISTERED_FILE_MISSING",
    "missing_manifest": "REGISTERED_FILE_MISSING",
    "manifest_hash": "MANIFEST_HASH_MISMATCH",
    "manifest_unreadable": "MANIFEST_UNREADABLE",
    "hash_mismatch": "WORKBOOK_HASH_MISMATCH",
    "outside_root": "TRUSTED_PATH_VIOLATION",
}


def _damage_candidate(tmp_path, root, output, damage, day):
    paths = runtime_paths(day, root)
    if damage == "corrupt_db":
        paths.state_path.write_bytes(b"not sqlite")
    elif damage == "bad_schema":
        paths.state_path.unlink()
        sqlite3.connect(paths.state_path).close()
    elif damage == "missing_output":
        output.unlink()
    elif damage == "missing_manifest":
        output.with_name(output.name + ".manifest.json").unlink()
    elif damage == "manifest_hash":
        manifest = output.with_name(output.name + ".manifest.json")
        manifest.write_bytes(manifest.read_bytes() + b" ")
    elif damage == "manifest_unreadable":
        manifest = output.with_name(output.name + ".manifest.json")
        manifest.write_bytes(b"{not json")
        connection = sqlite3.connect(paths.state_path)
        try:
            connection.execute(
                "UPDATE daily_runs SET final_manifest_hash=? WHERE business_date=?",
                (hashlib.sha256(manifest.read_bytes()).hexdigest(), day),
            )
            connection.commit()
        finally:
            connection.close()
    elif damage == "hash_mismatch":
        output.write_bytes(output.read_bytes() + b"x")
    elif damage == "outside_root":
        outside = tmp_path / "outside.xlsx"
        outside.write_bytes(output.read_bytes())
        manifest = output.with_name(output.name + ".manifest.json")
        outside.with_name(outside.name + ".manifest.json").write_bytes(manifest.read_bytes())
        connection = sqlite3.connect(paths.state_path)
        try:
            connection.execute(
                "UPDATE daily_runs SET final_output_path=? WHERE business_date=?",
                (str(outside), day),
            )
            connection.commit()
        finally:
            connection.close()
    else:  # pragma: no cover - guards the parametrization itself
        raise AssertionError(damage)


@pytest.mark.parametrize("damage", list(_INVALID_REASON))
def test_invalid_candidate_is_diagnosed_but_valid_candidate_still_authorizes(tmp_path, damage):
    root = tmp_path / "runtime"
    valid_output = _register(
        root, day=DAY, workbook_bytes=_workbook_bytes(marker="-valid")
    )
    invalid_day = "2026-12-20"
    invalid_output = _register(
        root, day=invalid_day, workbook_bytes=_workbook_bytes(marker="-invalid")
    )
    invalid_input = tmp_path / "invalid-only-bytes.xlsx"
    invalid_input.write_bytes(invalid_output.read_bytes())
    _damage_candidate(tmp_path, root, invalid_output, damage, invalid_day)

    diagnostics = []
    found = list(gate.iter_registered_formal_deliveries(root, diagnostics=diagnostics))
    assert [entry["business_date"] for entry in found] == [DAY]
    assert [entry["available"] for entry in found] == [True]
    assert found[0]["workbook_sha256"] == hashlib.sha256(valid_output.read_bytes()).hexdigest()
    assert len(diagnostics) == 1
    assert diagnostics[0]["business_date"] == invalid_day
    expected_code = (
        "FORMAL_ACTION_STATE_UNREADABLE"
        if damage in {"corrupt_db", "bad_schema"}
        else "FORMAL_ACTION_REGISTRATION_UNVERIFIABLE"
    )
    assert diagnostics[0]["code"] == expected_code
    assert diagnostics[0]["reason_code"] == _INVALID_REASON[damage]

    valid_copy = tmp_path / "valid-copy.xlsx"
    shutil.copyfile(valid_output, valid_copy)
    authorized = gate.require_registered_formal_action_workbook(valid_copy, "approve", root)
    try:
        assert authorized.registration["business_date"] == DAY
        assert authorized.workbook_sha256 == found[0]["workbook_sha256"]
    finally:
        authorized.workbook.close()

    # These bytes belong to the invalid candidate (or its recorded digest);
    # they may never be promoted to an authorization match.
    with pytest.raises(gate.FormalActionGateError) as caught:
        gate.require_registered_formal_action_workbook(invalid_input, "approve", root)
    assert caught.value.code == "FORMAL_ACTION_NOT_REGISTERED"


def test_only_invalid_matching_candidate_is_still_rejected(tmp_path):
    root = tmp_path / "runtime"
    invalid_output = _register(root, day=DAY)
    invalid_input = tmp_path / "matches-invalid-only.xlsx"
    invalid_input.write_bytes(invalid_output.read_bytes())
    invalid_output.write_bytes(invalid_output.read_bytes() + b"damaged")
    diagnostics = []
    assert list(gate.iter_registered_formal_deliveries(root, diagnostics=diagnostics)) == []
    assert len(diagnostics) == 1
    assert diagnostics[0]["reason_code"] == "WORKBOOK_HASH_MISMATCH"
    with pytest.raises(gate.FormalActionGateError) as caught:
        gate.require_registered_formal_action_workbook(invalid_input, "approve", root)
    assert caught.value.code == "FORMAL_ACTION_NOT_REGISTERED"


def test_same_bytes_rename_and_copy_authorize_but_edit_or_resave_does_not(tmp_path):
    root = tmp_path / "runtime"
    output = _register(root, day=DAY)
    copy_path = tmp_path / "renamed-copy.xlsx"
    shutil.copyfile(output, copy_path)
    registered = gate.require_registered_formal_action_workbook(copy_path, "approve", root)
    assert registered.workbook_sha256 == hashlib.sha256(copy_path.read_bytes()).hexdigest()
    registered.workbook.close()
    assert len(approve.load_approve_candidates(copy_path, runtime_root=root)) == 1
    assert len(reject.load_reject_candidates(output, runtime_root=root)) == 1

    edited = tmp_path / "edited.xlsx"
    wb = load_workbook(output, data_only=False)
    wb["record_results"].cell(2, 5).value = "999"
    wb.save(edited)
    wb.close()
    with pytest.raises(gate.FormalActionGateError) as caught:
        gate.require_registered_formal_action_workbook(edited, "approve", root)
    assert caught.value.code == "FORMAL_ACTION_NOT_REGISTERED"

    resaved = tmp_path / "resaved.xlsx"
    wb = load_workbook(output, data_only=False)
    wb.properties.creator = "Microsoft Excel resave"
    wb.save(resaved)
    wb.close()
    assert hashlib.sha256(resaved.read_bytes()).hexdigest() != hashlib.sha256(output.read_bytes()).hexdigest()
    with pytest.raises(gate.FormalActionGateError):
        approve.load_approve_candidates(resaved, runtime_root=root)


def test_unregistered_snapshot_legacy_and_review_like_workbooks_are_rejected(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    unregistered = tmp_path / "legacy-unregistered.xlsx"
    unregistered.write_bytes(_workbook_bytes())
    with pytest.raises(gate.FormalActionGateError) as caught:
        gate.require_registered_formal_action_workbook(unregistered, "approve", root)
    assert caught.value.code == "FORMAL_ACTION_NOT_REGISTERED"
    with pytest.raises(gate.FormalActionGateError):
        approve.load_approve_candidates(unregistered, runtime_root=root)
    with pytest.raises(gate.FormalActionGateError):
        reject.load_reject_candidates(unregistered, runtime_root=root)


def test_two_registrations_with_same_workbook_hash_are_ambiguous(tmp_path):
    root = tmp_path / "runtime"
    data = _workbook_bytes()
    _register(root, day="2026-12-21", workbook_bytes=data)
    _register(root, day="2026-12-22", workbook_bytes=data)
    path = tmp_path / "same-bytes.xlsx"
    path.write_bytes(data)
    with pytest.raises(gate.FormalActionGateError) as caught:
        gate.require_registered_formal_action_workbook(path, "approve", root)
    assert caught.value.code == "FORMAL_ACTION_AMBIGUOUS_REGISTRATION"


def test_gate_runs_before_curl_auth_or_candidate_extraction(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    root.mkdir()
    unregistered = tmp_path / "unregistered.xlsx"
    unregistered.write_bytes(_workbook_bytes())

    import scripts.approve_saas_audit_excel as approve_module
    import scripts.reject_saas_audit_excel as reject_module

    def boom(*_a, **_k):
        raise AssertionError("must not reach cURL/auth/network before registration gate")

    monkeypatch.setattr(approve_module, "load_curl_command", boom)
    monkeypatch.setattr(reject_module, "load_curl_command", boom)
    with pytest.raises(gate.FormalActionGateError):
        approve_module.run_main(
            ["--input-xlsx", str(unregistered), "--curl-file", str(tmp_path / "missing.curl")],
            runtime_root=root,
        )
    with pytest.raises(gate.FormalActionGateError):
        reject_module.run_main(
            ["--input-xlsx", str(unregistered), "--curl-file", str(tmp_path / "missing.curl")],
            runtime_root=root,
        )


def test_gate_uses_loaded_bytes_after_disk_swap(tmp_path):
    root = tmp_path / "runtime"
    output = _register(root, day=DAY)
    original_value = load_workbook(output, data_only=True)["record_results"].cell(2, 3).value
    registered = gate.require_registered_formal_action_workbook(output, "approve", root)
    # Swap the disk file after authorization.  The caller keeps the workbook
    # already parsed from the authorized in-memory bytes.
    output.write_bytes(_workbook_bytes(red_fill=False) + b"changed")
    assert registered.workbook["record_results"].cell(2, 3).value == original_value
    registered.workbook.close()
    # A new gate call is fresh and rejects the swapped bytes.
    with pytest.raises(gate.FormalActionGateError):
        gate.require_registered_formal_action_workbook(output, "approve", root)


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows junction test")
def test_reparse_entry_is_diagnosed_but_valid_candidate_still_authorizes(tmp_path):
    root = tmp_path / "runtime"
    valid_output = _register(root, day=DAY)
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    link = root / "2026-12-20"
    import subprocess

    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip("junction creation unavailable in this environment")
    diagnostics = []
    found = list(gate.iter_registered_formal_deliveries(root, diagnostics=diagnostics))
    assert [entry["business_date"] for entry in found] == [DAY]
    assert found[0]["available"] is True
    assert len(diagnostics) == 1
    assert diagnostics[0]["business_date"] == "2026-12-20"
    assert diagnostics[0]["code"] == "FORMAL_ACTION_ENTRY_UNSAFE"
    authorized = gate.require_registered_formal_action_workbook(valid_output, "approve", root)
    try:
        assert authorized.registration["business_date"] == DAY
    finally:
        authorized.workbook.close()


def test_root_enumeration_failure_is_the_global_fail_closed_boundary(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    _register(root, day=DAY)
    original_iterdir = Path.iterdir

    def fail_root(self):
        if self == root:
            raise PermissionError("synthetic root enumeration failure")
        return original_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", fail_root)
    with pytest.raises(gate.FormalActionGateError) as caught:
        list(gate.iter_registered_formal_deliveries(root))
    assert caught.value.code == "FORMAL_ACTION_ROOT_UNREADABLE"
