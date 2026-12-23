"""Cross-process CNNC manual-login coordinator (v1.3 A1).

Only non-secret metadata is stored.  The short coordinator lock is held for
read-modify-write of that metadata, never while a browser is open, a user is
typing, or a network/verification call is in progress.

Lock ordering for the publication path is documented in the Dashboard /
scheduler runbooks.  This module owns only the innermost task-metadata lock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
from types import MappingProxyType
from typing import Any, Callable, Mapping
from uuid import uuid4

from app.services.daily_audit_store import LeaseUnavailable, ProcessLock


STARTING = "STARTING"
WAITING_USER = "WAITING_USER"
VERIFYING = "VERIFYING"
COMMITTING = "COMMITTING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
PARTIAL = "PARTIAL"
OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
ACTIVE_STATES = frozenset({STARTING, WAITING_USER, VERIFYING, COMMITTING})
TERMINAL_STATES = frozenset(
    {SUCCEEDED, FAILED, CANCELLED, PARTIAL, OUTCOME_UNKNOWN}
)


class LoginCoordinatorError(RuntimeError):
    code = "LOGIN_COORDINATOR_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        if code:
            self.code = code
        super().__init__(message)


class CoordinatorCorrupted(LoginCoordinatorError):
    code = "COORDINATOR_STATE_CORRUPT"


class StaleLoginTask(LoginCoordinatorError):
    code = "STALE_LOGIN_TASK"


class RestartForbidden(LoginCoordinatorError):
    code = "RESTART_FORBIDDEN"


class IdempotencyConflict(LoginCoordinatorError):
    code = "IDEMPOTENCY_KEY_CONFLICT"


class CoordinatorUnavailable(LoginCoordinatorError):
    code = "COORDINATOR_UNAVAILABLE"


@dataclass(frozen=True)
class LoginTask:
    """Immutable view of the coordinator task passed to a launcher."""

    attempt_id: str
    generation: int
    lease_id: str
    state_root: str
    scope_key: str
    state: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("stored timestamp lacks timezone")
    return parsed.astimezone(timezone.utc)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def default_session_scope(auth_domain: str = "cnnc-portal") -> str:
    """Return a non-reversible, per-login-session/auth-domain scope.

    Raw Windows user/session names never reach coordinator metadata.
    """

    identity = "|".join(
        (
            "windows" if os.name == "nt" else os.name,
            str(os.environ.get("USERDOMAIN", "")),
            str(os.environ.get("USERNAME", "")),
            str(os.environ.get("SESSIONNAME", "")),
            str(auth_domain),
        )
    )
    return _sha(identity)


class LoginCoordinator:
    """Durable single-active-task coordinator with explicit leases/generations."""

    SCHEMA = 1
    STARTUP_BUDGET_SECONDS = 30.0
    USER_WAIT_SECONDS = 15 * 60.0
    LEASE_SECONDS = 20.0

    def __init__(
        self,
        state_root: str | Path | None = None,
        *,
        clock: Callable[[], datetime] = _utc_now,
        liveness_probe: Callable[[Mapping[str, Any]], bool] | None = None,
        launcher: Callable[[LoginTask], Any] | None = None,
        scope_key: str | None = None,
        lock_wait_seconds: float = 2.0,
    ) -> None:
        if state_root is None:
            state_root = (
                Path(__file__).resolve().parents[2]
                / "runtime"
                / "cnnc_login_coordinator"
            )
        self.state_root = Path(state_root)
        self.scope_key = scope_key or default_session_scope()
        self.state_dir = self.state_root / self.scope_key[:32]
        self.state_path = self.state_dir / "state.json"
        self.lock_path = self.state_dir / ".coordinator.lock"
        self.worker_lock_path = self.state_dir / ".worker.lock"
        self._clock = clock
        self._liveness_probe = liveness_probe or self._default_liveness
        self._launcher = launcher
        self.lock_wait_seconds = max(0.0, float(lock_wait_seconds))

    # ------------------------------------------------------------------ clocks/locks

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _lock(self) -> ProcessLock:
        deadline = time.monotonic() + self.lock_wait_seconds
        while True:
            lock = ProcessLock(self.lock_path)
            try:
                return lock.acquire(owner={"pid": os.getpid(), "command": "login-coordinator"})
            except LeaseUnavailable:
                if time.monotonic() >= deadline:
                    raise CoordinatorUnavailable("coordinator state lock is busy")
                time.sleep(0.02)

    # ------------------------------------------------------------------ state IO

    def _empty(self) -> dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "scope_key": self.scope_key[:32],
            "revision": 0,
            "current": None,
            "history": [],
            "idempotency": {},
        }

    def _validate_doc(self, doc: Any) -> dict[str, Any]:
        if not isinstance(doc, dict) or doc.get("schema") != self.SCHEMA:
            raise CoordinatorCorrupted("coordinator document schema is invalid")
        if not isinstance(doc.get("revision"), int) or isinstance(
            doc.get("revision"), bool
        ):
            raise CoordinatorCorrupted("coordinator revision is invalid")
        if doc.get("scope_key") != self.scope_key[:32]:
            raise CoordinatorCorrupted("coordinator scope does not match")
        for key, expected in (
            ("history", list),
            ("idempotency", dict),
        ):
            if not isinstance(doc.get(key), expected):
                raise CoordinatorCorrupted(f"coordinator {key} is invalid")
        current = doc.get("current")
        if current is not None:
            self._validate_task(current)
        for item in doc.get("history", []):
            self._validate_task(item)
        for item in ([current] if current is not None else []) + list(
            doc.get("history", [])
        ):
            stored_scope = item.get("scope_key")
            if stored_scope is not None and stored_scope != self.scope_key and (
                not isinstance(stored_scope, str) or stored_scope.strip()
            ):
                raise CoordinatorCorrupted("coordinator task scope does not match")
        return doc

    @staticmethod
    def _validate_task(task: Any) -> None:
        if not isinstance(task, dict):
            raise CoordinatorCorrupted("coordinator task is not an object")
        required = (
            "attempt_id",
            "generation",
            "state",
            "lease_id",
            "created_at",
            "updated_at",
            "heartbeat_at",
            "control_seq",
        )
        if any(key not in task for key in required):
            raise CoordinatorCorrupted("coordinator task is incomplete")
        if not isinstance(task["attempt_id"], str) or not task["attempt_id"]:
            raise CoordinatorCorrupted("coordinator attempt_id is invalid")
        if not isinstance(task["generation"], int) or isinstance(
            task["generation"], bool
        ):
            raise CoordinatorCorrupted("coordinator generation is invalid")
        if "scope_key" in task and not isinstance(task["scope_key"], str):
            raise CoordinatorCorrupted("coordinator task scope_key is invalid")
        if task["state"] not in ACTIVE_STATES | TERMINAL_STATES:
            raise CoordinatorCorrupted("coordinator task state is unknown")
        try:
            _parse(str(task["updated_at"]))
            _parse(str(task["heartbeat_at"]))
        except (TypeError, ValueError) as exc:
            raise CoordinatorCorrupted("coordinator timestamp is invalid") from exc

    def _load_locked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._empty()
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            raise CoordinatorCorrupted("coordinator state is unreadable") from exc
        return self._validate_doc(loaded)

    def _save_locked(self, doc: dict[str, Any]) -> None:
        self._validate_doc(doc)
        self.state_dir.mkdir(parents=True, exist_ok=True)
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
            raise CoordinatorUnavailable("coordinator state write failed") from exc
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    # ------------------------------------------------------------------ liveness/view

    def _read_worker_owner(self) -> dict[str, Any]:
        owner_path = self.worker_lock_path.with_name(
            self.worker_lock_path.name + ".owner.json"
        )
        try:
            value = json.loads(owner_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        return value if isinstance(value, dict) else {}

    def _default_liveness(self, task: Mapping[str, Any]) -> bool:
        """Require OS lock + matching owner identity + live process + fresh heartbeat.

        A PID alone, a stale heartbeat alone, or elapsed wall time alone is never
        enough to declare the task dead (or alive).
        """

        try:
            lock_active = bool(ProcessLock.inspect(self.worker_lock_path).get("active"))
        except Exception:  # noqa: BLE001
            return False
        if not lock_active:
            return False
        owner = self._read_worker_owner()
        if (
            owner.get("attempt_id") != task.get("attempt_id")
            or owner.get("generation") != task.get("generation")
            or not hmac.compare_digest(
                str(owner.get("lease_id") or ""), str(task.get("lease_id") or "")
            )
        ):
            return False
        try:
            heartbeat = _parse(str(task.get("heartbeat_at")))
            age = (self._now() - heartbeat).total_seconds()
            if age < -5.0 or age > self.LEASE_SECONDS:
                return False
        except (TypeError, ValueError):
            return False
        pid = task.get("owner_pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            # A worker may be between reservation and attach; during STARTING
            # the launch grace is handled separately.  Otherwise no proof.
            return False
        try:
            import psutil

            process = psutil.Process(pid)
            create_time = float(task.get("owner_create_time") or 0.0)
            return create_time > 0.0 and abs(process.create_time() - create_time) < 0.01
        except Exception:  # noqa: BLE001
            return False

    def _is_live(self, task: Mapping[str, Any]) -> bool:
        try:
            return bool(self._liveness_probe(task))
        except Exception:  # noqa: BLE001 - unknown liveness is treated as live
            return True

    def safe_task(self, task: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if task is None:
            return None
        keys = (
            "attempt_id",
            "generation",
            "state",
            "created_at",
            "updated_at",
            "heartbeat_at",
            "start_deadline_at",
            "wait_deadline_at",
            "control_seq",
            "foreground_requested_seq",
            "foreground_result_seq",
            "foreground_result",
            "cancel_requested_seq",
            "cancel_requested_at",
            "state_published",
            "sync_status",
            "result_category",
            "released_at",
            "revision",
        )
        view = {key: task.get(key) for key in keys if key in task}
        view["live"] = self._is_live(task)
        return view

    def read_view(self) -> dict[str, Any]:
        """Pure read used by Dashboard GET: never repairs, creates or launches."""

        if not self.state_path.exists():
            return {
                "available": True,
                "corrupted": False,
                "revision": 0,
                "task": None,
            }
        try:
            doc = self._validate_doc(
                json.loads(self.state_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, UnicodeError, CoordinatorCorrupted):
            return {
                "available": False,
                "corrupted": True,
                "error_code": "COORDINATOR_STATE_CORRUPT",
                "revision": 0,
                "task": None,
            }
        return {
            "available": True,
            "corrupted": False,
            "revision": int(doc["revision"]),
            "task": self.safe_task(doc.get("current")),
        }

    def _task_by_attempt(
        self, doc: Mapping[str, Any], attempt_id: str
    ) -> dict[str, Any] | None:
        current = doc.get("current")
        if current and current.get("attempt_id") == attempt_id:
            return current
        for item in reversed(doc.get("history") or []):
            if item.get("attempt_id") == attempt_id:
                return item
        return None

    # ------------------------------------------------------------------ task creation

    def _new_attempt(
        self,
        previous: Mapping[str, Any] | None,
        *,
        origin: str,
        idempotency_digest: str | None,
        credential_version_at_start: str | None,
    ) -> dict[str, Any]:
        now = self._clock_iso()
        generation = int(previous["generation"]) + 1 if previous else 1
        start_deadline = self._iso_from_now(self.STARTUP_BUDGET_SECONDS)
        return {
            "attempt_id": uuid4().hex,
            "generation": generation,
            "lease_id": uuid4().hex,
            "state": STARTING,
            "origin": str(origin)[:64],
            "scope_key": self.scope_key,
            "created_at": now,
            "updated_at": now,
            "heartbeat_at": now,
            "start_deadline_at": start_deadline,
            "wait_deadline_at": None,
            "control_seq": 0,
            "foreground_requested_seq": 0,
            "foreground_result_seq": 0,
            "foreground_result": None,
            "cancel_requested_seq": 0,
            "cancel_requested_at": None,
            "state_published": False,
            "sync_status": "PENDING",
            "result_category": "",
            "released_at": None,
            "credential_version_at_start": credential_version_at_start or "",
            "expected_credential_version": "",
            "revision": 0,
            "idempotency_digest": idempotency_digest,
        }

    def _clock_iso(self) -> str:
        return _iso(self._now())

    def _iso_from_now(self, seconds: float) -> str:
        return _iso(self._now() + timedelta(seconds=float(seconds)))

    def _bump(self, doc: dict[str, Any], task: dict[str, Any]) -> None:
        doc["revision"] = int(doc["revision"]) + 1
        task["revision"] = doc["revision"]
        task["updated_at"] = self._clock_iso()

    def _push_history(self, doc: dict[str, Any], previous: Mapping[str, Any]) -> None:
        history = list(doc.get("history") or [])
        history.append(dict(previous))
        doc["history"] = history[-24:]

    def _status_from_doc(
        self, doc: Mapping[str, Any], *, created: bool = False, **extra: Any
    ) -> dict[str, Any]:
        current = doc.get("current")
        result = {
            "available": True,
            "corrupted": False,
            "revision": int(doc.get("revision") or 0),
            "task": self.safe_task(current),
            "created": bool(created),
        }
        result.update(extra)
        return result

    def start_or_attach(
        self,
        *,
        origin: str = "dashboard",
        idempotency_key: str | None = None,
        credential_version_at_start: str | None = None,
    ) -> dict[str, Any]:
        """Click entry: one active task, foreground the same window, create only if safe."""

        key_digest = self._idempotency_digest(idempotency_key)
        doc = None
        task: dict[str, Any] | None = None
        launch: dict[str, Any] | None = None
        with self._lock():
            doc = self._load_locked()
            now = self._now()
            if key_digest is not None:
                prior = doc.get("idempotency", {}).get(key_digest)
                if prior:
                    existing = self._task_by_attempt(doc, str(prior.get("attempt_id") or ""))
                    if existing is not None:
                        return self._status_from_doc(
                            doc, created=False, reused=True, idempotent=True
                        )
            current = doc.get("current")
            if current is not None:
                state = current["state"]
                live = self._is_live(current)
                if state in ACTIVE_STATES:
                    age_start = (now - _parse(str(current["created_at"]))).total_seconds()
                    if state == STARTING and not live and age_start >= self.STARTUP_BUDGET_SECONDS:
                        current["state"] = FAILED
                        current["result_category"] = "STARTUP_TIMEOUT"
                        current["released_at"] = self._clock_iso()
                        self._push_history(doc, dict(current))
                        # This failed attempt may be retried immediately.
                    elif state == WAITING_USER and live:
                        self._request_foreground_locked(doc, current)
                        self._save_locked(doc)
                        return self._status_from_doc(
                            doc, created=False, reused=True, foreground_requested=True
                        )
                    elif state == COMMITTING:
                        return self._status_from_doc(
                            doc, created=False, reused=True, restart_forbidden=True,
                            message="提交中，不能重开或启动第二个登录任务",
                        )
                    elif not live and state in {WAITING_USER, VERIFYING}:
                        # Orphan: never silently replace a task that may have
                        # reached verification/commit.  Require explicit reconcile.
                        return self._status_from_doc(
                            doc, created=False, reused=True, needs_reconcile=True,
                            message="登录工作进程失联，请先核对任务与凭证状态",
                        )
                    else:
                        return self._status_from_doc(doc, created=False, reused=True)
                elif state in {SUCCEEDED, FAILED, CANCELLED}:
                    pass
                else:  # PARTIAL / OUTCOME_UNKNOWN
                    return self._status_from_doc(
                        doc, created=False, reused=True, needs_reconcile=True,
                        message="上次登录结果需核对，不能自动重开",
                    )
            previous = current
            if previous is not None:
                self._push_history(doc, dict(previous))
            task = self._new_attempt(
                previous,
                origin=origin,
                idempotency_digest=key_digest,
                credential_version_at_start=credential_version_at_start,
            )
            doc["current"] = task
            if key_digest is not None:
                doc.setdefault("idempotency", {})[key_digest] = {
                    "attempt_id": task["attempt_id"],
                    "generation": task["generation"],
                    "complete": True,
                }
            self._bump(doc, task)
            self._save_locked(doc)
            launch = dict(task)
        assert doc is not None and task is not None
        try:
            view = self._launch_reserved(doc, task)
        except CoordinatorUnavailable:
            raise
        view.update(created=True, reused=False)
        return view

    def _launch_reserved(self, doc: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        launcher = self._launcher
        if launcher is None:
            raise CoordinatorUnavailable("no login launcher is configured")
        spec = LoginTask(
            attempt_id=str(task["attempt_id"]),
            generation=int(task["generation"]),
            lease_id=str(task["lease_id"]),
            state_root=str(self.state_root),
            scope_key=self.scope_key,
            state=str(task["state"]),
        )
        try:
            launched = launcher(spec)
        except Exception as exc:  # noqa: BLE001
            with self._lock():
                current_doc = self._load_locked()
                current = current_doc.get("current")
                if (
                    current
                    and current.get("attempt_id") == task["attempt_id"]
                    and current.get("generation") == task["generation"]
                    and current.get("state") == STARTING
                ):
                    current["state"] = FAILED
                    current["result_category"] = "LAUNCH_FAILED"
                    current["released_at"] = self._clock_iso()
                    self._bump(current_doc, current)
                    self._save_locked(current_doc)
                    doc.update(current_doc)
            raise LoginCoordinatorError(
                "login worker launch failed", code="LAUNCH_FAILED"
            ) from exc
        if isinstance(launched, Mapping):
            pid = launched.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                with self._lock():
                    current_doc = self._load_locked()
                    current = current_doc.get("current")
                    if (
                        current
                        and current.get("attempt_id") == task["attempt_id"]
                        and current.get("generation") == task["generation"]
                    ):
                        current["owner_pid"] = pid
                        if isinstance(launched.get("create_time"), (int, float)):
                            current["owner_create_time"] = float(launched["create_time"])
                        self._bump(current_doc, current)
                        self._save_locked(current_doc)
                        doc.update(current_doc)
        return self._status_from_doc(doc)

    # ------------------------------------------------------------------ controls

    def _request_foreground_locked(
        self, doc: dict[str, Any], task: dict[str, Any]
    ) -> None:
        task["control_seq"] = int(task.get("control_seq") or 0) + 1
        task["foreground_requested_seq"] = task["control_seq"]
        task["foreground_requested_at"] = self._clock_iso()
        self._bump(doc, task)

    def request_foreground(self, attempt_id: str, generation: int) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = doc.get("current")
            if (
                not task
                or task.get("attempt_id") != attempt_id
                or task.get("generation") != generation
            ):
                return self._status_from_doc(doc, stale=True, foreground_requested=False)
            if task["state"] != WAITING_USER or not self._is_live(task):
                return self._status_from_doc(doc, stale=True, foreground_requested=False)
            self._request_foreground_locked(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc, foreground_requested=True)

    @staticmethod
    def _idempotency_digest(value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text or len(text) > 256:
            raise ValueError("idempotency_key must be 1..256 characters")
        return _sha(text)[:32]

    def restart(
        self,
        *,
        attempt_id: str,
        generation: int,
        idempotency_key: str,
        origin: str = "dashboard-restart",
        credential_version_at_start: str | None = None,
    ) -> dict[str, Any]:
        """Explicitly replace one current generation; never while COMMITTING."""

        digest = self._idempotency_digest(idempotency_key)
        assert digest is not None
        launch_task: dict[str, Any] | None = None
        with self._lock():
            doc = self._load_locked()
            prior = doc.get("idempotency", {}).get(digest)
            if prior:
                if (
                    prior.get("target_attempt_id") != attempt_id
                    or prior.get("target_generation") != generation
                ):
                    raise IdempotencyConflict(
                        "idempotency key was already used for another restart target"
                    )
                if prior.get("attempt_id"):
                    return self._status_from_doc(
                        doc, created=False, reused=True, idempotent=True
                    )
            current = doc.get("current")
            if (
                not current
                or current.get("attempt_id") != attempt_id
                or current.get("generation") != generation
            ):
                raise StaleLoginTask("only the current generation can be restarted")
            state = current["state"]
            if state == COMMITTING:
                raise RestartForbidden(
                    "提交中禁止重开；请等待提交或按结果对账",
                    code="COMMITTING_CANNOT_RESTART",
                )
            if state in {PARTIAL, OUTCOME_UNKNOWN}:
                raise RestartForbidden(
                    "结果待核对，禁止自动重开", code="RECONCILE_REQUIRED"
                )
            live = self._is_live(current)
            if state in ACTIVE_STATES and live:
                if state == STARTING:
                    # STARTING has no user window to foreground; explicit
                    # restart requests cancellation and waits for ack/dead lease.
                    pass
                if not current.get("cancel_requested_at"):
                    current["control_seq"] = int(current.get("control_seq") or 0) + 1
                    current["cancel_requested_seq"] = current["control_seq"]
                    current["cancel_requested_at"] = self._clock_iso()
                self._bump(doc, current)
                doc.setdefault("idempotency", {})[digest] = {
                    "target_attempt_id": attempt_id,
                    "target_generation": generation,
                    "pending": True,
                }
                self._save_locked(doc)
                return self._status_from_doc(
                    doc, created=False, reused=False, restart_pending=True,
                    message="已请求取消当前代际；收到释放确认后可用同一幂等键重开",
                )
            if state in ACTIVE_STATES:
                current["state"] = CANCELLED
                current["result_category"] = "LEASE_LOST_RESTART"
                current["released_at"] = self._clock_iso()
            prior_task = dict(current)
            self._push_history(doc, prior_task)
            new_task = self._new_attempt(
                current,
                origin=origin,
                idempotency_digest=digest,
                credential_version_at_start=credential_version_at_start,
            )
            doc["current"] = new_task
            doc.setdefault("idempotency", {})[digest] = {
                "target_attempt_id": attempt_id,
                "target_generation": generation,
                "attempt_id": new_task["attempt_id"],
                "generation": new_task["generation"],
                "complete": True,
            }
            self._bump(doc, new_task)
            self._save_locked(doc)
            launch_task = dict(new_task)
        assert launch_task is not None
        view = self._launch_reserved(doc, launch_task)
        view.update(created=True, reused=False, restart_pending=False)
        return view

    # ------------------------------------------------------------------ worker API

    def _require_owner(
        self,
        doc: Mapping[str, Any],
        attempt_id: str,
        generation: int,
        lease_id: str,
    ) -> dict[str, Any]:
        task = doc.get("current")
        if (
            not task
            or task.get("attempt_id") != attempt_id
            or task.get("generation") != generation
            or not hmac.compare_digest(str(task.get("lease_id") or ""), str(lease_id))
        ):
            raise StaleLoginTask("worker no longer owns the current generation")
        if task.get("state") in TERMINAL_STATES:
            raise StaleLoginTask("task is already terminal")
        return task

    def attach_worker(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        pid: int,
        process_create_time: float,
    ) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task["state"] != STARTING:
                raise StaleLoginTask("worker can only attach during STARTING")
            task["owner_pid"] = int(pid)
            task["owner_create_time"] = float(process_create_time)
            task["heartbeat_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc)

    def heartbeat(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
    ) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task["state"] == STARTING and not task.get("owner_pid"):
                raise StaleLoginTask("worker must attach before heartbeat")
            task["heartbeat_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc)

    def transition(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        to_state: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Worker state changes before the publish promise point."""

        allowed = {
            STARTING: {WAITING_USER, VERIFYING, FAILED, CANCELLED},
            WAITING_USER: {VERIFYING, FAILED, CANCELLED},
            VERIFYING: {FAILED, CANCELLED},
        }
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task.get("cancel_requested_at") and to_state not in {CANCELLED, FAILED}:
                raise StaleLoginTask("cancellation was requested for this generation")
            if to_state not in allowed.get(task["state"], set()):
                raise LoginCoordinatorError(
                    f"invalid transition {task['state']} -> {to_state}",
                    code="INVALID_TRANSITION",
                )
            if task["state"] == STARTING and to_state == WAITING_USER:
                if (self._now() - _parse(str(task["created_at"]))).total_seconds() > self.STARTUP_BUDGET_SECONDS:
                    raise LoginCoordinatorError(
                        "startup budget exhausted", code="STARTUP_TIMEOUT"
                    )
            if task["state"] == WAITING_USER and to_state == VERIFYING:
                if (self._now() - _parse(str(task["created_at"]))).total_seconds() > (
                    self.STARTUP_BUDGET_SECONDS + self.USER_WAIT_SECONDS
                ):
                    raise LoginCoordinatorError(
                        "user wait budget exhausted", code="USER_WAIT_TIMEOUT"
                    )
            task["state"] = to_state
            if to_state == WAITING_USER:
                task["wait_deadline_at"] = self._iso_from_now(self.USER_WAIT_SECONDS)
                task["result_category"] = ""
            elif to_state in {FAILED, CANCELLED}:
                task["result_category"] = str(reason or to_state)
                task["released_at"] = self._clock_iso()
            else:
                task["result_category"] = str(reason or "")
            task["heartbeat_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc, stale=False)

    def acknowledge_cancel(
        self, *, attempt_id: str, generation: int, lease_id: str
    ) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if not task.get("cancel_requested_at"):
                raise LoginCoordinatorError(
                    "no cancellation was requested", code="CANCEL_NOT_REQUESTED"
                )
            task["state"] = CANCELLED
            task["result_category"] = "CANCELLED_BY_RESTART"
            task["released_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc)

    def record_foreground_result(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        seq: int,
        success: bool,
    ) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if int(task.get("foreground_requested_seq") or 0) != int(seq):
                raise StaleLoginTask("foreground acknowledgement is for an old control sequence")
            task["foreground_result_seq"] = int(seq)
            task["foreground_result"] = "FOREGROUNDED" if success else "FOREGROUND_FAILED"
            task["heartbeat_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc)

    def begin_commit(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        expected_credential_version: str,
    ) -> dict[str, Any]:
        if not str(expected_credential_version or "").strip():
            raise ValueError("expected_credential_version is required")
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task.get("cancel_requested_at"):
                raise StaleLoginTask("cancellation was requested before commit")
            if task["state"] not in {WAITING_USER, VERIFYING}:
                raise LoginCoordinatorError(
                    "commit can only begin after login verification",
                    code="INVALID_TRANSITION",
                )
            started = task.get("credential_version_at_start")
            if started and started != expected_credential_version:
                raise StaleLoginTask(
                    "credential version changed since this login task started"
                )
            task["state"] = COMMITTING
            task["expected_credential_version"] = str(expected_credential_version)
            task["state_published"] = False
            task["sync_status"] = "PENDING"
            task["committed_at"] = self._clock_iso()
            task["heartbeat_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc)

    def commit_still_eligible(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        expected_credential_version: str,
    ) -> bool:
        """Innermost check invoked while the provider state lock is already held."""

        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            return (
                task.get("state") == COMMITTING
                and not task.get("cancel_requested_at")
                and hmac.compare_digest(
                    str(task.get("expected_credential_version") or ""),
                    str(expected_credential_version or ""),
                )
            )

    def mark_state_published(
        self, *, attempt_id: str, generation: int, lease_id: str, published_version: str = ""
    ) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task.get("state") != COMMITTING:
                raise StaleLoginTask("task is not committing")
            task["state_published"] = True
            task["published_version"] = published_version
            task["published_at"] = self._clock_iso()
            task["sync_status"] = "PENDING"
            task["heartbeat_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc)

    def record_sync_result(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        synced: bool,
        reason: str = "",
    ) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task.get("state") != COMMITTING or not task.get("state_published"):
                raise StaleLoginTask("sync result requires a published credential")
            if task.get("sync_status") in {"SYNCED", "PARTIAL"}:
                return self._status_from_doc(doc, stale=False)
            if synced:
                task["state"] = SUCCEEDED
                task["sync_status"] = "SYNCED"
                task["result_category"] = "LOGIN_AND_SYNC_OK"
            else:
                task["state"] = PARTIAL
                task["sync_status"] = "FAILED"
                task["result_category"] = str(reason or "STATE_WRITTEN_CURL_SYNC_FAILED")
            task["released_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc, stale=False)

    def finish_without_publish(
        self,
        *,
        attempt_id: str,
        generation: int,
        lease_id: str,
        state: str,
        reason: str = "",
    ) -> dict[str, Any]:
        if state not in {FAILED, CANCELLED, OUTCOME_UNKNOWN}:
            raise ValueError("pre-publication terminal state must be FAILED/CANCELLED/OUTCOME_UNKNOWN")
        with self._lock():
            doc = self._load_locked()
            task = self._require_owner(doc, attempt_id, generation, lease_id)
            if task.get("state") == COMMITTING and task.get("state_published"):
                raise StaleLoginTask("state is already published; use record_sync_result")
            task["state"] = state
            task["result_category"] = str(reason or state)
            task["released_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc, stale=False)

    def reconcile_before_manual_login(self, read_sync_evidence):
        """Only an explicit POST may reconcile. Never hold task lock during provider I/O.

        Bind the full login-task tuple captured under the coordinator lock, verify
        it outside that lock under the provider lock, then re-check the same
        generation, state, version and worker liveness before recording success.
        """
        with self._lock():
            doc = self._load_locked()
            task = doc.get("current")
            if not task or task["state"] not in {WAITING_USER, VERIFYING, COMMITTING, PARTIAL, OUTCOME_UNKNOWN}:
                return
            if self._is_live(task) or ProcessLock.inspect(self.worker_lock_path).get("active"):
                return
            target = task["attempt_id"], task["generation"]
            version = task.get("published_version")
            attempt_id = task.get("attempt_id")
            generation = task.get("generation")
            scope_key = task.get("scope_key")
            valid_binding = (
                isinstance(attempt_id, str)
                and bool(attempt_id.strip())
                and not isinstance(generation, bool)
                and isinstance(generation, int)
                and generation >= 1
                and isinstance(scope_key, str)
                and bool(scope_key.strip())
                and scope_key == self.scope_key
                and isinstance(version, str)
                and bool(version.strip())
            )
            binding = None
            snapshot = None
            if valid_binding:
                binding = MappingProxyType(
                    {
                        "attempt_id": attempt_id,
                        "generation": generation,
                        "scope_key": scope_key,
                        "published_version": version,
                    }
                )
                snapshot = {
                    "revision": doc.get("revision"),
                    "attempt_id": attempt_id,
                    "generation": generation,
                    "lease_id": task.get("lease_id"),
                    "scope_key": scope_key,
                    "state": task.get("state"),
                    "state_published": task.get("state_published"),
                    "sync_status": task.get("sync_status"),
                    "result_category": task.get("result_category"),
                    "published_version": version,
                }
        verified = False
        if binding is not None:
            try:
                verified = bool(read_sync_evidence(binding))
            except Exception:  # noqa: BLE001 - uncertain evidence remains pending
                verified = False
        if verified:
            with self._lock():
                doc = self._load_locked()
                current = doc.get("current")
                if (
                    snapshot is None
                    or not current
                    or (current.get("attempt_id"), current.get("generation")) != target
                    or doc.get("revision") != snapshot["revision"]
                    or current.get("lease_id") != snapshot["lease_id"]
                    or current.get("scope_key") != snapshot["scope_key"]
                    or current.get("state") != snapshot["state"]
                    or current.get("state_published") != snapshot["state_published"]
                    or current.get("sync_status") != snapshot["sync_status"]
                    or current.get("result_category") != snapshot["result_category"]
                    or current.get("published_version") != snapshot["published_version"]
                    or self._is_live(current)
                    or ProcessLock.inspect(self.worker_lock_path).get("active")
                ):
                    return
                current.update(state=SUCCEEDED, sync_status="SYNCED", result_category="RECONCILED_SUCCEEDED",
                               released_at=self._clock_iso())
                self._bump(doc, current)
                self._save_locked(doc)
                return self._status_from_doc(doc, reconciled=True)
        self.reconcile_orphan(attempt_id=target[0], generation=target[1],
                              state_published=bool(task.get("state_published")))

    def reconcile_orphan(
        self,
        *,
        attempt_id: str,
        generation: int,
        state_published: bool = False,
        sync_ok: bool = False,
        evidence: str = "NO_AUTHORITATIVE_EVIDENCE",
    ) -> dict[str, Any]:
        """Explicit POST/startup reconciliation of a dead nonterminal task.

        Never called by GET.  Without authoritative publication/sync evidence a
        COMMITTING/VERIFYING orphan becomes OUTCOME_UNKNOWN.
        """

        with self._lock():
            doc = self._load_locked()
            task = doc.get("current")
            if (
                not task
                or task.get("attempt_id") != attempt_id
                or task.get("generation") != generation
            ):
                return self._status_from_doc(doc, stale=True)
            if task["state"] in TERMINAL_STATES:
                return self._status_from_doc(doc, stale=False, already_terminal=True)
            if self._is_live(task) or bool(
                ProcessLock.inspect(self.worker_lock_path).get("active")
            ):
                return self._status_from_doc(doc, stale=False, still_live=True)
            old_state = task["state"]
            if old_state == COMMITTING and state_published:
                task["state_published"] = True
                task["state"] = SUCCEEDED if sync_ok else PARTIAL
                task["sync_status"] = "SYNCED" if sync_ok else "FAILED"
                task["result_category"] = (
                    "RECONCILED_SUCCEEDED" if sync_ok else "RECONCILED_PARTIAL"
                )
            elif old_state in {STARTING}:
                task["state"] = FAILED
                task["result_category"] = "WORKER_LOST_BEFORE_USER"
            elif old_state == WAITING_USER:
                task["state"] = FAILED
                task["result_category"] = "WORKER_LOST_WAITING_USER"
            else:
                task["state"] = OUTCOME_UNKNOWN
                task["result_category"] = str(evidence or "NO_AUTHORITATIVE_EVIDENCE")
            task["released_at"] = self._clock_iso()
            self._bump(doc, task)
            self._save_locked(doc)
            return self._status_from_doc(doc, stale=False, reconciled=True)


__all__ = [
    "ACTIVE_STATES",
    "CANCELLED",
    "COMMITTING",
    "CoordinatorCorrupted",
    "CoordinatorUnavailable",
    "FAILED",
    "IdempotencyConflict",
    "LoginCoordinator",
    "LoginCoordinatorError",
    "LoginTask",
    "OUTCOME_UNKNOWN",
    "PARTIAL",
    "RestartForbidden",
    "STARTING",
    "SUCCEEDED",
    "StaleLoginTask",
    "TERMINAL_STATES",
    "VERIFYING",
    "WAITING_USER",
    "default_session_scope",
]
