"""Offline regressions for reuse of STEP1-owned Batch priority evidence."""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.services.batch_zhaoshang_adapter import CnncBatchZhaoshangAdapter
from app.services import customer_prewarm_dispatch as dispatch_module
from app.services.customer_prewarm_dispatch import (
    dispatch_single_candidate_exact,
    run_prewarm_dispatch_pass,
)
from app.services.customer_prewarm_store import (
    CACHE_STATUS_CACHE_HIT,
    CACHE_STATUS_PENDING_PREWARM,
    CACHE_STATUS_REMOTE_REUSED,
    CustomerPrewarmStore,
)
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
from app.services.legacy_zhaoshang_adapter import CrawlRequest
from app.services.shared_crawl_cache import SharedCrawlCache
from scripts.zhaoshang_mall_mapping import ZhaoshangMallMapping
from tests.test_customer_prewarm_dispatch_exact import (
    COMIX,
    _CountingAdapter,
    seed_remote_work,
)


TODAY = "2026-10-08"
YESTERDAY = "2026-10-07"
URL = "https://item.jd.com/100001.html"
JD = ZhaoshangMallMapping(
    mall_name="JD",
    source_id="SRC-JD",
    mall_key="jd",
    domains=("item.jd.com",),
    vendor_keywords=("jd",),
)
CONFIRMED = {
    "priority_status": "CONFIRMED",
    "schema": "central_control_sub",
    "expected_count": 2,
    "affected_rows": 1,
    "priority_updated": 1,
    "already_highest": 1,
    "already_completed": 0,
    "already_failed": 0,
}


class _NoRemoteCalls:
    def prepare_job(self, *_args, **_kwargs):
        raise AssertionError("Batch reuse must not enter the legacy adapter")

    def submit(self, *_args, **_kwargs):
        raise AssertionError("Batch reuse must not submit")

    def prioritize(self, *_args, **_kwargs):
        raise AssertionError("Batch reuse must not prioritize")


def _setup(tmp_path, *, owning_day=TODAY, state="SUBMITTED", proof=CONFIRMED,
           purpose="price-audit", candidate_status=CACHE_STATUS_CACHE_HIT):
    root = tmp_path / "runtime"
    prewarm = CustomerPrewarmStore(root / "customer_prewarm.sqlite3")
    cache = SharedCrawlCache(root / "shared_crawl_cache.sqlite3")
    candidate = prewarm.upsert_link("doc-1", URL, mall="jd", business_date=TODAY)
    candidate_id = int(candidate["candidate"]["id"])
    prewarm.record_candidate_result(candidate_id, cache_status=CACHE_STATUS_PENDING_PREWARM)
    if candidate_status == CACHE_STATUS_CACHE_HIT:
        prewarm.record_candidate_result(candidate_id, cache_status=candidate_status)
    prepared = CnncBatchZhaoshangAdapter().prepare_jobs(
        owning_day,
        [
            CrawlRequest("jd", "SRC-JD", "JD", "100001", URL, "batch-url-v1"),
            CrawlRequest("jd", "SRC-JD", "JD", "100002",
                         "https://item.jd.com/100002.html", "batch-url-v1"),
        ],
        source_ids=["step1-doc-1", "step1-doc-2"],
        purpose=purpose,
    ).jobs[0]
    paths = runtime_paths(owning_day, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(owning_day)
    token = store.acquire_lease(owning_day, "offline-seeder", 120)
    try:
        crawls = [
            store.ensure_crawl_work(
                token, request.mall_key, request.sku_id, request.url,
                request.backend_version, f"fp-{index}", source_id=source_id,
            )
            for index, (request, source_id) in enumerate(
                zip(prepared.requests, prepared.source_ids, strict=True)
            )
        ]
        job = store.prepare_remote_intent(
            token, prepared.logical_job_key, prepared.task_name, prepared.payload_sha256,
            mall_key="jd", payload_json=prepared.durable_payload(),
        )
        job_id = int(job["id"])
        store.link_crawl_work_batch_to_remote_job(token, [int(c["id"]) for c in crawls], job_id)
        store.claim_remote_submission(token, job_id)
        store.mark_submit_unknown(token, job_id, "offline exact identity fixture")
        store.reconcile_batch_remote_job_and_crawl_work(
            token, job_id, remote_identity=prepared.remote_identity.durable_value(),
        )
        if state != "PRIORITY_PENDING":
            store.confirm_batch_remote_job_priority_and_crawl_work(
                token, job_id, remote_identity=prepared.remote_identity.durable_value(),
                result=proof,
            )
        with sqlite3.connect(paths.state_path) as connection:
            connection.execute(
                "UPDATE remote_jobs SET state=?, result_json=? WHERE id=?",
                (state, json.dumps(proof) if proof is not None else None, job_id),
            )
            connection.execute(
                "UPDATE crawl_work SET state=? WHERE remote_job_id=?", (state, job_id),
            )
    finally:
        store.release_lease(token)
    if owning_day != TODAY:
        today_store = DailyAuditStore(runtime_paths(TODAY, root).state_path)
        today_store.ensure_run(TODAY)
        prewarm.record_remote_job_link(owning_day, candidate_id, job_id, "customer-prewarm-zhaoshang")
    if candidate_status == CACHE_STATUS_REMOTE_REUSED:
        prewarm.record_candidate_result(candidate_id, cache_status=candidate_status, remote_job_id=job_id)
        prewarm.record_remote_job_link(owning_day, candidate_id, job_id, "customer-prewarm-zhaoshang")
    return root, prewarm, cache, candidate_id, paths, job_id


def _dispatch(fixture):
    root, prewarm, cache, candidate_id, _paths, _job_id = fixture
    return dispatch_single_candidate_exact(
        prewarm, cache, business_date=TODAY, runtime_root=root, candidate_id=candidate_id,
        mappings=[JD], adapter=_NoRemoteCalls(),
    )


@pytest.mark.parametrize("owning_day", [TODAY, YESTERDAY])
@pytest.mark.parametrize("state", ["SUBMITTED", "RUNNING", "EXPORTED"])
def test_exact_step1_batch_reuses_prior_proof_without_legacy_reconstruction(tmp_path, owning_day, state):
    fixture = _setup(tmp_path, owning_day=owning_day, state=state)
    paths, job_id = fixture[-2:]
    before = DailyAuditStore(paths.state_path).get_remote_job(job_id)

    result = _dispatch(fixture)

    assert result["phase_errors"] == []
    assert result["outcome"] == "REUSED"
    assert result["priority_proven"] is True
    assert result["priority_boosted"] == 0
    assert result["priority_unconfirmed"] == 0
    assert result["priority_evidence_reused"] == 1
    assert result["cross_day"] is (owning_day != TODAY)
    assert DailyAuditStore(paths.state_path).get_remote_job(job_id) == before


@pytest.mark.parametrize("owning_day", [TODAY, YESTERDAY])
def test_prior_proof_reuse_never_constructs_live_adapters(tmp_path, monkeypatch, owning_day):
    fixture = _setup(tmp_path, owning_day=owning_day)
    root, prewarm, cache, candidate_id, *_ = fixture

    def forbidden_factory(*_args, **_kwargs):
        raise AssertionError("read-only proof reuse must not construct live adapters")

    monkeypatch.setattr(dispatch_module, "CnncLegacyZhaoshangAdapter", forbidden_factory)
    monkeypatch.setattr(dispatch_module, "build_customer_prewarm_batch_facade", forbidden_factory)

    result = dispatch_single_candidate_exact(
        prewarm, cache, business_date=TODAY, runtime_root=root, candidate_id=candidate_id,
        mappings=[JD],
    )

    assert result["phase_errors"] == []
    assert result["priority_proven"] is True
    assert result["priority_evidence_reused"] == 1


@pytest.mark.parametrize("owning_day", [TODAY, YESTERDAY])
@pytest.mark.parametrize("field,value", [
    ("logical_key", "drifted-key"),
    ("payload_hash", "drifted-hash"),
    ("task_name", "drifted-name"),
    ("remote_identity", "jd|legacy-task|legacy-number"),
])
def test_prior_proof_cannot_override_durable_identity_drift(tmp_path, owning_day, field, value):
    fixture = _setup(tmp_path, owning_day=owning_day)
    paths, job_id = fixture[-2:]
    with sqlite3.connect(paths.state_path) as connection:
        connection.execute(f"UPDATE remote_jobs SET {field}=? WHERE id=?", (value, job_id))

    result = _dispatch(fixture)

    assert result["outcome"] == "REUSED"
    assert result["priority_proven"] is False
    assert result["priority_unconfirmed"] == 1
    assert result["priority_evidence_reused"] == 0
    assert result["priority_boosted"] == 0
    assert len(result["phase_errors"]) == 1
    assert "AssertionError" not in result["phase_errors"][0]


@pytest.mark.parametrize("owning_day", [TODAY, YESTERDAY])
@pytest.mark.parametrize("state", ["SUBMITTED", "PRIORITY_PENDING"])
@pytest.mark.parametrize("proof", [None, {}, {"priority_status": "PENDING"}])
def test_missing_batch_priority_proof_is_unconfirmed_without_any_remote_call(tmp_path, owning_day, state, proof):
    fixture = _setup(tmp_path, owning_day=owning_day, state=state, proof=proof)

    result = _dispatch(fixture)

    assert result["phase_errors"] == []
    assert result["outcome"] == "REUSED"
    assert result["priority_proven"] is False
    assert result["priority_unconfirmed"] == 1
    assert result["priority_boosted"] == 0
    assert result["priority_evidence_reused"] == 0


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "not_allowlisted"},
        {"expected_count": 1},
        {"expected_count": True},
        {"affected_rows": True},
        {"affected_rows": -1},
        {"affected_rows": 3},
        {"affected_rows": 0},
        {"affected_rows": 2},
        {"priority_updated": "1"},
        {"already_highest": 0},
        {"already_completed": -1},
        {"already_failed": 0.0},
    ],
)
def test_incomplete_or_inconsistent_batch_proof_never_reports_proven(tmp_path, change):
    fixture = _setup(tmp_path, proof={**CONFIRMED, **change})

    result = _dispatch(fixture)

    assert result["priority_proven"] is False
    assert result["priority_unconfirmed"] == 1
    assert result["priority_boosted"] == 0


@pytest.mark.parametrize("missing_key", tuple(CONFIRMED))
def test_every_prior_confirmation_field_is_required(tmp_path, missing_key):
    fixture = _setup(tmp_path, proof={key: value for key, value in CONFIRMED.items() if key != missing_key})

    result = _dispatch(fixture)

    assert result["priority_proven"] is False
    assert result["priority_unconfirmed"] == 1


@pytest.mark.parametrize("proof", [
    {**CONFIRMED, "affected_rows": 0, "priority_updated": 0, "already_highest": 2},
    {**CONFIRMED, "affected_rows": 2, "priority_updated": 0, "already_highest": 0,
     "already_completed": 1, "already_failed": 1},
])
def test_idempotent_and_terminal_race_prior_proofs_remain_valid(tmp_path, proof):
    result = _dispatch(_setup(tmp_path, proof=proof))

    assert result["phase_errors"] == []
    assert result["priority_proven"] is True
    assert result["priority_boosted"] == 0
    assert result["priority_evidence_reused"] == 1


@pytest.mark.parametrize("purpose", ["step3-no-push", "legacy-step1-manual"])
def test_non_step1_batch_proof_does_not_expand_dispatcher_ownership(tmp_path, purpose):
    result = _dispatch(_setup(tmp_path, purpose=purpose))

    assert result["priority_proven"] is False
    assert result["priority_unconfirmed"] == 1
    assert result["priority_boosted"] == 0


@pytest.mark.parametrize("state", ["SUBMITTED", "PRIORITY_PENDING"])
def test_phase4_deduplicates_generic_batch_priority_accounting(tmp_path, state):
    fixture = _setup(tmp_path, state=state, candidate_status=CACHE_STATUS_REMOTE_REUSED)
    root, prewarm, cache, *_ = fixture

    result = run_prewarm_dispatch_pass(
        prewarm, cache, business_date=TODAY, runtime_root=root, mappings=[JD],
        adapter=_NoRemoteCalls(),
    )

    assert not any("KeyError" in error or "AssertionError" in error for error in result["phase_errors"])
    assert result["priority_boosted"] == 0
    assert result["priority_unconfirmed"] == (1 if state == "PRIORITY_PENDING" else 0)
    assert result["priority_evidence_reused"] == (0 if state == "PRIORITY_PENDING" else 1)


class _PriorityRaises(_CountingAdapter):
    def prioritize(self, *_args, **_kwargs):
        raise RuntimeError("offline priority failure")


@pytest.mark.parametrize("owning_day", [TODAY, YESTERDAY])
def test_legacy_reuse_exception_counts_once_as_unconfirmed(tmp_path, owning_day):
    root = tmp_path / "runtime"
    prewarm = CustomerPrewarmStore(root / "customer_prewarm.sqlite3")
    cache = SharedCrawlCache(root / "shared_crawl_cache.sqlite3")
    url = "https://qx.com/offline-priority-failure.html"
    _paths, job_id = seed_remote_work(
        root, owning_day, _CountingAdapter(), mapping=COMIX, url=url,
        remote_identity="comix|task-1|number-1",
    )
    candidate_id = int(prewarm.upsert_link("doc-1", url, mall="comix")["candidate"]["id"])
    prewarm.record_candidate_result(candidate_id, cache_status=CACHE_STATUS_PENDING_PREWARM)
    prewarm.record_candidate_result(candidate_id, cache_status=CACHE_STATUS_CACHE_HIT)
    if owning_day != TODAY:
        DailyAuditStore(runtime_paths(TODAY, root).state_path).ensure_run(TODAY)
        prewarm.record_remote_job_link(owning_day, candidate_id, job_id, "customer-prewarm-zhaoshang")

    result = dispatch_single_candidate_exact(
        prewarm, cache, business_date=TODAY, runtime_root=root, candidate_id=candidate_id,
        mappings=[COMIX], adapter=_PriorityRaises(),
    )

    assert result["outcome"] == "REUSED"
    assert result["priority_proven"] is False
    assert result["priority_unconfirmed"] == 1
    assert result["priority_boosted"] == 0
    assert sum("offline priority failure" in error for error in result["phase_errors"]) == 1
