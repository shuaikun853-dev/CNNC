"""P2 monitoring timings, waits, auth provenance, blocker grouping and labels.

Everything here is offline: temporary SQLite/auth files and fake stores only.
No production runtime, network, credentials or scheduler is touched.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from app.services import incremental_audit_closeout as closeout_module
from app.services.closeout_timings import (
    build_materialization_record,
    closeout_timings_path,
    load_timings,
    materialization_timings_path,
    record_closeout_timing,
    record_materialization_timing,
)
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_materializer import (
    FrozenAuditArtifact,
    LegacyWorkbookMaterializer,
)
from app.services.incremental_audit_runtime import runtime_paths
from app.services.performance_monitor import (
    _auth_section,
    _bottleneck_text,
    _closeout_section,
    _excel_output_section,
    _manual_blockers_section,
    _model_section,
    _wait_section,
    build_performance_snapshot,
)
from app.workflows.incremental_price_audit import TickConfig, TickSummary

_accumulate = closeout_module._accumulate

DATE = "2026-12-17"
HEADERS = ("vCommodityId", "skuId", "extLink", "queryStr")


# ---------------------------------------------------------------------------
# materializer timing
# ---------------------------------------------------------------------------


def _rows():
    return (
        {"vCommodityId": "v-1", "skuId": "sku-1", "extLink": "https://example/a", "queryStr": "one"},
        {"vCommodityId": "v-2", "skuId": "sku-2", "extLink": "https://example/b", "queryStr": "two"},
    )


def _artifact():
    rows = _rows()
    return FrozenAuditArtifact(
        business_date="2026-08-11",
        tenant_id="188605",
        commodity_pool_id="222",
        output_identity="daily-final-20260811",
        frozen_snapshot_id="snapshot-1",
        frozen_snapshot_hash="snapshot-hash-1",
        frozen_snapshot_evidence={"count": len(rows)},
        headers=HEADERS,
        frozen_rows=rows,
        enriched_rows=tuple({"customerPrice": "10"} for _ in rows),
        audit_response={"record_results": tuple({"primary_action": "REVIEW"} for _ in rows)},
    )


def _writer(path, headers, rows, enriched, audit_response):
    workbook = Workbook()
    summary = workbook.active
    summary.title = "summary"
    summary.append(["total"])
    summary.append([len(rows)])
    sheet = workbook.create_sheet("record_results")
    sheet.append(list(headers))
    for row in rows:
        sheet.append([row.get(header, "") for header in headers])
    workbook.save(path)
    workbook.close()


def test_materializer_records_truthful_stages_and_reuse_unknown_vs_zero(tmp_path):
    output = tmp_path / "final.xlsx"
    mat = LegacyWorkbookMaterializer(writer=_writer)

    first = mat.materialize(_artifact(), output)
    timing = first.timing
    assert timing is not None
    assert timing["outcome"] == "published" and timing["reused"] is False
    for key in ("excel_generate_ms", "excel_save_publish_ms", "manifest_generate_validate_ms"):
        assert isinstance(timing[key], float) and timing[key] >= 0.0
    assert isinstance(timing["total_ms"], float) and timing["total_ms"] >= timing["excel_generate_ms"]
    assert "writer_ms" in timing["breakdown"]
    assert "embed_hash_ms" in timing["breakdown"]
    assert "validate_workbook_ms" in timing["breakdown"]
    assert "manifest_write_ms" in timing["breakdown"]

    doc = load_timings(materialization_timings_path(tmp_path))
    assert doc["aggregate"]["count"] == 1
    assert doc["aggregate"]["published_count"] == 1
    assert doc["latest"]["outcome"] == "published"
    assert doc["aggregate"]["stages"]["excel_generate_ms"]["count"] == 1

    second = mat.materialize(_artifact(), output)
    reused = second.timing
    assert second.reused is True and reused is not None
    assert reused["outcome"] == "reused"
    # A reuse never generates/saves a workbook: unknown/not-executed, not 0.
    assert reused["excel_generate_ms"] is None
    assert reused["excel_save_publish_ms"] is None
    assert isinstance(reused["manifest_generate_validate_ms"], float)
    doc = load_timings(materialization_timings_path(tmp_path))
    assert doc["aggregate"]["count"] == 2
    assert doc["aggregate"]["published_count"] == 1
    assert doc["aggregate"]["reused_count"] == 1
    assert doc["aggregate"]["stages"]["excel_generate_ms"]["count"] == 1
    assert doc["aggregate"]["stages"]["manifest_generate_validate_ms"]["count"] == 2
    assert doc["latest"]["outcome"] == "reused"


def test_materializer_failure_records_partial_timing_without_masking_error(tmp_path):
    output = tmp_path / "final.xlsx"

    def failing_writer(path, *_args):
        path.write_bytes(b"partial")
        raise RuntimeError("writer broke")

    with pytest.raises(RuntimeError, match="writer broke"):
        LegacyWorkbookMaterializer(writer=failing_writer).materialize(_artifact(), output)
    assert not output.exists()
    doc = load_timings(materialization_timings_path(tmp_path))
    latest = doc["latest"]
    assert latest["outcome"] == "failed"
    assert latest["error_type"] == "RuntimeError"
    assert isinstance(latest["excel_generate_ms"], float)  # writer was attempted
    assert latest["excel_save_publish_ms"] is None  # never published
    assert latest["manifest_generate_validate_ms"] is None  # never validated/generated


def test_materializer_timing_sidecar_failure_never_breaks_publication(tmp_path, monkeypatch):
    import app.services.incremental_audit_materializer as materializer_module

    def boom(*_args, **_kwargs):
        raise OSError("read-only timing dir")

    monkeypatch.setattr(materializer_module, "record_materialization_timing", boom)
    output = tmp_path / "final.xlsx"
    result = LegacyWorkbookMaterializer(writer=_writer).materialize(_artifact(), output)
    assert output.is_file() and result.manifest_path.is_file()
    assert result.timing["outcome"] == "published"


# ---------------------------------------------------------------------------
# closeout timing wrapper + gauge accumulation
# ---------------------------------------------------------------------------


class _FakeCloseoutStore:
    def __init__(self, path: Path, run_state: str = "FINALIZED") -> None:
        self.path = path
        self._state = run_state

    def get_run(self, _day):
        return {"state": self._state, "frozen_snapshot_id": 1}


def _run_fake_closeout(store, tmp_path, monotonic):
    return closeout_module.run_closeout(
        store,
        object(),
        TickConfig(business_date=DATE, runtime_budget_seconds=600),
        None,
        closeout_module.CloseoutConfig(wall_budget_seconds=10.0),
        output_path=tmp_path / "final.xlsx",
        monotonic=monotonic,
        sleep=lambda _seconds: None,
    )


def test_closeout_timing_wrapper_records_single_and_daily_cumulative(tmp_path):
    state = tmp_path / "state.sqlite3"
    state.write_bytes(b"")
    store = _FakeCloseoutStore(state)

    # wrapper start, impl start, impl loop clock, wrapper end
    clock = iter([100.0, 100.2, 100.3, 104.7])
    summary, publication, blocked, blocked_type = _run_fake_closeout(
        store, tmp_path, lambda: next(clock)
    )
    assert summary.outcome == "ALREADY_FINALIZED"
    assert publication is None and blocked is None and blocked_type is None
    doc = load_timings(closeout_timings_path(tmp_path))
    assert doc["aggregate"]["count"] == 1
    assert doc["latest"]["elapsed_seconds"] == 4.7
    assert doc["latest"]["outcome"] == "ALREADY_FINALIZED"
    assert doc["latest"]["passes"] == 0
    assert doc["aggregate"]["elapsed_seconds_total"] == 4.7

    clock = iter([200.0, 200.1, 200.2, 202.0])
    _run_fake_closeout(store, tmp_path, lambda: next(clock))
    doc = load_timings(closeout_timings_path(tmp_path))
    assert doc["aggregate"]["count"] == 2
    assert doc["aggregate"]["elapsed_seconds_total"] == 6.7
    assert doc["aggregate"]["elapsed_seconds_avg"] == 3.35
    assert doc["aggregate"]["elapsed_seconds_max"] == 4.7
    assert doc["latest"]["elapsed_seconds"] == 2.0
    assert len(doc["runs"]) == 2


def test_closeout_timing_wrapper_records_exception_and_never_masks_it(tmp_path):
    state = tmp_path / "state.sqlite3"
    state.write_bytes(b"")

    class _RaisingStore:
        path = state

        def get_run(self, _day):
            raise RuntimeError("database is gone")

    clock = iter([10.0, 10.0, 10.0, 10.0])
    with pytest.raises(RuntimeError, match="database is gone"):
        _run_fake_closeout(_RaisingStore(), tmp_path, lambda: next(clock))
    doc = load_timings(closeout_timings_path(tmp_path))
    assert doc["latest"]["outcome"] == "EXCEPTION:RuntimeError"
    assert doc["latest"]["elapsed_seconds"] == 0.0  # measured real zero
    assert doc["aggregate"]["count"] == 1


def test_closeout_without_store_path_does_not_write_sidecar(tmp_path):
    class _NoPathStore:
        def get_run(self, _day):
            return {"state": "FINALIZED", "frozen_snapshot_id": 1}

    summary, _publication, _blocked, _blocked_type = _run_fake_closeout(
        _NoPathStore(), tmp_path, lambda: 1.0
    )
    assert summary.outcome == "ALREADY_FINALIZED"
    assert not closeout_timings_path(tmp_path).exists()


def test_closeout_wrapper_extracts_passes_materialization_and_materialized_flag(tmp_path, monkeypatch):
    state = tmp_path / "state.sqlite3"
    state.write_bytes(b"")
    summary = TickSummary(
        "COMPLETED",
        ("pass1:COMPLETED", "pass2:COMPLETED", "publication:materialized"),
        {"model_max_inflight": 5},
        {},
        1,
        None,
    )
    publication = SimpleNamespace(materialization=SimpleNamespace(timing={"total_ms": 321.5}))
    monkeypatch.setattr(
        closeout_module,
        "_run_closeout_impl",
        lambda *_args, **_kwargs: (summary, publication, None, None),
    )
    _run_fake_closeout(_FakeCloseoutStore(state, run_state="FINALIZING"), tmp_path, lambda: 1.0)
    latest = load_timings(closeout_timings_path(tmp_path))["latest"]
    assert latest["outcome"] == "COMPLETED"
    assert latest["passes"] == 2
    assert latest["materialized"] is True
    assert latest["materialization_total_ms"] == 321.5


def test_closeout_accumulate_uses_max_for_peak_gauges_and_sum_for_counters():
    counters: dict[str, int] = {}
    first = TickSummary(
        "COMPLETED",
        ("pass1:COMPLETED",),
        {
            "model_max_inflight": 256,  # local dispatched/unsettled peak (not a daily sum)
            "crawl_submit_pending_peak": 10,
            "crawl_submit_wait_rows": 2,
            "crawl_submit_wait_max_ms": 300,
            "crawl_submit_oldest_pending_age_seconds": 30,
            "crawl_running": 7,
            "model_batches": 3,
        },
        {},
        None,
        None,
    )
    second = TickSummary(
        "COMPLETED",
        ("pass2:COMPLETED",),
        {
            "model_max_inflight": 200,
            "crawl_submit_pending_peak": 12,
            "crawl_submit_wait_rows": 4,
            "crawl_submit_wait_max_ms": 250,
            "crawl_submit_oldest_pending_age_seconds": 20,
            "crawl_running": 4,
            "model_batches": 2,
        },
        {},
        None,
        None,
    )
    _accumulate(counters, first)
    _accumulate(counters, second)
    assert counters["model_max_inflight"] == 256  # max, never 456
    assert counters["crawl_submit_pending_peak"] == 12
    assert counters["crawl_submit_wait_max_ms"] == 300
    assert counters["crawl_submit_oldest_pending_age_seconds"] == 30
    assert counters["crawl_submit_wait_rows"] == 6  # event members still sum
    assert counters["model_batches"] == 5
    assert counters["crawl_running"] == 4  # last gauge


def _prior_closeout_run(
    elapsed: float,
    *,
    started_at: str = "2026-12-17T09:00:00+00:00",
    ended_at: str = "2026-12-17T09:00:10+00:00",
    passes: int = 1,
    materialized: bool = False,
) -> dict:
    return {
        "command": "closeout",
        "started_at": started_at,
        "ended_at": ended_at,
        "elapsed_seconds": elapsed,
        "outcome": "COMPLETED" if materialized else "CLOSEOUT_DEADLINE",
        "passes": passes,
        "materialized": materialized,
        "blocked_type": None,
        "wall_budget_seconds": 600.0,
        "materialization_total_ms": None,
        "recorded_at": ended_at,
    }


@pytest.mark.parametrize(
    "aggregate_block",
    [None, {"count": 0, "elapsed_seconds_total": 0.0, "elapsed_seconds_max": 0.0}],
)
def test_closeout_aggregate_rebuilds_from_retained_history_when_totals_missing_or_zero(
    tmp_path, aggregate_block
):
    """One prior retained run + the current run must be count=2 / total=20.0.

    This is the regression for the old rebuild path that set base_count=0 and
    ignored the retained history, yielding count=1 / total=10.0.
    """
    prior = _prior_closeout_run(10.0)
    document = {"schema_version": 1, "kind": "closeout_timings", "runs": [prior], "latest": prior}
    if aggregate_block is not None:
        document["aggregate"] = aggregate_block
    closeout_timings_path(tmp_path).write_text(json.dumps(document), encoding="utf-8")

    current = _prior_closeout_run(
        10.0,
        started_at="2026-12-17T09:10:00+00:00",
        ended_at="2026-12-17T09:10:10+00:00",
        passes=2,
        materialized=True,
    )
    record_closeout_timing(tmp_path, current, business_date=DATE)

    saved = load_timings(closeout_timings_path(tmp_path))
    aggregate = saved["aggregate"]
    assert aggregate["count"] == 2
    assert aggregate["elapsed_seconds_total"] == 20.0
    assert aggregate["elapsed_seconds_avg"] == 10.0
    assert aggregate["elapsed_seconds_max"] == 10.0
    assert aggregate["elapsed_seconds_min"] == 10.0
    assert aggregate["passes_total"] == 3
    assert aggregate["materialized_count"] == 1
    assert aggregate["first_started_at"] == prior["started_at"]
    assert aggregate["last_ended_at"] == current["ended_at"]
    assert aggregate["count_source"] == "retained_history"
    assert aggregate["retained_history_count"] == 1
    assert aggregate["trimmed_history_count"] == 0
    assert len(saved["runs"]) == 2


def test_closeout_aggregate_empty_history_starts_at_current_record(tmp_path):
    current = _prior_closeout_run(
        4.25,
        started_at="2026-12-17T09:00:00+00:00",
        ended_at="2026-12-17T09:00:04+00:00",
        passes=2,
        materialized=True,
    )
    path = record_closeout_timing(tmp_path, current, business_date=DATE)
    aggregate = load_timings(path)["aggregate"]
    assert aggregate["count"] == 1
    assert aggregate["elapsed_seconds_total"] == 4.25
    assert aggregate["elapsed_seconds_avg"] == 4.25
    assert aggregate["elapsed_seconds_max"] == 4.25
    assert aggregate["elapsed_seconds_min"] == 4.25
    assert aggregate["passes_total"] == 2
    assert aggregate["materialized_count"] == 1
    assert aggregate["count_source"] == "current_record"
    assert aggregate["retained_history_count"] == 0
    assert aggregate["trimmed_history_count"] == 0


def test_closeout_cumulative_totals_beyond_retained_history_remain_authoritative(tmp_path):
    """A count=100 aggregate is not replaced by the two retained runs."""
    retained = [
        _prior_closeout_run(5.0, passes=1, materialized=True),
        _prior_closeout_run(7.0, passes=1),
    ]
    stored = {
        "count": 100,
        "elapsed_seconds_total": 1000.0,
        "elapsed_seconds_avg": 10.0,
        "elapsed_seconds_max": 50.0,
        "elapsed_seconds_min": 1.0,
        "passes_total": 200,
        "materialized_count": 3,
        "first_started_at": "2026-12-01T00:00:00+00:00",
        "last_ended_at": "2026-12-17T08:00:00+00:00",
    }
    document = {
        "schema_version": 1,
        "kind": "closeout_timings",
        "aggregate": stored,
        "latest": retained[-1],
        "runs": retained,
    }
    closeout_timings_path(tmp_path).write_text(json.dumps(document), encoding="utf-8")
    current = _prior_closeout_run(
        3.0,
        started_at="2026-12-17T09:10:00+00:00",
        ended_at="2026-12-17T09:10:03+00:00",
        passes=1,
    )
    record_closeout_timing(tmp_path, current, business_date=DATE)

    aggregate = load_timings(closeout_timings_path(tmp_path))["aggregate"]
    assert aggregate["count"] == 101  # stored 100 + current 1, not len(runs)+1
    assert aggregate["elapsed_seconds_total"] == 1003.0
    assert aggregate["elapsed_seconds_avg"] == round(1003.0 / 101, 3)
    assert aggregate["elapsed_seconds_max"] == 50.0
    assert aggregate["elapsed_seconds_min"] == 1.0
    assert aggregate["passes_total"] == 201
    assert aggregate["materialized_count"] == 3
    assert aggregate["count_source"] == "stored_totals"
    assert aggregate["retained_history_count"] == 2
    assert aggregate["trimmed_history_count"] == 98  # 100 stored - 2 retained
    assert aggregate["first_started_at"] == "2026-12-01T00:00:00+00:00"
    assert aggregate["last_ended_at"] == current["ended_at"]

    daily = _closeout_section(tmp_path)["daily"]
    assert daily["available"] is True
    assert daily["count"] == 101
    assert daily["elapsed_seconds"] == 1003.0
    assert daily["min_seconds"] == 1.0
    assert daily["count_source"] == "stored_totals"
    assert daily["retained_history_count"] == 3  # 2 old + current in runs
    assert daily["trimmed_history_count"] == 98


def test_closeout_section_rebuilds_daily_from_history_when_aggregate_is_lost(tmp_path):
    """Read fallback must not lose retained commands when totals are absent."""
    retained = [
        _prior_closeout_run(5.0, passes=1, materialized=True),
        _prior_closeout_run(10.0, passes=2),
    ]
    closeout_timings_path(tmp_path).write_text(
        json.dumps({"schema_version": 1, "kind": "closeout_timings", "runs": retained, "latest": retained[-1]}),
        encoding="utf-8",
    )
    daily = _closeout_section(tmp_path)["daily"]
    assert daily["available"] is True
    assert daily["count"] == 2
    assert daily["elapsed_seconds"] == 15.0
    assert daily["avg_seconds"] == 7.5
    assert daily["max_seconds"] == 10.0
    assert daily["min_seconds"] == 5.0
    assert daily["passes"] == 3
    assert daily["materialized_count"] == 1
    assert daily["count_source"] == "retained_history"
    assert daily["retained_history_count"] == 2
    assert daily["trimmed_history_count"] == 0


# ---------------------------------------------------------------------------
# performance snapshot: timings unknown vs zero + cumulative
# ---------------------------------------------------------------------------


def _minimal_status(**final_overrides):
    final = {
        "computed_pending": 0,
        "pending": 0,
        "finalized": False,
        "output_exists": False,
        "blocker_summary": {},
    }
    final.update(final_overrides)
    return {
        "counts": {"discovered": 1, "processed": 0},
        "detail": {"completed": 0},
        "model": {"completed": 0},
        "final": final,
        "state": "ACTIVE",
        "metrics": {},
    }


def test_snapshot_timings_are_unknown_without_sidecars_then_aggregate(tmp_path):
    status = _minimal_status()
    snapshot = build_performance_snapshot(
        business_date=DATE,
        runtime_root=tmp_path,
        status=status,
        auth_data_dir=tmp_path / "no-auth",
    )
    assert snapshot["closeout"]["available"] is False
    assert snapshot["closeout"]["present"] is False
    assert snapshot["closeout"]["single"]["elapsed_seconds"] is None
    assert snapshot["closeout"]["daily"]["count"] is None
    assert snapshot["closeout"]["daily"]["elapsed_seconds"] is None
    assert snapshot["excel"]["available"] is False
    assert snapshot["excel"]["latest"]["excel_generate_ms"] is None
    assert snapshot["excel"]["latest"]["excel_save_publish_ms"] is None
    assert snapshot["excel"]["latest"]["manifest_generate_validate_ms"] is None
    assert snapshot["excel"]["day"]["count"] is None
    assert snapshot["waits"]["delayed_submit"]["available"] is False
    assert snapshot["waits"]["latest_tick"]["active_aggregation_wait"]["rows"] is None
    assert snapshot["waits"]["latest_tick"]["eligible_to_submit_wait"]["rows"] is None
    assert snapshot["waits"]["day_from_db"]["oldest_pending_wait_seconds"] == 0.0

    run_dir = runtime_paths(DATE, tmp_path).run_dir
    assert record_closeout_timing(
        run_dir,
        {
            "started_at": "2026-12-17T10:00:00+00:00",
            "ended_at": "2026-12-17T10:00:08+00:00",
            "elapsed_seconds": 8.0,
            "outcome": "COMPLETED",
            "passes": 2,
            "materialized": True,
            "wall_budget_seconds": 600.0,
            "materialization_total_ms": 170.0,
        },
        business_date=DATE,
    ) is not None
    # Second command with a real zero elapsed (already finalized no-op).
    record_closeout_timing(
        run_dir,
        {
            "started_at": "2026-12-17T10:05:00+00:00",
            "ended_at": "2026-12-17T10:05:00+00:00",
            "elapsed_seconds": 0.0,
            "outcome": "ALREADY_FINALIZED",
            "passes": 0,
            "materialized": False,
            "wall_budget_seconds": 600.0,
        },
        business_date=DATE,
    )
    published = build_materialization_record(
        timing={
            "input_prepare_ms": 1.0,
            "excel_generate_ms": 100.25,
            "excel_save_publish_ms": 40.5,
            "manifest_generate_validate_ms": 20.0,
            "writer_ms": 100.25,
        },
        started_at="2026-12-17T10:00:05+00:00",
        ended_at="2026-12-17T10:00:05+00:00",
        total_ms=170.0,
        outcome="published",
        reused=False,
        recovered_sidecar=False,
        row_count=10,
        output_name="final.xlsx",
    )
    reused = build_materialization_record(
        timing={"input_prepare_ms": 0.5, "manifest_generate_validate_ms": 5.5},
        started_at="2026-12-17T10:01:00+00:00",
        ended_at="2026-12-17T10:01:00+00:00",
        total_ms=8.0,
        outcome="reused",
        reused=True,
        recovered_sidecar=False,
        row_count=10,
        output_name="final.xlsx",
    )
    record_materialization_timing(run_dir, published)
    record_materialization_timing(run_dir, reused)

    snapshot = build_performance_snapshot(
        business_date=DATE,
        runtime_root=tmp_path,
        status=status,
        auth_data_dir=tmp_path / "no-auth",
    )
    closeout = snapshot["closeout"]
    assert closeout["available"] is True
    assert closeout["single"]["elapsed_seconds"] == 0.0  # latest is real zero
    assert closeout["single"]["outcome"] == "ALREADY_FINALIZED"
    assert closeout["daily"]["count"] == 2
    assert closeout["daily"]["elapsed_seconds"] == 8.0  # cumulative, not just latest
    assert closeout["daily"]["avg_seconds"] == 4.0
    assert closeout["daily"]["max_seconds"] == 8.0
    assert closeout["daily"]["materialized_count"] == 1

    excel = snapshot["excel"]
    assert excel["available"] is True
    assert excel["latest"]["outcome"] == "reused"
    assert excel["latest"]["excel_generate_ms"] is None  # not 0 on reuse
    assert excel["latest"]["excel_save_publish_ms"] is None
    assert excel["latest"]["manifest_generate_validate_ms"] == 5.5
    stages = excel["day"]["stages"]
    assert excel["day"]["count"] == 2
    assert excel["day"]["published_count"] == 1
    assert excel["day"]["reused_count"] == 1
    assert stages["excel_generate_ms"]["count"] == 1
    assert stages["excel_generate_ms"]["sum_ms"] == 100.25
    assert stages["excel_save_publish_ms"]["sum_ms"] == 40.5
    assert stages["manifest_generate_validate_ms"]["count"] == 2
    assert stages["manifest_generate_validate_ms"]["sum_ms"] == 25.5


# ---------------------------------------------------------------------------
# waits: tick counters, delay reasons, DB pending anchors
# ---------------------------------------------------------------------------


def test_wait_metrics_real_zero_vs_unknown_and_budget_delay_reason():
    # P1 initializes every counter to 0: a present zero is a measured zero.
    zero_metrics = {
        "crawl_submit_active_aggregation_wait_rows": 0,
        "crawl_submit_active_aggregation_wait_sum_ms": 0,
        "crawl_submit_active_aggregation_wait_max_ms": 0,
        "crawl_submit_wait_rows": 0,
        "crawl_submit_wait_sum_ms": 0,
        "crawl_submit_wait_max_ms": 0,
        "crawl_submit_oldest_pending_age_seconds": 0,
        "crawl_submit_deferred_members": 0,
        "crawl_submit_deferred_passes": 0,
        "crawl_submit_deferred_budget_members": 0,
        "crawl_submit_deferred_budget_passes": 0,
        "crawl_submit_deferred_budget_intents": 0,
        "crawl_submit_flush_events": 1,
        "crawl_submit_flushed_members": 3,
        "crawl_submit_flush_reason_same_tick": 1,
    }
    view = _wait_section(zero_metrics, {})
    tick = view["latest_tick"]
    assert tick["available"] is True
    assert tick["active_aggregation_wait"]["rows"] == 0
    assert tick["active_aggregation_wait"]["max_ms"] == 0.0
    assert tick["active_aggregation_wait"]["available"] is True
    assert tick["eligible_to_submit_wait"]["rows"] == 0
    assert tick["oldest_pending_age_seconds"] == 0.0
    assert view["delayed_submit"]["available"] is True
    assert view["delayed_submit"]["code"] == "none"
    assert "未因聚合策略或预算不足延迟提交" in view["delayed_submit"]["text"]
    assert tick["flush_reason_detail"] == [
        {"code": "same_tick", "count": 1, "label": "同 tick 立即提交（新策略）"}
    ]

    delayed_metrics = {
        **zero_metrics,
        "crawl_submit_wait_rows": 2,
        "crawl_submit_wait_sum_ms": 900,
        "crawl_submit_wait_max_ms": 500,
        "crawl_submit_deferred_budget_members": 3,
        "crawl_submit_deferred_budget_passes": 1,
        "crawl_submit_deferred_budget_intents": 2,
        "crawl_submit_defer_reason_budget_insufficient": 1,
        "crawl_submit_oldest_pending_age_seconds": 120,
    }
    view = _wait_section(delayed_metrics, {})
    wait = view["latest_tick"]["eligible_to_submit_wait"]
    assert wait["rows"] == 2 and wait["sum_ms"] == 900.0 and wait["avg_ms"] == 450.0
    assert wait["max_ms"] == 500.0
    assert view["delayed_submit"]["code"] == "budget_insufficient"
    assert "预算不足" in view["delayed_submit"]["text"]
    assert view["latest_tick"]["oldest_pending_age_seconds"] == 120.0

    # Old records: fields absent -> unknown, never fabricated zero.
    legacy = _wait_section({}, {})
    assert legacy["available"] is False
    assert legacy["latest_tick"]["active_aggregation_wait"]["rows"] is None
    assert legacy["latest_tick"]["active_aggregation_wait"]["max_ms"] is None
    assert legacy["latest_tick"]["eligible_to_submit_wait"]["rows"] is None
    assert legacy["latest_tick"]["oldest_pending_age_seconds"] is None
    assert legacy["delayed_submit"]["available"] is False
    assert "暂无数据" in legacy["delayed_submit"]["text"]


def test_db_pending_and_submitted_wait_need_anchors(tmp_path):
    paths = runtime_paths(DATE, tmp_path)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "p2-wait-test", 3600)
    ingested = store.ingest_snapshot(
        token,
        [
            {
                "vCommodityId": "doc-1",
                "skuId": "sku-submit",
                "extLink": "https://example.invalid/submit",
                "price": "1.00",
            }
        ],
        "2026-12-17T09:00:00+00:00",
        source_fingerprints=["src-1"],
        customer_fingerprints=["cust-1"],
        headers=["vCommodityId"],
    )
    item_id = int(ingested["members"][0]["audit_item_id"])
    for stage in ("DETAIL", "MODEL"):
        work = store.ensure_stage_work(token, item_id, stage, f"{stage}-fp")
        store.claim_stage_work(token, int(work["id"]), max_attempts=3, max_elapsed_seconds=300)
        store.complete_stage_work(token, int(work["id"]), {"match_result": "SAME"})
    now = datetime.now(UTC)
    # Submitted row: pending_since 20s ago, remote job created ~now.
    submitted = store.ensure_crawl_work(
        token,
        "mall-a",
        "sku-submit",
        "https://example.invalid/submit",
        "batch-v1",
        "fp-submit",
        source_id="doc-1",
        pending_since=(now - timedelta(seconds=20)).isoformat(timespec="seconds"),
    )
    job = store.prepare_remote_intent(
        token, "logical-submit", "task-submit", "payload-hash", mall_key="mall-a", payload_json={}
    )
    store.link_crawl_work_batch_to_remote_job(token, [int(submitted["id"])], int(job["id"]))
    store.advance_crawl_work_for_job(token, int(job["id"]), "PRIORITY_PENDING")
    # Pending row with an anchor 120s old.
    store.ensure_crawl_work(
        token,
        "mall-b",
        "sku-old-pending",
        "https://example.invalid/old",
        "batch-v1",
        "fp-old",
        source_id="doc-old",
        pending_since=(now - timedelta(seconds=120)).isoformat(timespec="seconds"),
    )
    # Pending row without an anchor (pre-migration history).
    unanchored = store.ensure_crawl_work(
        token,
        "mall-c",
        "sku-no-anchor",
        "https://example.invalid/unanchored",
        "batch-v1",
        "fp-none",
        source_id="doc-none",
        pending_since=(now - timedelta(seconds=5)).isoformat(timespec="seconds"),
    )
    direct = sqlite3.connect(paths.state_path)
    try:
        direct.execute("UPDATE crawl_work SET pending_since=NULL WHERE id=?", (int(unanchored["id"]),))
        direct.commit()
    finally:
        direct.close()
    try:
        snapshot = build_performance_snapshot(
            business_date=DATE,
            runtime_root=tmp_path,
            status=_minimal_status(),
            auth_data_dir=tmp_path / "no-auth",
        )
    finally:
        store.release_lease(token)
    zhaoshang = snapshot["zhaoshang"]
    wait = zhaoshang["eligible_to_submit_wait_seconds"]
    assert wait["available"] is True
    assert wait["count"] == 1
    assert isinstance(wait["avg"], float) and 15.0 <= wait["avg"] <= 40.0
    assert wait["unknown_anchor_rows"] == 0
    pending = zhaoshang["pending_wait"]
    assert pending["pending_rows"] == 2
    assert pending["rows_with_anchor"] == 1
    assert pending["rows_missing_anchor"] == 1
    assert isinstance(pending["oldest_pending_wait_seconds"], float)
    assert pending["oldest_pending_wait_seconds"] >= 118.0
    day = snapshot["waits"]["day_from_db"]
    assert day["pending_rows"] == 2
    assert day["oldest_pending_wait_seconds"] == pending["oldest_pending_wait_seconds"]
    # No P1 counters exist in this old-shaped status -> unknown, not zero.
    assert snapshot["waits"]["latest_tick"]["active_aggregation_wait"]["rows"] is None
    assert snapshot["waits"]["delayed_submit"]["available"] is False


# ---------------------------------------------------------------------------
# auth provenance classification
# ---------------------------------------------------------------------------


def test_auth_recovery_classification_unknown_history_and_no_secret_leak(tmp_path):
    ledger = tmp_path / "cnnc_auth_ledger.jsonl"
    state = tmp_path / "cnnc_auth_state.json"
    records = [
        {"ts": "2026-12-17T01:00:00+00:00", "event": "CNNC_AUTH_REFRESHED", "exchange": "browser"},
        {"ts": "2026-12-17T02:00:00+00:00", "event": "CNNC_AUTH_REFRESHED", "exchange": "http"},
        {"ts": "2026-12-17T03:00:00+00:00", "event": "CNNC_AUTH_REFRESHED", "exchange": "manual-portal"},
        {"ts": "2026-12-17T04:00:00+00:00", "event": "CNNC_AUTH_REFRESHED", "exchange": "browser-import"},
        {"ts": "2026-12-17T05:00:00+00:00", "event": "CNNC_AUTH_REFRESHED"},  # historical, no provenance
        {"ts": "2026-12-17T06:00:00+00:00", "event": "CNNC_AUTH_REFRESHED", "exchange": "future-channel"},
        {"ts": "2026-12-17T07:00:00+00:00", "event": "SSO_LOGIN_REQUIRED"},
        {"ts": "2026-12-17T08:00:00+00:00", "event": "OC_NOT_CAPTURED"},
        {"ts": "2026-12-16T08:00:00+00:00", "event": "CNNC_AUTH_REFRESHED", "exchange": "browser"},
    ]
    ledger.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
    state.write_text(
        json.dumps(
            {
                "access_token": "SECRET-ACCESS-TOKEN",
                "source": "manual-portal",
                "last_status": "OK",
                "obtained_at": "2026-12-17T03:00:00+00:00",
                "refresh_token": "SECRET-REFRESH",
            }
        ),
        encoding="utf-8",
    )
    section = _auth_section(business_date="2026-12-17", ledger_path=ledger, state_path=state)
    assert section["recovery_counts"]["auto"] == 2
    assert section["recovery_counts"]["manual"] == 2
    assert section["recovery_counts"]["unknown"] == 2  # missing + unrecognized exchange
    assert section["recovery_counts"]["total"] == 6
    assert section["auto_refresh_success"] == 2  # legacy name now auto-only
    assert section["refresh_success_total"] == 6
    assert section["recovery_by_exchange"] == {
        "browser": 1,
        "http": 1,
        "manual-portal": 1,
        "browser-import": 1,
        "future-channel": 1,
    }
    assert section["manual_login_required_events"] == 1
    assert section["auth_exception_events"] == 2  # SSO + OC, not refresh successes
    assert section["current"]["source"] == "manual-portal"
    dumped = json.dumps(section, ensure_ascii=False)
    assert "SECRET-ACCESS-TOKEN" not in dumped and "SECRET-REFRESH" not in dumped
    assert "access_token" not in section["current"]

    missing = _auth_section(
        business_date="2026-12-17",
        ledger_path=tmp_path / "absent.jsonl",
        state_path=tmp_path / "absent-state.json",
    )
    assert missing["available"] is False
    assert missing["recovery_counts"]["auto"] is None
    assert missing["recovery_counts"]["manual"] is None
    assert missing["recovery_counts"]["unknown"] is None
    assert missing["auto_refresh_success"] is None


# ---------------------------------------------------------------------------
# concurrency labels: configured cap vs local dispatched vs client overlap
# ---------------------------------------------------------------------------


def _model_audit_record(ts: str, duration_ms: float, batch: str = "b") -> dict:
    return {
        "kind": "model_call",
        "ts": ts,
        "outcome": "ok",
        "http_status": 200,
        "duration_ms": duration_ms,
        "batch_key": batch,
        "slot_wait_ms": 0.0,
    }


def test_model_concurrency_labels_distinguish_three_scopes(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    records = [
        _model_audit_record("2026-12-17T10:00:02+00:00", 2000.0, "b1"),
        _model_audit_record("2026-12-17T10:00:02+00:00", 2000.0, "b2"),
        _model_audit_record("2026-12-17T10:00:03+00:00", 2000.0, "b3"),
        _model_audit_record("2026-12-17T10:00:04+00:00", 1000.0, "b4"),
        _model_audit_record("2026-12-17T10:00:10+00:00", 1000.0, "b5"),
    ]
    (run_dir / "model_call_audit.jsonl").write_text(
        "\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8"
    )
    status_metrics = {
        # One tick's local dispatched/unsettled maximum (includes gate wait).
        "model_max_inflight": 7,
        "model_effective_config": {
            "effective_concurrency": 256,
            "hard_ceiling": 256,
            "batch_size": 1,
            "provider_quota": None,
        },
    }
    section = _model_section(
        business_date=DATE, run_dir=run_dir, status_metrics=status_metrics
    )
    conc = section["concurrency"]
    assert conc["configured_cap"] == 256
    assert conc["local_dispatched_unsettled_peak_latest_tick"] == 7
    assert conc["client_observed_http_overlap_peak_business_day"] == 3
    assert conc["client_observed_avg_inflight_active_window"] == section["avg_concurrency"]
    assert conc["client_observed_avg_inflight_whole_window"] == section["avg_concurrency_window"]
    assert conc["active_window_qps"] == section["qps"]
    assert conc["whole_window_qps"] == section["qps_window"]
    # active window (5s union) vs whole window (10s span) stay separate
    assert section["avg_concurrency"] == round(8.0 / 5.0, 4)
    assert section["avg_concurrency_window"] == round(8.0 / 10.0, 4)
    assert section["qps"] == round(5.0 / 5.0, 4)
    assert section["qps_window"] == round(5.0 / 10.0, 4)
    # Provider-side concurrency is unobservable and never fabricated.
    assert conc["provider_side_concurrency"] is None
    assert conc["provider_side_status"] == "unobservable_from_client"
    assert "provider_side_concurrency" in conc and conc["provider_side_concurrency"] is None
    assert section["latest_tick"]["model_max_inflight"] == 7
    assert section["peak_inflight"] == 3  # same as client-observed overlap, not local peak
    assert "服务商" in conc["note"]

    unknown = _model_section(business_date=DATE, run_dir=tmp_path / "none", status_metrics={})
    assert unknown["concurrency"]["configured_cap"] is None
    assert unknown["concurrency"]["local_dispatched_unsettled_peak_latest_tick"] is None
    assert unknown["concurrency"]["provider_side_concurrency"] is None
    assert unknown["peak_inflight"] is None  # no audit -> unknown, not 0


# ---------------------------------------------------------------------------
# manual blockers grouped by type/reason + direct no-Excel cause
# ---------------------------------------------------------------------------


def _valid_price_result() -> str:
    return json.dumps({"page_price_status": "OK", "page_price_value": "12.50"})


def _p0_status() -> dict:
    return {
        "final": {
            "scope": {"basis": "frozen_snapshot", "snapshot_id": 22, "deduplicated": True},
            "blocker_attribution": {
                "schema_version": 1,
                "evidence_complete": True,
                "scope_basis": "frozen_snapshot",
                "jobs": [
                    {
                        "job_id": 4, "state": "MANUAL_REQUIRED", "job_present": True,
                        "in_scope": True, "closed_by_success": False,
                        "outcome": "remote_manual", "role": "overlap_row",
                        "affected_rows": 1, "blocked_rows": 1,
                        "blocking_buckets": ["crawl_manual"],
                        "replacement_new_job_id": None,
                    },
                    {
                        "job_id": 16, "state": "MANUAL_REQUIRED", "job_present": True,
                        "in_scope": True, "closed_by_success": True,
                        "outcome": "remote_manual", "role": "closed_by_success",
                        "affected_rows": 1, "blocked_rows": 0,
                        "blocking_buckets": [], "replacement_new_job_id": None,
                    },
                    {
                        "job_id": 88, "state": "MANUAL_REQUIRED", "job_present": True,
                        "in_scope": True, "closed_by_success": True,
                        "outcome": "remote_manual", "role": "closed_by_success",
                        "affected_rows": 1, "blocked_rows": 0,
                        "blocking_buckets": [], "replacement_new_job_id": None,
                    },
                    *[
                        {
                            "job_id": job_id, "state": "MANUAL_REQUIRED", "job_present": True,
                            "in_scope": False, "closed_by_success": False,
                            "outcome": "remote_manual", "role": "proven_out_of_scope",
                            "affected_rows": 0, "blocked_rows": 0,
                            "blocking_buckets": [], "replacement_new_job_id": None,
                        }
                        for job_id in (77, 80, 83, 112)
                    ],
                ],
                "orphan_job_ids": [],
                "terminal_crawl_contributions": [
                    {"crawl_id": 1, "business_rows": 1},
                    {"crawl_id": 2, "business_rows": 1},
                ],
                "manual": {
                    "blocker_units": 2,
                    "remote_job_count": 1,
                    "remote_job_ids": [4],
                    "affected_rows": 1,
                    "blocked_rows": 1,
                    "pending_rows_blocked": 0,
                },
            },
            "pending": 2,
            "computed_pending": 2,
            "run_level_pending": 7,
            "blocker_summary": {"crawl_manual": 2, "remote_manual": 0},
            "run_level_blocker_summary": {"crawl_manual": 2, "remote_manual": 5},
            "readiness": {"crawl_terminal": 2, "remote_manual": 1, "ready": False},
            "overlap": {"remote_blocking_jobs_overlapping_row_blockers": 1},
            "finalized": False,
            "output_exists": False,
            "missing_page_price_rows": 2,
            "failed_customer_link_rows": 3,
            "force_closeout_limit": 30,
            "direct_reasons": [
                {
                    "code": "CRAWL_TERMINAL",
                    "count": 2,
                    "message": "2 条必爬行采集终态失败/需人工（guangbo 1 条、zkh 1 条）；其中 1 个招商局任务与上述采集行是同一阻塞身份（不重复计数）",
                    "blocking": True,
                    "category": "readiness_blocker",
                    "scope": "frozen_snapshot",
                },
                {
                    "code": "MISSING_PAGE_PRICE_ROWS",
                    "count": 2,
                    "message": "最终表仍缺价 2 条（冻结快照内 2 条；强制收口缺价上限 30 条）",
                    "blocking": True,
                    "category": "missing_price",
                    "scope": "frozen_snapshot",
                },
                {
                    "code": "APPENDED_FAILED_CUSTOMER_LINK_ROWS",
                    "count": 3,
                    "message": "快照外追加 3 条历史失败客户链接（不属于冻结快照，不计入 final.pending，但计入最终缺价投影）",
                    "blocking": True,
                    "category": "out_of_scope",
                    "scope": "snapshot_external",
                },
            ],
        }
    }


def _blocker_fixture():
    crawls = [
        {
            "id": 1,
            "state": "TERMINAL_FAILED",
            "mall_key": "zkh",
            "remote_job_id": 108,
            "error_text": "crawler task failed before an exact SQL result was found",
            "result_json": None,
        },
        {
            "id": 2,
            "state": "MANUAL_REQUIRED",
            "mall_key": "guangbo",
            "remote_job_id": 4,
            "error_text": "local fallback: UNKNOWN: 页面缺少商品编号节点，无法确认商品状态",
            "result_json": None,
        },
        {
            "id": 3,
            "state": "SUCCESS",
            "mall_key": "comix",
            "remote_job_id": 88,
            "error_text": None,
            "result_json": _valid_price_result(),
        },
        {
            "id": 4,
            "state": "SUCCESS",
            "mall_key": "nbdeli",
            "remote_job_id": 16,
            "error_text": None,
            "result_json": _valid_price_result(),
        },
    ]
    for index, job_id in enumerate((77, 80, 83, 112), start=5):
        crawls.append(
            {
                "id": index,
                "state": "PRIORITY_PENDING",
                "mall_key": "mall-%d" % job_id,
                "remote_job_id": job_id,
                "error_text": None,
                "result_json": None,
            }
        )
    jobs = [
        {"id": 4, "state": "MANUAL_REQUIRED", "mall_key": "guangbo", "error_text": None},
        {"id": 16, "state": "MANUAL_REQUIRED", "mall_key": "nbdeli", "error_text": None},
        {"id": 77, "state": "MANUAL_REQUIRED", "mall_key": "mall-77", "error_text": None},
        {"id": 80, "state": "MANUAL_REQUIRED", "mall_key": "mall-80", "error_text": None},
        {"id": 83, "state": "MANUAL_REQUIRED", "mall_key": "mall-83", "error_text": None},
        {"id": 88, "state": "MANUAL_REQUIRED", "mall_key": "comix", "error_text": "row is not highest priority"},
        {"id": 108, "state": "COMPLETED", "mall_key": "zkh", "error_text": None},
        {"id": 112, "state": "MANUAL_REQUIRED", "mall_key": "mall-112", "error_text": None},
    ]
    return jobs, crawls


def test_manual_blockers_are_grouped_by_reason_and_aligned_with_scoped_status():
    jobs, crawls = _blocker_fixture()
    section = _manual_blockers_section(
        _p0_status(), jobs=jobs, crawls=crawls, db_available=True
    )
    # Scoped/deduplicated authority: crawl_manual=2 (the overlap remote job 4
    # is attributed only once and excluded from remote-only manual total).
    assert section["scoped_manual_total"] == 2
    assert section["scoped_crawl_manual"] == 2
    assert section["scoped_remote_manual"] == 0
    assert section["run_level_manual_total"] == 7
    assert section["excluded"]["stale_closed"] == 2  # job 88 + job 16
    assert section["excluded"]["out_of_scope"] == 4  # jobs 77/80/83/112
    assert section["excluded"]["overlap_deduplicated"] == 1  # job 4 on crawl 2
    assert section["excluded"]["run_level_unattributed"] == 0

    by_reason = {(g["type"], g["reason_code"], g["scope"]): g for g in section["groups"]}
    zkh = by_reason[("crawl", "REMOTE_TASK_NO_SQL_RESULT", "frozen_snapshot")]
    assert zkh["count"] == 1 and zkh["malls"] == {"zkh": 1}
    assert zkh["counted_in_scoped_total"] is True
    guangbo = by_reason[("crawl", "LOCAL_FALLBACK_UNKNOWN", "frozen_snapshot")]
    assert guangbo["count"] == 1 and guangbo["malls"] == {"guangbo": 1}
    overlap = by_reason[("remote", "REMOTE_MANUAL_NO_ERROR", "deduplicated_overlap")]
    assert overlap["count"] == 1 and overlap["deduplicated_into"] == "crawl"
    co_mix = by_reason[("remote", "REMOTE_PRIORITY_NOT_HIGHEST", "excluded_stale_closed")]
    assert co_mix["count"] == 1 and co_mix["malls"] == {"comix": 1}
    stale = by_reason[("remote", "REMOTE_MANUAL_NO_ERROR", "excluded_stale_closed")]
    assert stale["count"] == 1
    out_scope = by_reason[("remote", "REMOTE_MANUAL_NO_ERROR", "excluded_out_of_scope")]
    assert out_scope["count"] == 4
    assert "冻结快照内人工阻塞 2 条" in section["summary"]
    assert "已按全成功采集关闭 2 个" in section["summary"]
    assert "范围外/预爬残留 4 个" in section["summary"]


def test_direct_reason_no_excel_prefers_authoritative_messages_and_old_fallback():
    status = _p0_status()
    output = _excel_output_section(status)
    assert output["available"] is True
    assert output["has_excel"] is False and output["finalized"] is False
    assert output["code"] == "CRAWL_TERMINAL"
    assert output["blocks_excel"] is True
    assert [r["code"] for r in output["blocking_reasons"]] == [
        "CRAWL_TERMINAL",
        "MISSING_PAGE_PRICE_ROWS",
    ]
    assert [r["code"] for r in output["context_reasons"]] == [
        "APPENDED_FAILED_CUSTOMER_LINK_ROWS"
    ]
    assert output["source"] == "status.final.direct_reasons"
    assert output["summary_text"].startswith("2 条必爬行采集终态失败/需人工")
    assert "仍缺价 2 条" in output["summary_text"]
    assert "快照外追加" not in output["summary_text"]  # out-of-scope is context, not primary

    bottleneck = _bottleneck_text(status, {}, {}, {}, {"missing_page_price_rows": 2})
    assert bottleneck["code"] == "manual_review"
    assert bottleneck["text"].startswith("当前不能生成最终 Excel：")
    assert "2 条必爬行采集终态失败/需人工" in bottleneck["text"]
    assert "快照外追加" not in bottleneck["text"]
    assert "不是模型/并发变慢" in bottleneck["text"]

    # Legacy status without direct_reasons: derived run-level text, clearly labelled.
    legacy = {
        "final": {
            "finalized": False,
            "output_exists": False,
            "missing_page_price_rows": 26,
            "blocker_summary": {"crawl_manual": 13, "remote_manual": 9},
        }
    }
    old = _excel_output_section(legacy)
    assert old["source"] == "derived_from_blocker_summary"
    assert old["blocks_excel"] is True
    assert "13" in old["summary_text"] and "9" in old["summary_text"]
    assert "旧状态" in old["summary_text"]
    old_bottleneck = _bottleneck_text(legacy, {}, {}, {}, {"missing_page_price_rows": 26})
    assert "22" in old_bottleneck["text"] and "人工" in old_bottleneck["text"]
    assert "缺价 26" in old_bottleneck["text"]


def test_manual_blockers_db_unavailable_falls_back_to_scoped_direct_reasons():
    section = _manual_blockers_section(_p0_status(), jobs=[], crawls=[], db_available=False)
    assert section["available"] is True
    codes = {(g["type"], g["reason_code"], g["scope"]) for g in section["groups"]}
    assert ("crawl", "CRAWL_TERMINAL", "frozen_snapshot") in codes
    assert all(g["source"] == "status.final.direct_reasons" for g in section["groups"])
    assert section["scoped_manual_total"] == 2
    # No DB evidence: never invent per-row sub-reasons or out-of-scope rows.
    assert not any(g["scope"] == "excluded_stale_closed" for g in section["groups"])


def test_latest_tick_dynamic_reasons_are_replaced_as_a_round_not_accumulated(tmp_path):
    """B5: five rounds must each expose only their own latest-tick counters."""
    from app.services.incremental_audit_status import collect_runtime_status
    from app.workflows.incremental_price_audit import _empty_counters

    paths = runtime_paths("2026-12-21", tmp_path)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run("2026-12-21")
    token = store.acquire_lease("2026-12-21", "dynamic-reason-test", 3600)
    try:
        # Other modules' durable values must survive every latest-tick write.
        store.update_daily_metrics(
            token,
            {
                "matching_contract": {"version": "fixture"},
                "final_missing_page_price_rows": 2,
            },
        )
        rounds = []

        # 1) old-policy flush reasons plus conditional counters.
        first = _empty_counters()
        first.update(
            {
                "crawl_submit_flush_events": 2,
                "crawl_submit_flushed_members": 8,
                "crawl_submit_flush_reason_low_flow": 1,
                "crawl_submit_flush_reason_near_cutoff": 1,
                "model_rate_limited": 3,
                "harvest_read_jobs": 5,
                "recovery_probes": 2,
                "recovery_restarts": 1,
                "local_fallback": {"pending": 0, "running": 0, "success": 1, "failed": 0},
                "submit_pass_snapshot_id": 77,
            }
        )
        rounds.append(first)

        # 2) normal same-tick submission: prior dynamic reasons must vanish.
        second = _empty_counters()
        second.update(
            {
                "crawl_submit_flush_events": 1,
                "crawl_submit_flushed_members": 12,
                "crawl_submit_flush_reason_same_tick": 1,
            }
        )
        rounds.append(second)

        # 3) idle tick: no flush reason is allowed to be inherited.
        rounds.append(_empty_counters())

        # 4) budget insufficient: only the budget reason/stage belongs to this round.
        fourth = _empty_counters()
        fourth.update(
            {
                "crawl_submit_defer_reason_budget_insufficient": 1,
                "crawl_submit_deferred_budget_members": 3,
                "crawl_submit_deferred_budget_passes": 1,
                "crawl_submit_deferred_budget_intents": 2,
                "crawl_submit_budget_stop_before_planning": 1,
            }
        )
        rounds.append(fourth)

        # 5) recovery: normal same-tick submission, with budget counters true zero.
        fifth = _empty_counters()
        fifth.update(
            {
                "crawl_submit_flush_events": 1,
                "crawl_submit_flushed_members": 2,
                "crawl_submit_flush_reason_same_tick": 1,
            }
        )
        rounds.append(fifth)

        expectations = [
            ({"low_flow": 1, "near_cutoff": 1}, "none", True),
            ({"same_tick": 1}, "none", False),
            ({}, "none", False),
            ({}, "budget_insufficient", False),
            ({"same_tick": 1}, "none", False),
        ]
        for index, (counters, expected) in enumerate(zip(rounds, expectations), start=1):
            store.update_daily_metrics(token, counters)
            persisted = json.loads(store.get_run("2026-12-21")["metrics_json"])
            expected_reasons, expected_delayed_code, first_round = expected
            actual_reason_keys = {
                key[len("crawl_submit_flush_reason_") :]
                for key in persisted
                if key.startswith("crawl_submit_flush_reason_")
            }
            assert actual_reason_keys == set(expected_reasons), (index, actual_reason_keys)
            assert "model_rate_limited" in persisted if first_round else "model_rate_limited" not in persisted
            assert "harvest_read_jobs" in persisted if first_round else "harvest_read_jobs" not in persisted
            assert "recovery_probes" in persisted if first_round else "recovery_probes" not in persisted
            assert "recovery_restarts" in persisted if first_round else "recovery_restarts" not in persisted
            assert "local_fallback" in persisted if first_round else "local_fallback" not in persisted
            assert persisted["matching_contract"] == {"version": "fixture"}
            assert persisted["final_missing_page_price_rows"] == 2
            assert persisted["submit_pass_snapshot_id"] == 77

            status = collect_runtime_status(business_date="2026-12-21", runtime_root=tmp_path)
            assert status["metrics"]["crawl_submit_flush_events"] == counters["crawl_submit_flush_events"]
            performance = build_performance_snapshot(
                business_date="2026-12-21",
                runtime_root=tmp_path,
                status=status,
                auth_data_dir=tmp_path / "no-auth",
            )
            tick = performance["waits"]["latest_tick"]
            assert performance["waits"]["delayed_submit"]["code"] == expected_delayed_code
            if expected_reasons:
                assert {item["code"]: item["count"] for item in tick["flush_reason_detail"]} == expected_reasons
            else:
                assert tick["flush_reason_detail"] is None
            if index in {2, 5}:
                assert persisted["crawl_submit_budget_stop_before_planning"] == 0
        current_nested = {"pending": 0, "running": 0, "success": 2, "failed": 0}
        store.update_daily_metrics(
            token, {**_empty_counters(), "local_fallback": current_nested}
        )
        persisted = json.loads(store.get_run("2026-12-21")["metrics_json"])
        assert persisted["local_fallback"] == current_nested
    finally:
        store.release_lease(token)
