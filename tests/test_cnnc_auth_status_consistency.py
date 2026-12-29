# -*- coding: utf-8 -*-
"""AUTH-07 回归：认证状态分类单一权威，Dashboard/Closeout/Provider 结论一致。

第二轮审计确认：``OC_EXCHANGE_FAILED`` 在 ``get_status()`` 中
``login_required=False``，但 Closeout 把它当作 dead credential → ``auth`` →
``WAITING_USER``。同一状态在两个调用方给出相反结论。

修复后：``scripts.cnnc_auth_core.classify_auth_status`` 是唯一权威分类；
Provider（get_status/login_required）、Dashboard（消费 get_status）、Closeout
（``app.services.cnnc_auth_outage`` 委托同一分类）、Runtime 状态投影、Prewarm
读取门禁全部复用。另按真实根因拆分 ``OC_EXCHANGE_FAILED`` 的瞬时与业务失败。
"""

from __future__ import annotations

import json
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services.cnnc_auth_outage import (
    AUTH_OUTAGE_EXCLUDED_STATUSES,
    auth_outage_type_name_from_error_text,
)
from app.services.incremental_audit_closeout import _closeout_failure_class
from app.services.incremental_audit_runtime import (
    CnncAuthUnavailable,
    RuntimeResult,
    _batch_result_metadata,
)
from app.workflows.incremental_price_audit import (
    TickSummary,
    _safe_error,
)
from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import (
    HEALTHY_AUTH_STATUSES,
    MANUAL_LOGIN_AUTH_STATUSES,
    TRANSIENT_AUTH_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
    classify_auth_status,
)

TOKEN = "AT-20261214-consistencytoken012345"
ANON_URL = "https://one.cnncecp.com/cnnc-gateway/pm/n/anon/account/login"

ALL_STATUSES = (
    CnncAuthStatus.OK,
    CnncAuthStatus.REFRESHED,
    CnncAuthStatus.REFRESH_IN_PROGRESS,
    CnncAuthStatus.SSO_LOGIN_REQUIRED,
    CnncAuthStatus.WAF_CHALLENGE_FAILED,
    CnncAuthStatus.BROWSER_START_FAILED,
    CnncAuthStatus.BROWSER_CONNECT_FAILED,
    CnncAuthStatus.OC_NOT_CAPTURED,
    CnncAuthStatus.OC_EXCHANGE_FAILED,
    CnncAuthStatus.AT_VERIFY_FAILED,
    CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED,
    CnncAuthStatus.CURL_SYNC_FAILED,
    CnncAuthStatus.AUTH_RETRY_FAILED,
    CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
    CnncAuthStatus.CNNC_WAF_CONTEXT_STALE,
    CnncAuthStatus.LOGIN_RECOVERY_FAILED,
)


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _provider(tmp_path: Path) -> CnncAuthProvider:
    return CnncAuthProvider(
        state_path=tmp_path / "auth" / "state.json",
        ledger_path=tmp_path / "auth" / "ledger.jsonl",
        curl_files=(),
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _summary(error: str) -> TickSummary:
    return TickSummary("FAILED", (), {}, {}, None, error)


def test_status_vocabulary_partitions_are_authoritative_and_real():
    known = {
        value
        for name, value in vars(CnncAuthStatus).items()
        if name.isupper() and isinstance(value, str)
    }
    assert HEALTHY_AUTH_STATUSES | MANUAL_LOGIN_AUTH_STATUSES | TRANSIENT_AUTH_STATUSES == known
    assert not (HEALTHY_AUTH_STATUSES & MANUAL_LOGIN_AUTH_STATUSES)
    assert not (HEALTHY_AUTH_STATUSES & TRANSIENT_AUTH_STATUSES)
    assert not (MANUAL_LOGIN_AUTH_STATUSES & TRANSIENT_AUTH_STATUSES)
    assert AUTH_OUTAGE_EXCLUDED_STATUSES == frozenset(TRANSIENT_AUTH_STATUSES)


@pytest.mark.parametrize("status", ALL_STATUSES)
def test_single_classification_drives_provider_and_closeout(tmp_path, status):
    provider = _provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps({"schema": 1, "access_token": TOKEN, "last_status": status}),
        encoding="utf-8",
    )
    cls = classify_auth_status(status)

    # Provider / Dashboard: login_required 与权威分类一致。
    view = provider.get_status()
    assert view["status"] == status
    assert view["login_required"] is cls.requires_manual_login

    # Closeout: 只有确认的人工登录失效才归类为 auth。
    text = _safe_error(CnncAuthError(status, "safe diagnostic"))
    outage = auth_outage_type_name_from_error_text(text)
    if cls.requires_manual_login:
        assert outage == "CnncAuthError"
        assert _closeout_failure_class(_summary(text)) == "auth"
        state, detail, _artifact, _next = _batch_result_metadata(
            RuntimeResult(_summary(text)), command="tick"
        )
        assert state == "WAITING_USER"
        assert "CnncAuthError" in detail
    else:
        assert outage is None
        assert _closeout_failure_class(_summary(text)) != "auth"
        state, _detail, _artifact, _next = _batch_result_metadata(
            RuntimeResult(_summary(text)), command="tick"
        )
        assert state != "WAITING_USER"

    # Runtime wrapper（CnncAuthUnavailable(status=...)）必须得到同一结论。
    wrapper_text = _safe_error(CnncAuthUnavailable("CNNC auth unavailable", status=status))
    wrapper_outage = auth_outage_type_name_from_error_text(wrapper_text)
    if cls.requires_manual_login:
        assert wrapper_outage == "CnncAuthUnavailable"
    else:
        assert wrapper_outage is None


def test_oc_exchange_failed_consistent_across_all_callers(tmp_path):
    provider = _provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": TOKEN,
                "last_status": CnncAuthStatus.OC_EXCHANGE_FAILED,
                "last_error": "OC 换 AT 接口返回 success!=true",
            }
        ),
        encoding="utf-8",
    )
    view = provider.get_status()
    assert view["login_required"] is True

    text = _safe_error(
        CnncAuthError(CnncAuthStatus.OC_EXCHANGE_FAILED, "success!=true")
    )
    assert text == "CnncAuthError(OC_EXCHANGE_FAILED)"
    assert auth_outage_type_name_from_error_text(text) == "CnncAuthError"
    assert _closeout_failure_class(_summary(text)) == "auth"
    state, _detail, _artifact, _next = _batch_result_metadata(
        RuntimeResult(_summary(text)), command="tick"
    )
    assert state == "WAITING_USER"


# ----------------------------------------------- OC exchange root-cause split


class _FakeHeaders:
    pass


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _FakeOpener:
    def __init__(self, events: list[Any]) -> None:
        self.events = list(events)

    def open(self, _request: Any, timeout: float = 30.0) -> _FakeResponse:
        event = self.events.pop(0)
        if isinstance(event, BaseException):
            raise event
        if isinstance(event, bytes):
            return _FakeResponse(event)
        return _FakeResponse(json.dumps(event).encode("utf-8"))


def _exchange_provider(tmp_path: Path, events: list[Any]) -> CnncAuthProvider:
    return CnncAuthProvider(
        state_path=tmp_path / "auth" / "state.json",
        ledger_path=tmp_path / "auth" / "ledger.jsonl",
        curl_files=(),
        opener=_FakeOpener(events),
        verify_func=lambda _at, timeout=30.0: True,
        lock_wait_seconds=5.0,
    )


def test_exchange_network_failure_is_transient_not_oc_exchange_failed(tmp_path):
    provider = _exchange_provider(
        tmp_path,
        [
            urllib.error.URLError("network unreachable"),
            urllib.error.URLError("network unreachable"),
        ],
    )

    with pytest.raises(CnncAuthError) as caught:
        provider._default_exchange("OC-1-x", timeout=0.0)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert classify_auth_status(caught.value.status).requires_manual_login is False
    assert auth_outage_type_name_from_error_text(
        _safe_error(caught.value)
    ) is None


def test_exchange_gateway_5xx_after_retry_is_transient(tmp_path):
    provider = _exchange_provider(
        tmp_path,
        [
            urllib.error.HTTPError(ANON_URL, 502, "Bad Gateway", {}, None),
            urllib.error.HTTPError(ANON_URL, 503, "Unavailable", {}, None),
        ],
    )

    with pytest.raises(CnncAuthError) as caught:
        provider._default_exchange("OC-1-x", timeout=0.0)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert auth_outage_type_name_from_error_text(_safe_error(caught.value)) is None


def test_exchange_business_4xx_stays_manual_oc_exchange_failed(tmp_path):
    provider = _exchange_provider(
        tmp_path,
        [urllib.error.HTTPError(ANON_URL, 400, "Bad Request", {}, None)],
    )

    with pytest.raises(CnncAuthError) as caught:
        provider._default_exchange("OC-1-x", timeout=0.0)

    assert caught.value.status == CnncAuthStatus.OC_EXCHANGE_FAILED
    assert classify_auth_status(caught.value.status).requires_manual_login is True
    assert (
        auth_outage_type_name_from_error_text(_safe_error(caught.value))
        == "CnncAuthError"
    )


def test_exchange_success_false_stays_manual_oc_exchange_failed(tmp_path):
    provider = _exchange_provider(
        tmp_path, [{"success": False, "data": {}}]
    )

    with pytest.raises(CnncAuthError) as caught:
        provider._default_exchange("OC-1-x", timeout=0.0)

    assert caught.value.status == CnncAuthStatus.OC_EXCHANGE_FAILED
    assert classify_auth_status(caught.value.status).requires_manual_login is True


def test_exchange_invalid_json_is_transient(tmp_path):
    provider = _exchange_provider(tmp_path, [b"<html>waf challenge</html>"])

    with pytest.raises(CnncAuthError) as caught:
        provider._default_exchange("OC-1-x", timeout=0.0)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert classify_auth_status(caught.value.status).transient is True


def test_exchange_valid_token_still_works(tmp_path):
    valid = "AT-20261214-exchangevalidtoken0123"
    provider = _exchange_provider(
        tmp_path, [{"success": True, "data": {"token": valid}}]
    )

    assert provider._default_exchange("OC-1-x", timeout=0.0) == valid


def test_exchange_invalid_token_shape_stays_manual_oc_exchange_failed(tmp_path):
    provider = _exchange_provider(
        tmp_path, [{"success": True, "data": {"token": "AT-short"}}]
    )

    with pytest.raises(CnncAuthError) as caught:
        provider._default_exchange("OC-1-x", timeout=0.0)

    assert caught.value.status == CnncAuthStatus.OC_EXCHANGE_FAILED


# -------------------------------------- Prewarm gate uses the same classification


def test_prewarm_gate_uses_same_authoritative_classification(tmp_path, monkeypatch):
    """AUTH-07：Prewarm 读取门禁必须与 Provider/Dashboard/Closeout 同一分类结论。"""
    from app.services.customer_prewarm_auth_pause import PrewarmAuthPause
    from scripts import customer_prewarm_scan as cli

    business_date = "2026-12-15"
    provider = type(
        "Provider", (), {"state_path": tmp_path / "auth" / "state.json"}
    )()
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: provider)

    def seed(status: str, *, offset: int) -> None:
        provider.state_path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "access_token": TOKEN,
                    "last_status": status,
                    "last_failure_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )

    # 人工登录状态 + 未知非空状态（fail-safe manual）→ 当前 pass 阻断 + durable arm。
    for index, status in enumerate(
        sorted(MANUAL_LOGIN_AUTH_STATUSES) + ["SOME_NEW_STATUS"]
    ):
        seed(status, offset=index)
        pause = PrewarmAuthPause(
            tmp_path / f"pause-manual-{index}.json", business_date=business_date
        )
        blocked, selected = cli._cnnc_auth_read_gate(pause, business_date)
        assert blocked is True, status
        assert selected is None, status
        assert pause.durable_active(business_date) is True, status

    # 瞬时状态 → 不阻断（允许重新检查认证），绝不 arm durable；无 pause 文件/墓碑。
    for index, status in enumerate(sorted(TRANSIENT_AUTH_STATUSES)):
        seed(status, offset=index)
        pause = PrewarmAuthPause(
            tmp_path / f"pause-transient-{index}.json", business_date=business_date
        )
        blocked, selected = cli._cnnc_auth_read_gate(pause, business_date)
        assert blocked is False, status
        assert selected is provider, status
        assert pause.durable_active(business_date) is False, status
        assert not pause.path.exists(), status
        assert not pause.armed_path.exists(), status

    # 健康状态 → 允许，不 arm durable。
    for index, status in enumerate(sorted(HEALTHY_AUTH_STATUSES)):
        seed(status, offset=index)
        pause = PrewarmAuthPause(
            tmp_path / f"pause-healthy-{index}.json", business_date=business_date
        )
        blocked, selected = cli._cnnc_auth_read_gate(pause, business_date)
        assert blocked is False, status
        assert selected is provider, status
        assert pause.durable_active(business_date) is False, status


# ------------------------------- manual-state preservation reaches the exception


def test_refresh_transient_failure_on_persisted_manual_login_raises_effective_status(
    tmp_path,
):
    """AUTH-06/07：已持久化的人工登录态不被网络异常清除，异常也上抛该状态。

    否则会出现 state/get_status=SSO_LOGIN_REQUIRED（Dashboard 要求登录），
    而抛出的瞬时 CnncAuthError 让 Closeout 判非 auth 的相反结论。
    """
    failure_at = (
        datetime.now(timezone.utc) - timedelta(seconds=901)
    ).isoformat()

    def transient_harvest(**_kwargs: Any) -> str:
        raise CnncAuthError(CnncAuthStatus.AUTH_RETRY_FAILED, "transient network")

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "state.json",
        ledger_path=tmp_path / "auth" / "ledger.jsonl",
        curl_files=(),
        harvest_func=transient_harvest,
        exchange_func=lambda *_a, **_k: TOKEN,
        verify_func=lambda *_a, **_k: True,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": TOKEN,
                "last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
                "last_failure_at": failure_at,
                "last_verify_at": "2020-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    # 状态与异常同为一个 effective 状态，Dashboard/Closeout 结论一致。
    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["last_failure_at"] == failure_at
    assert provider.get_status()["login_required"] is True
    text = _safe_error(caught.value)
    assert text == "CnncAuthError(SSO_LOGIN_REQUIRED)"
    assert _closeout_failure_class(_summary(text)) == "auth"
    result_state, _detail, _artifact, _next = _batch_result_metadata(
        RuntimeResult(_summary(text)), command="tick"
    )
    assert result_state == "WAITING_USER"


def test_ensure_valid_verify_failure_on_persisted_manual_state_raises_effective_status(
    tmp_path,
):
    """verify 失败也不能把异常状态降级成与持久化人工状态不同的分类。"""
    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "state.json",
        ledger_path=tmp_path / "auth" / "ledger.jsonl",
        curl_files=(),
        harvest_func=lambda **_k: TOKEN,
        exchange_func=lambda *_a, **_k: TOKEN,
        verify_func=lambda *_a, **_k: False,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": TOKEN,
                "last_status": CnncAuthStatus.OC_EXCHANGE_FAILED,
                "last_failure_at": (
                    datetime.now(timezone.utc)
                ).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CnncAuthError) as caught:
        provider.ensure_valid(allow_browser_refresh=False)

    assert caught.value.status == CnncAuthStatus.OC_EXCHANGE_FAILED
    assert provider.get_status()["login_required"] is True
    text = _safe_error(caught.value)
    assert _closeout_failure_class(_summary(text)) == "auth"
