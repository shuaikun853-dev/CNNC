"""Issue #55 F4: unproven completeness counts must never look like zeros.

``normalize_counts`` used to default every missing count key to 0, so
``assess_completeness({})`` returned COMPLETE: an empty/partial count payload was
silently treated as "all four frozen counts proven zero".  This module pins the
fail-closed contract:

* the only *proven* shape is a mapping carrying exactly the four ``COUNT_KEYS``
  with exact non-negative ``int`` values (``bool`` is not an int here);
* missing keys, ``None``/non-mapping payloads, bool/float/string/negative
  values, and unexpected extra keys are all UNPROVEN and classify as an
  explicit BLOCKED decision (never COMPLETE, never overridable by observe mode);
* already-persisted durable blocks are read through the labelled
  ``decision_from_metrics`` compatibility path, which downgrades an unproven
  historical block to BLOCKED/COMPLETENESS_COUNTS_UNPROVEN instead of raising
  (read-only projections must stay readable) and never to COMPLETE;
* legal callers that pass all four keys as non-negative ints keep their exact
  prior semantics (including all-zero => COMPLETE / CWX / BLOCKED thresholds).
"""

from __future__ import annotations

import pytest

from app.services.completion_integrity import (
    COUNT_KEYS,
    MODE_OBSERVE,
    MissingPriceException,
    STATE_BLOCKED,
    STATE_COMPLETE,
    STATE_COMPLETE_LEGACY_UNVERIFIED,
    STATE_COMPLETE_WITH_EXCEPTIONS,
    assess_already_finalized,
    assess_completeness,
    completeness_metrics,
    decision_from_metrics,
    missing_price_records_sha256,
    normalize_counts,
    should_block_publication,
    validate_durable_completeness,
)

UNPROVEN_REASON = "COMPLETENESS_COUNTS_UNPROVEN"

ZERO_COUNTS = {
    "remote_incomplete": 0,
    "unresolved_remote_tasks": 0,
    "unaccounted_input_rows": 0,
    "missing_price_rows": 0,
}


def _unproven_counts_payloads():
    """Every payload that does NOT prove the four frozen counts."""
    payloads = {
        "empty mapping": {},
        "none payload": None,
        "not a mapping": [0, 0, 0, 0],
    }
    for key in COUNT_KEYS:
        payloads[f"missing {key}"] = {
            other: value for other, value in ZERO_COUNTS.items() if other != key
        }
    for key in COUNT_KEYS:
        for label, value in (
            ("none", None),
            ("bool true", True),
            ("bool false", False),
            ("numeric string", "0"),
            ("float", 0.0),
            ("object", object()),
        ):
            payloads[f"{key}={label}"] = {**ZERO_COUNTS, key: value}
    payloads["negative"] = {**ZERO_COUNTS, "missing_price_rows": -1}
    payloads["extra unknown count key"] = {**ZERO_COUNTS, "detail_terminal": 1}
    return payloads


def _exception(record_count: int = 2, snapshot_id: int = 1) -> MissingPriceException:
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
        business_date="2026-12-10",
        max_missing_price_rows=record_count,
        records=tuple(records),
        manifest_sha256=missing_price_records_sha256(records),
    )


def _assert_unproven(decision) -> None:
    # An unproven payload is a contract violation, not a tolerable operational
    # gap: it must block even in observe mode, never publish.
    assert decision.state == STATE_BLOCKED
    assert decision.reason_code == UNPROVEN_REASON
    assert decision.publishes is False
    assert should_block_publication(decision) is True


# ---------------------------------------------------------------------------
# assess_completeness: unproven counts are an explicit BLOCKED decision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "counts", list(_unproven_counts_payloads().values()),
    ids=list(_unproven_counts_payloads().keys()),
)
def test_assess_completeness_never_completes_on_unproven_counts(counts):
    _assert_unproven(assess_completeness(counts=counts))


def test_unproven_decision_names_the_missing_key():
    decision = assess_completeness(
        counts={**ZERO_COUNTS, "missing_price_rows": "0"}
    )
    assert "missing_price_rows" in decision.blocker_text
    # No fabricated zeros: an unproven payload proves nothing.
    assert dict(decision.counts) == {}


def test_unproven_counts_block_even_under_observe_mode(monkeypatch):
    monkeypatch.setenv("CNNC_COMPLETE_INTEGRITY_MODE", MODE_OBSERVE)
    _assert_unproven(assess_completeness(counts={}))


# ---------------------------------------------------------------------------
# normalize_counts: strict prover, never a zero-filler
# ---------------------------------------------------------------------------


def test_normalize_counts_accepts_exactly_the_four_non_negative_ints():
    shuffled = dict(reversed(list({**ZERO_COUNTS, "remote_incomplete": 7}.items())))
    assert normalize_counts(shuffled) == {
        "remote_incomplete": 7,
        "unresolved_remote_tasks": 0,
        "unaccounted_input_rows": 0,
        "missing_price_rows": 0,
    }
    assert list(normalize_counts(ZERO_COUNTS)) == list(COUNT_KEYS)


@pytest.mark.parametrize(
    "counts", list(_unproven_counts_payloads().values()),
    ids=list(_unproven_counts_payloads().keys()),
)
def test_normalize_counts_rejects_unproven_payloads(counts):
    with pytest.raises(ValueError) as excinfo:
        normalize_counts(counts)
    assert "not proven" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Legal callers keep their exact prior semantics
# ---------------------------------------------------------------------------


def test_legal_all_zero_counts_stay_complete():
    decision = assess_completeness(counts=ZERO_COUNTS)
    assert decision.state == STATE_COMPLETE
    assert decision.reason_code is None
    assert dict(decision.counts) == ZERO_COUNTS
    assert decision.publishes is True


def test_legal_nonzero_remote_still_hits_the_same_threshold_reason():
    decision = assess_completeness(
        counts={**ZERO_COUNTS, "remote_incomplete": 1}
    )
    assert decision.state == STATE_BLOCKED
    assert decision.reason_code == "REMOTE_INCOMPLETE_LIMIT_EXCEEDED"


def test_legal_exception_still_yields_complete_with_exceptions():
    decision = assess_completeness(
        counts={**ZERO_COUNTS, "missing_price_rows": 2},
        exception=_exception(record_count=2),
    )
    assert decision.state == STATE_COMPLETE_WITH_EXCEPTIONS
    assert decision.reason_code is None


# ---------------------------------------------------------------------------
# Already-persisted durable blocks (labelled compatibility path)
# ---------------------------------------------------------------------------


def _metrics_block(**overrides):
    block = {
        "schema_version": 1,
        "state": STATE_COMPLETE,
        "reason_code": None,
        "counts": dict(ZERO_COUNTS),
        "counts_snapshot_id": 1,
        "enforced": True,
        "mode": "enforce",
    }
    block.update(overrides)
    return {"completeness": block}


@pytest.mark.parametrize(
    "counts", list(_unproven_counts_payloads().values()),
    ids=list(_unproven_counts_payloads().keys()),
)
def test_durable_unproven_counts_never_decode_as_complete(counts):
    metrics = _metrics_block(counts=counts)
    decision = decision_from_metrics(metrics)
    assert decision is not None
    _assert_unproven(decision)


def test_durable_block_without_counts_key_never_decodes_as_complete():
    metrics = _metrics_block()
    metrics["completeness"].pop("counts")
    _assert_unproven(decision_from_metrics(metrics))


def test_assess_already_finalized_downgrades_unproven_complete_to_blocked():
    metrics = _metrics_block(counts={})
    decision = assess_already_finalized(metrics)
    _assert_unproven(decision)
    # The durable compatibility path is never COMPLETE, even though the stored
    # state claims COMPLETE.
    assert decision.state != STATE_COMPLETE


def test_durable_proven_counts_keep_their_recorded_state():
    decision = decision_from_metrics(_metrics_block())
    assert decision is not None
    assert decision.state == STATE_COMPLETE
    assert dict(decision.counts) == ZERO_COUNTS

    blocked = decision_from_metrics(
        _metrics_block(
            state=STATE_BLOCKED,
            reason_code="REMOTE_INCOMPLETE_LIMIT_EXCEEDED",
            counts={**ZERO_COUNTS, "remote_incomplete": 1},
        )
    )
    assert blocked is not None
    assert blocked.state == STATE_BLOCKED
    assert blocked.reason_code == "REMOTE_INCOMPLETE_LIMIT_EXCEEDED"


def test_durable_metrics_without_completeness_block_stay_legacy_unverified():
    # Pre-WP6 publications carry no completeness evidence at all: an explicit
    # legacy classification, never COMPLETE and never malformed-count BLOCKED.
    assert decision_from_metrics({"final_state": "COMPLETE"}) is None
    legacy = assess_already_finalized({"final_state": "COMPLETE"})
    assert legacy.state == STATE_COMPLETE_LEGACY_UNVERIFIED


# ---------------------------------------------------------------------------
# Store-level write invariant: new durable blocks must be proven
# ---------------------------------------------------------------------------


def test_validate_durable_completeness_rejects_unproven_new_block():
    with pytest.raises(ValueError, match="prove"):
        validate_durable_completeness(_metrics_block(counts={}))
    with pytest.raises(ValueError, match="prove"):
        validate_durable_completeness(_metrics_block(counts={**ZERO_COUNTS, "x": 1}))


def test_validate_durable_completeness_accepts_legal_and_legacy_shapes():
    validate_durable_completeness(_metrics_block())
    # No completeness block: pre-WP6 legacy publication, readable as before.
    validate_durable_completeness({"final_state": "COMPLETE"})


def test_legal_decisions_still_serialize_proven_counts():
    fragment = completeness_metrics(
        assess_completeness(counts=ZERO_COUNTS), frozen_snapshot_id=1
    )
    validate_durable_completeness(fragment)
    assert fragment["completeness"]["counts"] == ZERO_COUNTS

# ---------------------------------------------------------------------------
# Corrupted durable blocks: the read-only compatibility path must never crash
# ---------------------------------------------------------------------------


def test_durable_unproven_block_with_corrupt_siblings_never_raises():
    """Read-only status/dashboard projections must survive corrupted blocks.

    ``_unproven_durable_decision`` promises the unproven-count path never raises,
    but its sibling-field coercions (thresholds / unrecorded rows / snapshot id /
    schema version) used to raise ``ValueError``/``TypeError`` on corrupt durable
    data — crashing a read-only projection instead of failing closed.
    """
    corrupt_blocks = [
        {
            "state": STATE_COMPLETE,
            "counts": {"remote_incomplete": 0},
            "thresholds": {"max_remote_incomplete": "N/A"},
            "unrecorded_business_skip_rows": "N/A",
            "counts_snapshot_id": "abc",
            "schema_version": "not-an-int",
            "business_skips": "not-a-list",
        },
        {
            "state": STATE_COMPLETE,
            "counts": None,
            "thresholds": "not-a-mapping",
            "unrecorded_business_skip_rows": None,
            "counts_snapshot_id": object(),
            "schema_version": None,
            "business_skips": [object()],
        },
        {
            "state": STATE_BLOCKED,
            "counts": [],
            "thresholds": {"max_missing_price_rows": -1},
            "unrecorded_business_skip_rows": -2,
            "counts_snapshot_id": 3.5,
            "schema_version": 0,
            "business_skips": ({"reason_code": "X"},),
        },
    ]
    for block in corrupt_blocks:
        decision = decision_from_metrics({"completeness": block})
        assert decision is not None
        assert decision.state == STATE_BLOCKED
        assert decision.reason_code == UNPROVEN_REASON
        # No fabricated COMPLETE and no exception leaking into the projection.
        assert decision.publishes is False
