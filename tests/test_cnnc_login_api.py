"""A2 Dashboard endpoints are thin guarded adapters over the login coordinator."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import app
from app.services.cnnc_login_coordinator import LoginCoordinator
from app import dashboard_api


def _headers():
    return {"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN}


def _dead_published_coordinator(tmp_path, monkeypatch, *, scope: str):
    monkeypatch.setattr(dashboard_api, "_cnnc_current_credential_version", lambda: "cred-v1")
    from scripts import cnnc_auth_refresh as refresh

    monkeypatch.setattr(refresh, "LOGIN_RECOVERY_LOCK_PATH", tmp_path / "maintenance.lock")
    launches = []
    coord = LoginCoordinator(
        tmp_path / "coord", liveness_probe=lambda _task: False,
        launcher=lambda spec: launches.append(spec) or {}, scope_key=scope,
    )
    monkeypatch.setattr(dashboard_api, "_get_login_coordinator", lambda: coord)
    coord.start_or_attach(
        origin="seed", idempotency_key="seed", credential_version_at_start="cred-v1"
    )
    spec = launches[0]
    owner = {
        "attempt_id": spec.attempt_id,
        "generation": spec.generation,
        "lease_id": spec.lease_id,
    }
    coord.attach_worker(**owner, pid=1000, process_create_time=1.0)
    coord.transition(**owner, to_state="WAITING_USER")
    coord.transition(**owner, to_state="VERIFYING")
    coord.begin_commit(**owner, expected_credential_version="cred-v1")
    coord.mark_state_published(**owner, published_version="cred-v2")
    return coord, launches, spec


def test_get_auth_status_is_read_only_and_reports_safe_task_view(monkeypatch, tmp_path):
    from scripts import cnnc_auth_core as core

    class StatusProvider:
        def get_status(self):
            return {"status": "CNNC_AUTH_OK", "login_required": False}

    monkeypatch.setattr(core, "CnncAuthProvider", StatusProvider)
    launches = []
    coord = LoginCoordinator(
        tmp_path / "coord", liveness_probe=lambda _t: False,
        launcher=lambda spec: launches.append(spec) or {}, scope_key="api-read",
    )
    monkeypatch.setattr(dashboard_api, "_get_login_coordinator", lambda: coord)
    client = TestClient(app)
    first = client.get("/dashboard/api/cnnc-auth/status")
    assert first.status_code == 200
    assert first.json()["login_task"]["task"] is None
    assert not coord.state_path.exists()
    assert launches == []


def test_login_post_guard_and_same_task_double_click_never_duplicates(monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard_api, "_cnnc_current_credential_version", lambda: "cred-v1")
    from scripts import cnnc_auth_refresh as refresh

    monkeypatch.setattr(refresh, "LOGIN_RECOVERY_LOCK_PATH", tmp_path / "maintenance.lock")
    launches = []
    live = set()

    def launch(spec):
        launches.append(spec)
        live.add((spec.attempt_id, spec.generation))
        return {}

    coord = LoginCoordinator(
        tmp_path / "coord",
        liveness_probe=lambda t: (t["attempt_id"], t["generation"]) in live,
        launcher=launch, scope_key="api-click",
    )
    monkeypatch.setattr(dashboard_api, "_get_login_coordinator", lambda: coord)
    client = TestClient(app)
    assert client.post("/dashboard/api/cnnc-auth/login", json={}).status_code == 403
    r1 = client.post("/dashboard/api/cnnc-auth/login", headers=_headers(), json={"idempotency_key": "click-1"})
    r2 = client.post("/dashboard/api/cnnc-auth/login", headers=_headers(), json={"idempotency_key": "click-2"})
    assert r1.status_code == 202 and r2.status_code == 202
    assert r1.json()["started"] is True and r2.json()["started"] is True
    assert r1.json()["attempt_id"] == r2.json()["attempt_id"]
    assert r1.json()["generation"] == r2.json()["generation"] == 1
    assert len(launches) == 1
    # Extra fields / arbitrary scripts / arbitrary dates are rejected by Pydantic.
    bad = client.post("/dashboard/api/cnnc-auth/login", headers=_headers(), json={"path": "C:/x"})
    assert bad.status_code == 422


def test_restart_requires_exact_generation_and_idempotency_key(monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard_api, "_cnnc_current_credential_version", lambda: "cred-v1")
    from scripts import cnnc_auth_refresh as refresh

    monkeypatch.setattr(refresh, "LOGIN_RECOVERY_LOCK_PATH", tmp_path / "maintenance.lock")
    launches = []
    live = set()

    def launch(spec):
        launches.append(spec)
        live.add((spec.attempt_id, spec.generation))
        return {}

    coord = LoginCoordinator(
        tmp_path / "coord",
        liveness_probe=lambda t: (t["attempt_id"], t["generation"]) in live,
        launcher=launch, scope_key="api-restart",
    )
    monkeypatch.setattr(dashboard_api, "_get_login_coordinator", lambda: coord)
    client = TestClient(app)
    first = client.post("/dashboard/api/cnnc-auth/login", headers=_headers()).json()
    spec = launches[0]
    coord.attach_worker(
        attempt_id=spec.attempt_id, generation=spec.generation,
        lease_id=spec.lease_id, pid=1000, process_create_time=1.0,
    )
    coord.transition(
        attempt_id=spec.attempt_id, generation=spec.generation,
        lease_id=spec.lease_id, to_state="WAITING_USER",
    )
    bad = client.post(
        "/dashboard/api/cnnc-auth/login/restart", headers=_headers(),
        json={"attempt_id": first["attempt_id"], "generation": first["generation"]},
    )
    assert bad.status_code == 422
    pending = client.post(
        "/dashboard/api/cnnc-auth/login/restart", headers=_headers(),
        json={"attempt_id": first["attempt_id"], "generation": first["generation"], "idempotency_key": "r1"},
    )
    assert pending.status_code == 202
    assert pending.json()["restart_pending"] is True
    assert len(launches) == 1
    coord.acknowledge_cancel(
        attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id
    )
    created = client.post(
        "/dashboard/api/cnnc-auth/login/restart", headers=_headers(),
        json={"attempt_id": first["attempt_id"], "generation": first["generation"], "idempotency_key": "r1"},
    )
    assert created.status_code == 202
    assert created.json()["created"] is True
    assert created.json()["generation"] == 2
    assert len(launches) == 2


def test_foreground_endpoint_is_post_only_and_stale_generation_rejected(monkeypatch, tmp_path):
    from scripts import cnnc_auth_refresh as refresh

    monkeypatch.setattr(refresh, "LOGIN_RECOVERY_LOCK_PATH", tmp_path / "maintenance.lock")
    coord = LoginCoordinator(
        tmp_path / "coord", liveness_probe=lambda _t: False,
        launcher=lambda _spec: {}, scope_key="api-fg",
    )
    monkeypatch.setattr(dashboard_api, "_get_login_coordinator", lambda: coord)
    client = TestClient(app)
    assert client.get("/dashboard/api/cnnc-auth/login/foreground").status_code == 405
    stale = client.post(
        "/dashboard/api/cnnc-auth/login/foreground", headers=_headers(),
        json={"attempt_id": "nonexistent-attempt", "generation": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["error_code"] == "STALE_LOGIN_TASK"


def test_manual_post_reconciles_dead_published_task_without_new_browser(
    monkeypatch, tmp_path
):
    coord, launches, spec = _dead_published_coordinator(
        tmp_path, monkeypatch, scope="api-reconcile-success"
    )
    checked = []

    def evidence(binding):
        checked.append(dict(binding))
        return binding["published_version"] == "cred-v2"

    monkeypatch.setattr(dashboard_api, "_login_sync_evidence", evidence)
    response = TestClient(app).post(
        "/dashboard/api/cnnc-auth/login",
        headers=_headers(),
        json={"idempotency_key": "manual-verify"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reconciled"] is True
    assert body["task"]["state"] == "SUCCEEDED"
    assert body["started"] is False
    assert checked == [
        {
            "attempt_id": spec.attempt_id,
            "generation": spec.generation,
            "scope_key": "api-reconcile-success",
            "published_version": "cred-v2",
        }
    ]
    assert len(launches) == 1
    assert coord.read_view()["task"]["attempt_id"] == spec.attempt_id
    assert coord.read_view()["task"]["state"] == "SUCCEEDED"


def test_get_auth_status_never_reconciles_or_mutates_dead_task(monkeypatch, tmp_path):
    from scripts import cnnc_auth_core as core
    from app.services.cnnc_login_reminder import LoginReminderCoordinator

    coord, launches, _spec = _dead_published_coordinator(
        tmp_path, monkeypatch, scope="api-get-readonly"
    )
    checked = []
    monkeypatch.setattr(
        dashboard_api, "_login_sync_evidence",
        lambda binding: checked.append(binding) or True,
    )
    monkeypatch.setattr(
        dashboard_api, "_get_login_reminder_coordinator",
        lambda: LoginReminderCoordinator(tmp_path / "reminders", scope_key="api-get-readonly"),
    )

    class StatusProvider:
        def get_status(self):
            return {"status": "CNNC_AUTH_OK", "login_required": False}

    monkeypatch.setattr(core, "CnncAuthProvider", StatusProvider)
    before = coord.state_path.read_bytes()
    response = TestClient(app).get("/dashboard/api/cnnc-auth/status")
    assert response.status_code == 200
    assert response.json()["login_task"]["task"]["state"] == "COMMITTING"
    assert checked == []
    assert len(launches) == 1
    assert coord.state_path.read_bytes() == before


def test_manual_sync_evidence_requires_exact_curl_content_and_current_version(
    monkeypatch, tmp_path
):
    import json
    from scripts import cnnc_auth_core as core

    old_token = "AT-20261221-oldloop0123456789abc"
    new_token = "AT-20261221-newloop0123456789xyz"
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "schema": 1, "state_version": "state-old", "access_token": old_token,
        "last_status": core.CnncAuthStatus.OK,
    }), encoding="utf-8")
    curls = [tmp_path / "one.curl", tmp_path / "two.curl"]
    for index, curl in enumerate(curls, 1):
        curl.write_text(
            "curl 'https://example.test/query%d' -H 'access-token: %s'" % (index, old_token),
            encoding="utf-8",
        )
    original_provider = core.CnncAuthProvider

    def provider_factory(*_args, **_kwargs):
        return original_provider(
            state_path=state_path, ledger_path=tmp_path / "ledger.jsonl",
            curl_files=tuple(curls), verify_func=lambda _token, **_kw: True,
            prewarm_pause_path=None,
        )

    monkeypatch.setattr(core, "CnncAuthProvider", provider_factory)
    provider = provider_factory()
    evidence_task = {
        "attempt_id": "manual-api-test-attempt",
        "generation": 1,
        "scope_key": "manual-api-test-scope",
    }
    provider.publish_manual_token(
        new_token, source="synthetic-test", evidence_task=evidence_task
    )
    version = provider.current_credential_version()
    binding = {**evidence_task, "published_version": version}
    assert dashboard_api._login_sync_evidence(binding) is True
    with monkeypatch.context() as no_publish_reader:
        no_publish_reader.setattr(
            type(provider),
            "curl_sync_digests_for_publish",
            lambda _self, *_args, **_kwargs: {},
        )
        assert dashboard_api._login_sync_evidence(binding) is False
    assert dashboard_api._login_sync_evidence(
        {**binding, "scope_key": "different-scope"}
    ) is False
    original_one = curls[0].read_bytes()
    curls[0].write_text(
        original_one.decode("utf-8").replace(
            "https://example.test/query1", "https://example.invalid/query1"
        ),
        encoding="utf-8",
    )
    assert new_token in curls[0].read_text(encoding="utf-8")
    assert dashboard_api._login_sync_evidence(binding) is False
    curls[0].write_bytes(original_one)
    original_two = curls[1].read_bytes()
    curls[1].unlink()
    assert dashboard_api._login_sync_evidence(binding) is False
    curls[1].write_bytes(original_two)
    assert dashboard_api._login_sync_evidence(binding) is True
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["state_version"] = "state-newer"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert dashboard_api._login_sync_evidence(binding) is False
