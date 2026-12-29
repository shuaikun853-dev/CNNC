# -*- coding: utf-8 -*-
"""AUTH-03 回归：认证链路本地 I/O 异常不得绕过 DETAIL 退款，也不得把商品永久失败。

第二轮审计确认：``get_access_token()`` 在刷新锁/state 写入过程中可能直接抛出
``PermissionError``；``_detail_worker`` 只捕获 ``CnncAuthError``，原始 OSError
会绕过认证中断机制，被 workflow 当成普通可重试行失败。连续 3 个 Tick 后商品
变成 ``TERMINAL_FAILED``。

本文件做完整业务集成（真实 DailyAuditStore/ProcessLock/run_incremental_tick），
验证：

1. 两个可领取商品 + 认证 Token 存在（cURL 引导）+ state 写入失败；
2. 一个完整 Tick 后：本轮只尝试一行、停止继续处理、已领取 attempt 正确退款、
   商品未消耗重试次数、state 未被半成品覆盖；
3. 恢复 state 写入能力后下一 Tick：商品正常继续处理并成功，attempts=1，
   没有重复退款/重复领取；
4. 刷新锁 I/O 失败也被转成瞬时 CnncAuthError（保留原始 cause）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services import incremental_audit_runtime as runtime_module
from app.services import saas_audit_core
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    run_incremental_tick,
)
from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

DATE = "2026-08-11"
WALL_NOW = datetime(2026, 8, 11, 10, 1, tzinfo=timezone.utc)
TOKEN = "AT-20261214-detailtoken0123456789"
QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


# ------------------------------------------------------------------- fixtures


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
    token = store.acquire_lease(DATE, "auth-refund-inspect", 30)
    try:
        return [dict(row) for row in store.list_stage_work(token, stage="DETAIL")]
    finally:
        store.release_lease(token)


def _write_curl(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "curl '%s' -b 'a=1; token=%s; b=2' -H 'access-token: %s'"
        % (QUERY_URL, token, token),
        encoding="utf-8",
    )
    return path


def _make_provider(tmp_path: Path, curl: Path) -> CnncAuthProvider:
    return CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=(curl,),
        exchange_func=lambda _oc, timeout=30.0: (_ for _ in ()).throw(
            AssertionError("test must not perform a bare OC exchange")
        ),
        verify_func=lambda _at, timeout=30.0: True,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _fail_state_replace(monkeypatch: Any, target: Path, exc: BaseException) -> None:
    real_replace = os.replace

    def flaky_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(os.fspath(dst)) == target:
            raise exc
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(cnnc_auth_core.os, "replace", flaky_replace)


def _install_detail_transport(
    monkeypatch: Any, *, payload: dict[str, Any] | None = None
) -> dict[str, int]:
    """Fake DETAIL transport: records calls, returns a successful price result."""
    calls = {"count": 0}

    def fake_call_detail_api(config, document_id, category_id, *, timeout):
        calls["count"] += 1
        return {
            "ok": True,
            "http_status": 200,
            "payload": payload if payload is not None else {"data": {"documentId": document_id}},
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


DETAIL_TEMPLATE = {
    "headers": [("access-token", "AT-OLD-000000000000000000000000")],
    "cookie": "token=AT-OLD-000000000000000000000000",
}


# ------------------------------------------- full DETAIL tick refund / recovery


def test_detail_state_write_failure_stops_tick_refunds_attempt_and_recovers(
    tmp_path, monkeypatch
):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2")]
    curl = _write_curl(tmp_path / "detail_request.curl", TOKEN)
    provider = _make_provider(tmp_path, curl)
    calls = _install_detail_transport(monkeypatch)
    state_path = provider.state_path
    _fail_state_replace(monkeypatch, state_path, PermissionError("state write denied"))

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

    # 认证基础设施异常必须按 tick-level 认证中断处理：只尝试一行就停止。
    assert summary.outcome == "FAILED"
    assert summary.error is not None
    assert summary.error.startswith("CnncAuthUnavailable")
    assert "CREDENTIAL_PUBLISH_FAILED" in summary.error
    assert calls["count"] == 0  # 未发出任何 DETAIL 请求
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["state"] == "RETRYABLE_FAILED"
    # attempt 已退款：没有消耗商品重试次数，也未写成功结果。
    assert works[0]["attempts"] == 0
    assert float(works[0]["elapsed_seconds"]) == 0.0
    assert works[0]["result_json"] is None
    # 写失败不得产生半成品 state（原 state 目录无目标文件/临时文件）。
    assert not state_path.exists()
    leftovers = [
        p for p in state_path.parent.iterdir()
        if p.name.startswith(state_path.name + ".")
    ]
    assert leftovers == []

    # 恢复 state 写入能力：下一 Tick 必须能重新领取并正常处理两个商品。
    monkeypatch.undo()
    calls = _install_detail_transport(monkeypatch)
    second = run_incremental_tick(store, lock, _config(), _deps(rows, detail))

    # 业务收口结果取决于 fixture 的其它字段；关键是本轮不再被认证异常中断。
    assert second.outcome != "FAILED"
    assert second.error is None
    assert calls["count"] == 2  # 每个商品恰好一次，无重复领取/重复请求
    works = _detail_work(store)
    assert len(works) == 2
    assert {work["state"] for work in works} == {"SUCCESS"}
    # 只消耗一次真实尝试：上一轮退款没有留下隐藏计数或重复退款。
    assert {int(work["attempts"]) for work in works} == {1}
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN
    assert state["last_status"] == CnncAuthStatus.OK


# ---------------------------------------------------- lock I/O error boundary


def test_refresh_lock_io_permission_error_is_transient_auth_error(tmp_path):
    curl = _write_curl(tmp_path / "detail_request.curl", TOKEN)
    provider = _make_provider(tmp_path, curl)
    lock_dir = tmp_path / "auth" / "lock-is-a-directory"
    lock_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(provider, "_lock_path", lambda: lock_dir)
        with pytest.raises(CnncAuthError) as caught:
            provider.get_access_token()
    finally:
        monkeypatch.undo()

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert isinstance(caught.value.__cause__, OSError)
    assert not provider.state_path.exists()
