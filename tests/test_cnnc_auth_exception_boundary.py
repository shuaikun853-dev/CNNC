# -*- coding: utf-8 -*-
"""AUD-06 回归：未知异常与深层损坏 JSON 的安全边界 + DETAIL 退款。

第三轮独立审计确认：

* 20,000 层嵌套 JSON 触发 ``RecursionError``，``get_status`` /
  ``get_access_token`` 直接抛出、DETAIL 无法识别为认证异常；
* ``ensure_valid`` / ``get_access_token`` 的未知异常（RuntimeError 等）裸传播；
* 原始异常消息可能携带测试 Token/Cookie，必须只记录安全诊断。

本文件验证所有认证入口（refresh/preflight/ensure_valid/get_access_token/
get_status）的一致异常语义、CLI 脱敏，以及真实 ``_detail_worker`` +
``run_incremental_tick`` + ``DailyAuditStore`` 的停止、退款与恢复。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services import incremental_audit_runtime as runtime_module
from app.services import saas_audit_core
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.incremental_audit_runtime import CnncAuthUnavailable
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    run_incremental_tick,
)
from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
)

DATE = "2026-08-11"
WALL_NOW = datetime(2026, 8, 11, 10, 1, tzinfo=timezone.utc)
VALID_TOKEN = "AT-20261216-boundarytoken01234567"
SECRET_MESSAGE = (
    "AT-SECRET-9f8e Cookie-SECRET-abc Authorization: Bearer SECRET-xyz "
    "Cookie: a=1; SESSION=SESSION-SECRET; b=2 "
    "Authorization: Basic dXNlcjpwYXNz"
)
SECRETS = (
    "AT-SECRET-9f8e",
    "Cookie-SECRET-abc",
    "Bearer SECRET-xyz",
    "SESSION-SECRET",
    "dXNlcjpwYXNz",
)
DEEP_STATE_TEXT = (
    '{"secret": '
    + json.dumps(SECRET_MESSAGE)
    + ', "x": '
    + "[" * 20000
    + "]" * 20000
    + "}"
)
DETAIL_TEMPLATE = {
    "headers": [("access-token", "AT-OLD-000000000000000000000000")],
    "cookie": "token=AT-OLD-000000000000000000000000",
}


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _provider(
    tmp_path: Path,
    *,
    verify: Any | None = None,
    curl_files: tuple[Path, ...] = (),
) -> tuple[CnncAuthProvider, list[str]]:
    verify_calls: list[str] = []

    def default_verify(at: str, timeout: float = 30.0) -> bool:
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
        verify_func=verify or default_verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    return provider, verify_calls


def _secret_leaked(text: str, where: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into {where}"


def _write_state(provider: CnncAuthProvider, **fields: Any) -> None:
    payload: dict[str, Any] = {
        "schema": 1,
        "access_token": VALID_TOKEN,
        "obtained_at": "2026-12-16T00:00:00+00:00",
        "last_status": CnncAuthStatus.OK,
        "last_verify_at": "2020-01-01T00:00:00+00:00",
        "last_failure_at": "",
    }
    payload.update(fields)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(json.dumps(payload), encoding="utf-8")


def _ledger_text(provider: CnncAuthProvider) -> str:
    return (
        provider.ledger_path.read_text(encoding="utf-8")
        if provider.ledger_path.exists()
        else ""
    )


# ------------------------------------------------- deep / recursion state read


def test_deeply_nested_state_is_safe_transient_at_every_entry(
    tmp_path, caplog
):
    provider, verify_calls = _provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(DEEP_STATE_TEXT, encoding="utf-8")
    raw_before = provider.state_path.read_bytes()

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        view = provider.get_status()
        preflight = provider.preflight_check()
        with pytest.raises(CnncAuthError) as token_caught:
            provider.get_access_token()
        with pytest.raises(CnncAuthError) as ensure_caught:
            provider.ensure_valid(allow_browser_refresh=False)
        worker = runtime_module._detail_worker(
            DETAIL_TEMPLATE,
            cnnc_provider=provider,
            request_interval_seconds=0.0,
        )
        with pytest.raises(CnncAuthUnavailable) as detail_caught:
            worker(
                {
                    "vCommodityId": "doc-1",
                    "documentId": "doc-1",
                    "fourCategoryId": "cat-1",
                },
                5.0,
            )

    assert view["status"] in TRANSIENT_AUTH_STATUSES
    assert view["login_required"] is False
    assert "STATE_INVALID" in view["last_error"]
    assert "RecursionError" in view["last_error"]
    assert preflight in TRANSIENT_AUTH_STATUSES
    assert preflight != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert token_caught.value.status in TRANSIENT_AUTH_STATUSES
    assert ensure_caught.value.status in TRANSIENT_AUTH_STATUSES
    assert isinstance(ensure_caught.value.__cause__, RecursionError)
    assert isinstance(detail_caught.value, CnncAuthUnavailable)
    assert verify_calls == []
    # 损坏文件不得被覆盖/删除。
    assert provider.state_path.read_bytes() == raw_before
    for text, where in (
        (view["last_error"], "get_status.last_error"),
        (str(token_caught.value), "get_access_token exception"),
        (str(ensure_caught.value), "ensure_valid exception"),
        (_ledger_text(provider), "ledger"),
        (caplog.text, "logs"),
    ):
        _secret_leaked(text, where)


@pytest.mark.parametrize("exc_type", [RuntimeError, RecursionError])
def test_ensure_valid_unknown_verify_exception_is_wrapped_and_safe(
    tmp_path, caplog, exc_type
):
    def boom_verify(_at: str, timeout: float = 30.0) -> bool:
        raise exc_type(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, verify=boom_verify)
    _write_state(provider)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        with pytest.raises(CnncAuthError) as caught:
            provider.ensure_valid(allow_browser_refresh=False)

    exc = caught.value
    assert exc.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert exc.status in TRANSIENT_AUTH_STATUSES
    assert isinstance(exc.__cause__, exc_type)
    assert exc_type.__name__ in str(exc)
    _secret_leaked(str(exc), "raised exception")

    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert exc_type.__name__ in state["last_error"]
    assert state["access_token"] == VALID_TOKEN
    for text, where in (
        (state["last_error"], "state"),
        (_ledger_text(provider), "ledger"),
        (caplog.text, "logs"),
    ):
        _secret_leaked(text, where)


def test_get_access_token_unknown_exception_is_wrapped_and_safe(
    tmp_path, monkeypatch, caplog
):
    curl = tmp_path / "detail_request.curl"
    curl.write_text(
        "curl 'https://example.invalid' -H 'access-token: %s'" % VALID_TOKEN,
        encoding="utf-8",
    )
    provider, _calls = _provider(tmp_path, curl_files=(curl,))
    real_read_text = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == curl:
            raise RuntimeError(SECRET_MESSAGE)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        with pytest.raises(CnncAuthError) as caught:
            provider.get_access_token()

    exc = caught.value
    assert exc.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert isinstance(exc.__cause__, RuntimeError)
    assert "RuntimeError" in str(exc)
    _secret_leaked(str(exc), "raised exception")
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert "RuntimeError" in state["last_error"]
    for text, where in (
        (state["last_error"], "state"),
        (_ledger_text(provider), "ledger"),
        (caplog.text, "logs"),
    ):
        _secret_leaked(text, where)


def test_cli_status_deep_state_is_transient_and_never_leaks_secret(tmp_path):
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / "cnnc_auth_state.json").write_text(
        DEEP_STATE_TEXT, encoding="utf-8"
    )
    env = dict(
        os.environ,
        CNNC_AUTH_DATA_DIR=str(auth_dir),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    env.setdefault("TEMP", r"E:\_zcode_tmp")
    env.setdefault("TMP", r"E:\_zcode_tmp")
    repo = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-B", str(repo / "scripts" / "cnnc_auth_core.py"), "status"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["status"] in TRANSIENT_AUTH_STATUSES
    assert payload["login_required"] is False
    _secret_leaked(completed.stdout, "CLI stdout")
    _secret_leaked(completed.stderr, "CLI stderr")


def test_historical_last_error_is_redacted_in_status_and_cli(tmp_path):
    """历史 state 的 last_error 即使曾写入凭证，status/CLI 也不得原样输出。"""
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / "cnnc_auth_state.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": VALID_TOKEN,
                "obtained_at": "2026-12-16T00:00:00+00:00",
                "last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
                "last_verify_at": "2020-01-01T00:00:00+00:00",
                "last_failure_at": datetime.now(timezone.utc).isoformat(),
                "last_error": "historical verify failed: " + SECRET_MESSAGE,
            }
        ),
        encoding="utf-8",
    )
    provider, _calls = _provider(tmp_path)
    provider.state_path = auth_dir / "cnnc_auth_state.json"
    provider.ledger_path = auth_dir / "cnnc_auth_ledger.jsonl"

    view = provider.get_status()

    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    _secret_leaked(view["last_error"], "get_status historical last_error")
    env = dict(
        os.environ,
        CNNC_AUTH_DATA_DIR=str(auth_dir),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    env.setdefault("TEMP", r"E:\_zcode_tmp")
    env.setdefault("TMP", r"E:\_zcode_tmp")
    repo = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-B", str(repo / "scripts" / "cnnc_auth_core.py"), "status"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    _secret_leaked(completed.stdout, "CLI stdout")
    _secret_leaked(completed.stderr, "CLI stderr")


# ------------------------------------------------ DETAIL full tick / refund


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


def _config() -> TickConfig:
    return TickConfig(
        business_date=DATE,
        runtime_budget_seconds=120,
        heavy_work_reserve_seconds=5,
        lease_ttl_seconds=90,
        detail_max_attempts=3,
        source_stability_seconds=0.0,
    )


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
    token = store.acquire_lease(DATE, "aud06-inspect", 30)
    try:
        return [dict(row) for row in store.list_stage_work(token, stage="DETAIL")]
    finally:
        store.release_lease(token)


def _install_detail_transport(
    monkeypatch, *, responses: list[dict[str, Any]] | None = None
) -> dict[str, int]:
    calls = {"count": 0}
    pending = list(responses or [])

    def fake_call_detail_api(config, document_id, category_id, *, timeout):
        calls["count"] += 1
        if pending:
            return pending.pop(0)
        return {
            "ok": True,
            "http_status": 200,
            "payload": {"data": {"documentId": document_id}},
            "error": None,
        }

    monkeypatch.setattr(runtime_module, "call_detail_api", fake_call_detail_api)
    monkeypatch.setattr(
        saas_audit_core,
        "extract_customer_price_from_detail",
        lambda payload: {
            "customerPrice": "9.90",
            "customerPriceStatus": "OK",
            "customerPriceSource": "DETAIL",
            "customerPriceWarning": "",
            "customerPriceEvidence": "detail",
        },
    )
    return calls


def test_full_tick_deep_state_stops_refunds_and_next_tick_recovers(
    tmp_path, monkeypatch, caplog
):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2")]
    provider, _calls = _provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(DEEP_STATE_TEXT, encoding="utf-8")
    raw_before = provider.state_path.read_bytes()
    calls = _install_detail_transport(monkeypatch)
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")

    def detail(row: Any, timeout: float) -> dict[str, Any]:
        worker = runtime_module._detail_worker(
            DETAIL_TEMPLATE,
            cnnc_provider=provider,
            request_interval_seconds=0.0,
        )
        return worker(row, timeout)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        summary = run_incremental_tick(store, lock, _config(), _deps(rows, detail))

    assert summary.outcome == "FAILED"
    assert summary.error is not None
    assert summary.error.startswith("CnncAuthUnavailable")
    assert calls["count"] == 0
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["state"] == "RETRYABLE_FAILED"
    assert works[0]["state"] != "TERMINAL_FAILED"
    assert works[0]["attempts"] == 0
    assert float(works[0]["elapsed_seconds"]) == 0.0
    assert summary.backlog.get("detail_terminal", 0) == 0
    assert provider.state_path.read_bytes() == raw_before
    _secret_leaked(summary.error, "summary.error")
    _secret_leaked(_ledger_text(provider), "ledger")
    _secret_leaked(caplog.text, "logs")

    # 修复 state 后下一 Tick 自动重新领取并成功处理，attempt 只消耗一次。
    provider.state_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": VALID_TOKEN,
                "obtained_at": datetime.now(timezone.utc).isoformat(),
                "last_status": CnncAuthStatus.OK,
                "last_verify_at": datetime.now(timezone.utc).isoformat(),
                "last_failure_at": "",
            }
        ),
        encoding="utf-8",
    )
    second = run_incremental_tick(store, lock, _config(), _deps(rows, detail))

    assert second.outcome != "FAILED"
    assert second.error is None
    assert calls["count"] == 2
    works = _detail_work(store)
    assert {work["state"] for work in works} == {"SUCCESS"}
    assert {int(work["attempts"]) for work in works} == {1}


def test_full_tick_unknown_ensure_valid_exception_is_auth_outage(
    tmp_path, monkeypatch
):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2")]

    def boom_verify(_at: str, timeout: float = 30.0) -> bool:
        raise RuntimeError(SECRET_MESSAGE)

    provider, _calls = _provider(tmp_path, verify=boom_verify)
    _write_state(provider)
    calls = _install_detail_transport(
        monkeypatch,
        responses=[
            {"ok": False, "http_status": 401, "payload": None, "error": "HTTP 401"}
        ],
    )
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")

    def detail(row: Any, timeout: float) -> dict[str, Any]:
        worker = runtime_module._detail_worker(
            DETAIL_TEMPLATE,
            cnnc_provider=provider,
            request_interval_seconds=0.0,
        )
        return worker(row, timeout)

    summary = run_incremental_tick(store, lock, _config(), _deps(rows, detail))

    assert summary.outcome == "FAILED"
    assert summary.error is not None
    assert summary.error.startswith("CnncAuthError")
    assert CnncAuthStatus.AUTH_RETRY_FAILED in summary.error
    assert calls["count"] == 1
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["state"] == "RETRYABLE_FAILED"
    assert works[0]["state"] != "TERMINAL_FAILED"
    assert works[0]["attempts"] == 0
    assert summary.backlog.get("detail_terminal", 0) == 0
    _secret_leaked(summary.error, "summary.error")
