"""Fix06 kept legacy v1/v2 read compatibility and the legacy write contract."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json

from openpyxl import Workbook

from app.services import audit_deliveries
from app.services import instant_audit_export as exp
from app.services.cnnc_file_identity import KIND_PROGRESS_SNAPSHOT, bind_workbook_identity
from app.services.incremental_audit_runtime import runtime_paths
from tests.test_instant_audit_export import DAY, NOW, _build, _export


def _snapshot_bytes(export_id: str) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "当前结果"
    sheet.append(["SaaS商品ID", "SKU编号", "互联网标题", "模型审核结果"])
    sheet.append(["v-legacy", "sku-legacy", "历史标题", "1"])
    bind_workbook_identity(
        workbook,
        KIND_PROGRESS_SNAPSHOT,
        business_date=DAY,
        source_snapshot_id="1",
        export_id=export_id,
        producer_version="instant-audit-export-v1",
    )
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    return stream.getvalue()


def _write_v1(root, export_id: str):
    run_dir = runtime_paths(DAY, root).run_dir
    files = run_dir / "instant_exports" / "files"
    registry = run_dir / "instant_exports" / "registry"
    files.mkdir(parents=True)
    registry.mkdir(parents=True)
    data = _snapshot_bytes(export_id)
    workbook_path = files / f"{export_id}.xlsx"
    workbook_path.write_bytes(data)
    record = {
        "schema_version": 1,
        "export_id": export_id,
        "business_date": DAY,
        "tenant_id": "188605",
        "commodity_pool_id": "222",
        "status": "REGISTERED",
        "display_version": "progress_snapshot_v1",
        "source_snapshot_id": 1,
        "row_count": 2,
        "workbook_relative_path": f"instant_exports/files/{export_id}.xlsx",
        "workbook_sha256": hashlib.sha256(data).hexdigest(),
        "completed_at": "2026-12-21T10:00:00+00:00",
    }
    (registry / f"{export_id}.json").write_text(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return record, data


def _write_v2(root, export_id: str):
    run_dir = runtime_paths(DAY, root).run_dir
    attempt_id = "att_" + "1" * 32
    attempt_dir = run_dir / "instant_exports" / "attempts" / attempt_id
    commits = run_dir / "instant_exports" / "commits"
    attempt_dir.mkdir(parents=True)
    commits.mkdir(parents=True)
    data = _snapshot_bytes(export_id)
    workbook_path = attempt_dir / "workbook.xlsx"
    workbook_path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    timestamps = {
        "completed_at": "2026-12-21T10:00:02+00:00",
        "requested_at": "2026-12-21T10:00:00+00:00",
        "rendered_at": "2026-12-21T10:00:01+00:00",
    }
    common = {
        "schema_version": 2,
        "delivery_format": "instant_snapshot_commit_v2",
        "export_id": export_id,
        "attempt_id": attempt_id,
        "business_date": DAY,
        "tenant_id": "188605",
        "commodity_pool_id": "222",
        "workbook_relative_path": f"instant_exports/attempts/{attempt_id}/workbook.xlsx",
        "workbook_sha256": digest,
        "capture_sha256": "a" * 64,
        "idempotency_key_sha256": "b" * 64,
        "request_fingerprint": "c" * 64,
        "source_snapshot_id": 1,
        "row_count": 2,
        **timestamps,
    }
    record = {
        **common,
        "status": "REGISTERED",
        "display_version": "progress_snapshot_v1",
    }
    record_raw = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (attempt_dir / "record.json").write_bytes(record_raw)
    commit = {
        **common,
        "kind": "instant_snapshot_commit",
        "record_relative_path": f"instant_exports/attempts/{attempt_id}/record.json",
        "record_sha256": hashlib.sha256(record_raw).hexdigest(),
    }
    (commits / f"{export_id}.json").write_text(
        json.dumps(commit, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return commit, data


def test_old_v1_registry_remains_readable_with_original_bytes(tmp_path):
    root = tmp_path / "runtime"
    export_id = "exp_" + "1" * 32
    _record, data = _write_v1(root, export_id)
    verified = audit_deliveries.verify_snapshot_delivery(export_id, DAY, root)
    assert verified["available"] is True and verified["kind"] == "progress_snapshot"
    loaded, check = audit_deliveries.load_delivery_bytes("snapshot", export_id, DAY, root)
    assert loaded == data and check["workbook_sha256"] == hashlib.sha256(data).hexdigest()
    latest = audit_deliveries.latest_snapshot_delivery(DAY, root)
    assert latest["available"] and latest["delivery_id"] == export_id


def test_old_v2_commit_remains_readable_with_original_bytes(tmp_path):
    root = tmp_path / "runtime"
    export_id = "exp_" + "2" * 32
    _commit, data = _write_v2(root, export_id)
    verified = audit_deliveries.verify_snapshot_delivery(export_id, DAY, root)
    assert verified["available"] is True and verified["kind"] == "progress_snapshot"
    loaded, check = audit_deliveries.load_delivery_bytes("snapshot", export_id, DAY, root)
    assert loaded == data and check["workbook_sha256"] == hashlib.sha256(data).hexdigest()
    # New early latest/verification never adopts the old-root snapshot.
    assert audit_deliveries.latest_early_closeout_delivery(DAY, root)["state"] == "NONE"
    assert audit_deliveries.verify_early_closeout_delivery(export_id, DAY, root)["reason_code"] == "EARLY_NOT_REGISTERED"


def test_old_create_callable_keeps_legacy_namespace_record_commit_and_download_bytes(tmp_path):
    root, _store, _snapshot = _build(tmp_path)
    result = _export(root, key="legacy-create-contract")
    assert result["download_url"].startswith(f"/dashboard/api/deliveries/snapshot/{result['export_id']}?")
    assert "delivery_kind" not in result
    record = result["record"]
    assert record["delivery_format"] == "instant_snapshot_commit_v2"
    assert record["display_version"] == "progress_snapshot_v1"
    assert record["status"] == "REGISTERED"
    run_dir = runtime_paths(DAY, root).run_dir
    assert (run_dir / "instant_exports" / "commits" / f"{result['export_id']}.json").is_file()
    assert not (run_dir / "early_exports").exists()
    verified = audit_deliveries.verify_snapshot_delivery(
        result["export_id"], DAY, root, fresh=True
    )
    assert verified["available"] is True
    assert verified["workbook_sha256"] == record["workbook_sha256"]
    data, checked = audit_deliveries.load_delivery_bytes(
        "snapshot", result["export_id"], DAY, root
    )
    attempt_workbook = run_dir / record["workbook_relative_path"]
    assert data == attempt_workbook.read_bytes()
    assert hashlib.sha256(data).hexdigest() == record["workbook_sha256"]
    assert checked["workbook_sha256"] == record["workbook_sha256"]
    replay = _export(root, key="legacy-create-contract", now=NOW)
    assert replay["reused"] is True and replay["export_id"] == result["export_id"]
