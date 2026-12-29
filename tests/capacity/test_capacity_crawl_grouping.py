"""Crawler task-shape contracts for the capacity lab.

Production groups batch URL requests by ``(mall_key, mall_source_id,
mall_name)`` and slices each group into jobs of at most 100 URLs.  The old
lab grouped by ``mall_key`` only, which merged source identities and produced
the wrong submit/harvest counts.  The 2026-12-04 frozen snapshot needs 74
tasks for 6,671 crawl-required rows; 318 is the whole-day cumulative job
count, not a single-snapshot ratio.
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 2026-12-04 frozen snapshot 38: crawl-required rows with an extLink, grouped
# by the production 3-key.  Source: read-only copy of the production state DB,
# snapshot_members + audit_items.  Total = 6,671 rows = 74 tasks at 100/slice.
PRODUCTION_GROUPS = (
    ("lxwl", "34", "领先未来", 887),
    ("nbdeli", "19", "得力商城", 886),
    ("comix", "29", "齐心商城", 848),
    ("zjmi", "40", "浙江物产", 829),
    ("xhgj", "31", "咸亨国际", 626),
    ("lxwlmall", "83", "领先未来新商城", 464),
    ("qstbg", "42", "企事通", 382),
    ("tima", "39", "浙江宏伟", 350),
    ("xfs", "20", "鑫方盛商城", 340),
    ("guangbo", "45", "广博", 332),
    ("zkh", "18", "震坤行商城", 294),
    ("colipu", "6", "科力普商城", 154),
    ("haoxiny", "35", "云中鹤", 136),
    ("ehsy", "7", "西域商城", 92),
    ("mymro", "9", "固安捷商城", 44),
    ("ofs", "1", "欧菲斯办公用品", 7),
)


def _row(mall_key: str, source_id: str, shop_name: str, index: int) -> dict:
    return {
        "__crawl_backend_version": "batch-url-v1",
        "__crawl_mall_key": mall_key,
        "__crawl_mall_source_id": source_id,
        "__crawl_required": True,
        "extLink": f"https://example.invalid/{mall_key}/{index}",
        "shopName": shop_name,
        "skuId": str(100000 + index),
        "vCommodityId": str(740000000000000000 + index),
    }


def _harness(rows):
    from tools.capacity_lab.clock import VirtualClock
    from tools.capacity_lab.doubles import BoundaryHarness
    from tools.capacity_lab.metrics import Metrics
    from tools.capacity_lab.shape import Shape

    shape = Shape(
        rows=list(rows),
        customer_documents=[],
        documents=[],
        malls=sorted({str(row["__crawl_mall_key"]) for row in rows}),
        duplicate_rows=0,
    )
    return BoundaryHarness(shape, VirtualClock(), Metrics())


def test_same_mall_key_with_different_source_identity_is_not_merged():
    rows = [
        _row("lxwl", "34", "领先未来", 1),
        _row("lxwl", "99", "领先未来二店", 2),
        _row("lxwl", "34", "领先未来", 3),
    ]
    plans = _harness(rows).plan_crawl([{"row": row} for row in rows], timeout=60)
    assert len(plans) == 2
    by_source = {plan.payload_json["mall_source_id"]: plan for plan in plans}
    assert set(by_source) == {"34", "99"}
    assert len(by_source["34"].members) == 2
    assert len(by_source["99"].members) == 1
    assert by_source["34"].task_name != by_source["99"].task_name
    assert by_source["34"].payload_json["mall_name"] == "领先未来"
    assert by_source["99"].payload_json["mall_name"] == "领先未来二店"


def test_each_group_is_sliced_at_one_hundred_urls():
    rows = [_row("lxwl", "34", "领先未来", index) for index in range(101)]
    plans = _harness(rows).plan_crawl([{"row": row} for row in rows], timeout=60)
    assert len(plans) == 2
    assert sorted(len(plan.members) for plan in plans) == [1, 100]
    assert all(len(plan.members) <= 100 for plan in plans)


def test_production_snapshot_shape_needs_74_tasks_not_318_or_470():
    rows = []
    index = 0
    for mall_key, source_id, shop_name, count in PRODUCTION_GROUPS:
        for _ in range(count):
            rows.append(_row(mall_key, source_id, shop_name, index))
            index += 1
    harness = _harness(rows)
    plans = harness.plan_crawl([{"row": row} for row in rows], timeout=60)
    assert len(rows) == 6671
    assert len(plans) == 74
    assert max(len(plan.members) for plan in plans) <= 100
    assert sum(len(plan.members) for plan in plans) == 6671


def test_generated_rows_carry_source_identity_and_split_on_source_change():
    from tools.capacity_lab.shape import generate

    shape = generate(80)
    rows = [dict(row) for row in shape.rows[:4]]
    base = rows[0]
    for index, row in enumerate(rows):
        # Force one mall_key with two source identities; the generator rows
        # already carry __crawl_mall_source_id/shopName, so the scheduler must
        # split them instead of silently merging.
        row["__crawl_mall_key"] = base["__crawl_mall_key"]
        row["shopName"] = base["shopName"]
        row["__crawl_mall_source_id"] = "34" if index < 2 else "99"
        row["extLink"] = f"https://example.invalid/source-split/{index}"
    plans = _harness(rows).plan_crawl([{"row": row} for row in rows], timeout=60)
    assert len(plans) == 2
    assert {plan.payload_json["mall_source_id"] for plan in plans} == {"34", "99"}
    assert all(plan.payload_json["mall"] == base["__crawl_mall_key"] for plan in plans)


def test_shape_generator_uses_the_measured_final_snapshot_malls():
    from tools.capacity_lab.shape import generate

    shape = generate(1000)
    assert len(shape.stats["malls"]) == 16
    assert {
        "lxwl",
        "nbdeli",
        "comix",
        "zjmi",
        "xhgj",
        "qstbg",
        "tima",
        "xfs",
        "guangbo",
        "zkh",
        "ehsy",
    } <= set(shape.stats["malls"])
