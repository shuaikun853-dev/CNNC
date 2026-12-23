# -*- coding: utf-8 -*-
"""AUD-04 回归：持久化损坏 Token 绝不能返回业务，也不能仅凭缓存判定健康。

第三轮独立审计确认：state 中保存 ``AT-abc`` 这类不符合 ``is_access_token()``
的 Token，同时 ``last_status=CNNC_AUTH_OK`` 且 ``last_verify_at`` 很近时：
``get_access_token()`` 直接返回坏 Token、``get_status()`` 显示健康、
``preflight_check()`` 命中 6 小时成功缓存并跳过真正验证。

本文件验证（真实 state/cURL 文件 + 真实 provider 公开接口）：

* 空/截断/非字符串/非法 Token 永不返回、永不显示健康、永不命中成功缓存；
* 损坏 Token 触发恢复流程；cURL 有合法 Token 时通过正常 bootstrap 替换；
* 无有效恢复来源时返回瞬时可重试状态，不误判为必须人工登录；
* 不删除原 state 文件；合法 Token 正常路径保持。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
    is_access_token,
)

VALID_TOKEN = "AT-20261216-validtoken0123456789"
QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _write_curl(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "curl '%s' -b 'a=1; token=%s; b=2' -H 'access-token: %s'"
        % (QUERY_URL, token, token),
        encoding="utf-8",
    )
    return path


def _provider(
    tmp_path: Path, *, curl_files: tuple[Path, ...] = ()
) -> tuple[CnncAuthProvider, list[str]]:
    verify_calls: list[str] = []

    def verify(at: str, timeout: float = 30.0) -> bool:
        verify_calls.append(at)
        return True

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=tuple(curl_files),
        harvest_func=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected harvest")
        ),
        exchange_func=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected exchange")
        ),
        verify_func=verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    return provider, verify_calls


def _seed_invalid_state(
    provider: CnncAuthProvider,
    bad_token: Any,
    *,
    last_verify_at: str | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    payload = {
        "schema": 1,
        "access_token": bad_token,
        "obtained_at": (now - timedelta(hours=1)).isoformat(),
        "source": "manual-portal",
        "last_status": CnncAuthStatus.OK,
        "last_verify_at": last_verify_at or now.isoformat(),
        "last_failure_at": "",
        "failure_type": "",
        "last_error": "",
    }
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    "bad_token",
    [
        "AT-abc",
        "AT-20261216-trunc",
        "",
        None,
        12345,
        {"unexpected": "object"},
    ],
    ids=["short", "truncated", "empty", "none", "int", "object"],
)
def test_invalid_persisted_token_is_never_returned_or_reported_healthy(
    tmp_path, bad_token
):
    provider, verify_calls = _provider(tmp_path)
    _seed_invalid_state(provider, bad_token)
    assert not is_access_token(bad_token)  # 前提：确实不是合法 Token

    view = provider.get_status()
    assert view["status"] != CnncAuthStatus.OK
    assert view["status"] in TRANSIENT_AUTH_STATUSES
    assert view["login_required"] is False

    with pytest.raises(CnncAuthError) as caught:
        provider.get_access_token()
    assert caught.value.status in TRANSIENT_AUTH_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert verify_calls == []

    status = provider.preflight_check()
    assert status != CnncAuthStatus.OK
    assert status in TRANSIENT_AUTH_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert verify_calls == []  # 坏 Token 不得被拿去验证/命中缓存
    # 原 state 文件保留（不得静默删除或覆盖掉整个文件）。
    assert provider.state_path.exists()
    saved = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert saved["last_status"] != CnncAuthStatus.OK
    assert provider.get_status()["status"] in TRANSIENT_AUTH_STATUSES


@pytest.mark.parametrize("mode", ["get_access_token", "preflight"])
def test_invalid_persisted_token_recovers_from_valid_curl_token(
    tmp_path, mode
):
    provider, verify_calls = _provider(tmp_path)
    curl = _write_curl(tmp_path / "detail_request.curl", VALID_TOKEN)
    provider.curl_files = (curl,)
    _seed_invalid_state(provider, "AT-abc")

    before = provider.get_status()
    assert before["status"] in TRANSIENT_AUTH_STATUSES
    assert before["login_required"] is False

    if mode == "get_access_token":
        assert provider.get_access_token() == VALID_TOKEN
    else:
        assert provider.preflight_check() == CnncAuthStatus.OK
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == VALID_TOKEN
    assert state["last_status"] in {
        CnncAuthStatus.OK,
        CnncAuthStatus.REFRESHED,
    }
    assert all(call == VALID_TOKEN for call in verify_calls)
    assert provider.get_status()["status"] in {
        CnncAuthStatus.OK,
        CnncAuthStatus.REFRESHED,
    }
    assert provider.get_status()["login_required"] is False


def test_invalid_token_with_future_verify_timestamp_does_not_hit_cache(
    tmp_path,
):
    provider, verify_calls = _provider(tmp_path)
    future = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    _seed_invalid_state(provider, "AT-abc", last_verify_at=future)

    status = provider.preflight_check()
    assert status in TRANSIENT_AUTH_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert verify_calls == []
    assert provider.get_status()["status"] not in {
        CnncAuthStatus.OK,
        CnncAuthStatus.REFRESHED,
    }


def test_valid_persisted_token_normal_path_is_unchanged(tmp_path):
    provider, verify_calls = _provider(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": VALID_TOKEN,
                "last_status": CnncAuthStatus.OK,
                "last_verify_at": now,
                "obtained_at": now,
            }
        ),
        encoding="utf-8",
    )

    assert provider.get_access_token() == VALID_TOKEN
    assert provider.get_status()["status"] == CnncAuthStatus.OK
    assert provider.get_status()["login_required"] is False
    assert provider.preflight_check() == CnncAuthStatus.OK
    assert verify_calls == []  # 正常成功缓存仍为零网络
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == VALID_TOKEN
    assert state["last_status"] == CnncAuthStatus.OK


def test_refresh_double_check_never_returns_corrupt_persisted_token(tmp_path):
    """AUD-04：refresh 锁内双检复用“已更新 Token”时也必须先校验 Token 形态。"""
    stale_observed = "AT-20261216-oldobserved01234567"
    provider, _verify_calls = _provider(tmp_path)
    _seed_invalid_state(provider, "AT-abc")

    def unavailable_harvest(**_kwargs: Any) -> str:
        raise CnncAuthError(
            CnncAuthStatus.AUTH_RETRY_FAILED, "harvest unavailable"
        )

    provider._harvest = unavailable_harvest

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh(stale_access_token=stale_observed)

    assert caught.value.status in TRANSIENT_AUTH_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["status"] in TRANSIENT_AUTH_STATUSES
