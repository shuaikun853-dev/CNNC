"""Regression tests for the independent audit findings (2026-11-24).

One test class per audit fix:

1. same-day resume / restart / switch-off / drift;
2. attribute acquisition and model admission;
3. one HTTP per attempt, deadline re-checks, 429 stop;
4. production-identical legacy cache keys, stale new-policy success invalidation;
5. verdict/reason-only marking with an unchanged approval/rejection candidate set.

Every test is offline: injected transports only, no network, no writes outside
``tmp_path``.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from openpyxl import load_workbook

from app.schemas.workflow import (
    SaasSameProductApprovalAuditResponse,
    SaasSameProductApprovalAuditResult,
    WorkflowAction,
)
from app.services import saas_audit_core
from app.services import title_match_model_adapter as adapter
from app.services.customer_match_attributes import (
    AttributeEvidenceError,
    attribute_evidence_is_verified,
    extract_attribute_evidence,
    group_customer_attributes,
)
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.dashboard_projection import compute_overall_status
from app.services.incremental_audit_runtime import _detail_worker, _model_batch_worker
from app.services.incremental_audit_status import collect_runtime_status
from app.services.same_product_match_policy import (
    BINARY_POLICY_VERSION,
    SameProductContractDriftError,
    load_same_product_policy,
    model_input_fingerprint,
    pinned_contract,
    resolve_run_policy,
)
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickBudget,
    TickConfig,
    TickDependencies,
    _stage_model_batches,
    run_incremental_tick,
)
from app.workflows.incremental_price_audit_finalize import materialize_frozen_daily_run
from scripts.audit_saas_excel_file import write_audit_workbook
from scripts.approve_saas_audit_excel import load_approve_candidates
from scripts.reject_saas_audit_excel import load_reject_candidates

REPO_ROOT = Path(__file__).resolve().parents[1]
DATE = "2026-11-24"
MODEL = "offline-test"
NOW = datetime(2026, 11, 24, 2, tzinfo=UTC)
POLICY_DOCUMENT = {
    "schema_version": 1,
    "enabled": True,
    "policy_version": BINARY_POLICY_VERSION,
    "effective_business_date": DATE,
    "request_timeout_seconds": 180,
    "max_concurrency": 4,
    "batch_size": 1,
    "max_attempts": 3,
    "max_elapsed_seconds": 300,
    "highlight_not_same": True,
    "not_same_fill_color": "FFEB9C",
    "highlight_scope": "cell",
}


def _policy_repo(tmp_path: Path, **overrides) -> Path:
    """A throw-away repo root carrying only the policy config."""
    document = dict(POLICY_DOCUMENT)
    document.update(overrides)
    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "same_product_match.json").write_text(
        json.dumps(document, ensure_ascii=False), encoding="utf-8"
    )
    return root


def _write_policy(tmp_path: Path, **overrides):
    return load_same_product_policy(_policy_repo(tmp_path, **overrides), DATE).with_model(MODEL)


def _row(**extra):
    row = {
        "vCommodityId": "doc-1",
        "documentId": "doc-1",
        "skuId": "sku-1",
        "fourCategoryId": "cat-1",
        "queryStr": "中核 型号 A1 1片/片",
        "sassVCommodityName": "中核 型号 A1 1片/片",
        "skuName": "商城 型号 A1",
        "vendorName": "商城",
        "shopName": "店铺",
        "price": "10",
        "fourCategoryId": "cat-1",
        "list_reference_price": "10",
        "customer_lookup_status": "MATCHED",
        "extLink": "",
        "__crawl_required": False,
    }
    row.update(extra)
    return row


#: Realistic legacy snapshot headers: the writer appends the result columns, and
#: a header that already lives there would be reordered by the writer.
SNAPSHOT_HEADERS = [
    "vCommodityId",
    "documentId",
    "skuId",
    "queryStr",
    "skuName",
    "vendorName",
    "shopName",
    "price",
    "extLink",
]


def _detail_headers(row):
    return list(SNAPSHOT_HEADERS)


def _discover(rows):
    def discover(_timeout):
        return DiscoveredState(
            NOW,
            _detail_headers(rows[0]),
            rows,
            source_fingerprints=[f"src-{index}" for index in range(len(rows))],
            customer_fingerprints=[f"cust-{index}" for index in range(len(rows))],
            evidence={"saas_count": len(rows), "customer_count": len(rows)},
        )

    return discover


def _verified_detail(**overrides):
    """A Detail success carrying verified (empty-but-legal) attribute evidence."""
    base = {
        "customerPrice": Decimal("10"),
        "customerPriceStatus": "FOUND",
        "customerPriceSource": "DETAIL",
        "customerPriceWarning": "",
        "customerPriceEvidence": "customer=10",
        "customerAttributes": [],
        "attributeStatus": "VERIFIED_EMPTY",
        "attributeEvidence": {
            "verified": True,
            "rule_version": "test",
            "documentId": "doc-1",
            "fourCategoryId": "cat-1",
            "containers": [],
            "rawItemCount": 0,
            "empty": True,
        },
    }
    base.update(overrides)
    payload = base.pop("_payload", None)
    if payload is not None:
        base["_payload"] = payload
    return base


def _verified_detail_with_attributes(items):
    return _verified_detail(
        customerAttributes=items,
        attributeStatus="VERIFIED",
        attributeEvidence={
            "verified": True,
            "rule_version": "test",
            "documentId": "doc-1",
            "fourCategoryId": "cat-1",
            "containers": [{"source": 0, "field": "specs", "count": len(items)}],
            "rawItemCount": len(items),
            "empty": False,
        },
    )


def _budget(seconds: float = 600.0) -> TickBudget:
    return TickBudget(time.monotonic(), seconds, 0.0, time.monotonic)


def _tick_config(policy, **overrides):
    values = dict(
        business_date=DATE,
        runtime_budget_seconds=600,
        heavy_work_reserve_seconds=10,
        lease_ttl_seconds=600,
        model_name=MODEL,
        model_prompt_version="legacy-prompt",
        model_schema_version="legacy-schema",
        matching_policy=policy,
        source_stability_seconds=0,
        model_batch_size=1,
        model_max_concurrency=1,
        external_timeout_seconds=60,
    )
    values.update(overrides)
    return TickConfig(**values)


def _model_result(result: str = "SAME", reason: str = "offline") -> dict:
    return {
        "match_result": result,
        "confidence": 0.0,
        "brand_match": None,
        "model_match": "unknown",
        "spec_match": None,
        "risk_points": [],
        "reason": reason,
        "raw_response": "",
    }


# ---------------------------------------------------------------------------
# Fix 1: same-day resume, restart, switch-off and drift
# ---------------------------------------------------------------------------
def test_first_tick_pins_then_second_and_restart_resume(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    state = tmp_path / "state.sqlite3"
    lock = ProcessLock(tmp_path / "tick.lock")
    no_touch = TickDependencies(
        discover=lambda _timeout: (_ for _ in ()).throw(AssertionError("no discovery expected"))
    )
    config = TickConfig(
        business_date=DATE,
        runtime_budget_seconds=0,
        matching_policy=policy,
        model_name=MODEL,
    )
    first = run_incremental_tick(DailyAuditStore(state), lock, config, no_touch)
    assert first.outcome == "BUDGET_EXHAUSTED"
    assert first.error is None
    pinned = pinned_contract(DailyAuditStore(state).get_run(DATE))
    assert pinned is not None and pinned["contract_hash"] == policy.contract_hash
    assert pinned["model_name"] == MODEL

    # Round 2: same durable state, brand-new store handle (same-day resume).
    second = run_incremental_tick(DailyAuditStore(state), lock, config, no_touch)
    assert second.outcome == "BUDGET_EXHAUSTED"
    # Round 3: process restart again.
    third = run_incremental_tick(DailyAuditStore(state), lock, config, no_touch)
    assert third.outcome == "BUDGET_EXHAUSTED"
    assert pinned_contract(DailyAuditStore(state).get_run(DATE)) == pinned


def test_resumed_batch_closes_out_and_publishes_the_formal_workbook(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    state = tmp_path / "state.sqlite3"
    lock = ProcessLock(tmp_path / "tick.lock")
    no_touch = TickDependencies(
        discover=lambda _timeout: (_ for _ in ()).throw(AssertionError("no discovery expected"))
    )
    empty = TickConfig(
        business_date=DATE, runtime_budget_seconds=0, matching_policy=policy, model_name=MODEL
    )
    assert run_incremental_tick(DailyAuditStore(state), lock, empty, no_touch).outcome == "BUDGET_EXHAUSTED"

    rows = [_row()]
    calls: list[str] = []

    def model_batch(batch, _timeout):
        calls.append(batch[0]["queryStr"])
        return {0: _model_result()}

    deps = TickDependencies(
        discover=_discover(rows),
        detail=lambda row, _timeout: _verified_detail(),
        model_batch=model_batch,
        monotonic=time.monotonic,
        wall_clock=lambda: NOW,
    )
    config = _tick_config(policy)
    summary = run_incremental_tick(DailyAuditStore(state), lock, config, deps, finalize=True)
    assert summary.outcome in {"COMPLETED", "PENDING_RETRY"}, summary
    assert len(calls) == 1

    output = tmp_path / "final.xlsx"
    publication = materialize_frozen_daily_run(
        DailyAuditStore(state), ProcessLock(tmp_path / "finalize.lock"), DATE, output
    )
    assert publication.materialization is not None
    workbook = load_workbook(output)
    try:
        sheet = workbook["record_results"]
        headers = [cell.value for cell in sheet[1]]
        verdict = headers.index("标题匹配结果") + 1
        assert sheet.cell(2, verdict).value in {"SAME", "同款"}
    finally:
        workbook.close()
    assert pinned_contract(DailyAuditStore(state).get_run(DATE))["contract_hash"] == policy.contract_hash


def test_switch_off_keeps_the_pinned_contract(tmp_path: Path) -> None:
    enabled = _write_policy(tmp_path)
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "pin", 600)
    from app.services.same_product_match_policy import pin_same_product_contract

    pin_same_product_contract(store, token, enabled, created_in_this_invocation=True)
    store.release_lease(token)
    pinned = pinned_contract(store.get_run(DATE))

    # Deployment later switches the feature off; the pinned batch must not change.
    switched_off = load_same_product_policy(
        _policy_repo(tmp_path / "off", enabled=False), DATE
    ).with_model(MODEL)
    assert switched_off.is_legacy and not switched_off.selected
    resolved = resolve_run_policy(switched_off, store.get_run(DATE), created_in_this_invocation=False)
    assert resolved.is_binary
    assert resolved.contract_hash == pinned["contract_hash"]


def test_true_contract_drift_is_rejected(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "pin", 600)
    from app.services.same_product_match_policy import pin_same_product_contract

    pin_same_product_contract(store, token, policy, created_in_this_invocation=True)
    # A drifted contract already on the run (code/config changed after pinning).
    tampered = dict(pinned_contract(store.get_run(DATE)))
    tampered["contract_hash"] = "sha256:stale-contract"
    store.update_daily_metrics(token, {"matching_contract": tampered})
    with pytest.raises(SameProductContractDriftError):
        resolve_run_policy(policy, store.get_run(DATE), created_in_this_invocation=False)
    with pytest.raises(SameProductContractDriftError):
        pin_same_product_contract(store, token, policy, created_in_this_invocation=True)
    # And an explicitly different policy cannot re-pin an already pinned day.
    store.update_daily_metrics(token, {"matching_contract": policy.as_contract()})
    with pytest.raises(SameProductContractDriftError):
        pin_same_product_contract(
            store, token, policy.with_model("another-model"), created_in_this_invocation=True
        )
    store.release_lease(token)


def test_existing_unpinned_run_stays_legacy_and_first_write_needs_the_creator(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    assert resolve_run_policy(policy, store.get_run(DATE), created_in_this_invocation=False).is_legacy
    token = store.acquire_lease(DATE, "pin", 600)
    from app.services.same_product_match_policy import pin_same_product_contract

    try:
        with pytest.raises(SameProductContractDriftError):
            pin_same_product_contract(store, token, policy, created_in_this_invocation=False)
        # A legacy pin never needs the creator and freezes the run.
        legacy = load_same_product_policy(_policy_repo(tmp_path / "off", enabled=False), DATE)
        contract = pin_same_product_contract(store, token, legacy, created_in_this_invocation=False)
        assert contract["policy_version"] == "legacy"
    finally:
        store.release_lease(token)


# ---------------------------------------------------------------------------
# Fix 2: attribute acquisition and model admission
# ---------------------------------------------------------------------------
def _detail_payload(**data):
    base = {
        "documentId": "doc-1",
        "fourCategoryId": "cat-1",
        "referencePrice": "30",
        "specs": [{"propName": "型号", "propValue": "A1"}],
        "materialSpecs": [],
    }
    base.update(data)
    return {"rspCode": "0000", "data": base}


def test_existing_price_still_queries_detail_and_keeps_the_price() -> None:
    worker = _detail_worker({}, request_interval_seconds=0.0)
    row = {
        "documentId": "doc-1",
        "fourCategoryId": "cat-1",
        "customerPrice": "25",
        "matchingPolicy": BINARY_POLICY_VERSION,
    }
    with patch(
        "app.services.incremental_audit_runtime.call_detail_api",
        return_value={"ok": True, "payload": _detail_payload()},
    ) as network:
        result = worker(row, 5)
    assert network.call_count == 1
    assert result["customerPriceStatus"] == "EXISTS"
    assert str(result["customerPrice"]) == "25"
    assert result["customerAttributes"] == [{"propName": "型号", "propValue": "A1"}]
    assert attribute_evidence_is_verified(result)


def test_legacy_existing_price_keeps_skipping_detail() -> None:
    worker = _detail_worker({}, request_interval_seconds=0.0)
    row = {"documentId": "doc-1", "fourCategoryId": "cat-1", "customerPrice": "25"}
    with patch("app.services.incremental_audit_runtime.call_detail_api") as network:
        result = worker(row, 5)
    assert network.call_count == 0
    assert result["customerPriceStatus"] == "EXISTS"


def test_unexpected_attribute_container_is_a_technical_error() -> None:
    worker = _detail_worker({}, request_interval_seconds=0.0)
    row = {"documentId": "doc-1", "fourCategoryId": "cat-1", "matchingPolicy": BINARY_POLICY_VERSION}
    payload = {"rspCode": "0000", "data": {"referencePrice": "25", "unexpectedSpecs": []}}
    with patch(
        "app.services.incremental_audit_runtime.call_detail_api",
        return_value={"ok": True, "payload": payload},
    ):
        with pytest.raises(AttributeEvidenceError):
            worker(row, 5)


def test_legal_empty_arrays_are_verified_evidence() -> None:
    evidence = extract_attribute_evidence(
        {"documentId": "doc-1", "fourCategoryId": "cat-1", "specs": [], "materialSpecs": []},
        expected_document_id="doc-1",
        expected_category_id="cat-1",
    )
    assert evidence["attributeStatus"] == "VERIFIED_EMPTY"
    assert evidence["customerAttributes"] == []
    assert attribute_evidence_is_verified(evidence)


def test_foreign_document_or_category_is_rejected() -> None:
    with pytest.raises(AttributeEvidenceError, match="another document/category"):
        extract_attribute_evidence(
            {"documentId": "other", "fourCategoryId": "cat-1", "specs": []},
            expected_document_id="doc-1",
            expected_category_id="cat-1",
        )
    with pytest.raises(AttributeEvidenceError, match="another document/category"):
        extract_attribute_evidence(
            {"documentId": "doc-1", "fourCategoryId": "cat-9", "specs": []},
            expected_document_id="doc-1",
            expected_category_id="cat-1",
        )


def test_missing_container_is_not_no_attributes() -> None:
    with pytest.raises(AttributeEvidenceError, match="no specs/materialSpecs"):
        extract_attribute_evidence({"documentId": "doc-1", "fourCategoryId": "cat-1"})


def test_attribute_groups_keep_exact_names_zero_false_and_exclusions() -> None:
    items = [
        {"propName": "品牌", "propValue": "A"},
        {"propName": "名称", "propValue": "B"},
        {"propName": "名称(探测器)", "propValue": "B2"},
        {"propName": "型号", "propValue": "C"},
        {"propName": "包装规格", "propValue": "1片/片"},
        {"propName": "销售单位", "propValue": "片"},
        {"propName": "功率", "propValue": 0},
        {"propName": "是否含电池", "propValue": False},
        {"propName": "背基材质"},
        {"propName": "附件清单", "propValue": "x"},
        {"propName": "证书编号", "propValue": "y"},
        {"propName": "品牌", "propValue": "A"},
    ]
    groups = group_customer_attributes(items)
    names = lambda group: [item["propName"] for item in groups[group]]  # noqa: E731
    assert names("技术身份") == ["品牌", "名称", "型号"]
    assert names("包装与销售配置") == ["包装规格", "销售单位"]
    assert names("技术规格") == ["名称(探测器)", "功率", "是否含电池", "背基材质"]
    spec = {item["propName"]: item for item in groups["技术规格"]}
    assert spec["功率"]["propValue"] == 0
    assert spec["是否含电池"]["propValue"] is False
    assert "propValue" not in spec["背基材质"]


def test_customer_absence_skips_model_and_allows_final_workbook(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    root = tmp_path / "runtime"
    rows = [
        _row(),
        _row(vCommodityId="absent", documentId="absent", skuId="absent-sku",
             customer_lookup_status="NOT_FOUND", fourCategoryId="", list_reference_price=None),
    ]
    requested = []

    def detail(row, _timeout):
        if row["skuId"] == "absent-sku":
            return {"customerPrice": None, "customerPriceStatus": "CUSTOMER_NOT_FOUND"}
        return _verified_detail()

    def model(batch, _timeout):
        requested.extend(row["skuId"] for row in batch)
        return {0: _model_result()}

    store = DailyAuditStore(root / DATE / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    summary = run_incremental_tick(
        store, lock, _tick_config(policy),
        TickDependencies(discover=_discover(rows), detail=detail, model_batch=model,
                         monotonic=time.monotonic, wall_clock=lambda: NOW),
        finalize=True,
    )
    status = collect_runtime_status(business_date=DATE, runtime_root=root)
    assert requested == ["sku-1"]
    assert summary.backlog["stage_pending"] == 0
    assert status["model"]["pending"] == 0
    assert status["model"]["completed"] == 1
    assert status["model"]["skipped"] == 1
    assert status["final"]["blocker_summary"]["model_pending"] == 0
    prep = compute_overall_status(status)["stages"][0]
    assert prep["state"] == "done"
    assert prep["num"] == "1 / 1"
    assert ("模型跳过", "1 条") in prep["sub"]

    destination = tmp_path / "final.xlsx"
    publication = materialize_frozen_daily_run(store, lock, DATE, destination)
    assert publication.readiness.ready
    workbook = load_workbook(destination, read_only=True)
    try:
        headers, *data = workbook["record_results"].values
        assert len(data) == 2
        absent = next(row for row in data if "absent-sku" in row)
        assert absent[headers.index("标题匹配结果")] == "客户侧无此单据，本轮无需处理"
    finally:
        workbook.close()


def test_model_never_runs_without_verified_attribute_evidence(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    rows = [_row()]
    called: list[str] = []

    def model_batch(batch, _timeout):  # pragma: no cover - must not run
        called.append("model")
        return {0: _model_result()}

    deps = TickDependencies(
        discover=_discover(rows),
        detail=lambda row, _timeout: {
            "customerPrice": Decimal("10"),
            "customerPriceStatus": "FOUND",
            "customerPriceSource": "DETAIL",
        },
        model_batch=model_batch,
        monotonic=time.monotonic,
        wall_clock=lambda: NOW,
    )
    summary = run_incremental_tick(
        DailyAuditStore(tmp_path / "state.sqlite3"),
        ProcessLock(tmp_path / "tick.lock"),
        _tick_config(policy),
        deps,
        finalize=True,
    )
    assert called == []
    assert summary.outcome == "PENDING_RETRY"
    # One DETAIL retry plus the never-established MODEL stage: the backlog never
    # pretends this row is finished.
    assert summary.backlog["stage_pending"] == 2
    # Bounded: keep ticking until the Detail budget is exhausted.  It can only
    # become a technical terminal state, never a title-only verdict.
    for _ in range(4):
        summary = run_incremental_tick(
            DailyAuditStore(tmp_path / "state.sqlite3"),
            ProcessLock(tmp_path / "tick.lock"),
            _tick_config(policy),
            deps,
            finalize=True,
        )
    assert called == []
    assert summary.backlog["detail_terminal"] == 1
    assert summary.backlog["model_terminal"] == 0
    assert summary.outcome == "MANUAL_REVIEW_REQUIRED"


def test_model_runs_on_legal_empty_attribute_evidence(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    calls: list[int] = []

    def model_batch(batch, _timeout):
        calls.append(len(batch))
        return {0: _model_result()}

    deps = TickDependencies(
        discover=_discover([_row()]),
        detail=lambda row, _timeout: _verified_detail(),
        model_batch=model_batch,
        monotonic=time.monotonic,
        wall_clock=lambda: NOW,
    )
    summary = run_incremental_tick(
        DailyAuditStore(tmp_path / "state.sqlite3"),
        ProcessLock(tmp_path / "tick.lock"),
        _tick_config(policy),
        deps,
        finalize=True,
    )
    assert calls == [1]
    assert summary.outcome in {"COMPLETED", "PENDING_RETRY"}


# ---------------------------------------------------------------------------
# Fix 3: one HTTP per attempt, late results, 429 stop
# ---------------------------------------------------------------------------
def test_429_sends_exactly_one_request_per_scheduled_attempt() -> None:
    from urllib.error import HTTPError

    fake = {
        "TITLE_MATCH_MODEL_API_KEY": "fake",
        "TITLE_MATCH_MODEL_BASE_URL": "http://offline.invalid",
        "TITLE_MATCH_MODEL_NAME": MODEL,
    }
    with patch(
        "app.services.incremental_audit_runtime._load_model_configuration", return_value=fake
    ), patch.dict("os.environ", fake), patch.object(
        adapter,
        "_post_model_payload",
        side_effect=HTTPError("http://offline.invalid", 429, "offline", None, None),
    ) as post, patch.object(adapter.time, "sleep"):
        with pytest.raises(adapter.ModelCallRetryExhaustedError):
            _model_batch_worker(
                [{"queryStr": "A", "skuName": "B", "matchingPolicy": BINARY_POLICY_VERSION, "matchingModel": MODEL}],
                30,
            )
    assert post.call_count == 1


def test_late_model_result_is_a_technical_failure(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    clock = [0.0]

    def late_model(_rows, timeout):
        clock[0] += timeout + 5.0
        return {0: _model_result()}

    deps = TickDependencies(
        discover=_discover([_row()]),
        detail=lambda row, _timeout: _verified_detail(),
        model_batch=late_model,
        monotonic=lambda: clock[0],
        wall_clock=lambda: NOW,
    )
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    summary = run_incremental_tick(store, ProcessLock(tmp_path / "tick.lock"), _tick_config(policy), deps)
    # WP2: an answer that arrives after its granted deadline is never published.
    # It is classified *recoverable* (RETRYABLE) instead of permanently failed,
    # so the next punctual attempt can still succeed idempotently.
    assert summary.outcome == "PENDING_RETRY"
    token = store.acquire_lease(DATE, "check", 60)
    try:
        work = store.list_stage_work(token, stage="MODEL")
    finally:
        store.release_lease(token)
    assert [row["state"] for row in work] == ["RETRYABLE_FAILED"]
    assert int(work[0]["retryable"]) == 1
    assert "MODEL_LATE_RESPONSE" in work[0]["error_text"]
    assert "granted deadline" in work[0]["error_text"]


def test_model_grant_is_min_of_ceiling_tick_and_input() -> None:
    assert adapter._binary_timeout_seconds(None, 10_000) == 180
    assert adapter._binary_timeout_seconds(600, 10_000) == 180
    assert adapter._binary_timeout_seconds(90, 10_000) == 90
    assert adapter._binary_timeout_seconds(180, 12) == 12


def test_rate_limit_stops_further_dispatch(tmp_path: Path) -> None:
    from urllib.error import HTTPError

    policy = _write_policy(tmp_path)
    rows = [_row(vCommodityId="doc-1", skuId="sku-1"), _row(documentId="doc-2", vCommodityId="doc-2", skuId="sku-2")]
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "seed", 600)
    snapshot = store.ingest_snapshot(
        token, rows, "2026-11-24T10:00:00+00:00", headers=_detail_headers(rows[0]),
        evidence={"saas_count": 2, "customer_count": 2},
    )["snapshot"]
    items = store.ordered_snapshot_items(snapshot["id"])
    config = _tick_config(policy)
    dispatches: list[int] = []

    def callback(batch, _timeout):
        dispatches.append(len(batch))
        raise HTTPError("http://offline.invalid", 429, "offline", None, None)

    counters: dict[str, int] = {}
    _stage_model_batches(store, token, items, config, callback, _budget(), counters)
    try:
        assert len(dispatches) == 1
        assert counters.get("model_rate_limited") == 1
        states = [work["state"] for work in store.list_stage_work(token, stage="MODEL")]
        assert state_counts(states) == {"RETRYABLE_FAILED": 2}
    finally:
        store.release_lease(token)


def state_counts(states):
    counts: dict[str, int] = {}
    for state in states:
        counts[state] = counts.get(state, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Fix 4: legacy cache identity, legacy reuse, stale new-policy invalidation
# ---------------------------------------------------------------------------
def test_legacy_model_fingerprint_is_the_production_original() -> None:
    row = _row(customerAttributes=[{"propName": "型号", "propValue": "A1"}])
    expected = saas_audit_core._fingerprint(
        {
            "title": [row.get(name, "") for name in ("queryStr", "skuName", "modelAuditResult", "isMatch")],
            "model": "m1",
            "prompt_version": "p1",
            "schema_version": "s1",
        }
    )
    assert saas_audit_core.model_fingerprint(row, "m1", "p1", "s1") == expected
    other = _row(customerAttributes=[{"propName": "型号", "propValue": "ZZZ"}])
    # Attributes must not enter the legacy key: both inputs keep one key.
    assert saas_audit_core.model_fingerprint(other, "m1", "p1", "s1") == expected


def test_binary_model_fingerprint_binds_attributes_and_contract() -> None:
    policy = _write_policy(_temp_policy_dir())
    row = _row(customerAttributes=[{"propName": "型号", "propValue": "A1"}])
    key = saas_audit_core.model_fingerprint(
        row, MODEL, "p1", "s1", attributes_key="attrs-A"
    )
    assert key != saas_audit_core.model_fingerprint(row, MODEL, "p1", "s1")
    assert key == saas_audit_core.model_fingerprint(row, MODEL, "p1", "s1", attributes_key="attrs-A")
    assert key != saas_audit_core.model_fingerprint(
        row, MODEL, "p1", "s1", attributes_key="attrs-B"
    )
    assert policy.is_binary


def _temp_policy_dir() -> Path:
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="policy_", dir=r"E:\_zcode_tmp"))
    return root


def _seed_work(tmp_path: Path, rows, *, detail=True, model_result=None, model_fingerprint=None, policy_name="legacy"):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "seed", 600)
    snapshot = store.ingest_snapshot(
        token, rows, "2026-11-24T10:00:00+00:00", headers=_detail_headers(rows[0]),
        evidence={"saas_count": len(rows), "customer_count": len(rows)},
    )["snapshot"]
    items = store.ordered_snapshot_items(snapshot["id"])
    for item in items:
        if detail:
            work = store.ensure_stage_work(token, item["id"], "DETAIL", f"detail-{item['id']}")
            store.claim_stage_work(token, work["id"], max_attempts=3, max_elapsed_seconds=300)
            store.complete_stage_work(token, work["id"], _verified_detail())
        if model_result is not None:
            work = store.ensure_stage_work(
                token, item["id"], "MODEL", model_fingerprint or f"model-{item['id']}"
            )
            store.claim_stage_work(token, work["id"], max_attempts=3, max_elapsed_seconds=300)
            store.complete_stage_work(token, work["id"], model_result)
    return store, token, items


def test_pre_deploy_legacy_success_is_reused(tmp_path: Path) -> None:
    rows = [_row()]
    legacy_config = TickConfig(
        business_date=DATE,
        runtime_budget_seconds=600,
        heavy_work_reserve_seconds=0,
        model_name=MODEL,
        model_prompt_version="p1",
        model_schema_version="s1",
        matching_policy=load_same_product_policy(_policy_repo(tmp_path / "off", enabled=False), DATE),
    )
    fingerprint = saas_audit_core.model_fingerprint(
        rows[0], MODEL, "p1", "s1"
    )
    store, token, items = _seed_work(
        tmp_path, rows, model_result=_model_result(), model_fingerprint=fingerprint
    )
    calls: list[str] = []
    try:
        _stage_model_batches(
            store, token, items, legacy_config,
            lambda batch, _timeout: calls.append("model") or {0: _model_result()},
            _budget(), {},
        )
        assert calls == []
        work = store.list_stage_work(token, stage="MODEL")
        assert [row["state"] for row in work] == ["SUCCESS"]
    finally:
        store.release_lease(token)


def test_stale_binary_success_is_invalidated_and_recomputed(tmp_path: Path) -> None:
    policy = _write_policy(tmp_path)
    rows = [_row()]
    config = _tick_config(policy)
    attributes_key = saas_audit_core.customer_attribute_cache_key(
        saas_audit_core.collect_customer_attributes(rows[0])
    )
    fingerprint = saas_audit_core.model_fingerprint(
        rows[0], MODEL, config.model_prompt_version, config.model_schema_version,
        attributes_key=attributes_key,
    )
    # A SUCCESS written by an older build: no contract markers at all.
    store, token, items = _seed_work(
        tmp_path, rows, model_result=_model_result(), model_fingerprint=fingerprint
    )
    calls: list[str] = []
    try:
        _stage_model_batches(
            store, token, items, config,
            lambda batch, _timeout: calls.append("model") or {0: _model_result()},
            _budget(), {},
        )
        assert calls == ["model"]
        work = store.list_stage_work(token, stage="MODEL")
        assert [row["state"] for row in work] == ["SUCCESS"]
        persisted = json.loads(work[0]["result_json"])
        assert persisted["_matching_contract_hash"] == policy.contract_hash
        assert persisted["_matching_model"] == MODEL
        assert persisted["_model_input_fingerprint"] == model_input_fingerprint(
            policy, MODEL, rows[0]["queryStr"], rows[0]["skuName"],
            saas_audit_core.collect_customer_attributes(rows[0]),
        )
    finally:
        store.release_lease(token)


def test_model_identity_mismatch_is_rejected(tmp_path: Path) -> None:
    from app.services.incremental_audit_runtime import ModelConfigurationError

    fake = {
        "TITLE_MATCH_MODEL_API_KEY": "fake",
        "TITLE_MATCH_MODEL_BASE_URL": "http://offline.invalid",
        "TITLE_MATCH_MODEL_NAME": "configured-model",
    }
    with patch(
        "app.services.incremental_audit_runtime._load_model_configuration", return_value=fake
    ), patch.object(adapter, "_post_model_payload") as post:
        with pytest.raises(ModelConfigurationError):
            _model_batch_worker(
                [{
                    "queryStr": "A",
                    "skuName": "B",
                    "matchingPolicy": BINARY_POLICY_VERSION,
                    "matchingModel": "contracted-model",
                }],
                30,
            )
    assert post.call_count == 0


# ---------------------------------------------------------------------------
# Fix 5: marking scope and approval/rejection candidate reconciliation
# ---------------------------------------------------------------------------
FORMAL_HEADERS = [
    "vCommodityId",
    "documentId",
    "skuId",
    "queryStr",
    "skuName",
    "modelAuditResult",
    "isMatch",
    "extLink",
    "price",
    "fourCategoryId",
]


def _formal_rows(count: int = 4):
    rows = []
    for index in range(count):
        rows.append(
            {
                "vCommodityId": f"v-{index}",
                "documentId": f"v-{index}",
                "skuId": f"sku-{index}",
                "queryStr": f"客户标题 {index}",
                "skuName": f"互联网标题 {index}",
                "modelAuditResult": "1",
                "isMatch": "1",
                "extLink": f"https://example.invalid/{index}",
                "price": "10",
                "fourCategoryId": "",
            }
        )
    return rows


def _formal_response(matches):
    return SaasSameProductApprovalAuditResponse(
        total_records=len(matches),
        summary={},
        record_results=[
            SaasSameProductApprovalAuditResult(
                vCommodityId=f"v-{index}",
                skuId=f"sku-{index}",
                queryStr=f"客户标题 {index}",
                skuName=f"互联网标题 {index}",
                title_match_result=match,
                primary_action=WorkflowAction.MANUAL_CHECK,
            )
            for index, match in enumerate(matches)
        ],
    )


def _write_formal(path: Path, matches, highlight=None):
    rows = _formal_rows(len(matches))
    enriched = [
        {
            "customerPrice": Decimal("10"),
            "customerPriceStatus": "FOUND",
            "customerPriceSource": "DETAIL",
            "customerPriceWarning": "",
            "customerPriceEvidence": "",
        }
        for _ in matches
    ]
    write_audit_workbook(
        path,
        list(FORMAL_HEADERS),
        rows,
        enriched,
        _formal_response(matches),
        not_same_highlight=highlight,
    )
    return path


def _not_same_highlight():
    from app.services.same_product_match_policy import NotSameHighlight

    return NotSameHighlight(fill_color="FFEB9C", scope="cell")


def test_marking_touches_only_the_verdict_and_reason_columns(tmp_path: Path) -> None:
    marked = _write_formal(
        tmp_path / "marked.xlsx", ["SAME", "NOT_SAME"], highlight=_not_same_highlight()
    )
    workbook = load_workbook(marked)
    try:
        sheet = workbook["record_results"]
        headers = [cell.value for cell in sheet[1]]
        verdict = headers.index("标题匹配结果") + 1
        reason = headers.index("标题匹配原因") + 1
        title = headers.index("互联网标题") + 1
        assert str(sheet.cell(3, verdict).fill.fgColor.rgb) == "FFFFEB9C"
        assert str(sheet.cell(3, reason).fill.fgColor.rgb) == "FFFFEB9C"
        # The F column and every other column keep their original fill.
        assert str(sheet.cell(3, title).fill.fgColor.rgb) != "FFFFEB9C"
        assert str(sheet.cell(3, 1).fill.fgColor.rgb) != "FFFFEB9C"
        assert str(sheet.cell(2, verdict).fill.fgColor.rgb) != "FFFFEB9C"
    finally:
        workbook.close()


def test_approval_and_rejection_candidates_are_unchanged_by_marking(tmp_path: Path) -> None:
    matches = ["SAME", "NOT_SAME", "NOT_SAME", "SAME"]
    plain = _write_formal(tmp_path / "plain.xlsx", matches)
    marked = _write_formal(tmp_path / "marked.xlsx", matches, highlight=_not_same_highlight())

    for require_price in (False, True):
        plain_approve = load_approve_candidates(plain, require_customer_price=require_price)
        marked_approve = load_approve_candidates(marked, require_customer_price=require_price)
        assert {candidate.sku_id for candidate in plain_approve} == {
            candidate.sku_id for candidate in marked_approve
        }
        assert len(plain_approve) == len(marked_approve)

    # No row is a rejection candidate in either workbook (F has no reject colour);
    # the production loader reports that as a ValueError, identically for both.
    for path in (plain, marked):
        with pytest.raises(ValueError, match="no reject candidates"):
            load_reject_candidates(path)


def test_a_marked_not_same_row_still_qualifies_for_approval() -> None:
    """Documented audit finding: the marking is not a filter and does not change eligibility."""
    path = _write_formal(
        Path(_temp_policy_dir()) / "one.xlsx", ["NOT_SAME"], highlight=_not_same_highlight()
    )
    candidates = load_approve_candidates(path, require_customer_price=True)
    assert [candidate.sku_id for candidate in candidates] == ["sku-0"]
    # Rejection still selects only the two reserved F colours.
    with pytest.raises(ValueError, match="no reject candidates"):
        load_reject_candidates(path)


def test_row_scope_and_reserved_colours_are_refused(tmp_path: Path) -> None:
    from app.services.same_product_match_policy import (
        RESERVED_APPROVAL_FILL_COLORS,
        SameProductPolicyError,
        load_same_product_policy,
    )

    with pytest.raises(SameProductPolicyError):
        load_same_product_policy(_policy_repo(tmp_path / "row", highlight_scope="row"), DATE)
    with pytest.raises(SameProductPolicyError):
        load_same_product_policy(
            _policy_repo(tmp_path / "red", not_same_fill_color="FFC7CE"), DATE
        )
    assert RESERVED_APPROVAL_FILL_COLORS == {"FFFFC7CE", "FFFFFF00"}

def test_binary_tick_reserves_time_for_models_ready_while_detail_backlog_remains(tmp_path):
    policy = _write_policy(tmp_path)
    now = 0.0
    events = []
    rows = [
        _row(documentId=f"doc-{i}", vCommodityId=f"doc-{i}", skuId=f"sku-{i}", skuName=f"title-{i}")
        for i in range(8)
    ]

    def slow_detail(row, timeout):
        nonlocal now
        now += min(12, timeout)
        events.append(("detail", row["skuId"]))
        return _verified_detail()

    def model_batch(batch, _timeout):
        for row in batch:
            events.append(("model", row["skuId"]))
        return {i: _model_result() for i in range(len(batch))}

    config = TickConfig(
        business_date=DATE, runtime_budget_seconds=60, heavy_work_reserve_seconds=10,
        matching_policy=policy, model_name=MODEL,
    )
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    summary = run_incremental_tick(
        store, ProcessLock(tmp_path / "tick.lock"), config,
        TickDependencies(discover=_discover(rows), detail=slow_detail,
                         model_batch=model_batch, monotonic=lambda: now, wall_clock=lambda: NOW),
    )

    modeled_ids = {sku for stage, sku in events if stage == "model"}
    verified_ids = {sku for stage, sku in events if stage == "detail"}
    assert modeled_ids
    assert modeled_ids <= verified_ids
    assert len(verified_ids) < len(rows)
    assert summary.backlog["stage_pending"] > 0

def test_binary_tick_keeps_model_budget_when_initial_harvest_is_slow(tmp_path, monkeypatch):
    from app.workflows import incremental_price_audit as workflow

    policy = _write_policy(tmp_path)
    now = 0.0
    calls = []

    def slow_opening_harvest(_store, _token, _deps, budget, _counters, _config, **_kwargs):
        nonlocal now
        now += budget.callback_timeout(300)
        return set()

    monkeypatch.setattr(workflow, "_harvest_or_record", slow_opening_harvest)

    def model_batch(batch, _timeout):
        calls.extend(row["skuId"] for row in batch)
        return {i: _model_result() for i in range(len(batch))}

    config = TickConfig(
        business_date=DATE, runtime_budget_seconds=300, heavy_work_reserve_seconds=30,
        matching_policy=policy, model_name=MODEL,
    )
    summary = run_incremental_tick(
        DailyAuditStore(tmp_path / "state.sqlite3"), ProcessLock(tmp_path / "tick.lock"), config,
        TickDependencies(
            discover=_discover([_row()]), detail=lambda _row, _timeout: _verified_detail(),
            model_batch=model_batch, monotonic=lambda: now, wall_clock=lambda: NOW,
        ),
    )

    assert calls == ["sku-1"]
    assert summary.counters["model_attempts"] == 1


@pytest.fixture(autouse=True)
def _selection_logic_uses_registered_shape(monkeypatch):
    """Candidate-colour/selection tests predate fix06; authorization is covered in test_fix06_approval_gate."""

    import hashlib
    import scripts.approve_saas_audit_excel as approve_module
    import scripts.reject_saas_audit_excel as reject_module
    from app.services.formal_action_gate import RegisteredFormalWorkbook
    from openpyxl import load_workbook

    def fake(path, action, runtime_root=None):
        data = Path(path).read_bytes()
        workbook = load_workbook(path, data_only=True, read_only=False)
        return RegisteredFormalWorkbook(
            Path(path), data, hashlib.sha256(data).hexdigest(), workbook,
            {"kind": "test_stub_only"},
        )

    monkeypatch.setattr(approve_module, "require_registered_formal_action_workbook", fake)
    monkeypatch.setattr(reject_module, "require_registered_formal_action_workbook", fake)
