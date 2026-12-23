"""Durable per-business-day closeout intent/hand-off for the Windows host (E2)."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import time as _time
from typing import Any, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.services.audit_deliveries import verify_final_delivery
from app.services.daily_audit_store import LeaseUnavailable, ProcessLock
from app.services.incremental_audit_runtime import runtime_paths


SH = ZoneInfo("Asia/Shanghai")
STATE_PENDING = "PENDING"
STATE_RUNNING = "RUNNING"
STATE_WAITING = "WAITING"
STATE_BLOCKED = "BLOCKED"
STATE_OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
STATE_DONE = "DONE"
ACTIVE_INTENT_STATES = {STATE_PENDING, STATE_RUNNING, STATE_WAITING}
_TERMINAL = {STATE_BLOCKED, STATE_OUTCOME_UNKNOWN, STATE_DONE}
_EXHAUSTED_NEXT_ACTION = "请在 Dashboard 查看具体原因并使用人工收口入口；不跨日重放"
_DONE_INVALID_NEXT_ACTION = (
    "原交接已记录 DONE，但正式成品/登记复验失败；禁止自动重做，"
    "请人工核对正式文件、清单哈希与登记后走人工收口入口"
)
_RUNNING_LEASE_EXPIRED_REASON = "RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL"
_RUNNING_LEASE_EXPIRED_NEXT_ACTION = "人工核对正式状态与登记；禁止自动重做"
_WRITER_LOCK_UNKNOWN_REASON = "WRITER_LOCK_UNKNOWN"


class HandoffError(RuntimeError):
    code = "HANDOFF_ERROR"


class HandoffForbidden(HandoffError):
    code = "HANDOFF_NOT_AUTHORIZED"


class HandoffCorrupt(HandoffError):
    code = "HANDOFF_STATE_CORRUPT"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("handoff clock/time must be timezone-aware")
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _as_aware(value).isoformat(timespec="seconds")


def _local(value: datetime) -> datetime:
    return _as_aware(value).astimezone(SH)


def business_date_in_shanghai(now: datetime) -> str:
    return _local(now).date().isoformat()


def closeout_cutoff(business_date: str) -> datetime:
    day = datetime.fromisoformat(business_date).date()
    return datetime.combine(day, time(18, 0), SH).astimezone(timezone.utc)


def is_legal_scheduled_closeout_wake(now: datetime) -> bool:
    local = _local(now)
    if local.weekday() >= 5:
        return False
    minute_of_day = local.hour * 60 + local.minute
    # The scheduler selects a minute slot. Host startup adds seconds and jitter.
    if 18 * 60 <= minute_of_day <= 20 * 60 and local.minute % 5 == 0:
        return True
    return minute_of_day == 20 * 60 + 35


def is_post_cross_due(now: datetime) -> bool:
    local = _local(now)
    if local.weekday() >= 5:
        return False
    minute_of_day = local.hour * 60 + local.minute
    return 18 * 60 <= minute_of_day < 20 * 60 + 36


def _after_last_automatic_opportunity(business_date: str, now: datetime) -> bool:
    try:
        day = datetime.fromisoformat(business_date).date()
    except ValueError:
        return False
    if day.weekday() >= 5:
        return False
    cutoff = datetime.combine(day, time(20, 36), SH).astimezone(timezone.utc)
    return _as_aware(now) >= cutoff


def phase_budget_decision(
    *,
    phase: str,
    requested_budget_seconds: float,
    remaining_host_seconds: float,
    seconds_to_switch: float | None,
    exit_grace_seconds: float,
    final_reserve_seconds: float,
    minimum_tick_seconds: float = 60.0,
) -> dict[str, Any]:
    """Pure host-budget calculation: phase+grace+reserve <= remaining host."""

    remaining = max(0.0, float(remaining_host_seconds))
    usable = remaining - max(0.0, float(exit_grace_seconds)) - max(0.0, float(final_reserve_seconds))
    if seconds_to_switch is not None:
        usable = min(usable, max(0.0, float(seconds_to_switch)) - max(0.0, float(exit_grace_seconds)) - max(0.0, float(final_reserve_seconds)))
    allowed = min(max(0.0, float(requested_budget_seconds)), max(0.0, usable))
    minimum_needed = minimum_tick_seconds if phase == "tick" else min(
        max(0.0, float(requested_budget_seconds)), 120.0
    )
    if allowed < minimum_needed:
        return {
            "deferred": True,
            "reason": "CRITICAL_BUDGET_DEFERRED" if phase == "tick" else "CLOSEOUT_BUDGET_DEFERRED",
            "budget_seconds": 0.0,
            "remaining_after_phase": remaining,
        }
    if allowed < 1.0:
        return {
            "deferred": True,
            "reason": "INSUFFICIENT_BUDGET",
            "budget_seconds": 0.0,
            "remaining_after_phase": remaining,
        }
    return {
        "deferred": False,
        "reason": "BUDGET_ALLOWED",
        "budget_seconds": allowed,
        "remaining_after_phase": remaining - allowed,
    }


class CloseoutHandoffStore:
    SCHEMA = 1

    def __init__(
        self,
        runtime_root: str | Path,
        business_date: str,
        *,
        clock=lambda: _utc_now(),
        lock_wait_seconds: float = 2.0,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.business_date = business_date
        paths = runtime_paths(business_date, self.runtime_root)
        self.run_dir = paths.run_dir
        self.state_path = paths.run_dir / "closeout_handoff.json"
        self.lock_path = paths.run_dir / ".closeout_handoff.lock"
        self.production_lock_path = paths.lock_path
        self._clock = clock
        self.lock_wait_seconds = float(lock_wait_seconds)

    def _now(self) -> datetime:
        return _as_aware(self._clock())

    def _verify_final(self) -> dict[str, Any]:
        # Closeout decisions are authoritative: never reuse a cached file fact.
        return verify_final_delivery(
            self.business_date, self.runtime_root, fresh=True
        )

    def _lease_status(self, intent: Mapping[str, Any], current: datetime) -> str:
        raw = intent.get("lease_expires_at")
        if not raw:
            return "unknown"
        try:
            expires = _as_aware(datetime.fromisoformat(str(raw)))
        except (TypeError, ValueError):
            return "unknown"
        return "active" if current < expires else "expired"

    def _writer_lock_activity(self) -> bool | None:
        """True=active, False=proven released, None=probe not trustworthy."""

        try:
            probe = ProcessLock.inspect(self.production_lock_path)
        except Exception:  # noqa: BLE001 - any failed probe is not a release proof
            return None
        if not isinstance(probe, Mapping):
            return None
        active = probe.get("active")
        if not isinstance(active, bool):
            return None
        if active:
            return True
        # ProcessLock.inspect maps an unreadable existing lock path to inactive.
        # A negative is only usable if the path is actually absent or openable.
        try:
            with self.production_lock_path.open("r+b"):
                pass
        except FileNotFoundError:
            return False
        except OSError:
            return None
        return False

    def _lock(self) -> ProcessLock:
        deadline = _time.monotonic() + self.lock_wait_seconds
        while True:
            lock = ProcessLock(self.lock_path)
            try:
                return lock.acquire(owner={"pid": os.getpid(), "command": "closeout-handoff"})
            except LeaseUnavailable:
                if _time.monotonic() >= deadline:
                    raise HandoffError("HANDOFF_STATE_LOCK_BUSY")
                _time.sleep(0.02)

    def _empty(self) -> dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "business_date": self.business_date,
            "generation": 0,
            "intent": None,
            "history": [],
        }

    def _load_locked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._empty()
        try:
            doc = json.loads(self.state_path.read_text(encoding="utf-8"))
            if (
                not isinstance(doc, dict)
                or doc.get("schema") != self.SCHEMA
                or doc.get("business_date") != self.business_date
                or not isinstance(doc.get("generation"), int)
            ):
                raise ValueError("schema")
            if not isinstance(doc.get("history", []), list):
                raise ValueError("history")
            if doc.get("intent") is not None and not isinstance(doc.get("intent"), dict):
                raise ValueError("intent")
            return doc
        except (OSError, ValueError, UnicodeError) as exc:
            raise HandoffCorrupt("closeout handoff state is corrupt/unreadable") from exc

    def _save_locked(self, doc: dict[str, Any]) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(
            f".{self.state_path.name}.{os.getpid()}.{uuid4().hex}.tmp"
        )
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(doc, stream, ensure_ascii=False, sort_keys=True, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
        except OSError as exc:
            raise HandoffError("HANDOFF_STATE_WRITE_FAILED") from exc
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _public_intent(self, intent: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(intent, Mapping):
            return None
        return {
            k: v for k, v in intent.items()
            if k not in {"lease_owner", "lease_token"}
        }

    def read_view(self) -> dict[str, Any]:
        current = self._now()
        after_last_opportunity = _after_last_automatic_opportunity(
            self.business_date, current
        )
        if not self.state_path.exists():
            if after_last_opportunity:
                final = self._verify_final()
                if final.get("available"):
                    return {
                        "available": True,
                        "state": STATE_DONE,
                        "reason_code": "FINALIZED_VERIFIED",
                        "generation": 0,
                        "intent": None,
                        "last_result": None,
                        "next_action": "",
                        "manual_action_required": False,
                        "recorded_state": "NONE",
                        "derived_from_delivery": True,
                    }
                return {
                    "available": True,
                    "state": STATE_BLOCKED,
                    "reason_code": "AUTO_OPPORTUNITIES_EXHAUSTED",
                    "generation": 0,
                    "intent": None,
                    "last_result": None,
                    "next_action": _EXHAUSTED_NEXT_ACTION,
                    "manual_action_required": True,
                    "recorded_state": "NONE",
                    "derived_from_clock": True,
                }
            return {
                "available": True,
                "state": "NONE",
                "reason_code": "NO_HANDOFF_INTENT",
                "generation": 0,
                "intent": None,
                "last_result": None,
                "next_action": None,
            }
        try:
            doc = self._load_locked()
        except HandoffCorrupt:
            return {
                "available": False,
                "state": "CORRUPT",
                "reason_code": "HANDOFF_STATE_CORRUPT",
                "generation": 0,
                "intent": None,
                "last_result": None,
                "next_action": "人工核查收口交接状态；不得报告已排队",
            }
        intent = doc.get("intent")
        public = self._public_intent(intent)
        state = str((intent or {}).get("state") or "NONE")
        view = {
            "available": True,
            "state": state,
            "reason_code": str((intent or {}).get("reason_code") or ""),
            "generation": int((intent or {}).get("generation") or doc.get("generation") or 0),
            "intent": public,
            "last_result": doc.get("last_result"),
            "next_action": str((intent or {}).get("next_action") or ""),
            "manual_action_required": state in {STATE_BLOCKED, STATE_OUTCOME_UNKNOWN},
        }
        if state == STATE_DONE:
            final = self._verify_final()
            if final.get("available"):
                return view
            delivery_reason = str(final.get("reason_code") or "UNKNOWN_FINAL")
            view.update(
                state=STATE_BLOCKED,
                reason_code="DONE_FINAL_VERIFICATION_FAILED",
                delivery_reason_code=delivery_reason,
                delivery_state=str(final.get("state") or "UNKNOWN"),
                recorded_state=STATE_DONE,
                next_action=_DONE_INVALID_NEXT_ACTION,
                manual_action_required=True,
                integrity_error=True,
            )
            return view
        running_expired = (
            state == STATE_RUNNING
            and self._lease_status(intent or {}, current) == "expired"
        )
        if after_last_opportunity or running_expired:
            final = self._verify_final()
            if final.get("available"):
                view.update(
                    state=STATE_DONE,
                    reason_code="FINALIZED_VERIFIED",
                    recorded_state=state,
                    next_action="",
                    manual_action_required=False,
                    derived_from_delivery=True,
                )
                return view
        if not after_last_opportunity:
            if running_expired:
                writer_active = self._writer_lock_activity()
                if writer_active is False:
                    view.update(
                        state=STATE_OUTCOME_UNKNOWN,
                        reason_code=_RUNNING_LEASE_EXPIRED_REASON,
                        recorded_state=STATE_RUNNING,
                        next_action=_RUNNING_LEASE_EXPIRED_NEXT_ACTION,
                        manual_action_required=True,
                        lease_expired=True,
                        writer_active=False,
                        derived_from_clock=True,
                    )
            return view
        if state in {STATE_BLOCKED, STATE_OUTCOME_UNKNOWN}:
            return view
        if state == STATE_RUNNING:
            if not running_expired:
                return view
            if self._writer_lock_activity() is not False:
                return view
            view.update(
                state=STATE_OUTCOME_UNKNOWN,
                reason_code=_RUNNING_LEASE_EXPIRED_REASON,
                recorded_state=STATE_RUNNING,
                next_action=_RUNNING_LEASE_EXPIRED_NEXT_ACTION,
                manual_action_required=True,
                lease_expired=True,
                writer_active=False,
                derived_from_clock=True,
            )
            return view
        if state in {STATE_PENDING, STATE_WAITING}:
            view.update(
                state=STATE_BLOCKED,
                reason_code="AUTO_OPPORTUNITIES_EXHAUSTED",
                recorded_state=state,
                next_action=_EXHAUSTED_NEXT_ACTION,
                manual_action_required=True,
                derived_from_clock=True,
            )
        return view

    def register_due(
        self,
        *,
        now: datetime | None = None,
        context: str,
        authorized: bool,
        owner: str = "scheduled-host",
    ) -> dict[str, Any]:
        if not authorized:
            raise HandoffForbidden("only an authorized production scheduler may register intent")
        current = _as_aware(now or self._now())
        if business_date_in_shanghai(current) != self.business_date:
            return {"registered": False, "reason_code": "DIFFERENT_BUSINESS_DATE"}
        if not is_post_cross_due(current):
            return {"registered": False, "reason_code": "NOT_IN_DUE_WINDOW"}
        if context == "scheduled_wake" and not is_legal_scheduled_closeout_wake(current):
            return {"registered": False, "reason_code": "NOT_A_LEGAL_SCHEDULE_WAKE"}
        if context not in {"post_tick_cross", "scheduled_wake", "closeout_start"}:
            raise ValueError("unsupported handoff context")
        with self._lock():
            doc = self._load_locked()
            intent = doc.get("intent")
            if isinstance(intent, dict):
                state = intent.get("state")
                if state in ACTIVE_INTENT_STATES:
                    # Existing live/waiting intent is never overwritten.
                    intent["observed_due_at"] = intent.get("observed_due_at") or _iso(current)
                    self._save_locked(doc)
                    return {"registered": False, "reason_code": "ALREADY_REGISTERED",
                            "intent_id": intent.get("intent_id"), "state": state}
                if state in _TERMINAL:
                    # DONE is final; BLOCKED/OUTCOME_UNKNOWN need a human and
                    # must never be auto-replayed as a new generation.
                    return {"registered": False, "reason_code": "TERMINAL_INTENT_EXISTS",
                            "intent_id": intent.get("intent_id"), "state": state}
            previous = intent if isinstance(intent, dict) else None
            if previous is not None:
                doc.setdefault("history", []).append(dict(previous))
                doc["history"] = doc["history"][-20:]
            generation = int(doc.get("generation") or 0) + 1
            intent = {
                "intent_id": uuid4().hex,
                "generation": generation,
                "state": STATE_PENDING,
                "source": "scheduled-host",
                "context": context,
                "requested_at": _iso(current),
                "observed_due_at": _iso(current),
                "owner": owner,
                "run_mode": "production",
                "attempt_count": 0,
                "reason_code": "",
                "next_action": "bounded_closeout_dispatch",
                "lease_owner": "",
                "lease_expires_at": None,
                "created_at": _iso(self._now()),
            }
            doc["intent"] = intent
            doc["generation"] = generation
            self._save_locked(doc)
            return {"registered": True, "intent_id": intent["intent_id"],
                    "generation": generation, "state": STATE_PENDING}

    def claim_for_closeout(
        self,
        *,
        now: datetime | None = None,
        authorized: bool,
        owner: str,
        lease_seconds: float = 180.0,
    ) -> dict[str, Any]:
        """Claim only for an authorized scheduler closeout; verify existing FINALIZED."""

        if not authorized:
            raise HandoffForbidden("only an authorized production scheduler may consume intent")
        current = _as_aware(now or self._now())
        if business_date_in_shanghai(current) != self.business_date:
            return {"claimed": False, "reason_code": "DIFFERENT_BUSINESS_DATE"}
        if not is_post_cross_due(current) and not is_legal_scheduled_closeout_wake(current):
            return {"claimed": False, "reason_code": "NOT_DUE"}
        with self._lock():
            doc = self._load_locked()
            intent = doc.get("intent")
            if not isinstance(intent, dict):
                # Recovery without a durable request marker: the calendar and
                # formal state still establish the due fact at a legal wake.
                if not is_legal_scheduled_closeout_wake(current):
                    return {"claimed": False, "reason_code": "NO_DUE_INTENT"}
                intent = {
                    "intent_id": uuid4().hex,
                    "generation": int(doc.get("generation") or 0) + 1,
                    "state": STATE_PENDING,
                    "source": "scheduled-host",
                    "context": "calendar_recovery",
                    "requested_at": _iso(current),
                    "observed_due_at": _iso(current),
                    "owner": owner,
                    "run_mode": "production",
                    "attempt_count": 0,
                    "reason_code": "",
                    "next_action": "bounded_closeout_dispatch",
                    "lease_owner": "",
                    "lease_expires_at": None,
                    "created_at": _iso(self._now()),
                }
                doc["intent"] = intent
                doc["generation"] = intent["generation"]
            final = self._verify_final()
            if intent.get("state") == STATE_DONE:
                if not final.get("available"):
                    return {
                        "claimed": False,
                        "reason_code": "DONE_FINAL_VERIFICATION_FAILED",
                        "state": STATE_BLOCKED,
                        "recorded_state": STATE_DONE,
                        "delivery_reason_code": str(
                            final.get("reason_code") or "UNKNOWN_FINAL"
                        ),
                        "manual_action_required": True,
                        "intent_id": intent.get("intent_id"),
                    }
                return {"claimed": False, "reason_code": "ALREADY_FINALIZED",
                        "state": STATE_DONE, "intent_id": intent.get("intent_id")}
            if final.get("available"):
                intent["state"] = STATE_DONE
                intent["reason_code"] = "FINALIZED_VERIFIED"
                intent["next_action"] = ""
                intent["completed_at"] = intent.get("completed_at") or _iso(current)
                self._save_locked(doc)
                return {"claimed": False, "reason_code": "ALREADY_FINALIZED",
                        "state": STATE_DONE, "intent_id": intent.get("intent_id")}
            if intent.get("state") in {STATE_BLOCKED, STATE_OUTCOME_UNKNOWN}:
                return {"claimed": False, "reason_code": "MANUAL_OR_UNKNOWN_REQUIRED",
                        "state": intent.get("state"), "intent_id": intent.get("intent_id")}
            if intent.get("state") == STATE_RUNNING:
                if self._lease_status(intent, current) != "expired":
                    return {"claimed": False, "reason_code": "INTENT_RUNNING_ELSEWHERE",
                            "state": STATE_RUNNING, "intent_id": intent.get("intent_id")}
                writer_active = self._writer_lock_activity()
                if writer_active is True:
                    return {"claimed": False, "reason_code": "INTENT_RUNNING_ELSEWHERE",
                            "state": STATE_RUNNING, "intent_id": intent.get("intent_id")}
                if writer_active is None:
                    return {"claimed": False, "reason_code": _WRITER_LOCK_UNKNOWN_REASON,
                            "state": STATE_RUNNING, "intent_id": intent.get("intent_id")}
                # Expired lease and no OS writer: prior result is ambiguous, not
                # a licence to replay business writes.
                intent["state"] = STATE_OUTCOME_UNKNOWN
                intent["reason_code"] = _RUNNING_LEASE_EXPIRED_REASON
                intent["next_action"] = _RUNNING_LEASE_EXPIRED_NEXT_ACTION
                intent["updated_at"] = _iso(current)
                self._save_locked(doc)
                return {"claimed": False, "reason_code": _RUNNING_LEASE_EXPIRED_REASON,
                        "state": STATE_OUTCOME_UNKNOWN, "intent_id": intent.get("intent_id")}
            if intent.get("state") not in {STATE_PENDING, STATE_WAITING}:
                return {"claimed": False, "reason_code": "INTENT_NOT_CLAIMABLE",
                        "state": intent.get("state")}
            intent["state"] = STATE_RUNNING
            intent["attempt_count"] = int(intent.get("attempt_count") or 0) + 1
            intent["lease_owner"] = owner
            intent["lease_token"] = uuid4().hex
            intent["lease_expires_at"] = _iso(current + timedelta(seconds=float(lease_seconds)))
            intent["last_started_at"] = _iso(current)
            intent["reason_code"] = ""
            intent["next_action"] = "closeout_child_running"
            intent["updated_at"] = _iso(current)
            self._save_locked(doc)
            return {"claimed": True, "intent_id": intent["intent_id"],
                    "generation": intent["generation"], "lease_token": intent["lease_token"],
                    "attempt": intent["attempt_count"], "state": STATE_RUNNING}

    def finish_after_child(
        self,
        *,
        now: datetime | None = None,
        exit_code: int,
        authorized: bool,
        lease_token: str,
        writer_active: bool | None = None,
        manual_blocked: bool = False,
        unknown_write: bool = False,
        final_verified: bool | None = None,
    ) -> dict[str, Any]:
        if not authorized:
            raise HandoffForbidden("only an authorized production scheduler may update intent")
        current = _as_aware(now or self._now())
        with self._lock():
            doc = self._load_locked()
            intent = doc.get("intent")
            if not isinstance(intent, dict):
                return {"updated": False, "reason_code": "NO_INTENT"}
            if (intent.get("state") != STATE_RUNNING or not lease_token
                    or intent.get("lease_token") != lease_token):
                return {"updated": False, "reason_code": "STALE_CHILD_RESULT"}
            if final_verified is None:
                final_verified = bool(self._verify_final().get("available"))
            if final_verified:
                intent["state"] = STATE_DONE
                intent["reason_code"] = "FINALIZED_VERIFIED"
                intent["next_action"] = ""
                intent["completed_at"] = _iso(current)
            elif exit_code != 0 or manual_blocked or unknown_write:
                intent["state"] = STATE_OUTCOME_UNKNOWN if unknown_write else STATE_BLOCKED
                intent["reason_code"] = (
                    "UNKNOWN_WRITE_RESULT" if unknown_write else
                    "MANUAL_BLOCKER" if manual_blocked else f"CLI_EXIT_{int(exit_code)}"
                )
                intent["next_action"] = "人工核对 durable 状态；禁止自动重试或宣告完成"
            else:
                if writer_active is None:
                    writer_active = self._writer_lock_activity()
                    if writer_active is None:
                        return {"updated": False, "state": STATE_RUNNING,
                                "reason_code": _WRITER_LOCK_UNKNOWN_REASON}
                if writer_active:
                    intent["state"] = STATE_WAITING
                    intent["reason_code"] = "OTHER_WRITER_ACTIVE"
                    intent["next_action"] = "within_host_budget_retry_lock_only"
                else:
                    # exit 0/SKIPPED is never completion.  A deterministic non-final
                    # closeout waits for the next legal scheduled opportunity.
                    intent["state"] = STATE_WAITING
                    intent["reason_code"] = "CLOSEOUT_NOT_FINAL"
                    intent["next_action"] = (
                        "manual_closeout_if_after_2036"
                        if not is_post_cross_due(current)
                        else "next_legal_opportunity"
                    )
            intent["last_exit_code"] = int(exit_code)
            intent["updated_at"] = _iso(current)
            intent["lease_owner"] = ""
            intent["lease_token"] = ""
            intent["lease_expires_at"] = None
            intent["formal_verified_at_handoff"] = bool(final_verified)
            doc["last_result"] = {
                "at": _iso(current),
                "state": intent["state"],
                "reason_code": intent["reason_code"],
                "exit_code": int(exit_code),
            }
            self._save_locked(doc)
            return {"updated": True, "state": intent["state"], "reason_code": intent["reason_code"]}

    def mark_opportunities_exhausted(
        self,
        *,
        now: datetime | None = None,
        authorized: bool,
        final_attempt: bool = False,
    ) -> dict[str, Any]:
        if not authorized:
            raise HandoffForbidden("only an authorized production scheduler may update intent")
        current = _as_aware(now or self._now())
        day = datetime.fromisoformat(self.business_date).date()
        last_start = datetime.combine(day, time(20, 35), SH).astimezone(timezone.utc)
        last_end = datetime.combine(day, time(20, 36), SH).astimezone(timezone.utc)
        if current < last_start:
            return {"updated": False, "reason_code": "NOT_LAST_OPPORTUNITY"}
        if current < last_end and not final_attempt:
            return {"updated": False, "reason_code": "STILL_IN_OPPORTUNITY_WINDOW"}
        with self._lock():
            doc = self._load_locked()
            intent = doc.get("intent")
            if not isinstance(intent, dict):
                return {"updated": False, "reason_code": "NO_INTENT"}
            state = intent.get("state")
            final = self._verify_final()
            if state == STATE_DONE:
                if final.get("available"):
                    return {"updated": False, "reason_code": "ALREADY_DONE"}
                return {
                    "updated": False,
                    "state": STATE_BLOCKED,
                    "reason_code": "DONE_FINAL_VERIFICATION_FAILED",
                    "recorded_state": STATE_DONE,
                    "delivery_reason_code": str(
                        final.get("reason_code") or "UNKNOWN_FINAL"
                    ),
                    "manual_action_required": True,
                    "integrity_error": True,
                    "intent_id": intent.get("intent_id"),
                }
            if final.get("available"):
                intent["state"] = STATE_DONE
                intent["reason_code"] = "FINALIZED_VERIFIED"
                intent["next_action"] = ""
                intent["completed_at"] = intent.get("completed_at") or _iso(current)
                intent["updated_at"] = _iso(current)
                doc["last_result"] = {
                    "at": _iso(current),
                    "state": STATE_DONE,
                    "reason_code": "FINALIZED_VERIFIED",
                }
            elif state in {STATE_BLOCKED, STATE_OUTCOME_UNKNOWN}:
                return {
                    "updated": False,
                    "state": state,
                    "reason_code": str(intent.get("reason_code") or ""),
                }
            elif state == STATE_RUNNING:
                if self._lease_status(intent, current) != "expired":
                    return {"updated": False, "state": STATE_RUNNING,
                            "reason_code": "INTENT_RUNNING_ELSEWHERE"}
                writer_active = self._writer_lock_activity()
                if writer_active is True:
                    return {"updated": False, "state": STATE_RUNNING,
                            "reason_code": "INTENT_RUNNING_ELSEWHERE"}
                if writer_active is None:
                    return {"updated": False, "state": STATE_RUNNING,
                            "reason_code": _WRITER_LOCK_UNKNOWN_REASON}
                intent["state"] = STATE_OUTCOME_UNKNOWN
                intent["reason_code"] = _RUNNING_LEASE_EXPIRED_REASON
                intent["next_action"] = _RUNNING_LEASE_EXPIRED_NEXT_ACTION
                intent["updated_at"] = _iso(current)
            elif state in {STATE_PENDING, STATE_WAITING}:
                intent["state"] = STATE_BLOCKED
                intent["reason_code"] = "AUTO_OPPORTUNITIES_EXHAUSTED"
                intent["next_action"] = _EXHAUSTED_NEXT_ACTION
                intent["updated_at"] = _iso(current)
                doc["last_result"] = {
                    "at": _iso(current),
                    "state": STATE_BLOCKED,
                    "reason_code": "AUTO_OPPORTUNITIES_EXHAUSTED",
                }
            else:
                return {"updated": False, "state": state,
                        "reason_code": "INTENT_NOT_ELIGIBLE"}
            self._save_locked(doc)
            return {"updated": True, "state": intent["state"], "reason_code": intent["reason_code"]}


def read_handoff_view(
    business_date: str,
    runtime_root: Path | str | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    if runtime_root is None:
        from app.services.incremental_audit_runtime import DEFAULT_RUNTIME_ROOT

        runtime_root = DEFAULT_RUNTIME_ROOT
    if now is None:
        store = CloseoutHandoffStore(runtime_root, business_date)
    else:
        store = CloseoutHandoffStore(
            runtime_root, business_date, clock=lambda: now
        )
    return store.read_view()


__all__ = [
    "CloseoutHandoffStore",
    "HandoffCorrupt",
    "HandoffError",
    "HandoffForbidden",
    "STATE_BLOCKED",
    "STATE_DONE",
    "STATE_OUTCOME_UNKNOWN",
    "STATE_PENDING",
    "STATE_RUNNING",
    "STATE_WAITING",
    "business_date_in_shanghai",
    "closeout_cutoff",
    "is_legal_scheduled_closeout_wake",
    "is_post_cross_due",
    "phase_budget_decision",
    "read_handoff_view",
]
