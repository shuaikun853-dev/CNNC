"""WP3 RED-first tests: crawl result recovery and terminal-job leftover sweeps.

Contract under test:
* ``_harvest_batch`` must never advance a linked crawl row to a job completion
  state while its ``result_json`` is NULL.  Uncovered rows are either
  backfilled from an exact same-job sibling result or parked in
  ``MANUAL_REQUIRED`` with durable diagnostic evidence.
* A bounded sweep reconciles rows whose remote job is already terminal but
  whose crawl work was left in an attempted state (the crash window between
  job reconciliation and the bulk crawl advance).
* Bulk crawl-state transitions never overwrite ``MANUAL_REQUIRED`` rows.
* force-finalize's incomplete-task manifest lists stranded crawl rows of
  terminal jobs, not only in-flight job rows.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import sqlite3

import pytest

from app.services.daily_audit_store import DailyAuditStore, ProcessLock
from app.workflows.incremental_price_audit import (
    TickBudget,
    TickConfig,
    TickDependencies,
    _harvest,
    run_harvest_only,
    run_incremental_tick,
)


DATE = "2026-08-11"


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def monotonic(self) -> float:
        return self.value


def _config(*, budget: float = 60.0, reserve: float = 10.0) -> TickConfig:
    return TickConfig(
        business_date=DATE,
        runtime_budget_seconds=budget,
        heavy_work_reserve_seconds=reserve,
        lease_ttl_seconds=90,
        harvest_batch_size=6,
    )


def _store(tmp_path) -> DailyAuditStore:
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    return store


def _token(store: DailyAuditStore):
    return store.acquire_lease(DATE, "test", 300)


def _seed_job(store, token, *, index=1, state="SUBMITTED", crawls=()):
    job = store.prepare_remote_intent(
        token, f"job-{index}", f"task-{index}", f"payload-{index}", mall_key="mall-a"
    )
    store.claim_remote_submission(token, int(job["id"]))
    identity = f"mall-a|task-{index}|number-{index}"
    job = store.reconcile_remote_job(
        token, int(job["id"]), remote_identity=identity, state=state
    )
    rows = []
    for ordinal, spec in enumerate(crawls):
        crawl = store.ensure_crawl_work(
            token,
            "mall-a",
            spec.get("sku", f"sku-{index}-{ordinal}"),
            spec.get("url", f"https://shop.example/{index}/{ordinal}"),
            spec.get("backend", "legacy-v1"),
            spec.get("fingerprint", f"fp-{index}-{ordinal}"),
            source_id=spec.get("source_id", f"doc-{index}-{ordinal}"),
        )
        store.link_crawl_work_to_remote_job(token, int(crawl["id"]), int(job["id"]))
        rows.append(crawl)
    return job, rows


def _result(value: str = "9.9") -> dict:
    return {
        "page_price_status": "OK",
        "page_price_value": value,
        "page_price_source": "batch_sql:mall-a",
    }


def _run_harvest(store, token, harvest, *, counters=None):
    budget = TickBudget(0.0, 600.0, 30.0, lambda: 0.0)
    counters = counters or {"crawl_harvested": 0, "late_remote_ignored": 0}
    deps = TickDependencies(discover=lambda timeout: None, harvest=harvest)
    _harvest(store, token, deps, budget, counters, _config())
    return counters


def _force_manual(store, crawl_work_id: int, reason: str = "identity conflict") -> None:
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE crawl_work SET state='MANUAL_REQUIRED', result_json=NULL, error_text=? WHERE id=?",
            (reason, crawl_work_id),
        )


def _assert_no_stranded_rows(store) -> None:
    with sqlite3.connect(store.path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT c.id AS crawl_id, c.state AS crawl_state,
                      c.result_json AS result_json, c.remote_job_id AS remote_job_id,
                      j.state AS job_state
               FROM crawl_work c
               LEFT JOIN remote_jobs j ON j.id = c.remote_job_id"""
        ).fetchall()
    for row in rows:
        if row["remote_job_id"] is None or str(row["job_state"]) != "COMPLETED":
            continue
        crawl_id = int(row["crawl_id"])
        assert not (
            str(row["crawl_state"]) == "COMPLETED" and row["result_json"] is None
        ), f"crawl {crawl_id} is COMPLETED with NULL result"
        assert str(row["crawl_state"]) not in {
            "SUBMITTED",
            "RUNNING",
            "EXPORTED",
            "RETRYABLE_FAILED",
            "SUBMIT_UNKNOWN",
        }, f"crawl {crawl_id} is still {row['crawl_state']} on a COMPLETED job"


# --------------------------------------------------------------------------- #
# A1 — never advance an uncovered row to COMPLETED + NULL
# --------------------------------------------------------------------------- #
def test_uncovered_row_is_not_advanced_to_completed_with_null_result(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    job, (first, second) = _seed_job(
        store,
        token,
        crawls=(
            {"sku": "sku-a", "url": "https://shop.example/a"},
            {"sku": "sku-b", "url": "https://shop.example/b"},
        ),
    )
    identity = str(job["remote_identity"])

    def harvest(jobs, timeout):
        return {
            int(job["id"]): {
                "remote_identity": identity,
                "state": "COMPLETED",
                "crawl_results": {str(first["id"]): _result()},
            }
        }

    counters = _run_harvest(store, token, harvest)
    rows = {int(row["id"]): row for row in store.list_crawl_work(token)}
    store.release_lease(token)

    assert rows[int(first["id"])]["state"] == "SUCCESS"
    uncovered = rows[int(second["id"])]
    assert not (
        uncovered["state"] == "COMPLETED" and uncovered["result_json"] is None
    ), "must never leave COMPLETED with NULL result"
    assert uncovered["state"] == "MANUAL_REQUIRED"
    assert uncovered["result_json"] is None
    assert "per-crawl result" in str(uncovered["error_text"])
    assert int(counters["crawl_unresolved_manual"]) == 1
    _assert_no_stranded_rows(store)


def test_uncovered_row_is_backfilled_from_exact_same_job_sibling(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    shared = {"sku": "sku-a", "url": "https://shop.example/a"}
    job, (first, second) = _seed_job(
        store,
        token,
        crawls=(
            {**shared, "source_id": "doc-1"},
            {**shared, "source_id": "doc-2"},
        ),
    )
    identity = str(job["remote_identity"])

    def harvest(jobs, timeout):
        return {
            int(job["id"]): {
                "remote_identity": identity,
                "state": "COMPLETED",
                "crawl_results": {str(first["id"]): _result()},
            }
        }

    counters = _run_harvest(store, token, harvest)
    rows = {int(row["id"]): row for row in store.list_crawl_work(token)}
    store.release_lease(token)

    follower = rows[int(second["id"])]
    assert follower["state"] == "SUCCESS"
    assert json.loads(follower["result_json"]) == _result()
    assert int(counters["crawl_backfilled"]) == 1


# --------------------------------------------------------------------------- #
# A2/A3 — terminal-job leftover sweep (tick + harvest-only), idempotent
# --------------------------------------------------------------------------- #
def _seed_crash_window(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    job, (crawl,) = _seed_job(
        store, token, crawls=({"sku": "sku-a", "url": "https://shop.example/a"},)
    )
    # Exactly the crash window: the remote job advanced to SUBMITTED, then the
    # job was reconciled to COMPLETED, but the bulk crawl advance never ran.
    store.advance_crawl_work_for_job(token, int(job["id"]), "SUBMITTED")
    store.reconcile_remote_job(
        token, int(job["id"]), remote_identity=str(job["remote_identity"]), state="COMPLETED"
    )
    assert store.get_crawl_work(int(crawl["id"]))["state"] == "SUBMITTED"
    store.release_lease(token)
    return store, job, crawl


def test_harvest_only_sweep_resolves_terminal_job_leftover_row(tmp_path):
    store, job, crawl = _seed_crash_window(tmp_path)
    clock = Clock()
    deps = TickDependencies(
        discover=lambda timeout: None,
        harvest=lambda jobs, timeout: {},
        monotonic=clock.monotonic,
        wall_clock=lambda: datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
    )
    summary = run_harvest_only(store, ProcessLock(tmp_path / "run.lock"), _config(), deps)
    token = _token(store)
    after = store.get_crawl_work(int(crawl["id"]))
    store.release_lease(token)

    assert summary.outcome == "HARVEST_NOTHING_ELIGIBLE"
    assert after["state"] == "MANUAL_REQUIRED"
    assert after["result_json"] is None
    assert "terminal remote job" in str(after["error_text"])
    assert int(summary.counters["terminal_crawl_manual"]) == 1
    _assert_no_stranded_rows(store)

    # Idempotent: a second sweep finds nothing to change.
    second = run_harvest_only(store, ProcessLock(tmp_path / "run.lock"), _config(), deps)
    token = _token(store)
    after_second = store.get_crawl_work(int(crawl["id"]))
    store.release_lease(token)
    assert after_second["state"] == "MANUAL_REQUIRED"
    assert int(second.counters["terminal_crawl_manual"]) == 0


def test_incremental_tick_sweep_resolves_terminal_job_leftover_row(tmp_path):
    store, job, crawl = _seed_crash_window(tmp_path)
    clock = Clock()
    deps = TickDependencies(
        discover=lambda timeout: None,
        harvest=lambda jobs, timeout: {},
        monotonic=clock.monotonic,
        wall_clock=lambda: datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
    )
    summary = run_incremental_tick(
        store,
        ProcessLock(tmp_path / "tick.lock"),
        _config(),
        deps,
        skip_discovery=True,
    )
    token = _token(store)
    after = store.get_crawl_work(int(crawl["id"]))
    store.release_lease(token)

    assert summary.outcome != "FAILED"
    assert after["state"] == "MANUAL_REQUIRED"
    assert int(summary.counters["terminal_crawl_manual"]) == 1
    _assert_no_stranded_rows(store)


def test_terminal_job_sweep_uses_sibling_result_when_exact(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    shared = {"sku": "sku-a", "url": "https://shop.example/a"}
    job, (first, second) = _seed_job(
        store,
        token,
        crawls=(
            {**shared, "source_id": "doc-1"},
            {**shared, "source_id": "doc-2"},
        ),
    )
    store.advance_crawl_work_for_job(token, int(job["id"]), "SUBMITTED")
    store.complete_crawl_work(token, int(first["id"]), _result())
    store.reconcile_remote_job(
        token, int(job["id"]), remote_identity=str(job["remote_identity"]), state="COMPLETED"
    )
    store.release_lease(token)

    clock = Clock()
    deps = TickDependencies(
        discover=lambda timeout: None,
        harvest=lambda jobs, timeout: {},
        monotonic=clock.monotonic,
        wall_clock=lambda: datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
    )
    summary = run_harvest_only(store, ProcessLock(tmp_path / "run.lock"), _config(), deps)
    token = _token(store)
    after = store.get_crawl_work(int(second["id"]))
    store.release_lease(token)

    assert after["state"] == "SUCCESS"
    assert json.loads(after["result_json"]) == _result()
    assert int(summary.counters["terminal_crawl_reconciled"]) == 1
    _assert_no_stranded_rows(store)


# --------------------------------------------------------------------------- #
# A4 — bulk crawl transitions never overwrite MANUAL_REQUIRED
# --------------------------------------------------------------------------- #
def _seed_manual_crawl(store, token, *, index=1, job_state="SUBMITTED"):
    job, (crawl,) = _seed_job(
        store, token, index=index, state=job_state, crawls=({"sku": "sku-a"},)
    )
    _force_manual(store, int(crawl["id"]))
    return job, crawl


def _advance(store, token, job, crawl):
    store.advance_crawl_work_for_job(token, int(job["id"]), "EXPORTED")


def _reconcile_unknown(store, token, job, crawl):
    store.reconcile_remote_job_and_crawl_work(
        token, int(job["id"]), remote_identity="mall-a|task-new|number-new"
    )


def _confirm_priority(store, token, job, crawl):
    store.confirm_remote_job_priority_and_crawl_work(
        token, int(job["id"]), remote_identity=str(job["remote_identity"])
    )


def _reconcile_batch_unknown(store, token, job, crawl):
    store.reconcile_batch_remote_job_and_crawl_work(
        token, int(job["id"]), remote_identity="mall-a|batch-task|batch-number"
    )


def _confirm_batch_priority(store, token, job, crawl):
    store.confirm_batch_remote_job_priority_and_crawl_work(
        token, int(job["id"]), remote_identity=str(job["remote_identity"])
    )


def _seed_identityless_unknown_job(store, token, *, index=1):
    """Job that burned its POST claim but never learned a remote identity."""
    job = store.prepare_remote_intent(
        token, f"job-{index}", f"task-{index}", f"payload-{index}", mall_key="mall-a"
    )
    store.claim_remote_submission(token, int(job["id"]))
    store.mark_submit_unknown(
        token, int(job["id"]), "interrupted after POST dispatch"
    )
    crawl = store.ensure_crawl_work(
        token,
        "mall-a",
        "sku-a",
        "https://shop.example/a",
        "legacy-v1",
        f"fp-{index}",
        source_id=f"doc-{index}",
    )
    store.link_crawl_work_to_remote_job(token, int(crawl["id"]), int(job["id"]))
    _force_manual(store, int(crawl["id"]))
    return store.get_remote_job(int(job["id"])), crawl


@pytest.mark.parametrize(
    ("method", "seed_kind", "patched_batch"),
    [
        (_advance, "exported", False),
        (_reconcile_unknown, "identityless_unknown", False),
        (_confirm_priority, "priority_pending", False),
        (_reconcile_batch_unknown, "identityless_unknown", True),
        (_confirm_batch_priority, "priority_pending_batch", True),
    ],
    ids=[
        "advance_crawl_work_for_job",
        "reconcile_remote_job_and_crawl_work",
        "confirm_remote_job_priority_and_crawl_work",
        "reconcile_batch_remote_job_and_crawl_work",
        "confirm_batch_remote_job_priority_and_crawl_work",
    ],
)
def test_bulk_crawl_transitions_never_overwrite_manual_review_rows(
    tmp_path, monkeypatch, method, seed_kind, patched_batch
):
    store = _store(tmp_path)
    token = _token(store)
    if patched_batch:
        monkeypatch.setattr(
            store,
            "_validate_batch_remote_identity",
            lambda job, identity: identity,
            raising=False,
        )
    if seed_kind == "identityless_unknown":
        job, crawl = _seed_identityless_unknown_job(store, token)
    elif seed_kind == "exported":
        job, (crawl,) = _seed_job(
            store, token, state="EXPORTED", crawls=({"sku": "sku-a"},)
        )
        _force_manual(store, int(crawl["id"]))
    elif seed_kind == "priority_pending":
        job, (crawl,) = _seed_job(
            store, token, state="PRIORITY_PENDING", crawls=({"sku": "sku-a"},)
        )
        _force_manual(store, int(crawl["id"]))
    elif seed_kind == "priority_pending_batch":
        job, (crawl,) = _seed_job(
            store, token, state="PRIORITY_PENDING", crawls=({"sku": "sku-a"},)
        )
        _force_manual(store, int(crawl["id"]))
        with sqlite3.connect(store.path) as connection:
            connection.execute(
                "UPDATE remote_jobs SET remote_identity=? WHERE id=?",
                ("mall-a|batch-task|batch-number", int(job["id"])),
            )
        job = store.get_remote_job(int(job["id"]))
    else:  # pragma: no cover - parametrization guard
        raise AssertionError(seed_kind)

    method(store, token, job, crawl)
    after = store.get_crawl_work(int(crawl["id"]))
    store.release_lease(token)

    assert after["state"] == "MANUAL_REQUIRED", (
        f"{method.__name__} overwrote a manual-review crawl row"
    )
    assert after["error_text"] == "identity conflict"


# --------------------------------------------------------------------------- #
# A6 — force-finalize incomplete-task manifest lists stranded rows
# --------------------------------------------------------------------------- #
def _collect_incomplete_tasks():
    # Imported lazily: the finalize module is concurrently edited by WP6, so a
    # transient inconsistent state must not break collection of the WP3 tests.
    from app.workflows.incremental_price_audit_finalize import (
        _collect_incomplete_tasks as collect,
    )

    return collect


def test_collect_incomplete_tasks_lists_terminal_job_stranded_rows(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    job, (crawl,) = _seed_job(
        store, token, crawls=({"sku": "sku-a", "url": "https://shop.example/a"},)
    )
    store.advance_crawl_work_for_job(token, int(job["id"]), "SUBMITTED")
    store.reconcile_remote_job(
        token, int(job["id"]), remote_identity=str(job["remote_identity"]), state="COMPLETED"
    )
    tasks = _collect_incomplete_tasks()(store, token)
    store.release_lease(token)

    matching = [
        task
        for task in tasks
        if int(task["remote_job_id"]) == int(job["id"])
    ]
    assert matching, "terminal job with a stranded crawl row must be listed"
    task = matching[0]
    assert task["remote_state"] == "COMPLETED"
    assert task["crawl_item_count"] == 1
    assert task["crawl_items"][0]["crawl_work_id"] == int(crawl["id"])
    assert task["crawl_items"][0]["crawl_state"] == "SUBMITTED"


def test_collect_incomplete_tasks_keeps_inflight_entries_and_adds_terminal(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    inflight, _ = _seed_job(
        store, token, index=1, state="SUBMITTED",
        crawls=({"sku": "sku-a", "url": "https://shop.example/a"},),
    )
    terminal, _ = _seed_job(
        store, token, index=2, state="SUBMITTED",
        crawls=({"sku": "sku-b", "url": "https://shop.example/b"},),
    )
    store.reconcile_remote_job(
        token, int(terminal["id"]), remote_identity=str(terminal["remote_identity"]), state="COMPLETED"
    )
    tasks = _collect_incomplete_tasks()(store, token)
    store.release_lease(token)

    job_ids = {int(task["remote_job_id"]) for task in tasks}
    assert int(inflight["id"]) in job_ids
    assert int(terminal["id"]) in job_ids
