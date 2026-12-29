# -*- coding: utf-8 -*-
"""Issue #55 F2: a DETAIL auth outage is a tick-level condition, not rows.

Prior behaviour (reproduced by the previous audit): with N rows pending DETAIL,
a global CNNC auth outage caused N futile DETAIL calls in one tick, the rows were
persisted one-by-one as retryable failures, the tick ended ``PENDING_RETRY`` and
the closeout never reached ``WAITING_USER``.  The operator only saw a forever
retrying backlog.

Required behaviour:
* the first auth outage terminates the DETAIL phase immediately (no further
  futile DETAIL requests in that tick, no MODEL work on incomplete detail);
* the durable row is still persisted as a retryable failure whose attempt/elapsed
  budget is refunded (a global outage must not terminalise a healthy backlog);
* the tick reports ``FAILED`` with the original ``CnncAuthUnavailable``
  diagnostic so the closeout classifies it as ``auth`` and stops in
  ``WAITING_USER`` (MANUAL_REVIEW_REQUIRED) after one pass with no retry loop;
* the upper status state machine presents a manual re-authentication condition
  as ``WAITING_USER``, never as a generic ``BLOCKED`` data failure;
* DETAIL request behaviour itself is untouched: this module only asserts the
  classification/propagation contract, not any request/interval/lock change;
* non-auth DETAIL failures keep the historical row-by-row retry behaviour.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.incremental_audit_closeout import CloseoutConfig, run_closeout
from app.services.incremental_audit_runtime import (
    CnncAuthUnavailable,
    RuntimeResult,
    _batch_result_metadata,
)
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    TickSummary,
    run_incremental_tick,
)

DATE = "2026-08-11"
CUTOFF = datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
WALL_NOW = datetime(2026, 8, 11, 10, 1, tzinfo=UTC)


def _row(v: str, sku: str) -> dict[str, Any]:
    return {
        "vCommodityId": v,
        "documentId": v,
        "skuId": sku,
        "extLink": "",
        "fourCategoryId": "cat",
        "list_reference_price": "10",
        "queryStr": f"title-{v}",
        "skuName": f"title-{v}",
    }


def _observation(rows) -> DiscoveredState:
    return DiscoveredState(
        observed_at=WALL_NOW,
        headers=["vCommodityId"],
        rows=list(rows),
        source_fingerprints=[f"source-{row['vCommodityId']}" for row in rows],
        customer_fingerprints=[f"customer-{row['fourCategoryId']}" for row in rows],
        evidence={"saas_count": len(rows), "customer_count": len(rows)},
    )


def _config(**overrides) -> TickConfig:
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


def _auth_raising_detail(calls: list[str]):
    def detail(row, timeout):
        calls.append(str(row["vCommodityId"]))
        raise CnncAuthUnavailable("CNNC 认证失败：刷新重试后仍被拒（401）")

    return detail


def _deps(rows, detail, model_calls: list[str] | None = None) -> TickDependencies:
    def harvest(_jobs, _timeout):
        return {}

    def model(row, _timeout):
        if model_calls is not None:
            model_calls.append(str(row.get("vCommodityId")))

        return {
            "match_result": "SAME",
            "confidence": 0.95,
            "model_match": "exact",
            "reason": "一致",
        }

    return TickDependencies(
        discover=lambda _timeout: _observation(rows),
        harvest=harvest,
        detail=detail,
        model=model,
        wall_clock=lambda: WALL_NOW,
    )


def _detail_work(store: DailyAuditStore) -> list[dict[str, Any]]:
    token = store.acquire_lease(DATE, "issue55-inspect", 30)
    try:
        return [dict(row) for row in store.list_stage_work(token, stage="DETAIL")]
    finally:
        store.release_lease(token)


# ---- tick-level propagation -------------------------------------------------


def test_detail_auth_outage_aborts_after_first_row_and_fails_tick(tmp_path):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2"), _row("doc-3", "sku-3")]
    calls: list[str] = []
    model_calls: list[str] = []
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    summary = run_incremental_tick(
        store, lock, _config(), _deps(rows, _auth_raising_detail(calls), model_calls)
    )

    # The outage is global: exactly one futile DETAIL attempt, never one per row.
    assert len(calls) == 1
    assert calls == ["doc-1"]
    # No MODEL verdicts are produced from missing DETAIL evidence.
    assert model_calls == []
    # The tick reports the auth condition instead of a generic retry backlog.
    assert summary.outcome == "FAILED"
    assert summary.error is not None
    assert summary.error.startswith("CnncAuthUnavailable")
    assert summary.backlog.get("detail_terminal", 0) == 0
    assert summary.counters.get("detail_requests", 0) == 0

    works = _detail_work(store)
    assert len(works) == 1  # the untouched rows were never claimed or staged
    work = works[0]
    assert work["state"] == "RETRYABLE_FAILED"
    # Global outage refunds the attempt/elapsed budget so a long outage cannot
    # terminalise a healthy backlog (WP7 invariant, preserved).
    assert work["attempts"] == 0
    assert float(work["elapsed_seconds"]) == 0.0
    assert work["result_json"] is None
    assert "CnncAuthUnavailable" in str(work["error_text"] or "")


def test_repeated_auth_outage_ticks_retry_one_row_without_duplicate_identity(tmp_path):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2"), _row("doc-3", "sku-3")]
    calls: list[str] = []
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")

    first = run_incremental_tick(store, lock, _config(), _deps(rows, _auth_raising_detail(calls)))
    second = run_incremental_tick(store, lock, _config(), _deps(rows, _auth_raising_detail(calls)))

    assert first.outcome == second.outcome == "FAILED"
    assert len(calls) == 2  # one attempt per tick, never three rows in a tick
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["attempts"] == 0
    assert works[0]["state"] == "RETRYABLE_FAILED"


def test_provider_cnnc_auth_error_is_also_propagated_as_tick_outage(tmp_path):
    """The provider-side alias is the same credential outage (audit finding).

    ``_detail_worker``'s refresh/verify path can raise ``CnncAuthError``
    directly (only the first token fetch is wrapped into
    ``CnncAuthUnavailable``).  That is still a tick-level outage: it must stop
    the DETAIL sweep, refund the attempt and reach the upper state machine, not
    be recorded as an ordinary retryable row.
    """
    from scripts.cnnc_auth_core import CnncAuthError, CnncAuthStatus

    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2"), _row("doc-3", "sku-3")]
    calls: list[str] = []

    def detail(row, _timeout):
        calls.append(str(row["vCommodityId"]))
        raise CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, "登录态已失效，请重新登录")

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    summary = run_incremental_tick(store, lock, _config(), _deps(rows, detail))

    assert len(calls) == 1  # no row-by-row futile retries
    assert summary.outcome == "FAILED"
    assert summary.error is not None and summary.error.startswith("CnncAuthError")
    works = _detail_work(store)
    assert len(works) == 1
    assert works[0]["state"] == "RETRYABLE_FAILED"
    assert works[0]["attempts"] == 0  # refunded: auth is not this row's failure
    # Upper state machine broadcasts the provider alias as a manual re-auth wait.
    state, detail_text, _artifact, _next = _batch_result_metadata(
        RuntimeResult(summary), command="tick"
    )
    assert state == "WAITING_USER"
    assert "CnncAuthError" in detail_text


def test_auth_outage_classifier_accepts_runtime_and_provider_types():
    from scripts.cnnc_auth_core import CnncAuthError, CnncAuthStatus
    from app.services.incremental_audit_runtime import CnncAuthUnavailable
    from app.workflows.incremental_price_audit import _is_auth_outage_failure

    assert _is_auth_outage_failure(CnncAuthUnavailable("dead token")) is True
    assert (
        _is_auth_outage_failure(
            CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, "dead session")
        )
        is True
    )
    assert _is_auth_outage_failure(TimeoutError("not auth")) is False


def test_non_auth_detail_failures_keep_row_by_row_retry_behaviour(tmp_path):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2"), _row("doc-3", "sku-3")]
    calls: list[str] = []

    def transient_detail(row, _timeout):
        calls.append(str(row["vCommodityId"]))
        raise TimeoutError("transient DETAIL timeout")

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    summary = run_incremental_tick(store, lock, _config(), _deps(rows, transient_detail))

    # A per-row transient failure is NOT a tick-level auth outage: every row is
    # attempted once and the tick stays a retryable backlog.
    assert calls == ["doc-1", "doc-2", "doc-3"]
    assert summary.outcome == "PENDING_RETRY"
    assert summary.backlog.get("detail_terminal", 0) == 0
    works = _detail_work(store)
    assert len(works) == 3
    assert all(work["state"] == "RETRYABLE_FAILED" for work in works)
    assert all(work["attempts"] == 1 for work in works)


# ---- closeout state machine -------------------------------------------------


class _VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += seconds


def _run_closeout_with_auth_outage(tmp_path: Path, rows) -> tuple[Any, Any, list[str]]:
    clock = _VirtualClock()
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "closeout.lock")
    calls: list[str] = []
    deps = TickDependencies(
        discover=lambda _timeout: _observation(rows),
        detail=_auth_raising_detail(calls),
        harvest=lambda _jobs, _timeout: {},
        model_batch=lambda batch, _timeout: {},
        wall_clock=lambda: WALL_NOW,
        monotonic=clock.monotonic,
    )
    materialize_calls: list[str] = []

    def materialize(_store, _lock, business_date, _output_path):
        materialize_calls.append(business_date)
        return object()

    summary, publication, blocked, blocked_error = run_closeout(
        store,
        lock,
        _config(cutoff_at=CUTOFF),
        deps,
        CloseoutConfig(
            wall_budget_seconds=250,
            source_observation_interval_seconds=10,
            remote_sweep_interval_seconds=10,
            final_materialize_reserve_seconds=30,
        ),
        output_path=Path("final.xlsx"),
        materialize=materialize,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    assert publication is None
    assert blocked is None
    assert blocked_error is None
    assert materialize_calls == []
    assert clock.sleeps == []  # one auth pass; no retry loop, no burned budget
    return store, summary, calls


def test_closeout_auth_outage_enters_waiting_user_on_first_pass(tmp_path):
    rows = [_row("doc-1", "sku-1"), _row("doc-2", "sku-2"), _row("doc-3", "sku-3")]
    _store, summary, calls = _run_closeout_with_auth_outage(tmp_path, rows)

    assert len(calls) == 1
    assert summary.outcome == "MANUAL_REVIEW_REQUIRED"
    assert "stop:auth_unavailable" in summary.phase_trace
    assert summary.error is not None and "CnncAuthUnavailable" in summary.error
    # Upper state machine: the operator-visible state is a manual re-auth wait,
    # not a generic technical blocker.
    state, detail, next_artifact, next_action = _batch_result_metadata(
        RuntimeResult(summary), command="finalize"
    )
    assert state == "WAITING_USER"
    assert "CnncAuthUnavailable" in detail
    assert next_artifact == "none"
    assert "review" in next_action


def test_status_mapping_distinguishes_auth_failure_from_generic_failure():
    auth_tick = TickSummary(
        "FAILED", (), {}, {}, None, "CnncAuthUnavailable: SSO_LOGIN_REQUIRED"
    )
    state, detail, _artifact, _next = _batch_result_metadata(
        RuntimeResult(auth_tick), command="tick"
    )
    assert state == "WAITING_USER"
    assert "CnncAuthUnavailable" in detail

    generic_tick = TickSummary(
        "FAILED", (), {}, {}, None, "TimeoutError: tick deadline"
    )
    state, _detail, _artifact, _next = _batch_result_metadata(
        RuntimeResult(generic_tick), command="tick"
    )
    assert state == "BLOCKED"


# ---- the real production DETAIL worker seam (auth verify + bounded retry) ----
#
# The tests above inject a placeholder ``detail`` callable.  Production wires
# ``_detail_worker``, whose 401 path calls ``cnnc_provider.ensure_valid(...,
# allow_browser_refresh=False)`` and retries the SAME request exactly once.  That
# branch (runtime 1767-1790) is what the 2026-12-11 production outage executed;
# keep it locked down here.

DETAIL_TEMPLATE = {
    "headers": [("access-token", "AT-OLD-000000000000000000000000")],
    "cookie": "token=AT-OLD-000000000000000000000000",
}


class _RotatingProvider:
    """Minimal provider double for the production ensure_valid seam."""

    def __init__(self, *, new_token="AT-NEW-111111111111111111111111", status="CNNC_AUTH_OK"):
        self.token = "AT-OLD-000000000000000000000000"
        self.new_token = new_token
        self.status = status
        self.ensure_calls = 0
        self.ensure_kwargs: list[dict[str, Any]] = []

    def get_access_token(self, **_kwargs):
        return self.token

    def ensure_valid(self, **kwargs):
        self.ensure_calls += 1
        self.ensure_kwargs.append(kwargs)
        self.token = self.new_token

    def get_status(self):
        return {"status": self.status}


def _install_detail_transport(monkeypatch, responses):
    """Patch the module-level DETAIL transport and the payload parser."""
    from app.services import incremental_audit_runtime as runtime_module
    from app.services import saas_audit_core

    configs: list[dict[str, Any]] = []

    def fake_call_detail_api(config, _document_id, _category_id, *, timeout):
        configs.append(dict(config))
        return responses.pop(0)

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
    return configs


_DETAIL_ROW = {"vCommodityId": "DOC-1", "fourCategoryId": "CAT-1"}


def test_detail_worker_verifies_token_and_retries_the_same_request_once(monkeypatch):
    from app.services import incremental_audit_runtime as runtime_module

    provider = _RotatingProvider()
    configs = _install_detail_transport(
        monkeypatch,
        [
            {"ok": False, "http_status": 401},
            {"ok": True, "http_status": 200, "payload": {"data": {}}},
        ],
    )
    worker = runtime_module._detail_worker(
        DETAIL_TEMPLATE,
        request_interval_seconds=0.0,
        cnnc_provider=provider,
    )

    result = worker(_DETAIL_ROW, 30.0)

    assert result["customerPriceStatus"] == "OK"
    # Exactly one verify + one retry: the same request, never a loop.
    assert provider.ensure_calls == 1
    assert provider.ensure_kwargs[0]["allow_browser_refresh"] is False
    assert len(configs) == 2
    assert "AT-OLD" in configs[0]["cookie"]
    assert "AT-NEW" in configs[1]["cookie"]
    assert ("access-token", "AT-NEW-111111111111111111111111") in configs[1]["headers"]


def test_detail_worker_stops_immediately_when_verify_says_login_required(monkeypatch):
    from scripts.cnnc_auth_core import CnncAuthError, CnncAuthStatus

    from app.services import incremental_audit_runtime as runtime_module

    class _DeadProvider(_RotatingProvider):
        def ensure_valid(self, **kwargs):
            self.ensure_calls += 1
            raise CnncAuthError(
                CnncAuthStatus.SSO_LOGIN_REQUIRED, "登录态已失效，请重新登录"
            )

    provider = _DeadProvider()
    configs = _install_detail_transport(
        monkeypatch, [{"ok": False, "http_status": 401}]
    )
    worker = runtime_module._detail_worker(
        DETAIL_TEMPLATE,
        request_interval_seconds=0.0,
        cnnc_provider=provider,
    )

    with pytest.raises(CnncAuthError) as caught:
        worker(_DETAIL_ROW, 30.0)

    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert len(configs) == 1  # no second request after the dead-credential verdict
    assert provider.ensure_calls == 1


def test_detail_worker_bounds_retry_when_second_request_is_still_rejected(monkeypatch):
    from app.services import incremental_audit_runtime as runtime_module

    provider = _RotatingProvider(status="SSO_LOGIN_REQUIRED")
    configs = _install_detail_transport(
        monkeypatch,
        [
            {"ok": False, "http_status": 401},
            {"ok": False, "http_status": 401},
        ],
    )
    worker = runtime_module._detail_worker(
        DETAIL_TEMPLATE,
        request_interval_seconds=0.0,
        cnnc_provider=provider,
    )

    with pytest.raises(CnncAuthUnavailable) as caught:
        worker(_DETAIL_ROW, 30.0)

    assert len(configs) == 2  # one verify, one bounded retry, then stop
    assert provider.ensure_calls == 1
    assert "SSO_LOGIN_REQUIRED" in str(caught.value)
    assert caught.value.status == "SSO_LOGIN_REQUIRED"


def test_detail_worker_transient_verify_failure_stops_sweep_without_relogin(
    monkeypatch,
):
    """A transient verify failure still stops the DETAIL sweep (one request).

    It must NOT persist as the operator auth outage: the durable error text must
    stay classifiable as a retryable transient failure.
    """
    from scripts.cnnc_auth_core import CnncAuthError, CnncAuthStatus

    from app.services import incremental_audit_runtime as runtime_module
    from app.services.cnnc_auth_outage import auth_outage_type_name_from_error_text
    from app.workflows.incremental_price_audit import _safe_error

    class _TransientProvider(_RotatingProvider):
        def ensure_valid(self, **kwargs):
            self.ensure_calls += 1
            raise CnncAuthError(
                CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED, "deadline"
            )

    provider = _TransientProvider()
    configs = _install_detail_transport(
        monkeypatch, [{"ok": False, "http_status": 401}]
    )
    worker = runtime_module._detail_worker(
        DETAIL_TEMPLATE,
        request_interval_seconds=0.0,
        cnnc_provider=provider,
    )

    with pytest.raises(CnncAuthError) as caught:
        worker(_DETAIL_ROW, 30.0)

    # The sweep stops after the single futile request (no row-by-row hammering).
    assert len(configs) == 1
    # But the durable diagnostic is not a manual re-login demand.
    assert auth_outage_type_name_from_error_text(_safe_error(caught.value)) is None
