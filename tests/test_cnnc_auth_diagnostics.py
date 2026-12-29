# -*- coding: utf-8 -*-
"""AUTH-10 回归：未知程序异常的安全诊断、异常链与诊断通道故障隔离。

第二轮审计确认：安全诊断只覆盖 preflight；refresh 中的 TypeError /
AttributeError / RuntimeError 等未知异常仍直接传播且不记录诊断；同时
``_record_failure_event`` 把 ``str(exc)`` 原样写入 state 与 ledger，安全不变量
依赖异常消息恰好不含凭证。

本文件验证：

* preflight 与 refresh 对未知异常使用一致的安全诊断（异常类型 + 调用位置）；
* 保留必要异常链（``__cause__`` 类型），但绝不记录原始异常消息内容；
* 敏感测试字符串不出现在日志、state、ledger（也不出现在包装后异常文本）；
* 未知程序异常归瞬时错误（不误判人工登录），并带 ``failure_count`` 有界计数；
* ledger / logger 写入失败不掩盖原始异常。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

TOKEN = "AT-20261214-diagtoken0123456789"
SECRETS = (
    "AT-SECRET-9f8e7d6c",
    "Cookie-SECRET-abc",
    "Authorization: Bearer SECRET-xyz",
    "storage_state-SECRET",
    "curl-SECRET-content",
)
SECRET_MESSAGE = (
    "AT-SECRET-9f8e7d6c Cookie-SECRET-abc Authorization: Bearer SECRET-xyz "
    "storage_state-SECRET curl-SECRET-content"
)


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _provider(
    tmp_path: Path,
    *,
    harvest: Any | None = None,
    exchange: Any | None = None,
    verify: Any | None = None,
    state_status: str | None = None,
) -> tuple[CnncAuthProvider, dict[str, int]]:
    calls = {"harvest": 0, "exchange": 0, "verify": 0}

    def default_harvest(**_kwargs: Any) -> str:
        calls["harvest"] += 1
        return "OC-1-x"

    def default_exchange(_oc: str, timeout: float = 30.0) -> str:
        calls["exchange"] += 1
        return TOKEN

    def default_verify(_at: str, timeout: float = 30.0) -> bool:
        calls["verify"] += 1
        return True

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "state.json",
        ledger_path=tmp_path / "auth" / "ledger.jsonl",
        curl_files=(),
        harvest_func=harvest or default_harvest,
        exchange_func=exchange or default_exchange,
        verify_func=verify or default_verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    if state_status is not None:
        provider.state_path.parent.mkdir(parents=True, exist_ok=True)
        provider.state_path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "access_token": TOKEN,
                    "last_status": state_status,
                    "last_verify_at": "2020-01-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
    return provider, calls


def _state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


def _ledger_text(provider: CnncAuthProvider) -> str:
    path = provider.ledger_path
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _ledger_events(provider: CnncAuthProvider) -> list[dict[str, Any]]:
    text = _ledger_text(provider)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _assert_no_secrets(text: str, where: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into {where}"


# ---------------------------------------------- refresh unknown exception path


@pytest.mark.parametrize("exc_type", [TypeError, AttributeError, RuntimeError])
def test_refresh_unknown_exception_records_safe_diagnostic_with_chain(
    tmp_path, caplog, exc_type
):
    def boom_harvest(**_kwargs: Any) -> str:
        raise exc_type(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, harvest=boom_harvest)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh(force=True)

    exc = caught.value
    assert exc.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert exc.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert isinstance(exc.__cause__, exc_type)  # 保留必要异常链
    assert exc_type.__name__ in str(exc)
    assert "boom_harvest" in str(exc)  # 调用位置可定位
    _assert_no_secrets(str(exc), "raised exception message")

    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert exc_type.__name__ in state["last_error"]
    assert "boom_harvest" in state["last_error"]
    _assert_no_secrets(state["last_error"], "state.last_error")
    assert int(state.get("failure_count") or 0) >= 1

    ledger_text = _ledger_text(provider)
    assert exc_type.__name__ in ledger_text
    assert "boom_harvest" in ledger_text
    _assert_no_secrets(ledger_text, "ledger")

    assert exc_type.__name__ in caplog.text
    _assert_no_secrets(caplog.text, "logs")
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert view["login_required"] is False


@pytest.mark.parametrize("exc_type", [TypeError, AttributeError, RuntimeError])
def test_refresh_unknown_exception_in_verify_records_safe_diagnostic(
    tmp_path, caplog, exc_type
):
    def boom_verify(_at: str, timeout: float = 30.0) -> bool:
        raise exc_type(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, verify=boom_verify)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh(force=True)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert isinstance(caught.value.__cause__, exc_type)
    state = _state(provider)
    assert exc_type.__name__ in state["last_error"]
    assert "boom_verify" in state["last_error"]
    for text, where in (
        (state["last_error"], "state"),
        (_ledger_text(provider), "ledger"),
        (caplog.text, "logs"),
    ):
        _assert_no_secrets(text, where)


def test_refresh_unknown_exception_during_state_read_is_diagnosed(tmp_path):
    provider, _calls = _provider(tmp_path)

    def broken_read():
        raise RuntimeError(SECRET_MESSAGE)

    provider._read_state = broken_read

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh(force=True)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert "broken_read" in str(caught.value)
    _assert_no_secrets(str(caught.value), "raised exception")
    ledger_text = _ledger_text(provider)
    assert "RuntimeError" in ledger_text
    _assert_no_secrets(ledger_text, "ledger")


def test_refresh_known_cnnc_error_message_secret_not_persisted(tmp_path, caplog):
    def sso_harvest(**_kwargs: Any) -> str:
        raise CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, harvest=sso_harvest)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh(force=True)

    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    _assert_no_secrets(state["last_error"], "state")
    _assert_no_secrets(_ledger_text(provider), "ledger")
    _assert_no_secrets(caplog.text, "logs")
    assert provider.get_status()["login_required"] is True


# --------------------------------------------- preflight unknown exception path


@pytest.mark.parametrize("exc_type", [TypeError, AttributeError, RuntimeError])
def test_preflight_unknown_exception_same_safe_diagnostic_rules(
    tmp_path, caplog, exc_type
):
    def boom_verify(_at: str, timeout: float = 30.0) -> bool:
        raise exc_type(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, verify=boom_verify, state_status=CnncAuthStatus.OK)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert exc_type.__name__ in state["last_error"]
    assert "boom_verify" in state["last_error"]
    for text, where in (
        (state["last_error"], "state"),
        (_ledger_text(provider), "ledger"),
        (caplog.text, "logs"),
    ):
        _assert_no_secrets(text, where)
    assert provider.get_status()["login_required"] is False


# ----------------------------------------- diagnostic sink failure must not mask


def test_refresh_ledger_io_failure_does_not_mask_original_error(tmp_path, caplog):
    def sso_harvest(**_kwargs: Any) -> str:
        raise CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, "SSO dead")

    provider, _calls = _provider(tmp_path, harvest=sso_harvest)
    # 真实 I/O 故障：ledger 目标是一个目录（打开追加失败）。
    provider.ledger_path.mkdir(parents=True, exist_ok=True)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh(force=True)

    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert _state(provider)["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "ledger write failed" in caplog.text
    _assert_no_secrets(caplog.text, "logs")


def test_refresh_unknown_exception_with_ledger_and_logger_down_still_classified(
    tmp_path, monkeypatch
):
    def boom_harvest(**_kwargs: Any) -> str:
        raise TypeError(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, harvest=boom_harvest)
    provider.ledger_path.mkdir(parents=True, exist_ok=True)

    def broken_warning(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("logger unavailable")

    monkeypatch.setattr(cnnc_auth_core.logger, "warning", broken_warning)

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh(force=True)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert isinstance(caught.value.__cause__, TypeError)
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert "TypeError" in state["last_error"]
    _assert_no_secrets(state["last_error"], "state")


def test_refresh_curl_sync_failure_logs_safe_diagnostic(tmp_path, caplog):
    provider, _calls = _provider(tmp_path)
    logged: list[str] = []
    provider.logger = logged.append

    def broken_sync(_at: str) -> list[str]:
        raise CnncAuthError(CnncAuthStatus.CURL_SYNC_FAILED, SECRET_MESSAGE)

    provider.sync_curl_files = broken_sync  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        token = provider.refresh(force=True)

    assert token == TOKEN
    state = _state(provider)
    assert state["access_token"] == TOKEN
    assert state["last_status"] == CnncAuthStatus.REFRESHED
    events = _ledger_events(provider)
    sync_events = [e for e in events if e.get("event") == CnncAuthStatus.CURL_SYNC_FAILED]
    assert sync_events
    for text, where in (
        (json.dumps(sync_events, ensure_ascii=False), "ledger sync event"),
        ("\n".join(logged), "provider logger"),
        (caplog.text, "logs"),
        (_ledger_text(provider), "ledger"),
    ):
        _assert_no_secrets(text, where)


# ------------------------------------------- bounded repeated diagnostics count


def test_repeated_programmatic_exceptions_bounded_and_counted(tmp_path):
    def boom_harvest(**_kwargs: Any) -> str:
        raise TypeError(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, harvest=boom_harvest)

    for _ in range(3):
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh(force=True)
        assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
        assert len(str(caught.value)) < 600

    state = _state(provider)
    assert int(state.get("failure_count") or 0) == 3
    assert "TypeError" in state["last_error"]
    assert len(state["last_error"]) <= 500
    _assert_no_secrets(_ledger_text(provider), "ledger")
    assert _ledger_text(provider).count("\n") == 3  # 每次失败一条有界事件


def test_publish_manual_token_ledger_failure_does_not_mask_publish(tmp_path, caplog):
    provider, _calls = _provider(tmp_path)
    provider.ledger_path.mkdir(parents=True, exist_ok=True)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        token = provider.publish_manual_token(TOKEN)

    assert token == TOKEN
    state = _state(provider)
    assert state["access_token"] == TOKEN
    assert state["last_status"] == CnncAuthStatus.REFRESHED
    assert "ledger write failed" in caplog.text
    _assert_no_secrets(caplog.text, "logs")


def test_refresh_unknown_exception_diagnostic_write_respects_refresh_lock(tmp_path):
    """已知刷新锁被其他线程持有时，未知异常诊断不得无锁改写 state。

    旧实现直接调用要求持锁的 ``_record_failure_event``，在异常已离开
    ``_locked()`` 后仍做无锁 state 读-改-写，可能覆盖并发发布的新 Token。
    """
    provider, _calls = _provider(tmp_path, state_status=CnncAuthStatus.OK)
    real_read = provider._read_state
    calls = {"n": 0}

    def flaky_read():
        calls["n"] += 1
        if calls["n"] == 1:
            raise TypeError(SECRET_MESSAGE)
        return real_read()

    provider._read_state = flaky_read
    provider.lock_wait_seconds = 0.05
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        lock = cnnc_auth_core._thread_lock(provider._lock_path())
        with lock:
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    try:
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh(force=True)
        assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
        assert isinstance(caught.value.__cause__, TypeError)
        # 其他线程持锁期间不得无锁改写 state；原 Token/健康状态保持完整。
        state = _state(provider)
        assert state["last_status"] == CnncAuthStatus.OK
        assert state["access_token"] == TOKEN
        # ledger 诊断不依赖 state 锁，仍记录安全定位信息。
        ledger_text = _ledger_text(provider)
        assert "TypeError" in ledger_text
        _assert_no_secrets(ledger_text, "ledger")
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
