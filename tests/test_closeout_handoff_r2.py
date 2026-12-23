"""R2: closeout exhaustion must be state-aware and never overwrite evidence."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

import pytest

from app.services import closeout_handoff as h
from app.services.daily_audit_store import ProcessLock


DAY = "2026-12-21"
EXPIRED_REASON = "RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL"


def _at(text: str) -> datetime:
    return datetime.fromisoformat(f"{DAY}T{text}+08:00")


def _utc(text: str) -> str:
    return _at(text).astimezone(timezone.utc).isoformat(timespec="seconds")


def _store(tmp_path, now_box):
    return h.CloseoutHandoffStore(tmp_path / "runtime", DAY, clock=lambda: now_box[0])


def _verify_spy(monkeypatch, *, available: bool = False):
    calls = []
    result = {"available": available}

    def verify(business_date, runtime_root, **kwargs):
        calls.append(
            {
                "business_date": business_date,
                "runtime_root": str(runtime_root),
                **kwargs,
            }
        )
        return {"available": bool(result["available"])}

    monkeypatch.setattr(h, "verify_final_delivery", verify)
    return calls, result


def _assert_fresh(calls):
    assert calls
    assert all(
        set(call) == {"business_date", "runtime_root", "fresh"}
        and call["fresh"] is True
        for call in calls
    )


def _document(store):
    return json.loads(store.state_path.read_text(encoding="utf-8"))


def _claim_running(store, now, *, lease_seconds=180):
    claim = store.claim_for_closeout(
        now=now,
        authorized=True,
        owner="r2-host",
        lease_seconds=lease_seconds,
    )
    assert claim["claimed"] is True
    assert claim["state"] == h.STATE_RUNNING
    assert claim["attempt"] == 1
    return claim


def test_r2_mark_exhausted_preserves_unknown_outcome_and_all_evidence(
    tmp_path, monkeypatch
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    claim = _claim_running(store, now[0])
    now[0] = _at("20:35:45")
    finished = store.finish_after_child(
        now=now[0],
        exit_code=1,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
        unknown_write=True,
    )
    assert finished == {
        "updated": True,
        "state": h.STATE_OUTCOME_UNKNOWN,
        "reason_code": "UNKNOWN_WRITE_RESULT",
    }
    before_bytes = store.state_path.read_bytes()
    before = _document(store)
    assert before["intent"]["state"] == h.STATE_OUTCOME_UNKNOWN
    assert before["intent"]["reason_code"] == "UNKNOWN_WRITE_RESULT"
    assert before["last_result"] == {
        "at": _utc("20:35:45"),
        "state": h.STATE_OUTCOME_UNKNOWN,
        "reason_code": "UNKNOWN_WRITE_RESULT",
        "exit_code": 1,
    }
    assert before["intent"]["attempt_count"] == 1
    assert before["intent"]["lease_owner"] == ""
    assert before["intent"]["lease_token"] == ""
    assert before["intent"]["lease_expires_at"] is None
    assert "禁止自动重试" in before["intent"]["next_action"]

    marked = store.mark_opportunities_exhausted(
        now=_at("20:35:45"), authorized=True, final_attempt=True
    )
    assert marked == {
        "updated": False,
        "state": h.STATE_OUTCOME_UNKNOWN,
        "reason_code": "UNKNOWN_WRITE_RESULT",
    }
    assert store.state_path.read_bytes() == before_bytes
    assert not (tmp_path / "fake-cli.log").exists()  # actual fake CLI calls: 0

    for stamp, final_attempt in (
        ("20:35:45", True),
        ("20:36:01", False),
        ("20:36:02", False),
    ):
        now[0] = _at(stamp)
        repeated = store.mark_opportunities_exhausted(
            now=now[0], authorized=True, final_attempt=final_attempt
        )
        assert repeated == marked
        assert store.state_path.read_bytes() == before_bytes
        view = store.read_view()
        assert view["state"] == h.STATE_OUTCOME_UNKNOWN
        assert view["reason_code"] == "UNKNOWN_WRITE_RESULT"
        assert view["last_result"] == before["last_result"]
        assert view["manual_action_required"] is True
        assert "禁止自动" in view["next_action"]
        assert "重试" in view["next_action"] or "重做" in view["next_action"]
        assert view["intent"]["attempt_count"] == 1
        assert view["intent"]["lease_expires_at"] is None
        assert store.state_path.read_bytes() == before_bytes
        assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


def test_r2_mark_exhausted_cannot_overwrite_running_valid_lease_and_late_receipt_wins(
    tmp_path, monkeypatch
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    claim = _claim_running(store, now[0])
    before_bytes = store.state_path.read_bytes()
    before = _document(store)
    assert before["intent"]["lease_expires_at"] == _utc("20:38:02")

    marked = store.mark_opportunities_exhausted(
        now=_at("20:35:45"), authorized=True, final_attempt=True
    )
    assert marked == {
        "updated": False,
        "state": h.STATE_RUNNING,
        "reason_code": "INTENT_RUNNING_ELSEWHERE",
    }
    assert store.state_path.read_bytes() == before_bytes

    for stamp in ("20:35:45", "20:36:01"):
        now[0] = _at(stamp)
        view = store.read_view()
        assert view["state"] == h.STATE_RUNNING
        assert view["reason_code"] == ""
        assert view["manual_action_required"] is False
        assert view["intent"]["attempt_count"] == 1
        assert view["intent"]["lease_expires_at"] == _utc("20:38:02")
        assert store.state_path.read_bytes() == before_bytes

    now[0] = _at("20:35:45")
    denied = store.claim_for_closeout(
        now=now[0], authorized=True, owner="second-host"
    )
    assert denied == {
        "claimed": False,
        "reason_code": "INTENT_RUNNING_ELSEWHERE",
        "state": h.STATE_RUNNING,
        "intent_id": before["intent"]["intent_id"],
    }
    assert store.state_path.read_bytes() == before_bytes

    # The exhaustion probe was not a new attempt and did not invalidate the
    # original, still-valid child receipt.
    now[0] = _at("20:35:50")
    finished = store.finish_after_child(
        now=now[0],
        exit_code=0,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
    )
    assert finished == {
        "updated": True,
        "state": h.STATE_WAITING,
        "reason_code": "CLOSEOUT_NOT_FINAL",
    }
    after = _document(store)
    assert after["intent"]["attempt_count"] == 1
    assert after["intent"]["last_exit_code"] == 0
    assert after["intent"]["lease_owner"] == ""
    assert after["intent"]["lease_token"] == ""
    assert after["intent"]["lease_expires_at"] is None
    assert after["last_result"] == {
        "at": _utc("20:35:50"),
        "state": h.STATE_WAITING,
        "reason_code": "CLOSEOUT_NOT_FINAL",
        "exit_code": 0,
    }
    assert not (tmp_path / "fake-cli.log").exists()  # service-only fixture
    _assert_fresh(calls)


def test_r2_running_expired_with_active_writer_is_never_terminalized(
    tmp_path, monkeypatch
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    _claim_running(store, now[0], lease_seconds=1)
    holder = ProcessLock(store.production_lock_path).acquire(
        owner={"pid": 4242, "command": "synthetic-writer"}
    )
    try:
        now[0] = _at("20:36:01")
        before_bytes = store.state_path.read_bytes()
        marked = store.mark_opportunities_exhausted(
            now=now[0], authorized=True, final_attempt=False
        )
        assert marked == {
            "updated": False,
            "state": h.STATE_RUNNING,
            "reason_code": "INTENT_RUNNING_ELSEWHERE",
        }
        assert store.state_path.read_bytes() == before_bytes
        view = store.read_view()
        assert view["state"] == h.STATE_RUNNING
        assert view["reason_code"] == ""
        assert view["manual_action_required"] is False
        assert store.state_path.read_bytes() == before_bytes

        now[0] = _at("20:35:45")
        denied = store.claim_for_closeout(
            now=now[0], authorized=True, owner="second-host"
        )
        assert denied["claimed"] is False
        assert denied["state"] == h.STATE_RUNNING
        assert denied["reason_code"] == "INTENT_RUNNING_ELSEWHERE"
        assert store.state_path.read_bytes() == before_bytes
    finally:
        holder.release()

    now[0] = _at("20:36:01")
    before_released = store.state_path.read_bytes()
    view = store.read_view()
    assert view["state"] == h.STATE_OUTCOME_UNKNOWN
    assert view["reason_code"] == EXPIRED_REASON
    assert view["recorded_state"] == h.STATE_RUNNING
    assert view["last_result"] is None
    assert view["manual_action_required"] is True
    assert view["lease_expired"] is True
    assert view["writer_active"] is False
    assert view["derived_from_clock"] is True
    assert "禁止自动重做" in view["next_action"]
    assert "人工收口" not in view["next_action"]
    assert store.state_path.read_bytes() == before_released

    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=False
    )
    assert marked == {
        "updated": True,
        "state": h.STATE_OUTCOME_UNKNOWN,
        "reason_code": EXPIRED_REASON,
    }
    after_bytes = store.state_path.read_bytes()
    after = _document(store)
    intent = after["intent"]
    assert intent["state"] == h.STATE_OUTCOME_UNKNOWN
    assert intent["reason_code"] == EXPIRED_REASON
    assert intent["next_action"] == "人工核对正式状态与登记；禁止自动重做"
    assert intent["attempt_count"] == 1
    assert intent.get("last_exit_code") is None
    assert intent["lease_owner"] == "r2-host"
    assert intent["lease_expires_at"] == _utc("20:35:03")
    assert len(intent["lease_token"]) == 32
    assert intent["updated_at"] == _utc("20:36:01")
    assert "last_result" not in intent
    assert after.get("last_result") is None

    for stamp in ("20:36:01", "20:36:02"):
        now[0] = _at(stamp)
        repeated = store.mark_opportunities_exhausted(
            now=now[0], authorized=True, final_attempt=False
        )
        assert repeated == {
            "updated": False,
            "state": h.STATE_OUTCOME_UNKNOWN,
            "reason_code": EXPIRED_REASON,
        }
        assert store.state_path.read_bytes() == after_bytes
        view = store.read_view()
        assert view["state"] == h.STATE_OUTCOME_UNKNOWN
        assert view["reason_code"] == EXPIRED_REASON
        assert view["last_result"] is None
        assert store.state_path.read_bytes() == after_bytes
    denied = store.claim_for_closeout(
        now=now[0], authorized=True, owner="next-host"
    )
    assert denied["claimed"] is False
    assert store.state_path.read_bytes() == after_bytes
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


def test_r2_expired_orphan_read_claim_and_mark_agree_without_read_side_effect(
    tmp_path, monkeypatch
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    _claim_running(store, now[0], lease_seconds=1)
    original = store.state_path.read_bytes()
    assert _document(store)["intent"]["state"] == h.STATE_RUNNING

    for stamp in ("20:35:45", "20:36:01"):
        now[0] = _at(stamp)
        view = store.read_view()
        assert view["state"] == h.STATE_OUTCOME_UNKNOWN
        assert view["reason_code"] == EXPIRED_REASON
        assert view["recorded_state"] == h.STATE_RUNNING
        assert view["intent"]["state"] == h.STATE_RUNNING
        assert view["last_result"] is None
        assert view["manual_action_required"] is True
        assert "禁止自动重做" in view["next_action"]
        assert store.state_path.read_bytes() == original

    now[0] = _at("20:35:45")
    claimed = store.claim_for_closeout(
        now=now[0], authorized=True, owner="recovery-host"
    )
    assert claimed == {
        "claimed": False,
        "reason_code": EXPIRED_REASON,
        "state": h.STATE_OUTCOME_UNKNOWN,
        "intent_id": _document(store)["intent"]["intent_id"],
    }
    after_bytes = store.state_path.read_bytes()
    after = _document(store)
    assert after["intent"]["state"] == h.STATE_OUTCOME_UNKNOWN
    assert after["intent"]["reason_code"] == EXPIRED_REASON
    assert after["intent"]["attempt_count"] == 1
    assert after["intent"]["lease_expires_at"] == _utc("20:35:03")
    assert after["intent"]["updated_at"] == _utc("20:35:45")
    assert after.get("last_result") is None
    assert after_bytes != original

    now[0] = _at("20:36:01")
    view = store.read_view()
    assert view["state"] == h.STATE_OUTCOME_UNKNOWN
    assert view["reason_code"] == EXPIRED_REASON
    assert store.state_path.read_bytes() == after_bytes
    denied = store.claim_for_closeout(
        now=now[0], authorized=True, owner="late-host"
    )
    assert denied["claimed"] is False
    assert store.state_path.read_bytes() == after_bytes
    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=False
    )
    assert marked == {
        "updated": False,
        "state": h.STATE_OUTCOME_UNKNOWN,
        "reason_code": EXPIRED_REASON,
    }
    assert store.state_path.read_bytes() == after_bytes
    _assert_fresh(calls)


@pytest.mark.parametrize("mode", ["inspect_raises", "existing_path_unopenable"])
def test_r2_writer_lock_probe_failure_cannot_terminalize_expired_running(
    tmp_path, monkeypatch, mode
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    _claim_running(store, now[0], lease_seconds=1)
    now[0] = _at("20:35:45")
    before_bytes = store.state_path.read_bytes()

    with monkeypatch.context() as local:
        if mode == "inspect_raises":
            def raise_probe(cls, path):
                raise PermissionError("synthetic lock probe failure")

            local.setattr(h.ProcessLock, "inspect", classmethod(raise_probe))
        else:
            # ProcessLock.inspect reports inactive for a non-file path; a
            # second check must not trust that negative if it cannot open it.
            store.production_lock_path.mkdir()
        marked = store.mark_opportunities_exhausted(
            now=now[0], authorized=True, final_attempt=True
        )
        assert marked == {
            "updated": False,
            "state": h.STATE_RUNNING,
            "reason_code": "WRITER_LOCK_UNKNOWN",
        }
        assert store.state_path.read_bytes() == before_bytes
        claimed = store.claim_for_closeout(
            now=now[0], authorized=True, owner="second-host"
        )
        assert claimed["claimed"] is False
        assert claimed["state"] == h.STATE_RUNNING
        assert claimed["reason_code"] == "WRITER_LOCK_UNKNOWN"
        assert store.state_path.read_bytes() == before_bytes
        view = store.read_view()
        assert view["state"] == h.STATE_RUNNING
        assert view["manual_action_required"] is False
        assert store.state_path.read_bytes() == before_bytes
    if mode == "existing_path_unopenable":
        store.production_lock_path.rmdir()

    now[0] = _at("20:36:01")
    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=False
    )
    assert marked == {
        "updated": True,
        "state": h.STATE_OUTCOME_UNKNOWN,
        "reason_code": EXPIRED_REASON,
    }
    assert _document(store)["intent"]["state"] == h.STATE_OUTCOME_UNKNOWN
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


@pytest.mark.parametrize("damaged_expiry", [None, "not-a-timestamp"])
def test_r2_running_with_unproven_lease_expiry_is_not_terminalized(
    tmp_path, monkeypatch, damaged_expiry
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    _claim_running(store, now[0])
    doc = _document(store)
    doc["intent"]["lease_expires_at"] = damaged_expiry
    store.state_path.write_text(
        json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    before_bytes = store.state_path.read_bytes()
    now[0] = _at("20:36:01")
    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=False
    )
    assert marked["updated"] is False
    assert marked["state"] == h.STATE_RUNNING
    assert store.state_path.read_bytes() == before_bytes
    view = store.read_view()
    assert view["state"] == h.STATE_RUNNING
    assert view["manual_action_required"] is False
    assert store.state_path.read_bytes() == before_bytes
    now[0] = _at("20:35:45")
    claimed = store.claim_for_closeout(
        now=now[0], authorized=True, owner="second-host"
    )
    assert claimed["claimed"] is False
    assert claimed["state"] == h.STATE_RUNNING
    assert store.state_path.read_bytes() == before_bytes
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


@pytest.mark.parametrize(
    ("finish_kwargs", "expected_reason", "expected_exit"),
    [
        ({"exit_code": 0, "manual_blocked": True}, "MANUAL_BLOCKER", 0),
        ({"exit_code": 2}, "CLI_EXIT_2", 2),
    ],
)
def test_r2_mark_exhausted_never_erases_a_specific_blocked_reason(
    tmp_path, monkeypatch, finish_kwargs, expected_reason, expected_exit
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    claim = _claim_running(store, now[0])
    now[0] = _at("20:35:40")
    finished = store.finish_after_child(
        now=now[0],
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
        final_verified=False,
        **finish_kwargs,
    )
    assert finished == {
        "updated": True,
        "state": h.STATE_BLOCKED,
        "reason_code": expected_reason,
    }
    before_bytes = store.state_path.read_bytes()
    before = _document(store)
    original_next_action = before["intent"]["next_action"]
    assert before["last_result"] == {
        "at": _utc("20:35:40"),
        "state": h.STATE_BLOCKED,
        "reason_code": expected_reason,
        "exit_code": expected_exit,
    }
    assert "禁止自动" in original_next_action

    for stamp, final_attempt in (
        ("20:35:45", True),
        ("20:35:45", True),
        ("20:36:01", False),
    ):
        now[0] = _at(stamp)
        marked = store.mark_opportunities_exhausted(
            now=now[0], authorized=True, final_attempt=final_attempt
        )
        assert marked == {
            "updated": False,
            "state": h.STATE_BLOCKED,
            "reason_code": expected_reason,
        }
        assert store.state_path.read_bytes() == before_bytes
        view = store.read_view()
        assert view["state"] == h.STATE_BLOCKED
        assert view["reason_code"] == expected_reason
        assert view["last_result"] == before["last_result"]
        assert view["next_action"] == original_next_action
        assert view["manual_action_required"] is True
        assert store.state_path.read_bytes() == before_bytes
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


@pytest.mark.parametrize(
    ("mode", "stamp", "final_attempt"),
    [
        ("pending", "20:35:45", True),
        ("pending", "20:36:01", False),
        ("waiting", "20:35:45", True),
        ("waiting", "20:36:01", False),
    ],
)
def test_r2_only_pending_or_waiting_becomes_generic_exhaustion_and_repeat_is_noop(
    tmp_path, monkeypatch, mode, stamp, final_attempt
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    registered = store.register_due(
        now=now[0], context="scheduled_wake", authorized=True, owner="r2-host"
    )
    assert registered["registered"] is True
    if mode == "waiting":
        claim = _claim_running(store, now[0])
        now[0] = _at("20:35:40")
        finished = store.finish_after_child(
            now=now[0],
            exit_code=0,
            authorized=True,
            lease_token=claim["lease_token"],
            writer_active=False,
            final_verified=False,
        )
        assert finished["state"] == h.STATE_WAITING
        assert _document(store)["intent"]["attempt_count"] == 1
    else:
        assert _document(store)["intent"]["attempt_count"] == 0
    before_bytes = store.state_path.read_bytes()

    now[0] = _at(stamp)
    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=final_attempt
    )
    assert marked == {
        "updated": True,
        "state": h.STATE_BLOCKED,
        "reason_code": "AUTO_OPPORTUNITIES_EXHAUSTED",
    }
    after_bytes = store.state_path.read_bytes()
    assert after_bytes != before_bytes
    after = _document(store)
    intent = after["intent"]
    assert intent["state"] == h.STATE_BLOCKED
    assert intent["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert intent["next_action"] == (
        "请在 Dashboard 查看具体原因并使用人工收口入口；不跨日重放"
    )
    assert intent["attempt_count"] == (1 if mode == "waiting" else 0)
    assert intent["lease_owner"] == ""
    assert intent.get("lease_token", "") == ""
    assert intent["lease_expires_at"] is None
    assert after["last_result"] == {
        "at": _utc(stamp),
        "state": h.STATE_BLOCKED,
        "reason_code": "AUTO_OPPORTUNITIES_EXHAUSTED",
    }

    for repeat_stamp, repeat_flag in ((stamp, final_attempt), ("20:36:05", False)):
        now[0] = _at(repeat_stamp)
        repeated = store.mark_opportunities_exhausted(
            now=now[0], authorized=True, final_attempt=repeat_flag
        )
        assert repeated == {
            "updated": False,
            "state": h.STATE_BLOCKED,
            "reason_code": "AUTO_OPPORTUNITIES_EXHAUSTED",
        }
        assert store.state_path.read_bytes() == after_bytes
        view = store.read_view()
        assert view["state"] == h.STATE_BLOCKED
        assert view["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
        assert view["last_result"] == after["last_result"]
        assert store.state_path.read_bytes() == after_bytes
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


@pytest.mark.parametrize(
    ("stamp", "final_attempt"), [("20:35:45", True), ("20:36:01", False)]
)
def test_r2_mark_exhausted_without_intent_creates_no_fake_task(
    tmp_path, monkeypatch, stamp, final_attempt
):
    calls, _ = _verify_spy(monkeypatch)
    now = [_at(stamp)]
    store = _store(tmp_path, now)
    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=final_attempt
    )
    assert marked == {"updated": False, "reason_code": "NO_INTENT"}
    assert not store.state_path.exists()
    view = store.read_view()
    if stamp == "20:35:45":
        assert view["state"] == "NONE"
    else:
        assert view["state"] == h.STATE_BLOCKED
    assert not store.state_path.exists()
    now[0] = _at("20:36:01")
    view = store.read_view()
    assert view["state"] == h.STATE_BLOCKED
    assert view["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert view["recorded_state"] == "NONE"
    assert not store.state_path.exists()
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


def test_r2_authoritative_final_reconciles_unknown_to_done_once(
    tmp_path, monkeypatch
):
    calls, verification = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path, now)
    claim = _claim_running(store, now[0])
    now[0] = _at("20:35:45")
    finished = store.finish_after_child(
        now=now[0],
        exit_code=1,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
        unknown_write=True,
    )
    assert finished["state"] == h.STATE_OUTCOME_UNKNOWN
    verification["available"] = True
    before_bytes = store.state_path.read_bytes()
    now[0] = _at("20:36:01")
    marked = store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=False
    )
    assert marked == {
        "updated": True,
        "state": h.STATE_DONE,
        "reason_code": "FINALIZED_VERIFIED",
    }
    after_bytes = store.state_path.read_bytes()
    assert after_bytes != before_bytes
    after = _document(store)
    intent = after["intent"]
    assert intent["state"] == h.STATE_DONE
    assert intent["reason_code"] == "FINALIZED_VERIFIED"
    assert intent["next_action"] == ""
    assert intent["completed_at"] == _utc("20:36:01")
    assert intent["updated_at"] == _utc("20:36:01")
    assert intent["attempt_count"] == 1
    assert after["last_result"] == {
        "at": _utc("20:36:01"),
        "state": h.STATE_DONE,
        "reason_code": "FINALIZED_VERIFIED",
    }
    repeated = store.mark_opportunities_exhausted(
        now=_at("20:36:02"), authorized=True, final_attempt=False
    )
    assert repeated == {"updated": False, "reason_code": "ALREADY_DONE"}
    assert store.state_path.read_bytes() == after_bytes
    view = store.read_view()
    assert view["state"] == h.STATE_DONE
    assert view["reason_code"] == "FINALIZED_VERIFIED"
    assert store.state_path.read_bytes() == after_bytes
    assert not (tmp_path / "fake-cli.log").exists()
    _assert_fresh(calls)


def test_r2_all_authoritative_verifications_request_a_fresh_read(tmp_path, monkeypatch):
    calls, verification = _verify_spy(monkeypatch)
    now = [_at("20:35:02")]
    store = _store(tmp_path / "run1", now)
    claim = _claim_running(store, now[0])
    now[0] = _at("20:35:40")
    store.finish_after_child(
        now=now[0],
        exit_code=0,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
    )
    now[0] = _at("20:35:45")
    store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=True
    )
    now[0] = _at("20:36:01")
    store.read_view()

    empty = _store(tmp_path / "run2", now)
    assert empty.read_view()["state"] == h.STATE_BLOCKED

    done_store = _store(tmp_path / "run3", now)
    now[0] = _at("20:35:02")
    done_claim = _claim_running(done_store, now[0])
    verification["available"] = True
    now[0] = _at("20:35:40")
    done_store.finish_after_child(
        now=now[0],
        exit_code=0,
        authorized=True,
        lease_token=done_claim["lease_token"],
        writer_active=False,
    )
    now[0] = _at("20:36:01")
    assert done_store.read_view()["state"] == h.STATE_DONE
    assert done_store.mark_opportunities_exhausted(
        now=now[0], authorized=True, final_attempt=False
    ) == {"updated": False, "reason_code": "ALREADY_DONE"}
    _assert_fresh(calls)
    assert len(calls) >= 9
