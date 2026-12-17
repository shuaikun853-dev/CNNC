"""MODEL hot path: fuse lease renewal into the claim transaction.

The MODEL batch size is 1 in production.  Before this change each model batch
paid three SQLite write transactions on the lease-owning thread:
claim -> renew_lease -> complete.  Extending the lease inside the claim
transaction removes one fsync commit per batch while keeping the exact lease
owner/generation/expiry validation and making expiry monotonic (max) semantics
unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.services.daily_audit_store import DailyAuditStore, StaleLease

BUSINESS_DATE = "2026-12-17"


def _seed(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "lease-fusion-test", 30)
    member = store.ingest_snapshot(
        token,
        [
            {
                "vCommodityId": "doc-1",
                "skuId": "sku-1",
                "extLink": "https://example.invalid/p/1",
                "price": "1.00",
            }
        ],
    )["members"][0]
    work = store.ensure_stage_work(
        token, int(member["audit_item_id"]), "MODEL", "model-fingerprint-1"
    )
    return store, token, work


def test_claim_batch_extends_the_lease_in_the_same_transaction(tmp_path):
    store, token, work = _seed(tmp_path)
    before = store.get_run(BUSINESS_DATE)["lease_expires_at"]
    claimed = store.claim_stage_work_batch(
        token,
        [int(work["id"])],
        max_attempts=3,
        max_elapsed_seconds=300,
        renew_lease_ttl=3600,
    )
    assert [int(row["id"]) for row in claimed] == [int(work["id"])]
    assert claimed[0]["state"] == "CLAIMED"
    assert int(claimed[0]["attempts"]) == 1
    after = store.get_run(BUSINESS_DATE)["lease_expires_at"]
    assert after > before
    assert (datetime.fromisoformat(after) - datetime.now(UTC)).total_seconds() > 3000


def test_claim_batch_without_renew_ttl_keeps_the_existing_expiry(tmp_path):
    store, token, work = _seed(tmp_path)
    before = store.get_run(BUSINESS_DATE)["lease_expires_at"]
    claimed = store.claim_stage_work_batch(
        token,
        [int(work["id"])],
        max_attempts=3,
        max_elapsed_seconds=300,
    )
    assert len(claimed) == 1
    assert store.get_run(BUSINESS_DATE)["lease_expires_at"] == before


def test_claim_batch_with_renew_ttl_rejects_an_expired_lease_atomically(tmp_path):
    store, token, work = _seed(tmp_path)
    store.force_lease_expiry_for_test(BUSINESS_DATE)
    with pytest.raises(StaleLease):
        store.claim_stage_work_batch(
            token,
            [int(work["id"])],
            max_attempts=3,
            max_elapsed_seconds=300,
            renew_lease_ttl=3600,
        )
    assert store.get_stage_work(int(work["id"]))["state"] == "PENDING"
    assert int(store.get_stage_work(int(work["id"]))["attempts"]) == 0
    assert (
        store.get_run(BUSINESS_DATE)["lease_expires_at"]
        == "1970-01-01T00:00:00+00:00"
    )


def test_claim_batch_renew_ttl_never_shortens_an_existing_expiry(tmp_path):
    store, token, work = _seed(tmp_path)
    before = store.get_run(BUSINESS_DATE)["lease_expires_at"]
    store.claim_stage_work_batch(
        token,
        [int(work["id"])],
        max_attempts=3,
        max_elapsed_seconds=300,
        renew_lease_ttl=1,
    )
    assert store.get_run(BUSINESS_DATE)["lease_expires_at"] >= before


def test_model_stage_batches_fuse_lease_renewal_into_claims(tmp_path):
    """The real MODEL stage hot path must not issue a separate renew per batch."""
    import time

    from app.services.daily_audit_store import DailyAuditStore
    from app.workflows.incremental_price_audit import (
        TickBudget,
        TickConfig,
        _stage_model_batches,
    )

    store = DailyAuditStore(tmp_path / "state.sqlite")
    store.ensure_run("2026-08-11")
    token = store.acquire_lease("2026-08-11", "renew-fusion", 300)
    rows = [
        {
            "vCommodityId": f"doc-{index}",
            "documentId": f"doc-{index}",
            "skuId": f"sku-{index}",
            "extLink": "",
            "fourCategoryId": "cat",
            "list_reference_price": "10",
            "queryStr": f"标准商品标题第{index}号",
            "skuName": f"候选商品标题第{index}号",
            "__crawl_required": False,
        }
        for index in range(12)
    ]
    ingested = store.ingest_snapshot(
        token,
        rows,
        "2026-08-11T10:01:00+00:00",
        source_fingerprints=[f"source-{row['vCommodityId']}" for row in rows],
        customer_fingerprints=[f"customer-{row['vCommodityId']}" for row in rows],
        headers=["vCommodityId"],
    )
    items = store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))
    calls = {"claim": 0, "renew": 0, "complete": 0}
    original_claim = store.claim_stage_work_batch
    original_renew = store.renew_lease
    original_complete = store.complete_stage_work_batch

    def counting_claim(*args, **kwargs):
        calls["claim"] += 1
        return original_claim(*args, **kwargs)

    def counting_renew(*args, **kwargs):
        calls["renew"] += 1
        return original_renew(*args, **kwargs)

    def counting_complete(*args, **kwargs):
        calls["complete"] += 1
        return original_complete(*args, **kwargs)

    store.claim_stage_work_batch = counting_claim
    store.renew_lease = counting_renew
    store.complete_stage_work_batch = counting_complete
    config = TickConfig(
        business_date="2026-08-11",
        runtime_budget_seconds=300,
        heavy_work_reserve_seconds=30,
        lease_ttl_seconds=900,
        external_timeout_seconds=60,
        model_batch_size=1,
        model_max_concurrency=3,
        cutoff_at=datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
    )
    budget = TickBudget(time.monotonic(), 300, 30, time.monotonic)
    counters: dict[str, int] = {}
    _stage_model_batches(
        store,
        token,
        items,
        config,
        lambda batch, timeout: {
            index: {"match_result": "SAME"} for index, _row in enumerate(batch)
        },
        budget,
        counters,
    )

    works = store.list_stage_work(token, stage="MODEL")
    assert len(works) == 12
    assert all(work["state"] == "SUCCESS" for work in works)
    assert calls["claim"] > 0 and calls["complete"] > 0
    assert calls["renew"] == 0, calls
