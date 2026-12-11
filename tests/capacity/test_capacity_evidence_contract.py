"""Contracts that keep the capacity lab honest about what it measures.

History (Issue #55).  An earlier contract test in this file *required* the lab to
run a single engine worker while reporting C=12 "aggregate throughput", and
required C=256 to be excluded as an "unverified sensitivity".  That encoded a
projection as if it were a measurement: because the lab charges ``L / C`` of
virtual time per call, any C can be demonstrated and none can be falsified.

The current contract therefore separates two things and pins both:

* the **code ceiling** is 256 (the deployed production value, restored), and a
  policy/config may never exceed it;
* the **offline lab** is a scheduling projection that must never claim to be a
  parallel measurement, and a projection run can never be reported as
  candidate-ready;
* **real** concurrency evidence comes from
  ``tools/capacity_lab/real_concurrency.py``, which runs actual worker threads
  against a loopback provider and measures the in-flight count the provider saw.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_code_ceiling_is_the_restored_production_value():
    from app.services.same_product_match_policy import MAX_CONCURRENCY

    assert MAX_CONCURRENCY == 256


def test_same_product_policy_direct_construction_cannot_exceed_the_ceiling():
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

    policy = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        selected=True,
        max_concurrency=MAX_CONCURRENCY,
        model_name="offline-model",
    )
    assert policy.max_concurrency == MAX_CONCURRENCY


def test_build_binary_policy_cannot_bypass_the_ceiling():
    from app.services.same_product_match_policy import MAX_CONCURRENCY, SameProductPolicyError
    from tools.capacity_lab.doubles import build_binary_policy

    with pytest.raises(SameProductPolicyError):
        build_binary_policy(max_concurrency=MAX_CONCURRENCY + 1)

    policy = build_binary_policy(max_concurrency=MAX_CONCURRENCY)
    assert policy is not None
    assert policy.max_concurrency == MAX_CONCURRENCY


def test_latency_profile_defaults_to_the_ceiling_and_is_labelled_a_projection():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from tools.capacity_lab.doubles import LatencyProfile

    profile = LatencyProfile()
    assert profile.model_concurrency == MAX_CONCURRENCY
    assert profile.model_timing_mode == "aggregate_throughput_projection"
    assert profile.unverified_sensitivity is False


def test_latency_profile_rejects_above_the_ceiling():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from tools.capacity_lab.doubles import LatencyProfile

    with pytest.raises(ValueError):
        LatencyProfile(model_concurrency=MAX_CONCURRENCY + 1)


def test_formal_profiles_use_the_ceiling():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from tools.capacity_lab.run_capacity import _profiles

    profiles = _profiles()
    for name in ("conservative", "optimistic", "ceiling-256"):
        assert profiles[name].model_concurrency == MAX_CONCURRENCY
        assert profiles[name].unverified_sensitivity is False


def test_tick_config_separates_engine_workers_from_the_throughput_assumption():
    from app.services.same_product_match_policy import MAX_CONCURRENCY
    from app.workflows.incremental_price_audit import _config_for_policy
    from tools.capacity_lab.clock import VirtualClock
    from tools.capacity_lab.doubles import LatencyProfile, build_binary_policy
    from tools.capacity_lab.lab import _tick_config

    clock = VirtualClock()
    profile = LatencyProfile()
    policy = build_binary_policy(max_concurrency=MAX_CONCURRENCY)
    config = _tick_config(clock, policy, profile)

    # The projection books aggregate throughput in the latency accounting, so
    # the engine is deliberately serial; the policy still carries the ceiling.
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
    assert model["throughput_concurrency"] == 256
    assert model["policy_max_concurrency"] == 256
    assert model["engine_worker_limit"] == 1
    assert model["effective_engine_workers"] == 1
    assert model["timing_mode"] == "aggregate_throughput_projection"
    assert model["hard_ceiling"] == 256
    # A projection is never a parallel measurement.
    assert model["is_real_parallel_measurement"] is False


def test_a_projection_run_is_never_reported_as_candidate_ready():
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
    verdict = _verdict(results, [], "conservative", unverified_sensitivity=False)
    # The "no authorized Provider measurement" reason is unconditional.
    assert verdict["verdict"] == "NOT_READY"
    assert any("never measured" in reason for reason in verdict["reasons"])


def test_real_concurrency_probe_refuses_a_non_loopback_provider():
    from tools.capacity_lab.real_concurrency import RealConcurrencyError, _require_loopback

    _require_loopback("http://127.0.0.1:8080/v1/chat")
    with pytest.raises(RealConcurrencyError):
        _require_loopback("https://api.example-provider.com/v1/chat")
