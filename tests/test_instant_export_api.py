"""Fix06 controlled early-export API, old-tab adapter and download integration."""

from __future__ import annotations

import hashlib

from fastapi.testclient import TestClient

from app import dashboard_api
from app.main import app
from app.services import audit_deliveries
from app.services.audit_deliveries import (
    load_delivery_bytes as real_load_delivery_bytes,
    verify_early_closeout_delivery,
)
from app.services import early_audit_export as early
from app.services import incremental_audit_runtime as rt
from tests.test_fix06_early_closeout import DAY, _build_day


def _headers():
    return {"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN}


def _configure(monkeypatch, root):
    monkeypatch.setattr(rt, "DEFAULT_RUNTIME_ROOT", root)
    monkeypatch.setattr(dashboard_api, "_today", lambda: DAY)
    monkeypatch.setattr(
        audit_deliveries,
        "load_delivery_bytes",
        lambda kind, delivery_id, date, runtime_root=None: real_load_delivery_bytes(
            kind, delivery_id, date, root
        ),
    )
    return TestClient(app)


def test_early_export_post_is_controlled_synchronous_and_download_same_bytes(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    client = _configure(monkeypatch, root)
    path = "/dashboard/api/early-exports"
    body = {
        "early_export_requested": True,
        "idempotency_key": "api-early-key",
    }
    assert client.post(path, json=body).status_code == 403
    assert client.post(path, json={"idempotency_key": "x", "early_export_requested": False}, headers=_headers()).status_code == 400
    assert client.post(path, json={**body, "business_date": "2020-01-01"}, headers=_headers()).status_code == 400
    assert client.post(path, json={**body, "path": "C:/evil"}, headers=_headers()).status_code == 422
    response = client.post(path, json=body, headers=_headers())
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["delivery_kind"] == "early_closeout"
    assert payload["attention"] == "临时提前出表"
    assert payload["counts"] == {"A": 2, "B": 0, "C": 0, "total": 2}
    assert payload["download_url"].startswith("/dashboard/api/deliveries/early/")
    assert payload["workbook_sha256"]
    download = client.get(payload["download_url"])
    assert download.status_code == 200
    assert hashlib.sha256(download.content).hexdigest() == payload["workbook_sha256"]
    assert download.headers["cache-control"] == "no-store"
    assert "attachment" in download.headers["content-disposition"]
    verified = verify_early_closeout_delivery(
        payload["export_id"], DAY, root, _include_private=True
    )
    assert verified["available"] and verified["kind"] == "early_closeout"
    assert not (rt.runtime_paths(DAY, root).run_dir / "instant_exports").exists()
    replay = client.post(path, json=body, headers=_headers())
    assert replay.status_code == 200 and replay.json()["reused"] is True
    assert replay.json()["export_id"] == payload["export_id"]
    # Unknown / old snapshot-kind route ids never read the new namespace.
    assert client.get("/dashboard/api/deliveries/snapshot/exp_" + "0" * 32 + "?date=" + DAY).status_code == 404


def test_old_instant_tab_always_routes_to_new_early_export_for_both_intents(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    client = _configure(monkeypatch, root)
    old_path = "/dashboard/api/instant-exports"
    for index, requested in enumerate((False, True)):
        response = client.post(
            old_path,
            json={
                "idempotency_key": f"old-tab-{index}",
                "snapshot_requested": requested,
                "business_date": DAY,
            },
            headers=_headers(),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["ok"] is True
        assert payload["delivery_kind"] == "early_closeout"
        assert payload["download_url"].startswith("/dashboard/api/deliveries/early/")
        assert payload["attention"] == "临时提前出表"
    run_dir = rt.runtime_paths(DAY, root).run_dir
    assert not (run_dir / "instant_exports").exists()
    assert not any(run_dir.rglob("当前结果"))
    old = client.post(
        "/dashboard/api/actions/closeout",
        json={"business_date": DAY},
        headers=_headers(),
    )
    assert old.status_code == 409
    assert old.json()["detail"]["error_code"] == "CLOSEOUT_UI_UPDATE_REQUIRED"
    assert "临时提前出表" in old.json()["detail"]["message"]


def test_api_never_reports_success_for_missing_url_or_invalid_result(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    client = _configure(monkeypatch, root)
    original = early.create_early_closeout_export

    def missing_url(**kwargs):
        result = original(**kwargs)
        result["download_url"] = ""
        return result

    monkeypatch.setattr(early, "create_early_closeout_export", missing_url)
    response = client.post(
        "/dashboard/api/early-exports",
        json={"idempotency_key": "missing-url", "early_export_requested": True},
        headers=_headers(),
    )
    assert response.status_code == 503
    assert response.json()["ok"] is False
    assert "download_url" not in response.json()

    def failure(**kwargs):
        raise early.EarlyExportError("NO_TRUSTED_SNAPSHOT", "none", status=409)

    monkeypatch.setattr(early, "create_early_closeout_export", failure)
    failed = client.post(
        "/dashboard/api/early-exports",
        json={"idempotency_key": "failure", "early_export_requested": True},
        headers=_headers(),
    )
    assert failed.status_code == 409
    assert failed.json()["ok"] is False
