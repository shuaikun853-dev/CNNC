"""D/F1 pure customer growth-watch contract (Asia/Shanghai 17:00-18:00)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services.customer_growth_watch import evaluate_customer_growth_watch


SH = ZoneInfo("Asia/Shanghai")
DAY = "2026-12-21"


def _dt(hour_minute: str, day: str = DAY):
    suffix = "" if hour_minute.count(":") == 2 else ":00"
    return datetime.fromisoformat(f"{day}T{hour_minute}{suffix}+08:00")


def _observation(count, at, *, digest="d" * 64, source="incremental-runtime", **overrides):
    evidence = {
        "source_label": source,
        "customer_count": count,
        "customer_observed_at": at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "customer_content_digest": digest,
        "snapshot_observation_provable": True,
        "unverifiable_total": True,
        "consistency_basis": "count+page_payload_digest+boundary_overlap",
        "pages": [
            {
                "side": "customer",
                "page": 1,
                "row_count": count,
                "count": count,
                "payload_digest": "p" * 64,
            }
        ],
    }
    evidence.update(overrides)
    return {
        "observed_at": at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "evidence": evidence,
    }


def _eval(observations, now, *, day=DAY, **kwargs):
    return evaluate_customer_growth_watch(
        observations, business_date=day, now=now, **kwargs
    )


def test_1650_high_then_1705_flat_is_stalled_without_1700_reset():
    observations = [
        _observation(10, _dt("16:40")),
        _observation(12, _dt("16:50")),
        _observation(12, _dt("17:05")),
    ]
    result = _eval(observations, _dt("17:06"))
    assert result["state"] == "STALLED"
    assert result["confirmed_seconds"] == 900
    assert result["customer_count"] == 12
    assert result["baseline_count"] == 10
    assert result["baseline_at"] == _dt("16:40").astimezone(timezone.utc).isoformat()
    assert result["last_new_high_at"] == _dt("16:50").astimezone(timezone.utc).isoformat()
    assert result["last_increase_at"] == result["last_new_high_at"]


def test_1712_high_1724_flat_1727_clock_only_is_720_seconds_then_new_flat_is_stalled():
    observations = [
        _observation(100, _dt("17:00")),
        _observation(101, _dt("17:12")),
        _observation(101, _dt("17:24")),
    ]
    before_new_sample = _eval(observations, _dt("17:27"))
    assert before_new_sample["state"] == "NORMAL"
    assert before_new_sample["confirmed_seconds"] == 720
    assert before_new_sample["latest_observed_at"] == _dt("17:24").astimezone(timezone.utc).isoformat()
    assert before_new_sample["age_seconds"] == 180
    after_new_sample = _eval(
        observations + [_observation(101, _dt("17:27"))], _dt("17:27")
    )
    assert after_new_sample["state"] == "STALLED"
    assert after_new_sample["confirmed_seconds"] == 900
    assert "17:27" in after_new_sample["text"]
    assert "15 分钟未观察到客户数新高" in after_new_sample["text"]


def test_observation_expires_strictly_after_600_seconds():
    observations = [_observation(50, _dt("17:12")), _observation(50, _dt("17:24"))]
    at_600 = _eval(observations, _dt("17:34"))
    assert at_600["state"] == "NORMAL"
    assert at_600["age_seconds"] == 600
    assert at_600["stale"] is False
    at_601 = _eval(observations, datetime.fromisoformat("2026-12-21T17:34:01+08:00"))
    assert at_601["state"] == "UNKNOWN"
    assert at_601["reason_code"] == "LATEST_OBSERVATION_STALE"
    assert at_601["customer_count"] == 50
    assert at_601["latest_observed_at"] == _dt("17:24").astimezone(timezone.utc).isoformat()


def test_decrease_back_to_old_high_does_not_reset_or_make_new_high():
    observations = [
        _observation(100, _dt("17:00")),
        _observation(98, _dt("17:05")),
        _observation(100, _dt("17:10")),
        _observation(101, _dt("17:15")),
    ]
    result = _eval(observations, _dt("17:15"))
    assert result["last_new_high_at"] == _dt("17:15").astimezone(timezone.utc).isoformat()
    assert result["last_increase_at"] == _dt("17:15").astimezone(timezone.utc).isoformat()
    assert result["confirmed_seconds"] == 0
    # Strict new high resets; returning to 100 is not an increase.
    flat = observations + [_observation(100, _dt("17:30"))]
    later = _eval(flat, _dt("17:30"))
    assert later["high_water_count"] == 101
    assert later["confirmed_seconds"] == 900
    assert later["state"] == "STALLED"


def test_baseline_is_distinct_from_actual_increase():
    observations = [_observation(7, _dt("17:05")), _observation(7, _dt("17:20"))]
    result = _eval(observations, _dt("17:20"))
    assert result["baseline_count"] == 7 and result["baseline_at"]
    assert result["last_increase_at"] is None
    assert result["last_new_high_at"] == _dt("17:05").astimezone(timezone.utc).isoformat()
    assert result["state"] == "STALLED"
    assert result["confirmed_seconds"] == 900


def test_outside_window_is_neutral_even_with_stalled_data():
    observations = [_observation(20, _dt("17:12")), _observation(20, _dt("17:57"))]
    before = _eval(observations, _dt("17:59:59"))
    assert before["state"] == "STALLED"
    at_18 = _eval(observations, _dt("18:00"))
    assert at_18["state"] == "OUTSIDE"
    assert at_18["window"] == "OUTSIDE"
    assert at_18["stale"] is False
    morning = _eval(observations, _dt("08:00"))
    assert morning["state"] == "OUTSIDE"


def test_invalid_evidence_never_produces_false_normal_or_zero():
    now = _dt("17:27")
    bad_inputs = [
        [_observation(True, _dt("17:24"))],
        [_observation(-1, _dt("17:24"))],
        [_observation(10, _dt("17:24"), customer_observed_at="2026-12-21T17:24:00")],
        [_observation(10, _dt("17:24"), source="unknown-scraper")],
        [_observation(10, _dt("17:24"), snapshot_observation_provable=False)],
        [_observation(10, _dt("17:24"), snapshot_observation_provable="true")],
        [_observation(10, _dt("17:24"), customer_content_digest="")],
        [_observation(10, _dt("17:24"), pages=[])],
    ]
    for observations in bad_inputs:
        result = _eval(observations, now)
        assert result["state"] == "UNKNOWN"
        assert result["customer_count"] is None
        assert result["reason_code"] in {
            "NO_TRUSTED_OBSERVATION", "LATEST_OBSERVATION_STALE"
        }
    historical = [_observation(10, _dt("17:24", day="2026-12-20"), customer_observed_at="2026-12-20T09:24:00+00:00")]
    historical[0]["observed_at"] = "2026-12-20T09:24:00+00:00"
    assert _eval(historical, now)["state"] == "UNKNOWN"
    read_failure = _eval([], now, read_error="DatabaseError")
    assert read_failure["state"] == "UNKNOWN"
    assert read_failure["reason_code"] == "OBSERVATION_READ_FAILED"
    assert _eval([], now, collection_failed=True)["state"] == "UNKNOWN"


def test_future_observations_are_ignored_and_late_samples_resort_and_recompute():
    observed = [
        _observation(10, _dt("17:00")),
        _observation(11, _dt("17:12")),
        _observation(11, _dt("17:24")),
    ]
    result = _eval(
        list(reversed(observed)) + [_observation(11, _dt("17:29"))], _dt("17:27")
    )
    assert result["excluded_future"] == 1
    assert result["state"] == "NORMAL" and result["confirmed_seconds"] == 720
    # Late sample at 17:27 with strict new high arrives after it happened.
    late = observed + [_observation(12, _dt("17:27"))]
    recomputed = _eval(list(reversed(late)), _dt("17:28"))
    assert recomputed["state"] == "NORMAL"
    # The late 17:27 sample is itself the new high, so confirmed duration is
    # latest observation (17:27) minus the timer anchor (17:27) == 0.  The
    # browser/request clock alone never advances this confirmed duration.
    assert recomputed["confirmed_seconds"] == 0
    immediate = _eval(list(reversed(late)), _dt("17:27"))
    assert immediate["confirmed_seconds"] == 0
    assert recomputed["last_new_high_at"] == _dt("17:27").astimezone(timezone.utc).isoformat()


def test_same_observation_duplicates_dedupe_but_same_time_conflict_is_unknown():
    at = _dt("17:24")
    dup = _observation(10, at)
    result = _eval([_observation(9, _dt("17:12")), dup, dict(dup)], _dt("17:25"))
    assert result["trusted_observation_count"] == 2
    assert result["state"] == "NORMAL"
    conflict = [_observation(10, at), _observation(11, at)]
    result = _eval(conflict, _dt("17:25"))
    assert result["state"] == "UNKNOWN"
    assert result["reason_code"] == "SAME_TIME_EVIDENCE_CONFLICT"


def test_collection_failure_preserves_last_trusted_values_as_history_only():
    obs = [_observation(10, _dt("17:12")), _observation(11, _dt("17:24"))]
    result = _eval(obs, _dt("17:27"), collection_failed=True)
    assert result["state"] == "UNKNOWN"
    assert result["reason_code"] == "LATEST_COLLECTION_FAILED"
    assert result["customer_count"] == 11
    assert result["latest_observed_at"] == _dt("17:24").astimezone(timezone.utc).isoformat()
    assert result["stale"] is False


def test_latest_invalid_observation_cancels_warning_and_off_hours_keep_count():
    data = [_observation(10, _dt("17:00")), _observation(10, _dt("17:15"))]
    assert _eval(data, _dt("18:01"))["customer_count"] == 10
    data.append(_observation(15, _dt("17:16"), partial=True))
    view = _eval(data, _dt("17:17"))
    assert view["state"] == "UNKNOWN" and view["customer_count"] == 10


@pytest.mark.parametrize(
    "defect",
    [
        {"partial": True},
        {"failed": True},
        {"snapshot_observation_provable": False},
        {"complete": False},
    ],
)
def test_newer_partial_or_failed_sample_is_unknown_and_keeps_last_trusted_as_history(
    defect,
):
    observations = [
        _observation(10, _dt("17:00")),
        _observation(10, _dt("17:15")),
        _observation(15, _dt("17:24"), **defect),
    ]
    view = _eval(observations, _dt("17:25"))
    assert view["state"] == "UNKNOWN"
    assert view["reason_code"] == "LATEST_COLLECTION_FAILED"
    assert view["customer_count"] == 10
    assert view["latest_observed_at"] == _dt("17:15").astimezone(timezone.utc).isoformat()


@pytest.mark.parametrize("defect", ["duplicate_page_number", "missing_first_page"])
def test_newer_bad_pagination_cannot_become_trusted_window_evidence(defect):
    newer = _observation(10, _dt("17:24"))
    if defect == "duplicate_page_number":
        newer["evidence"]["pages"] = [
            {"side": "customer", "page": 1, "row_count": 5, "count": 10, "payload_digest": "p" * 64},
            {"side": "customer", "page": 1, "row_count": 5, "count": 10, "payload_digest": "q" * 64},
        ]
    else:
        newer["evidence"]["pages"] = [
            {"side": "customer", "page": 2, "row_count": 10, "count": 10, "payload_digest": "p" * 64},
        ]
    observations = [_observation(10, _dt("17:00")), _observation(10, _dt("17:15")), newer]
    view = _eval(observations, _dt("17:25"))
    assert view["state"] == "UNKNOWN"
    assert view["reason_code"] == "LATEST_COLLECTION_FAILED"
    assert view["customer_count"] == 10
    assert view["latest_observed_at"] == _dt("17:15").astimezone(timezone.utc).isoformat()


def test_off_hours_keeps_last_trusted_count_and_time_even_with_newer_bad_sample():
    observations = [
        _observation(10, _dt("17:00")),
        _observation(12, _dt("17:24")),
        _observation(15, _dt("17:30"), partial=True),
        _observation(15, _dt("17:31"), failed=True),
    ]
    view = _eval(observations, _dt("18:01"))
    assert view["state"] == "OUTSIDE"
    assert view["customer_count"] == 12
    assert view["latest_observed_at"] == _dt("17:24").astimezone(timezone.utc).isoformat()
    assert view["age_seconds"] == 37 * 60
