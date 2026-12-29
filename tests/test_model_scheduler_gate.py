"""WP2 RED/GREEN contracts: model concurrency authority, hard budget, worker deadlines,
durable 429 breaker, unified execution gate, skip follow-up state.

All tests are offline: tmp SQLite only, fake clocks, no network, no production state.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import app.services.incremental_audit_runtime as runtime_module
import app.services.title_match_model_adapter as adapter
import scripts.incremental_price_audit as cli
from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.services.incremental_audit_runtime import RuntimeConfigurationError, run_runtime_command
from app.services.incremental_audit_status import collect_runtime_status
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickBudget,
    TickConfig,
    TickDependencies,
    _config_for_policy,
    _stage_model_batches,
    run_incremental_tick,
)

BUSINESS_DATE = "2026-08-11"


# --------------------------------------------------------------------------- helpers


class Clock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def monotonic(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _rows(count: int = 1):
    return [
        {
            "vCommodityId": f"doc-{index}",
            "documentId": f"doc-{index}",
            "skuId": f"sku-{index}",
            "extLink": "",
            "fourCategoryId": "cat",
            "list_reference_price": "10",
            "queryStr": f"title-{index}",
            "skuName": f"candidate-{index}",
            "mall_key": "mall-a",
        }
        for index in range(count)
    ]


def _discover(rows):
    def discover(_timeout):
        return DiscoveredState(
            observed_at=datetime(2026, 8, 11, 10, 1, tzinfo=UTC),
            headers=["vCommodityId"],
            rows=rows,
            source_fingerprints=[f"source-{row['vCommodityId']}" for row in rows],
            customer_fingerprints=[f"customer-{row['vCommodityId']}" for row in rows],
            evidence={"saas_count": len(rows), "customer_count": len(rows)},
        )

    return discover


def _healthy_detail(_row, _timeout):
    return {
        "customerPrice": "10",
        "customerPriceStatus": "FOUND",
        "customerPriceSource": "DETAIL_REFERENCE_INFOS",
        "customerPriceWarning": "",
        "customerPriceEvidence": "reference price 1 = 10",
    }


def _deps(rows, clock: Clock, *, detail=_healthy_detail, model=None, wall_clock=None):
    return TickDependencies(
        discover=_discover(rows),
        harvest=lambda _jobs, _timeout: {},
        detail=detail,
        model=model or (lambda _row, _timeout: {"match_result": "SAME"}),
        monotonic=clock.monotonic,
        wall_clock=wall_clock or (lambda: datetime(2026, 8, 11, 10, 2, tzinfo=UTC)),
    )


def _config(clock: Clock, **overrides) -> TickConfig:
    base = dict(
        business_date=BUSINESS_DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=10,
        lease_ttl_seconds=90,
        cutoff_at=datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
        source_stability_seconds=0.0,
    )
    base.update(overrides)
    return TickConfig(**base)


def _store_rows(tmp_path: Path, count: int = 1):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "test", 300)
    rows = _rows(count)
    ingested = store.ingest_snapshot(
        token,
        rows,
        datetime(2026, 8, 11, 10, 1, tzinfo=UTC).isoformat(timespec="seconds"),
        source_fingerprints=[f"source-{row['vCommodityId']}" for row in rows],
        customer_fingerprints=[f"customer-{row['vCommodityId']}" for row in rows],
        headers=["vCommodityId"],
    )
    items = store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))
    return store, token, items


def _valid_model_env(root: Path) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "model.env").write_text(
        "TITLE_MATCH_MODEL_API_KEY=offline-key\n"
        "TITLE_MATCH_MODEL_BASE_URL=https://fixture.invalid/v1\n"
        "TITLE_MATCH_MODEL_NAME=offline-model\n",
        encoding="utf-8",
    )
    return data


def _clear_tuning(monkeypatch) -> None:
    for key in runtime_module._MODEL_RUNTIME_TUNING_KEYS:
        monkeypatch.delenv(key, raising=False)


# --------------------------------------------------------------------------- S01 config authority


def test_policy_config_257_fails_loud_at_load(tmp_path):
    from app.services.same_product_match_policy import SameProductPolicyError, load_same_product_policy

    config = tmp_path / "config"
    config.mkdir()
    (config / "same_product_match.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "policy_version": "attributes_binary_v1",
                "effective_business_date": "2026-11-24",
                "max_concurrency": 257,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SameProductPolicyError):
        load_same_product_policy(tmp_path, BUSINESS_DATE)


def test_env_concurrency_above_hard_ceiling_fails_loud(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "model.env").write_text("TITLE_MATCH_MODEL_MAX_CONCURRENCY=257\n", encoding="utf-8")
    monkeypatch.setattr(runtime_module, "PROJECT_DATA_ROOT", data)
    for key in runtime_module._MODEL_RUNTIME_TUNING_KEYS:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RuntimeConfigurationError):
        runtime_module._runtime_model_max_concurrency()


def test_config_for_policy_cannot_exceed_hard_ceiling():
    from app.services.same_product_match_policy import (
        BINARY_POLICY_VERSION,
        MAX_CONCURRENCY,
        SameProductPolicy,
        SameProductPolicyError,
    )

    # Direct construction is now the same fail-closed boundary as the loader:
    # a 256-concurrency policy cannot even exist, so it cannot reach the engine.
    with pytest.raises(SameProductPolicyError):
        SameProductPolicy(
            policy_version=BINARY_POLICY_VERSION,
            selected=True,
            max_concurrency=MAX_CONCURRENCY + 1,
            model_name="offline-model",
        )

    policy = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        selected=True,
        max_concurrency=MAX_CONCURRENCY,
        model_name="offline-model",
    )
    effective = _config_for_policy(
        TickConfig(business_date=BUSINESS_DATE, model_max_concurrency=MAX_CONCURRENCY),
        policy,
    )
    assert effective.model_max_concurrency <= MAX_CONCURRENCY
    # The lab-only worker cap is a lower bound, never a way to raise it.
    capped = _config_for_policy(
        TickConfig(
            business_date=BUSINESS_DATE,
            model_max_concurrency=MAX_CONCURRENCY,
            model_worker_limit=1,
        ),
        policy,
    )
    assert capped.model_max_concurrency == 1


def test_invalid_model_config_fails_before_run_dir_or_batch_state(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    data.mkdir()
    (data / "model.env").write_text("TITLE_MATCH_MODEL_MAX_CONCURRENCY=0\n", encoding="utf-8")
    monkeypatch.setattr(runtime_module, "PROJECT_DATA_ROOT", data)
    monkeypatch.setattr(runtime_module, "PROJECT_ROOT", tmp_path)
    _clear_tuning(monkeypatch)
    monkeypatch.setattr(runtime_module, "_configured_model_name", lambda *a, **k: "offline-model")
    runtime_root = tmp_path / "runtime"

    with pytest.raises(RuntimeConfigurationError):
        run_runtime_command(
            "tick",
            business_date=BUSINESS_DATE,
            runtime_root=runtime_root,
            dependencies=_deps([], Clock()),
        )

    paths = runtime_module.runtime_paths(BUSINESS_DATE, runtime_root)
    assert not paths.run_dir.exists()
    assert not (paths.run_dir / "BATCH_STATE.md").exists()
    assert not paths.state_path.exists()


def test_effective_model_config_logged_exactly_once(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    data.mkdir()
    (data / "model.env").write_text(
        "TITLE_MATCH_MODEL_API_KEY=offline-key\n"
        "TITLE_MATCH_MODEL_BASE_URL=https://fixture.invalid/v1\n"
        "TITLE_MATCH_MODEL_NAME=offline-model\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_module, "PROJECT_DATA_ROOT", data)
    monkeypatch.setattr(runtime_module, "PROJECT_ROOT", tmp_path)
    _clear_tuning(monkeypatch)
    monkeypatch.setattr(runtime_module, "_configured_model_name", lambda *a, **k: "offline-model")
    monkeypatch.setattr(
        runtime_module,
        "run_incremental_tick",
        lambda *_a, **_k: runtime_module.TickSummary("COMPLETED", (), {}, {}, None),
    )
    run_runtime_command(
        "tick",
        business_date=BUSINESS_DATE,
        runtime_root=tmp_path / "runtime",
        dependencies=_deps([], Clock()),
    )
    captured = capsys.readouterr()
    lines = [
        line
        for line in (captured.out + captured.err).splitlines()
        if line.startswith("model_config_effective ")
    ]
    assert len(lines) == 1
    payload = json.loads(lines[0].split(" ", 1)[1])
    assert payload["effective_concurrency"] == 256
    assert payload["tuning_concurrency"] == 256
    assert payload["policy_max_concurrency"] is None
    assert payload["concurrency_notes"] == []


def test_effective_model_config_log_reports_binary_policy_bound(
    tmp_path, monkeypatch, capsys
):
    """The stderr line must report the bound the binary tick really uses.

    Production wrote ``TITLE_MATCH_MODEL_MAX_CONCURRENCY=12`` into
    ``data/model.env`` while the binary policy ran at 256; printing only the
    tuning value made the operator read a 256-bound tree as "effective 12".
    """
    data = tmp_path / "data"
    data.mkdir()
    (data / "model.env").write_text(
        "TITLE_MATCH_MODEL_API_KEY=offline-key\n"
        "TITLE_MATCH_MODEL_BASE_URL=https://fixture.invalid/v1\n"
        "TITLE_MATCH_MODEL_NAME=offline-model\n"
        "TITLE_MATCH_MODEL_MAX_CONCURRENCY=12\n",
        encoding="utf-8",
    )
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    policy_source = (
        Path(__file__).resolve().parents[1] / "config" / "same_product_match.json"
    )
    policy_doc = json.loads(policy_source.read_text(encoding="utf-8"))
    policy_doc["effective_business_date"] = "2026-01-01"
    (config_dir / "same_product_match.json").write_text(
        json.dumps(policy_doc), encoding="utf-8"
    )
    monkeypatch.setattr(runtime_module, "PROJECT_DATA_ROOT", data)
    monkeypatch.setattr(runtime_module, "PROJECT_ROOT", tmp_path)
    _clear_tuning(monkeypatch)
    monkeypatch.setattr(
        runtime_module, "_configured_model_name", lambda *a, **k: "offline-model"
    )
    monkeypatch.setattr(
        runtime_module,
        "run_incremental_tick",
        lambda *_a, **_k: runtime_module.TickSummary("COMPLETED", (), {}, {}, None),
    )
    run_runtime_command(
        "tick",
        business_date=BUSINESS_DATE,
        runtime_root=tmp_path / "runtime",
        dependencies=_deps([], Clock()),
    )
    captured = capsys.readouterr()
    lines = [
        line
        for line in (captured.out + captured.err).splitlines()
        if line.startswith("model_config_effective ")
    ]
    assert len(lines) == 1
    payload = json.loads(lines[0].split(" ", 1)[1])
    assert payload["effective_concurrency"] == 256
    assert payload["tuning_concurrency"] == 12
    assert payload["policy_max_concurrency"] == 256
    assert "binary_policy_overrides_tuning" in payload["concurrency_notes"]
    assert (
        "tuning_below_hard_ceiling_without_provider_quota"
        in payload["concurrency_notes"]
    )


# --------------------------------------------------------------------------- S04/S05 hard budget reservation


def test_callback_timeout_never_grants_the_reserved_tail():
    clock = Clock(1000.0)
    budget = TickBudget(1000.0, 300.0, 120.0, clock.monotonic)
    clock.value = 1179.0  # remaining == 121 > reserve == 120
    assert budget.callback_timeout(180.0, reserve_seconds=120.0) == pytest.approx(1.0)


def test_legacy_model_path_reserves_budget(tmp_path):
    clock = Clock()
    detail_calls: list[float] = []
    model_calls: list[float] = []
    rows = _rows(20)

    def detail(_row, _timeout):
        detail_calls.append(1)
        clock.advance(10.0)
        return _healthy_detail(_row, _timeout)

    def model(_row, timeout):
        model_calls.append(timeout)
        return {"match_result": "SAME"}

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "tick.lock"),
        _config(clock, runtime_budget_seconds=300, heavy_work_reserve_seconds=10),
        _deps(rows, clock, detail=detail, model=model),
    )

    assert model_calls, f"legacy Detail starved the model: {summary.outcome}"
    assert len(detail_calls) < len(rows), "Detail ran through the model reservation"
    assert max(model_calls) <= 300.0 - 10.0


# --------------------------------------------------------------------------- S02 worker deadline


def test_non_punctual_worker_cannot_hang_tick(tmp_path):
    store, token, items = _store_rows(tmp_path, 2)
    release = threading.Event()
    calls = {"count": 0}

    def batch_worker(rows, _timeout):
        calls["count"] += 1
        release.wait(timeout=30)
        return {index: {"match_result": "SAME"} for index, _row in enumerate(rows)}

    config = TickConfig(
        business_date=BUSINESS_DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=10,
        lease_ttl_seconds=90,
        model_batch_size=1,
        model_max_concurrency=2,
        model_timeout_seconds=2,
    )
    budget = TickBudget(time.monotonic(), 30.0, 5.0, time.monotonic)
    counters: dict[str, int] = {}
    finished = threading.Event()

    fixed_wall = lambda: datetime(2026, 8, 11, 10, 5, tzinfo=UTC)

    def run_stage():
        try:
            _stage_model_batches(
                store, token, items, config, batch_worker, budget, counters, fixed_wall
            )
        finally:
            finished.set()

    thread = threading.Thread(target=run_stage, daemon=True)
    thread.start()
    assert finished.wait(timeout=12.0), "tick is still hung on a non-punctual model worker"
    release.set()
    thread.join(timeout=5.0)

    works = store.list_stage_work(token, stage="MODEL")
    assert works
    assert all(work["state"] in {"RETRYABLE_FAILED", "PENDING", "TERMINAL_FAILED"} for work in works)
    assert counters.get("model_abandoned", 0) >= 1


# --------------------------------------------------------------------------- S06 late success


def test_late_success_is_retryable_and_never_published(tmp_path):
    clock = Clock(100.0)
    store, token, items = _store_rows(tmp_path, 1)
    config = TickConfig(
        business_date=BUSINESS_DATE,
        runtime_budget_seconds=100,
        heavy_work_reserve_seconds=10,
        lease_ttl_seconds=90,
        model_batch_size=1,
        model_max_concurrency=1,
        model_max_attempts=8,
        model_max_elapsed_seconds=300,
        model_timeout_seconds=10,
    )
    budget = TickBudget(100.0, 100.0, 10.0, clock.monotonic)
    counters: dict[str, int] = {}

    fixed_wall = lambda: datetime(2026, 8, 11, 10, 5, tzinfo=UTC)

    def late_worker(rows, granted):
        clock.advance(float(granted) + 2.0)
        return {index: {"match_result": "SAME"} for index, _row in enumerate(rows)}

    _stage_model_batches(store, token, items, config, late_worker, budget, counters, fixed_wall)
    work = store.list_stage_work(token, stage="MODEL")[0]
    assert work["state"] == "RETRYABLE_FAILED", work
    assert work["retryable"] == 1
    assert work["result_json"] is None

    def punctual_worker(rows, _granted):
        return {index: {"match_result": "SAME"} for index, _row in enumerate(rows)}

    budget2 = TickBudget(clock.value, 1000.0, 10.0, clock.monotonic)
    _stage_model_batches(store, token, items, config, punctual_worker, budget2, counters, fixed_wall)
    work = store.list_stage_work(token, stage="MODEL")[0]
    assert work["state"] == "SUCCESS"
    assert int(work["attempts"]) == 2


# --------------------------------------------------------------------------- S09 skip follow-up state


def test_skipped_tick_records_followup_state_and_status(tmp_path):
    runtime_root = tmp_path / "runtime"
    paths = runtime_module.runtime_paths(BUSINESS_DATE, runtime_root)
    owner = ProcessLock(paths.lock_path).acquire(
        owner={
            "business_date": BUSINESS_DATE,
            "pid": 4242,
            "command": "tick",
            "started_at": "2026-08-11T20:30:00+08:00",
            "invocation": "manual",
        }
    )
    try:
        first = run_runtime_command(
            "tick",
            business_date=BUSINESS_DATE,
            runtime_root=runtime_root,
            dependencies=_deps([], Clock()),
        )
        second = run_runtime_command(
            "tick",
            business_date=BUSINESS_DATE,
            runtime_root=runtime_root,
            dependencies=_deps([], Clock()),
        )
    finally:
        owner.release()

    assert first.tick.outcome == "ALREADY_RUNNING"
    assert second.tick.outcome == "ALREADY_RUNNING"
    skip_path = paths.run_dir / "skip_state.json"
    assert skip_path.is_file(), "SKIPPED_ALREADY_RUNNING has no durable follow-up state"
    state = json.loads(skip_path.read_text(encoding="utf-8"))
    assert state["consecutive_skips"] == 2
    assert state["last_owner"]["pid"] == 4242
    assert state["next_action"]

    status = collect_runtime_status(business_date=BUSINESS_DATE, runtime_root=runtime_root)
    assert status["scheduler_overlap"]["consecutive_skips"] == 2


# --------------------------------------------------------------------------- S03/S07 gate (module-level)


def test_gate_breaker_persists_and_probes_and_ramps(tmp_path):
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime" / BUSINESS_DATE
    breaker = gate.ModelRateLimitBreaker(runtime_root=root, model_name="offline-model")
    now = datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
    breaker.record_rate_limited(now=now, retry_after_seconds=60)
    decision = breaker.evaluate(now=now)
    assert decision.allowed is False
    # Still open one tick later, but the persisted file must survive a new instance.
    reopened = gate.ModelRateLimitBreaker(runtime_root=root, model_name="offline-model")
    assert reopened.evaluate(now=now.replace(minute=0, second=30)).allowed is False
    # After the backoff, exactly one controlled probe is admitted.
    later = now.replace(minute=2)
    first = reopened.evaluate(now=later)
    second = reopened.evaluate(now=later)
    assert first.allowed is True and first.probe is True
    assert second.allowed is False
    reopened.record_success(now=later, probe=True)
    assert reopened.evaluate(now=later).allowed is True


def test_gate_audit_record_has_source_batch_duration_outcome(tmp_path):
    from app.services import model_execution_gate as gate

    audit_dir = tmp_path / "runtime" / BUSINESS_DATE
    with gate.model_scope(
        source="unit-test",
        business_date=BUSINESS_DATE,
        batch_key="batch-1",
        row_count=3,
        run_dir=audit_dir,
    ):
        ticket = gate.get_gate().begin_call(timeout=5.0)
        gate.get_gate().end_call(ticket, outcome="ok", http_status=200, duration_ms=12.5)
    records = [
        json.loads(line)
        for line in (audit_dir / "model_call_audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    call = [record for record in records if record["kind"] == "model_call"][-1]
    assert call["source"] == "unit-test"
    assert call["batch_key"] == "batch-1"
    assert call["outcome"] == "ok"
    assert call["duration_ms"] >= 0


def test_same_batch_cannot_run_in_two_entries_concurrently(tmp_path):
    from app.services import model_execution_gate as gate

    audit_dir = tmp_path / "runtime" / BUSINESS_DATE
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def first():
        try:
            with gate.model_scope(
                source="entry-a",
                business_date=BUSINESS_DATE,
                batch_key="same-batch",
                row_count=1,
                run_dir=audit_dir,
            ):
                entered.set()
                release.wait(timeout=10)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def second():
        try:
            with gate.model_scope(
                source="entry-b",
                business_date=BUSINESS_DATE,
                batch_key="same-batch",
                row_count=1,
                run_dir=audit_dir,
            ):
                pass
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=first, daemon=True)
    thread.start()
    assert entered.wait(timeout=5)
    second()
    release.set()
    thread.join(timeout=5)
    assert errors and isinstance(errors[0], gate.DuplicateModelBatch)


# --------------------------------------------------------------------------- S12 recover-model


def test_recover_model_preserves_attempt_evidence(tmp_path, monkeypatch):
    runtime_root = tmp_path / "runtime"
    paths = runtime_module.runtime_paths(BUSINESS_DATE, runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "test", 300)
    rows = _rows(1)
    ingested = store.ingest_snapshot(
        token,
        rows,
        datetime(2026, 8, 11, 10, 1, tzinfo=UTC).isoformat(timespec="seconds"),
        source_fingerprints=[f"source-{row['vCommodityId']}" for row in rows],
        customer_fingerprints=[f"customer-{row['vCommodityId']}" for row in rows],
        headers=["vCommodityId"],
    )
    items = store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))
    store.freeze_snapshot(token, int(ingested["snapshot"]["id"]))
    monkeypatch.setattr(runtime_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(runtime_module, "PROJECT_DATA_ROOT", _valid_model_env(tmp_path))
    monkeypatch.setattr(runtime_module, "_configured_model_name", lambda *a, **k: "offline-model")
    # Simulate a terminal late-response row with two durable attempts.
    from app.services.saas_audit_core import model_fingerprint

    fingerprint = model_fingerprint(
        items[0]["row"], "offline-model", runtime_module.TITLE_MATCH_PROMPT_VERSION,
        runtime_module.TITLE_MATCH_SCHEMA_VERSION,
    )
    store.ensure_stage_work(token, int(items[0]["id"]), "MODEL", fingerprint)
    work = store.list_stage_work(token, stage="MODEL")
    work_id = int(work[0]["id"])
    store.claim_stage_work(token, work_id, max_attempts=8, max_elapsed_seconds=300)
    store.fail_stage_work(
        token,
        work_id,
        elapsed_seconds=1.0,
        error="MODEL_LATE_RESPONSE: model callback returned after its granted deadline",
        retryable=True,
        max_attempts=8,
        max_elapsed_seconds=300,
    )
    # Make it terminal deterministically with the durable cap while keeping evidence.
    store.claim_stage_work(token, work_id, max_attempts=2, max_elapsed_seconds=300)
    store.fail_stage_work(
        token,
        work_id,
        elapsed_seconds=1.0,
        error="MODEL_LATE_RESPONSE: model callback returned after its granted deadline",
        retryable=True,
        max_attempts=2,
        max_elapsed_seconds=300,
    )
    terminal = store.get_stage_work(work_id)
    assert terminal["state"] == "TERMINAL_FAILED", terminal
    before_attempts = int(terminal["attempts"])

    called = []

    def fake_model_batch(rows, timeout_seconds):
        called.append((len(rows), timeout_seconds))
        return {index: {"match_result": "SAME"} for index, _row in enumerate(rows)}

    monkeypatch.setattr(runtime_module, "_model_batch_worker", fake_model_batch)
    result = runtime_module.run_model_recovery_command(
        business_date=BUSINESS_DATE,
        runtime_root=tmp_path / "runtime",
        stage_work_ids=[work_id],
        timeout_seconds=30.0,
    )
    assert result["outcome"] == "MODEL_RECOVERY_PENDING_REVIEW"
    recovered = store.get_stage_work(work_id)
    assert int(recovered["attempts"]) == before_attempts + 1, "recover-model silently reset attempts"
    assert called


# --------------------------------------------------------------------------- S03 durable 429 across ticks


def _fake_opener(*, raises=None, payload=None):
    calls = {"count": 0}

    class _Response:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return self._body

    class _Opener:
        def open(self, _req, timeout=None):
            calls["count"] += 1
            if raises is not None:
                from urllib import error as urlerror

                raise urlerror.HTTPError(
                    "https://fixture.invalid/v1", raises, "rate limited",
                    {"Retry-After": "60"}, None,
                )
            return _Response(json.dumps(payload).encode("utf-8"))

    return _Opener(), calls


def test_429_breaker_persists_across_ticks_and_admits_one_probe(tmp_path, monkeypatch):
    from urllib import error as urlerror

    from app.services import model_execution_gate as gate

    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "offline-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "offline-model")
    for key in ("TITLE_MATCH_MODEL_MAX_ATTEMPTS", "TITLE_MATCH_MODEL_MAX_ELAPSED_SECONDS"):
        monkeypatch.delenv(key, raising=False)

    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "test", 300)
    rows = [
        {
            "vCommodityId": "doc-0",
            "documentId": "doc-0",
            "skuId": "sku-0",
            "extLink": "",
            "fourCategoryId": "cat",
            "list_reference_price": "10",
            "queryStr": "q0",
            "skuName": "s0",
            "mall_key": "mall-a",
            "matchingPolicy": "attributes_binary_v1",
            "matchingModel": "offline-model",
        }
    ]
    ingested = store.ingest_snapshot(
        token,
        rows,
        datetime(2026, 8, 11, 10, 1, tzinfo=UTC).isoformat(timespec="seconds"),
        source_fingerprints=["source"],
        customer_fingerprints=["customer"],
        headers=["vCommodityId"],
    )
    items = store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))
    fixed_wall = lambda: datetime(2026, 8, 11, 10, 5, tzinfo=UTC)
    config = TickConfig(
        business_date=BUSINESS_DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=5,
        lease_ttl_seconds=90,
        model_batch_size=1,
        model_max_concurrency=2,
        model_max_attempts=8,
        model_max_elapsed_seconds=300,
        model_name="offline-model",
    )

    failing_opener, failing_calls = _fake_opener(raises=429)
    monkeypatch.setattr(adapter.request, "build_opener", lambda *_a, **_k: failing_opener)
    counters: dict[str, int] = {}
    _stage_model_batches(
        store, token, items, config, runtime_module._model_batch_worker,
        TickBudget(time.monotonic(), 60.0, 5.0, time.monotonic), counters, fixed_wall,
    )
    work = store.list_stage_work(token, stage="MODEL")[0]
    assert work["state"] == "RETRYABLE_FAILED"
    assert failing_calls["count"] == 1, "adapter kept calling the provider after the 429 breaker opened"
    assert counters.get("model_rate_limited", 0) >= 1

    run_dir = Path(str(store.path)).parent
    breaker_files = list(run_dir.glob("model_rate_limit_*.json"))
    assert breaker_files, "429 did not persist a durable breaker"
    breaker = gate.ModelRateLimitBreaker(
        run_dir=run_dir, model_name="offline-model"
    )
    assert breaker.evaluate().allowed is False

    # Second tick: breaker is still open; no provider call may be issued.
    _stage_model_batches(
        store, token, items, config, runtime_module._model_batch_worker,
        TickBudget(time.monotonic(), 60.0, 5.0, time.monotonic), counters, fixed_wall,
    )
    assert failing_calls["count"] == 1, "open breaker was bypassed on the next tick"

    # Third tick, after the backoff: exactly one controlled probe is admitted
    # and its success closes the breaker.
    real_now = gate.utc_now()
    monkeypatch.setattr(gate, "utc_now", lambda: real_now + __import__("datetime").timedelta(seconds=120))
    success_opener, success_calls = _fake_opener(
        payload={"是否同款": "是同款", "原因": "测试同款"}
    )
    monkeypatch.setattr(adapter.request, "build_opener", lambda *_a, **_k: success_opener)
    _stage_model_batches(
        store, token, items, config, runtime_module._model_batch_worker,
        TickBudget(time.monotonic(), 60.0, 5.0, time.monotonic), counters, fixed_wall,
    )
    work = store.list_stage_work(token, stage="MODEL")[0]
    assert work["state"] == "SUCCESS", work
    assert success_calls["count"] == 1, "probe window admitted more than one controlled probe"
    assert breaker.evaluate(now=gate.utc_now()).allowed is True

    audit = [
        json.loads(line)
        for line in (run_dir / "model_call_audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(record.get("outcome") == "rate_limited" for record in audit)
    assert any(record.get("outcome") == "ok" for record in audit)


def test_retry_after_header_is_honored(monkeypatch):
    from urllib import error as urlerror

    sleeps: list[float] = []
    monkeypatch.setattr(adapter.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.delenv("TITLE_MATCH_MODEL_MAX_ATTEMPTS", raising=False)
    monkeypatch.delenv("TITLE_MATCH_MODEL_MAX_ELAPSED_SECONDS", raising=False)
    calls = {"count": 0}

    def call(_remaining):
        calls["count"] += 1
        if calls["count"] == 1:
            raise urlerror.HTTPError(
                "https://fixture.invalid/v1", 429, "rate limited",
                {"Retry-After": "0.05"}, None,
            )
        return "ok"

    assert adapter._retry_model_call(
        "test", call, max_attempts=2, max_elapsed_seconds=5.0
    ) == "ok"
    assert sleeps and abs(sleeps[0] - 0.05) < 1e-9, sleeps

    def always_rate_limited(_remaining):
        raise urlerror.HTTPError(
            "https://fixture.invalid/v1", 429, "rate limited",
            {"Retry-After": "10"}, None,
        )

    with pytest.raises(adapter.ModelRateLimitedError):
        adapter._retry_model_call(
            "test", always_rate_limited, max_attempts=2, max_elapsed_seconds=2.0
        )


# --------------------------------------------------------------------------- S07 entry gate / S08 metrics


def test_gate_ceiling_can_only_be_lowered(tmp_path):
    from app.services import model_execution_gate as gate

    gate.reset_gate_for_tests()
    instance = gate.get_gate()
    assert instance.configure(limit=256) == 256
    assert instance.effective_limit() == 256
    assert instance.configure(limit=4) == 4
    assert instance.effective_limit() == 4
    assert instance.configure(limit=None) == 256
    gate.reset_gate_for_tests()


def test_file_entry_calls_share_the_gate_audit_and_breaker(tmp_path, monkeypatch):
    from app.services import model_execution_gate as gate

    gate.reset_gate_for_tests()
    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "offline-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "offline-model")
    monkeypatch.setenv("CNNC_MODEL_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("CNNC_MODEL_BUSINESS_DATE", BUSINESS_DATE)
    monkeypatch.setenv("CNNC_MODEL_ENTRY_SOURCE", "step1-file-entry")
    opener, calls = _fake_opener(raises=429)
    monkeypatch.setattr(adapter.request, "build_opener", lambda *_a, **_k: opener)

    with pytest.raises(adapter.ModelCallRetryExhaustedError):
        adapter.call_title_match_model(
            adapter.TitleMatchModelRequest(
                query_str="q", sku_name="s", policy_version="attributes_binary_v1"
            ),
            max_attempts=1,
        )
    assert calls["count"] == 1
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    records = [
        json.loads(line)
        for line in (run_dir / "model_call_audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert records and records[0]["source"] == "step1-file-entry"
    assert records[0]["outcome"] == "rate_limited"
    assert list(run_dir.glob("model_rate_limit_*.json")), "file entry bypassed the durable breaker"
    gate.reset_gate_for_tests()


def test_tick_persists_model_diagnostics_and_effective_config(tmp_path):
    clock = Clock()
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "tick.lock"),
        _config(clock),
        _deps(_rows(1), clock),
    )
    run = store.get_run(BUSINESS_DATE)
    metrics = json.loads(str(run["metrics_json"]))
    assert metrics["model_effective_config"]["hard_ceiling"] == 256
    assert metrics["model_effective_config"]["effective_concurrency"] <= 256
    assert metrics["model_diagnostics"]["model_attempts"] >= 1
    assert summary.outcome in {"WAITING_REMOTE", "COMPLETED", "PENDING_RETRY", "BUDGET_EXHAUSTED"}


def test_failed_tick_still_persists_model_counters(tmp_path, monkeypatch):
    import app.workflows.incremental_price_audit as workflow_module

    clock = Clock()
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    calls = {"count": 0}

    def failing_backlog(*_args, **_kwargs):
        calls["count"] += 1
        raise RuntimeError("backlog projection exploded")

    monkeypatch.setattr(workflow_module, "_backlog", failing_backlog)
    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "tick.lock"),
        _config(clock),
        _deps(_rows(1), clock),
    )
    assert summary.outcome == "FAILED", summary
    run = store.get_run(BUSINESS_DATE)
    metrics = json.loads(str(run["metrics_json"]))
    assert metrics["model_tick_failed"] == "RuntimeError"
    assert metrics["model_diagnostics"]["model_attempts"] >= 1
