"""F1/F2 live projection + verified formal/snapshot delivery (local synthetic)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas.workflow import SaasSameProductApprovalAuditResponse, SaasSameProductApprovalAuditResult, WorkflowAction
from app.services import audit_deliveries
from app.services.audit_deliveries import (
    load_delivery_bytes,
    verify_final_delivery,
    verify_early_closeout_delivery,
    verify_snapshot_delivery,
)
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.dashboard_live import build_live_payload
from app.services.incremental_audit_materializer import (
    FrozenAuditArtifact,
    LegacyWorkbookMaterializer,
)
from app.services.incremental_audit_runtime import runtime_paths
from app.services.early_audit_export import create_early_closeout_export
from scripts.audit_saas_excel_file import SAAS_PENDING_HEADERS


DAY = "2026-12-21"


def _now(hhmmss: str) -> datetime:
    return datetime.fromisoformat(f"{DAY}T{hhmmss}+08:00")


def _evidence(customer_count, saas_count=1, at=None):
    return {
        "source_label": "incremental-runtime",
        "customer_count": customer_count,
        "saas_count": saas_count,
        "customer_content_digest": "c" * 64,
        "saas_content_digest": "s" * 64,
        "customer_observed_at": at.astimezone(timezone.utc).isoformat(timespec="seconds") if at else None,
        "saas_observed_at": at.astimezone(timezone.utc).isoformat(timespec="seconds") if at else None,
        "snapshot_observation_provable": True,
        "unverifiable_total": True,
        "consistency_basis": "count+page_payload_digest+boundary_overlap",
        "pages": [
            {"side": "customer", "page": 1, "row_count": customer_count, "count": customer_count, "payload_digest": "p" * 64},
            {"side": "saas", "page": 1, "row_count": saas_count, "count": saas_count, "payload_digest": "q" * 64},
        ],
    }


def _rows(count=1):
    return [
        {
            "vCommodityId": "v%d" % i, "skuId": "sku%d" % i,
            "queryStr": "客户标题", "skuName": "互联网标题",
            "extLink": "https://example.test/%d" % i, "price": "10",
            "__crawl_required": False,
        }
        for i in range(count)
    ]


def _build_series(tmp_path, samples):
    root = tmp_path / "runtime"
    paths = runtime_paths(DAY, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DAY)
    token = store.acquire_lease(DAY, "synthetic", 10000)
    for at, customer_count in samples:
        store.ingest_snapshot(
            token, _rows(), observed_at=at.astimezone(timezone.utc).isoformat(timespec="seconds"),
            headers=SAAS_PENDING_HEADERS,
            evidence=_evidence(customer_count, 1, at),
        )
    store.release_lease(token)
    return root, store


def test_live_growth_revision_transitions_and_local_read_only(tmp_path):
    root, store = _build_series(
        tmp_path,
        [(_now("17:00:00"), 100), (_now("17:12:00"), 101), (_now("17:24:00"), 101)],
    )
    paths = runtime_paths(DAY, root)
    before = hashlib.sha256(paths.state_path.read_bytes()).hexdigest()
    p1 = build_live_payload(DAY, now=_now("17:27:00"), runtime_root=root)
    p2 = build_live_payload(DAY, now=_now("17:28:00"), runtime_root=root)
    assert p1["customer"]["count"] == 101
    assert p1["growth_watch"]["state"] == "NORMAL"
    assert p1["growth_watch"]["confirmed_seconds"] == 720
    assert p1["growth_watch"]["text"].startswith("截至 17:24")
    assert p1["saas"]["count"] == 1
    assert p1["revision"] == p2["revision"]  # request clock alone doesn't churn revision
    assert hashlib.sha256(paths.state_path.read_bytes()).hexdigest() == before
    # New actual trusted observation changes state and revision.
    token = store.acquire_lease(DAY, "synthetic2", 10000)
    store.ingest_snapshot(
        token, _rows(), observed_at=_now("17:27:00").astimezone(timezone.utc).isoformat(timespec="seconds"),
        headers=SAAS_PENDING_HEADERS, evidence=_evidence(101, 1, _now("17:27:00")),
    )
    store.release_lease(token)
    stalled = build_live_payload(DAY, now=_now("17:27:00"), runtime_root=root)
    assert stalled["growth_watch"]["state"] == "STALLED"
    assert stalled["revision"] != p1["revision"]
    # 18:00 withdraws colour/state without any new data and changes revision.
    outside = build_live_payload(DAY, now=_now("18:00:00"), runtime_root=root)
    assert outside["growth_watch"]["state"] == "OUTSIDE"
    assert outside["revision"] != stalled["revision"]
    # Stale boundary also changes state/revision; no new data needed.
    stale_root, _ = _build_series(tmp_path / "stale", [(_now("17:24:00"), 101)])
    good = build_live_payload(DAY, now=_now("17:34:00"), runtime_root=stale_root)
    stale = build_live_payload(DAY, now=_now("17:34:01"), runtime_root=stale_root)
    assert good["growth_watch"]["state"] == "NORMAL"
    assert stale["growth_watch"]["state"] == "UNKNOWN"
    assert stale["revision"] != good["revision"]
    # Writer is a read-only OS lock inspection.
    lock = ProcessLock(paths.lock_path).acquire(owner={"pid": 999, "command": "closeout"})
    try:
        active = build_live_payload(DAY, now=_now("17:28:00"), runtime_root=root)
        assert active["writer"]["active"] is True and active["writer"]["command"] == "closeout"
    finally:
        lock.release()


def _artifact(snapshot_id, count=1):
    rows = _rows(count)
    enriched = [{"customerPrice": "12", "customerPriceStatus": "FOUND"} for _ in rows]
    response = SaasSameProductApprovalAuditResponse(
        total_records=count, summary={},
        record_results=[
            SaasSameProductApprovalAuditResult(
                vCommodityId=row["vCommodityId"], skuId=row["skuId"],
                queryStr=row["queryStr"], skuName=row["skuName"],
                title_match_result="SAME", primary_action=WorkflowAction.MANUAL_CHECK,
            ) for row in rows
        ],
    )
    return FrozenAuditArtifact(
        business_date=DAY, tenant_id="188605", commodity_pool_id="222",
        output_identity="daily-final-20261221", frozen_snapshot_id=str(snapshot_id),
        frozen_snapshot_hash="frozen-hash-live", frozen_snapshot_evidence={"count": count},
        headers=SAAS_PENDING_HEADERS, frozen_rows=rows, enriched_rows=enriched,
        audit_response=response,
    )


def _finalize(root, store):
    paths = runtime_paths(DAY, root)
    token = store.acquire_lease(DAY, "synthetic-finalize", 10000)
    sid = int(store.latest_snapshot(DAY)["id"])
    store.freeze_snapshot(token, sid)
    artifact = _artifact(sid)
    materialized = LegacyWorkbookMaterializer().materialize(artifact, paths.final_output_path)
    store.prepare_finalization(token, str(paths.final_output_path))
    metrics = {
        "finalized_rows": 1,
        "final_missing_page_price_rows": 0,
        "final_frozen_missing_page_price_rows": 0,
        "final_failed_customer_link_rows": 0,
        "final_appended_failed_customer_link_rows": 0,
        "final_page_price_required_rows": 1,
        "frozen_snapshot_id": sid,
    }
    store.commit_finalization(token, str(paths.final_output_path), materialized.manifest_sha256, metrics)
    store.release_lease(token)
    return paths, materialized, sid


def test_formal_delivery_requires_finalized_manifest_hash_and_same_bytes(tmp_path):
    root, store = _build_series(tmp_path, [(_now("17:00:00"), 100)])
    paths, materialized, sid = _finalize(root, store)
    verified = verify_final_delivery(DAY, root)
    assert verified["available"] is True and verified["state"] == "AVAILABLE"
    assert verified["frozen_snapshot_id"] == sid
    assert verified["manifest_sha256"] == materialized.manifest_sha256
    assert verified["workbook_sha256"] == hashlib.sha256(paths.final_output_path.read_bytes()).hexdigest()
    data, check = load_delivery_bytes("formal", verified["delivery_id"], DAY, root)
    assert data == paths.final_output_path.read_bytes()
    assert check["workbook_sha256"] == verified["workbook_sha256"]
    assert load_delivery_bytes("formal", "wrong-id", DAY, root)[0] is None
    # Same-size replacement invalidates cached verification immediately.
    original = paths.final_output_path.read_bytes()
    changed = bytearray(original)
    changed[len(changed) // 2] ^= 0x01
    paths.final_output_path.write_bytes(bytes(changed))
    assert len(changed) == len(original)
    bad = verify_final_delivery(DAY, root)
    assert bad["available"] is False
    assert bad["reason_code"] in {"MANIFEST_HASH_MISMATCH", "WORKBOOK_HASH_MISMATCH"}
    assert load_delivery_bytes("formal", verified["delivery_id"], DAY, root)[0] is None


def test_snapshot_registered_independently_and_download_rehashes_same_bytes(tmp_path):
    root, store = _build_series(tmp_path, [(_now("17:12:00"), 100)])
    result = create_early_closeout_export(
        business_date=DAY, runtime_root=root, idempotency_key="live-snap", now=_now("17:13:00")
    )
    sid = result["export_id"]
    verified = verify_early_closeout_delivery(sid, DAY, root)
    assert verified["available"] is True
    data, check = load_delivery_bytes("early", sid, DAY, root)
    record = result["record"]
    path = runtime_paths(DAY, root).run_dir / record["workbook_relative_path"]
    assert data == path.read_bytes()
    assert check["delivery_id"] == sid
    assert hashlib.sha256(data).hexdigest() == record["workbook_sha256"]
    # Same-size byte replacement is rejected on both verification and download.
    raw = bytearray(data)
    raw[len(raw) // 2] ^= 0x01
    path.write_bytes(bytes(raw))
    assert verify_early_closeout_delivery(sid, DAY, root)["reason_code"] == "EARLY_WORKBOOK_HASH_MISMATCH"
    assert load_delivery_bytes("early", sid, DAY, root)[0] is None


def test_live_api_validates_date_and_is_no_store(monkeypatch):
    client = TestClient(app)
    assert client.get("/dashboard/api/live?date=2026-99-99").status_code == 400
    assert client.get("/dashboard/api/live?date=2099-01-01").status_code == 400
    assert client.get("/dashboard/api/live?date=2026-12-21&tenant_id=1").status_code == 400
    from app import dashboard_api
    called = []

    def fake_live(business_date):
        called.append(business_date)
        return {"business_date": business_date, "revision": "r", "next_poll_ms": 3000,
                "customer": {}, "saas": {}, "growth_watch": {}, "writer": {},
                "closeout": {}, "handoff": {}, "delivery": {}}

    monkeypatch.setattr(dashboard_api, "_today", lambda: "2026-12-21")
    import app.services.dashboard_live as live_module
    monkeypatch.setattr(live_module, "build_live_payload", fake_live)
    r = client.get("/dashboard/api/live?date=2026-12-21")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert called == ["2026-12-21"]
    # GET is read-only; POST is not allowed.
    assert client.post("/dashboard/api/live").status_code == 405


def test_live_handoff_after_last_opportunity_is_read_only_manual(tmp_path):
    root = tmp_path / "runtime"
    payload = build_live_payload(DAY, now=_now("20:36:01"), runtime_root=root)
    handoff = payload["handoff"]
    assert handoff["state"] == "BLOCKED"
    assert handoff["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert handoff["manual_action_required"] is True
    assert "人工收口" in handoff["next_action"]
    assert not runtime_paths(DAY, root).run_dir.exists()


def _formal_run(root):
    """Return one real synthetic finalized run plus its writable test DB path."""

    root, store = _build_series(root, [(_now("17:00:00"), 100)])
    paths, materialized, sid = _finalize(root, store)
    assert sid == 1
    verified = verify_final_delivery(DAY, root)
    assert verified["available"] is True and verified["frozen_snapshot_id"] == 1
    return root, paths, materialized, verified


def _update_daily_run(state_path, **columns):
    assignments = ", ".join(f"{name}=?" for name in columns)
    values = [json.dumps(value, ensure_ascii=False) if name == "metrics_json" else value
              for name, value in columns.items()]
    connection = sqlite3.connect(state_path)
    try:
        connection.execute(
            f"UPDATE daily_runs SET {assignments} WHERE business_date=?", (*values, DAY)
        )
        connection.commit()
    finally:
        connection.close()


def _metrics_for(paths):
    connection = sqlite3.connect(paths.state_path)
    try:
        raw = connection.execute(
            "SELECT metrics_json FROM daily_runs WHERE business_date=?", (DAY,)
        ).fetchone()[0]
    finally:
        connection.close()
    return json.loads(raw)


def test_r3_hot_cache_rechecks_current_frozen_registration(tmp_path):
    audit_deliveries.reset_delivery_cache()
    root, paths, _materialized, warm = _formal_run(tmp_path / "frozen")
    assert verify_final_delivery(DAY, root)["frozen_snapshot_id"] == 1
    _update_daily_run(paths.state_path, frozen_snapshot_id=11)
    hot = verify_final_delivery(DAY, root)
    assert hot["available"] is False, f"hot available={hot['available']} frozen={hot.get('frozen_snapshot_id')} reason={hot.get('reason_code')}"
    assert hot["reason_code"] == "FROZEN_ID_MISMATCH"
    data, check = load_delivery_bytes("formal", warm["delivery_id"], DAY, root)
    assert data is None and check["reason_code"] == "FROZEN_ID_MISMATCH"
    audit_deliveries.reset_delivery_cache()
    cold = verify_final_delivery(DAY, root)
    assert (hot["available"], hot["state"], hot["reason_code"]) == (
        cold["available"], cold["state"], cold["reason_code"]
    )
    _update_daily_run(paths.state_path, frozen_snapshot_id=1)
    healed = verify_final_delivery(DAY, root)
    assert healed["available"] is True and healed["frozen_snapshot_id"] == 1
    assert load_delivery_bytes("formal", warm["delivery_id"], DAY, root)[0] is not None
    audit_deliveries.reset_delivery_cache()


def test_r3_hot_cache_rechecks_durable_frozen_and_display_metrics(tmp_path):
    audit_deliveries.reset_delivery_cache()
    root, paths, _materialized, warm = _formal_run(tmp_path / "metrics")
    original_metrics = _metrics_for(paths)
    changed_frozen = dict(original_metrics, frozen_snapshot_id=11)
    _update_daily_run(paths.state_path, metrics_json=changed_frozen)
    hot = verify_final_delivery(DAY, root)
    assert hot["available"] is False, f"hot available={hot['available']} frozen={hot.get('frozen_snapshot_id')} reason={hot.get('reason_code')}"
    assert hot["reason_code"] == "DURABLE_FROZEN_ID_MISMATCH"
    assert load_delivery_bytes("formal", warm["delivery_id"], DAY, root)[0] is None
    audit_deliveries.reset_delivery_cache()
    cold = verify_final_delivery(DAY, root)
    assert (hot["available"], hot["state"], hot["reason_code"]) == (
        cold["available"], cold["state"], cold["reason_code"]
    )
    attention_metrics = dict(
        original_metrics,
        completeness={"state": "ATTENTION", "reason_code": "MISSING_PRICE"},
    )
    _update_daily_run(paths.state_path, metrics_json=attention_metrics)
    hot_display = verify_final_delivery(DAY, root)
    assert hot_display["available"] is True
    assert hot_display["attention"] == "ATTENTION"
    assert hot_display["attention_text"] == "MISSING_PRICE"
    audit_deliveries.reset_delivery_cache()
    cold_display = verify_final_delivery(DAY, root)
    assert (hot_display["attention"], hot_display["attention_text"]) == (
        cold_display["attention"], cold_display["attention_text"]
    )
    _update_daily_run(paths.state_path, metrics_json=original_metrics)
    assert verify_final_delivery(DAY, root)["attention"] is None
    audit_deliveries.reset_delivery_cache()


def test_r3_hot_cache_rechecks_registration_state_and_manifest_binding(tmp_path):
    audit_deliveries.reset_delivery_cache()
    root, paths, _materialized, warm = _formal_run(tmp_path / "registration")
    _update_daily_run(paths.state_path, state="FINALIZING")
    hot_state = verify_final_delivery(DAY, root)
    assert hot_state["available"] is False and hot_state["reason_code"] == "NOT_FINALIZED"
    assert load_delivery_bytes("formal", warm["delivery_id"], DAY, root)[0] is None
    _update_daily_run(paths.state_path, state="FINALIZED")
    assert verify_final_delivery(DAY, root)["available"] is True
    manifest = paths.final_output_path.with_name(paths.final_output_path.name + ".manifest.json")
    original = manifest.read_bytes()
    manifest.write_bytes(original + b" ")
    hot_manifest = verify_final_delivery(DAY, root)
    assert hot_manifest["available"] is False
    assert hot_manifest["reason_code"] == "MANIFEST_HASH_MISMATCH"
    assert load_delivery_bytes("formal", warm["delivery_id"], DAY, root)[0] is None
    audit_deliveries.reset_delivery_cache()
    cold_manifest = verify_final_delivery(DAY, root)
    assert (hot_manifest["available"], hot_manifest["state"], hot_manifest["reason_code"]) == (
        cold_manifest["available"], cold_manifest["state"], cold_manifest["reason_code"]
    )
    manifest.write_bytes(original)
    assert verify_final_delivery(DAY, root)["available"] is True
    audit_deliveries.reset_delivery_cache()


def test_r3_cache_hit_still_requires_trusted_paths(tmp_path, monkeypatch):
    audit_deliveries.reset_delivery_cache()
    root, _paths, _materialized, warm = _formal_run(tmp_path / "trusted")
    monkeypatch.setattr(audit_deliveries, "_safe_trusted_path", lambda *_a, **_k: False)
    hot = verify_final_delivery(DAY, root)
    assert hot["available"] is False and hot["reason_code"] == "TRUSTED_PATH_VIOLATION"
    data, check = load_delivery_bytes("formal", warm["delivery_id"], DAY, root)
    assert data is None and check["reason_code"] == "TRUSTED_PATH_VIOLATION"
    audit_deliveries.reset_delivery_cache()
    cold = verify_final_delivery(DAY, root)
    assert (hot["available"], hot["state"], hot["reason_code"]) == (
        cold["available"], cold["state"], cold["reason_code"]
    )
    audit_deliveries.reset_delivery_cache()


def test_r3_dashboard_reuses_file_facts_while_authoritative_reads_are_fresh(
    tmp_path, monkeypatch
):
    audit_deliveries.reset_delivery_cache()
    root, paths, _materialized, warm = _formal_run(tmp_path / "read-counts")
    audit_deliveries.reset_delivery_cache()
    real_read = audit_deliveries._read_file_verified
    reads = []

    def counting_read(path):
        reads.append(Path(path).name)
        return real_read(path)

    monkeypatch.setattr(audit_deliveries, "_read_file_verified", counting_read)
    first = build_live_payload(DAY, now=_now("17:27:00"), runtime_root=root)
    assert first["delivery"]["final"]["available"] is True
    cold_reads = len(reads)
    assert cold_reads == 2  # one workbook + one manifest, no snapshot exists yet
    second = build_live_payload(DAY, now=_now("17:28:00"), runtime_root=root)
    assert second["delivery"]["final"]["available"] is True
    assert len(reads) == cold_reads
    original_metrics = _metrics_for(paths)
    _update_daily_run(
        paths.state_path,
        metrics_json=dict(original_metrics, completeness={
            "state": "ATTENTION", "reason_code": "MISSING_PRICE",
        }),
    )
    third = build_live_payload(DAY, now=_now("17:29:00"), runtime_root=root)
    assert third["delivery"]["final"]["attention"] == "ATTENTION"
    assert len(reads) == cold_reads  # registration changed; verified file facts reused
    _update_daily_run(
        paths.state_path,
        metrics_json=dict(original_metrics, completeness={
            "state": "ATTENTION", "reason_code": "DIFFERENT_DISPLAY_REASON",
        }),
    )
    revised = build_live_payload(DAY, now=_now("17:29:30"), runtime_root=root)
    assert revised["delivery"]["final"]["attention_text"] == "DIFFERENT_DISPLAY_REASON"
    assert revised["revision"] != third["revision"]
    assert len(reads) == cold_reads
    _update_daily_run(paths.state_path, frozen_snapshot_id=11, metrics_json=original_metrics)
    fourth = build_live_payload(DAY, now=_now("17:30:00"), runtime_root=root)
    assert fourth["delivery"]["final"]["available"] is False
    assert fourth["delivery"]["final"]["reason_code"] == "FROZEN_ID_MISMATCH"
    assert len(reads) == cold_reads
    _update_daily_run(paths.state_path, frozen_snapshot_id=1)
    fifth = build_live_payload(DAY, now=_now("17:31:00"), runtime_root=root)
    assert fifth["delivery"]["final"]["available"] is True
    assert len(reads) == cold_reads  # immediate self-heal from current registration
    auth = verify_final_delivery(DAY, root, fresh=True)
    assert auth["available"] is True and len(reads) == cold_reads + 2
    auth_again = verify_final_delivery(DAY, root, fresh=True)
    assert auth_again["available"] is True and len(reads) == cold_reads + 4
    data, check = load_delivery_bytes("formal", warm["delivery_id"], DAY, root)
    assert data is not None and check["available"] is True
    assert len(reads) == cold_reads + 6  # download forces another fresh byte verification
    audit_deliveries.reset_delivery_cache()


def test_r3_cache_detects_same_size_in_place_rewrite_even_when_mtime_is_restored(tmp_path):
    audit_deliveries.reset_delivery_cache()
    root, paths, _materialized, warm = _formal_run(tmp_path / "mtime-spoof")
    before = paths.final_output_path.stat()
    original = paths.final_output_path.read_bytes()
    changed = bytearray(original)
    changed[len(changed) // 2] ^= 0x01
    paths.final_output_path.write_bytes(bytes(changed))
    os.utime(paths.final_output_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    now = paths.final_output_path.stat()
    assert now.st_ino == before.st_ino and now.st_size == before.st_size
    assert now.st_mtime_ns == before.st_mtime_ns
    hot = verify_final_delivery(DAY, root)
    assert hot["available"] is False
    assert hot["reason_code"] == "WORKBOOK_HASH_MISMATCH"
    assert load_delivery_bytes("formal", warm["delivery_id"], DAY, root)[0] is None
    audit_deliveries.reset_delivery_cache()
    cold = verify_final_delivery(DAY, root)
    assert (hot["available"], hot["state"], hot["reason_code"]) == (
        cold["available"], cold["state"], cold["reason_code"]
    )
    audit_deliveries.reset_delivery_cache()


def test_r3_stale_success_cannot_keep_done_or_start_automatic_redo(tmp_path):
    from app.services.closeout_handoff import CloseoutHandoffStore, read_handoff_view

    audit_deliveries.reset_delivery_cache()
    root, paths, _materialized, _warm = _formal_run(tmp_path / "done")
    now = _now("19:00:00")
    handoff = paths.run_dir / "closeout_handoff.json"
    document = {
        "schema": 1,
        "business_date": DAY,
        "generation": 1,
        "history": [],
        "intent": {
            "intent_id": "synthetic-done",
            "generation": 1,
            "state": "DONE",
            "reason_code": "FINALIZED_VERIFIED",
            "next_action": "",
            "manual_action_required": False,
        },
    }
    handoff.write_text(json.dumps(document, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    original_document = handoff.read_bytes()
    warm_view = read_handoff_view(DAY, root, now=now)
    assert warm_view["state"] == "DONE" and warm_view["reason_code"] == "FINALIZED_VERIFIED"
    _update_daily_run(paths.state_path, frozen_snapshot_id=11)
    blocked = read_handoff_view(DAY, root, now=now)
    assert blocked["state"] == "BLOCKED"
    assert blocked["reason_code"] == "DONE_FINAL_VERIFICATION_FAILED"
    assert blocked["recorded_state"] == "DONE"
    assert blocked["manual_action_required"] is True
    assert "禁止自动重做" in blocked["next_action"]
    assert handoff.read_bytes() == original_document
    store = CloseoutHandoffStore(root, DAY, clock=lambda: now)
    claim = store.claim_for_closeout(now=now, authorized=True, owner="synthetic-recheck")
    assert claim["claimed"] is False
    assert claim["reason_code"] == "DONE_FINAL_VERIFICATION_FAILED"
    assert claim["recorded_state"] == "DONE"
    assert claim["manual_action_required"] is True
    assert handoff.read_bytes() == original_document
    _update_daily_run(paths.state_path, frozen_snapshot_id=1)
    healed = read_handoff_view(DAY, root, now=now)
    assert healed["state"] == "DONE" and healed["reason_code"] == "FINALIZED_VERIFIED"
    assert handoff.read_bytes() == original_document
    audit_deliveries.reset_delivery_cache()
