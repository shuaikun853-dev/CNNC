"""A1 contract tests: cross-process login task ownership and publication fence."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from app.services import cnnc_login_coordinator as c
from app.services.daily_audit_store import ProcessLock


class FakeClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value = self.value + timedelta(seconds=seconds)


class FakeWorkers:
    def __init__(self) -> None:
        self.live: set[tuple[str, int]] = set()
        self.launched: list[c.LoginTask] = []

    def launch(self, spec: c.LoginTask):
        self.launched.append(spec)
        self.live.add((spec.attempt_id, spec.generation))
        return {}

    def is_live(self, task) -> bool:
        return (task["attempt_id"], task["generation"]) in self.live

    def die(self, attempt_id: str, generation: int) -> None:
        self.live.discard((attempt_id, generation))


def _coordinator(tmp_path, clock, workers, **kwargs):
    return c.LoginCoordinator(
        tmp_path / "coordinator",
        clock=clock,
        liveness_probe=workers.is_live,
        launcher=workers.launch,
        scope_key="test-session-scope",
        **kwargs,
    )


def _start_waiting(coordinator, clock, workers, key=None):
    started = coordinator.start_or_attach(
        origin="test", idempotency_key=key, credential_version_at_start="cred-v1"
    )
    task = started["task"]
    spec = workers.launched[-1]
    coordinator.attach_worker(
        attempt_id=spec.attempt_id,
        generation=spec.generation,
        lease_id=spec.lease_id,
        pid=1000,
        process_create_time=123.0,
    )
    waiting = coordinator.transition(
        attempt_id=spec.attempt_id,
        generation=spec.generation,
        lease_id=spec.lease_id,
        to_state=c.WAITING_USER,
    )
    return task, spec, waiting


def test_single_task_double_click_foregrounds_same_window_and_holds_no_lock(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    first = coordinator.start_or_attach(origin="tab-a", credential_version_at_start="cred-v1")
    second = coordinator.start_or_attach(origin="tab-b", credential_version_at_start="cred-v1")
    assert first["created"] is True and second["created"] is False
    assert first["task"]["attempt_id"] == second["task"]["attempt_id"]
    assert len(workers.launched) == 1
    spec = workers.launched[0]
    coordinator.attach_worker(
        attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id,
        pid=1000, process_create_time=123.0,
    )
    coordinator.transition(
        attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id,
        to_state=c.WAITING_USER,
    )
    # Waiting for a human must not hold coordinator, auth-maintenance or writer locks.
    assert ProcessLock.inspect(coordinator.lock_path)["active"] is False
    writer_lock = ProcessLock(tmp_path / "writer.lock").acquire(owner={"pid": 7})
    try:
        before = coordinator.read_view()["revision"]
        clicked = coordinator.start_or_attach(origin="tab-a", credential_version_at_start="cred-v1")
        assert clicked["foreground_requested"] is True
        assert clicked["task"]["attempt_id"] == spec.attempt_id
        assert clicked["task"]["foreground_requested_seq"] == 1
        assert clicked["revision"] > before
        assert len(workers.launched) == 1
        # A second click before the worker acknowledges coalesces by sequence.
        again = coordinator.start_or_attach(origin="tab-b", credential_version_at_start="cred-v1")
        assert again["task"]["foreground_requested_seq"] == 2
        assert coordinator.read_view()["task"]["state"] == c.WAITING_USER
        assert ProcessLock.inspect(coordinator.lock_path)["active"] is False
    finally:
        writer_lock.release()


def test_restart_requires_current_generation_and_waits_for_release_when_live(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers)
    pending = coordinator.restart(
        attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="restart-1"
    )
    assert pending["restart_pending"] is True
    assert len(workers.launched) == 1
    assert pending["task"]["cancel_requested_seq"] > 0
    # Repeating the same explicit restart while the old worker is still live
    # neither duplicates a process nor changes the target.
    again = coordinator.restart(
        attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="restart-1"
    )
    assert again["restart_pending"] is True and len(workers.launched) == 1
    coordinator.acknowledge_cancel(
        attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id
    )
    # An acknowledgement is an explicit release of authority; late old writes fail.
    replacement = coordinator.restart(
        attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="restart-1"
    )
    assert replacement["created"] is True
    assert replacement["task"]["generation"] == spec.generation + 1
    assert len(workers.launched) == 2
    old_attempt, old_generation = spec.attempt_id, spec.generation
    with pytest.raises(c.StaleLoginTask):
        coordinator.mark_state_published(
            attempt_id=old_attempt, generation=old_generation, lease_id=spec.lease_id
        )
    with pytest.raises(c.StaleLoginTask):
        coordinator.finish_without_publish(
            attempt_id=old_attempt, generation=old_generation, lease_id=spec.lease_id,
            state=c.FAILED, reason="LATE_FAILURE",
        )
    # Same idempotency key returns the same replacement and never launches again.
    replay = coordinator.restart(
        attempt_id=old_attempt, generation=old_generation, idempotency_key="restart-1"
    )
    assert replay["reused"] is True
    assert replay["task"]["attempt_id"] == replacement["task"]["attempt_id"]
    assert len(workers.launched) == 2


def test_restart_of_dead_generation_is_atomic_and_stale_task_cannot_write(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers)
    workers.die(spec.attempt_id, spec.generation)
    # A normal click must not silently replace an orphan waiting task.
    click = coordinator.start_or_attach(origin="tab", credential_version_at_start="cred-v1")
    assert click["needs_reconcile"] is True
    assert click["task"]["attempt_id"] == spec.attempt_id
    assert len(workers.launched) == 1
    replacement = coordinator.restart(
        attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="dead-restart"
    )
    assert replacement["task"]["generation"] == 2
    assert replacement["created"] is True
    # Task 1 arrives late after task 2 replaced it: neither success nor failure writes back.
    with pytest.raises(c.StaleLoginTask):
        coordinator.heartbeat(
            attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id
        )
    with pytest.raises(c.StaleLoginTask):
        coordinator.finish_without_publish(
            attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id,
            state=c.FAILED, reason="LATE_FAIL",
        )
    current = coordinator.read_view()["task"]
    assert current["generation"] == 2
    assert current["state"] == c.STARTING


def test_committing_rejects_restart_and_partial_requires_reconcile(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers)
    kwargs = {"attempt_id": spec.attempt_id, "generation": spec.generation, "lease_id": spec.lease_id}
    coordinator.transition(**kwargs, to_state=c.VERIFYING)
    coordinator.begin_commit(**kwargs, expected_credential_version="cred-v1")
    with pytest.raises(c.RestartForbidden) as raised:
        coordinator.restart(
            attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="no-restart"
        )
    assert raised.value.code == "COMMITTING_CANNOT_RESTART"
    assert len(workers.launched) == 1
    clicked = coordinator.start_or_attach(origin="new-tab", credential_version_at_start="cred-v1")
    assert clicked["task"]["attempt_id"] == spec.attempt_id
    assert clicked["restart_forbidden"] is True
    assert coordinator.commit_still_eligible(**kwargs, expected_credential_version="cred-v1") is True
    assert coordinator.commit_still_eligible(**kwargs, expected_credential_version="cred-v2") is False
    coordinator.mark_state_published(**kwargs)
    partial = coordinator.record_sync_result(**kwargs, synced=False, reason="SYNC_FAILED")
    assert partial["task"]["state"] == c.PARTIAL
    assert partial["task"]["state_published"] is True
    # PARTIAL and OUTCOME_UNKNOWN are not silently retried or overwritten.
    blocked = coordinator.start_or_attach(origin="new-tab", credential_version_at_start="cred-v1")
    assert blocked["needs_reconcile"] is True
    assert len(workers.launched) == 1
    with pytest.raises(c.RestartForbidden) as raised:
        coordinator.restart(
            attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="retry-partial"
        )
    assert raised.value.code == "RECONCILE_REQUIRED"
    with pytest.raises(c.StaleLoginTask):
        coordinator.record_sync_result(**kwargs, synced=True)
    assert coordinator.read_view()["task"]["state"] == c.PARTIAL


def test_state_written_and_synced_is_succeeded(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers)
    kwargs = {"attempt_id": spec.attempt_id, "generation": spec.generation, "lease_id": spec.lease_id}
    coordinator.transition(**kwargs, to_state=c.VERIFYING)
    coordinator.begin_commit(**kwargs, expected_credential_version="cred-v1")
    coordinator.mark_state_published(**kwargs)
    final = coordinator.record_sync_result(**kwargs, synced=True)
    assert final["task"]["state"] == c.SUCCEEDED
    with pytest.raises(c.StaleLoginTask):
        coordinator.finish_without_publish(**kwargs, state=c.FAILED, reason="LATE_FAILURE")
    after = coordinator.start_or_attach(origin="again", credential_version_at_start="cred-v1")
    assert after["created"] is True and after["task"]["generation"] == 2
    assert len(workers.launched) == 2


def test_launch_failure_terminal_and_idempotent_retry(tmp_path):
    clock = FakeClock()
    attempts = []

    def fail(_spec):
        attempts.append(1)
        raise OSError("spawn denied")

    coordinator = c.LoginCoordinator(
        tmp_path / "coordinator", clock=clock, liveness_probe=lambda _t: False,
        launcher=fail, scope_key="scope",
    )
    with pytest.raises(c.LoginCoordinatorError) as raised:
        coordinator.start_or_attach(origin="test", idempotency_key="click-1")
    assert raised.value.code == "LAUNCH_FAILED"
    view = coordinator.read_view()
    assert view["available"] is True
    assert view["task"]["state"] == c.FAILED
    assert view["task"]["result_category"] == "LAUNCH_FAILED"
    # Idempotent replay of the same request returns the failed task, not a
    # hidden duplicate start.  A new explicit click has a new key and can retry.
    replay = coordinator.start_or_attach(origin="test", idempotency_key="click-1")
    assert replay["reused"] is True and replay["task"]["state"] == c.FAILED
    assert len(attempts) == 1
    with pytest.raises(c.LoginCoordinatorError):
        coordinator.start_or_attach(origin="test", idempotency_key="click-2")
    assert len(attempts) == 2
    assert coordinator.read_view()["task"]["generation"] == 2


def test_crash_requires_read_only_reconcile_and_never_auto_replays(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers)
    kwargs = {"attempt_id": spec.attempt_id, "generation": spec.generation, "lease_id": spec.lease_id}
    coordinator.transition(**kwargs, to_state=c.VERIFYING)
    workers.die(spec.attempt_id, spec.generation)
    before = coordinator.read_view()
    assert before["task"]["state"] == c.VERIFYING  # GET/read_view has no side effect
    assert coordinator.start_or_attach(origin="click", credential_version_at_start="cred-v1")["needs_reconcile"] is True
    assert len(workers.launched) == 1
    uncertain = coordinator.reconcile_orphan(
        attempt_id=spec.attempt_id, generation=spec.generation
    )
    assert uncertain["task"]["state"] == c.OUTCOME_UNKNOWN
    with pytest.raises(c.RestartForbidden):
        coordinator.restart(
            attempt_id=spec.attempt_id, generation=spec.generation, idempotency_key="unsafe"
        )
    assert len(workers.launched) == 1


def test_committing_crash_resolves_partial_only_with_authoritative_evidence(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers)
    kwargs = {"attempt_id": spec.attempt_id, "generation": spec.generation, "lease_id": spec.lease_id}
    coordinator.transition(**kwargs, to_state=c.VERIFYING)
    coordinator.begin_commit(**kwargs, expected_credential_version="cred-v1")
    coordinator.mark_state_published(**kwargs)
    workers.die(spec.attempt_id, spec.generation)
    result = coordinator.reconcile_orphan(
        attempt_id=spec.attempt_id, generation=spec.generation,
        state_published=True, sync_ok=False, evidence="STATE_VERSION_AND_SYNC_READBACK",
    )
    assert result["task"]["state"] == c.PARTIAL
    assert result["task"]["sync_status"] == "FAILED"


def test_corrupt_state_fails_closed_without_launch(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    coordinator.state_dir.mkdir(parents=True)
    coordinator.state_path.write_text("{corrupt", encoding="utf-8")
    view = coordinator.read_view()
    assert view["available"] is False and view["corrupted"] is True
    with pytest.raises(c.CoordinatorCorrupted):
        coordinator.start_or_attach(origin="test", credential_version_at_start="cred-v1")
    assert workers.launched == []
    assert coordinator.state_path.read_text(encoding="utf-8") == "{corrupt"


def test_task_metadata_contains_no_credentials(tmp_path):
    clock = FakeClock()
    workers = FakeWorkers()
    coordinator = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coordinator, clock, workers, key="idem-key")
    raw = coordinator.state_path.read_text(encoding="utf-8")
    assert "AT-" not in raw and "secret" not in raw.lower()
    assert "cookie" not in raw.lower() and "token" not in raw.lower()
    view = coordinator.read_view()
    assert "lease_id" not in view["task"]


def test_explicit_reconcile_requires_current_version_and_no_live_worker(tmp_path):
    clock, workers = FakeClock(), FakeWorkers()
    coord = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coord, clock, workers)
    owner = dict(attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id)
    coord.transition(**owner, to_state=c.VERIFYING)
    coord.begin_commit(**owner, expected_credential_version="cred-v1")
    coord.mark_state_published(**owner, published_version="v2")
    coord.reconcile_before_manual_login(lambda _: True)
    assert coord.read_view()["task"]["state"] == c.COMMITTING
    workers.die(spec.attempt_id, spec.generation)
    checked = []
    coord.reconcile_before_manual_login(
        lambda binding: checked.append(dict(binding)) or False
    )
    assert coord.read_view()["task"]["state"] == c.PARTIAL
    assert checked == [
        {
            "attempt_id": spec.attempt_id,
            "generation": spec.generation,
            "scope_key": "test-session-scope",
            "published_version": "v2",
        }
    ]
    recovered = coord.reconcile_before_manual_login(
        lambda binding: binding["published_version"] == "v2"
    )
    assert recovered["reconciled"] and recovered["task"]["state"] == c.SUCCEEDED
    assert coord.read_view()["task"]["state"] == c.SUCCEEDED
    assert len(workers.launched) == 1


def test_reconcile_never_runs_while_worker_lock_is_active_even_if_probe_is_stale(tmp_path):
    clock, workers = FakeClock(), FakeWorkers()
    coord = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coord, clock, workers)
    owner = dict(attempt_id=spec.attempt_id, generation=spec.generation, lease_id=spec.lease_id)
    coord.transition(**owner, to_state=c.VERIFYING)
    coord.begin_commit(**owner, expected_credential_version="cred-v1")
    coord.mark_state_published(**owner, published_version="v2")
    # Simulate a worker lock whose owner is still active while the injected
    # liveness probe incorrectly reports dead.  Reconciliation must defer.
    workers.die(spec.attempt_id, spec.generation)
    lock = ProcessLock(coord.worker_lock_path).acquire(owner={"pid": 9999})
    checked = []
    try:
        result = coord.reconcile_before_manual_login(
            lambda binding: checked.append(binding["published_version"]) or True
        )
        assert result is None
        assert checked == []
        assert coord.read_view()["task"]["state"] == c.COMMITTING
        assert len(workers.launched) == 1
    finally:
        lock.release()
    recovered = coord.reconcile_before_manual_login(
        lambda binding: binding["published_version"] == "v2"
    )
    assert recovered["task"]["state"] == c.SUCCEEDED
    assert len(workers.launched) == 1


@pytest.mark.parametrize(
    "field", ["attempt_id", "generation", "state", "published_version"]
)
def test_reconcile_does_not_commit_success_if_current_changes_during_io(
    tmp_path, field
):
    clock, workers = FakeClock(), FakeWorkers()
    coord = _coordinator(tmp_path, clock, workers)
    _, spec, _ = _start_waiting(coord, clock, workers)
    owner = dict(
        attempt_id=spec.attempt_id,
        generation=spec.generation,
        lease_id=spec.lease_id,
    )
    coord.transition(**owner, to_state=c.VERIFYING)
    coord.begin_commit(**owner, expected_credential_version="cred-v1")
    coord.mark_state_published(**owner, published_version="v2")
    workers.die(spec.attempt_id, spec.generation)
    calls = []

    def evidence(binding):
        calls.append(dict(binding))
        with coord._lock():
            doc = coord._load_locked()
            current = doc["current"]
            if field == "attempt_id":
                current["attempt_id"] = "attempt-replaced-during-io"
            elif field == "generation":
                current["generation"] = int(current["generation"]) + 1
            elif field == "state":
                current["state"] = c.WAITING_USER
            else:
                current["published_version"] = "v3"
            coord._bump(doc, current)
            coord._save_locked(doc)
        return True

    assert coord.reconcile_before_manual_login(evidence) is None
    assert calls == [
        {
            "attempt_id": spec.attempt_id,
            "generation": spec.generation,
            "scope_key": "test-session-scope",
            "published_version": "v2",
        }
    ]
    current = json.loads(coord.state_path.read_text(encoding="utf-8"))["current"]
    assert current["state"] != c.SUCCEEDED
    assert current["sync_status"] != "SYNCED"
    assert current["result_category"] != "RECONCILED_SUCCEEDED"
    assert len(workers.launched) == 1


def test_same_prefix_different_full_scope_cannot_open_task_state(tmp_path):
    clock, workers = FakeClock(), FakeWorkers()
    full_scope = "scope-" + "a" * 40
    other_scope = full_scope[:32] + "-different-tail"
    assert other_scope != full_scope
    assert other_scope[:32] == full_scope[:32]
    coord = c.LoginCoordinator(
        tmp_path / "coordinator",
        clock=clock,
        liveness_probe=workers.is_live,
        launcher=workers.launch,
        scope_key=full_scope,
    )
    _start_waiting(coord, clock, workers)
    other = c.LoginCoordinator(
        tmp_path / "coordinator",
        clock=clock,
        liveness_probe=workers.is_live,
        launcher=workers.launch,
        scope_key=other_scope,
    )
    assert other.state_path == coord.state_path
    view = other.read_view()
    assert view["available"] is False
    assert view["corrupted"] is True
    with pytest.raises(c.CoordinatorCorrupted):
        other.start_or_attach(origin="other-scope", credential_version_at_start="cred-v1")
    assert len(workers.launched) == 1
