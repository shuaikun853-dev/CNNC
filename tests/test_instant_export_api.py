"""E1 controlled POST/download integration via the local FastAPI app (synthetic)."""

from __future__ import annotations

import hashlib
from app.services.saas_audit_core import detail_fingerprint, model_fingerprint
from app.services.incremental_audit_runtime import _configured_model_name, TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.main import app
from app.services import daily_audit_store as ds
from app.services import incremental_audit_runtime as rt
from app.services.audit_deliveries import (
    load_delivery_bytes as real_load_delivery_bytes,
    verify_snapshot_delivery,
)


DAY = "2026-12-21"


def _headers():
    from app import dashboard_api
    return {"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN}


def _seed(root):
    paths = rt.runtime_paths(DAY, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = ds.DailyAuditStore(paths.state_path)
    store.ensure_run(DAY)
    token = store.acquire_lease(DAY, "api-test", 1000)
    rows = [{
        "vCommodityId": "v1", "documentId": "d1", "queryStr": "客户标题",
        "sassVCommodityName": "名称", "skuId": "sku1", "skuName": "互联网标题",
        "vendorName": "商", "shopName": "店", "price": "1", "pageActualPrice": "",
        "extLink": "https://example.test/1", "commentNum": 0,
        "createTime": "2026-12-20", "updateTime": "2026-12-21",
        "modelAuditResult": "1", "isMatch": "1", "__crawl_required": False,
    }]
    evidence = {
        "source_label": "incremental-runtime", "saas_count": 1, "customer_count": 1,
        "saas_content_digest": "a" * 64, "customer_content_digest": "b" * 64,
        "snapshot_observation_provable": True, "unverifiable_total": True,
        "consistency_basis": "count+page_payload_digest+boundary_overlap",
        "pages": [
            {"side": "saas", "page": 1, "row_count": 1, "count": 1, "payload_digest": "p" * 64},
            {"side": "customer", "page": 1, "row_count": 1, "count": 1, "payload_digest": "q" * 64},
        ],
    }
    snap = store.ingest_snapshot(token, rows, "2026-12-21T09:24:00+00:00",
                                 headers=rt.SAAS_PENDING_HEADERS, evidence=evidence)
    sid = int(snap["snapshot"]["id"])
    item_id = int(store.ordered_snapshot_items(sid)[0]["id"])
    for stage, result in (("DETAIL", {"customerPrice":"99.89","customerPriceStatus":"FOUND"}), ("MODEL", {"match_result": "SAME"})):
        work = store.ensure_stage_work(token, item_id, stage, detail_fingerprint(rows[0], DAY) if stage == "DETAIL" else model_fingerprint(
            rows[0], _configured_model_name(), TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION))
        store.claim_stage_work(token, int(work["id"]), max_attempts=2, max_elapsed_seconds=60)
        store.complete_stage_work(token, int(work["id"]), result)
    store.release_lease(token)


def test_instant_export_post_is_controlled_synchronous_and_download_same_bytes(monkeypatch, tmp_path):
    root = tmp_path / "runtime"
    _seed(root)
    from app import dashboard_api
    from app.services import audit_deliveries

    monkeypatch.setattr(rt, "DEFAULT_RUNTIME_ROOT", root)
    monkeypatch.setattr(dashboard_api, "_today", lambda: DAY)
    monkeypatch.setattr(
        audit_deliveries, "load_delivery_bytes",
        lambda kind, delivery_id, date, runtime_root=None: real_load_delivery_bytes(
            kind, delivery_id, date, root
        ),
    )
    client = TestClient(app)
    path = "/dashboard/api/instant-exports"
    body = {"idempotency_key": "api-key", "snapshot_requested": True}
    assert client.post(path, json=body).status_code == 403
    assert client.post(path, json=body, headers=_headers()).status_code == 200  # setup before today? actual today is 2026-12-21
    # If the machine clock differs from the synthetic date, the route must refuse.
    bad_day = client.post(path, json={**body, "business_date": "2020-01-01"}, headers=_headers())
    assert bad_day.status_code == 400
    missing_intent = client.post(path, json={"idempotency_key": "x", "snapshot_requested": False}, headers=_headers())
    assert missing_intent.status_code == 400
    extra = client.post(path, json={**body, "path": "C:/evil"}, headers=_headers())
    assert extra.status_code == 422
    # First call above may have been 400 if the system clock is not our synthetic date.
    r = client.post(path, json=body, headers=_headers())
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["ok"] is True and payload["export_id"].startswith("exp_")
    assert payload["completed_count"] == 1 and payload["incomplete_count"] == 0
    # Repeating the same key returns same result; 202 is never emitted as success.
    replay = client.post(path, json=body, headers=_headers())
    assert replay.status_code == 200 and replay.json()["reused"] is True
    assert replay.json()["export_id"] == payload["export_id"]
    download = client.get(payload["download_url"])
    assert download.status_code == 200
    assert hashlib.sha256(download.content).hexdigest() == payload["workbook_sha256"]
    assert download.headers["cache-control"] == "no-store"
    assert "attachment" in download.headers["content-disposition"]
    verified = verify_snapshot_delivery(payload["export_id"], DAY, root, _include_private=True)
    wb = load_workbook(payload_download := type(root)(verified["_file_path"]))
    try:
        assert "当前结果" in wb.sheetnames and "record_results" not in wb.sheetnames
    finally:
        wb.close()
    assert payload_download.read_bytes() == download.content
    assert client.get("/dashboard/api/deliveries/snapshot/exp_" + "0" * 32 + "?date=" + DAY).status_code == 404
