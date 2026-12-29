"""B tests: evidence-gated, receipt-confirmed, one-dialog-per-episode reminder."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from app.services import cnnc_auth_evidence as evidence
from app.services.cnnc_login_reminder import (
    EP_CLAIMED,
    EP_LOGIN_STARTED,
    EP_PENDING,
    EP_RESOLVED,
    EP_SHOWN,
    EP_SNOOZED,
    LoginReminderCoordinator,
    LoginReminderService,
)


TOKEN = "AT-20261221-evidence0123456789"


class FakeClock:
    def __init__(self):
        self.value = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


def _confirmed(version="aev-1"):
    return {
        "classification": evidence.CONFIRMED_INVALID,
        "evidence_version": version,
        "reason_code": "PERSISTED_TERMINAL_AUTH_REJECTION",
        "status": "SSO_LOGIN_REQUIRED",
    }


def _healthy(version="aev-healthy"):
    return {
        "classification": evidence.VERIFIED_HEALTHY,
        "evidence_version": version,
        "reason_code": "PERSISTED_VERIFIED_HEALTHY",
        "status": "CNNC_AUTH_OK",
    }


def _unknown():
    return {
        "classification": evidence.INDETERMINATE,
        "evidence_version": "aev-unknown",
        "reason_code": "NON_TERMINAL_OR_UNKNOWN_STATUS",
        "status": "AUTH_RETRY_FAILED",
    }


def _coord(tmp_path):
    return LoginReminderCoordinator(
        tmp_path / "reminders", scope_key="session-one", clock=FakeClock()
    )


def test_evidence_only_confirms_terminal_rejection_or_verified_health():
    base = {
        "access_token": TOKEN,
        "last_status": "SSO_LOGIN_REQUIRED",
        "failure_type": "SSO_LOGIN_REQUIRED",
        "last_failure_at": "2026-12-21T01:00:00+00:00",
        "failure_count": 2,
    }
    blocked = evidence.classify_persisted_auth_evidence(base)
    assert blocked.classification == evidence.CONFIRMED_INVALID
    assert blocked.evidence_version.startswith("aev-") and TOKEN not in blocked.evidence_version

    healthy = {
        "access_token": TOKEN,
        "last_status": "CNNC_AUTH_OK",
        "last_verify_at": "2026-12-21T01:20:00+00:00",
    }
    assert evidence.classify_persisted_auth_evidence(healthy).classification == evidence.VERIFIED_HEALTHY
    # Everything else is unknown, not "missing credential = expired".
    negatives = [
        {},
        {"last_status": "SSO_LOGIN_REQUIRED"},
        {"access_token": TOKEN, "last_status": "CNNC_AUTH_OK"},
        {"access_token": TOKEN, "last_status": "CNNC_AUTH_OK", "last_verify_at": "2026-12-21T01:00:00+00:00",
         "last_failure_at": "boom", "failure_type": "CNNC_WAF_CONTEXT_STALE", "failure_count": 1}
        | {"last_status": "WAF_CHALLENGE_FAILED"},
        {"access_token": TOKEN, "last_status": "CNNC_WAF_CONTEXT_STALE"},
        {"access_token": TOKEN, "last_status": "CNNC_AUTH_REFRESH_IN_PROGRESS"},
        {"access_token": TOKEN, "last_status": "CURL_SYNC_FAILED"},
        {"access_token": TOKEN, "last_status": "AUTH_RETRY_FAILED"},
        {"access_token": TOKEN, "last_status": "AUTH_RETRY_FAILED",
         "last_error": "network connection reset", "failure_type": "NETWORK_ERROR"},
        {"access_token": TOKEN, "last_status": "AT_VERIFY_FAILED",
         "last_error": "verify timeout", "failure_type": "AT_VERIFY_FAILED"},
        {"access_token": TOKEN, "last_status": "BRAND_NEW_UNKNOWN"},
        {"access_token": True, "last_status": "SSO_LOGIN_REQUIRED"},
    ]
    for state in negatives:
        assert evidence.classify_persisted_auth_evidence(state).classification == evidence.INDETERMINATE, state
    assert evidence.classify_persisted_auth_evidence({"access_token": TOKEN, "last_status": "AT_VERIFY_FAILED"}).classification == evidence.INDETERMINATE


def test_pending_unknown_does_not_resolve_and_healthy_starts_new_episode(tmp_path):
    coord = _coord(tmp_path)
    coord.observe(_unknown())
    assert coord.read_view()["episode"] is None
    coord.observe(_confirmed())
    first = coord.read_view()["episode"]
    assert first["state"] == EP_PENDING and first["display_outcome"] == "NOT_ATTEMPTED"
    # A transient/unknown reading neither creates a second dialog nor resolves.
    coord.observe(_unknown())
    assert coord.read_view()["episode"]["episode_id"] == first["episode_id"]
    assert coord.read_view()["episode"]["state"] == EP_PENDING
    assert coord.read_view()["episode"]["resolved_at"] is None
    # Only verified healthy ends the episode.
    coord.observe(_healthy())
    assert coord.read_view()["episode"]["state"] == EP_RESOLVED
    coord.observe(_confirmed("aev-2"))
    second = coord.read_view()["episode"]
    assert second["episode_id"] != first["episode_id"]
    assert second["state"] == EP_PENDING


def test_receipt_shown_then_snooze_dedupes_same_episode_and_new_epoch(tmp_path):
    coord = _coord(tmp_path)
    coord.observe(_confirmed())
    claim = coord.claim_due(session_unlocked=True)
    assert claim and claim["display_attempt"] == 1
    assert coord.claim_due() is None  # claimed already, not PENDING
    assert coord.read_view()["episode"]["state"] == EP_CLAIMED
    coord.record_child(claim["claim_token"], pid=4321, create_time=11.0)
    # A live child without a receipt is not an explicit "not shown".
    state = coord.poll_receipts(child_alive=lambda _ep: True)
    assert state["event"] == "AWAITING_RECEIPT"
    assert coord.read_view()["episode"]["display_outcome"] == "AWAITING_RECEIPT"
    assert coord.claim_due() is None
    # Only the child's SHOWN receipt promotes CLAIMED -> SHOWN.
    receipt = Path(claim["receipt_path"])
    receipt.write_text(json.dumps({"stage": "SHOWN"}), encoding="utf-8")
    assert coord.poll_receipts(child_alive=lambda _ep: True)["event"] == "SHOWN_PENDING_USER"
    assert coord.read_view()["episode"]["state"] == EP_SHOWN
    assert coord.read_view()["episode"]["shown_at"]
    # Evidence updating during the same outage doesn't reset or repop it.
    coord.observe(_confirmed("aev-1b"))
    assert coord.read_view()["episode"]["state"] == EP_SHOWN
    assert coord.claim_due() is None
    receipt.write_text(json.dumps({"stage": "ACTION", "action": "SNOOZED"}), encoding="utf-8")
    assert coord.poll_receipts(child_alive=lambda _ep: False)["event"] == "SNOOZED"
    assert coord.read_view()["episode"]["state"] == EP_SNOOZED
    coord.observe(_confirmed("aev-1c"))
    assert coord.read_view()["episode"]["state"] == EP_SNOOZED
    assert coord.claim_due() is None
    # Healthy proves recovery; a later invalid state is a fresh episode.
    coord.observe(_healthy("aev-h2"))
    assert coord.read_view()["episode"]["state"] == EP_RESOLVED
    coord.observe(_confirmed("aev-new"))
    fresh = coord.claim_due()
    assert fresh and fresh["episode_id"] != claim["episode_id"]
    assert fresh["display_attempt"] == 1


def test_lost_shown_receipt_after_restart_never_pops_second_dialog(tmp_path):
    first = _coord(tmp_path)
    first.observe(_confirmed())
    claim = first.claim_due()
    first.record_child(claim["claim_token"], pid=4321, create_time=11.0)
    # Service restarts with the same durable episode; the window helper died and
    # its SHOWN receipt was lost.  Ambiguous display must not be retried.
    restarted = _coord(tmp_path)
    outcome = restarted.poll_receipts(child_alive=lambda _ep: False)
    assert outcome["event"] == "DISPLAY_UNKNOWN"
    assert restarted.read_view()["episode"]["display_outcome"] == "UNKNOWN"
    restarted.observe(_confirmed("aev-1b"))
    assert restarted.claim_due() is None
    assert restarted.read_view()["episode"]["display_attempts"] == 1


def test_explicit_launch_failure_retries_boundedly_then_marks_unknown(tmp_path):
    coord = _coord(tmp_path)
    coord.observe(_confirmed())
    for attempt in (1, 2, 3):
        claim = coord.claim_due()
        assert claim and claim["display_attempt"] == attempt
        assert coord.record_launch_failure(claim["claim_token"], "WINDOW_CREATE_FAILED")
        ep = coord.read_view()["episode"]
        if attempt < 3:
            assert ep["state"] == EP_PENDING
            assert ep["display_outcome"] == "SHOW_FAILED_RETRY"
        else:
            assert ep["state"] == EP_CLAIMED
            assert ep["display_outcome"] == "UNKNOWN"
    assert coord.claim_due() is None
    assert coord.read_view()["episode"]["display_attempts"] == 3


def test_locked_session_defers_claim_and_rejects_action_until_recheck(tmp_path):
    coord = _coord(tmp_path)
    coord.observe(_confirmed())
    assert coord.claim_due(session_unlocked=False) is None
    assert coord.read_view()["episode"]["state"] == EP_PENDING
    claim = coord.claim_due(session_unlocked=True)
    coord.record_child(claim["claim_token"], pid=4321, create_time=11.0)
    Path(claim["receipt_path"]).write_text(json.dumps({"stage": "SHOWN"}), encoding="utf-8")
    coord.poll_receipts(child_alive=lambda _ep: True)
    locked = coord.acknowledge_action(
        claim["claim_token"], "LOGIN", evidence=_confirmed(), session_unlocked=False
    )
    assert locked == {"accepted": False, "stale": False, "reason": "SESSION_LOCKED"}
    assert coord.read_view()["episode"]["state"] == EP_SHOWN
    unlocked = coord.acknowledge_action(
        claim["claim_token"], "LOGIN", evidence=_confirmed(), session_unlocked=True
    )
    assert unlocked["accepted"] is True and unlocked["action"] == "LOGIN"


def test_late_click_after_recovery_or_new_episode_is_rejected(tmp_path):
    coord = _coord(tmp_path)
    coord.observe(_confirmed())
    claim = coord.claim_due()
    coord.record_child(claim["claim_token"], pid=4321, create_time=11.0)
    Path(claim["receipt_path"]).write_text(json.dumps({"stage": "SHOWN"}), encoding="utf-8")
    coord.poll_receipts(child_alive=lambda _ep: True)
    coord.observe(_healthy())
    assert coord.read_view()["episode"]["state"] == EP_RESOLVED
    assert Path(claim["dismiss_path"]).exists()
    late = coord.acknowledge_action(
        claim["claim_token"], "LOGIN", evidence=_confirmed(), session_unlocked=True
    )
    assert late["accepted"] is False and late["stale"] is True
    # A new outage creates a new episode/claim; the old window's token stays invalid.
    coord.observe(_confirmed("aev-2"))
    new_claim = coord.claim_due()
    assert new_claim["claim_token"] != claim["claim_token"]
    old_again = coord.acknowledge_action(
        claim["claim_token"], "LOGIN", evidence=_confirmed("aev-2"), session_unlocked=True
    )
    assert old_again["accepted"] is False and old_again["stale"] is True


def test_existing_login_task_suppresses_reminder_for_same_episode(tmp_path):
    coord = _coord(tmp_path)
    coord.observe(_confirmed(), active_login={"attempt_id": "a" * 32, "generation": 1, "state": "WAITING_USER"})
    ep = coord.read_view()["episode"]
    assert ep["state"] == EP_LOGIN_STARTED
    assert ep["display_outcome"] == "SUPPRESSED_LOGIN_ACTIVE"
    assert ep["login_attempt_id"] == "a" * 32
    assert coord.claim_due() is None
    coord.observe(_confirmed("aev-1b"))
    assert coord.claim_due() is None
    assert coord.read_view()["episode"]["state"] == EP_LOGIN_STARTED


class FakeNotifier:
    def __init__(self):
        self.calls = []
        self.fail = False

    def spawn(self, claim):
        if self.fail:
            raise OSError("synthetic window create failure")
        self.calls.append(claim)
        return {"pid": 4321, "create_time": 11.0}


def test_service_click_calls_same_login_entry_only_after_evidence_recheck(tmp_path):
    coord = _coord(tmp_path)
    current = {"evidence": _confirmed()}
    calls = []
    notifier = FakeNotifier()

    def start_login(seen):
        calls.append(seen)
        return {"task": {"attempt_id": "b" * 32, "generation": 1, "state": "STARTING"}}

    service = LoginReminderService(
        coord,
        evidence_provider=lambda: dict(current["evidence"]),
        start_login=start_login,
        notifier=notifier,
        session_unlocked=lambda: True,
        child_alive=lambda _ep: True,
        interval_seconds=60,
    )
    out = service.run_once()
    assert out["event"] == "DISPLAY_CLAIMED"
    claim = notifier.calls[0]
    Path(claim["receipt_path"]).write_text(json.dumps({"stage": "SHOWN"}), encoding="utf-8")
    assert service.run_once()["event"] == "SHOWN_PENDING_USER"
    assert calls == []
    Path(claim["receipt_path"]).write_text(json.dumps({"stage": "ACTION", "action": "LOGIN"}), encoding="utf-8")
    result = service.run_once()
    assert result["event"] == "LOGIN_ACTION" and result["ack"]["accepted"] is True
    assert len(calls) == 1
    ep = coord.read_view()["episode"]
    assert ep["state"] == EP_LOGIN_STARTED
    assert ep["login_attempt_id"] == "b" * 32
    # Repeated cycles do not launch a second login for the same episode.
    service.run_once()
    assert len(calls) == 1


def test_service_login_start_failure_stays_on_page_not_repopup(tmp_path):
    coord = _coord(tmp_path)
    notifier = FakeNotifier()

    def fail(_seen):
        raise RuntimeError("coordinator busy")

    service = LoginReminderService(
        coord,
        evidence_provider=_confirmed,
        start_login=fail,
        notifier=notifier,
        session_unlocked=lambda: True,
        child_alive=lambda _ep: True,
        interval_seconds=60,
    )
    service.run_once()
    claim = notifier.calls[0]
    Path(claim["receipt_path"]).write_text(json.dumps({"stage": "SHOWN"}), encoding="utf-8")
    service.run_once()
    Path(claim["receipt_path"]).write_text(json.dumps({"stage": "ACTION", "action": "LOGIN"}), encoding="utf-8")
    service.run_once()
    ep = coord.read_view()["episode"]
    assert ep["state"] == EP_SHOWN
    assert ep["login_start_error"] == "RuntimeError"
    service.run_once()
    assert len(notifier.calls) == 1
    assert coord.read_view()["episode"]["login_start_error"] == "RuntimeError"


def test_service_spawn_failure_is_explicit_and_retried(tmp_path):
    coord = _coord(tmp_path)
    notifier = FakeNotifier()
    notifier.fail = True
    service = LoginReminderService(
        coord, evidence_provider=_confirmed,
        start_login=lambda _e: {"task": {"attempt_id": "c" * 32, "generation": 1}},
        notifier=notifier, session_unlocked=lambda: True,
        child_alive=lambda _ep: False, interval_seconds=60,
    )
    assert service.run_once()["event"] == "DISPLAY_LAUNCH_FAILED"
    assert coord.read_view()["episode"]["state"] == EP_PENDING
    notifier.fail = False
    assert service.run_once()["event"] == "DISPLAY_CLAIMED"
    assert len(notifier.calls) == 1


def test_default_reminder_root_and_fast_click(tmp_path, monkeypatch):
    from app.services.cnnc_login_reminder import default_reminder_root
    from scripts import cnnc_auth_core
    monkeypatch.delenv("CNNC_LOGIN_REMINDER_ROOT", raising=False)
    monkeypatch.setattr(cnnc_auth_core, "AUTH_DATA_DIR", tmp_path)
    assert default_reminder_root() == tmp_path / "cnnc_login_reminders"
    calls = []
    notifier = FakeNotifier()
    def login(ev):
        calls.append(True)
        return {"task": {"attempt_id": "b"*32, "generation": 1}}
    service = LoginReminderService(
        _coord(tmp_path), evidence_provider=_confirmed, start_login=login,
        notifier=notifier, session_unlocked=lambda: True, child_alive=lambda _ep: False,
    )
    assert service.run_once()["event"] == "DISPLAY_CLAIMED"
    Path(notifier.calls[0]["receipt_path"]).write_text(json.dumps({"stage":"ACTION","action":"LOGIN"}))
    assert service.run_once()["event"] == "LOGIN_ACTION"
    service.run_once()
    assert calls == [True]


def test_default_reminder_root_refuses_non_e_resolved_target(monkeypatch):
    from app.services.cnnc_login_reminder import default_reminder_root
    import pytest

    monkeypatch.setenv("CNNC_LOGIN_REMINDER_ROOT", r"C:\Windows\cnnc-reminder-should-not-write")
    with pytest.raises(ValueError, match="must resolve to E:"):
        default_reminder_root()
