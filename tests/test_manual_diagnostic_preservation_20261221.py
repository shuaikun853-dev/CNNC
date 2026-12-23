"""A later harvest summary must not erase the diagnostic that made a job manual."""

from __future__ import annotations

from app.services.daily_audit_store import DailyAuditStore

DATE = "2026-12-17"


def _manual_job(store: DailyAuditStore, token, reason: str):
    job = store.prepare_remote_intent(
        token, "logical-diagnostic", "task-diagnostic", "payload-hash",
        mall_key="mall-a", payload_json={},
    )
    store.claim_remote_submission(token, int(job["id"]))
    return store.mark_remote_manual(token, int(job["id"]), reason)


def test_record_harvest_without_error_keeps_existing_manual_diagnostic(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "diagnostic-test", 3600)
    job = _manual_job(store, token, "row is not highest priority")
    current = store.record_harvest(
        token,
        int(job["id"]),
        elapsed_seconds=1.0,
        max_attempts=120,
        max_elapsed_seconds=21600,
        error=None,
        phase="priority",
    )
    assert current["state"] == "MANUAL_REQUIRED"
    assert current["error_text"] == "row is not highest priority"
    store.release_lease(token)


def test_record_harvest_reaching_cap_without_cause_gets_an_explicit_stable_reason(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "diagnostic-cap-test", 3600)
    job = store.prepare_remote_intent(
        token, "logical-no-cause", "task-no-cause", "payload-hash",
        mall_key="mall-a", payload_json={},
    )
    store.claim_remote_submission(token, int(job["id"]))
    store.reconcile_remote_job(
        token, int(job["id"]), remote_identity="mall-a|task|number",
        state="PRIORITY_PENDING",
    )
    assert store.claim_harvest(
        token, int(job["id"]), max_attempts=1, max_elapsed_seconds=21600,
    ) is not None
    current = store.record_harvest(
        token,
        int(job["id"]),
        elapsed_seconds=1.0,
        max_attempts=1,
        max_elapsed_seconds=21600,
        error=None,
        phase="priority",
    )
    assert current["state"] == "MANUAL_REQUIRED"
    assert current["error_text"] == "priority limit reached"
    store.release_lease(token)
