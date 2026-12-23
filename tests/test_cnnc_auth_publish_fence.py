"""A2 red/green tests for optimistic credential generations and commit fence."""

from __future__ import annotations

import json

import pytest

from scripts import cnnc_auth_core as core


OLD_TOKEN = "AT-20261221-oldtoken0123456789"
NEW_TOKEN = "AT-20261221-newtoken0123456789"
LATER_TOKEN = "AT-20261221-latertoken0123456789"


def _seed(path, token=OLD_TOKEN, version="state-v1"):
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "state_version": version,
                "access_token": token,
                "obtained_at": "2026-12-21T01:00:00+00:00",
                "last_refresh_at": "2026-12-21T01:00:00+00:00",
                "last_status": core.CnncAuthStatus.OK,
            }
        ),
        encoding="utf-8",
    )


def _provider(tmp_path, *, verify=None, curl_files=()):
    return core.CnncAuthProvider(
        state_path=tmp_path / "cnnc_auth_state.json",
        ledger_path=tmp_path / "ledger.jsonl",
        curl_files=tuple(curl_files),
        verify_func=verify or (lambda _token, **_kwargs: True),
        prewarm_pause_path=None,
    )


def _curl(path, token):
    path.write_text(
        "curl 'https://example.test/query' -H 'access-token: %s' -b 'token=%s'"
        % (token, token),
        encoding="utf-8",
    )


def test_commit_guard_and_version_check_run_before_state_write_and_cover_sync(
    tmp_path,
):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path)
    curl = tmp_path / "query.curl"
    _curl(curl, OLD_TOKEN)
    events = []

    def verify(_token, **_kwargs):
        events.append(("verify", json.loads(state_path.read_text(encoding="utf-8"))["access_token"]))
        return True

    provider = _provider(tmp_path, verify=verify, curl_files=(curl,))

    def guard():
        events.append(("guard", json.loads(state_path.read_text(encoding="utf-8"))["access_token"]))
        return True

    def written(version):
        state = json.loads(state_path.read_text(encoding="utf-8"))
        events.append(("after_state_written", state["access_token"], version == state["state_version"]))

    before = provider.current_credential_version()
    assert before == "state-v1"
    result = provider.publish_manual_token(
        NEW_TOKEN,
        source="test-import",
        expected_credential_version=before,
        commit_guard=guard,
        after_state_written=written,
    )
    assert result == NEW_TOKEN
    assert events == [
        ("verify", OLD_TOKEN),
        ("guard", OLD_TOKEN),
        ("after_state_written", NEW_TOKEN, True),
    ]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == NEW_TOKEN
    assert state["state_version"] != before
    assert state["source"] == "test-import"
    assert NEW_TOKEN in curl.read_text(encoding="utf-8")
    assert provider.last_curl_sync_status == core.CnncAuthStatus.OK


def test_manual_curl_sync_evidence_binds_exact_task_but_generic_sync_stays_optional(
    tmp_path,
):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path)
    curl = tmp_path / "query.curl"
    _curl(curl, OLD_TOKEN)
    provider = _provider(tmp_path, curl_files=(curl,))

    # A generic automatic refresh has no login task; its evidence must remain
    # usable by the default (task=None) strict publish reader.
    provider.publish_manual_token(NEW_TOKEN, source="synthetic-generic")
    generic_version = provider.current_credential_version()
    generic_digests = provider.curl_sync_digests_for_publish(
        NEW_TOKEN, expected_state_version=generic_version
    )
    assert set(generic_digests) == {str(curl)}

    full_scope = "r1a-manual-scope-" + "s" * 40
    task = {
        "attempt_id": "attempt-r1a-manual",
        "generation": 7,
        "scope_key": full_scope,
    }
    assert provider.curl_sync_digests_for_publish(
        NEW_TOKEN, expected_state_version=generic_version, task=task
    ) == {}

    provider.publish_manual_token(
        LATER_TOKEN,
        source="synthetic-manual",
        expected_credential_version=generic_version,
        evidence_task=task,
    )
    manual_version = provider.current_credential_version()
    manual_digests = provider.curl_sync_digests_for_publish(
        LATER_TOKEN, expected_state_version=manual_version, task=task
    )
    assert set(manual_digests) == {str(curl)}
    assert provider.curl_sync_digests_from_backups(LATER_TOKEN) == manual_digests
    assert provider.curl_sync_digests_for_publish(
        LATER_TOKEN, expected_state_version=manual_version
    ) == manual_digests
    assert provider.curl_sync_digests_for_publish(
        LATER_TOKEN, expected_state_version="", task=task
    ) == {}
    assert provider.curl_sync_digests_for_publish(
        LATER_TOKEN, expected_state_version=None, task=task
    ) == {}

    same_prefix_other_scope = full_scope[:32] + "-different-full-tail"
    assert same_prefix_other_scope != full_scope
    assert same_prefix_other_scope[:32] == full_scope[:32]
    bad_tasks = [
        {**task, "attempt_id": "other-attempt"},
        {**task, "generation": task["generation"] + 1},
        {**task, "scope_key": same_prefix_other_scope},
        {k: v for k, v in task.items() if k != "attempt_id"},
        {k: v for k, v in task.items() if k != "scope_key"},
        {**task, "attempt_id": ""},
        {**task, "scope_key": ""},
        {**task, "generation": "7"},
        {**task, "generation": True},
    ]
    for bad_task in bad_tasks:
        assert provider.curl_sync_digests_for_publish(
            LATER_TOKEN,
            expected_state_version=manual_version,
            task=bad_task,
        ) == {}

    assert provider._normalized_sync_task(None) is None
    assert provider._normalized_sync_task(task) == task
    for mismatched_task in bad_tasks[:3]:
        assert provider._normalized_sync_task(mismatched_task) == mismatched_task
    for bad_task in bad_tasks[3:]:
        with pytest.raises(core.CnncAuthError):
            provider._normalized_sync_task(bad_task)


def test_stale_import_or_worker_cannot_overwrite_newer_credential(tmp_path):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path)
    curl = tmp_path / "query.curl"
    _curl(curl, OLD_TOKEN)
    provider = _provider(tmp_path, curl_files=(curl,))
    observed = provider.current_credential_version()
    written = []

    def concurrent_write_during_verify(_token, **_kwargs):
        # Another path (login commit / auto refresh / extension import) wins
        # while the old caller is in the network verification window.
        _seed(state_path, LATER_TOKEN, "state-v2")
        return True

    provider._verify = concurrent_write_during_verify
    with pytest.raises(core.CnncAuthError) as raised:
        provider.publish_manual_token(
            NEW_TOKEN,
            expected_credential_version=observed,
            commit_guard=lambda: True,
            after_state_written=written.append,
        )
    assert raised.value.status == core.CnncAuthStatus.AUTH_RETRY_FAILED
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == LATER_TOKEN
    assert state["state_version"] == "state-v2"
    assert written == []
    assert LATER_TOKEN not in curl.read_text(encoding="utf-8")
    assert OLD_TOKEN in curl.read_text(encoding="utf-8")


def test_lost_login_generation_is_rejected_by_guard_inside_provider_lock(tmp_path):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path)
    provider = _provider(tmp_path)
    seen = []

    def guard():
        # Still the old token: the guard runs before the write, not after.
        seen.append(json.loads(state_path.read_text(encoding="utf-8"))["access_token"])
        return False

    with pytest.raises(core.CnncAuthError, match="代际"):
        provider.publish_manual_token(
            NEW_TOKEN,
            expected_credential_version="state-v1",
            commit_guard=guard,
        )
    assert seen == [OLD_TOKEN]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == OLD_TOKEN and state["state_version"] == "state-v1"


def test_late_failure_result_is_refused_after_new_credential_published(tmp_path):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path)
    provider = _provider(tmp_path)
    old_signature = core._credential_signature(json.loads(state_path.read_text(encoding="utf-8")))
    _seed(state_path, LATER_TOKEN, "state-v2")
    applied = provider._record_failure(
        core.CnncAuthStatus.AT_VERIFY_FAILED, "late failure", observed_signature=old_signature
    )
    assert applied is False
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == LATER_TOKEN
    assert state["last_status"] == core.CnncAuthStatus.OK
    assert "last_failure_at" not in state


def test_guarded_curl_sync_refuses_stale_token_and_writes_nothing(tmp_path):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path, LATER_TOKEN, "state-v2")
    curl = tmp_path / "query.curl"
    _curl(curl, LATER_TOKEN)
    original = curl.read_bytes()
    provider = _provider(tmp_path, curl_files=(curl,))
    with pytest.raises(core.CnncAuthError) as raised:
        provider.sync_curl_files(OLD_TOKEN, require_current_state=True)
    assert raised.value.status == core.CnncAuthStatus.CURL_SYNC_FAILED
    assert curl.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


def test_sync_failure_after_state_write_is_reported_without_rollback(tmp_path, monkeypatch):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path)
    curl = tmp_path / "query.curl"
    _curl(curl, OLD_TOKEN)
    provider = _provider(tmp_path, curl_files=(curl,))

    def failed_sync(_token):
        raise core.CnncAuthError(core.CnncAuthStatus.CURL_SYNC_FAILED, "synthetic sync fail")

    provider.sync_curl_files = failed_sync
    with pytest.raises(core.CnncAuthError) as raised:
        provider.publish_manual_token(NEW_TOKEN)
    assert raised.value.status == core.CnncAuthStatus.CURL_SYNC_FAILED
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == NEW_TOKEN
    assert state["state_version"] == provider.last_published_state_version
    assert provider.last_curl_sync_status == core.CnncAuthStatus.CURL_SYNC_FAILED
    assert OLD_TOKEN in curl.read_text(encoding="utf-8")


def test_stale_warmup_resume_is_skipped_after_new_generation(tmp_path, monkeypatch):
    state_path = tmp_path / "cnnc_auth_state.json"
    _seed(state_path, NEW_TOKEN, "state-current")
    pause_path = tmp_path / "prewarm_pause.json"
    pause_path.write_text("{}", encoding="utf-8")
    provider = _provider(tmp_path)
    provider.prewarm_pause_path = pause_path
    calls = []

    class FakePause:
        def __init__(self, _path):
            self.path = pause_path
            self.armed_path = tmp_path / "armed.json"

        def durable_active(self):
            return True

        def resume(self, *, credential_version=""):
            calls.append(credential_version)
            return True

    import app.services.customer_prewarm_auth_pause as pause_module

    monkeypatch.setattr(pause_module, "PrewarmAuthPause", FakePause)
    provider._resume_prewarm_pause_if_present(
        credential_version="2026-12-21T01:00:00+00:00",
        expected_state_version="state-old",
    )
    assert calls == []
    provider._resume_prewarm_pause_if_present(
        credential_version="2026-12-21T01:00:00+00:00",
        expected_state_version="state-current",
    )
    assert calls == ["2026-12-21T01:00:00+00:00"]
