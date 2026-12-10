"""Contracts that keep the capacity lab inside production's model bounds.

These are the regression tests for the P0 capacity-evidence defect:
the lab used to charge model latency as ``L / 256`` while the product code
hard ceiling is 12 (and the engine was actually running 12 workers), so the
same call was counted with two different concurrency models.  The lab must:

* default to the production hard ceiling (12);
* never build a policy above it, even by direct dataclass construction;
* separate the real engine worker count from the aggregate throughput
  assumption, and label the latter as a projection, not a parallel measurement;
* keep C=256 only as an explicitly unverified historical sensitivity.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_same_product_policy_direct_construction_cannot_exceed_hard_ceiling():
    from app.services.same_product_match_policy import (
        BINARY_POLICY_VERSION,
        MAX_CONCURRENCY,
        SameProductPolicy,
        SameProductPolicyError,
    )

    with pytest.raises(SameProductPolicyError):
        SameProductPolicy(
            policy_version=BINARY_POLICY_VERSION,
            selected=True,
            max_concurrency=MAX_CONCURRENCY + 1,
            model_name="offline-model",
        )

    # The production bound itself is still constructible (the lab needs it).
    policy = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        selected=True,
        max_concurrency=MAX_CONCURRENCY,
        model_name="offline-model",
    )
    assert policy.max_concurrency == MAX_CONCURRENCY


def test_build_binary_policy_cannot_bypass_hard_ceiling():
    from app.services.same_product_match_policy import MAX_CONCURRENCY, SameProductPolicyError
    from tools.capacity_lab.doubles import build_binary_policy

    with pytest.raises(SameProductPolicyError):
        build_binary_policy(max_concurrency=MAX_CONCURRENCY + 1)

    policy = build_binary_policy(max_concurrency=MAX_CONCURRENCY)
    assert policy is not None
    assert policy.max_concurrency == MAX_CONCURRENCY


def test_latency_profile_defaults_to_production_hard_ceiling():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from tools.capacity_lab.doubles import LatencyProfile

    profile = LatencyProfile()
    assert profile.model_concurrency == MAX_CONCURRENCY
    assert profile.model_timing_mode == "aggregate_throughput_projection"
    assert profile.unverified_sensitivity is False


def test_latency_profile_rejects_unmarked_c256():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from tools.capacity_lab.doubles import LatencyProfile

    with pytest.raises(ValueError):
        LatencyProfile(model_concurrency=MAX_CONCURRENCY + 1)

    marked = LatencyProfile(
        model_concurrency=256,
        unverified_sensitivity=True,
        label="historical C=256 sensitivity (unverified)",
    )
    assert marked.unverified_sensitivity is True


def test_formal_profiles_are_the_c12_candidate_configuration():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from tools.capacity_lab.run_capacity import _profiles

    profiles = _profiles()
    for name in ("conservative", "optimistic"):
        assert profiles[name].model_concurrency == MAX_CONCURRENCY
        assert profiles[name].unverified_sensitivity is False
    sensitivity = profiles["c256-sensitivity"]
    assert sensitivity.model_concurrency == 256
    assert sensitivity.unverified_sensitivity is True


def test_tick_config_separates_engine_workers_from_throughput_assumption():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from app.workflows.incremental_price_audit import _config_for_policy
    from tools.capacity_lab.clock import VirtualClock
    from tools.capacity_lab.doubles import LatencyProfile, build_binary_policy
    from tools.capacity_lab.lab import _tick_config

    clock = VirtualClock()
    profile = LatencyProfile()
    policy = build_binary_policy(max_concurrency=MAX_CONCURRENCY)
    config = _tick_config(clock, policy, profile)

    # The policy carries the production bound; the engine is deliberately
    # serial because the virtual clock books aggregate throughput, not 12
    # real concurrent requests.
    assert config.matching_policy.max_concurrency == MAX_CONCURRENCY
    assert config.model_worker_limit == 1
    effective = _config_for_policy(config, policy)
    assert effective.model_max_concurrency == 1
    assert effective.model_worker_limit == 1


def test_capacity_result_records_the_effective_model_configuration(tmp_path):
    from tools.capacity_lab.lab import CapacityRun

    result = CapacityRun(60, tmp_path, keep_temp=False, day_cap_seconds=3600.0).execute()
    assert result.get("error") is None, result.get("error")
    model = result["capacity_model"]
    assert model["throughput_concurrency"] == 12
    assert model["policy_max_concurrency"] == 12
    assert model["engine_worker_limit"] == 1
    assert model["effective_engine_workers"] == 1
    assert model["timing_mode"] == "aggregate_throughput_projection"
    assert model["configuration_class"] == "candidate"
    assert model["hard_ceiling"] == 12


def test_c256_sensitivity_verdict_is_never_presented_as_candidate_ready():
    from tools.capacity_lab.run_capacity import _verdict

    results = [
        {
            "rows": 10000,
            "complete": True,
            "complete_in_first_40min": True,
            "rows_published_in_first_40min": 10000,
            "artifact": {"identity_order_match": True},
        }
    ]
    verdict = _verdict(
        results,
        [],
        "c256-sensitivity",
        unverified_sensitivity=True,
    )
    assert verdict["verdict"] == "NOT_VERIFIED_SENSITIVITY"
    assert verdict["candidate_configuration"] is False
    assert any("sensitivity" in reason.lower() for reason in verdict["reasons"])
