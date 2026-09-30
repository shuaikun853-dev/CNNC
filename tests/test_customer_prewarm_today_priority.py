"""Current Shanghai-day observations lead bounded local queues, not eligibility.

Use real temporary stores and fake external execution only. Re-observed links
belong to today's bucket even when their immutable first-seen day is older.
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.customer_prewarm_local import run_local_prewarm_pass
from app.services.customer_prewarm_store import CustomerPrewarmStore
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
from app.services.shared_crawl_cache import SharedCrawlCache
from app.services.staples_prewarm import StaplesPrewarmStore, run_staples_prewarm


NOW = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)
TODAY = "2026-09-30"
HISTORY_DAY = "2026-09-28"


@pytest.fixture
def stack(tmp_path):
    path = tmp_path / "prewarm.sqlite3"
    return SimpleNamespace(
        prewarm=CustomerPrewarmStore(path),
        shared=SharedCrawlCache(tmp_path / "cache.sqlite3"),
        staples=StaplesPrewarmStore(path),
        runtime_root=tmp_path / "runtime",
        work_dir=tmp_path / "work",
    )


def _seed(stack, kind, key, day, *, status=None, mall=None):
    mall = mall or ("stbchina" if kind == "staples" else "zdet")
    url = (
        f"https://www.stbchina.cn/item.html?itemId={key}"
        if mall == "stbchina"
        else f"https://www.qx.com/item/{key}"
        if mall == "comix"
        else f"https://b.zdet.net/mall/item?id={key}"
    )
    row = stack.prewarm.upsert_link(f"D-{key}", url, mall=mall, business_date=day)
    candidate_id = int(row["candidate"]["id"])
    stack.prewarm.record_candidate_result(candidate_id, cache_status="PENDING_PREWARM")
    target = status or ("STAPLES_PENDING" if kind == "staples" else "ROUTING_BLOCKED")
    if target != "PENDING_PREWARM":
        stack.prewarm.record_candidate_result(candidate_id, cache_status=target)
    if target == "STAPLES_PENDING":
        stack.staples.ensure_job(candidate_id, now=NOW)
    return candidate_id, url


def _observe_today(stack, candidate_id, day=TODAY):
    candidate = stack.prewarm.candidate_by_id(candidate_id)
    stack.prewarm.upsert_link(
        f"RESEEN-{candidate_id}-{day}", candidate["original_url"],
        mall=candidate["mall"], business_date=day,
    )


class _FakeStaplesCrawler:
    def __init__(self):
        self.requests = []

    def crawl(self, requests):
        self.requests.extend(dict(request) for request in requests)
        return {}


def _run_staples(stack, *, now=NOW, max_jobs=5, route_limit=200):
    crawler = _FakeStaplesCrawler()
    summary = run_staples_prewarm(
        prewarm_store=stack.prewarm, shared_cache=stack.shared,
        staples_store=stack.staples, crawler=crawler,
        work_dir=stack.work_dir, now=now, max_jobs=max_jobs, route_limit=route_limit,
    )
    return summary, [request["original_url"] for request in crawler.requests]


def _run_generic(stack, *, now=NOW, max_jobs=5, **kwargs):
    claims_seen = []

    def execute(claims):
        claims_seen.extend(dict(claim) for claim in claims)
        return {int(claim["id"]): {"deferred": True, "reason": "FAKE_EXECUTOR"} for claim in claims}

    def no_live_reconcile(_job, _owning_day):
        raise AssertionError("unexpected external reconciliation")

    kwargs.setdefault("fresh_reconcile", no_live_reconcile)
    summary = run_local_prewarm_pass(
        stack.prewarm, stack.shared, runtime_root=stack.runtime_root,
        execute=execute, capability_ready=lambda _cap: True,
        now=now, max_jobs=max_jobs, **kwargs,
    )
    return summary, [claim["exact_url"] for claim in claims_seen]


def _run(stack, kind, **kwargs):
    return _run_staples(stack, **kwargs) if kind == "staples" else _run_generic(stack, **kwargs)


@pytest.mark.parametrize("kind", ["staples", "generic"])
def test_today_candidates_fill_quota_before_history_fifo(stack, kind):
    history = [_seed(stack, kind, f"10{i}", HISTORY_DAY) for i in range(6)]
    current = [_seed(stack, kind, f"20{i}", TODAY) for i in range(3)]

    summary, urls = _run(stack, kind, max_jobs=5)

    assert urls == [url for _, url in current + history[:2]]
    assert summary["jobs_claimed" if kind == "staples" else "claimed"] == 5


@pytest.mark.parametrize("kind", ["staples", "generic"])
def test_reobserved_url_uses_today_observation_not_immutable_first_seen(stack, kind):
    _seed(stack, kind, "101", HISTORY_DAY)
    reobserved_id, reobserved_url = _seed(stack, kind, "102", HISTORY_DAY)
    _seed(stack, kind, "103", TODAY)
    _observe_today(stack, reobserved_id)
    _observe_today(stack, reobserved_id)
    assert stack.prewarm.candidate_by_id(reobserved_id)["business_date"] == HISTORY_DAY

    _, urls = _run(stack, kind, max_jobs=1)

    assert urls == [reobserved_url]
    assert len(stack.prewarm.links_for_candidate(reobserved_id)) == 2


@pytest.mark.parametrize("kind", ["staples", "generic"])
@pytest.mark.parametrize(
    "now,expected_day",
    [
        (datetime(2026, 9, 30, 15, 59, 59, 999999, tzinfo=UTC), "2026-09-30"),
        (datetime(2026, 9, 30, 16, 0, tzinfo=UTC), "2026-10-01"),
    ],
)
def test_today_bucket_rolls_at_shanghai_midnight_not_utc_midnight(stack, kind, now, expected_day):
    _seed(stack, kind, "101", HISTORY_DAY)
    _, september_url = _seed(stack, kind, "102", "2026-09-30")
    _, october_url = _seed(stack, kind, "103", "2026-10-01")

    _, urls = _run(stack, kind, now=now, max_jobs=1)

    assert urls == [september_url if expected_day == "2026-09-30" else october_url]


@pytest.mark.parametrize("kind", ["staples", "generic"])
def test_no_current_day_observations_keeps_original_fifo(stack, kind):
    history = [_seed(stack, kind, f"10{i}", HISTORY_DAY) for i in range(3)]

    _, urls = _run(stack, kind, max_jobs=2)

    assert urls == [url for _, url in history[:2]]


def test_staples_today_route_precedes_history_before_route_limit(stack):
    history_id, _ = _seed(stack, "staples", "101", HISTORY_DAY, status="PENDING_PREWARM")
    today_id, _ = _seed(stack, "staples", "102", TODAY, status="PENDING_PREWARM")

    summary, urls = _run_staples(stack, route_limit=1, max_jobs=0)

    assert summary["routed"] == 1 and urls == []
    assert stack.prewarm.candidate_by_id(today_id)["cache_status"] == "STAPLES_PENDING"
    assert stack.prewarm.candidate_by_id(history_id)["cache_status"] == "PENDING_PREWARM"
    assert stack.staples.job_for_candidate(today_id) is not None
    assert stack.staples.job_for_candidate(history_id) is None


def test_staples_new_today_route_is_not_hidden_by_existing_history_jobs(stack):
    _seed(stack, "staples", "101", HISTORY_DAY)
    today_id, today_url = _seed(stack, "staples", "102", TODAY, status="PENDING_PREWARM")

    summary, urls = _run_staples(stack, route_limit=1, max_jobs=1)

    assert summary["routed"] == 1
    assert stack.prewarm.candidate_by_id(today_id)["cache_status"] == "STAPLES_PENDING"
    assert urls == [today_url]


@pytest.mark.parametrize("ready_state", ["RETRY_WAIT", "EXPIRED_LEASE"])
def test_staples_today_runnable_retry_or_reclaim_precedes_history(stack, ready_state):
    history_id, _ = _seed(stack, "staples", "101", HISTORY_DAY)
    today_id, today_url = _seed(stack, "staples", "102", TODAY)
    prior = NOW - timedelta(seconds=1600)
    claims = stack.staples.claim_ready_jobs(2, now=prior)
    by_candidate = {int(claim["candidate_id"]): claim for claim in claims}
    history_claim = by_candidate[history_id]
    stack.staples.complete_job(
        history_claim["id"], history_claim["claim_token"], state="PENDING", now=prior,
    )
    today_claim = by_candidate[today_id]
    if ready_state == "RETRY_WAIT":
        stack.staples.complete_job(
            today_claim["id"], today_claim["claim_token"], state="RETRY_WAIT",
            next_retry_at=NOW - timedelta(seconds=1), now=prior,
        )

    _, urls = _run_staples(stack, max_jobs=1)

    assert urls == [today_url]
    assert stack.staples.job_for_candidate(today_id)["attempt_count"] == 2
    assert stack.staples.job_for_candidate(history_id)["attempt_count"] == 1


@pytest.mark.parametrize("blocked_state", ["FAILED", "RETRY_WAIT", "RUNNING"])
def test_today_priority_does_not_override_staples_claimability(stack, blocked_state):
    today_id, _ = _seed(stack, "staples", "101", TODAY)
    claim = stack.staples.claim_ready_jobs(1, now=NOW)[0]
    if blocked_state != "RUNNING":
        stack.staples.complete_job(
            claim["id"], claim["claim_token"], state=blocked_state,
            next_retry_at=NOW + timedelta(seconds=60) if blocked_state == "RETRY_WAIT" else None,
            now=NOW,
        )
    before = stack.staples.job_for_candidate(today_id)
    _, history_url = _seed(stack, "staples", "102", HISTORY_DAY)

    _, urls = _run_staples(stack, max_jobs=1)

    assert urls == [history_url]
    assert stack.staples.job_for_candidate(today_id) == before


def test_generic_today_executor_kind_is_selected_before_history_kind(stack):
    _, history_url = _seed(stack, "generic", "101", HISTORY_DAY)
    _, today_url = _seed(stack, "generic", "102", TODAY, mall="comix")

    summary, urls = _run_generic(stack, max_jobs=5)

    assert urls == [today_url]
    assert summary["claimed"] == 1
    assert all(job["lookup_url"] != history_url for job in stack.prewarm.local_jobs())


@pytest.mark.parametrize("blocked_state", ["FAILED", "RETRY_WAIT", "CLAIMED"])
def test_today_priority_does_not_override_generic_local_claimability(stack, blocked_state):
    _, today_url = _seed(stack, "generic", "101", TODAY)
    job = stack.prewarm.ensure_local_job("zdet", today_url, "ROUTING_BLOCKED")
    tick = NOW.isoformat(timespec="microseconds")
    stack.prewarm.claim_local_job(job["id"], tick)
    if blocked_state != "CLAIMED":
        stack.prewarm.settle_local_job(
            job["id"], tick, state=blocked_state,
            next_retry_at=(NOW + timedelta(seconds=60)).isoformat(timespec="microseconds")
            if blocked_state == "RETRY_WAIT" else None,
        )
    before = stack.prewarm.local_jobs()[0]
    _, history_url = _seed(stack, "generic", "102", HISTORY_DAY)

    _, urls = _run_generic(stack, max_jobs=1)

    assert urls == [history_url]
    assert stack.prewarm.local_jobs()[0] == before


@pytest.mark.parametrize("proof", ["REMOTE_STILL_ACTIVE", "SUBMIT_IDENTITY_UNCERTAIN", "REMOTE_CHECK_FAILED"])
def test_today_remote_candidate_still_requires_terminal_or_absence_proof(stack, proof):
    today_id, _ = _seed(stack, "generic", "101", TODAY, status="REMOTE_DISPATCHED")
    _, history_url = _seed(stack, "generic", "102", HISTORY_DAY)

    _, urls = _run_generic(stack, max_jobs=1, remote_proof=lambda _candidate: proof)

    assert urls == [history_url]
    assert stack.prewarm.candidate_by_id(today_id)["cache_status"] == "REMOTE_DISPATCHED"
    assert len(stack.prewarm.local_jobs()) == 1


@pytest.mark.parametrize(
    "prior_misses,fresh_status,eligible",
    [(3, "NOT_FOUND", False), (4, "INCONCLUSIVE", False), (4, "FOUND", False), (4, "NOT_FOUND", True)],
)
def test_today_reobservation_preserves_unknown_submit_owning_day_and_gate(
    stack, prior_misses, fresh_status, eligible,
):
    _, history_url = _seed(stack, "generic", "101", HISTORY_DAY, mall="comix")
    today_id, today_url = _seed(
        stack, "generic", "102", HISTORY_DAY, status="REMOTE_DISPATCHED", mall="comix",
    )
    _observe_today(stack, today_id)
    paths = runtime_paths(HISTORY_DAY, stack.runtime_root)
    day_store = DailyAuditStore(paths.state_path)
    day_store.ensure_run(HISTORY_DAY)
    token = day_store.acquire_lease(HISTORY_DAY, "offline-seed", 60)
    remote_job = day_store.prepare_remote_intent(token, "job", "task", "hash", mall_key="comix")
    crawl = day_store.ensure_crawl_work(
        token, "comix", "102", today_url, "legacy-v1", "fp", source_id="D-102",
    )
    day_store.link_crawl_work_to_remote_job(token, crawl["id"], remote_job["id"])
    with sqlite3.connect(day_store.path) as connection:
        connection.execute(
            "UPDATE remote_jobs SET state='SUBMIT_UNKNOWN', post_attempted=1, "
            "recovery_attempts=?, remote_identity=NULL WHERE id=?",
            (prior_misses, remote_job["id"]),
        )
        connection.execute("UPDATE crawl_work SET state='SUBMIT_UNKNOWN' WHERE id=?", (crawl["id"],))
    day_store.release_lease(token)
    stack.prewarm.record_candidate_result(
        today_id, cache_status="REMOTE_DISPATCHED", remote_job_id=int(remote_job["id"]),
    )
    stack.prewarm.record_remote_job_link(HISTORY_DAY, today_id, int(remote_job["id"]), "customer-prewarm")
    probes = []

    def fresh_reconcile(job, owning_day):
        probes.append((int(job["id"]), owning_day))
        return fresh_status

    _, urls = _run_generic(stack, max_jobs=1, fresh_reconcile=fresh_reconcile)

    assert urls == [today_url if eligible else history_url]
    assert all(day == HISTORY_DAY and job_id == remote_job["id"] for job_id, day in probes)
    assert bool(probes) is (prior_misses >= 4)
    with sqlite3.connect(day_store.path) as connection:
        remote = connection.execute(
            "SELECT state, recovery_attempts FROM remote_jobs WHERE id=?", (remote_job["id"],),
        ).fetchone()
    assert remote == ("SUBMIT_UNKNOWN", prior_misses)


def test_staples_cli_passes_explicit_business_day_to_bounded_runner(stack, monkeypatch):
    from scripts import staples_prewarm_run as cli

    _seed(stack, "staples", "101", "2026-09-27")
    _, selected_url = _seed(stack, "staples", "102", HISTORY_DAY)
    _seed(stack, "staples", "103", TODAY)
    crawler = _FakeStaplesCrawler()
    monkeypatch.setattr(cli, "StaplesLocalCrawler", lambda **_kwargs: crawler)
    calls = []
    original_run = cli.run_staples_prewarm

    def observe_run(**kwargs):
        calls.append(dict(kwargs))
        return original_run(**kwargs)

    monkeypatch.setattr(cli, "run_staples_prewarm", observe_run)

    exit_code = cli.main([
        "--business-date", HISTORY_DAY, "--max-jobs", "1",
        "--runtime-root", str(stack.runtime_root),
        "--prewarm-store-path", str(stack.prewarm.path),
        "--shared-cache-path", str(stack.shared.path),
        "--work-dir", str(stack.work_dir),
    ])

    assert exit_code == 0 and len(calls) == 1
    assert calls[0].get("business_date") == HISTORY_DAY
    assert [request["original_url"] for request in crawler.requests] == [selected_url]


def test_staples_claim_bind_count_is_not_scaled_by_other_mall_observations(stack, monkeypatch):
    _seed(stack, "staples", "101", HISTORY_DAY)
    _, today_url = _seed(stack, "staples", "102", TODAY)
    for index in range(8):
        _seed(stack, "generic", f"20{index}", TODAY)
    original_connect = stack.staples._connect

    def limited_connection():
        connection = original_connect()
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
        return connection

    monkeypatch.setattr(stack.staples, "_connect", limited_connection)

    summary, urls = _run_staples(stack, max_jobs=1)

    assert urls == [today_url]
    assert summary["jobs_claimed"] == 1 and summary["errors"] == []
