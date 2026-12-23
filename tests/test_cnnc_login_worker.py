"""A2 offline worker integration with a synthetic browser child.

The fake browser only prints fixed markers and a synthetic AT-shaped token.  It
does not open Chrome or access any network.
"""

from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from app.services.cnnc_login_coordinator import LoginCoordinator, StaleLoginTask
from app.services.daily_audit_store import ProcessLock
from scripts import cnnc_auth_core as core
from scripts.cnnc_auth_login_worker import run_login_worker


TOKEN = "AT-20261221-workertest0123456789"
OLD = "AT-20261221-oldstate0123456789"


def _fake_browser(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                "import pathlib, sys, time, os, threading",
                "def focus():",
                "    parts = os.read(0, 128).decode().split()",
                "    if parts == ['FOCUS', '1']: print('FOCUS_RESULT 1 OK', flush=True)",
                "threading.Thread(target=focus, daemon=True).start()",
                "signal = pathlib.Path(sys.argv[1])",
                "token = sys.argv[2]",
                "print('LOGIN_WINDOW_READY', flush=True)",
                "deadline = time.time() + 15",
                "while time.time() < deadline and not signal.exists():",
                "    time.sleep(0.03)",
                "if not signal.exists():",
                "    raise SystemExit(3)",
                "print('LOGIN_OK', flush=True)",
                "print('AT=' + token, flush=True)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _seed_state(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "state_version": "state-old",
                "access_token": OLD,
                "obtained_at": "2026-12-21T01:00:00+00:00",
                "last_refresh_at": "2026-12-21T01:00:00+00:00",
                "last_status": core.CnncAuthStatus.OK,
            }
        ),
        encoding="utf-8",
    )


def _wait_for(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.03)
    return False


class WorkerHarness:
    def __init__(
        self,
        tmp_path: Path,
        *,
        partial: bool = False,
        curl_count: int = 1,
        provider_hook=None,
        scope_key: str = "worker-test",
    ):
        self.tmp = tmp_path
        self.signal = tmp_path / "user-completed.flag"
        self.state_path = tmp_path / "cnnc_auth_state.json"
        self.curls = [tmp_path / f"query-{index}.curl" for index in range(1, curl_count + 1)]
        self.curl = self.curls[0]
        _seed_state(self.state_path)
        for index, path in enumerate(self.curls, 1):
            path.write_text(
                "curl 'https://example.test/query%d' -H 'access-token: %s'" % (index, OLD),
                encoding="utf-8",
            )
        self.partial = partial
        self.provider_hook = provider_hook
        self.scope_key = scope_key
        self.spec = None
        self.thread = None
        self.result = None
        self.holder = self
        self.launches = []
        self.coord = LoginCoordinator(
            tmp_path / "coord", scope_key=scope_key,
            launcher=self._launch,
            liveness_probe=lambda task: bool(
                self.thread and self.thread.is_alive() and self.spec
                and task.get("attempt_id") == self.spec.attempt_id
                and task.get("generation") == self.spec.generation
            ),
        )

    def _launch(self, spec):
        self.spec = spec
        self.launches.append(spec)
        self.thread = threading.Thread(target=self._run, name="fake-login-worker", daemon=True)
        self.thread.start()
        return {}

    def _run(self):
        script = _fake_browser(self.tmp / "fake_browser.py")
        provider = core.CnncAuthProvider(
            state_path=self.state_path,
            ledger_path=self.tmp / "ledger.jsonl",
            curl_files=tuple(self.curls),
            verify_func=lambda _token, **_kwargs: True,
            prewarm_pause_path=None,
        )
        if self.provider_hook is not None:
            self.provider_hook(provider, self)
        if self.partial:
            def failed_sync(_token):
                raise core.CnncAuthError(core.CnncAuthStatus.CURL_SYNC_FAILED, "synthetic sync failure")
            provider.sync_curl_files = failed_sync
        self.result = run_login_worker(
            self.spec,
            coordinator=self.coord,
            state_path=self.state_path,
            ledger_path=self.tmp / "ledger.jsonl",
            browser_argv=[sys.executable, "-u", str(script), str(self.signal), TOKEN],
            maintenance_lock_path=self.tmp / "maintenance.lock",
            provider_factory=lambda: provider,
            heartbeat_interval=0.1,
            poll_interval=0.02,
            startup_budget=5,
            user_wait_seconds=10,
            lock_wait_seconds=3,
        )


def test_fake_worker_success_roundtrip_publishes_and_keeps_old_window_untouched(tmp_path):
    h = WorkerHarness(tmp_path)
    started = h.coord.start_or_attach(
        origin="dashboard", idempotency_key="click", credential_version_at_start="state-old"
    )
    assert started["task"]["state"] == "STARTING"
    assert _wait_for(lambda: (h.coord.read_view()["task"] or {}).get("state") == "WAITING_USER")
    waiting = h.coord.read_view()["task"]
    assert waiting["attempt_id"] == h.spec.attempt_id
    assert waiting["foreground_requested_seq"] == 0
    h.coord.start_or_attach(origin="second-tab", credential_version_at_start="state-old")
    assert h.coord.read_view()["task"]["foreground_requested_seq"] == 1
    assert _wait_for(lambda: h.coord.read_view()["task"]["foreground_result"] == "FOREGROUNDED")
    assert h.thread.is_alive()
    # Synthetic user completes login outside every dashboard call.
    h.signal.write_text("done", encoding="utf-8")
    h.thread.join(timeout=8)
    assert not h.thread.is_alive()
    assert h.result == 0
    final = h.coord.read_view()["task"]
    assert final["state"] == "SUCCEEDED"
    assert final["state_published"] is True
    assert final["sync_status"] == "SYNCED"
    state = json.loads(h.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN
    assert state["source"] == "manual-portal-worker"
    assert TOKEN in h.curl.read_text(encoding="utf-8")
    metadata = h.coord.state_path.read_text(encoding="utf-8")
    assert TOKEN not in metadata and OLD not in metadata


def test_worker_reports_partial_when_state_written_then_sync_fails(tmp_path):
    h = WorkerHarness(tmp_path, partial=True)
    h.coord.start_or_attach(
        origin="dashboard", idempotency_key="click-partial", credential_version_at_start="state-old"
    )
    assert _wait_for(lambda: (h.coord.read_view()["task"] or {}).get("state") == "WAITING_USER")
    h.signal.write_text("done", encoding="utf-8")
    h.thread.join(timeout=8)
    assert h.result == 4
    final = h.coord.read_view()["task"]
    assert final["state"] == "PARTIAL"
    assert final["state_published"] is True
    assert final["sync_status"] == "FAILED"
    assert final["result_category"] == "STATE_WRITTEN_CURL_SYNC_FAILED"
    state = json.loads(h.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN
    assert OLD in h.curl.read_text(encoding="utf-8")
    # No automatic retry: ordinary click returns needs_reconcile.
    again = h.coord.start_or_attach(origin="dashboard", credential_version_at_start="state-old")
    assert again["needs_reconcile"] is True
    assert again["task"]["attempt_id"] == h.spec.attempt_id


def test_live_worker_cancel_acknowledges_before_replacement(tmp_path):
    h = WorkerHarness(tmp_path)
    h.coord.start_or_attach(
        origin="dashboard", idempotency_key="click-cancel", credential_version_at_start="state-old"
    )
    assert _wait_for(lambda: (h.coord.read_view()["task"] or {}).get("state") == "WAITING_USER")
    pending = h.coord.restart(
        attempt_id=h.spec.attempt_id, generation=h.spec.generation,
        idempotency_key="explicit-restart",
    )
    assert pending["restart_pending"] is True
    h.thread.join(timeout=8)
    assert not h.thread.is_alive()
    assert h.result == 130
    cancelled = h.coord.read_view()["task"]
    assert cancelled["state"] == "CANCELLED"
    assert cancelled["result_category"] == "CANCELLED_BY_RESTART"
    # No publication happened for the cancelled generation.
    state = json.loads(h.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == OLD
    assert h.coord.restart(
        attempt_id=h.spec.attempt_id, generation=h.spec.generation,
        idempotency_key="explicit-restart",
    )["task"]["generation"] == 2


def test_absent_curl_is_partial_even_when_provider_does_not_raise(tmp_path):
    h = WorkerHarness(tmp_path)
    h.curl.unlink()
    h.coord.start_or_attach(origin="dashboard", credential_version_at_start="state-old")
    assert _wait_for(lambda: h.coord.read_view()["task"]["state"] == "WAITING_USER")
    h.signal.touch()
    h.thread.join(10)
    assert h.result == 4
    assert h.coord.read_view()["task"]["state"] == "PARTIAL"


def test_worker_partial_when_any_curl_content_differs_even_if_new_token_present(tmp_path):
    def tamper_after_sync(provider, harness):
        original_sync = provider.sync_curl_files

        def sync_then_tamper(token):
            result = original_sync(token)
            text = harness.curls[1].read_text(encoding="utf-8")
            assert token in text
            harness.curls[1].write_text(
                text.replace("https://example.test/query2", "https://example.test/tampered"),
                encoding="utf-8",
            )
            return result

        provider.sync_curl_files = sync_then_tamper

    h = WorkerHarness(tmp_path, curl_count=2, provider_hook=tamper_after_sync)
    h.coord.start_or_attach(
        origin="dashboard", idempotency_key="click-content",
        credential_version_at_start="state-old",
    )
    assert _wait_for(lambda: (h.coord.read_view()["task"] or {}).get("state") == "WAITING_USER")
    h.signal.write_text("done", encoding="utf-8")
    h.thread.join(timeout=8)
    assert h.result == 4
    final = h.coord.read_view()["task"]
    assert final["state"] == "PARTIAL"
    assert final["state_published"] is True
    assert final["sync_status"] == "FAILED"
    assert final["result_category"] == "STATE_WRITTEN_CURL_SYNC_FAILED"
    # The untouched expected file still has the new credential; the altered
    # file is sufficient to forbid reporting full sync success.
    assert TOKEN in h.curls[0].read_text(encoding="utf-8")
    assert TOKEN in h.curls[1].read_text(encoding="utf-8")


def test_worker_never_reports_success_if_state_version_changes_after_publish(tmp_path):
    def supersede_after_publish(provider, harness):
        original_publish = provider.publish_manual_token

        def publish_then_supersede(*args, **kwargs):
            result = original_publish(*args, **kwargs)
            state = json.loads(harness.state_path.read_text(encoding="utf-8"))
            state["state_version"] = "state-newer-writer"
            harness.state_path.write_text(json.dumps(state), encoding="utf-8")
            return result

        provider.publish_manual_token = publish_then_supersede

    h = WorkerHarness(tmp_path, provider_hook=supersede_after_publish)
    h.coord.start_or_attach(
        origin="dashboard", idempotency_key="click-version",
        credential_version_at_start="state-old",
    )
    assert _wait_for(lambda: (h.coord.read_view()["task"] or {}).get("state") == "WAITING_USER")
    h.signal.write_text("done", encoding="utf-8")
    h.thread.join(timeout=8)
    assert h.result == 5
    final = h.coord.read_view()["task"]
    assert final["state"] not in {"SUCCEEDED", "PARTIAL"}
    # The credential was published by this generation but a newer version
    # superseded it before completion.  Do not falsely close the task or
    # overwrite the later state; leave it for explicit reconciliation.
    assert final["state"] == "COMMITTING"
    assert final["state_published"] is True
    assert final["sync_status"] != "SYNCED"
    h.coord.reconcile_before_manual_login(lambda _version: False)
    assert h.coord.read_view()["task"]["state"] == "PARTIAL"
    again = h.coord.start_or_attach(
        origin="dashboard", idempotency_key="click-version-again",
        credential_version_at_start="state-newer-writer",
    )
    assert again["needs_reconcile"] is True
    assert again["task"]["generation"] == 1


def _template(index: int, token: str = OLD, host: str = "example.test") -> bytes:
    return (
        "curl 'https://%s/query%d' -H 'access-token: %s'"
        % (host, index, token)
    ).encode("utf-8")


def _start_and_finish_worker(h: WorkerHarness, *, key: str = "click") -> dict:
    # Synthetic user completion is ready up front; these result-path tests do
    # not depend on polling the intermediate WAITING_USER view under load.
    h.signal.write_text("done", encoding="utf-8")
    started = h.coord.start_or_attach(
        origin="dashboard",
        idempotency_key=key,
        credential_version_at_start="state-old",
    )
    assert started["created"] is True
    h.thread.join(timeout=8)
    assert not h.thread.is_alive()
    return h.coord.read_view()["task"]


def _worker_observation(h: WorkerHarness, final: dict) -> dict:
    return {
        "exit": h.result,
        "state": final.get("state"),
        "sync_status": final.get("sync_status"),
        "state_published": final.get("state_published"),
        "launch_count": len(h.launches),
    }


def _install_temp_provider(
    monkeypatch, *, state_path: Path, curls: list[Path], ledger_path: Path
) -> None:
    original_provider = core.CnncAuthProvider

    def factory(*_args, **_kwargs):
        return original_provider(
            state_path=state_path,
            ledger_path=ledger_path,
            curl_files=tuple(curls),
            verify_func=lambda _token, **_kw: True,
            prewarm_pause_path=None,
        )

    monkeypatch.setattr(core, "CnncAuthProvider", factory)


def _install_dashboard(monkeypatch, tmp_path: Path, coord, *, scope: str):
    from app import dashboard_api
    from app.services.cnnc_login_reminder import LoginReminderCoordinator
    from scripts import cnnc_auth_refresh as refresh
    from types import SimpleNamespace

    monkeypatch.setattr(
        refresh, "LOGIN_RECOVERY_LOCK_PATH", tmp_path / "maintenance.lock"
    )
    monkeypatch.setattr(
        dashboard_api,
        "runtime_paths",
        lambda *_args, **_kwargs: SimpleNamespace(run_dir=tmp_path / "dashboard-runtime"),
    )
    monkeypatch.setattr(
        dashboard_api, "_CNNC_RECOVERY_RESULT_PATH", tmp_path / "missing-recovery.json"
    )
    monkeypatch.setattr(
        dashboard_api, "_CURL_REFRESH_RESULT_PATH", tmp_path / "missing-curl-refresh.json"
    )
    monkeypatch.setattr(dashboard_api, "_get_login_coordinator", lambda: coord)
    monkeypatch.setattr(
        dashboard_api,
        "_get_login_reminder_coordinator",
        lambda: LoginReminderCoordinator(tmp_path / "reminders", scope_key=scope),
    )
    return dashboard_api


def _dead_worker_before_sync_result(
    tmp_path, *, scope_key: str = "worker-test", curl_count: int = 2
):
    h = WorkerHarness(tmp_path, curl_count=curl_count, scope_key=scope_key)

    def lose_before_sync_result(**_kwargs):
        raise StaleLoginTask("simulated process loss before recording sync result")

    h.coord.record_sync_result = lose_before_sync_result
    final = _start_and_finish_worker(h, key="r1a-dead-published")
    assert h.result == 5
    assert final["state"] == "COMMITTING"
    assert final["state_published"] is True
    assert final["sync_status"] == "PENDING"
    assert len(h.launches) == 1
    evidence_path = h.state_path.with_name(
        h.state_path.name + ".curl_sync_evidence.json"
    )
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["task"] == {
        "attempt_id": h.spec.attempt_id,
        "generation": h.spec.generation,
        "scope_key": scope_key,
    }
    return h, evidence_path, evidence


def _write_evidence(path: Path, payload: dict) -> bytes:
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.write_bytes(data)
    return data


def _recovery_client(
    monkeypatch,
    tmp_path: Path,
    h: WorkerHarness,
    *,
    scope_key: str = "worker-test",
    liveness_probe=None,
    provider_hook=None,
):
    new_launches = []
    restarted = LoginCoordinator(
        tmp_path / "coord",
        scope_key=scope_key,
        launcher=lambda spec: new_launches.append(spec) or {},
        liveness_probe=liveness_probe or (lambda _task: False),
    )
    _install_temp_provider(
        monkeypatch,
        state_path=h.state_path,
        curls=h.curls,
        ledger_path=tmp_path / "ledger.jsonl",
    )
    if provider_hook is not None:
        previous_factory = core.CnncAuthProvider

        def hooked_factory(*args, **kwargs):
            provider = previous_factory(*args, **kwargs)
            provider_hook(provider)
            return provider

        monkeypatch.setattr(core, "CnncAuthProvider", hooked_factory)
    dashboard_api = _install_dashboard(
        monkeypatch, tmp_path, restarted, scope="r1a-recovery"
    )
    from fastapi.testclient import TestClient
    from app.main import app

    return restarted, new_launches, dashboard_api, TestClient(app)


def _replace_with_new_attempt(coord, *, origin: str, credential_version: str) -> dict:
    with coord._lock():
        doc = coord._load_locked()
        previous = doc["current"]
        coord._push_history(doc, dict(previous))
        new_task = coord._new_attempt(
            previous,
            origin=origin,
            idempotency_digest=None,
            credential_version_at_start=credential_version,
        )
        doc["current"] = new_task
        coord._bump(doc, new_task)
        coord._save_locked(doc)
        return dict(new_task)


def _assert_recovery_rejected(
    *,
    client,
    dashboard_api,
    restarted: LoginCoordinator,
    new_launches: list,
    h: WorkerHarness,
    evidence_path: Path,
    key: str,
) -> None:
    headers = {"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN}
    original_task = json.loads(h.coord.state_path.read_text(encoding="utf-8"))["current"]
    tracked = [h.state_path, restarted.state_path, *h.curls, evidence_path]
    before_get = {
        path: path.read_bytes() if path.exists() else None for path in tracked
    }
    get_response = client.get("/dashboard/api/cnnc-auth/status", headers=headers)
    assert get_response.status_code == 200
    assert restarted.read_view()["task"]["state"] == "COMMITTING"
    assert {
        path: path.read_bytes() if path.exists() else None for path in tracked
    } == before_get
    assert new_launches == []
    auth_before_post = h.state_path.read_bytes()
    curls_before_post = {path: path.read_bytes() for path in h.curls}
    evidence_before_post = evidence_path.read_bytes()

    response = client.post(
        "/dashboard/api/cnnc-auth/login",
        headers=headers,
        json={"idempotency_key": key},
    )
    body = response.json()
    persisted = json.loads(
        restarted.state_path.read_text(encoding="utf-8")
    )["current"]
    assert response.status_code == 409
    assert body.get("error_code") == "LOGIN_RECONCILE_REQUIRED"
    assert body.get("reconciled") is None
    assert body.get("started") is False
    assert persisted["attempt_id"] == original_task["attempt_id"] == h.spec.attempt_id
    assert persisted["generation"] == original_task["generation"] == h.spec.generation
    assert persisted["published_version"] == original_task["published_version"]
    assert persisted["state"] == "PARTIAL"
    assert persisted["state_published"] is True
    assert persisted["sync_status"] == "FAILED"
    assert persisted["result_category"] == "RECONCILED_PARTIAL"
    assert restarted.read_view()["task"]["state"] == "PARTIAL"
    assert len(h.launches) == 1
    assert new_launches == []
    assert h.state_path.read_bytes() == auth_before_post
    assert evidence_path.read_bytes() == evidence_before_post
    assert {path: path.read_bytes() for path in h.curls} == curls_before_post
    for index, path in enumerate(h.curls, 1):
        assert path.read_bytes() != _template(index)
        assert TOKEN in path.read_text(encoding="utf-8")


def _seed_dead_published_coordinator(
    tmp_path: Path, *, scope: str, published_version: str
):
    launches = []
    coord = LoginCoordinator(
        tmp_path / "coord",
        scope_key=scope,
        launcher=lambda spec: launches.append(spec) or {},
        liveness_probe=lambda _task: False,
    )
    started = coord.start_or_attach(
        origin="seed",
        idempotency_key="seed",
        credential_version_at_start="state-old",
    )
    assert started["created"] is True
    spec = launches[0]
    owner = {
        "attempt_id": spec.attempt_id,
        "generation": spec.generation,
        "lease_id": spec.lease_id,
    }
    coord.attach_worker(**owner, pid=1000, process_create_time=1.0)
    coord.transition(**owner, to_state="WAITING_USER")
    coord.transition(**owner, to_state="VERIFYING")
    coord.begin_commit(**owner, expected_credential_version="state-old")
    coord.mark_state_published(**owner, published_version=published_version)
    return coord, launches, spec


def test_worker_plan_digest_rejects_url_tamper_after_second_atomic_replace(tmp_path):
    second = tmp_path / "query-2.curl"
    real_replace = core.os.replace
    real_link = core.os.link
    tampered = []

    def maybe_tamper(result, dst):
        if not tampered and Path(dst) == second:
            tampered.append(True)
            raw = second.read_text(encoding="utf-8")
            assert TOKEN in raw
            second.write_text(
                raw.replace(
                    "https://example.test/query2",
                    "https://example.test/changed",
                ),
                encoding="utf-8",
            )
        return result

    def replace_then_tamper(src, dst, *args, **kwargs):
        return maybe_tamper(real_replace(src, dst, *args, **kwargs), dst)

    def link_then_tamper(src, dst, *args, **kwargs):
        return maybe_tamper(real_link(src, dst, *args, **kwargs), dst)

    def hook(_provider, _harness):
        core.os.replace = replace_then_tamper
        core.os.link = link_then_tamper

    h = WorkerHarness(tmp_path, curl_count=2, provider_hook=hook)
    try:
        final = _start_and_finish_worker(h, key="click-plan-digest")
    finally:
        core.os.replace = real_replace
        core.os.link = real_link

    assert tampered == [True]
    observed = {
        **_worker_observation(h, final),
        "second_url_changed": "https://example.test/changed"
        in second.read_text(encoding="utf-8"),
        "second_keeps_new_token": TOKEN in second.read_text(encoding="utf-8"),
    }
    assert observed == {
        "exit": 4,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "state_published": True,
        "launch_count": 1,
        "second_url_changed": True,
        "second_keeps_new_token": True,
    }
    state = json.loads(h.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN


def test_worker_rejects_other_writer_during_prepare_without_overwriting_it(tmp_path):
    first = tmp_path / "query-1.curl"
    second = tmp_path / "query-2.curl"
    original_first = _template(1)
    external_second = _template(2, host="writer.example.test")
    real_replace = core.os.replace
    real_link = core.os.link
    changed = []

    def maybe_external_write(result, dst):
        if not changed and Path(dst) == first:
            changed.append(True)
            second.write_bytes(external_second)
        return result

    def replace_first_then_external_writer(src, dst, *args, **kwargs):
        return maybe_external_write(real_replace(src, dst, *args, **kwargs), dst)

    def link_first_then_external_writer(src, dst, *args, **kwargs):
        return maybe_external_write(real_link(src, dst, *args, **kwargs), dst)

    def hook(_provider, _harness):
        core.os.replace = replace_first_then_external_writer
        core.os.link = link_first_then_external_writer

    h = WorkerHarness(tmp_path, curl_count=2, provider_hook=hook)
    try:
        final = _start_and_finish_worker(h, key="click-prepare-conflict")
    finally:
        core.os.replace = real_replace
        core.os.link = real_link

    assert changed == [True]
    observed = {
        **_worker_observation(h, final),
        "first_rolled_back": first.read_bytes() == original_first,
        "second_external_writer_preserved": second.read_bytes() == external_second,
        "second_lacks_new_token": TOKEN not in second.read_text(encoding="utf-8"),
    }
    assert observed == {
        "exit": 4,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "state_published": True,
        "launch_count": 1,
        "first_rolled_back": True,
        "second_external_writer_preserved": True,
        "second_lacks_new_token": True,
    }
    state = json.loads(h.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN


@pytest.mark.parametrize(
    "missing_indexes",
    [(0, 1), (1,)],
    ids=["all_targets_missing", "one_target_missing"],
)
def test_worker_missing_curl_targets_are_partial_without_replacing_remaining_file(
    tmp_path, missing_indexes
):
    h = WorkerHarness(tmp_path, curl_count=2)
    originals = {path: path.read_bytes() for path in h.curls}
    for index in missing_indexes:
        h.curls[index].unlink()
    final = _start_and_finish_worker(h, key="click-missing")

    present = [path for index, path in enumerate(h.curls) if index not in missing_indexes]
    absent = [path for index, path in enumerate(h.curls) if index in missing_indexes]
    observed = {
        **_worker_observation(h, final),
        "all_missing_stay_absent": all(not path.exists() for path in absent),
        "remaining_files_unchanged": all(
            path.read_bytes() == originals[path] for path in present
        ),
    }
    assert observed == {
        "exit": 4,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "state_published": True,
        "launch_count": 1,
        "all_missing_stay_absent": True,
        "remaining_files_unchanged": True,
    }
    assert json.loads(h.state_path.read_text(encoding="utf-8"))["access_token"] == TOKEN


def test_worker_succeeds_without_replacement_plan_for_already_current_templates(
    tmp_path,
):
    h = WorkerHarness(tmp_path, curl_count=2)
    expected_files = {
        path: _template(index, TOKEN)
        for index, path in enumerate(h.curls, 1)
    }
    for path, content in expected_files.items():
        path.write_bytes(content)

    final = _start_and_finish_worker(h, key="click-no-plan-already-current")
    observed = {
        **_worker_observation(h, final),
        "files_unchanged": all(
            path.read_bytes() == expected_files[path] for path in h.curls
        ),
        "backup_count": len(list(tmp_path.glob("*.bak_*"))),
    }
    assert observed == {
        "exit": 0,
        "state": "SUCCEEDED",
        "sync_status": "SYNCED",
        "state_published": True,
        "launch_count": 1,
        "files_unchanged": True,
        "backup_count": 0,
    }


def test_worker_template_without_credential_fields_is_partial(tmp_path):
    h = WorkerHarness(tmp_path, curl_count=2)
    expected_files = {}
    for index, path in enumerate(h.curls, 1):
        expected_files[path] = (
            "curl 'https://example.test/public%d' "
            "-H 'accept: application/json'" % index
        ).encode("utf-8")
        path.write_bytes(expected_files[path])

    final = _start_and_finish_worker(h, key="click-missing-credential-fields")
    observed = {
        **_worker_observation(h, final),
        "files_unchanged": all(
            path.read_bytes() == expected_files[path] for path in h.curls
        ),
        "backup_count": len(list(tmp_path.glob("*.bak_*"))),
    }
    assert observed == {
        "exit": 4,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "state_published": True,
        "launch_count": 1,
        "files_unchanged": True,
        "backup_count": 0,
    }


def test_worker_two_file_normal_sync_succeeds(tmp_path):
    h = WorkerHarness(tmp_path, curl_count=2)
    final = _start_and_finish_worker(h, key="click-two-file-normal")
    state = json.loads(h.state_path.read_text(encoding="utf-8"))
    coordinator_doc = json.loads(h.coord.state_path.read_text(encoding="utf-8"))
    observed = {
        **_worker_observation(h, final),
        "both_files_updated": all(
            TOKEN in path.read_text(encoding="utf-8") for path in h.curls
        ),
        "both_original_urls_kept": all(
            f"https://example.test/query{index}" in path.read_text(encoding="utf-8")
            for index, path in enumerate(h.curls, 1)
        ),
        "published_version_matches": coordinator_doc["current"].get(
            "published_version"
        )
        == state.get("state_version"),
        "credential_is_new": state.get("access_token") == TOKEN,
    }
    assert observed == {
        "exit": 0,
        "state": "SUCCEEDED",
        "sync_status": "SYNCED",
        "state_published": True,
        "launch_count": 1,
        "both_files_updated": True,
        "both_original_urls_kept": True,
        "published_version_matches": True,
        "credential_is_new": True,
    }


@pytest.mark.parametrize(
    "template_state",
    ["normal_replace", "already_current"],
    ids=["normal_replace", "already_synced"],
)
def test_manual_post_reconciles_lost_worker_from_durable_evidence(
    tmp_path, monkeypatch, template_state
):
    h = WorkerHarness(tmp_path, curl_count=2)
    if template_state == "already_current":
        for index, path in enumerate(h.curls, 1):
            path.write_bytes(_template(index, TOKEN))

    def lose_before_sync_result(**_kwargs):
        raise StaleLoginTask("simulated process loss before recording sync result")

    h.coord.record_sync_result = lose_before_sync_result
    final = _start_and_finish_worker(h, key=f"click-lost-{template_state}")
    assert h.result == 5
    assert final["state"] == "COMMITTING"
    assert final["state_published"] is True
    assert final["sync_status"] == "PENDING"
    assert len(h.launches) == 1
    auth_state = json.loads(h.state_path.read_text(encoding="utf-8"))
    assert auth_state["access_token"] == TOKEN
    coordinator_doc = json.loads(h.coord.state_path.read_text(encoding="utf-8"))
    assert coordinator_doc["current"]["published_version"] == auth_state["state_version"]

    if template_state == "normal_replace":
        # A decoy backup with a newer timestamp must not override the evidence.
        decoy = h.curls[0].with_name(h.curls[0].name + ".bak_99999999999999")
        decoy.write_bytes(_template(1, host="stale-backup.invalid"))
        future = time.time() + 3600
        os.utime(decoy, (future, future))

    new_launches = []
    restarted = LoginCoordinator(
        tmp_path / "coord",
        scope_key="worker-test",
        launcher=lambda spec: new_launches.append(spec) or {},
        liveness_probe=lambda _task: False,
    )
    _install_temp_provider(
        monkeypatch,
        state_path=h.state_path,
        curls=h.curls,
        ledger_path=tmp_path / "ledger.jsonl",
    )
    dashboard_api = _install_dashboard(
        monkeypatch, tmp_path, restarted, scope=f"recover-{template_state}"
    )
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app)
    tracked = [h.state_path, restarted.state_path, *h.curls]
    evidence_files = sorted(tmp_path.glob("*curl*sync*evidence*.json"))
    tracked.extend(evidence_files)
    before_get = {
        path: path.read_bytes() if path.exists() else None for path in tracked
    }
    get_response = client.get(
        "/dashboard/api/cnnc-auth/status",
        headers={"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN},
    )
    assert get_response.status_code == 200
    assert {
        path: path.read_bytes() if path.exists() else None for path in tracked
    } == before_get
    assert restarted.read_view()["task"]["state"] == "COMMITTING"
    assert new_launches == []

    curls_before_post = {path: path.read_bytes() for path in h.curls}
    post_response = client.post(
        "/dashboard/api/cnnc-auth/login",
        headers={"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN},
        json={"idempotency_key": f"manual-reconcile-{template_state}"},
    )
    body = post_response.json()
    observed = {
        "status": post_response.status_code,
        "reconciled": body.get("reconciled"),
        "started": body.get("started"),
        "task_state": (body.get("task") or {}).get("state"),
        "sync_status": (body.get("task") or {}).get("sync_status"),
        "new_launch_count": len(new_launches),
        "original_launch_count": len(h.launches),
        "curl_bytes_unchanged": {
            path: path.read_bytes() for path in h.curls
        } == curls_before_post,
        "state_and_evidence_unchanged": {
            path: path.read_bytes() if path.exists() else None
            for path in tracked
            if path != restarted.state_path
        }
        == {path: before_get[path] for path in tracked if path != restarted.state_path},
    }
    assert observed == {
        "status": 200,
        "reconciled": True,
        "started": False,
        "task_state": "SUCCEEDED",
        "sync_status": "SYNCED",
        "new_launch_count": 0,
        "original_launch_count": 1,
        "curl_bytes_unchanged": True,
        "state_and_evidence_unchanged": True,
    }
    assert len(evidence_files) == 1
    evidence_text = evidence_files[0].read_text(encoding="utf-8")
    assert TOKEN not in evidence_text and OLD not in evidence_text
    evidence_payload = json.loads(evidence_text)
    assert evidence_payload["state_version"] == auth_state["state_version"]
    assert evidence_payload["task"] == {
        "attempt_id": h.spec.attempt_id,
        "generation": h.spec.generation,
        "scope_key": "worker-test",
    }
    assert [item["path"] for item in evidence_payload["targets"]] == [
        str(path) for path in h.curls
    ]


@pytest.mark.parametrize(
    "case",
    [
        "attempt_id",
        "generation",
        "scope_key",
        "missing_task",
        "task_is_null",
        "missing_attempt_id",
        "empty_attempt_id",
        "missing_scope_key",
        "empty_scope_key",
        "generation_string",
        "generation_bool",
    ],
)
def test_manual_post_rejects_inexact_evidence_task_binding(
    tmp_path, monkeypatch, case
):
    h, evidence_path, evidence = _dead_worker_before_sync_result(tmp_path)
    if case == "missing_task":
        evidence.pop("task", None)
    elif case == "task_is_null":
        evidence["task"] = None
    else:
        task_claim = dict(evidence["task"])
        if case == "attempt_id":
            task_claim["attempt_id"] = "other-attempt"
        elif case == "generation":
            task_claim["generation"] = task_claim["generation"] + 100
        elif case == "scope_key":
            task_claim["scope_key"] = "other-scope"
        elif case == "missing_attempt_id":
            task_claim.pop("attempt_id", None)
        elif case == "empty_attempt_id":
            task_claim["attempt_id"] = ""
        elif case == "missing_scope_key":
            task_claim.pop("scope_key", None)
        elif case == "empty_scope_key":
            task_claim["scope_key"] = ""
        elif case == "generation_string":
            task_claim["generation"] = str(task_claim["generation"])
        elif case == "generation_bool":
            task_claim["generation"] = True
        else:
            raise AssertionError(case)
        evidence["task"] = task_claim
    _write_evidence(evidence_path, evidence)
    restarted, new_launches, dashboard_api, client = _recovery_client(
        monkeypatch, tmp_path, h
    )
    _assert_recovery_rejected(
        client=client,
        dashboard_api=dashboard_api,
        restarted=restarted,
        new_launches=new_launches,
        h=h,
        evidence_path=evidence_path,
        key=f"r1a-reject-{case}",
    )


def test_manual_post_rejects_same_prefix_but_different_full_scope(
    tmp_path, monkeypatch
):
    full_scope = "r1a-shared-prefix-0123456789abcdef-ORIGINAL"
    other_scope = full_scope[:32] + "-DIFFERENT-TAIL"
    assert len(full_scope) > 32
    assert other_scope != full_scope
    assert other_scope[:32] == full_scope[:32]
    h, evidence_path, evidence = _dead_worker_before_sync_result(
        tmp_path, scope_key=full_scope
    )
    evidence["task"]["scope_key"] = other_scope
    _write_evidence(evidence_path, evidence)
    restarted, new_launches, dashboard_api, client = _recovery_client(
        monkeypatch, tmp_path, h, scope_key=full_scope
    )
    _assert_recovery_rejected(
        client=client,
        dashboard_api=dashboard_api,
        restarted=restarted,
        new_launches=new_launches,
        h=h,
        evidence_path=evidence_path,
        key="r1a-same-prefix-scope",
    )


@pytest.mark.parametrize("case", ["missing_scope_key", "empty_scope_key"])
def test_manual_post_rejects_persisted_task_without_full_scope(
    tmp_path, monkeypatch, case
):
    h, evidence_path, _evidence = _dead_worker_before_sync_result(tmp_path)
    with h.coord._lock():
        doc = h.coord._load_locked()
        current = doc["current"]
        if case == "missing_scope_key":
            current.pop("scope_key", None)
        else:
            current["scope_key"] = ""
        h.coord._bump(doc, current)
        h.coord._save_locked(doc)
    stored_before_post = json.loads(
        h.coord.state_path.read_text(encoding="utf-8")
    )["current"]
    assert stored_before_post.get("scope_key") in (None, "")
    restarted, new_launches, dashboard_api, client = _recovery_client(
        monkeypatch, tmp_path, h
    )
    _assert_recovery_rejected(
        client=client,
        dashboard_api=dashboard_api,
        restarted=restarted,
        new_launches=new_launches,
        h=h,
        evidence_path=evidence_path,
        key=f"r1a-persisted-task-{case}",
    )
    stored_after_post = json.loads(
        restarted.state_path.read_text(encoding="utf-8")
    )["current"]
    if case == "missing_scope_key":
        assert "scope_key" not in stored_after_post
    else:
        assert stored_after_post["scope_key"] == ""


def test_manual_post_does_not_overwrite_task_switched_during_evidence_io(
    tmp_path, monkeypatch
):
    h, evidence_path, _evidence = _dead_worker_before_sync_result(tmp_path)
    live_attempts = set()
    holder = {}
    switched = []

    def hook(provider):
        original_reader = provider.curl_sync_digests_for_publish

        def reader(*args, **kwargs):
            result = original_reader(*args, **kwargs)
            if not switched:
                auth_version = json.loads(
                    h.state_path.read_text(encoding="utf-8")
                )["state_version"]
                new_task = _replace_with_new_attempt(
                    holder["restarted"],
                    origin="r1a-io-switch",
                    credential_version=auth_version,
                )
                live_attempts.add(new_task["attempt_id"])
                switched.append(new_task)
            return result

        provider.curl_sync_digests_for_publish = reader

    restarted, new_launches, dashboard_api, client = _recovery_client(
        monkeypatch,
        tmp_path,
        h,
        liveness_probe=lambda task: task.get("attempt_id") in live_attempts,
        provider_hook=hook,
    )
    holder["restarted"] = restarted
    protected = [h.state_path, *h.curls, evidence_path]
    before_post = {path: path.read_bytes() for path in protected}
    response = client.post(
        "/dashboard/api/cnnc-auth/login",
        headers={"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN},
        json={"idempotency_key": "r1a-io-switch"},
    )
    assert len(switched) == 1
    new_task = switched[0]
    doc = json.loads(restarted.state_path.read_text(encoding="utf-8"))
    current = doc["current"]
    assert response.status_code == 202
    body = response.json()
    assert body.get("reconciled") is None
    assert (body.get("task") or {}).get("attempt_id") == new_task["attempt_id"]
    assert (body.get("task") or {}).get("state") == "STARTING"
    assert current["attempt_id"] == new_task["attempt_id"]
    assert current["generation"] == new_task["generation"] == h.spec.generation + 1
    assert current["state"] == "STARTING"
    assert current["state_published"] is False
    assert current["sync_status"] == "PENDING"
    assert current["result_category"] == ""
    assert doc["history"][-1]["attempt_id"] == h.spec.attempt_id
    assert doc["history"][-1]["state"] == "COMMITTING"
    assert {path: path.read_bytes() for path in protected} == before_post
    assert len(h.launches) == 1
    assert new_launches == []


@pytest.mark.parametrize("race", ["liveness", "worker_lock"])
def test_manual_post_rechecks_worker_after_evidence_io(
    tmp_path, monkeypatch, race
):
    h, evidence_path, _evidence = _dead_worker_before_sync_result(tmp_path)
    live_attempts = set()
    held_locks = []
    triggered = []
    holder = {}

    def hook(provider):
        original_reader = provider.curl_sync_digests_for_publish

        def reader(*args, **kwargs):
            result = original_reader(*args, **kwargs)
            if not triggered:
                triggered.append(True)
                if race == "liveness":
                    live_attempts.add(h.spec.attempt_id)
                else:
                    lock = ProcessLock(holder["restarted"].worker_lock_path)
                    lock.acquire(
                        owner={"pid": os.getpid(), "command": "r1a-io-race"}
                    )
                    held_locks.append(lock)
            return result

        provider.curl_sync_digests_for_publish = reader

    restarted, new_launches, dashboard_api, client = _recovery_client(
        monkeypatch,
        tmp_path,
        h,
        liveness_probe=lambda task: task.get("attempt_id") in live_attempts,
        provider_hook=hook,
    )
    holder["restarted"] = restarted
    protected = [h.state_path, *h.curls, evidence_path]
    before_post = {path: path.read_bytes() for path in protected}
    headers = {"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN}
    try:
        response = client.post(
            "/dashboard/api/cnnc-auth/login",
            headers=headers,
            json={"idempotency_key": f"r1a-io-race-{race}"},
        )
        assert triggered == [True]
        assert response.status_code == 202
        body = response.json()
        assert body.get("reconciled") is None
        assert (body.get("task") or {}).get("state") == "COMMITTING"
        current = json.loads(
            restarted.state_path.read_text(encoding="utf-8")
        )["current"]
        assert current["attempt_id"] == h.spec.attempt_id
        assert current["generation"] == h.spec.generation
        assert current["state"] == "COMMITTING"
        assert current["state_published"] is True
        assert current["sync_status"] == "PENDING"
        assert {path: path.read_bytes() for path in protected} == before_post
        assert len(h.launches) == 1
        assert new_launches == []
    finally:
        live_attempts.clear()
        for lock in held_locks:
            lock.release()
    retry = client.post(
        "/dashboard/api/cnnc-auth/login",
        headers=headers,
        json={"idempotency_key": f"r1a-io-race-retry-{race}"},
    )
    assert retry.status_code == 200
    assert retry.json().get("reconciled") is True
    assert (retry.json().get("task") or {}).get("state") == "SUCCEEDED"
    assert len(h.launches) == 1
    assert new_launches == []
    assert {path: path.read_bytes() for path in protected} == before_post


def test_manual_post_rejects_old_generation_evidence_for_new_current_task(
    tmp_path, monkeypatch
):
    h, evidence_path, evidence = _dead_worker_before_sync_result(tmp_path)
    auth_version = json.loads(
        h.state_path.read_text(encoding="utf-8")
    )["state_version"]
    restarted, new_launches, dashboard_api, client = _recovery_client(
        monkeypatch, tmp_path, h
    )
    new_task = _replace_with_new_attempt(
        restarted, origin="r1a-late-generation", credential_version=auth_version
    )
    owner = {
        "attempt_id": new_task["attempt_id"],
        "generation": new_task["generation"],
        "lease_id": new_task["lease_id"],
    }
    restarted.attach_worker(**owner, pid=1000, process_create_time=1.0)
    restarted.transition(**owner, to_state="WAITING_USER")
    restarted.transition(**owner, to_state="VERIFYING")
    restarted.begin_commit(**owner, expected_credential_version=auth_version)
    restarted.mark_state_published(**owner, published_version=auth_version)
    protected = [h.state_path, *h.curls, evidence_path]
    before_post = {path: path.read_bytes() for path in protected}
    response = client.post(
        "/dashboard/api/cnnc-auth/login",
        headers={"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN},
        json={"idempotency_key": "r1a-late-generation"},
    )
    body = response.json()
    current = json.loads(
        restarted.state_path.read_text(encoding="utf-8")
    )["current"]
    assert evidence["task"]["generation"] == h.spec.generation
    assert new_task["generation"] == h.spec.generation + 1
    assert response.status_code == 409
    assert body.get("error_code") == "LOGIN_RECONCILE_REQUIRED"
    assert body.get("reconciled") is None
    assert current["attempt_id"] == new_task["attempt_id"]
    assert current["generation"] == new_task["generation"]
    assert current["published_version"] == auth_version
    assert current["state_published"] is True
    assert current["state"] == "PARTIAL"
    assert current["sync_status"] == "FAILED"
    assert current["result_category"] == "RECONCILED_PARTIAL"
    assert {path: path.read_bytes() for path in protected} == before_post
    assert len(h.launches) == 1
    assert new_launches == []


def test_manual_post_does_not_recover_from_stale_backups_without_evidence(
    tmp_path, monkeypatch
):
    h = WorkerHarness(tmp_path, curl_count=2)
    auth_state = json.loads(h.state_path.read_text(encoding="utf-8"))
    auth_state.update(
        state_version="published-without-authoritative-evidence",
        access_token=TOKEN,
        last_status=core.CnncAuthStatus.REFRESHED,
        source="manual-portal-worker",
    )
    h.state_path.write_text(json.dumps(auth_state), encoding="utf-8")
    for index, path in enumerate(h.curls, 1):
        path.write_bytes(_template(index, TOKEN, host="legacy.example.test"))
        backup = path.with_name(path.name + ".bak_20200101000000")
        backup.write_bytes(_template(index, OLD, host="legacy.example.test"))

    coord, launches, spec = _seed_dead_published_coordinator(
        tmp_path,
        scope="old-backup-only",
        published_version=auth_state["state_version"],
    )
    _install_temp_provider(
        monkeypatch,
        state_path=h.state_path,
        curls=h.curls,
        ledger_path=tmp_path / "ledger.jsonl",
    )
    dashboard_api = _install_dashboard(
        monkeypatch, tmp_path, coord, scope="old-backup-only"
    )
    from fastapi.testclient import TestClient
    from app.main import app

    response = TestClient(app).post(
        "/dashboard/api/cnnc-auth/login",
        headers={"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN},
        json={"idempotency_key": "old-backup-only"},
    )
    body = response.json()
    final = coord.read_view()["task"]
    observed = {
        "status": response.status_code,
        "error_code": body.get("error_code"),
        "reconciled": body.get("reconciled"),
        "state": final.get("state"),
        "sync_status": final.get("sync_status"),
        "result_category": final.get("result_category"),
        "launch_count": len(launches),
    }
    assert observed == {
        "status": 409,
        "error_code": "LOGIN_RECONCILE_REQUIRED",
        "reconciled": None,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "result_category": "RECONCILED_PARTIAL",
        "launch_count": 1,
    }
    assert final["attempt_id"] == spec.attempt_id
    for index, path in enumerate(h.curls, 1):
        assert path.read_bytes() == _template(
            index, TOKEN, host="legacy.example.test"
        )


def test_manual_post_rejects_evidence_after_state_version_superseded(
    tmp_path, monkeypatch
):
    h = WorkerHarness(tmp_path, curl_count=2)

    def lose_before_sync_result(**_kwargs):
        raise StaleLoginTask("simulated process loss before recording sync result")

    h.coord.record_sync_result = lose_before_sync_result
    final = _start_and_finish_worker(h, key="click-version-superseded")
    assert h.result == 5
    assert final["state"] == "COMMITTING"
    auth_state = json.loads(h.state_path.read_text(encoding="utf-8"))
    auth_state["state_version"] = "state-newer-writer"
    h.state_path.write_text(json.dumps(auth_state), encoding="utf-8")

    new_launches = []
    restarted = LoginCoordinator(
        tmp_path / "coord",
        scope_key="worker-test",
        launcher=lambda spec: new_launches.append(spec) or {},
        liveness_probe=lambda _task: False,
    )
    _install_temp_provider(
        monkeypatch,
        state_path=h.state_path,
        curls=h.curls,
        ledger_path=tmp_path / "ledger.jsonl",
    )
    dashboard_api = _install_dashboard(
        monkeypatch, tmp_path, restarted, scope="version-superseded"
    )
    from fastapi.testclient import TestClient
    from app.main import app

    response = TestClient(app).post(
        "/dashboard/api/cnnc-auth/login",
        headers={"X-Dashboard-Action-Token": dashboard_api._ACTION_TOKEN},
        json={"idempotency_key": "version-superseded"},
    )
    task = restarted.read_view()["task"]
    observed = {
        "status": response.status_code,
        "error_code": response.json().get("error_code"),
        "state": task.get("state"),
        "sync_status": task.get("sync_status"),
        "launch_count": len(new_launches),
        "original_launch_count": len(h.launches),
    }
    assert observed == {
        "status": 409,
        "error_code": "LOGIN_RECONCILE_REQUIRED",
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "launch_count": 0,
        "original_launch_count": 1,
    }


def test_late_old_generation_cannot_publish_or_write_evidence(tmp_path):
    original_state = None
    original_curls = None

    def hook(provider, harness):
        nonlocal original_state, original_curls
        original_state = harness.state_path.read_bytes()
        original_curls = [path.read_bytes() for path in harness.curls]
        original_version = provider.current_credential_version
        superseded = []

        def current_version_then_supersede():
            version = original_version()
            if not superseded:
                superseded.append(True)
                doc_path = harness.coord.state_path
                with harness.coord._lock():
                    doc = json.loads(doc_path.read_text(encoding="utf-8"))
                    doc["current"]["attempt_id"] = "attempt-newer-generation"
                    doc["current"]["generation"] = int(doc["current"]["generation"]) + 1
                    doc["current"]["state"] = "STARTING"
                    doc["revision"] = int(doc.get("revision") or 0) + 1
                    doc_path.write_text(json.dumps(doc), encoding="utf-8")
            return version

        provider.current_credential_version = current_version_then_supersede

    h = WorkerHarness(tmp_path, curl_count=2, provider_hook=hook)
    final = _start_and_finish_worker(h, key="click-old-generation-late")
    observed = {
        "exit": h.result,
        "new_task_attempt": final.get("attempt_id"),
        "new_task_generation": final.get("generation"),
        "new_task_state": final.get("state"),
        "auth_state_unchanged": h.state_path.read_bytes() == original_state,
        "curls_unchanged": [path.read_bytes() for path in h.curls] == original_curls,
        "launch_count": len(h.launches),
    }
    assert observed == {
        "exit": 5,
        "new_task_attempt": "attempt-newer-generation",
        "new_task_generation": 2,
        "new_task_state": "STARTING",
        "auth_state_unchanged": True,
        "curls_unchanged": True,
        "launch_count": 1,
    }


def test_worker_publish_entry_external_writer_is_preserved_not_succeeded(tmp_path):
    first = tmp_path / "query-1.curl"
    second = tmp_path / "query-2.curl"
    external = _template(1, TOKEN, host="newer-writer.example.test")
    real_replace = core.os.replace
    real_link = core.os.link
    injected = []

    def maybe_inject(dst):
        if not injected and Path(dst) == first:
            injected.append(True)
            first.write_bytes(external)

    def inject_before_replace(src, dst, *args, **kwargs):
        maybe_inject(dst)
        return real_replace(src, dst, *args, **kwargs)

    def inject_before_link(src, dst, *args, **kwargs):
        maybe_inject(dst)
        return real_link(src, dst, *args, **kwargs)

    def hook(_provider, _harness):
        core.os.replace = inject_before_replace
        core.os.link = inject_before_link

    h = WorkerHarness(tmp_path, curl_count=2, provider_hook=hook)
    try:
        final = _start_and_finish_worker(h, key="click-final-publish-entry-race")
    finally:
        core.os.replace = real_replace
        core.os.link = real_link

    assert injected == [True]
    observed = {
        **_worker_observation(h, final),
        "first_external_preserved": first.read_bytes() == external,
        "first_is_prepared": first.read_bytes() == _template(1, TOKEN),
        "first_is_original": first.read_bytes() == _template(1),
        "second_is_original": second.read_bytes() == _template(2),
    }
    assert observed == {
        "exit": 4,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "state_published": True,
        "launch_count": 1,
        "first_external_preserved": True,
        "first_is_prepared": False,
        "first_is_original": False,
        "second_is_original": True,
    }
    assert json.loads(h.state_path.read_text(encoding="utf-8"))["access_token"] == TOKEN


def test_worker_rollback_after_check_preserves_external_writer_bytes(tmp_path):
    first = tmp_path / "query-1.curl"
    second = tmp_path / "query-2.curl"
    external = _template(1, TOKEN, host="newer-writer.example.test")
    real_replace = core.os.replace
    real_link = core.os.link
    real_read_bytes = Path.read_bytes
    stage = {"second_failed": False, "injected": False}

    def fail_second_replace(src, dst, *args, **kwargs):
        if Path(dst) == second and not stage["second_failed"]:
            stage["second_failed"] = True
            raise OSError(5, "injected failure at second publication")
        return real_replace(src, dst, *args, **kwargs)

    def fail_second_link_or_inject_rollback(src, dst, *args, **kwargs):
        dst_path = Path(dst)
        if dst_path == second and not stage["second_failed"]:
            stage["second_failed"] = True
            raise OSError(5, "injected failure at second publication")
        if dst_path == first and stage["second_failed"] and not stage["injected"]:
            # The rollback already moved our prepared inode away and verified it;
            # target is absent here, so this writer creates a newer external file.
            stage["injected"] = True
            first.write_bytes(external)
        return real_link(src, dst, *args, **kwargs)

    def read_bytes_after_check(path):
        data = real_read_bytes(path)
        if path == first and stage["second_failed"] and not stage["injected"]:
            # Covers the pre-repair rollback comparison-read/write window.
            stage["injected"] = True
            first.write_bytes(external)
        return data

    def hook(_provider, _harness):
        core.os.replace = fail_second_replace
        core.os.link = fail_second_link_or_inject_rollback
        Path.read_bytes = read_bytes_after_check

    h = WorkerHarness(tmp_path, curl_count=2, provider_hook=hook)
    try:
        final = _start_and_finish_worker(h, key="click-rollback-check-race")
    finally:
        Path.read_bytes = real_read_bytes
        core.os.replace = real_replace
        core.os.link = real_link

    assert stage == {"second_failed": True, "injected": True}
    observed = {
        **_worker_observation(h, final),
        "first_external_preserved": first.read_bytes() == external,
        "first_is_original": first.read_bytes() == _template(1),
        "first_is_prepared": first.read_bytes() == _template(1, TOKEN),
        "second_is_original": second.read_bytes() == _template(2),
    }
    assert observed == {
        "exit": 4,
        "state": "PARTIAL",
        "sync_status": "FAILED",
        "state_published": True,
        "launch_count": 1,
        "first_external_preserved": True,
        "first_is_original": False,
        "first_is_prepared": False,
        "second_is_original": True,
    }
    assert json.loads(h.state_path.read_text(encoding="utf-8"))["access_token"] == TOKEN
