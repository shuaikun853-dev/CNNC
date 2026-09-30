"""Staples terminal success must produce cache evidence consumable by STEP3."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.crawl_url_identity import (
    SKU_STATUS_CONFIRMED,
    SKU_STATUS_URL_PARSED_UNVERIFIED,
)
from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry
from app.services.customer_prewarm_store import (
    CACHE_STATUS_CACHE_HIT,
    CACHE_STATUS_PENDING_PREWARM,
    CACHE_STATUS_STAPLES_PENDING,
    CustomerPrewarmStore,
)
from app.services.shared_crawl_cache import PRODUCER_STAPLES_LOCAL, SharedCrawlCache
from app.services.staples_prewarm import (
    STAPLES_CACHE_MALL_KEY,
    STAPLES_JOB_STATE_LOCAL_SUCCESS_CACHE_PENDING,
    STAPLES_JOB_STATE_SUCCESS,
    STAPLES_OUTCOME_SUCCESS,
    STAPLES_PREWARM_SOURCE,
    StaplesCrawlOutcome,
    StaplesPrewarmStore,
    run_staples_prewarm,
)
from app.services.step3_prewarm_cache import apply_cached_customer_results


T0 = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)
URL = "https://www.stbchina.cn/item.html?itemId=1001358701037447"
PAGE_SKU = "PAGE-SKU-1001"
INCOMPLETE_FIELDS = [
    pytest.param({"sku_status": SKU_STATUS_URL_PARSED_UNVERIFIED}, id="url-only-sku"),
    pytest.param({"title": None}, id="missing-title"),
    pytest.param({"price": float("nan")}, id="nan-price"),
    pytest.param({"price": float("inf")}, id="infinite-price"),
    pytest.param({"price": float("-inf")}, id="negative-infinite-price"),
]


class FakeCrawler:
    def __init__(self, outcome=None):
        self.outcome = outcome
        self.calls = []

    def crawl(self, requests):
        self.calls.append([dict(request) for request in requests])
        if self.outcome is None:
            raise AssertionError("This pass must not invoke the crawler")
        return {request["original_url"]: self.outcome for request in requests}


@pytest.fixture
def stack(tmp_path):
    db_path = tmp_path / "prewarm.sqlite3"
    cache_path = tmp_path / "cache.sqlite3"
    return SimpleNamespace(
        prewarm=CustomerPrewarmStore(db_path),
        staples=StaplesPrewarmStore(db_path),
        shared=SharedCrawlCache(cache_path),
        cache_path=cache_path,
        work_dir=tmp_path / "work",
    )


def seed_candidate(stack, cache_status=CACHE_STATUS_STAPLES_PENDING):
    candidate = stack.prewarm.upsert_link("D-COMPLETENESS", URL, mall=STAPLES_CACHE_MALL_KEY)["candidate"]
    candidate_id = int(candidate["id"])
    stack.prewarm.record_candidate_result(candidate_id, cache_status=CACHE_STATUS_PENDING_PREWARM)
    if cache_status != CACHE_STATUS_PENDING_PREWARM:
        stack.prewarm.record_candidate_result(candidate_id, cache_status=cache_status)
    return candidate_id


def success_fields(overrides=None):
    fields = {
        "real_sku_id": PAGE_SKU,
        "sku_status": SKU_STATUS_CONFIRMED,
        "title": "Verified Staples product",
        "price": 12.5,
        "comment_count": 0,
    }
    fields.update(overrides or {})
    return fields


def run_pass(stack, crawler, *, now=T0, max_jobs=1):
    return run_staples_prewarm(
        prewarm_store=stack.prewarm,
        shared_cache=stack.shared,
        staples_store=stack.staples,
        crawler=crawler,
        work_dir=stack.work_dir,
        now=now,
        max_jobs=max_jobs,
    )


def assert_no_terminal_success(stack, candidate_id, summary):
    assert stack.prewarm.candidate_by_id(candidate_id)["cache_status"] != CACHE_STATUS_CACHE_HIT
    job = stack.staples.job_for_candidate(candidate_id)
    assert job["state"] != STAPLES_JOB_STATE_SUCCESS
    assert job["cache_result_id"] is None
    assert summary["crawl_success"] == 0
    assert summary["cache_hit_after_crawl"] == 0


@pytest.mark.parametrize("overrides", INCOMPLETE_FIELDS)
def test_phase2_incomplete_historical_cache_is_not_absorbed_as_success(stack, overrides):
    candidate_id = seed_candidate(stack)
    entry = stack.shared.record_success(
        STAPLES_CACHE_MALL_KEY,
        URL,
        original_url=URL,
        returned_url=URL,
        source=STAPLES_PREWARM_SOURCE,
        producer=PRODUCER_STAPLES_LOCAL,
        **success_fields(overrides),
    )
    assert not is_usable_prewarm_cache_entry(entry)
    crawler = FakeCrawler()

    summary = run_pass(stack, crawler, max_jobs=0)

    assert_no_terminal_success(stack, candidate_id, summary)
    assert summary["recheck_hits"] == 0
    assert summary["jobs_claimed"] == 0
    assert crawler.calls == []
    assert stack.shared.get_result(int(entry["id"])) is not None


@pytest.mark.parametrize("overrides", INCOMPLETE_FIELDS)
def test_phase3_incomplete_deferred_payload_cannot_succeed_or_trigger_recrawl(stack, overrides):
    candidate_id = seed_candidate(stack)
    stack.staples.ensure_job(candidate_id, now=T0)
    job = stack.staples.claim_ready_jobs(1, now=T0)[0]
    payload = {
        "candidate_id": candidate_id,
        "job_id": int(job["id"]),
        "attempt_no": int(job["attempt_count"]),
        "original_url": URL,
        "submitted_url": URL,
        "returned_url": URL,
        "canonical_url": None,
        "crawler_uid_raw": "1001358701037447",
        "crawler_comment_raw": "",
        "url_evidence": {"original": URL, "submitted": URL, "returned": URL, "canonical": None},
        **success_fields(overrides),
    }
    stored = stack.staples.complete_job(
        int(job["id"]),
        job["claim_token"],
        state=STAPLES_JOB_STATE_LOCAL_SUCCESS_CACHE_PENDING,
        success_payload=payload,
        attempt_outcome=STAPLES_OUTCOME_SUCCESS,
        now=T0,
    )
    assert not is_usable_prewarm_cache_entry(payload)
    crawler = FakeCrawler()

    for offset in (1, 2):
        summary = run_pass(stack, crawler, now=T0 + timedelta(seconds=offset))
        assert_no_terminal_success(stack, candidate_id, summary)
        assert summary["cache_sync_succeeded"] == 0
        assert summary["recheck_hits"] == 0
        assert summary["jobs_claimed"] == 0
        current = stack.staples.job_for_candidate(candidate_id)
        assert current["attempt_count"] == 1
        assert current["success_payload_json"] == stored["success_payload_json"]
    assert crawler.calls == []


@pytest.mark.parametrize("overrides", INCOMPLETE_FIELDS)
def test_phase4_incomplete_success_outcome_never_counts_as_terminal_success(stack, overrides):
    candidate_id = seed_candidate(stack, CACHE_STATUS_PENDING_PREWARM)
    outcome = StaplesCrawlOutcome(
        status=STAPLES_OUTCOME_SUCCESS,
        original_url=URL,
        submitted_url=URL,
        returned_url=URL,
        canonical_url=None,
        **success_fields(overrides),
    )
    crawler = FakeCrawler(outcome)

    summary = run_pass(stack, crawler)

    assert_no_terminal_success(stack, candidate_id, summary)
    assert summary["jobs_claimed"] == 1
    assert len(crawler.calls) == 1
    assert stack.staples.job_for_candidate(candidate_id)["state"] != STAPLES_JOB_STATE_LOCAL_SUCCESS_CACHE_PENDING


def test_complete_confirmed_output_produces_exact_step3_cache_with_zero_comment(stack):
    candidate_id = seed_candidate(stack, CACHE_STATUS_PENDING_PREWARM)
    crawler = FakeCrawler(StaplesCrawlOutcome(
        status=STAPLES_OUTCOME_SUCCESS,
        original_url=URL,
        submitted_url=URL,
        returned_url=URL,
        canonical_url=None,
        **success_fields(),
    ))

    summary = run_pass(stack, crawler)

    assert summary["crawl_success"] == 1
    assert summary["cache_hit_after_crawl"] == 1
    assert summary["errors"] == []
    assert stack.prewarm.candidate_by_id(candidate_id)["cache_status"] == CACHE_STATUS_CACHE_HIT
    job = stack.staples.job_for_candidate(candidate_id)
    assert job["state"] == STAPLES_JOB_STATE_SUCCESS
    readonly_cache = SharedCrawlCache.open_read_only(stack.cache_path)
    hit = readonly_cache.lookup_current(STAPLES_CACHE_MALL_KEY, URL)
    assert hit["match_level"] == "EXACT"
    assert hit["entry"]["id"] == job["cache_result_id"]
    assert is_usable_prewarm_cache_entry(hit["entry"])
    assert hit["entry"]["comment_count"] == 0
    row = SimpleNamespace(**{
        "URL": URL, "SKUID": "",
        "\u4f9b\u5e94\u5546\u7f16\u7801": STAPLES_CACHE_MALL_KEY,
        "\u4e92\u8054\u7f51\u6807\u9898": "",
        "\u4ef7\u683c": "", "\u9500\u91cf_\u8bc4\u8bba\u6570": "",
    })

    consumed = apply_cached_customer_results(
        [row], shared_cache=readonly_cache,
        mall_resolver=lambda _url: STAPLES_CACHE_MALL_KEY,
    )

    assert consumed["applied"] == 1
    assert consumed["unconfirmed_sku"] == 0
    assert consumed["incomplete"] == 0
    assert row.SKUID == PAGE_SKU
    assert getattr(row, "\u4ef7\u683c") == 12.5
    assert getattr(row, "\u9500\u91cf_\u8bc4\u8bba\u6570") == "0"
