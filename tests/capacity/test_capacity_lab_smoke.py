"""Smoke tests for the WP10 offline capacity lab (new test directory).

These tests are *new files only*: they do not modify product code or any
existing test. They assert that the lab building blocks behave (production
shape generator invariants, a tiny end-to-end run, and the scenario registry),
so the root agent can validate the harness after code freeze with:

    E:\\Python314\\python.exe -B -m pytest tests/capacity -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_shape_generator_matches_production_distribution():
    from tools.capacity_lab.shape import generate

    shape = generate(1000)
    stats = shape.stats
    assert stats["rows"] == 1000
    assert 880 <= stats["avg_row_bytes"] <= 900, stats["avg_row_bytes"]
    assert stats["rows_per_joined_document"] == pytest.approx(14.7, abs=0.5)
    assert stats["duplicate_rows"] == 34
    assert stats["max_rows_in_one_document"] == 122
    assert len(stats["malls"]) == 16
    top5 = set(list(stats["mall_counts"])[:5])
    assert {"lxwl", "nbdeli", "comix", "zjmi", "xhgj"} <= set(stats["malls"])
    assert len(shape.customer_documents) >= stats["documents_joined"]
    assert shape.rows[0]["__crawl_mall_key"] in stats["malls"]


def test_small_capacity_run_completes_offline():
    from tools.capacity_lab.lab import CapacityRun

    result = CapacityRun(120, Path("unused"), keep_temp=False, day_cap_seconds=3600.0).execute()
    assert result.get("error") is None, result.get("error")
    assert result.get("complete") is True
    assert (result.get("shape") or {}).get("rows") == 120
    assert (result.get("artifact") or {}).get("identity_order_match") is True
    assert result.get("virtual_seconds", 0) > 0
    assert result.get("real_seconds", 0) < 120


def test_scenario_registry_has_eighteen_entries():
    from tools.capacity_lab.scenarios import SCENARIOS

    assert len(SCENARIOS) == 18
    assert "01_snapshot_drift" in SCENARIOS
    assert "18_concurrency_race" in SCENARIOS
