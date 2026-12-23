"""WP6 acceptance matrix: COMPLETE data-integrity state machine.

Maps the 25-row matrix from ``CNNC_PHASE1_COMPLETE_STATE_MACHINE_20261209.md``
(T01-T24 + T10b).  Tests run under the default ``enforce`` mode.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.services.completion_integrity import (
    CompletenessThresholds,
    MissingPriceException,
    STATE_BLOCKED,
    STATE_COMPLETE,
    STATE_COMPLETE_LEGACY_UNVERIFIED,
    STATE_COMPLETE_WITH_EXCEPTIONS,
    assess_already_finalized,
    assess_completeness,
    completeness_metrics,
    decision_from_metrics,
    integrity_mode,
    missing_price_records_sha256,
    validate_durable_completeness,
)
from app.services.daily_audit_store import ProcessLock
from app.services.dashboard_projection import compute_overall_status
from app.services.incremental_audit_runtime import (
    RuntimeResult,
    _batch_result_metadata,
    _durable_completeness_block,
    read_runtime_status,
    run_force_finalize_command,
)
from app.services.incremental_audit_status import collect_runtime_status
from app.workflows.incremental_price_audit import TickSummary
from app.workflows.incremental_price_audit_finalize import (
    ForceFinalizeRejected,
    FinalizeBlocked,
    _assess_frozen_publication,
    _input_scope,
    materialize_frozen_daily_run,
    materialize_forced_frozen_daily_run,
)
from tests.test_incremental_price_audit_force_finalize import (
    DATE,
    _complete_crawl,
    _exception_for_missing,
    _failed_link_row,
    _link_inflight_job,
    _metrics,
    _seed_force,
    _settle_no_result,
)

ZERO_COUNTS = {
    "remote_incomplete": 0,
    "unresolved_remote_tasks": 0,
    "unaccounted_input_rows": 0,
    "missing_price_rows": 0,
}


def _decision(**counts):
    return assess_completeness(
        counts={**ZERO_COUNTS, **counts},
        input_scope={"source_rows": 1, "frozen_rows": 1, "proven": True},
    )


def _manual_exception(record_count: int = 2, snapshot_id: int = 1) -> MissingPriceException:
    records = [
        {
            "record_id": f"doc-{index}|sku-{index}|https://shop.example/{index}",
            "document_id": f"doc-{index}",
            "sku_id": f"sku-{index}",
            "ext_url": f"https://shop.example/{index}",
            "reason_code": "PREWARM_FAILED_LINK",
        }
        for index in range(record_count)
    ]
    return MissingPriceException(
        approved_by="业务审批-张三",
        approved_at="2026-12-09T21:00:00+08:00",
        reason="业务批准缺价例外",
        frozen_snapshot_id=snapshot_id,
        business_date=DATE,
        max_missing_price_rows=record_count,
        records=tuple(records),
        manifest_sha256=missing_price_records_sha256(records),
    )


def _publish_complete(tmp_path):
    store, snapshot, crawls = _seed_force(tmp_path)
    for crawl in crawls:
        _complete_crawl(store, crawl, "9.5")
    output = tmp_path / "complete.xlsx"
    publication = materialize_frozen_daily_run(
        store, ProcessLock(tmp_path / "complete.lock"), DATE, output
    )
    return store, snapshot, output, publication


def _publish_cwx(tmp_path):
    store, snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    output = tmp_path / "cwx.xlsx"
    publication = materialize_frozen_daily_run(
        store,
        ProcessLock(tmp_path / "cwx.lock"),
        DATE,
        output,
        missing_price_exception=exception,
    )
    return store, snapshot, output, exception, publication


# ---------------------------------------------------------------------------
# T01 / T02 / T03
# ---------------------------------------------------------------------------


def test_t01_complete_requires_four_zero_counts(tmp_path):
    store, _snapshot, output, publication = _publish_complete(tmp_path)
    metrics = _metrics(store)
    assert publication.materialization is not None
    assert metrics["final_state"] == "COMPLETE"
    assert metrics["completeness"]["state"] == "COMPLETE"
    assert metrics["completeness"]["counts"] == ZERO_COUNTS
    assert metrics["completeness"]["counts_snapshot_id"] == int(
        store.get_run(DATE)["frozen_snapshot_id"]
    )
    assert store.get_run(DATE)["state"] == "FINALIZED"
    manifest = json.loads(
        Path(str(output) + ".manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["schema_version"] == 2
    assert manifest["completeness"]["state"] == "COMPLETE"
    assert manifest["completeness"]["counts"] == ZERO_COUNTS


def test_t02_normal_finalize_blocks_on_missing_price_without_exception(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    output = tmp_path / "blocked.xlsx"
    with pytest.raises(FinalizeBlocked) as excinfo:
        materialize_frozen_daily_run(store, ProcessLock(tmp_path / "blocked.lock"), DATE, output)
    assert "MISSING_PRICE_THRESHOLD_EXCEEDED" in str(excinfo.value)
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


def test_t03_valid_exception_publishes_complete_with_exceptions(tmp_path):
    store, _snapshot, output, exception, publication = _publish_cwx(tmp_path)
    metrics = _metrics(store)
    assert publication.materialization is not None
    assert metrics["final_state"] == STATE_COMPLETE_WITH_EXCEPTIONS
    assert store.get_run(DATE)["state"] == "FINALIZED"
    assert metrics["final_state"] == STATE_COMPLETE_WITH_EXCEPTIONS
    block = metrics["completeness"]
    assert block["counts"]["missing_price_rows"] == 2
    assert block["counts"]["remote_incomplete"] == 0
    assert block["exception"]["record_count"] == 2
    assert block["exception"]["approved_by"] == "业务审批-张三"
    assert block["exception"]["id"] == f"sha256:{exception.manifest_sha256}"
    manifest = json.loads(
        Path(str(output) + ".manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["completeness"]["exception"]["record_count"] == 2


# ---------------------------------------------------------------------------
# T04 / T05: exception coverage and staleness
# ---------------------------------------------------------------------------


def test_t04_exception_coverage_mismatch_blocks(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    incomplete = replace(exception, records=exception.records[:-1])
    output = tmp_path / "coverage.xlsx"
    with pytest.raises(FinalizeBlocked) as excinfo:
        materialize_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "coverage.lock"),
            DATE,
            output,
            missing_price_exception=incomplete,
        )
    assert "EXCEPTION_COVERAGE_MISMATCH" in str(excinfo.value)
    assert not output.exists()


def test_t05_stale_exception_snapshot_blocks(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    stale = replace(exception, frozen_snapshot_id=exception.frozen_snapshot_id + 1)
    output = tmp_path / "stale.xlsx"
    with pytest.raises(FinalizeBlocked) as excinfo:
        materialize_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "stale.lock"),
            DATE,
            output,
            missing_price_exception=stale,
        )
    assert "STALE_EXCEPTION" in str(excinfo.value)


# ---------------------------------------------------------------------------
# T06 / T07: remote gaps are never excusable
# ---------------------------------------------------------------------------


def test_t06_force_remote_incomplete_blocks_even_with_exception(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _link_inflight_job(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "force.lock"),
            DATE,
            tmp_path / "force.xlsx",
            max_remote_incomplete=0,
            accept_unresolved_crawl=True,
            missing_price_exception=exception,
        )
    assert excinfo.value.reason_code == "REMOTE_INCOMPLETE_LIMIT_EXCEEDED"
    assert store.get_run(DATE)["state"] != "FINALIZED"


def test_t07_unresolved_remote_tasks_split_blocks(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    job = _link_inflight_job(store, tmp_path, crawls)
    token = store.acquire_lease(DATE, "manual", 60)
    store.mark_remote_manual(token, int(job["id"]), "manual")
    store.release_lease(token)
    exception = _exception_for_missing(store)
    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "force.lock"),
            DATE,
            tmp_path / "force.xlsx",
            missing_price_exception=exception,
        )
    assert excinfo.value.reason_code == "UNRESOLVED_REMOTE_TASKS_LIMIT_EXCEEDED"
    assert excinfo.value.readiness.remote_manual == 1


# ---------------------------------------------------------------------------
# T08 / T09 / T10 / T10b: counts, thresholds, exception boundaries
# ---------------------------------------------------------------------------


def test_t08_unaccounted_input_rows_proven_and_limits(tmp_path):
    scope = _input_scope(
        source_rows=3, frozen_rows=2, appended_input_rows=0,
        output_rows=2, matched_output_rows=2,
    )
    assert scope["proven"] is False
    assert scope["unaccounted_input_rows"] == 1
    proven = _input_scope(
        source_rows=2, frozen_rows=2, appended_input_rows=1,
        output_rows=3, matched_output_rows=3,
    )
    assert proven["proven"] is True
    assert proven["unaccounted_input_rows"] == 0
    unproven_decision = assess_completeness(
        counts=ZERO_COUNTS, input_scope=scope,
    )
    assert unproven_decision.state == STATE_BLOCKED
    assert unproven_decision.reason_code == "UNACCOUNTED_INPUT_ROWS_UNPROVEN"
    blocked = assess_completeness(
        counts={**ZERO_COUNTS, "unaccounted_input_rows": 1},
        input_scope=proven,
    )
    assert blocked.reason_code == "UNACCOUNTED_INPUT_ROWS_LIMIT_EXCEEDED"


def test_t09_threshold_boundary_never_turns_a_count_into_complete():
    assert _decision().state == STATE_COMPLETE
    remote_within_limit = assess_completeness(
        counts={**ZERO_COUNTS, "remote_incomplete": 1},
        thresholds=CompletenessThresholds(max_remote_incomplete=1),
    )
    assert remote_within_limit.state == STATE_BLOCKED
    assert remote_within_limit.reason_code == "REMOTE_INCOMPLETE_NOT_ZERO"
    # A missing-price threshold never legalises a gap without an exception.
    missing_within_limit = assess_completeness(
        counts={**ZERO_COUNTS, "missing_price_rows": 1},
        thresholds=CompletenessThresholds(max_missing_price_rows=1),
    )
    assert missing_within_limit.state == STATE_BLOCKED
    assert missing_within_limit.reason_code == "MISSING_PRICE_THRESHOLD_EXCEEDED"


def test_t10_valid_exception_with_zero_threshold_is_cwx():
    exception = _manual_exception(record_count=2)
    decision = assess_completeness(
        counts={**ZERO_COUNTS, "missing_price_rows": 2},
        thresholds=CompletenessThresholds(max_missing_price_rows=0),
        exception=exception,
    )
    assert decision.state == STATE_COMPLETE_WITH_EXCEPTIONS
    assert decision.reason_code is None
    assert decision.exception_digest["record_count"] == 2


def test_t10b_exception_cannot_cover_remote_or_unaccounted():
    exception = _manual_exception(record_count=1)
    for counts, expected in (
        ({**ZERO_COUNTS, "remote_incomplete": 1, "missing_price_rows": 1},
         "REMOTE_INCOMPLETE_LIMIT_EXCEEDED"),
        ({**ZERO_COUNTS, "unresolved_remote_tasks": 1, "missing_price_rows": 1},
         "UNRESOLVED_REMOTE_TASKS_LIMIT_EXCEEDED"),
        ({**ZERO_COUNTS, "unaccounted_input_rows": 1, "missing_price_rows": 1},
         "UNACCOUNTED_INPUT_ROWS_LIMIT_EXCEEDED"),
    ):
        decision = assess_completeness(counts=counts, exception=exception)
        assert decision.state == STATE_BLOCKED
        assert decision.reason_code == expected


# ---------------------------------------------------------------------------
# T11 / T12: business skips
# ---------------------------------------------------------------------------


def test_t11_business_skips_are_recorded_and_non_blocking():
    decision = assess_completeness(
        counts=ZERO_COUNTS,
        input_scope={"proven": True},
        business_skips=[
            {"record_id": "doc|sku|url", "reason_code": "CUSTOMER_ABSENT_SKIPPED"},
            {"record_id": "doc2||url2", "reason_code": "NO_LINK"},
        ],
    )
    assert decision.state == STATE_COMPLETE
    assert decision.as_completeness_block()["business_skip_rows"] == 2
    assert len(decision.as_completeness_block()["business_skips"]) == 2


def test_t12_unrecorded_business_skip_blocks():
    decision = assess_completeness(
        counts=ZERO_COUNTS,
        input_scope={"proven": True},
        unrecorded_business_skips=1,
    )
    assert decision.state == STATE_BLOCKED
    assert decision.reason_code == "UNRECORDED_BUSINESS_SKIP"


# ---------------------------------------------------------------------------
# T13 / T14 / T15 / T16 / T17: idempotency, legacy, recovery
# ---------------------------------------------------------------------------


def test_t13_already_finalized_preserves_cwx_state(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    runtime_root = tmp_path / "runtime"
    first = run_force_finalize_command(
        business_date=DATE,
        runtime_root=runtime_root,
        missing_price_exception=exception,
    )
    assert first["outcome"] == "FORCE_FINALIZED"
    assert first["state"] == STATE_COMPLETE_WITH_EXCEPTIONS
    batch_state_path = runtime_root / DATE / "BATCH_STATE.md"
    first_block = batch_state_path.read_text(encoding="utf-8")
    second = run_force_finalize_command(
        business_date=DATE,
        runtime_root=runtime_root,
        missing_price_exception=exception,
    )
    assert second["outcome"] == "ALREADY_FINALIZED"
    assert second["state"] == STATE_COMPLETE_WITH_EXCEPTIONS
    block = _durable_completeness_block(store.get_run(DATE))
    metadata = _batch_result_metadata(
        RuntimeResult(
            TickSummary("ALREADY_FINALIZED", (), {}, {}, store.get_run(DATE)["frozen_snapshot_id"]),
            final_completeness=block,
        ),
        command="tick",
    )
    assert metadata[0] == STATE_COMPLETE_WITH_EXCEPTIONS
    assert "none" != metadata[1]
    assert "status: COMPLETE_WITH_EXCEPTIONS" in batch_state_path.read_text(encoding="utf-8")
    assert "integrity: " in first_block
    assert "exception: id=sha256:" in first_block


def test_t14_legacy_finalized_metrics_is_legacy_unverified(tmp_path):
    store, _snapshot, _output, _publication = _publish_complete(tmp_path)
    state_path = tmp_path / "runtime" / DATE / "state.sqlite3"
    with sqlite3.connect(str(state_path)) as connection:
        metrics = json.loads(
            connection.execute(
                "SELECT metrics_json FROM daily_runs WHERE business_date=?", (DATE,)
            ).fetchone()[0]
        )
        metrics.pop("completeness", None)
        metrics.pop("final_state", None)
        connection.execute(
            "UPDATE daily_runs SET metrics_json=? WHERE business_date=?",
            (json.dumps(metrics), DATE),
        )
        connection.commit()
    legacy = assess_already_finalized(
        json.loads(store.get_run(DATE)["metrics_json"])
    )
    assert legacy.state == STATE_COMPLETE_LEGACY_UNVERIFIED
    status = collect_runtime_status(business_date=DATE, runtime_root=tmp_path / "runtime")
    assert status["final"]["state"] == STATE_COMPLETE_LEGACY_UNVERIFIED
    assert status["final"]["legacy"] is True
    # Materialization must stay a durable reuse; legacy metrics are never rewritten.
    before = store.get_run(DATE)["metrics_json"]
    materialize_frozen_daily_run(
        store,
        ProcessLock(tmp_path / "legacy.lock"),
        DATE,
        _output,
    )
    assert store.get_run(DATE)["metrics_json"] == before


def test_t15_recovering_published_reuses_intent_state(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    output = tmp_path / "recover.xlsx"

    original_commit = store.commit_finalization

    def crash(*_args, **_kwargs):
        raise SystemExit("injected commit failure")

    store.commit_finalization = crash
    with pytest.raises(SystemExit):
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "recover.lock"),
            DATE,
            output,
            missing_price_exception=exception,
        )
    store.commit_finalization = original_commit
    published = output.read_bytes()
    recovered = materialize_forced_frozen_daily_run(
        store,
        ProcessLock(tmp_path / "recover.lock"),
        DATE,
        output,
        missing_price_exception=exception,
    )
    assert recovered.already_finalized is False
    assert recovered.materialization is not None and recovered.materialization.reused is True
    assert recovered.state == STATE_COMPLETE_WITH_EXCEPTIONS
    assert output.read_bytes() == published
    assert store.get_run(DATE)["state"] == "FINALIZED"


def test_t16_recovering_published_evidence_drift_blocks(tmp_path, monkeypatch):
    failures = []
    monkeypatch.setattr(
        "app.services.customer_prewarm_lifecycle.failed_customer_link_rows",
        lambda *_args, **_kwargs: list(failures),
    )
    store, _snapshot, crawls = _seed_force(tmp_path)
    for crawl in crawls:
        _complete_crawl(store, crawl, "9.5")
    failures.extend([_failed_link_row(0), _failed_link_row(1)])
    exception = _exception_for_missing(store, append_rows=list(failures))
    output = tmp_path / "drift.xlsx"
    original_commit = store.commit_finalization

    def crash(*_args, **_kwargs):
        raise SystemExit("injected commit failure")

    store.commit_finalization = crash
    with pytest.raises(SystemExit):
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "drift.lock"),
            DATE,
            output,
            expected_missing_page_price_rows=2,
            missing_price_exception=exception,
        )
    store.commit_finalization = original_commit
    published = output.read_bytes()
    failures.append(_failed_link_row(2))
    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store,
            ProcessLock(tmp_path / "drift.lock"),
            DATE,
            output,
            expected_missing_page_price_rows=2,
            missing_price_exception=exception,
        )
    assert excinfo.value.reason_code == "FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT"
    assert store.get_run(DATE)["state"] == "FINALIZING"
    assert output.read_bytes() == published


def test_t17_batch_state_manifest_metrics_agree(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    runtime_root = tmp_path / "runtime"
    result = run_force_finalize_command(
        business_date=DATE,
        runtime_root=runtime_root,
        missing_price_exception=exception,
    )
    assert result["outcome"] == "FORCE_FINALIZED"
    metrics = _metrics(store)
    manifest = json.loads(
        Path(result["output_path"] + ".manifest.json").read_text(encoding="utf-8")
    )
    batch_state = (runtime_root / DATE / "BATCH_STATE.md").read_text(encoding="utf-8")
    block = metrics["completeness"]
    assert manifest["completeness"]["counts"] == block["counts"]
    assert manifest["completeness"]["state"] == block["state"]
    assert manifest["completeness"]["counts_snapshot_id"] == block["counts_snapshot_id"]
    assert f"snapshot={block['counts_snapshot_id']}" in batch_state
    exception_sha = block["exception"]["id"]
    assert batch_state.count(exception_sha[:23]) >= 1
    assert manifest["completeness"]["exception"]["id"] == exception_sha


# ---------------------------------------------------------------------------
# T18: dashboard projection is never "all green"
# ---------------------------------------------------------------------------


def test_t18_dashboard_projection_never_all_green(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    runtime_root = tmp_path / "runtime"
    run_force_finalize_command(
        business_date=DATE,
        runtime_root=runtime_root,
        missing_price_exception=exception,
    )
    status = collect_runtime_status(business_date=DATE, runtime_root=runtime_root)
    overall = compute_overall_status(status)
    assert overall["color"] == "amber"
    assert "例外" in overall["final_text"]
    assert any(item["tag"] == "已按例外发布" for item in overall["attention"])

    legacy_status = json.loads(json.dumps(status))
    legacy_status["final"]["state"] = STATE_COMPLETE_LEGACY_UNVERIFIED
    legacy_status["final"]["legacy"] = True
    legacy_overall = compute_overall_status(legacy_status)
    assert legacy_overall["color"] == "gray"
    assert "完整性未验证" in legacy_overall["final_text"]

    blocked_status = json.loads(json.dumps(status))
    blocked_status["final"]["state"] = STATE_BLOCKED
    blocked_overall = compute_overall_status(blocked_status)
    assert blocked_overall["color"] == "red"


# ---------------------------------------------------------------------------
# T20 / T21 / T22 / T23 / T24
# ---------------------------------------------------------------------------


def test_t20_store_level_complete_invariant_and_immutability(tmp_path):
    complete = _decision()
    fragment = completeness_metrics(complete, frozen_snapshot_id=1)
    validate_durable_completeness(fragment)  # valid
    tampered = json.loads(json.dumps(fragment))
    tampered["completeness"]["counts"]["missing_price_rows"] = 1
    with pytest.raises(ValueError, match="COMPLETE requires zero completeness counters"):
        validate_durable_completeness(tampered)
    cwx = assess_completeness(
        counts={**ZERO_COUNTS, "missing_price_rows": 2},
        exception=_manual_exception(record_count=2),
    )
    cwx_fragment = completeness_metrics(cwx, frozen_snapshot_id=1)
    validate_durable_completeness(cwx_fragment)
    missing_exception = json.loads(json.dumps(cwx_fragment))
    missing_exception["completeness"].pop("exception")
    with pytest.raises(ValueError, match="requires an exception digest"):
        validate_durable_completeness(missing_exception)


def test_t21_counts_are_bound_to_frozen_snapshot(tmp_path):
    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    runtime_root = tmp_path / "runtime"
    run_force_finalize_command(
        business_date=DATE,
        runtime_root=runtime_root,
        missing_price_exception=exception,
    )
    frozen = int(store.get_run(DATE)["frozen_snapshot_id"])
    metrics = _metrics(store)
    assert metrics["completeness"]["counts_snapshot_id"] == frozen
    durable = _durable_completeness_block(store.get_run(DATE))
    assert durable["counts_snapshot_id"] == frozen
    read_back = read_runtime_status(business_date=DATE, runtime_root=runtime_root)
    assert read_back["completeness"]["counts_snapshot_id"] == frozen
    # The count snapshot never follows a later live view.
    status = collect_runtime_status(business_date=DATE, runtime_root=runtime_root)
    assert status["final"]["completeness"]["counts_snapshot_id"] == frozen


def test_t22_cli_defaults_and_exit_codes(tmp_path, capsys):
    from scripts.incremental_price_audit import main

    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    runtime_root = tmp_path / "runtime"

    code = main([
        "force-finalize",
        "--business-date", DATE,
        "--runtime-root", str(runtime_root),
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["reason_code"] == "MISSING_PRICE_THRESHOLD_EXCEEDED"
    assert payload["state"] == "BLOCKED"
    assert payload["thresholds"]["max_missing_price_rows"] == 0

    exception = _exception_for_missing(store)
    exception_path = tmp_path / "exception.json"
    exception_path.write_text(json.dumps(exception.as_dict(), ensure_ascii=False), encoding="utf-8")
    code = main([
        "force-finalize",
        "--business-date", DATE,
        "--runtime-root", str(runtime_root),
        "--missing-price-exception", str(exception_path),
        "--expected-exception-sha256", exception.manifest_sha256,
        "--expected-exception-count", str(len(exception.records)),
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["state"] == STATE_COMPLETE_WITH_EXCEPTIONS
    assert payload["counts"]["missing_price_rows"] == 2
    assert payload["exception_sha256"] == f"sha256:{exception.manifest_sha256}"


def test_t23_workbook_url_scan_is_diagnostic_only(tmp_path):
    store, _snapshot, output, publication = _publish_complete(tmp_path)
    runtime_root = tmp_path / "runtime"
    status = collect_runtime_status(business_date=DATE, runtime_root=runtime_root)
    assert status["final"]["missing_price_basis"] == "projected_crawl_required"
    assert status["final"]["workbook_url_rows_not_priced"] is not None
    # The published missing count is the projection's, never the URL scan's.
    assert status["final"]["missing_page_price_rows"] == 0
    assert status["final"]["state"] == STATE_COMPLETE


def test_t24_materializer_v1_v2_manifest_compatibility(tmp_path):
    # A v2 sidecar carries completeness; a legacy v1 sidecar stays readable.
    store, _snapshot, output, publication = _publish_complete(tmp_path)
    manifest_path = Path(str(output) + ".manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 2
    assert "completeness" in manifest
    workbook_before = output.read_bytes()
    legacy_manifest = {
        key: value for key, value in manifest.items() if key != "completeness"
    }
    legacy_manifest["schema_version"] = 1
    manifest_path.write_text(json.dumps(legacy_manifest), encoding="utf-8")
    # Reuse of a published artifact must not rewrite its workbook bytes.
    materialize_frozen_daily_run(
        store, ProcessLock(tmp_path / "reuse.lock"), DATE, output
    )
    assert output.read_bytes() == workbook_before
    assert integrity_mode() == "enforce"


def test_input_scope_tripwire_detects_dropped_and_duplicated_rows():
    """The unaccounted tripwire must be computed independently (not len==len).

    A dropped frozen row, a duplicated row, or a collapsed legitimate duplicate
    must make ``matched_output_rows < expected_output_rows`` and therefore set
    ``unaccounted_input_rows > 0`` (BLOCKED).
    """
    from app.workflows.incremental_price_audit_finalize import _matched_output_rows

    items = [
        {
            "vCommodityId": f"v{index}",
            "skuId": f"s{index}",
            "extLink": f"https://shop.example/{index}",
            "duplicate_ordinal": 0,
        }
        for index in range(3)
    ]
    appended = [
        {
            "vCommodityId": "v-appended",
            "skuId": "s-appended",
            "extLink": "https://shop.example/appended",
        }
    ]
    expected = len(items) + len(appended)
    assert _matched_output_rows(items, appended, [*items, *appended]) == expected
    dropped = _matched_output_rows(items, appended, [*items[:2], *appended])
    assert dropped == expected - 1
    duplicated = _matched_output_rows(
        items, appended, [items[0], items[1], items[1], *appended]
    )
    assert duplicated == expected - 1
    duplicate_identity_items = [
        {
            "vCommodityId": "v",
            "skuId": "s",
            "extLink": "https://shop.example/dup",
            "duplicate_ordinal": ordinal,
        }
        for ordinal in (0, 1)
    ]
    assert (
        _matched_output_rows(duplicate_identity_items, (), duplicate_identity_items)
        == 2
    )
    scope = _input_scope(
        source_rows=3,
        frozen_rows=3,
        appended_input_rows=0,
        output_rows=3,
        matched_output_rows=2,
    )
    assert scope["unaccounted_input_rows"] == 1
    assert scope["lost_after_snapshot"] == 1


def test_projection_missing_ids_keep_duplicate_occurrences():
    """Missing-price identity list is not deduped: duplicates must fail closed.

    The exception schema requires unique record ids, so two missing rows that
    share one business identity cannot be silently collapsed into one approval.
    """
    from app.workflows.incremental_price_audit_finalize import (
        _projection_missing_record_ids,
    )
    from app.services.page_price_semantics import build_final_page_price_projection

    duplicate_rows = [
        {
            "vCommodityId": "doc-1",
            "documentId": "doc-1",
            "skuId": "sku-1",
            "extLink": "https://shop.example/dup",
            "duplicate_ordinal": 0,
            "__crawl_required": True,
        },
        {
            "vCommodityId": "doc-1",
            "documentId": "doc-1",
            "skuId": "sku-1",
            "extLink": "https://shop.example/dup",
            "duplicate_ordinal": 1,
            "__crawl_required": True,
        },
    ]
    projection = build_final_page_price_projection(duplicate_rows, [])
    identifiers = _projection_missing_record_ids(duplicate_rows, projection)
    assert len(identifiers) == 2
    assert len(set(identifiers)) == 1
