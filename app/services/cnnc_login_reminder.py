"""Windows login reminder episode store + serve-only lifecycle (v1.3 B).

No import-time side effects.  The reminder thread is started only by the
explicit ``scripts.dashboard_service_guard.serve`` lifecycle.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from app.services.cnnc_auth_evidence import (
    CONFIRMED_INVALID,
    INDETERMINATE,
    VERIFIED_HEALTHY,
    classify_persisted_auth_evidence,
)
from app.services.cnnc_login_coordinator import ACTIVE_STATES, TERMINAL_STATES
from app.services.daily_audit_store import LeaseUnavailable, ProcessLock


EP_PENDING = "PENDING"
EP_CLAIMED = "CLAIMED"
EP_SHOWN = "SHOWN"
EP_SNOOZED = "SNOOZED"
EP_LOGIN_STARTED = "LOGIN_STARTED"
EP_RESOLVED = "RESOLVED"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    current = value or _now()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("reminder clock must be timezone-aware")
    return current.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def default_reminder_root() -> Path:
    configured = os.environ.get("CNNC_LOGIN_REMINDER_ROOT", "").strip()
    from scripts import cnnc_auth_core as core

    root = (Path(configured) if configured else Path(core.AUTH_DATA_DIR) / "cnnc_login_reminders").resolve()
    if root.drive.lower() != "e:":
        raise ValueError("reminder directory must resolve to E:")
    return root


def default_scope_key(user_session: str = "") -> str:
    identity = user_session or "|".join(
        (
            str(os.environ.get("USERDOMAIN", "")),
            str(os.environ.get("USERNAME", "")),
            str(os.environ.get("SESSIONNAME", "")),
        )
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


class LoginReminderCoordinator:
    SCHEMA = 1
    MAX_DISPLAY_ATTEMPTS = 3

    def __init__(
        self,
        state_root: str | Path | None = None,
        *,
        scope_key: str | None = None,
        clock: Callable[[], datetime] = _now,
        lock_wait_seconds: float = 2.0,
    ) -> None:
        self.state_root = Path(state_root) if state_root is not None else default_reminder_root()
        self.scope_key = scope_key or default_scope_key()
        self.state_dir = self.state_root / self.scope_key[:32]
        self.state_path = self.state_dir / "state.json"
        self.lock_path = self.state_dir / ".reminder.lock"
        self.service_lock_path = self.state_dir / ".reminder-service.lock"
        self.receipts_dir = self.state_dir / "receipts"
        self._clock = clock
        self.lock_wait_seconds = max(0.0, float(lock_wait_seconds))

    def _clock_iso(self) -> str:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("reminder clock must be timezone-aware")
        return _iso(value)

    def _lock(self) -> ProcessLock:
        deadline = time.monotonic() + self.lock_wait_seconds
        while True:
            lock = ProcessLock(self.lock_path)
            try:
                return lock.acquire(
                    owner={"pid": os.getpid(), "command": "login-reminder-coordinator"}
                )
            except LeaseUnavailable:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    def _empty(self) -> dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "scope_key": self.scope_key[:32],
            "revision": 0,
            "episode": None,
            "last_observation": {
                "classification": INDETERMINATE,
                "reason_code": "NOT_OBSERVED",
                "evidence_version": "",
            },
            "last_error_code": "",
        }

    def _load_locked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._empty()
        try:
            doc = json.loads(self.state_path.read_text(encoding="utf-8"))
            if (
                not isinstance(doc, dict)
                or doc.get("schema") != self.SCHEMA
                or doc.get("scope_key") != self.scope_key[:32]
            ):
                raise ValueError("schema")
            if not isinstance(doc.get("revision"), int):
                raise ValueError("revision")
            return doc
        except (OSError, ValueError, UnicodeError) as exc:
            raise RuntimeError("REMINDER_STATE_CORRUPT") from exc

    def _save_locked(self, doc: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        doc["revision"] = int(doc.get("revision") or 0) + 1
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
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _receipt_path(self, claim_token: str) -> Path:
        safe = "".join(c for c in claim_token if c.isalnum())[:80]
        return self.receipts_dir / (safe + ".json")

    def _dismiss_path(self, claim_token: str) -> Path:
        return self._receipt_path(claim_token).with_suffix(".dismiss")

    def _read_receipt(self, claim_token: str) -> dict[str, Any]:
        try:
            value = json.loads(self._receipt_path(claim_token).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    def _request_dismiss(self, task: Mapping[str, Any]) -> None:
        token = str(task.get("claim_token") or "")
        if not token:
            return
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._dismiss_path(token).write_text(self._clock_iso(), encoding="utf-8")
        except OSError:
            pass

    def read_view(self) -> dict[str, Any]:
        """Pure read for page display: never opens, claims, retries or mutates."""

        if not self.state_path.exists():
            return {"available": True, "corrupted": False, "revision": 0, "episode": None,
                    "last_observation": self._empty()["last_observation"]}
        try:
            doc = self._load_locked()
        except RuntimeError:
            return {"available": False, "corrupted": True, "error_code": "REMINDER_STATE_CORRUPT",
                    "revision": 0, "episode": None}
        return self._view_from_doc(doc)

    def _view_from_doc(self, doc: Mapping[str, Any]) -> dict[str, Any]:
        episode = doc.get("episode")
        if isinstance(episode, dict):
            # Never expose receipt paths or internal claim tokens through GET.
            episode = {
                key: value for key, value in episode.items()
                if key not in {"claim_token", "child_pid", "child_create_time"}
            }
        return {
            "available": True,
            "corrupted": False,
            "revision": int(doc.get("revision") or 0),
            "episode": episode,
            "last_observation": doc.get("last_observation") or {},
            "last_error_code": str(doc.get("last_error_code") or ""),
        }

    @staticmethod
    def _normalise_evidence(evidence: Any) -> dict[str, str]:
        if hasattr(evidence, "as_dict"):
            evidence = evidence.as_dict()
        if not isinstance(evidence, Mapping):
            return classify_persisted_auth_evidence(None).as_dict()
        classification = str(evidence.get("classification") or INDETERMINATE)
        if classification not in {CONFIRMED_INVALID, VERIFIED_HEALTHY, INDETERMINATE}:
            classification = INDETERMINATE
        return {
            "classification": classification,
            "evidence_version": str(evidence.get("evidence_version") or "")[:80],
            "reason_code": str(evidence.get("reason_code") or "UNKNOWN")[:100],
            "source": str(evidence.get("source") or "persisted_auth_state_v1")[:80],
            "status": str(evidence.get("status") or "")[:80],
        }

    def observe(
        self, evidence: Any, *, active_login: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        ev = self._normalise_evidence(evidence)
        with self._lock():
            doc = self._load_locked()
            now = self._clock_iso()
            doc["last_observation"] = ev
            ep = doc.get("episode")
            classification = ev["classification"]
            if classification == VERIFIED_HEALTHY:
                if isinstance(ep, dict) and ep.get("state") != EP_RESOLVED:
                    ep["state"] = EP_RESOLVED
                    ep["resolved_at"] = now
                    ep["updated_at"] = now
                    ep["resolved_evidence_version"] = ev["evidence_version"]
                    ep["resolution_reason"] = ev["reason_code"]
                    self._request_dismiss(ep)
                    doc["last_error_code"] = ""
                    self._save_locked(doc)
                return self._view_from_doc(doc)
            if classification != CONFIRMED_INVALID:
                # Indeterminate/transient evidence never arms or resolves an
                # episode; keep any existing episode for conservative dedupe.
                return self._view_from_doc(doc)
            active = isinstance(active_login, Mapping) and active_login.get("state") in ACTIVE_STATES
            if not isinstance(ep, dict) or ep.get("state") == EP_RESOLVED:
                ep = {
                    "episode_id": uuid4().hex,
                    "created_at": now,
                    "updated_at": now,
                    "evidence_version": ev["evidence_version"],
                    "auth_status": ev["status"],
                    "classification": classification,
                    "state": EP_LOGIN_STARTED if active else EP_PENDING,
                    "display_outcome": "SUPPRESSED_LOGIN_ACTIVE" if active else "NOT_ATTEMPTED",
                    "display_attempts": 0,
                    "claim_token": "",
                    "claimed_at": None,
                    "child_pid": None,
                    "child_create_time": None,
                    "shown_at": None,
                    "snoozed_at": None,
                    "resolved_at": None,
                    "login_attempt_id": str(active_login.get("attempt_id") or "") if active else "",
                    "login_generation": int(active_login.get("generation") or 0) if active else 0,
                    "login_start_error": "",
                    "pending_login_action": False,
                    "login_action_consumed": False,
                    "last_confirmed_at": now,
                }
                doc["episode"] = ep
                self._save_locked(doc)
                return self._view_from_doc(doc)
            # Same continuous outage: only refresh evidence; never re-arm a
            # second reminder for the same episode.
            ep["evidence_version"] = ev["evidence_version"]
            ep["auth_status"] = ev["status"]
            ep["last_confirmed_at"] = now
            ep["updated_at"] = now
            if active and ep.get("state") not in {EP_SNOOZED, EP_LOGIN_STARTED}:
                ep["state"] = EP_LOGIN_STARTED
                ep["login_attempt_id"] = str(active_login.get("attempt_id") or "")
                ep["login_generation"] = int(active_login.get("generation") or 0)
                ep["display_outcome"] = "SUPPRESSED_LOGIN_ACTIVE"
                self._request_dismiss(ep)
                doc["last_error_code"] = ""
            self._save_locked(doc)
            return self._view_from_doc(doc)

    def claim_due(self, *, session_unlocked: bool = True) -> dict[str, Any] | None:
        if not session_unlocked:
            return None
        with self._lock():
            doc = self._load_locked()
            obs = doc.get("last_observation") or {}
            ep = doc.get("episode")
            if (
                obs.get("classification") != CONFIRMED_INVALID
                or not isinstance(ep, dict)
                or ep.get("state") != EP_PENDING
                or ep.get("display_outcome") == "UNKNOWN"
            ):
                return None
            token = uuid4().hex
            ep["state"] = EP_CLAIMED
            ep["claim_token"] = token
            ep["claimed_at"] = self._clock_iso()
            ep["updated_at"] = ep["claimed_at"]
            ep["display_attempts"] = int(ep.get("display_attempts") or 0) + 1
            ep["display_outcome"] = "CLAIMED_AWAITING_CHILD"
            ep["pending_login_action"] = False
            try:
                self.receipts_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                # Caller will treat spawn/receipt failure as explicitly not
                # shown and keep the bounded retry / unknown policy.
                pass
            self._save_locked(doc)
            return {
                "claim_token": token,
                "episode_id": ep["episode_id"],
                "evidence_version": ep["evidence_version"],
                "receipt_path": str(self._receipt_path(token)),
                "dismiss_path": str(self._dismiss_path(token)),
                "display_attempt": ep["display_attempts"],
            }

    def record_child(
        self,
        claim_token: str,
        *,
        pid: int,
        create_time: float,
    ) -> bool:
        with self._lock():
            doc = self._load_locked()
            ep = doc.get("episode")
            if (
                not isinstance(ep, dict)
                or ep.get("state") != EP_CLAIMED
                or ep.get("claim_token") != claim_token
            ):
                return False
            ep["child_pid"] = int(pid)
            ep["child_create_time"] = float(create_time)
            ep["updated_at"] = self._clock_iso()
            self._save_locked(doc)
            return True

    def _retry_or_unknown_locked(
        self, doc: dict[str, Any], ep: dict[str, Any], reason: str
    ) -> None:
        ep["updated_at"] = self._clock_iso()
        if int(ep.get("display_attempts") or 0) < self.MAX_DISPLAY_ATTEMPTS:
            ep["state"] = EP_PENDING
            ep["claim_token"] = ""
            ep["display_outcome"] = "SHOW_FAILED_RETRY"
            ep["display_reason"] = reason
        else:
            # Stay conservatively non-retryable for this episode.  It is not
            # SHOWN; page text must say display outcome is unknown.
            ep["state"] = EP_CLAIMED
            ep["display_outcome"] = "UNKNOWN"
            ep["display_reason"] = reason
        doc["last_error_code"] = reason
        self._save_locked(doc)

    def record_launch_failure(self, claim_token: str, error_code: str = "LAUNCH_FAILED") -> bool:
        with self._lock():
            doc = self._load_locked()
            ep = doc.get("episode")
            if (
                not isinstance(ep, dict)
                or ep.get("claim_token") != claim_token
                or ep.get("state") != EP_CLAIMED
                or ep.get("child_pid") is not None
            ):
                return False
            self._retry_or_unknown_locked(doc, ep, str(error_code or "LAUNCH_FAILED")[:80])
            return True

    def poll_receipts(
        self,
        *,
        child_alive: Callable[[Mapping[str, Any]], bool],
    ) -> dict[str, Any]:
        """Read child receipts and reconcile missing/ambiguous display outcomes."""

        with self._lock():
            doc = self._load_locked()
            ep = doc.get("episode")
            if not isinstance(ep, dict):
                return {"event": "NONE"}
            state = ep.get("state")
            token = str(ep.get("claim_token") or "")
            if state == EP_CLAIMED and token:
                receipt = self._read_receipt(token)
                stage = str(receipt.get("stage") or "")
                # ACTION atomically replaces SHOWN. A fast click can be the
                # first receipt seen by the polling thread.
                if stage == "SHOWN" or (stage == "ACTION" and receipt.get("action") in {"LOGIN", "SNOOZED", "CLOSED"}):
                    ep["state"] = EP_SHOWN
                    ep["shown_at"] = self._clock_iso()
                    ep["display_outcome"] = "SHOWN"
                    ep["updated_at"] = ep["shown_at"]
                    self._save_locked(doc)
                    state = EP_SHOWN
                elif stage == "FAILED":
                    self._retry_or_unknown_locked(
                        doc, ep, str(receipt.get("error_code") or "WINDOW_CREATE_FAILED")
                    )
                    return {"event": "DISPLAY_FAILED_RETRY" if ep["state"] == EP_PENDING else "DISPLAY_UNKNOWN"}
                else:
                    pid = ep.get("child_pid")
                    if pid is None:
                        # Crash between claim and child registration: no proof
                        # that no window exists; never blindly re-pop.
                        ep["display_outcome"] = "UNKNOWN"
                        ep["display_reason"] = "NO_CHILD_EVIDENCE"
                        ep["updated_at"] = self._clock_iso()
                        self._save_locked(doc)
                        return {"event": "DISPLAY_UNKNOWN"}
                    try:
                        alive = bool(child_alive(ep))
                    except Exception:  # noqa: BLE001
                        alive = True
                    if alive:
                        if ep.get("display_outcome") != "AWAITING_RECEIPT":
                            ep["display_outcome"] = "AWAITING_RECEIPT"
                            ep["updated_at"] = self._clock_iso()
                            self._save_locked(doc)
                        return {"event": "AWAITING_RECEIPT"}
                    # Child exited without a SHOWN receipt (or receipt was lost
                    # after display): outcome is ambiguous, so do not retry.
                    ep["display_outcome"] = "UNKNOWN"
                    ep["display_reason"] = "DISPLAY_RECEIPT_LOST_OR_UNKNOWN"
                    ep["updated_at"] = self._clock_iso()
                    self._save_locked(doc)
                    return {"event": "DISPLAY_UNKNOWN"}
            if state == EP_SHOWN and token:
                receipt = self._read_receipt(token)
                if str(receipt.get("stage") or "") == "ACTION":
                    action = str(receipt.get("action") or "").upper()
                    if action == "LOGIN":
                        if ep.get("login_action_consumed"):
                            return {"event": "SHOWN_PENDING_USER"}
                        if not ep.get("pending_login_action"):
                            ep["pending_login_action"] = True
                            ep["updated_at"] = self._clock_iso()
                            self._save_locked(doc)
                        return {"event": "LOGIN_ACTION", "claim_token": token}
                    if action in {"SNOOZED", "CLOSED"}:
                        ep["state"] = EP_SNOOZED
                        ep["snoozed_at"] = self._clock_iso()
                        ep["updated_at"] = ep["snoozed_at"]
                        ep["pending_login_action"] = False
                        self._save_locked(doc)
                        return {"event": "SNOOZED", "claim_token": token}
                return {"event": "SHOWN_PENDING_USER"}
            return {"event": "NONE"}

    def acknowledge_action(
        self,
        claim_token: str,
        action: str,
        *,
        evidence: Any,
        session_unlocked: bool,
    ) -> dict[str, Any]:
        """Revalidate a user action before allowing the single A login entry."""

        ev = self._normalise_evidence(evidence)
        with self._lock():
            doc = self._load_locked()
            ep = doc.get("episode")
            if (
                not isinstance(ep, dict)
                or ep.get("claim_token") != claim_token
                or ep.get("state") not in {EP_SHOWN, EP_CLAIMED}
            ):
                return {"accepted": False, "stale": True, "reason": "STALE_EPISODE_OR_CLAIM"}
            if action not in {"LOGIN", "SNOOZED", "CLOSED"}:
                return {"accepted": False, "stale": False, "reason": "UNKNOWN_ACTION"}
            if not session_unlocked:
                return {"accepted": False, "stale": False, "reason": "SESSION_LOCKED"}
            if action in {"SNOOZED", "CLOSED"}:
                ep["state"] = EP_SNOOZED
                ep["snoozed_at"] = self._clock_iso()
                ep["updated_at"] = ep["snoozed_at"]
                ep["pending_login_action"] = False
                self._save_locked(doc)
                return {"accepted": True, "action": "SNOOZED"}
            if ev["classification"] != CONFIRMED_INVALID or not ev["evidence_version"]:
                ep["pending_login_action"] = False
                ep["login_action_consumed"] = True
                ep["last_action_error"] = "EVIDENCE_NO_LONGER_CONFIRMS_INVALID"
                ep["updated_at"] = self._clock_iso()
                self._save_locked(doc)
                return {"accepted": False, "stale": False, "reason": "EVIDENCE_NO_LONGER_CONFIRMS_INVALID"}
            if ep.get("evidence_version") != ev["evidence_version"]:
                ep["pending_login_action"] = False
                ep["login_action_consumed"] = True
                ep["last_action_error"] = "EVIDENCE_VERSION_CHANGED"
                ep["updated_at"] = self._clock_iso()
                self._save_locked(doc)
                return {"accepted": False, "stale": True, "reason": "EVIDENCE_VERSION_CHANGED"}
            ep["pending_login_action"] = False
            ep["login_action_consumed"] = True
            ep["last_action_ack_at"] = self._clock_iso()
            ep["updated_at"] = ep["last_action_ack_at"]
            self._save_locked(doc)
            return {"accepted": True, "action": "LOGIN"}

    def mark_login_started(self, claim_token: str, *, attempt_id: str, generation: int) -> bool:
        with self._lock():
            doc = self._load_locked()
            ep = doc.get("episode")
            if not isinstance(ep, dict) or ep.get("claim_token") != claim_token:
                return False
            if ep.get("state") not in {EP_SHOWN, EP_CLAIMED}:
                return False
            ep["state"] = EP_LOGIN_STARTED
            ep["login_attempt_id"] = str(attempt_id)
            ep["login_generation"] = int(generation)
            ep["login_started_at"] = self._clock_iso()
            ep["updated_at"] = ep["login_started_at"]
            ep["login_start_error"] = ""
            ep["pending_login_action"] = False
            self._save_locked(doc)
            return True

    def login_start_failed(self, claim_token: str, error_code: str) -> bool:
        with self._lock():
            doc = self._load_locked()
            ep = doc.get("episode")
            if not isinstance(ep, dict) or ep.get("claim_token") != claim_token:
                return False
            # Same episode must not pop again; the page shows this failure.
            ep["login_start_error"] = str(error_code or "LOGIN_START_FAILED")[:100]
            ep["updated_at"] = self._clock_iso()
            ep["pending_login_action"] = False
            if ep.get("state") == EP_CLAIMED:
                ep["state"] = EP_SHOWN
            self._save_locked(doc)
            return True


def _default_session_unlocked() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        handle = user32.OpenInputDesktop(0, False, 0x0001)
        if not handle:
            return False
        user32.CloseDesktop(ctypes.c_void_p(handle))
        return True
    except Exception:  # noqa: BLE001
        return False


class LoginReminderService:
    """Single interactive-owner loop; all external effects are injectable."""

    def __init__(
        self,
        coordinator: LoginReminderCoordinator,
        *,
        evidence_provider: Callable[[], Mapping[str, Any]],
        start_login: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        active_login_provider: Callable[[], Mapping[str, Any] | None] = lambda: None,
        notifier: Any | None = None,
        session_unlocked: Callable[[], bool] = _default_session_unlocked,
        child_alive: Callable[[Mapping[str, Any]], bool] | None = None,
        interval_seconds: float = 2.0,
    ) -> None:
        self.coordinator = coordinator
        self.evidence_provider = evidence_provider
        self.start_login = start_login
        self.active_login_provider = active_login_provider
        self.notifier = notifier
        self.session_unlocked = session_unlocked
        self.child_alive = child_alive or self._default_child_alive
        self.interval_seconds = max(0.05, float(interval_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._owner_lock: ProcessLock | None = None
        self.last_error_code = ""

    @staticmethod
    def _default_child_alive(ep: Mapping[str, Any]) -> bool:
        try:
            import psutil

            pid = int(ep.get("child_pid") or 0)
            expected = float(ep.get("child_create_time") or 0.0)
            if pid <= 0 or expected <= 0.0:
                return False
            return abs(psutil.Process(pid).create_time() - expected) < 0.01
        except Exception:  # noqa: BLE001
            return False

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        lock = ProcessLock(self.coordinator.service_lock_path)
        try:
            lock.acquire(owner={"pid": os.getpid(), "command": "login-reminder-service"})
        except LeaseUnavailable:
            self.last_error_code = "REMINDER_OWNER_ALREADY_ACTIVE"
            return False
        self._owner_lock = lock
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="cnnc-login-reminder", daemon=True
        )
        self._thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001 - reminder must never kill service
                self.last_error_code = "REMINDER_CYCLE_" + type(exc).__name__

    def run_once(self) -> dict[str, Any]:
        evidence = self.evidence_provider()
        active = self.active_login_provider()
        self.coordinator.observe(evidence, active_login=active)
        receipt = self.coordinator.poll_receipts(child_alive=self.child_alive)
        if receipt.get("event") == "LOGIN_ACTION":
            token = str(receipt.get("claim_token") or "")
            unlocked = bool(self.session_unlocked())
            ack = self.coordinator.acknowledge_action(
                token, "LOGIN", evidence=self.evidence_provider(), session_unlocked=unlocked
            )
            if ack.get("accepted"):
                try:
                    result = self.start_login(evidence)
                    task = result.get("task") or {}
                    if not task.get("attempt_id"):
                        raise RuntimeError("login start returned no task")
                    self.coordinator.mark_login_started(
                        token,
                        attempt_id=str(task["attempt_id"]),
                        generation=int(task["generation"]),
                    )
                except Exception as exc:  # noqa: BLE001
                    self.coordinator.login_start_failed(token, type(exc).__name__)
            return {"event": "LOGIN_ACTION", "ack": ack}
        unlocked = bool(self.session_unlocked())
        claim = self.coordinator.claim_due(session_unlocked=unlocked)
        if claim is not None:
            if self.notifier is None:
                self.coordinator.record_launch_failure(
                    claim["claim_token"], "REMINDER_NOTIFIER_UNAVAILABLE"
                )
                return {"event": "NOTIFIER_UNAVAILABLE"}
            try:
                launched = self.notifier.spawn(claim)
                pid = int(launched["pid"])
                create_time = float(launched["create_time"])
                self.coordinator.record_child(
                    claim["claim_token"], pid=pid, create_time=create_time
                )
            except Exception as exc:  # noqa: BLE001
                self.coordinator.record_launch_failure(
                    claim["claim_token"], type(exc).__name__
                )
                return {"event": "DISPLAY_LAUNCH_FAILED"}
            return {"event": "DISPLAY_CLAIMED", "claim_token": claim["claim_token"]}
        return {"event": receipt.get("event", "NONE")}

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=max(2.0, self.interval_seconds * 2))
        self._thread = None
        if self._owner_lock is not None:
            self._owner_lock.release()
            self._owner_lock = None


def start_login_reminder_service():
    """Create/start the interactive reminder loop for the current Windows session.

    Caller must be the explicit ``dashboard_service_guard.serve`` lifecycle.
    Returns ``None`` when another interactive owner already exists.
    """

    from app.services.cnnc_login_coordinator import LoginCoordinator
    from app.services.cnnc_login_launcher import (
        default_coordinator_root,
        launch_login_worker,
    )
    from app.services.cnnc_login_reminder_notifier import NativeLoginReminderNotifier
    from scripts import cnnc_auth_core as core

    login_coordinator = LoginCoordinator(
        default_coordinator_root(), launcher=launch_login_worker
    )
    reminder = LoginReminderCoordinator(default_reminder_root())

    def evidence_provider():
        try:
            return core.CnncAuthProvider().get_auth_evidence()
        except Exception:  # noqa: BLE001
            return classify_persisted_auth_evidence(None).as_dict()

    def active_login_provider():
        view = login_coordinator.read_view()
        return view.get("task") if view.get("available") else None

    def start_login(_evidence):
        try:
            version = core.CnncAuthProvider().current_credential_version()
        except Exception:  # noqa: BLE001
            version = "unreadable"
        return login_coordinator.start_or_attach(
            origin="login-reminder",
            idempotency_key="reminder-" + uuid4().hex,
            credential_version_at_start=version,
        )

    service = LoginReminderService(
        reminder,
        evidence_provider=evidence_provider,
        start_login=start_login,
        active_login_provider=active_login_provider,
        notifier=NativeLoginReminderNotifier(),
    )
    return service if service.start() else None


__all__ = [
    "EP_CLAIMED",
    "EP_LOGIN_STARTED",
    "EP_PENDING",
    "EP_RESOLVED",
    "EP_SHOWN",
    "EP_SNOOZED",
    "LoginReminderCoordinator",
    "LoginReminderService",
    "default_reminder_root",
    "default_scope_key",
    "start_login_reminder_service",
]
