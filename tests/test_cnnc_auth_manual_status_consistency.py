# -*- coding: utf-8 -*-
"""AUD-03 回归：已确认的人工登录状态遇 cURL 读取异常时，各入口分类必须一致。

第三轮独立审计确认：state 已持久化 ``SSO_LOGIN_REQUIRED`` 且无可用 Token，
cURL 文件发生 PermissionError 时：

* ``get_status`` / ``preflight_check`` 返回 SSO_LOGIN_REQUIRED；
* ``get_access_token`` 抛 AUTH_RETRY_FAILED；
* DETAIL 把同一状态当成瞬时认证故障。

本文件用真实 state/cURL 文件、真实 ``CnncAuthProvider``、真实
``_detail_worker`` 与真实 ``run_incremental_tick`` / ``DailyAuditStore`` 验证
所有入口结论一致，且 DETAIL 仍停止 sweep、退款 attempt、不进入 TERMINAL_FAILED，
Closeout 归类为 auth / WAITING_USER。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services import incremental_audit_runtime as runtime_module
from app.services import saas_audit_core
from app.services.cnnc_auth_outage import auth_outage_type_name_from_error_text
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.incremental_audit_closeout import _closeout_failure_class
from app.services.incremental_audit_runtime import (
    RuntimeResult,
    _batch_result_metadata,
)
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    _safe_error,
    run_incremental_tick,
)
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

DATE = "2026-08-11"
WALL_NOW = datetime(2026, 8, 11, 10, 1, tzinfo=timezone.utc)
TOKEN = "AT-20261216-manualtoken0123456789"
QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)
SECRET_CURL = "curl 'https://example.invalid' -H 'access-token: AT-SECRET-9f8e'"


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _write_state(path: Path) -> dict[str, Any]:
    payload = {
        "schema": 1,
        "last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
        "failure_type": CnncAuthStatus.SSO_LOGIN_REQUIRED,
        "last_failure_at": datetime.now(timezone.utc).isoformat(),
        "last_verify_at": "2020-01-01T00:00:00+00:00",
        "last_error": "SSO expired",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def _write_curl(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SECRET_CURL, encoding="utf-8")
    return path


def _provider(tmp_path: Path, curl: Path) -> CnncAuthProvider:
    return CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=(curl,),
        harvest_func=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected harvest")
        ),
        exchange_func=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected exchange")
        ),
        verify_func=lambda _at, timeout=30.0: True,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _deny_curl_read(monkeypatch: pytest.MonkeyPatch, curl: Path) -> None:
    real_read_text = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == curl:
            raise PermissionError("sharing violation on cURL file")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)


def test_manual_sso_status_with_curl_read_error_is_consistent_across_entries(
    tmp_path, monkeypatch
):
    curl = _write_curl(tmp_path / "detail_request.curl")
    provider = _provider(tmp_path, curl)
    seed = _write_state(provider.state_path)
    _deny_curl_read(monkeypatch, curl)

    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is True

    assert provider.preflight_check() == CnncAuthStatus.SSO_LOGIN_REQUIRED

    with pytest.raises(CnncAuthError) as caught:
        provider.get_access_token()
    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert auth_outage_type_name_from_error_text(_safe_error(caught.value)) == (
        "CnncAuthError"
    )

    with pytest.raises(CnncAuthError) as ensure_caught:
        provider.ensure_valid(allow_browser_refresh=False)
    assert ensure_caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "AT-SECRET" not in str(caught.value)
    assert "AT-SECRET" not in str(ensure_caught.value)

    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["last_failure_at"] == seed["last_failure_at"]
    assert not state.get("access_token")
    assert provider.get_status()["login_required"] is True


# ------------------------------------------------------------- DETAIL full tick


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
    token = store.acquire_lease(DATE, "aud03-inspect", 30)
    try:
        return [dict(row) for row in store.list_stage_work(token, stage="DETAIL")]
    finally:
        store.release_lease(token)


DETAIL_TEMPLATE = {
    "headers": [("access-token", "AT-OLD-000000000000000000000000")],
    "cookie": "token=AT-OLD-000000000000000000000000",
}


def test_detail_tick_stops_refunds_and_closeout_classifies_auth(
    tmp_path, monkeypatch
):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2")]
    curl = _write_curl(tmp_path / "detail_request.curl")
    provider = _provider(tmp_path, curl)
    seed = _write_state(provider.state_path)
    calls = {"count": 0}

    def fake_call_detail_api(config, document_id, category_id, *, timeout):
        calls["count"] += 1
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
    _deny_curl_read(monkeypatch, curl)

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
    assert summary.error.startswith("CnncAuthUnavailable")
    assert CnncAuthStatus.SSO_LOGIN_REQUIRED in summary.error
    assert CnncAuthStatus.AUTH_RETRY_FAILED not in summary.error
    assert calls["count"] == 0
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["state"] == "RETRYABLE_FAILED"
    assert works[0]["state"] != "TERMINAL_FAILED"
    assert works[0]["attempts"] == 0
    assert float(works[0]["elapsed_seconds"]) == 0.0
    assert works[0]["result_json"] is None
    assert summary.backlog.get("detail_terminal", 0) == 0
    assert _closeout_failure_class(summary) == "auth"
    assert auth_outage_type_name_from_error_text(summary.error) == "CnncAuthUnavailable"
    state, _detail_text, _artifact, _next = _batch_result_metadata(
        RuntimeResult(summary), command="tick"
    )
    assert state == "WAITING_USER"
    # 人工登录状态与凭证时间戳保持不变（瞬时读取异常不得降级）。
    state_payload = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state_payload["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state_payload["last_failure_at"] == seed["last_failure_at"]
