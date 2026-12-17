# -*- coding: utf-8 -*-
"""AUTH-06 回归：preflight 外层捕获不得丢失已知认证状态。

第二轮审计确认：``preflight_check()`` 的外层 ``except Exception`` 把已知
``CnncAuthError``（如 ``CNNC_WAF_CONTEXT_STALE``）覆盖成 ``AUTH_RETRY_FAILED``；
已持久化的 ``SSO_LOGIN_REQUIRED`` 也会因为一次 verify 网络异常被降级成普通
可重试状态。

本文件验证状态转换与最终持久化结果（``get_status`` 返回与 state 一致）：

* 已知 CnncAuthError 保留原始 status（WAF 412 不被降级为普通认证失败）；
* 已确认的 SSO_LOGIN_REQUIRED 不被一次网络异常清除；
* 未知程序异常仍归瞬时错误（AUTH_RETRY_FAILED），不误判人工登录，安全诊断含
  异常类型与调用位置且不含凭证；
* 正常认证（6 小时缓存内）不增加额外网络请求。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES as TRANSIENT_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
    classify_auth_status,
)

QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)
TOKEN = "AT-20261214-preflighttoken01234567"


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _iso(seconds_ago: float) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    ).isoformat()


def _seed_state(
    provider: CnncAuthProvider,
    *,
    status: str = CnncAuthStatus.OK,
    token: str = TOKEN,
    seconds_since_failure: float = 10_000.0,
    last_verify_at: str | None = None,
) -> None:
    payload = {
        "schema": 1,
        "access_token": token,
        "obtained_at": _iso(10_000.0),
        "source": "manual-portal",
        "last_status": status,
        "last_verify_at": last_verify_at or "2020-01-01T00:00:00+00:00",
        "last_failure_at": _iso(seconds_since_failure),
        "last_error": "",
    }
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(json.dumps(payload), encoding="utf-8")


def _make_provider(
    tmp_path: Path, verify: Any
) -> tuple[CnncAuthProvider, dict[str, int]]:
    calls = {"verify": 0, "harvest": 0, "exchange": 0}

    def counted_verify(at: str, timeout: float = 30.0) -> bool:
        calls["verify"] += 1
        return verify(at, timeout)

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=(),
        harvest_func=lambda **_kw: calls.__setitem__("harvest", calls["harvest"] + 1)
        or (_ for _ in ()).throw(AssertionError("preflight must not harvest")),
        exchange_func=lambda *_a, **_kw: calls.__setitem__(
            "exchange", calls["exchange"] + 1
        )
        or (_ for _ in ()).throw(AssertionError("preflight must not exchange")),
        verify_func=counted_verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    return provider, calls


def _state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


# --------------------------------------------------------------- WAF 412 path


def test_preflight_preserves_waf_412_status(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise CnncAuthError(CnncAuthStatus.CNNC_WAF_CONTEXT_STALE, "WAF 412")

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(provider)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert status != CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["harvest"] == 0 and calls["exchange"] == 0
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert state["access_token"] == TOKEN
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0
    # 与权威分类一致：WAF 是瞬时状态、允许自动恢复，但暂停当前业务。
    cls = classify_auth_status(status)
    assert cls.transient is True
    assert cls.requires_manual_login is False
    assert cls.auto_recover is True
    assert cls.pauses_business is True


def test_preflight_waf_412_after_transient_cooldown_not_downgraded_to_retry(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise CnncAuthError(CnncAuthStatus.CNNC_WAF_CONTEXT_STALE, "WAF 412")

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(
        provider,
        status=CnncAuthStatus.AUTH_RETRY_FAILED,
        seconds_since_failure=1000.0,
    )

    status = provider.preflight_check()

    assert status == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert status != CnncAuthStatus.AUTH_RETRY_FAILED
    assert calls["verify"] == 1
    assert _state(provider)["last_status"] == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert provider.get_status()["login_required"] is False


class _FakeOpener:
    def __init__(self, event: BaseException) -> None:
        self.event = event
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request, timeout: float = 60):
        self.requests.append(request)
        raise self.event


def test_business_request_waf_412_during_transient_cooldown_not_downgraded(tmp_path):
    """冷却期内的业务 412 必须落 WAF 状态，而不是继续显示原瞬时失败/正常。"""
    provider, _calls = _make_provider(tmp_path, lambda _a, _t: True)
    _seed_state(
        provider,
        status=CnncAuthStatus.AUTH_RETRY_FAILED,
        seconds_since_failure=100.0,
    )
    failure_at = _state(provider)["last_failure_at"]
    opener = _FakeOpener(
        urllib.error.HTTPError(QUERY_URL, 412, "Precondition Failed", {}, None)
    )

    with pytest.raises(CnncAuthError) as caught:
        provider.request_json_cnnc(
            lambda: urllib.request.Request(QUERY_URL, method="GET"),
            read_only=True,
            opener=opener,
            allow_refresh=True,
        )

    assert caught.value.status == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert state["last_failure_at"] == failure_at
    assert state["access_token"] == TOKEN
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert view["login_required"] is False


# ------------------------------------- persisted dead login not cleared by net


def test_preflight_preserves_confirmed_sso_login_required_on_network_error(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise CnncAuthError(
            CnncAuthStatus.AUTH_RETRY_FAILED, "transient network error"
        )

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(
        provider,
        status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        seconds_since_failure=1000.0,  # 冷却已过期，会真正尝试 verify
    )
    failure_before = _state(provider)["last_failure_at"]

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert status != CnncAuthStatus.AUTH_RETRY_FAILED
    assert calls["verify"] == 1
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["last_failure_at"] == failure_before
    assert state["access_token"] == TOKEN
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is True


def test_preflight_preserves_confirmed_sso_on_urlerror(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise urllib.error.URLError("network unreachable")

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(
        provider,
        status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        seconds_since_failure=1000.0,
    )

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["verify"] == 1
    assert provider.get_status()["login_required"] is True
    assert _state(provider)["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED


# ------------------------------------------- known transient CnncAuthError kept


def test_preflight_preserves_known_transient_cnnc_auth_error_status(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise CnncAuthError(
            CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED, "deadline"
        )

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(provider)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED
    assert status != CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["verify"] == 1
    assert _state(provider)["last_status"] == CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED
    assert provider.get_status()["login_required"] is False


# ---------------------------------------------- unknown program exception path


def test_preflight_unknown_exception_stays_transient_with_safe_diagnostics(
    tmp_path, caplog
):
    def verify(_at: str, _timeout: float) -> bool:
        raise TypeError("AT-SECRET Cookie-SECRET Authorization: Bearer SECRET")

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(provider)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["verify"] == 1
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert "TypeError" in state["last_error"]
    assert "verify" in state["last_error"]  # 调用位置可定位
    assert "AT-SECRET" not in state["last_error"]
    assert "Cookie-SECRET" not in state["last_error"]
    assert "Bearer SECRET" not in state["last_error"]
    assert "AT-SECRET" not in caplog.text
    assert "Cookie-SECRET" not in caplog.text
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert view["login_required"] is False


def test_preflight_unknown_exception_never_clears_confirmed_manual_login(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise AttributeError("buggy verify")

    provider, _calls = _make_provider(tmp_path, verify)
    _seed_state(
        provider,
        status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        seconds_since_failure=1000.0,
    )

    status = provider.preflight_check()

    # 未知程序异常不能把已确认的死登录降级为普通重试。
    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is True
    assert _state(provider)["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED


# ------------------------------------------------------ no extra network calls


def test_preflight_normal_auth_cached_adds_no_network_request(tmp_path):
    def verify(_at: str, _timeout: float) -> bool:
        raise AssertionError("cached healthy auth must not verify")

    provider, calls = _make_provider(tmp_path, verify)
    _seed_state(
        provider,
        last_verify_at=datetime.now(timezone.utc).isoformat(),
    )

    assert provider.preflight_check() == CnncAuthStatus.OK
    assert calls == {"verify": 0, "harvest": 0, "exchange": 0}
    assert provider.get_status()["status"] == CnncAuthStatus.OK
    assert provider.get_status()["login_required"] is False


def test_preflight_future_verify_timestamp_cannot_extend_cache(tmp_path):
    """未来 last_verify_at（时钟回拨/损坏）不得让 6 小时验证缓存无限有效。"""
    provider, calls = _make_provider(tmp_path, lambda _at, _timeout: False)
    future = (datetime.now(timezone.utc) + timedelta(days=3650)).isoformat()
    _seed_state(provider, last_verify_at=future)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AT_VERIFY_FAILED
    assert calls["verify"] == 1
    assert provider.get_status()["status"] != CnncAuthStatus.OK
