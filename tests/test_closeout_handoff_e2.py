"""E2 durable handoff + host-budget tests (offline fake clock / real temp locks)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from app.services import closeout_handoff as h
from app.services.daily_audit_store import ProcessLock


DAY = "2026-12-21"


def _at(text: str) -> datetime:
    return datetime.fromisoformat("2026-12-21T" + text + "+08:00")


def _store(tmp_path, now_box):
    return h.CloseoutHandoffStore(
        tmp_path / "runtime", DAY,
        clock=lambda: now_box[0],
    )


def test_natural_1757_tick_crossing_1802_without_1800_event_registers_and_claims(
    tmp_path, monkeypatch
):
    now = [_at("17:57:00")]
    store = _store(tmp_path, now)
    before = store.register_due(now=now[0], context="post_tick_cross", authorized=True)
    assert before["registered"] is False and before["reason_code"] == "NOT_IN_DUE_WINDOW"
    # No 18:00 task event is injected; the still-live host re-reads actual time.
    now[0] = _at("18:02:00")
    due = store.register_due(now=now[0], context="post_tick_cross", authorized=True)
    assert due["registered"] is True and due["generation"] == 1
    claimed = store.claim_for_closeout(now=now[0], authorized=True, owner="host-after-tick")
    assert claimed["claimed"] is True and claimed["intent_id"] == due["intent_id"]
    assert store.read_view()["state"] == h.STATE_RUNNING
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": True})
    done = store.finish_after_child(lease_token=claimed["lease_token"], now=_at("18:04:00"), exit_code=0, authorized=True)
    assert done["state"] == h.STATE_DONE and done["reason_code"] == "FINALIZED_VERIFIED"
    view = store.read_view()
    assert view["state"] == h.STATE_DONE and view["generation"] == 1


def test_exit_zero_and_waiting_are_not_completion(tmp_path, monkeypatch):
    now = [_at("18:00:00")]
    store = _store(tmp_path, now)
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": False})
    store.register_due(now=now[0], context="scheduled_wake", authorized=True)
    claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    assert claim["claimed"] is True
    result = store.finish_after_child(lease_token=claim["lease_token"], now=_at("18:01:00"), exit_code=0, authorized=True, writer_active=False)
    assert result["state"] == h.STATE_WAITING
    assert result["reason_code"] == "CLOSEOUT_NOT_FINAL"
    view = store.read_view()
    assert view["state"] == h.STATE_WAITING
    assert view["state"] != h.STATE_DONE


def test_bounded_lock_contention_retries_only_lock_then_finishes_once(tmp_path, monkeypatch):
    now = [_at("18:00:00")]
    store = _store(tmp_path, now)
    final = {"available": False}
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: dict(final))
    store.register_due(now=now[0], context="scheduled_wake", authorized=True)
    first_claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    other_writer = ProcessLock(tmp_path / "runtime" / DAY / "incremental_price_audit.lock")
    other_writer.acquire(owner={"pid": 42, "command": "manual-closeout"})
    try:
        first = store.finish_after_child(
            lease_token=first_claim["lease_token"],
            now=_at("18:01:00"), exit_code=0, authorized=True, writer_active=True
        )
        assert first["state"] == h.STATE_WAITING
        assert first["reason_code"] == "OTHER_WRITER_ACTIVE"
        waiting = store.read_view()
        assert waiting["state"] == h.STATE_WAITING
        # Another writer finishing does not itself launch production work:
        # only the next authorized host attempt claims WAITING.
        assert store.read_view()["state"] == h.STATE_WAITING
        second = store.claim_for_closeout(now=_at("18:01:05"), authorized=True, owner="host")
        assert second["claimed"] is True
        stale = store.finish_after_child(now=_at("18:01:10"), authorized=True, exit_code=3,
                                         lease_token=first_claim["lease_token"])
        assert stale == {"updated": False, "reason_code": "STALE_CHILD_RESULT"}
        assert store.read_view()["state"] == h.STATE_RUNNING
    finally:
        other_writer.release()
    final["available"] = True
    done = store.finish_after_child(lease_token=second["lease_token"], now=_at("18:02:00"), exit_code=0, authorized=True)
    assert done["state"] == h.STATE_DONE
    assert store.claim_for_closeout(now=_at("18:03:00"), authorized=True, owner="host")["claimed"] is False
    assert store.read_view()["intent"]["attempt_count"] == 2


def test_manual_block_unknown_write_and_nonzero_never_auto_retry(tmp_path, monkeypatch):
    now = [_at("18:00:00")]
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": False})
    for index, kwargs in enumerate((
        {"exit_code": 2},
        {"exit_code": 0, "manual_blocked": True},
        {"exit_code": 0, "unknown_write": True},
    )):
        store = h.CloseoutHandoffStore(tmp_path / f"rt{index}", DAY, clock=lambda: now[0])
        store.register_due(now=now[0], context="scheduled_wake", authorized=True)
        claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
        finished = store.finish_after_child(lease_token=claim["lease_token"], now=_at("18:01:00"), authorized=True, **kwargs)
        assert finished["state"] in {h.STATE_BLOCKED, h.STATE_OUTCOME_UNKNOWN}
        view = store.read_view()
        assert view["state"] in {h.STATE_BLOCKED, h.STATE_OUTCOME_UNKNOWN}
        denied = store.claim_for_closeout(now=_at("18:05:00"), authorized=True, owner="host")
        assert denied["claimed"] is False
        # A new due registration on the same day cannot reset a manual/unknown episode.
        reg = store.register_due(now=_at("18:05:00"), context="scheduled_wake", authorized=True)
        assert reg["registered"] is False and reg["reason_code"] == "TERMINAL_INTENT_EXISTS"


def test_crash_lease_expiry_reconciles_by_lock_or_formal_state(tmp_path, monkeypatch):
    now = [_at("18:00:00")]
    final = {"available": False}
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: dict(final))
    store = _store(tmp_path, now)
    store.register_due(now=now[0], context="scheduled_wake", authorized=True)
    store.claim_for_closeout(now=now[0], authorized=True, owner="host", lease_seconds=180)
    # While a writer OS lock is alive, an apparently old lease is not death proof.
    holder = ProcessLock(tmp_path / "runtime" / DAY / "incremental_price_audit.lock").acquire(
        owner={"pid": 55, "command": "closeout"}
    )
    try:
        still = store.claim_for_closeout(now=_at("18:10:00"), authorized=True, owner="host2")
        assert still["claimed"] is False and still["reason_code"] == "INTENT_RUNNING_ELSEWHERE"
    finally:
        holder.release()
    unknown = store.claim_for_closeout(now=_at("18:10:00"), authorized=True, owner="host2")
    assert unknown["claimed"] is False and unknown["state"] == h.STATE_OUTCOME_UNKNOWN
    assert store.read_view()["state"] == h.STATE_OUTCOME_UNKNOWN
    # Authoritative formal evidence can reconcile without replaying any write.
    final["available"] = True
    reconciled = store.claim_for_closeout(now=_at("18:15:00"), authorized=True, owner="host2")
    assert reconciled["claimed"] is False and reconciled["state"] == h.STATE_DONE


def test_marker_corrupt_and_permission_isolation_fail_closed(tmp_path):
    now = [_at("18:00:00")]
    store = _store(tmp_path, now)
    with pytest.raises(h.HandoffForbidden):
        store.register_due(now=now[0], context="scheduled_wake", authorized=False)
    with pytest.raises(h.HandoffForbidden):
        store.claim_for_closeout(now=now[0], authorized=False, owner="shadow")
    assert not store.state_path.exists()
    store.run_dir.mkdir(parents=True)
    store.state_path.write_text("{broken", encoding="utf-8")
    assert store.read_view()["state"] == "CORRUPT"
    assert store.read_view()["available"] is False
    with pytest.raises(h.HandoffCorrupt):
        store.register_due(now=now[0], context="scheduled_wake", authorized=True)
    with pytest.raises(h.HandoffCorrupt):
        store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    assert store.state_path.read_text(encoding="utf-8") == "{broken"


def test_last_2035_opportunity_then_exhausted_manual_no_cross_day(tmp_path, monkeypatch):
    now = [_at("20:35:00")]
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": False})
    assert h.is_legal_scheduled_closeout_wake(now[0]) is True
    store = _store(tmp_path, now)
    assert store.register_due(now=now[0], context="scheduled_wake", authorized=True)["registered"] is True
    claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    assert store.finish_after_child(lease_token=claim["lease_token"], now=_at("20:35:40"), exit_code=0, authorized=True)["state"] == h.STATE_WAITING
    now[0] = _at("20:36:01")
    exhausted = store.mark_opportunities_exhausted(now=now[0], authorized=True)
    assert exhausted["state"] == h.STATE_BLOCKED
    assert exhausted["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert store.read_view()["manual_action_required"] is True
    # Next business day cannot consume/replay yesterday's marker.
    nextday = h.CloseoutHandoffStore(tmp_path / "runtime", "2026-12-22", clock=lambda: now[0])
    assert nextday.register_due(now=_at("18:00:00"), context="scheduled_wake", authorized=True)["reason_code"] == "DIFFERENT_BUSINESS_DATE"
    assert h.is_legal_scheduled_closeout_wake(_at("20:40:00")) is False


def test_actual_parameter_budget_constraints_not_hardcoded():
    # Real configured values: tick=720, closeout=1680, host=32m, exit grace=30.
    remaining = 32 * 60 - 60
    tick = h.phase_budget_decision(
        phase="tick", requested_budget_seconds=720, remaining_host_seconds=remaining,
        seconds_to_switch=None, exit_grace_seconds=30, final_reserve_seconds=15,
    )
    closeout = h.phase_budget_decision(
        phase="closeout", requested_budget_seconds=1680, remaining_host_seconds=remaining,
        seconds_to_switch=None, exit_grace_seconds=30, final_reserve_seconds=15,
    )
    assert tick["budget_seconds"] == 720 and closeout["budget_seconds"] == 1680
    assert closeout["remaining_after_phase"] >= 30 + 15
    near = h.phase_budget_decision(
        phase="tick", requested_budget_seconds=720, remaining_host_seconds=1000,
        seconds_to_switch=150, exit_grace_seconds=30, final_reserve_seconds=15,
    )
    assert near["allowed"] if "allowed" in near else near["budget_seconds"] <= 105
    assert near["budget_seconds"] + 30 + 15 <= 150
    deferred = h.phase_budget_decision(
        phase="tick", requested_budget_seconds=720, remaining_host_seconds=1000,
        seconds_to_switch=80, exit_grace_seconds=30, final_reserve_seconds=15,
    )
    assert deferred["deferred"] is True and deferred["reason"] == "CRITICAL_BUDGET_DEFERRED"
    no_closeout = h.phase_budget_decision(
        phase="closeout", requested_budget_seconds=1680, remaining_host_seconds=1000,
        seconds_to_switch=150, exit_grace_seconds=30, final_reserve_seconds=15,
    )
    assert no_closeout["deferred"] is True and no_closeout["reason"] == "CLOSEOUT_BUDGET_DEFERRED"
    # Caller-provided values drive result (720 vs 500 etc are not hardcoded).
    custom = h.phase_budget_decision(
        phase="tick", requested_budget_seconds=500, remaining_host_seconds=1000,
        seconds_to_switch=None, exit_grace_seconds=10, final_reserve_seconds=20,
    )
    assert custom["budget_seconds"] == 500


@pytest.mark.parametrize("stamp", ["18:00:00.001", "18:05:02", "20:35:00.500"])
def test_first_closeout_claim_tolerates_startup_delay(tmp_path, stamp):
    now = [_at(stamp)]
    assert _store(tmp_path, now).claim_for_closeout(now=now[0], authorized=True, owner="host")["claimed"]


def test_mark_exhausted_final_attempt_marks_last_2035_run_manual_without_next_wake(
    tmp_path, monkeypatch
):
    now = [_at("20:35:00.500")]
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": False})
    store = _store(tmp_path, now)
    assert store.register_due(now=now[0], context="scheduled_wake", authorized=True)["registered"]
    claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    assert store.finish_after_child(
        now=_at("20:35:40.500"),
        exit_code=0,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
    )["state"] == h.STATE_WAITING
    # Before 20:36 an ordinary caller cannot declare the window exhausted.
    normal = store.mark_opportunities_exhausted(now=_at("20:35:40.500"), authorized=True)
    assert normal == {"updated": False, "reason_code": "STILL_IN_OPPORTUNITY_WINDOW"}
    assert store.read_view()["state"] == h.STATE_WAITING
    # The host that just finished the last 20:35 attempt has no next wakeup and
    # can durably tell the dashboard that a human must take over.
    final_attempt = store.mark_opportunities_exhausted(
        now=_at("20:35:40.500"), authorized=True, final_attempt=True
    )
    assert final_attempt["state"] == h.STATE_BLOCKED
    assert final_attempt["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    view = store.read_view()
    assert view["manual_action_required"] is True
    assert view["next_action"] == (
        "请在 Dashboard 查看具体原因并使用人工收口入口；不跨日重放"
    )
    # The flag is ignored (and cannot exhaust) at an ordinary daytime wake.
    early = h.CloseoutHandoffStore(tmp_path / "early", DAY, clock=lambda: now[0])
    assert early.mark_opportunities_exhausted(
        now=_at("18:00:00"), authorized=True, final_attempt=True
    ) == {"updated": False, "reason_code": "NOT_LAST_OPPORTUNITY"}


def test_read_view_after_last_window_marks_waiting_manual_without_writing(
    tmp_path, monkeypatch
):
    now = [_at("20:35:00.500")]
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": False})
    store = _store(tmp_path, now)
    store.register_due(now=now[0], context="scheduled_wake", authorized=True)
    claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    store.finish_after_child(
        now=_at("20:35:40.500"),
        exit_code=0,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
    )
    assert store.read_view()["state"] == h.STATE_WAITING
    before = store.state_path.read_bytes()
    now[0] = _at("20:36:01")
    view = store.read_view()
    assert view["state"] == h.STATE_BLOCKED
    assert view["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert view["recorded_state"] == h.STATE_WAITING
    assert view["manual_action_required"] is True
    assert "人工收口" in view["next_action"]
    assert store.state_path.read_bytes() == before
    # After 20:36 there is no automatic closeout claim/re-registration.
    denied = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    assert denied["claimed"] is False
    assert store.state_path.read_bytes() == before


def test_read_view_after_last_window_without_marker_is_read_only_manual(tmp_path):
    now = [_at("20:36:01")]
    store = _store(tmp_path, now)
    assert not store.state_path.exists()
    view = store.read_view()
    assert view["available"] is True
    assert view["state"] == h.STATE_BLOCKED
    assert view["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert view["recorded_state"] == "NONE"
    assert view["manual_action_required"] is True
    assert "人工收口" in view["next_action"]
    assert not store.state_path.exists()


@pytest.mark.parametrize("damage", ["file_missing", "workbook_hash", "registration_invalid"])
def test_done_rechecks_formal_delivery_and_reports_integrity_error_without_auto_redo(
    tmp_path, monkeypatch, damage
):
    from app.services.daily_audit_store import DailyAuditStore
    from app.services.incremental_audit_runtime import runtime_paths
    from tests.test_dashboard_live import _build_series, _finalize, _now

    root, daily_store = _build_series(tmp_path, [(_now("17:00:00"), 100)])
    paths = runtime_paths(DAY, root)
    now = [_at("18:00:00")]
    real_verify = h.verify_final_delivery
    monkeypatch.setattr(h, "verify_final_delivery", lambda *_a, **_k: {"available": False})
    store = h.CloseoutHandoffStore(root, DAY, clock=lambda: now[0])
    store.register_due(now=now[0], context="scheduled_wake", authorized=True)
    claim = store.claim_for_closeout(now=now[0], authorized=True, owner="host")
    assert claim["claimed"] is True
    monkeypatch.setattr(h, "verify_final_delivery", real_verify)
    _finalize(root, daily_store)
    assert real_verify(DAY, root)["available"] is True
    done = store.finish_after_child(
        now=_at("18:04:00"),
        exit_code=0,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
    )
    assert done["state"] == h.STATE_DONE
    assert store.read_view()["state"] == h.STATE_DONE

    if damage == "file_missing":
        paths.final_output_path.unlink()
        expected = "REGISTERED_FILE_MISSING"
    elif damage == "workbook_hash":
        raw = bytearray(paths.final_output_path.read_bytes())
        raw[len(raw) // 2] ^= 0x01
        paths.final_output_path.write_bytes(bytes(raw))
        expected = "WORKBOOK_HASH_MISMATCH"
    else:
        connection = sqlite3.connect(paths.state_path)
        try:
            connection.execute(
                "UPDATE daily_runs SET state='BLOCKED' WHERE business_date=?", (DAY,)
            )
            connection.commit()
        finally:
            connection.close()
        expected = "NOT_FINALIZED"
    assert real_verify(DAY, root)["available"] is False
    before = store.state_path.read_bytes()
    view = store.read_view()
    assert view["state"] == h.STATE_BLOCKED
    assert view["reason_code"] == "DONE_FINAL_VERIFICATION_FAILED"
    assert view["delivery_reason_code"] == expected
    assert view["recorded_state"] == h.STATE_DONE
    assert view["integrity_error"] is True
    assert view["manual_action_required"] is True
    assert "禁止自动重做" in view["next_action"]
    denied = store.claim_for_closeout(
        now=_at("18:05:00"), authorized=True, owner="next-host"
    )
    assert denied["claimed"] is False
    assert denied["reason_code"] == "DONE_FINAL_VERIFICATION_FAILED"
    assert denied["delivery_reason_code"] == expected
    registered = store.register_due(
        now=_at("18:05:00"), context="scheduled_wake", authorized=True
    )
    assert registered["registered"] is False
    assert registered["reason_code"] == "TERMINAL_INTENT_EXISTS"
    assert store.state_path.read_bytes() == before
    marked = store.mark_opportunities_exhausted(
        now=_at("20:36:01"), authorized=True, final_attempt=False
    )
    assert marked["updated"] is False
    assert marked["state"] == h.STATE_BLOCKED
    assert marked["reason_code"] == "DONE_FINAL_VERIFICATION_FAILED"
    assert marked["recorded_state"] == h.STATE_DONE
    assert marked["delivery_reason_code"] == expected
    assert marked["manual_action_required"] is True
    assert store.state_path.read_bytes() == before
    repeated = store.mark_opportunities_exhausted(
        now=_at("20:36:01"), authorized=True, final_attempt=True
    )
    assert repeated == marked
    assert store.state_path.read_bytes() == before
