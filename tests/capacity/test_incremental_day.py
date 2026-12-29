"""Hard invariants for the all-day incremental 10,000-row capacity simulation.

The measurement itself is a tool run (``tools/capacity_lab/incremental_day.py``,
see ``docs/audits/ISSUE55_INCREMENTAL_10K_20261210.md``).  These tests keep the
suite fast by running a small (400-row) production-shape day on a compressed
virtual-time calendar, with the same real tick engine / durable store / closeout
orchestrator.  They assert the invariants that must never regress:

* rows arrive cumulatively across the day (never all at once, never after the
  authoritative freeze);
* the frozen authoritative artifact is exactly the arrived identity multiset
  (order included), with the shape's legal duplicate rows preserved;
* no duplicate crawler task submission and no lost/mismatched crawl identity;
* a mid-day process restart recovers the durable claim, loses nothing and
  converges to the same frozen artifact as the no-restart baseline;
* the per-stage backlog is fully accounted for at the closeout boundary and at
  the end of the day.

``finalize_mode="evidence_only"`` is a test-only speed switch: it still builds
the real frozen artifact and runs the real COMPLETE evaluator, but skips the
Office workbook write.  The 10K measurement run uses the real materializer and
durable ``FINALIZED`` transition.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.capacity_lab.doubles import SAAS_HEADERS, LatencyProfile  # noqa: E402
from tools.capacity_lab.incremental_day import (  # noqa: E402
    RESULT_APPENDED_HEADERS,
    ArrivalSchedule,
    ArrivalTracker,
    DayPlan,
    IncrementalDaySimulation,
    run_measurement,
    source_headers,
)

TEST_ROWS = 400
RESTART_FRACTION = 0.5


def _profile() -> LatencyProfile:
    """Short virtual latencies so the fast tests exercise the same flow quickly.

    The 10K measurement uses the documented conservative production profile;
    only the *scale of virtual seconds* differs here, never the engine logic.
    """
    return LatencyProfile(
        label="offline-test-fast",
        snapshot_seconds=0.5,
        detail_seconds=1.0,
        submit_seconds=1.0,
        harvest_per_job_seconds=0.5,
        model_seconds=4.965,
        model_concurrency=256,
        remote_round_trip_seconds=60.0,
    )


def _arrival() -> ArrivalSchedule:
    return ArrivalSchedule(
        initial_rows=40,
        slot_seconds=45.0,
        slot_rows=20,
        max_rows=TEST_ROWS,
    )


def _plan() -> DayPlan:
    arrival = _arrival()
    return DayPlan.compressed(
        arrival_done_offset=arrival.arrival_complete_offset() + 240.0,
        tick_interval_seconds=240.0,
        closeout_after_seconds=240.0,
        closeout_triggers=4,
        closeout_interval_seconds=240.0,
    )


@pytest.fixture(scope="module")
def measurement() -> dict:
    return run_measurement(
        rows=TEST_ROWS,
        mode="both",
        restart_fraction=RESTART_FRACTION,
        day_plan=_plan(),
        arrival=_arrival(),
        profile=_profile(),
        finalize_mode="evidence_only",
    )


# ----------------------------------------------------------------------
# arrival model
# ----------------------------------------------------------------------
def test_arrival_schedule_is_cumulative_not_all_at_once():
    arrival = _arrival()
    events = arrival.batches()
    assert len(events) > 10, "arrival must be many batches, not one injection"
    assert events[0][0] == 0.0
    assert events[0][1] == arrival.initial_rows < arrival.max_rows
    cumulative = [rows for _offset, rows in events]
    assert cumulative == sorted(cumulative), "arrival is monotone"
    assert len(set(cumulative)) == len(cumulative) > 1
    assert cumulative[-1] == arrival.max_rows
    offsets = [offset for offset, _rows in events]
    assert offsets == sorted(offsets)
    assert all(
        later - earlier == pytest.approx(arrival.slot_seconds)
        for earlier, later in zip(offsets, offsets[1:], strict=False)
    )
    tracker = ArrivalTracker(arrival)
    assert tracker.arrived_at(-1.0) == 0
    assert tracker.arrived_at(0.0) == arrival.initial_rows
    assert 0 < tracker.arrived_at(arrival.arrival_complete_offset() / 2.0) < arrival.max_rows
    assert tracker.arrived_at(arrival.arrival_complete_offset()) == arrival.max_rows
    assert tracker.arrived_at(arrival.arrival_complete_offset() + 10_000) == arrival.max_rows


def test_production_scale_schedule_matches_the_documented_rate():
    """The default 10K schedule is the documented 2026-12-04 scale-up."""
    arrival = ArrivalSchedule(max_rows=10_000)
    assert arrival.initial_rows == 500  # first production observation: 508
    assert arrival.slot_seconds == 180.0
    assert arrival.slot_rows == 80  # 1,600 rows/hour
    events = arrival.batches()
    assert events[0] == (0.0, 500)
    # ~1,600 rows/hour: the full 10,000 arrives inside the documented working day
    assert arrival.arrival_complete_offset() < 7.0 * 3600.0
    # Deterministic burstiness: slot deltas vary but average back to the rate.
    deltas = [
        later_rows - earlier_rows
        for (_, earlier_rows), (_, later_rows) in zip(events, events[1:], strict=False)
    ]
    assert len(set(deltas)) > 1
    assert sum(deltas) / len(deltas) == pytest.approx(80, abs=8)


def test_simulation_reveals_rows_progressively(measurement):
    baseline = measurement["runs"]["baseline"]
    assert baseline["errors"] == []
    tick_arrivals = [
        record["arrived_rows"]
        for record in baseline["passes"]
        if record["kind"] == "tick"
    ]
    assert len(tick_arrivals) >= 3
    assert tick_arrivals[0] < TEST_ROWS, "first observation must not be the full set"
    assert tick_arrivals[-1] == TEST_ROWS
    assert tick_arrivals == sorted(tick_arrivals)
    assert len(set(tick_arrivals)) >= 3, "the day must observe a growing snapshot"
    hourly = [record["arrived_rows"] for record in baseline["hourly"]]
    assert hourly == sorted(hourly)
    assert hourly[0] < TEST_ROWS


# ----------------------------------------------------------------------
# frozen artifact identity / duplicates
# ----------------------------------------------------------------------
def test_frozen_artifact_is_exactly_the_arrived_identity_multiset(measurement):
    baseline = measurement["runs"]["baseline"]
    artifact = baseline["artifact"]
    assert artifact["frozen"] is True
    assert artifact["frozen_member_count"] == TEST_ROWS
    assert artifact["row_count_equals_arrived"] is True
    assert artifact["identity_order_match"] is True
    assert artifact["identity_multiset_match"] is True
    assert artifact["lost_identity_occurrences"] == 0
    assert artifact["extra_identity_occurrences"] == 0
    # The shape's 34 legal duplicate rows must survive the day verbatim.
    expected_duplicates = int(baseline["shape"]["duplicate_rows"])
    assert artifact["legal_duplicate_rows_expected"] == expected_duplicates
    assert artifact["frozen_duplicate_identity_rows"] == expected_duplicates
    assert artifact["frozen_duplicate_ordinal_rows"] == expected_duplicates
    assert artifact["unexpected_duplicate_identity_rows"] == 0
    assert (
        artifact["frozen_identity_multiset_sha256"]
        == artifact["expected_identity_multiset_sha256"]
    )


# ----------------------------------------------------------------------
# crawler identity / no duplicate submissions
# ----------------------------------------------------------------------
def test_no_duplicate_remote_submission_and_no_lost_crawl_identity(measurement):
    baseline = measurement["runs"]["baseline"]
    identity = baseline["crawl_identity"]
    assert identity["durable_identity_match"] is True
    assert identity["remote_identity_match"] is True
    assert identity["durable_identity_missing"] == 0
    assert identity["durable_identity_extra"] == 0
    assert identity["remote_identity_missing"] == 0
    assert identity["remote_identity_extra"] == 0
    assert identity["durable_crawl_work_rows"] == identity[
        "expected_distinct_crawl_identities"
    ]
    assert identity["submitted_task_names_unique"] is True
    assert identity["durable_job_task_names_match_remote"] is True
    assert identity["duplicate_post_attempts"] == 0
    assert identity["duplicate_submit_attempts"] == 0
    assert identity["duplicate_harvest_evidence"] == 0
    # Every created remote task produced exactly one COMPLETED harvest result.
    assert identity["harvest_complete_evidence"] == identity["submitted_task_count"]
    crawler = baseline["metrics"]["crawler"]
    assert crawler["duplicate_submit_attempts"] == 0
    assert crawler["tasks_submitted"] == identity["submitted_task_count"]
    assert crawler["remote_completed"] == identity["submitted_task_count"]


# ----------------------------------------------------------------------
# backlog accounting
# ----------------------------------------------------------------------
def test_backlog_is_accounted_at_closeout_and_at_end_of_day(measurement):
    baseline = measurement["runs"]["baseline"]
    backlog = baseline["metrics"]["backlog"]
    at_closeout = backlog["at_1800"]
    end = backlog["end_of_day"]
    for view in (at_closeout, end):
        assert set(view) >= {"detail", "model", "crawl", "remote"}
        assert view["backlog_total"] >= 0
        assert view["stage_pending_total"] == view["detail"]["pending"] + view["model"]["pending"]
    # At the closeout boundary the *local* stages may already be done while the
    # external crawler round-trip is still open; it must be counted honestly.
    assert at_closeout["latest_snapshot_rows"] <= TEST_ROWS
    assert end["remote"]["open"] == 0
    assert end["crawl"]["pending"] == 0
    assert end["detail"]["pending"] == 0
    assert end["model"]["pending"] == 0
    assert end["backlog_total"] == 0
    assert end["detail"]["terminal_failed"] == 0
    assert end["model"]["terminal_failed"] == 0
    metrics = baseline["metrics"]
    assert metrics["detail"]["completed"] > 0
    assert metrics["detail"]["completed"] == metrics["model"]["completed"]
    assert metrics["crawler"]["crawl_work_success"] == metrics["crawler"][
        "harvest_results_recovered"
    ]
    assert metrics["closeout"]["publication_materialized"] is True


# ----------------------------------------------------------------------
# mid-day restart equivalence
# ----------------------------------------------------------------------
def test_restart_recovers_durable_claims_and_matches_baseline(measurement):
    baseline = measurement["runs"]["baseline"]
    restart = measurement["runs"]["restart"]
    comparison = measurement["comparison"]
    assert restart["errors"] == []
    evidence = restart["restart"]
    assert evidence is not None, "the restart scenario must actually restart"
    assert evidence["processes"] >= 2
    event = evidence["events"][0]
    assert event["phase"] in {"detail", "between-passes"}
    assert event["arrived_rows"] >= RESTART_FRACTION * TEST_ROWS * 0.9
    if event["phase"] == "detail":
        assert evidence["recovered_stage_claims_after_restart"] >= 1
    # The external crawler world survives the restart: nothing is re-POSTed.
    assert evidence["external_world_state_survived"]["duplicate_task_attempts"] == 0
    assert (
        restart["crawl_identity"]["duplicate_submit_attempts"] == 0
    ), "a restarted process must never re-submit an already created task"
    # Same authoritative artifact as the no-restart baseline.
    assert comparison["identical_frozen_identity_multiset"] is True
    assert baseline["artifact"]["identity_multiset_match"] is True
    assert restart["artifact"]["identity_multiset_match"] is True
    assert (
        restart["artifact"]["frozen_identity_multiset_sha256"]
        == baseline["artifact"]["frozen_identity_multiset_sha256"]
    )
    assert restart["artifact"]["lost_identity_occurrences"] == 0
    assert restart["artifact"]["frozen_member_count"] == TEST_ROWS
    # Stage/backlog metrics converge; any delta is explained, never silent.
    assert comparison["backlog_deltas_end_of_day"].get("detail.pending", 0) == 0
    assert comparison["counter_deltas"]["crawler_tasks"] == 0
    assert comparison["counter_deltas"]["model_calls"] == 0
    assert comparison["counter_deltas"]["detail_requests"] >= 0
    assert comparison["explanations"]


def test_restart_trigger_fails_closed_for_unknown_wakeup():
    with pytest.raises(ValueError):
        IncrementalDaySimulation(
            rows=60,
            restart_trigger="23:59",
            day_plan=DayPlan.compressed(arrival_done_offset=120.0),
        ).execute()


# ----------------------------------------------------------------------
# frozen source header matrix contract
# ----------------------------------------------------------------------
def test_frozen_source_headers_exclude_legacy_appended_columns():
    from scripts.audit_saas_excel_file import RESULT_APPENDED_COLUMNS

    overlap = set(SAAS_HEADERS) & set(RESULT_APPENDED_COLUMNS)
    assert overlap == set(RESULT_APPENDED_HEADERS), (
        "the legacy workbook appends these columns itself; they must not be part "
        "of the frozen source header matrix"
    )
    headers = source_headers()
    assert headers
    assert len(headers) == len(SAAS_HEADERS) - len(RESULT_APPENDED_HEADERS)
    assert not (set(headers) & set(RESULT_APPENDED_COLUMNS))
    assert list(headers) == [
        header for header in SAAS_HEADERS if header not in RESULT_APPENDED_COLUMNS
    ]
