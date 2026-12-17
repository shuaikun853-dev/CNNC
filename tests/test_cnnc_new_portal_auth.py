# -*- coding: utf-8 -*-
"""2026-12 新门户认证回归：token 形态 / 字段同步 / 人工发布 / 状态。

全部离线：verify 注入，不触网、不启动浏览器、不读写真实 data/。
"""

from __future__ import annotations

import json

import pytest

from scripts import cnnc_auth_core as core
from scripts import cnnc_auth_refresh as refresh

NEW_TOKEN = "AT-{WEB}:TEST-0123456789ABCDEF0123456789ABCDEF"
OLD_TOKEN = "AT-20260926-oldtoken99"


def _write_curl(path, cookie_token="t", header_token="t"):
    path.write_text(
        "curl 'https://example.test/query' "
        "-b 'a=1; token=%s; b=2' "
        "-H 'access-token: %s' "
        "-H 'accept: application/json'"
        % (cookie_token, header_token),
        encoding="utf-8",
    )
    return path


def _provider(tmp_path, *, verify=True, curl_files=(), token=OLD_TOKEN):
    provider = core.CnncAuthProvider(
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
        curl_files=tuple(curl_files),
        verify_func=lambda at, **kw: verify,
        harvest_func=lambda **kw: (_ for _ in ()).throw(
            AssertionError("new-portal path must not harvest")),
        exchange_func=lambda oc, **kw: (_ for _ in ()).throw(
            AssertionError("new-portal path must not exchange OC")),
    )
    provider.state_path.write_text(json.dumps({"schema": 1, "access_token": token}))
    return provider


def test_is_access_token_accepts_new_and_old_rejects_malformed():
    assert core.is_access_token(NEW_TOKEN)
    assert core.is_access_token(OLD_TOKEN)
    assert not core.is_access_token("")
    assert not core.is_access_token("AT-")
    assert not core.is_access_token("AT-{WEB}:bad token")
    assert not core.is_access_token("AT-{WEB}:bad;token")


def test_replace_token_fields_updates_cookie_and_header_only():
    text = ("curl x -b 'a=1; token=%s; b=2' -H 'access-token: %s'"
            % (OLD_TOKEN, OLD_TOKEN))
    new_text, count = core.replace_token_fields(text, NEW_TOKEN)
    assert count == 2
    assert "token=" + NEW_TOKEN in new_text
    assert "access-token: " + NEW_TOKEN in new_text
    assert "a=1" in new_text and "b=2" in new_text
    assert OLD_TOKEN not in new_text


def test_sync_curl_files_updates_new_portal_token(tmp_path):
    paths = [_write_curl(tmp_path / ("f%d.curl" % i), OLD_TOKEN, OLD_TOKEN)
             for i in range(2)]
    provider = _provider(tmp_path, curl_files=paths)
    synced = provider.sync_curl_files(NEW_TOKEN)
    assert len(synced) == 2
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "token=" + NEW_TOKEN in text
        assert "access-token: " + NEW_TOKEN in text
        assert OLD_TOKEN not in text
        assert list(path.parent.glob(path.name + ".bak_*"))
    assert provider.curl_files


def test_inject_auth_replaces_cookie_token_for_new_format():
    import urllib.request

    request = urllib.request.Request("https://example.test")
    request.add_header("Cookie", "a=1; token=%s; b=2" % OLD_TOKEN)
    core.inject_auth(request, NEW_TOKEN)
    assert request.headers["access-token"] == NEW_TOKEN
    cookie = request.headers["Cookie"]
    assert "token=" + NEW_TOKEN in cookie
    assert OLD_TOKEN not in cookie
    assert "a=1" in cookie and "b=2" in cookie


def test_publish_manual_token_verifies_then_writes_and_syncs(tmp_path):
    curl = _write_curl(tmp_path / "query.curl", OLD_TOKEN, OLD_TOKEN)
    provider = _provider(tmp_path, verify=True, curl_files=[curl])
    at = provider.publish_manual_token(NEW_TOKEN, source="manual-portal")
    assert at == NEW_TOKEN
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == NEW_TOKEN
    assert state["last_status"] == core.CnncAuthStatus.REFRESHED
    assert state["source"] == "manual-portal"
    assert "token=" + NEW_TOKEN in curl.read_text(encoding="utf-8")


def test_publish_manual_token_refuses_unverified_token(tmp_path):
    curl = _write_curl(tmp_path / "query.curl", OLD_TOKEN, OLD_TOKEN)
    provider = _provider(tmp_path, verify=False, curl_files=[curl])
    with pytest.raises(core.CnncAuthError) as excinfo:
        provider.publish_manual_token(NEW_TOKEN)
    assert excinfo.value.status == core.CnncAuthStatus.AT_VERIFY_FAILED
    # 坏 token 绝不覆盖 state，也绝不同步 cURL
    assert json.loads(provider.state_path.read_text())["access_token"] == OLD_TOKEN
    assert "token=" + OLD_TOKEN in curl.read_text(encoding="utf-8")


def test_get_status_marks_old_harvest_failure_as_login_required(tmp_path):
    provider = _provider(tmp_path, token=NEW_TOKEN)
    provider.state_path.write_text(json.dumps({
        "schema": 1,
        "access_token": NEW_TOKEN,
        "last_status": core.CnncAuthStatus.OC_NOT_CAPTURED,
        "last_error": "harvest exit=5",
    }))
    status = provider.get_status()
    assert status["status"] == core.CnncAuthStatus.OC_NOT_CAPTURED
    assert status["login_required"] is True


def test_run_login_and_recover_uses_captured_new_token(tmp_path):
    curl = _write_curl(tmp_path / "query.curl", OLD_TOKEN, OLD_TOKEN)
    provider = _provider(tmp_path, verify=True, curl_files=[curl])
    result = tmp_path / "recovery.json"
    rc = refresh.run_login_and_recover(
        login_runner=lambda: (0, NEW_TOKEN),
        provider=provider,
        result_path=result,
        lock_path=tmp_path / "login.lock",
        prewarm_pause_path=tmp_path / "pause.json",
    )
    assert rc == 0
    assert json.loads(provider.state_path.read_text())["access_token"] == NEW_TOKEN
    assert "token=" + NEW_TOKEN in curl.read_text(encoding="utf-8")
    artifact = json.loads(result.read_text(encoding="utf-8"))
    assert artifact["outcome"] == "RECOVERY_OK"


def test_ensure_valid_without_browser_refresh_fails_fast(tmp_path):
    """Dashboard 刷新 cURL / 定时维护：验证失败只落状态，绝不 harvest。"""
    provider = _provider(tmp_path, verify=False)
    with pytest.raises(core.CnncAuthError) as excinfo:
        provider.ensure_valid(allow_browser_refresh=False)
    assert excinfo.value.status == core.CnncAuthStatus.SSO_LOGIN_REQUIRED
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == core.CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["access_token"] == OLD_TOKEN


def test_run_curl_refresh_invalid_token_does_not_launch_browser(tmp_path):
    curl = _write_curl(tmp_path / "query.curl", OLD_TOKEN, OLD_TOKEN)
    provider = _provider(tmp_path, verify=False, curl_files=[curl])
    result = tmp_path / "curl_refresh.json"
    rc = refresh.run_curl_refresh(
        provider=provider,
        trigger="manual",
        result_path=result,
        lock_path=tmp_path / "maintenance.lock",
        prewarm_pause_path=tmp_path / "pause.json",
    )
    assert rc == 2
    artifact = json.loads(result.read_text(encoding="utf-8"))
    assert artifact["outcome"] == "SSO_LOGIN_REQUIRED"
    # harvest_func 在 _provider 中是“被调用即失败”的 tripwire
    assert "token=" + OLD_TOKEN in curl.read_text(encoding="utf-8")
