"""R4 main-agent independent counterexamples (not authored by the fix agents).

Only isolated tmp SQLite and synthetic callback boundaries are used.  These
tests deliberately drive the real Store and the real _submit recovery loop so
that an implementation which repairs only a display/helper layer cannot pass.
"""
from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime

import pytest

from app.services.daily_audit_store import (
    DailyAuditStore,
    StaleLease,
    RemoteIntentConflict,
)
from app.services.customer_prewarm_dispatch import find_remote_work_for_url
from app.workflows.incremental_price_audit import (
    TickBudget,
    TickConfig,
    TickDependencies,
    _submit,
)

DATE = "2026-12-22"


def _seed_intent(
    store: DailyAuditStore,
    token,
    *,
    key: str = "r4-main:comix:1",
    task: str = "r4-main-task-1",
    urls: tuple[str, ...] = ("https://comix.example/r4-main-1",),
    sku_prefix: str = "r4-sku",
    payload_json=None,
):
    job = store.prepare_remote_intent(
        token,
        key,
        task,
        f"payload-{task}",
        mall_key="comix",
        payload_json=payload_json if payload_json is not None else {"requests": []},
    )
    crawls = []
    for index, url in enumerate(urls):
        crawl = store.ensure_crawl_work(
            token,
            "comix",
            f"{sku_prefix}-{index}",
            url,
            "legacy-v1",
            f"{task}-fp-{index}",
            source_id=f"r4-main-source-{index}",
        )
        crawls.append(crawl)
    store.link_crawl_work_batch_to_remote_job(
        token, [int(crawl["id"]) for crawl in crawls], int(job["id"])
    )
    return int(job["id"]), [int(crawl["id"]) for crawl in crawls]


def _set_raw_post(store: DailyAuditStore, job_id: int, value) -> tuple[object, str]:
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
    try:
        connection.row_factory = sqlite3.Row
        return dict(
            connection.execute(
                "SELECT * FROM remote_jobs WHERE id=?", (job_id,)
            ).fetchone()
        )
    finally:
        connection.close()


def _submit_once(store, token, *, calls: list[int], result_identity="r4-remote-1"):
    def submit_crawl(claim, crawls, timeout):
        calls.append(int(claim["id"]))
        assert crawls and all(int(c["remote_job_id"]) == int(claim["id"]) for c in crawls)
        return {"remote_identity": result_identity, "state": "SUBMITTED"}

    deps = TickDependencies(
        discover=lambda _timeout: pytest.fail("independent _submit must not discover"),
        submit_crawl=submit_crawl,
        wall_clock=lambda: datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
    )
    config = TickConfig(business_date=DATE)
    budget = TickBudget(time.monotonic(), 30.0, 0.0, time.monotonic)
    counters: dict[str, int] = {
        "crawl_submitted": 0,
        "submit_unknown": 0,
        "submit_not_attempted": 0,
        "submit_paused": 0,
    }
    return _submit(store, token, [], config, deps, budget, counters)


def _lease(store):
    return store.acquire_lease(DATE, "r4-main-independent", 300)


@pytest.mark.parametrize(
    "raw,expected_type,expected_value",
    [
        (0.5, "real", 0.5),
        (-0.5, "real", -0.5),
        (2, "integer", 2),
        (-1, "integer", -1),
        (2.5, "real", 2.5),
        ("", "text", ""),
        ("bad", "text", "bad"),
        ("0.5", "real", 0.5),
    ],
)
def test_r4_main_invalid_persisted_post_never_reaches_real_submit(
    tmp_path, raw, expected_type, expected_value
):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token)
    stored, kind = _set_raw_post(store, job_id, raw)
    # SQLite affinity is part of the contract: prove what was actually read back.
    assert kind == expected_type
    assert stored == expected_value and type(stored) is type(expected_value)
    before = _raw_job(store, job_id)

    calls: list[int] = []
    _submit_once(store, token, calls=calls)

    assert calls == []
    after = _raw_job(store, job_id)
    assert after["state"] == "SUBMIT_INTENT"
    assert after["post_attempted"] == before["post_attempted"]
    assert type(after["post_attempted"]) is type(before["post_attempted"])
    assert after["updated_at"] == before["updated_at"]
    assert after["remote_identity"] is None
    store.release_lease(token)


def test_r4_main_store_mapping_never_coerces_noncanonical_to_false_or_true():
    valid0 = DailyAuditStore._row({"post_attempted": 0})
    valid1 = DailyAuditStore._row({"post_attempted": 1})
    assert valid0["post_attempted"] is False
    assert valid1["post_attempted"] is True
    for raw in (False, True, 0.0, 1.0, 0.5, -0.5, -1, 2, "", "0.5", "bad", None, [], {}):
        mapped = DailyAuditStore._row({"post_attempted": raw})["post_attempted"]
        assert mapped not in (0, 1, False, True), (raw, mapped)
        assert bool(mapped) is True, (raw, mapped)


def test_r4_main_claim_refuses_identity_already_present_even_when_marker_zero(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(store, token)
    connection = sqlite3.connect(str(store.path))
    try:
        # Inconsistent but plausible database corruption: a prior remote
        # identity already exists while the intent marker is still canonical 0.
        connection.execute(
            "UPDATE remote_jobs SET remote_identity=? WHERE id=?",
            ("already-bound|1|2", job_id),
        )
        connection.commit()
    finally:
        connection.close()
    calls: list[int] = []
    _submit_once(store, token, calls=calls)
    assert calls == []
    row = _raw_job(store, job_id)
    assert row["post_attempted"] == 0
    assert row["state"] == "SUBMIT_INTENT"
    store.release_lease(token)


def test_r4_main_real_claim_release_unknown_and_lost_lease_boundaries(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)

    # Canonical 0 dispatches exactly once and persists integer 1.
    job_ok, _ = _seed_intent(store, token, key="r4-main:ok", task="r4-main-ok")
    calls: list[int] = []
    _submit_once(store, token, calls=calls, result_identity="r4-remote-ok")
    assert calls == [job_ok]
    row = _raw_job(store, job_ok)
    assert row["post_attempted"] == 1 and type(row["post_attempted"]) is int
    assert row["state"] == "SUBMITTED"
    _submit_once(store, token, calls=calls, result_identity="r4-remote-ok")
    assert calls == [job_ok]

    # Explicit pre-send release of a burned canonical claim makes it claimable
    # again; the next real submit happens exactly once.
    job_release, _ = _seed_intent(
        store, token, key="r4-main:release", task="r4-main-release",
        urls=("https://comix.example/r4-main-release",), sku_prefix="r4-release",
    )
    claimed = store.claim_remote_submission(token, job_release)
    assert claimed is not None and _raw_job(store, job_release)["post_attempted"] == 1
    released = store.release_remote_submission_claim(token, job_release, "fixture pre-send failure")
    assert released is not None and _raw_job(store, job_release)["post_attempted"] == 0
    _submit_once(store, token, calls=calls, result_identity="r4-remote-release")
    assert calls[-1] == job_release and len(calls) == 2

    # After a durable claim, an uncertain outcome cannot be retreated or sent.
    job_unknown, _ = _seed_intent(
        store, token, key="r4-main:unknown", task="r4-main-unknown",
        urls=("https://comix.example/r4-main-unknown",), sku_prefix="r4-unknown",
    )
    assert store.claim_remote_submission(token, job_unknown) is not None
    unknown = store.mark_submit_unknown(token, job_unknown, "simulated timeout after send")
    assert unknown["state"] == "SUBMIT_UNKNOWN"
    with pytest.raises(RemoteIntentConflict):
        store.release_remote_submission_claim(token, job_unknown, "must not reset")
    assert _raw_job(store, job_unknown)["post_attempted"] == 1
    _submit_once(store, token, calls=calls, result_identity="r4-remote-unknown")
    assert calls == [job_ok, job_release]

    # A stale lease fails before any external callback or marker mutation.
    job_stale, _ = _seed_intent(
        store, token, key="r4-main:stale", task="r4-main-stale",
        urls=("https://comix.example/r4-main-stale",), sku_prefix="r4-stale",
    )
    store.force_lease_expiry_for_test(DATE)
    fresh = store.acquire_lease(DATE, "r4-main-new-owner", 300)
    with pytest.raises(StaleLease):
        _submit_once(store, token, calls=calls, result_identity="r4-remote-stale")
    assert calls == [job_ok, job_release]
    assert _raw_job(store, job_stale)["post_attempted"] == 0
    store.release_lease(fresh)


@pytest.mark.parametrize("raw,kind", [(0.5, "real"), (-0.5, "real"), ("bad", "text")])
def test_r4_main_invalid_marker_cannot_unpost_and_supersede_prewarm_intent(tmp_path, raw, kind):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    requests = [
        {
            "mall_key": "comix",
            "sku_id": f"zhpq-r4-main-{index}",
            "url": f"https://comix.example/r4-supersede-{index}",
            "backend_version": "legacy-v1",
        }
        for index in range(2)
    ]
    job_id, crawl_ids = _seed_intent(
        store,
        token,
        key="r4-main:supersede",
        task="r4-main-supersede",
        urls=tuple(row["url"] for row in requests),
        sku_prefix="zhpq-r4-main",
        payload_json={"requests": requests},
    )
    stored, actual_kind = _set_raw_post(store, job_id, raw)
    assert actual_kind == kind and stored == raw

    before_job = _raw_job(store, job_id)
    connection = sqlite3.connect(str(store.path))
    connection.row_factory = sqlite3.Row
    try:
        rows_before = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM crawl_work WHERE remote_job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        ]
    finally:
        connection.close()

    try:
        retired = store.supersede_unposted_prewarm_intent(
            token, job_id, [int(crawl_ids[1])], "fixture unposted group changed"
        )
    except RemoteIntentConflict:
        retired = False
    assert retired is False
    assert _raw_job(store, job_id) == before_job
    connection = sqlite3.connect(str(store.path))
    connection.row_factory = sqlite3.Row
    try:
        rows_after = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM crawl_work WHERE remote_job_id=? ORDER BY id", (job_id,)
            ).fetchall()
        ]
    finally:
        connection.close()
    assert rows_after == rows_before
    assert [row["state"] for row in rows_after] == ["PENDING", "PENDING"]
    store.release_lease(token)


@pytest.mark.parametrize("raw,kind", [(0.5, "real"), (-0.5, "real"), ("bad", "text")])
def test_r4_main_prewarm_probe_reports_invalid_intent_as_unfinished(tmp_path, raw, kind):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    token = _lease(store)
    job_id, _ = _seed_intent(
        store,
        token,
        key="r4-main:probe",
        task="r4-main-probe",
        urls=("https://comix.example/r4-main-probe",),
        sku_prefix="r4-probe",
    )
    stored, actual_kind = _set_raw_post(store, job_id, raw)
    assert actual_kind == kind and stored == raw

    probe = find_remote_work_for_url(
        store.path,
        "comix",
        "https://comix.example/r4-main-probe",
        "legacy-v1",
        remote_job_id=job_id,
    )

    assert probe is not None
    unfinished = probe["unfinished_bound"]
    assert unfinished is not None and int(unfinished["job"]["id"]) == job_id
    assert unfinished["job"]["state"] == "SUBMIT_INTENT"
    assert unfinished["job"]["post_attempted"] not in (0, 1, False, True)
    assert kind in ("real", "text")
    store.release_lease(token)
