"""Issue #55 F3: ``FinalizeReadiness.ready`` must fail closed on terminal DETAIL.

An exhausted DETAIL row (``detail_terminal``) means the row's customer-price
evidence is provably unusable, so a snapshot containing one is never a legal
already-complete flow.  Before this fix ``ready`` omitted ``detail_terminal``:
enforce-mode finalize still refused because the COMPLETE evaluator lists it in
``NON_TOLERABLE_BLOCKERS``, but the emergency ``observe`` mode (which overrides
completeness-only BLOCKED decisions) could publish a workbook whose DETAIL
backlog was never finished.  Readiness is the independent defensive gate, so it
must include it.

These tests pin the fail-closed contract without changing force-finalize's
explicit decomposition semantics: force-finalize legitimately keeps its own
``NON_TOLERABLE_BLOCKERS`` gate plus the ``tolerate_pending`` bypass, and
``is_recoverable_finalize_wait`` keeps its actionable-blocker semantics.
"""

from __future__ import annotations

import pytest

import app.workflows.incremental_price_audit_finalize as finalize_module
from app.services.completion_integrity import MODE_OBSERVE
from app.services.daily_audit_store import ProcessLock
from app.workflows.incremental_price_audit_finalize import (
    NON_TOLERABLE_BLOCKERS,
    FinalizeBlocked,
    FinalizeReadiness,
    ForceFinalizeRejected,
    build_frozen_audit_artifact,
    is_recoverable_finalize_wait,
    materialize_frozen_review,
    materialize_frozen_daily_run,
    materialize_forced_frozen_daily_run,
)
from tests.test_incremental_price_audit_finalize import _row, _seed

DATE = "2026-08-11"


def _seed_terminal_detail_only(tmp_path, monkeypatch):
    """Frozen run whose only readiness blocker is one exhausted DETAIL row.

    Every TERMINAL_FAILED DETAIL row currently *also* folds into
    ``customer_price_missing`` / ``customer_price_failed`` (both already in
    ``ready``), which would mask this F3 gap.  Neutralise only that cross-cut
    counter so ``FinalizeReadiness.ready`` is exercised as the independent
    defensive gate; the customer-price classification itself is covered by
    tests/test_customer_absent_closeout_projection.py and
    tests/test_detail_business_retry.py.
    """
    # url="" keeps the row out of crawl/remote work, so the only blocker is
    # the terminal DETAIL row.
    store, snapshot = _seed(tmp_path, rows=[_row(url="")])
    token = store.acquire_lease(DATE, "f3-terminal", 60)
    try:
        item = store.ordered_snapshot_items(snapshot["id"])[0]
        detail = next(
            row
            for row in store.list_stage_work(token, stage="DETAIL")
            if row["audit_item_id"] == item["id"]
        )
        detail = store.ensure_stage_work(
            token, item["id"], "DETAIL", str(detail["fingerprint"]) + "-terminal"
        )
        claimed = store.claim_stage_work(
            token, detail["id"], max_attempts=1, max_elapsed_seconds=1
        )
        assert claimed is not None
        store.fail_stage_work(
            token,
            detail["id"],
            elapsed_seconds=2,
            error="TimeoutError",
            retryable=True,
            max_attempts=1,
            max_elapsed_seconds=1,
        )
    finally:
        store.release_lease(token)
    # Isolate the readiness field under test from the customer-price cross-cut.
    monkeypatch.setattr(
        finalize_module,
        "_accumulate_customer_price_state",
        lambda counts, state: None,
    )
    return store


# ---------------------------------------------------------------------------
# Unit matrix: the readiness gate itself
# ---------------------------------------------------------------------------


def test_ready_is_false_for_terminal_detail():
    assert FinalizeReadiness(detail_terminal=1).ready is False


def test_ready_is_false_for_pending_detail():
    assert FinalizeReadiness(detail_pending=1).ready is False


def test_ready_is_true_for_legal_all_zero_readiness():
    assert FinalizeReadiness().ready is True


def test_ready_keeps_legal_customer_absent_business_skip_non_blocking():
    """2026-09-11 authorization: customer_absent_skipped is a legal skip."""
    assert FinalizeReadiness(customer_absent_skipped=3).ready is True


# ---------------------------------------------------------------------------
# The frozen artifact and publication paths
# ---------------------------------------------------------------------------


def test_build_artifact_marks_terminal_detail_not_ready(tmp_path, monkeypatch):
    store = _seed_terminal_detail_only(tmp_path, monkeypatch)
    token = store.acquire_lease(DATE, "f3-build", 60)
    try:
        built = build_frozen_audit_artifact(
            store, token, output_identity=f"daily-final-{DATE.replace('-', '')}"
        )
    finally:
        store.release_lease(token)

    assert built.readiness.detail_terminal == 1
    assert built.readiness.ready is False
    assert built.artifact is None


def test_enforce_mode_ordinary_finalize_refuses_terminal_detail(tmp_path, monkeypatch):
    store = _seed_terminal_detail_only(tmp_path, monkeypatch)
    output = tmp_path / "formal.xlsx"

    with pytest.raises(FinalizeBlocked) as excinfo:
        materialize_frozen_daily_run(
            store, ProcessLock(tmp_path / "finalize.lock"), DATE, output
        )

    assert excinfo.value.readiness is not None
    assert excinfo.value.readiness.detail_terminal == 1
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


def test_observe_mode_cannot_publish_terminal_detail(tmp_path, monkeypatch):
    """The emergency observe switch only overrides completeness-only BLOCKED.

    An unterminated DETAIL backlog is not a completeness-only gap; the readiness
    gate must refuse before the observe_mode override is ever consulted.
    """
    monkeypatch.setenv("CNNC_COMPLETE_INTEGRITY_MODE", MODE_OBSERVE)
    store = _seed_terminal_detail_only(tmp_path, monkeypatch)
    output = tmp_path / "formal-observe.xlsx"

    with pytest.raises(FinalizeBlocked) as excinfo:
        materialize_frozen_daily_run(
            store, ProcessLock(tmp_path / "observe.lock"), DATE, output
        )

    assert excinfo.value.readiness is not None
    assert excinfo.value.readiness.detail_terminal == 1
    assert not output.exists()
    assert not output.with_name(output.name + ".manifest.json").exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


def test_review_export_refuses_terminal_detail(tmp_path, monkeypatch):
    store = _seed_terminal_detail_only(tmp_path, monkeypatch)
    output = tmp_path / "saas_audit_review_20260811.xlsx"

    with pytest.raises(
        FinalizeBlocked, match="review export requires completed Detail and Model evidence"
    ):
        materialize_frozen_review(
            store, ProcessLock(tmp_path / "review.lock"), DATE, output
        )

    assert not output.exists()


def test_force_finalize_keeps_explicit_terminal_detail_block(tmp_path, monkeypatch):
    """Force-finalize tolerance is a disjoint, explicit decomposition.

    ``tolerate_pending`` may bypass the ordinary readiness gate, but
    ``detail_terminal`` is (and stays) a NON_TOLERABLE blocker there.
    """
    assert "detail_terminal" in NON_TOLERABLE_BLOCKERS
    store = _seed_terminal_detail_only(tmp_path, monkeypatch)
    output = tmp_path / "formal-force.xlsx"

    with pytest.raises(ForceFinalizeRejected) as excinfo:
        materialize_forced_frozen_daily_run(
            store, ProcessLock(tmp_path / "force.lock"), DATE, output
        )

    assert excinfo.value.error_type == "FORCE_FINALIZE_BLOCKED"
    assert excinfo.value.readiness is not None
    assert excinfo.value.readiness.detail_terminal == 1
    assert not output.exists()
    assert store.get_run(DATE)["state"] != "FINALIZED"


# ---------------------------------------------------------------------------
# Recoverable-wait semantics stay actionable-blocker based
# ---------------------------------------------------------------------------


def test_recoverable_finalize_wait_rejects_terminal_detail():
    readiness = FinalizeReadiness(detail_pending=1, detail_terminal=1)
    assert is_recoverable_finalize_wait(readiness) is False


def test_recoverable_finalize_wait_accepts_pure_pending_work():
    assert is_recoverable_finalize_wait(FinalizeReadiness(detail_pending=1)) is True
    assert is_recoverable_finalize_wait(FinalizeReadiness(crawl_pending=2)) is True
    assert is_recoverable_finalize_wait(FinalizeReadiness()) is False
    assert is_recoverable_finalize_wait(None) is False
