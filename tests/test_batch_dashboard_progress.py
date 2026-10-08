"""Offline dashboard compatibility checks for persisted Batch jobs."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.batch_zhaoshang_adapter import CnncBatchZhaoshangAdapter, parse_progress
from app.services.dashboard_manual_ops import (
    get_progress_service_for, reconstruct_prepared_job, run_manual_reexport,
)
from app.services.legacy_zhaoshang_adapter import CrawlRequest, PreparedLegacyJob
from app.services.recovery.common import RecoveryRejected
from app.services.zhaoshang_progress_probe import ZhaoshangProgressService
from app.services.zhaoshang_job_contract import (
    classify_durable_job_backend, restore_verified_batch_job,
)

DAY = "2026-10-08"


def batch_row(*, sku="1", job_id=7):
    prepared = CnncBatchZhaoshangAdapter.prepare_jobs(
        DAY,
        [CrawlRequest("nbdeli", "115", "Deli", sku,
                      f"https://www.nbdeli.com/product/{sku}", "batch-url-v1")],
    ).jobs[0]
    return prepared, {
        "id": job_id, "task_name": prepared.task_name, "mall_key": prepared.mall_key,
        "logical_key": prepared.logical_job_key, "payload_hash": prepared.payload_sha256,
        "payload_json": json.dumps(prepared.durable_payload()),
        "remote_identity": prepared.remote_identity.durable_value(),
        "state": "RUNNING", "post_attempted": 1, "updated_at": "2026-10-08T01:00:00Z",
    }


def answer(prepared, **counts):
    return {"rspCode": "0000", "success": True,
            "batchNumber": prepared.batch_number, "mallLogo": prepared.mall_key,
            "executeNumbers": list(prepared.execute_numbers),
            "total": 1, "completed": 0, "pending": 1,
            "running": 0, "failed": 0, "pendingStore": 0, **counts}


def service(monkeypatch, response):
    calls = []

    def query(adapter, prepared, *, timeout_seconds):
        calls.append(prepared.batch_number)
        value = response(prepared)
        return value, parse_progress(value)

    monkeypatch.setattr(CnncBatchZhaoshangAdapter, "query_progress", query)

    def forbidden_legacy():
        pytest.fail("Batch progress must not construct the legacy auth adapter")

    result = ZhaoshangProgressService(
        forbidden_legacy, background_refresh=False,
        prepared_resolver=lambda row: reconstruct_prepared_job(
            Path("E:/offline") / DAY / "state.sqlite3", row),
    )
    return result, calls


@pytest.mark.parametrize("counts,classification,finished,waiting", [
    ({}, "REMOTE_ACTIVE", 0, 0),
    ({"completed": 1, "pending": 0}, "REMOTE_TERMINAL", 1, 0),
    ({"pending": 0, "pendingStore": 1}, "REMOTE_ACTIVE", 0, 1),
])
def test_durable_batch_progress_uses_read_only_exact_adapter(
    monkeypatch, counts, classification, finished, waiting
):
    prepared, row = batch_row()
    probe, calls = service(monkeypatch, lambda job: answer(job, **counts))
    status = probe.snapshot([row])["7"]
    assert status["available"] is True, status
    assert status["classification"] == classification
    assert status["progress"]["finished"] == finished
    assert status["progress"]["waiting_db"] == waiting
    assert calls == [prepared.batch_number]


def test_refresh_progress_accepts_verified_batch_but_business_posts_stay_closed(monkeypatch):
    _prepared, row = batch_row()
    monkeypatch.setattr("app.dashboard_api._load_remote_job", lambda *_: row)
    monkeypatch.setattr("app.dashboard_api.runtime_paths", lambda *_: type(
        "Paths", (), {"state_path": Path("E:/offline") / DAY / "state.sqlite3"})())
    calls = []
    monkeypatch.setattr("app.dashboard_api.refresh_job_progress",
                        lambda path, job: calls.append(job["id"]) or {"available": True})
    with TestClient(app) as client:
        token = client.get("/dashboard/api/operator-context").json()["action_token"]
        headers = {"X-Dashboard-Action-Token": token}
        refreshed = client.post("/dashboard/api/jobs/7/refresh-progress",
                                json={"business_date": DAY}, headers=headers)
        assert refreshed.status_code == 200, refreshed.text
        assert calls == [7]
        for action, body in (("re-export", {}), ("rebuild", {"confirm": True})):
            response = client.post(f"/dashboard/api/jobs/7/{action}",
                                   json={"business_date": DAY, **body}, headers=headers)
            assert response.status_code == 409
            assert response.json()["detail"]["error_code"] == "INVALID_REMOTE_STATE"


@pytest.mark.parametrize("changed", [
    {"remote_identity": ""}, {"logical_key": "wrong"}, {"payload_hash": "wrong"},
    {"task_name": "other-task"}, {"mall_key": "other-mall"},
])
def test_batch_invalid_durable_identity_never_reads_or_replays(monkeypatch, changed):
    _prepared, row = batch_row()
    row.update(changed)
    row["state"] = "SUBMIT_UNKNOWN"
    probe, calls = service(monkeypatch, lambda job: answer(job))
    for result in (probe.snapshot([row])["7"], probe.refresh(row)):
        assert result["available"] is False
        assert result["progress"] is None
    assert calls == []


@pytest.mark.parametrize("change", [
    {"rspCode": "3333"}, {"success": False}, {"success": 1}, {"success": "true"},
    {"batchNumber": "wrong"}, {"mallLogo": "wrong"}, {"executeNumbers": ["wrong"]},
    {"rspDesc": "批次号: other-batch 总任务量: 1"},
])
def test_batch_business_failure_or_identity_echo_is_not_progress(monkeypatch, change):
    _prepared, row = batch_row()
    probe, calls = service(monkeypatch, lambda job: answer(job, **change))
    result = probe.snapshot([row])["7"]
    assert result["available"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"total": 2}, {"completed": 1}, {"running": -1}, {"pending": True},
    {"pending": "1.5"}, {"completed": None},
])
def test_batch_incomplete_or_inconsistent_counts_stay_unknown(monkeypatch, change):
    _prepared, row = batch_row()
    probe, _calls = service(monkeypatch, lambda job: answer(job, **change))
    result = probe.snapshot([row])["7"]
    assert result["classification"] == "REMOTE_UNKNOWN"
    assert result["progress"] is None


def test_batch_no_success_or_identity_echo_is_compatible_with_get_contract(monkeypatch):
    _prepared, row = batch_row()

    def response(job):
        value = answer(job)
        for key in ("success", "batchNumber", "mallLogo", "executeNumbers"):
            value.pop(key)
        return value

    probe, _calls = service(monkeypatch, response)
    assert probe.snapshot([row])["7"]["classification"] == "REMOTE_ACTIVE"


def test_batch_cache_fingerprint_ignores_other_task_observation_and_rate_limit(monkeypatch):
    _old, old = batch_row(sku="1")
    new_prepared, new = batch_row(sku="2")
    probe, calls = service(monkeypatch, lambda job: answer(job))
    assert probe.refresh(old)["available"] is True
    result = probe.refresh(new)
    assert result["available"] is True
    assert result.get("rate_limited") is not True
    assert calls[-1] == new_prepared.batch_number
    assert len(calls) == 2


def test_batch_late_old_future_cannot_overwrite_new_fingerprint():
    old_prepared, old = batch_row(sku="1")
    new_prepared, new = batch_row(sku="2")
    old_started = threading.Event()
    new_started = threading.Event()
    release_old = threading.Event()
    release_new = threading.Event()
    calls = []

    def get_json(_url, params, _timeout):
        calls.append(params["batchNumber"])
        if params["batchNumber"] == old_prepared.batch_number:
            old_started.set()
            assert release_old.wait(5)
            return answer(old_prepared, completed=1, pending=0)
        new_started.set()
        assert release_new.wait(5)
        return answer(new_prepared)

    probe = ZhaoshangProgressService(
        batch_adapter_factory=lambda: CnncBatchZhaoshangAdapter(get_json=get_json),
        background_refresh=True,
    )
    try:
        probe.snapshot([old])
        assert old_started.wait(5)
        assert probe.snapshot([new])["7"]["available"] is False
        assert new_started.wait(5)
        release_old.set()
        # Join the old query, then check that its TERMINAL answer is invisible.
        probe.refresh(old)
        assert probe.snapshot([new])["7"]["available"] is False
        assert calls == [old_prepared.batch_number, new_prepared.batch_number]
        release_new.set()
        assert probe.refresh(new)["classification"] == "REMOTE_ACTIVE"
        assert len(calls) == 2
    finally:
        release_old.set()
        release_new.set()
        if probe._executor is not None:
            probe._executor.shutdown(wait=True)


@pytest.mark.parametrize("version", ["legacy-unknown", {}, [], None])
def test_unknown_or_malformed_legacy_backend_is_fail_closed(version):
    row = {"payload_json": json.dumps({"requests": [{"backend_version": version}]})}
    with pytest.raises(ValueError):
        classify_durable_job_backend(row)


@pytest.mark.parametrize("purpose", [
    "price-audit", "customer-prewarm", "legacy-step1-manual", "step3-no-push",
])
def test_verified_batch_restore_uses_explicit_contract_not_request_version(purpose):
    prepared = CnncBatchZhaoshangAdapter.prepare_jobs(
        DAY, [CrawlRequest("nbdeli", "115", "Deli", "1",
                           "https://www.nbdeli.com/product/1", "legacy-v1")],
        purpose=purpose,
    ).jobs[0]
    row = {"payload_json": prepared.durable_payload(),
           "logical_key": prepared.logical_job_key, "payload_hash": prepared.payload_sha256,
           "mall_key": prepared.mall_key, "task_name": prepared.task_name,
           "remote_identity": prepared.remote_identity.durable_value()}
    assert classify_durable_job_backend(row) == "batch"
    assert restore_verified_batch_job(row, business_date=DAY) == prepared


def test_batch_progress_service_state_binding_rejects_wrong_day(monkeypatch, tmp_path):
    _prepared, row = batch_row()
    _probe, calls = service(monkeypatch, lambda job: answer(job))
    bound = get_progress_service_for(tmp_path / "2026-10-07" / "state.sqlite3")
    try:
        result = bound.refresh(row)
        assert result["available"] is False
        assert calls == []
    finally:
        if bound._executor is not None:
            bound._executor.shutdown(wait=True)


def test_nested_description_identity_conflict_is_not_progress(monkeypatch):
    _prepared, row = batch_row()
    probe, _calls = service(monkeypatch, lambda job: answer(job, data={
        "rspDesc": "batchNumber: other-batch"}))
    assert probe.snapshot([row])["7"]["available"] is False


def test_conflicting_counter_alias_cannot_hide_behind_first_value(monkeypatch):
    _prepared, row = batch_row()
    probe, _calls = service(monkeypatch, lambda job: answer(job, data={"totalCount": 9}))
    status = probe.snapshot([row])["7"]
    assert status["classification"] == "REMOTE_UNKNOWN"
    assert status["progress"] is None


def test_batch_payload_with_legacy_shaped_identity_cannot_enter_reexport_core(monkeypatch, tmp_path):
    _prepared, row = batch_row()
    row.update(remote_identity="nbdeli|1|RW-1", run_id=1)
    path = tmp_path / "state.sqlite3"
    path.touch()
    monkeypatch.setattr("app.services.dashboard_manual_ops.DailyAuditStore", lambda *_: SimpleNamespace(
        get_remote_job=lambda *_: row, get_run=lambda *_: {"id": 1}))
    forwarded = []
    monkeypatch.setattr("app.services.dashboard_manual_ops._existing_remote_harvest_core",
                        lambda **kwargs: forwarded.append(kwargs) or {"remote_calls": 0})
    result = run_manual_reexport(
        state_path=path, lock_path=tmp_path / "lock", business_date=DAY,
        remote_job_id=7, remote_identity=row["remote_identity"], adapter=object(),
        progress_lookup=lambda *_: "REMOTE_ACTIVE",
    )
    assert result["outcome"] == "REEXPORT_REJECTED"
    assert result["error_code"] == "INVALID_REMOTE_STATE"
    assert forwarded == []


def test_real_batch_get_path_has_no_auth_sql_or_business_write(monkeypatch):
    from app.services import legacy_zhaoshang_adapter
    from app.services.batch_sql_result_adapter import BatchSqlResultAdapter

    prepared, row = batch_row()
    calls = []

    def forbidden(*_args, **_kwargs):
        pytest.fail("Batch progress crossed the auth/SQL/business-write boundary")

    monkeypatch.setattr(legacy_zhaoshang_adapter, "AuthManager", forbidden)
    monkeypatch.setattr(legacy_zhaoshang_adapter.CnncLegacyZhaoshangAdapter, "__init__", forbidden)
    monkeypatch.setattr(CnncBatchZhaoshangAdapter, "submit", forbidden)
    monkeypatch.setattr(CnncBatchZhaoshangAdapter, "reconcile_unknown", forbidden)
    monkeypatch.setattr(BatchSqlResultAdapter, "__init__", forbidden)

    def get_json(url, params, timeout_seconds):
        calls.append((url, params, timeout_seconds))
        return 200, answer(prepared)

    probe = ZhaoshangProgressService(
        batch_adapter_factory=lambda: CnncBatchZhaoshangAdapter(get_json=get_json, post_json=forbidden),
        background_refresh=False,
    )
    status = probe.snapshot([row])["7"]
    assert status["available"] is True
    assert len(calls) == 1
    assert calls[0][1] == {"batchNumber": prepared.batch_number}


def test_missing_legacy_version_keeps_api_backend_gate_without_reconstruction(monkeypatch):
    row = {"id": 7, "task_name": "legacy-task", "mall_key": "nbdeli",
           "remote_identity": "nbdeli|1|RW-1", "state": "RUNNING",
           "payload_json": json.dumps({"requests": [{
               "mall_key": "nbdeli", "mall_source_id": "115", "mall_name": "Deli",
               "sku_id": "1", "url": "https://www.nbdeli.com/product/1"}]})}
    assert classify_durable_job_backend(row) == "legacy"
    monkeypatch.setattr("app.dashboard_api._load_remote_job", lambda *_: row)
    monkeypatch.setattr("app.dashboard_api.get_action_runner", lambda: SimpleNamespace(
        start=lambda **_: SimpleNamespace(action_id="legacy", status="RUNNING")))
    with TestClient(app) as client:
        token = client.get("/dashboard/api/operator-context").json()["action_token"]
        response = client.post("/dashboard/api/jobs/7/re-export", json={"business_date": DAY},
                               headers={"X-Dashboard-Action-Token": token})
        assert response.status_code == 202, response.text


@pytest.mark.parametrize("complete", [True, False])
def test_real_legacy_reconstruction_requires_backend_version(monkeypatch, tmp_path, complete):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Local legacy preparation must not refresh auth or access the network")

    monkeypatch.setattr("app.services.legacy_zhaoshang_adapter.AuthManager", forbidden)
    monkeypatch.setattr("httpx.Client", forbidden)
    run_dir = tmp_path / DAY
    run_dir.mkdir()
    batch_state = run_dir / "BATCH_STATE.md"
    batch_state.touch()
    request = {
        "mall_key": "nbdeli", "mall_source_id": "115", "mall_name": "Deli",
        "sku_id": "1", "url": "https://www.nbdeli.com/product/1",
    }
    if complete:
        request["backend_version"] = "legacy-v1"
    row = {"task_name": "legacy-task", "mall_key": "nbdeli",
           "input_path": str(run_dir / "input.xlsx"),
           "result_path": str(run_dir / "result.xlsx"),
           "payload_json": json.dumps({"requests": [request], "batch_state": str(batch_state)})}
    if complete:
        prepared = reconstruct_prepared_job(run_dir / "state.sqlite3", row)
        assert isinstance(prepared, PreparedLegacyJob)
        assert prepared.business_date == DAY
        assert prepared.requests == (CrawlRequest(**request),)
        assert prepared.template_path.is_file()
    else:
        with pytest.raises(RecoveryRejected, match="durable legacy payload cannot be reconstructed"):
            reconstruct_prepared_job(run_dir / "state.sqlite3", row)
        assert not Path(row["input_path"]).exists()


@pytest.mark.parametrize("change", [
    {"taskName": "wrong-task"}, {"task_name": "wrong-task"},
    {"executeNumber": "wrong-execution"}, {"execute_number": "wrong-execution"},
])
def test_additional_present_identity_echoes_are_exact(monkeypatch, change):
    _prepared, row = batch_row()
    probe, _calls = service(monkeypatch, lambda job: answer(job, **change))
    assert probe.snapshot([row])["7"]["available"] is False


def test_code_alias_without_explicit_rspcode_does_not_prove_success(monkeypatch):
    _prepared, row = batch_row()

    def response(job):
        value = answer(job, code="0000")
        value.pop("rspCode")
        return value

    probe, _calls = service(monkeypatch, response)
    assert probe.snapshot([row])["7"]["available"] is False
