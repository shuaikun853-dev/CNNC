# -*- coding: utf-8 -*-
"""CNNC 认证异常恢复回归（2026-12-14）。

根因（P1）：``CnncAuthProvider.preflight_check()`` 把所有 bootstrap 异常统一
改写成 ``BROWSER_START_FAILED``，而该状态在 ``app.services.cnnc_auth_outage``
里被当作"死凭证"（需要人工重登）。于是 Token 获取超时、网络抖动、锁竞争等
瞬时异常被持久化成人工登录条件，本来可以自动恢复的 tick 进入 WAITING_USER。

本文件只通过公开接口锁定业务语义：

* A 无凭证            -> SSO_LOGIN_REQUIRED，login_required=True
* B Token 获取超时    -> 可重试异常；凭证保留；下一次 preflight 重新尝试并恢复
* C 网络连接异常      -> 可重试，绝不进入死凭证分类
* D 真正的 401/3333   -> 人工登录；不恢复旧 SSO/OC 抓取
* E WAF 412           -> 独立 WAF 状态；不刷新 Token；不要求重登
* F 正常登录态        -> OK，不重复登录、不多余刷新
* G DETAIL 传播       -> 瞬时认证异常保持可恢复，下一 tick 能重新领取执行
"""

from __future__ import annotations

import json
import logging
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services.cnnc_auth_outage import (
    auth_outage_type_name_from_error_text,
    is_auth_outage_exception,
)
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.incremental_audit_closeout import _closeout_failure_class
from app.services.incremental_audit_runtime import (
    CnncAuthUnavailable,
    RuntimeResult,
    _batch_result_metadata,
)
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    _is_retryable_detail_failure,
    _safe_error,
    run_incremental_tick,
)
from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

AT = "AT-20261214-abcdef0123456789"
QUERY_URL = "https://one.cnncecp.com/emp/onecode/improxy/iio2/quasiStandardCommodityDocumentModel/query"


# --------------------------------------------------------------------- fakes


class _FakeHeaders:
    def get_content_charset(self) -> str:
        return "utf-8"


class _FakeResponse:
    headers = _FakeHeaders()

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _NoNetworkOpener:
    """provider 默认依赖不得触网。"""

    def open(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("tests must not perform real network I/O")


class _FakeOpener:
    """按序返回预设 payload / 异常，并记录收到的请求。"""

    def __init__(self, events: list[Any]) -> None:
        self.events = list(events)
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request, timeout: float = 60) -> _FakeResponse:
        self.requests.append(request)
        event = self.events.pop(0)
        if isinstance(event, BaseException):
            raise event
        return _FakeResponse(event)


# -------------------------------------------------------------------- helpers


def _make_provider(
    tmp_path: Any, *, curl_files: tuple = (), verify_result: bool = True
) -> tuple[CnncAuthProvider, dict[str, int]]:
    calls = {"harvest": 0, "exchange": 0, "verify": 0}

    def harvest(**_kwargs: object) -> str:
        calls["harvest"] += 1
        raise AssertionError("preflight must not start a browser harvest")

    def exchange(_oc: str, timeout: float = 30.0) -> str:
        calls["exchange"] += 1
        raise AssertionError("preflight must not exchange an OC code")

    def verify(_at: str, timeout: float = 30.0) -> bool:
        calls["verify"] += 1
        return verify_result

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=tuple(curl_files),
        harvest_func=harvest,
        exchange_func=exchange,
        verify_func=verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    return provider, calls


def _seed_state(provider: CnncAuthProvider, **fields: Any) -> None:
    payload: dict[str, Any] = {
        "schema": 1,
        "access_token": AT,
        "last_status": CnncAuthStatus.OK,
    }
    payload.update(fields)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(json.dumps(payload), encoding="utf-8")


def _state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


def _query_request() -> urllib.request.Request:
    return urllib.request.Request(QUERY_URL, method="GET")


# ---------------------------------------------------- A: no credential at all


def test_case_a_no_credentials_requires_manual_login(tmp_path):
    provider, calls = _make_provider(tmp_path)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is True
    assert provider.get_status()["access_token_redacted"] == ""
    assert _state(provider)["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    # 无凭证不是普通网络异常，也不是"浏览器启动失败"。
    assert status != CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.BROWSER_START_FAILED
    assert calls == {"harvest": 0, "exchange": 0, "verify": 0}


# ------------------------------------------- B: transient token fetch timeout


def test_case_b_bootstrap_timeout_is_transient_and_kept_retryable(tmp_path, monkeypatch):
    curl = tmp_path / "detail_request.curl"
    curl.write_text(
        "curl '%s' -H 'access-token: %s'" % (QUERY_URL, AT), encoding="utf-8"
    )
    before = curl.read_bytes()
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    real = provider.get_access_token
    attempts = {"n": 0}

    def flaky_get_access_token(*args: object, **kwargs: object) -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TimeoutError("token bootstrap timed out")
        return real(*args, **kwargs)

    monkeypatch.setattr(provider, "get_access_token", flaky_get_access_token)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert provider.get_status()["login_required"] is False
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert "TimeoutError" in state["last_error"]
    # 已有登录态/凭证不能被瞬时异常删除或覆盖。
    assert curl.read_bytes() == before
    # 持久化后的瞬时状态不得被分类成"死凭证/需人工重登"。
    outage = CnncAuthUnavailable("CNNC auth unavailable: token fetch failed", status=status)
    assert is_auth_outage_exception(outage) is True  # 仍然停止/退款当前 sweep
    assert auth_outage_type_name_from_error_text(_safe_error(outage)) is None
    assert _is_retryable_detail_failure(outage) is True

    # 下一次调度必须能重新执行认证检查并恢复，而不是永久卡在人工登录。
    assert provider.preflight_check() == CnncAuthStatus.OK
    assert attempts["n"] == 2
    assert provider.get_status()["access_token_redacted"].startswith(AT[:7])
    assert provider.get_status()["login_required"] is False
    assert curl.read_bytes() == before


# ------------------------------------------------ C: network connection errors


@pytest.mark.parametrize(
    "transient",
    [urllib.error.URLError("network unreachable"), ConnectionError("connection reset")],
    ids=["urlerror", "connectionerror"],
)
def test_case_c_network_failure_is_retryable_not_a_dead_credential(tmp_path, monkeypatch, transient):
    provider, _calls = _make_provider(tmp_path)

    def failing_get_access_token(*_args: object, **_kwargs: object) -> str:
        raise transient

    monkeypatch.setattr(provider, "get_access_token", failing_get_access_token)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert provider.get_status()["login_required"] is False
    assert _state(provider)["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    outage = CnncAuthError(status, "token fetch failed")
    assert is_auth_outage_exception(outage) is True
    assert _is_retryable_detail_failure(outage) is True
    assert auth_outage_type_name_from_error_text(_safe_error(outage)) is None


def test_case_c_browser_infra_failure_is_not_a_login_prompt(tmp_path):
    """harvest 子进程启动/超时只影响本 tick，Dashboard 不得要求人工登录。"""
    provider, _calls = _make_provider(tmp_path)
    _seed_state(provider, last_status=CnncAuthStatus.BROWSER_START_FAILED)

    view = provider.get_status()

    assert view["status"] == CnncAuthStatus.BROWSER_START_FAILED
    assert view["login_required"] is False


# ------------------------------------------------------- D: real 401 / 3333


@pytest.mark.parametrize(
    "event",
    [
        urllib.error.HTTPError(QUERY_URL, 401, "Unauthorized", {}, None),
        {"rspCode": "3333", "rspDesc": "OPS认证失败"},
    ],
    ids=["http-401", "rspcode-3333"],
)
def test_case_d_real_rejection_requires_manual_login_without_legacy_harvest(tmp_path, event):
    provider, calls = _make_provider(tmp_path)
    _seed_state(provider)
    opener = _FakeOpener([event])

    with pytest.raises(CnncAuthError) as caught:
        provider.request_json_cnnc(
            _query_request, read_only=True, opener=opener, allow_refresh=False
        )

    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is True
    # 新门户语义：不启动旧 SSO/OC 浏览器抓取，也不自动重试。
    assert calls == {"harvest": 0, "exchange": 0, "verify": 0}
    assert len(opener.requests) == 1
    assert _state(provider)["access_token"] == AT
    assert (
        auth_outage_type_name_from_error_text(_safe_error(caught.value))
        == "CnncAuthError"
    )


# ------------------------------------------------------------------ E: WAF 412


def test_case_e_waf_412_is_an_independent_state_without_token_refresh(tmp_path):
    provider, calls = _make_provider(tmp_path)
    _seed_state(provider)
    opener = _FakeOpener(
        [urllib.error.HTTPError(QUERY_URL, 412, "Precondition Failed", {}, None)]
    )

    with pytest.raises(CnncAuthError) as caught:
        provider.request_json_cnnc(
            _query_request, read_only=True, opener=opener, allow_refresh=False
        )

    assert caught.value.status == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
    assert len(opener.requests) == 1  # 412 不触发 Token 刷新/重试
    assert provider.get_status()["login_required"] is False
    assert _state(provider)["access_token"] == AT
    assert calls == {"harvest": 0, "exchange": 0, "verify": 0}
    # WAF 上下文失效不是"死凭证"，不得要求人工重新登录。
    assert auth_outage_type_name_from_error_text(_safe_error(caught.value)) is None


# ------------------------------------------------------- F: healthy login state


def test_case_f_healthy_session_passes_preflight_without_login_work(tmp_path):
    provider, calls = _make_provider(tmp_path)
    verified_at = datetime.now(timezone.utc).isoformat()
    _seed_state(provider, last_verify_at=verified_at)

    assert provider.preflight_check() == CnncAuthStatus.OK
    assert provider.get_status()["login_required"] is False
    # 6 小时验证缓存窗口内零网络调用、零浏览器、零刷新。
    assert calls == {"harvest": 0, "exchange": 0, "verify": 0}
    assert _state(provider)["access_token"] == AT


def test_case_f_stale_verify_revalidates_without_refreshing(tmp_path):
    provider, calls = _make_provider(tmp_path)
    _seed_state(provider, last_verify_at="2020-01-01T00:00:00+00:00")

    assert provider.preflight_check() == CnncAuthStatus.OK
    assert calls == {"harvest": 0, "exchange": 0, "verify": 1}
    assert _state(provider)["access_token"] == AT


# ------------------------------------------------- G: DETAIL auth propagation

DATE = "2026-08-11"
WALL_NOW = datetime(2026, 8, 11, 10, 1, tzinfo=timezone.utc)


def _row(value: str, sku: str) -> dict[str, Any]:
    return {
        "vCommodityId": value,
        "documentId": value,
        "skuId": sku,
        "extLink": "",
        "fourCategoryId": "cat",
        "list_reference_price": "10",
        "queryStr": "title-%s" % value,
        "skuName": "title-%s" % value,
    }


def _observation(rows: list[dict[str, Any]]) -> DiscoveredState:
    return DiscoveredState(
        observed_at=WALL_NOW,
        headers=["vCommodityId"],
        rows=list(rows),
        source_fingerprints=["source-%s" % row["vCommodityId"] for row in rows],
        customer_fingerprints=["customer-%s" % row["fourCategoryId"] for row in rows],
        evidence={"saas_count": len(rows), "customer_count": len(rows)},
    )


def _config(**overrides: Any) -> TickConfig:
    values = dict(
        business_date=DATE,
        runtime_budget_seconds=120,
        heavy_work_reserve_seconds=5,
        lease_ttl_seconds=90,
        detail_max_attempts=3,
        source_stability_seconds=0.0,
    )
    values.update(overrides)
    return TickConfig(**values)


def _deps(rows: list[dict[str, Any]], detail: Any) -> TickDependencies:
    def model(_row: Any, _timeout: float) -> dict[str, Any]:
        return {
            "match_result": "SAME",
            "confidence": 0.95,
            "model_match": "exact",
            "reason": "一致",
        }

    return TickDependencies(
        discover=lambda _timeout: _observation(rows),
        harvest=lambda _jobs, _timeout: {},
        detail=detail,
        model=model,
        wall_clock=lambda: WALL_NOW,
    )


def _detail_work(store: DailyAuditStore) -> list[dict[str, Any]]:
    token = store.acquire_lease(DATE, "auth-transient-inspect", 30)
    try:
        return [dict(row) for row in store.list_stage_work(token, stage="DETAIL")]
    finally:
        store.release_lease(token)


@pytest.mark.parametrize(
    "status",
    [
        "BROWSER_START_FAILED",
        "AUTH_RETRY_FAILED",
        "AUTH_REFRESH_DEADLINE_EXCEEDED",
    ],
)
def test_case_g_transient_auth_outage_keeps_detail_retryable(tmp_path, status):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2")]
    calls: list[str] = []

    def failing_detail(row: Any, _timeout: float) -> dict[str, Any]:
        calls.append(str(row["vCommodityId"]))
        raise CnncAuthUnavailable(
            "CNNC auth unavailable: token fetch failed", status=status
        )

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    summary = run_incremental_tick(store, lock, _config(), _deps(rows, failing_detail))

    # 全局认证中断：只尝试一行，不逐行 hammer。
    assert calls == ["doc-1"]
    assert summary.outcome == "FAILED"
    # 瞬时认证异常不是"等人工重登"，不得让 closeout/状态机进入 auth 类别。
    assert _closeout_failure_class(summary) != "auth"
    view, _detail, _artifact, _next = _batch_result_metadata(
        RuntimeResult(summary), command="tick"
    )
    assert view == "BLOCKED"
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["state"] == "RETRYABLE_FAILED"
    # attempt 已退款：瞬时异常不能把 DETAIL 消耗成 TERMINAL_FAILED。
    assert works[0]["attempts"] == 0
    assert works[0]["result_json"] is None

    # 异常消失后的下一 tick 必须能重新领取并执行同一行。
    calls.clear()

    def healthy_detail(row: Any, _timeout: float) -> dict[str, Any]:
        calls.append(str(row["vCommodityId"]))
        return {
            "customerPrice": "9.90",
            "customerPriceStatus": "OK",
            "customerPriceSource": "DETAIL",
            "customerPriceWarning": "",
            "customerPriceEvidence": "detail",
        }

    run_incremental_tick(store, lock, _config(), _deps(rows, healthy_detail))

    assert calls[0] == "doc-1"
    assert set(calls) == {"doc-1", "doc-2"}
    works = _detail_work(store)
    assert {work["state"] for work in works} == {"SUCCESS"}
    assert {int(work["attempts"]) for work in works} == {1}


# ------------------------------------- H: cURL credential file read failures


def _fail_read_text(monkeypatch: Any, target: Path, exc: OSError) -> None:
    """只让指定 cURL 文件的 read_text 抛异常，其余文件访问保持真实。"""
    original = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == target:
            raise exc
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)


def test_case_h_all_curl_files_missing_requires_manual_login(tmp_path):
    missing = (tmp_path / "missing-a.curl", tmp_path / "missing-b.curl")
    provider, _calls = _make_provider(tmp_path, curl_files=missing)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is True


def test_case_i_curl_permission_error_is_retryable_not_login(tmp_path, monkeypatch):
    curl = tmp_path / "detail_request.curl"
    curl.write_text("curl 'https://example.invalid'", encoding="utf-8")
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    _fail_read_text(monkeypatch, curl, PermissionError("sharing violation"))

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is False
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert "PermissionError" in state["last_error"]


def test_case_i_status_projection_does_not_require_login_on_curl_read_failure(
    tmp_path, monkeypatch
):
    curl = tmp_path / "detail_request.curl"
    curl.write_text("curl 'https://example.invalid'", encoding="utf-8")
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    _fail_read_text(monkeypatch, curl, PermissionError("file is locked"))

    view = provider.get_status()

    assert view["status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert view["login_required"] is False


def test_case_i_curl_oserror_is_retryable_not_no_credential(tmp_path, monkeypatch):
    curl = tmp_path / "detail_request.curl"
    curl.write_text("curl 'https://example.invalid'", encoding="utf-8")
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    _fail_read_text(monkeypatch, curl, OSError("transient device failure"))

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is False
    assert "OSError" in _state(provider)["last_error"]


def test_case_j_one_curl_read_failure_does_not_hide_another_valid_token(
    tmp_path, monkeypatch
):
    broken = tmp_path / "broken.curl"
    broken.write_text("curl 'https://example.invalid'", encoding="utf-8")
    good = tmp_path / "good.curl"
    good.write_text(
        "curl 'https://example.invalid' -H 'access-token: %s'" % AT,
        encoding="utf-8",
    )
    provider, _calls = _make_provider(tmp_path, curl_files=(broken, good))
    _fail_read_text(monkeypatch, broken, PermissionError("file is locked"))

    token = provider.get_access_token()

    assert token == AT
    state = _state(provider)
    assert state["access_token"] == AT
    assert state["last_status"] == CnncAuthStatus.OK
    assert state["source"] == "bootstrap_from_curl"


# ------------------------------------------ K: safe diagnostics for unknown bugs


def test_case_k_unknown_bootstrap_exception_has_safe_located_diagnostics(
    tmp_path, monkeypatch, caplog
):
    provider, _calls = _make_provider(tmp_path)

    def boom():
        raise TypeError("test diagnostic AT-SECRET Cookie-SECRET")

    monkeypatch.setattr(provider, "get_access_token", lambda **_kwargs: boom())

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is False
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    diagnostic = state["last_error"]
    assert "TypeError" in diagnostic
    assert "boom" in diagnostic  # 出错函数名可定位
    assert "AT-SECRET" not in diagnostic
    assert "Cookie-SECRET" not in diagnostic
    assert "AT-SECRET" not in caplog.text
    assert "Cookie-SECRET" not in caplog.text
    assert "TypeError" in caplog.text


def test_case_k_diagnostic_sink_failure_does_not_mask_original_status(
    tmp_path, monkeypatch, caplog
):
    provider, _calls = _make_provider(tmp_path)

    def broken_read_state():
        raise TypeError("test diagnostic AT-SECRET Cookie-SECRET")

    def broken_record_failure(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("failure-state sink unavailable")

    monkeypatch.setattr(provider, "_read_state", broken_read_state)
    monkeypatch.setattr(provider, "_record_failure", broken_record_failure)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        status = provider.preflight_check()

    assert status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "TypeError" in caplog.text
    assert "broken_read_state" in caplog.text
    assert "AT-SECRET" not in caplog.text
    assert "Cookie-SECRET" not in caplog.text


def test_case_k_logger_failure_does_not_mask_original_status(tmp_path, monkeypatch):
    provider, _calls = _make_provider(tmp_path)

    def boom(**_kwargs: Any) -> str:
        raise TypeError("test diagnostic AT-SECRET Cookie-SECRET")

    def broken_warning(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("logger unavailable")

    monkeypatch.setattr(provider, "get_access_token", boom)
    monkeypatch.setattr(cnnc_auth_core.logger, "warning", broken_warning)

    assert provider.preflight_check() == CnncAuthStatus.AUTH_RETRY_FAILED


def test_case_k_diagnostic_failure_preserves_known_provider_status(
    tmp_path, monkeypatch
):
    provider, _calls = _make_provider(tmp_path)

    def sso_failure(**_kwargs: Any) -> str:
        raise CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, "SSO expired")

    def broken_record_failure(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("failure-state sink unavailable")

    def broken_warning(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("logger unavailable")

    monkeypatch.setattr(provider, "get_access_token", sso_failure)
    monkeypatch.setattr(provider, "_record_failure", broken_record_failure)
    monkeypatch.setattr(cnnc_auth_core.logger, "warning", broken_warning)

    assert provider.preflight_check() == CnncAuthStatus.SSO_LOGIN_REQUIRED


# ------------------------------- L: browser harvest return-code / state mapping


def _no_exchange(*_args: Any, **_kwargs: Any) -> str:
    raise AssertionError("test must not perform a bare OC exchange")


def _make_default_harvest_provider(
    tmp_path: Path, *, verify_result: bool = True
) -> CnncAuthProvider:
    """不注入 harvest：走真实 ``_default_harvest`` 的返回码/异常映射。"""
    return CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=(),
        exchange_func=_no_exchange,
        verify_func=lambda _at, timeout=30.0: verify_result,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _completed_harvest(returncode: int, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["python", "cnnc_auth_browser.py", "harvest"],
        returncode=returncode,
        stdout=stdout,
        stderr="",
    )


def test_case_l_harvest_exit_4_requires_manual_login_not_browser_failure(
    tmp_path, monkeypatch
):
    provider = _make_default_harvest_provider(tmp_path)
    monkeypatch.setattr(
        cnnc_auth_core.subprocess,
        "run",
        lambda *_args, **_kwargs: _completed_harvest(4),
    )

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert caught.value.status != CnncAuthStatus.BROWSER_START_FAILED
    assert "storage_state" in str(caught.value)
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is True


def test_case_l_harvest_browser_start_oserror_is_not_storage_state_missing(
    tmp_path, monkeypatch
):
    provider = _make_default_harvest_provider(tmp_path)

    def fail_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess:
        raise OSError("chrome executable missing")

    monkeypatch.setattr(cnnc_auth_core.subprocess, "run", fail_run)

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status == CnncAuthStatus.BROWSER_START_FAILED
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "storage_state" not in str(caught.value)
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.BROWSER_START_FAILED
    assert view["login_required"] is False


NEW_AT = "AT-20261214-cooldownrecovered012345"


def test_case_m_cooldown_expiry_restarts_browser_and_clears_failure(
    tmp_path, monkeypatch
):
    provider = _make_default_harvest_provider(tmp_path)
    runs = {"n": 0}

    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess:
        runs["n"] += 1
        if runs["n"] == 1:
            raise OSError("chrome executable missing")
        return _completed_harvest(
            0, stdout="OC=OC-20261214-recovered\nAT=%s\n" % NEW_AT
        )

    monkeypatch.setattr(cnnc_auth_core.subprocess, "run", fake_run)

    # 首次浏览器启动失败：真实失败时刻落盘。
    with pytest.raises(CnncAuthError) as first:
        provider.refresh()
    assert first.value.status == CnncAuthStatus.BROWSER_START_FAILED
    state = _state(provider)
    failure_epoch = datetime.fromisoformat(state["last_failure_at"]).timestamp()
    assert abs(datetime.now(timezone.utc).timestamp() - failure_epoch) < 60
    assert provider._sso_cooldown_remaining_seconds(state) > 0.0

    # 冷却期内：直接返回原失败状态，不再启动浏览器。
    with pytest.raises(CnncAuthError) as cooling:
        provider.refresh()
    assert cooling.value.status == CnncAuthStatus.BROWSER_START_FAILED
    assert runs["n"] == 1

    # 模拟 900 秒冷却结束（不改冷却策略、不 sleep）：下一次允许重新启动。
    state["last_failure_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=901)
    ).isoformat()
    provider.state_path.write_text(json.dumps(state), encoding="utf-8")
    assert provider._sso_cooldown_remaining_seconds() == 0.0

    token = provider.refresh()

    assert token == NEW_AT
    assert runs["n"] == 2
    state = _state(provider)
    assert state["access_token"] == NEW_AT
    assert state["last_status"] == CnncAuthStatus.REFRESHED
    assert state["last_failure_at"] == ""
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.REFRESHED
    assert view["login_required"] is False
