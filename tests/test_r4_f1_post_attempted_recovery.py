"""R4 F1 regressions: corrupt post_attempted must never re-open submission.

The tests drive the real SQLite store and the real ``_submit`` / prewarm
business paths.  Only the external crawl callback / legacy adapter boundary is
replaced by an in-memory counter.  No network, production DB or credential is
used.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.services.daily_audit_store import (
    DailyAuditStore,
    ProcessLock,
    RemoteIntentConflict,
    StaleLease,
)
from app.services import customer_prewarm_lifecycle
from app.services.customer_prewarm_dispatch import (
    dispatch_single_candidate_exact,
    find_remote_work_for_url,
)
from app.services.customer_prewarm_store import (
    CACHE_STATUS_CACHE_HIT,
    CACHE_STATUS_PENDING_PREWARM,
    CustomerPrewarmStore,
)
from app.services.incremental_audit_runtime import runtime_paths
from app.services.shared_crawl_cache import SharedCrawlCache
from app.services.submit_reconcile_policy import submit_absence_ready
from app.workflows.incremental_price_audit import (
    TickBudget,
    TickConfig,
    TickDependencies,
    _empty_counters,
    _submit,
    run_existing_remote_drain,
    run_harvest_only,
    run_incremental_tick,
)
from tests.test_customer_prewarm_dispatch_exact import COMIX, _CountingAdapter

DATE = "2026-12-22"

INVALID_PERSISTED = [
    2,
    -1,
    0.5,
    -0.5,
    2.5,
    "",
    " ",
    "bad",
]


def _lease(store: DailyAuditStore):
    return store.acquire_lease(DATE, "r4-f1-fixer", 300)


def _seed_intent(
    store: DailyAuditStore,
    token,
    *,
    key: str,
    task: str,
    urls: tuple[str, ...] = ("https://comix.example/f1-1",),
    sku_prefix: str = "f1-sku",
    mall_key: str = "mall-a",
    backend_version: str = "legacy-v1",
    payload_json=None,
):
    job = store.prepare_remote_intent(
        token,
        key,
        task,
        f"payload-{task}",
        mall_key=mall_key,
        payload_json=payload_json if payload_json is not None else {"requests": []},
    )
    crawl_ids: list[int] = []
    for index, url in enumerate(urls):
        crawl = store.ensure_crawl_work(
            token,
            mall_key,
            f"{sku_prefix}-{index}",
            url,
            backend_version,
            f"{task}-fp-{index}",
            source_id=f"{task}-source-{index}",
        )
        crawl_ids.append(int(crawl["id"]))
    store.link_crawl_work_batch_to_remote_job(token, crawl_ids, int(job["id"]))
    return int(job["id"]), crawl_ids


def _set_raw_post(store: DailyAuditStore, job_id: int, value):
    connection = sqlite3.connect(str(store.path))
    try:
        connection.execute(
            "UPDATE remote_jobs SET post_attempted=? WHERE id=?", (value, job_id)
        )
        connection.commit()
        row = connection.execute(
            "SELECT post_attempted, typeof(post_attempted) FROM remote_jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        return row[0], str(row[1])
    finally:
        connection.close()


def _raw_job(store: DailyAuditStore, job_id: int):
    connection = sqlite3.connect(str(store.path))
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT * FROM remote_jobs WHERE id=?", (job_id,)
        ).fetchone()
        assert row is not None
        return dict(row)
    finally:
        connection.close()


def _raw_crawls(store: DailyAuditStore, job_id: int):
    connection = sqlite3.connect(str(store.path))
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM crawl_work WHERE remote_job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        ]
    finally:
        connection.close()


def _all_raw_crawls(store: DailyAuditStore):
    connection = sqlite3.connect(str(store.path))
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in connection.execute("SELECT * FROM crawl_work ORDER BY id").fetchall()
        ]
    finally:
        connection.close()


def _submit_once(
    store: DailyAuditStore,
    token,
    calls: list[int],
    *,
    result_identity: str = "r4-f1-remote",
):
    def submit_crawl(claim, crawls, timeout):
        calls.append(int(claim["id"]))
        assert crawls and all(
            int(crawl["remote_job_id"]) == int(claim["id"]) for crawl in crawls
        )
        return {"remote_identity": result_identity, "state": "SUBMITTED"}

    deps = TickDependencies(
        discover=lambda _timeout: pytest.fail("_submit must not discover"),
        submit_crawl=submit_crawl,
        wall_clock=lambda: datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
    )
    config = TickConfig(
        business_date=DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=0,
    )
    budget = TickBudget(time.monotonic(), 60.0, 0.0, time.monotonic)
    counters: dict[str, int] = _empty_counters()
    return _submit(store, token, [], config, deps, budget, counters)


def _seed_submitted_job(
    store: DailyAuditStore,
    token,
    *,
    key: str,
    task: str,
    url: str,
):
    job_id, crawl_ids = _seed_intent(
        store,
        token,
        key=key,
        task=task,
        urls=(url,),
        mall_key="comix",
        sku_prefix="zhpq-f1-harvest",
    )
    assert store.claim_remote_submission(token, job_id) is not None
    store.reconcile_remote_job(
        token,
        job_id,
        remote_identity=f"comix|{task}|num",
        state="SUBMITTED",
    )
    return job_id, crawl_ids


def _harvest_only_deps(observed: list[list[int]]):
    def forbidden(*_args, **_kwargs):
        pytest.fail("harvest-only/drain path must not discover, stage, plan or submit")

    def harvest(jobs, _timeout):
        observed.append([int(job["id"]) for job in jobs])
        return {
            int(job["id"]): {
                "state": "COMPLETED",
                "remote_identity": str(job["remote_identity"]),
                "export_path": f"fake-export-{int(job['id'])}.xlsx",
                "crawl_results": {
                    int(crawl["id"]): {"price": "10"}
                    for crawl in job["crawl_work"]
                },
                "result": {"state": "COMPLETED"},
            }
            for job in jobs
        }

    return TickDependencies(
        discover=forbidden,
        detail=forbidden,
        model=forbidden,
        model_batch=forbidden,
        plan_crawl=forbidden,
        finalize_crawl_plan=forbidden,
        submit_crawl=forbidden,
        harvest=harvest,
        monotonic=lambda: 0.0,
        wall_clock=lambda: datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
    )


def _harvest_config() -> TickConfig:
    return TickConfig(
        business_date=DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=5,
        lease_ttl_seconds=90,
        harvest_batch_size=10,
    )


@pytest.mark.parametrize("raw", INVALID_PERSISTED)
def test_r4_f1_invalid_persisted_post_never_reaches_real_submit(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:invalid", task="f1-invalid")
    stored, kind = _set_raw_post(store, job_id, raw)
    expected_kind = (
        "real" if isinstance(raw, float) else "text" if isinstance(raw, str) else "integer"
    )
    assert kind == expected_kind and stored == raw and type(stored) is type(raw)
    before = _raw_job(store, job_id)
    crawls_before = _raw_crawls(store, job_id)
    calls: list[int] = []

    _submit_once(store, token, calls)

    assert calls == []
    after = _raw_job(store, job_id)
    assert after == before
    assert type(after["post_attempted"]) is type(before["post_attempted"])
    assert after["state"] == "SUBMIT_INTENT"
    assert _raw_crawls(store, job_id) == crawls_before
    mapped = store.get_remote_job(job_id)["post_attempted"]
    assert mapped not in (0, 1, False, True) and bool(mapped) is True
    store.release_lease(token)


@pytest.mark.parametrize(
    "raw,expected_kind,expected_value,expect_submit",
    [
        (False, "integer", 0, True),
        (True, "integer", 1, False),
        ("0", "integer", 0, True),
        ("1", "integer", 1, False),
        ("2", "integer", 2, False),
        (0.0, "integer", 0, True),
        (1.0, "integer", 1, False),
        (0.5, "real", 0.5, False),
        ("0.5", "real", 0.5, False),
    ],
)
def test_r4_f1_sqlite_normalized_boundary_follows_actual_readback_type(
    tmp_path, raw, expected_kind, expected_value, expect_submit
):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:affinity", task="f1-affinity")
    stored, kind = _set_raw_post(store, job_id, raw)
    assert kind == expected_kind
    assert stored == expected_value and type(stored) is type(expected_value)
    calls: list[int] = []

    _submit_once(store, token, calls)

    assert calls == ([job_id] if expect_submit else [])
    row = _raw_job(store, job_id)
    if expect_submit:
        assert row["state"] == "SUBMITTED"
        assert row["post_attempted"] == 1 and type(row["post_attempted"]) is int
    else:
        assert row["state"] == "SUBMIT_INTENT"
        assert row["post_attempted"] == stored
        assert type(row["post_attempted"]) is type(stored)
    store.release_lease(token)


def test_r4_f1_sqlite_rejects_null_post_marker_and_row_stays_unchanged(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:null", task="f1-null")
    before = _raw_job(store, job_id)
    with pytest.raises(sqlite3.IntegrityError):
        _set_raw_post(store, job_id, None)
    assert _raw_job(store, job_id) == before
    assert before["post_attempted"] == 0
    store.release_lease(token)


def test_r4_f1_classifier_and_row_mapping_boundaries():
    from app.services.page_price_semantics import (
        POST_ATTEMPTED_BURNED,
        POST_ATTEMPTED_INVALID,
        POST_ATTEMPTED_UNSET,
        classify_post_attempted,
    )

    assert DailyAuditStore._row({"post_attempted": 0})["post_attempted"] is False
    assert DailyAuditStore._row({"post_attempted": 1})["post_attempted"] is True
    assert classify_post_attempted(False) == POST_ATTEMPTED_UNSET
    assert classify_post_attempted(0) == POST_ATTEMPTED_UNSET
    assert classify_post_attempted(True) == POST_ATTEMPTED_BURNED
    assert classify_post_attempted(1) == POST_ATTEMPTED_BURNED
    for value in (
        None,
        0.0,
        1.0,
        0.5,
        -0.5,
        2,
        -1,
        2.5,
        "",
        " ",
        "0",
        "1",
        "bad",
        [],
        {},
    ):
        assert classify_post_attempted(value) == POST_ATTEMPTED_INVALID, value
        mapped = DailyAuditStore._row({"post_attempted": value})["post_attempted"]
        assert mapped not in (0, 1, False, True) and bool(mapped) is True


def test_r4_f1_canonical_zero_submits_once_and_repeat_tick_does_not_repost(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:once", task="f1-once")
    calls: list[int] = []

    _submit_once(store, token, calls)

    assert calls == [job_id]
    row = _raw_job(store, job_id)
    assert row["state"] == "SUBMITTED"
    assert row["post_attempted"] == 1 and type(row["post_attempted"]) is int
    assert row["remote_identity"] == "r4-f1-remote"
    assert [c["state"] for c in _raw_crawls(store, job_id)] == ["SUBMITTED"]
    after_first = _raw_job(store, job_id)

    _submit_once(store, token, calls)
    _submit_once(store, token, calls)

    assert calls == [job_id]
    assert _raw_job(store, job_id) == after_first
    assert store.claim_remote_submission(token, job_id) is None
    store.release_lease(token)


def test_r4_f1_claim_rejects_existing_remote_identity_without_mutation(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:identity", task="f1-identity")
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE remote_jobs SET remote_identity=? WHERE id=?",
            ("already-bound|1|2", job_id),
        )
    before = _raw_job(store, job_id)
    calls: list[int] = []

    _submit_once(store, token, calls, result_identity="already-bound|1|2")

    assert calls == []
    assert _raw_job(store, job_id) == before
    assert store.claim_remote_submission(token, job_id) is None
    assert _raw_job(store, job_id) == before
    store.release_lease(token)


@pytest.mark.parametrize("raw", INVALID_PERSISTED)
def test_r4_f1_release_never_clears_noncanonical_marker(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:release", task="f1-release")
    _set_raw_post(store, job_id, raw)
    before = _raw_job(store, job_id)
    calls: list[int] = []

    released = store.release_remote_submission_claim(token, job_id, "pre-send proof")

    assert _raw_job(store, job_id) == before
    assert released["post_attempted"] not in (0, 1, False, True)
    _submit_once(store, token, calls)
    assert calls == []
    assert _raw_job(store, job_id) == before
    store.release_lease(token)


def test_r4_f1_release_canonical_burned_claim_allows_only_authorized_retry(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:retry", task="f1-retry")
    fresh = store.release_remote_submission_claim(token, job_id, "no claim yet")
    assert fresh["post_attempted"] is False and fresh["error_text"] is None

    claimed = store.claim_remote_submission(token, job_id)
    assert claimed is not None and _raw_job(store, job_id)["post_attempted"] == 1
    assert store.claim_remote_submission(token, job_id) is None
    released = store.release_remote_submission_claim(token, job_id, "pre-send proof")
    assert released["post_attempted"] is False
    assert "pre-send proof" in released["error_text"]
    assert _raw_job(store, job_id)["post_attempted"] == 0
    calls: list[int] = []
    _submit_once(store, token, calls)
    assert calls == [job_id]
    row = _raw_job(store, job_id)
    assert row["state"] == "SUBMITTED" and row["post_attempted"] == 1
    store.release_lease(token)


def test_r4_f1_unknown_submit_cannot_be_released_or_resent(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:unknown", task="f1-unknown")
    assert store.claim_remote_submission(token, job_id) is not None
    assert store.mark_submit_unknown(token, job_id, "simulated post-send timeout")["state"] == "SUBMIT_UNKNOWN"
    before = _raw_job(store, job_id)
    with pytest.raises(RemoteIntentConflict):
        store.release_remote_submission_claim(token, job_id, "late pre-send proof")
    assert _raw_job(store, job_id) == before
    calls: list[int] = []
    _submit_once(store, token, calls)
    assert calls == []
    assert _raw_job(store, job_id) == before
    store.release_lease(token)


@pytest.mark.parametrize("raw", ["bad", 0.5, -0.5])
def test_r4_f1_bad_intent_does_not_wedge_or_poison_other_valid_intents(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    bad_id, _ = _seed_intent(store, token, key="r4-f1:a-bad", task="f1-a-bad")
    good_id, _ = _seed_intent(store, token, key="r4-f1:b-good", task="f1-b-good")
    _set_raw_post(store, bad_id, raw)
    bad_before = _raw_job(store, bad_id)
    calls: list[int] = []

    _submit_once(store, token, calls)

    assert calls == [good_id]
    assert _raw_job(store, bad_id) == bad_before
    good = _raw_job(store, good_id)
    assert good["state"] == "SUBMITTED" and good["post_attempted"] == 1
    store.release_lease(token)


@pytest.mark.parametrize("raw", [0.5, -0.5, "bad", 2, -1])
def test_r4_f1_restart_recovery_keeps_invalid_marker_blocked(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:restart", task="f1-restart")
    _set_raw_post(store, job_id, raw)
    before = _raw_job(store, job_id)
    store.release_lease(token)

    restarted = DailyAuditStore(tmp_path / "state.sqlite3")
    fresh = restarted.acquire_lease(DATE, "r4-f1-restarted", 300)
    assert restarted.recover_ambiguous_remote_submissions(fresh) == 0
    assert _raw_job(restarted, job_id) == before
    calls: list[int] = []
    _submit_once(restarted, fresh, calls)
    assert calls == []
    assert _raw_job(restarted, job_id) == before
    restarted.release_lease(fresh)


def test_r4_f1_lease_loss_between_claim_and_dispatch_is_unknown_not_retried(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:lost", task="f1-lost")
    original_claim = store.claim_remote_submission

    def claim_then_lose_lease(claim_token, claim_job_id):
        claimed = original_claim(claim_token, claim_job_id)
        if claimed is not None:
            with sqlite3.connect(store.path) as connection:
                connection.execute(
                    "UPDATE daily_runs SET lease_owner='other-owner', "
                    "lease_generation=lease_generation+1, "
                    "lease_expires_at='2999-01-01T00:00:00+00:00' WHERE id=?",
                    (token.run_id,),
                )
        return claimed

    store.claim_remote_submission = claim_then_lose_lease
    calls: list[int] = []
    with pytest.raises(StaleLease):
        _submit_once(store, token, calls)
    store.claim_remote_submission = original_claim
    assert calls == []
    claimed_row = _raw_job(store, job_id)
    assert claimed_row["state"] == "SUBMIT_INTENT"
    assert claimed_row["post_attempted"] == 1

    store.force_lease_expiry_for_test(DATE)
    fresh = store.acquire_lease(DATE, "r4-f1-after-lost", 300)
    assert store.recover_ambiguous_remote_submissions(fresh) == 1
    swept = _raw_job(store, job_id)
    assert swept["state"] == "SUBMIT_UNKNOWN" and swept["post_attempted"] == 1
    _submit_once(store, fresh, calls)
    assert calls == []
    store.release_lease(fresh)


def test_r4_f1_concurrent_claims_have_exactly_one_winner(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token, key="r4-f1:race", task="f1-race")
    barrier = threading.Barrier(2)
    results: list[object] = []

    def contend():
        contender = DailyAuditStore(tmp_path / "state.sqlite3")
        barrier.wait()
        results.append(contender.claim_remote_submission(token, job_id))

    threads = [threading.Thread(target=contend) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(result is not None for result in results) == 1
    row = _raw_job(store, job_id)
    assert row["post_attempted"] == 1 and type(row["post_attempted"]) is int
    assert row["state"] == "SUBMIT_INTENT"
    store.release_lease(token)


@pytest.mark.parametrize("raw", [0.5, -0.5, 2, -1, 2.5, "", "bad"])
def test_r4_f1_prewarm_probe_reports_invalid_intent_as_unfinished(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    url = "https://comix.example/f1-probe"
    job_id, _ = _seed_intent(
        store,
        token,
        key="r4-f1:probe",
        task="f1-probe",
        urls=(url,),
        mall_key="comix",
        sku_prefix="zhpq-f1-probe",
    )
    stored, kind = _set_raw_post(store, job_id, raw)
    assert stored == raw
    probe = find_remote_work_for_url(
        store.path, "comix", url, "legacy-v1", remote_job_id=job_id
    )
    assert probe is not None
    unfinished = probe["unfinished_bound"]
    assert unfinished is not None and int(unfinished["job"]["id"]) == job_id
    assert unfinished["job"]["state"] == "SUBMIT_INTENT"
    assert unfinished["job"]["post_attempted"] not in (0, 1, False, True)
    assert bool(unfinished["job"]["post_attempted"]) is True
    store.release_lease(token)


def test_r4_f1_prewarm_normal_unset_intent_without_claim_is_still_replannable(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    url = "https://comix.example/f1-probe-zero"
    job_id, _ = _seed_intent(
        store,
        token,
        key="r4-f1:probe-zero",
        task="f1-probe-zero",
        urls=(url,),
        mall_key="comix",
        sku_prefix="zhpq-f1-probe-zero",
    )
    assert _raw_job(store, job_id)["post_attempted"] == 0
    probe = find_remote_work_for_url(
        store.path, "comix", url, "legacy-v1", remote_job_id=job_id
    )
    assert probe is not None and probe["unfinished_bound"] is None
    store.release_lease(token)


@pytest.mark.parametrize("raw", [0.5, -0.5, 2, -1, 2.5, "", "bad"])
def test_r4_f1_supersede_never_unposts_invalid_intent(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    requests = [
        {
            "mall_key": "comix",
            "sku_id": f"zhpq-f1-sup-{index}",
            "url": f"https://comix.example/f1-sup-{index}",
            "backend_version": "legacy-v1",
        }
        for index in range(2)
    ]
    job_id, crawl_ids = _seed_intent(
        store,
        token,
        key="r4-f1:supersede",
        task="f1-supersede",
        urls=tuple(row["url"] for row in requests),
        mall_key="comix",
        sku_prefix="zhpq-f1-sup",
        payload_json={"requests": requests},
    )
    _set_raw_post(store, job_id, raw)
    before = _raw_job(store, job_id)
    crawls_before = _raw_crawls(store, job_id)

    retired = store.supersede_unposted_prewarm_intent(
        token, job_id, [crawl_ids[1]], "fixture unposted group changed"
    )

    assert retired is False
    assert _raw_job(store, job_id) == before
    assert _raw_crawls(store, job_id) == crawls_before
    assert [row["state"] for row in crawls_before] == ["PENDING", "PENDING"]
    store.release_lease(token)


def test_r4_f1_supersede_canonical_zero_still_works(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    requests = [
        {
            "mall_key": "comix",
            "sku_id": f"zhpq-f1-sup-ok-{index}",
            "url": f"https://comix.example/f1-sup-ok-{index}",
            "backend_version": "legacy-v1",
        }
        for index in range(2)
    ]
    job_id, crawl_ids = _seed_intent(
        store,
        token,
        key="r4-f1:supersede-ok",
        task="f1-supersede-ok",
        urls=tuple(row["url"] for row in requests),
        mall_key="comix",
        sku_prefix="zhpq-f1-sup-ok",
        payload_json={"requests": requests},
    )
    assert store.supersede_unposted_prewarm_intent(
        token, job_id, [crawl_ids[1]], "fixture unposted group changed"
    ) is True
    assert _raw_job(store, job_id)["state"] == "SUPERSEDED"
    rows = _all_raw_crawls(store)
    assert [row["state"] for row in rows] == ["SUPERSEDED", "PENDING"]
    assert all(row["remote_job_id"] is None for row in rows)
    store.release_lease(token)


@pytest.mark.parametrize("raw", [0.5, -0.5, "bad"])
def test_r4_f1_prewarm_manual_recrawl_invalid_probe_never_submits(tmp_path, raw):
    root = tmp_path / "runtime"
    paths = runtime_paths(DATE, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DATE)
    prewarm = CustomerPrewarmStore(root / "customer_prewarm.sqlite3")
    cache = SharedCrawlCache(root / "shared_crawl_cache.sqlite3")
    url = "https://qx.com/f1-r4-invalid-post.html"
    upsert = prewarm.upsert_link("D1", url, mall="comix")
    candidate_id = int(upsert["candidate"]["id"])
    prewarm.record_candidate_result(candidate_id, cache_status=CACHE_STATUS_PENDING_PREWARM)
    prewarm.record_candidate_result(candidate_id, cache_status=CACHE_STATUS_CACHE_HIT)
    adapter = _CountingAdapter()

    first = dispatch_single_candidate_exact(
        prewarm,
        cache,
        business_date=DATE,
        runtime_root=root,
        candidate_id=candidate_id,
        mappings=[COMIX],
        adapter=adapter,
    )
    assert first["outcome"] == "CREATED", first
    assert adapter.submit_calls == 1

    connection = sqlite3.connect(str(paths.state_path))
    connection.row_factory = sqlite3.Row
    try:
        jobs_before = [dict(row) for row in connection.execute("SELECT * FROM remote_jobs").fetchall()]
        crawls_before = [dict(row) for row in connection.execute("SELECT * FROM crawl_work").fetchall()]
    finally:
        connection.close()
    assert len(jobs_before) == 1 and len(crawls_before) == 1
    job_id = int(jobs_before[0]["id"])
    connection = sqlite3.connect(str(paths.state_path))
    try:
        connection.execute(
            "UPDATE remote_jobs SET state='SUBMIT_INTENT', post_attempted=?, remote_identity=NULL WHERE id=?",
            (raw, job_id),
        )
        connection.commit()
    finally:
        connection.close()
    corrupted = _raw_job(store, job_id)
    adapter.submit_calls = 0

    second = dispatch_single_candidate_exact(
        prewarm,
        cache,
        business_date=DATE,
        runtime_root=root,
        candidate_id=candidate_id,
        mappings=[COMIX],
        adapter=adapter,
    )

    assert adapter.submit_calls == 0, (raw, second)
    assert _raw_job(store, job_id) == corrupted
    assert len(_raw_crawls(store, job_id)) == 1
    connection = sqlite3.connect(str(paths.state_path))
    try:
        assert connection.execute("SELECT COUNT(*) FROM remote_jobs").fetchone()[0] == 1
    finally:
        connection.close()


@pytest.mark.parametrize("raw", [0.5, -0.5, "bad", 2, -1, 2.5])
@pytest.mark.parametrize("remote_identity", [None, "comix|task|number"])
@pytest.mark.parametrize("state", ["MANUAL_REQUIRED", "TERMINAL_FAILED"])
def test_r4_f1_lifecycle_dead_job_check_never_treats_invalid_marker_as_dead(
    raw, remote_identity, state
):
    row = {
        "state": state,
        "post_attempted": raw,
        "remote_identity": remote_identity,
        "harvest_attempts": 0,
        "error_text": None,
    }
    assert customer_prewarm_lifecycle._job_is_dead(row, 4) is False


def test_r4_f1_lifecycle_dead_job_check_preserves_canonical_zero_boundary():
    row = {
        "state": "MANUAL_REQUIRED",
        "post_attempted": 0,
        "remote_identity": None,
        "harvest_attempts": 0,
        "error_text": None,
    }
    assert customer_prewarm_lifecycle._job_is_dead(row, 4) is True


def test_r4_f1_submit_absence_policy_rejects_mapped_invalid_sentinel():
    assert submit_absence_ready(
        {
            "state": "SUBMIT_UNKNOWN",
            "post_attempted": True,
            "remote_identity": None,
            "recovery_attempts": 4,
        }
    ) is True
    assert submit_absence_ready(
        {
            "state": "SUBMIT_UNKNOWN",
            "post_attempted": 1,
            "remote_identity": None,
            "recovery_attempts": 4,
        }
    ) is True
    assert submit_absence_ready(
        {
            "state": "SUBMIT_UNKNOWN",
            "post_attempted": 2,
            "remote_identity": None,
            "recovery_attempts": 4,
        }
    ) is False
    assert submit_absence_ready(
        {
            "state": "SUBMIT_UNKNOWN",
            "post_attempted": "bad",
            "remote_identity": None,
            "recovery_attempts": 4,
        }
    ) is False


@pytest.mark.parametrize("raw", [0.5, -0.5, 2, "bad"])
def test_r4_f1_dashboard_rebuild_resume_rejects_corrupt_replacement_marker(
    tmp_path, raw
):
    from tests.test_rebuild_crash_recovery import _CrashSeed

    seed = _CrashSeed(tmp_path)
    seed.remote_progress = seed.terminal_progress(18)
    store, job, _crawls = seed.seed(18)
    submit_calls: list[str] = []
    real_submit = seed.adapter.submit

    def exploding_submit(prepared, *, timeout_seconds):
        submit_calls.append(str(prepared.task_name))
        raise KeyboardInterrupt("simulated crash after the replacement claim")

    seed.adapter.submit = exploding_submit
    with pytest.raises(KeyboardInterrupt):
        seed.rebuild(job, action_id="r4-f1-crash-d-001")
    assert len(submit_calls) == 1
    seed.adapter.submit = real_submit
    replacement = store.get_replacement_for_job(int(job["id"]))
    assert replacement is not None
    new_job_id = int(replacement["new_remote_job_id"])
    _set_raw_post(store, new_job_id, raw)
    before = _raw_job(store, new_job_id)
    assert before["state"] == "SUBMIT_INTENT"

    result = seed.rebuild(job, action_id="r4-f1-click-d-002")

    assert len(submit_calls) == 1
    assert _raw_job(store, new_job_id) == before
    assert result["outcome"] == "REBUILD_REJECTED"
    assert result["error_code"] == "INVALID_REMOTE_STATE"


def _assert_harvest_corrupt_job_quarantined(store, bad_id, raw, bad_crawls_before):
    row = _raw_job(store, bad_id)
    assert row["state"] == "SUBMITTED"
    assert row["post_attempted"] == raw and type(row["post_attempted"]) is type(raw)
    assert row["result_json"] is None and row["export_path"] is None
    assert row["harvest_attempts"] >= 1
    assert "invalid durable post_attempted evidence" in str(row["error_text"] or "")
    assert _raw_crawls(store, bad_id) == bad_crawls_before
    assert [crawl["state"] for crawl in _raw_crawls(store, bad_id)] == ["PENDING"]


def _assert_harvest_valid_peer_completed(store, good_id):
    row = _raw_job(store, good_id)
    assert row["state"] == "COMPLETED"
    assert row["post_attempted"] == 1 and type(row["post_attempted"]) is int
    assert row["result_json"] is not None
    crawls = _raw_crawls(store, good_id)
    assert [crawl["state"] for crawl in crawls] == ["SUCCESS"]
    assert all(crawl["result_json"] for crawl in crawls)


@pytest.mark.parametrize("raw", [0.5, 2, "bad"])
def test_r4_f1_harvest_only_corrupt_post_quarantines_job_and_completes_valid_peer(
    tmp_path, raw
):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = _lease(store)
    bad_id, _ = _seed_submitted_job(
        store,
        token,
        key="r4-f1:harvest-bad",
        task="f1-harvest-bad",
        url="https://comix.example/f1-harvest-bad",
    )
    good_id, _ = _seed_submitted_job(
        store,
        token,
        key="r4-f1:harvest-good",
        task="f1-harvest-good",
        url="https://comix.example/f1-harvest-good",
    )
    _set_raw_post(store, bad_id, raw)
    bad_crawls_before = _raw_crawls(store, bad_id)
    store.release_lease(token)
    observed: list[list[int]] = []

    summary = run_harvest_only(
        store,
        ProcessLock(tmp_path / "harvest.lock"),
        _harvest_config(),
        _harvest_only_deps(observed),
    )

    assert summary.outcome != "FAILED", (summary.outcome, summary.error)
    assert summary.error is None
    assert observed and bad_id in observed[0] and good_id in observed[0]
    assert int(summary.counters.get("harvest_conflicts", 0)) >= 1
    _assert_harvest_corrupt_job_quarantined(store, bad_id, raw, bad_crawls_before)
    _assert_harvest_valid_peer_completed(store, good_id)


@pytest.mark.parametrize("raw", [0.5, 2, "bad"])
def test_r4_f1_drain_corrupt_post_quarantines_job_and_completes_valid_peer(
    tmp_path, raw
):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = _lease(store)
    bad_id, _ = _seed_submitted_job(
        store,
        token,
        key="r4-f1:drain-bad",
        task="f1-drain-bad",
        url="https://comix.example/f1-drain-bad",
    )
    good_id, _ = _seed_submitted_job(
        store,
        token,
        key="r4-f1:drain-good",
        task="f1-drain-good",
        url="https://comix.example/f1-drain-good",
    )
    _set_raw_post(store, bad_id, raw)
    bad_crawls_before = _raw_crawls(store, bad_id)
    store.release_lease(token)
    observed: list[list[int]] = []

    summary = run_existing_remote_drain(
        store,
        ProcessLock(tmp_path / "drain.lock"),
        _harvest_config(),
        _harvest_only_deps(observed),
        max_iterations=10,
    )

    assert summary.outcome != "FAILED", (summary.outcome, summary.error)
    assert summary.error is None
    assert observed and bad_id in observed[0] and good_id in observed[0]
    assert int(summary.counters.get("harvest_conflicts", 0)) >= 1
    assert int(summary.counters.get("drain_completed", 0)) >= 1
    _assert_harvest_corrupt_job_quarantined(store, bad_id, raw, bad_crawls_before)
    _assert_harvest_valid_peer_completed(store, good_id)


@pytest.mark.parametrize("raw", [0.5, 2, "bad"])
def test_r4_f1_incremental_tick_corrupt_harvest_evidence_is_isolated(tmp_path, raw):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = _lease(store)
    bad_id, _ = _seed_submitted_job(
        store,
        token,
        key="r4-f1:tick-bad",
        task="f1-tick-bad",
        url="https://comix.example/f1-tick-bad",
    )
    good_id, _ = _seed_submitted_job(
        store,
        token,
        key="r4-f1:tick-good",
        task="f1-tick-good",
        url="https://comix.example/f1-tick-good",
    )
    _set_raw_post(store, bad_id, raw)
    bad_crawls_before = _raw_crawls(store, bad_id)
    store.release_lease(token)
    observed: list[list[int]] = []
    deps = _harvest_only_deps(observed)
    deps.submit_crawl = None
    deps.plan_crawl = None
    deps.finalize_crawl_plan = None

    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "tick.lock"),
        _harvest_config(),
        deps,
        skip_discovery=True,
    )

    assert summary.outcome != "FAILED", (summary.outcome, summary.error)
    assert summary.error is None
    assert observed and bad_id in observed[0] and good_id in observed[0]
    assert int(summary.counters.get("harvest_conflicts", 0)) >= 1
    _assert_harvest_corrupt_job_quarantined(store, bad_id, raw, bad_crawls_before)
    _assert_harvest_valid_peer_completed(store, good_id)
