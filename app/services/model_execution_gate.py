"""Unified model execution gate: one concurrency authority, one breaker, one audit trail.

Design (WP2):

* The code hard ceiling (:data:`HARD_MODEL_MAX_CONCURRENCY`, sourced from
  :data:`app.services.same_product_match_policy.MAX_CONCURRENCY`) is the only
  value a policy/config may never exceed.  Runtime tuning may only lower it;
  an out-of-range tuning value fails loudly at startup (validated by the
  runtime loader, see ``incremental_audit_runtime._runtime_model_max_concurrency``).
* Every model HTTP call goes through the process-wide :class:`ModelExecutionGate`
  (adapter ``_post_model_payload``), so the incremental tick, ``recover-model``,
  the one-shot STEP_1 file entry, work_01 and any in-tree CLI share the same
  in-process concurrency bound even when they do not compose a ``TickConfig``.
* The bound above is only process-local, and production can run more than one
  entry at the same time (the scheduled task drops overlapping ticks via
  ``MultipleInstances=IgnoreNew``, but a manual one-shot file entry,
  ``recover-model`` or a CLI are separate processes with no shared thread
  condition).  Every admission therefore also takes one slot lease under
  ``<coordination root>/_model_gate/<provider-scope>/`` with the same advisory
  :class:`ProcessLock` used elsewhere in this repository.  The OS releases the
  byte lock when the holder exits, however it exits, so a crashed entry cannot
  permanently consume a slot.  The slot count is the Provider scope's
  authoritative ``provider_quota.json`` (default 256): the first process with an
  explicit quota creates it under a cross-process control lock, later processes
  must match it (or adopt it when they do not claim one), and a contradiction
  fails closed instead of widening the pool.  Different Providers get separate
  pools; business dates share one pool.  This is a shared semaphore, never a
  global mutex.
* The durable 429 breaker state is a per business-date + model JSON file under
  the runtime run directory.  It survives ticks and processes, honours
  ``Retry-After``, backs off exponentially with a cap, admits exactly one
  controlled probe after the backoff and ramps the concurrency back up.
  Already-submitted requests settle normally: a success recorded by a
  non-probe call never closes the breaker.
* The audit JSONL append is also serialized across processes: entries that do
  not set an explicit scope fall back to the same
  ``<runtime root>/<business_date>/model_call_audit.jsonl`` (see
  :func:`_infer_scope`), and on Windows an ``O_APPEND`` text write is not
  atomic across separate handles.  A short-lived :class:`ProcessLock` covers
  the single ``write``; contention is waited out (normal lock contention never
  drops a record) and a crashed holder is released by the OS.  If the lock is
  unavailable or wedged past the bounded wait, the record goes to a
  process-unique spill file instead: the shared JSONL is never written without
  the lock, the degradation is printed/recorded, and recovery merges the spill
  later.  The append cost is one lock cycle per line, not a per-record fsync.
* A scope context (:func:`model_scope`) carries the entry source, business
  date, batch identity and the tick's model deadline.  The gate writes one
  audit line per HTTP call and one per finished batch (source, batch id,
  duration, outcome, redacted counts) and refuses to run the same batch in two
  entries at the same time.  Commands outside the repository cannot be edited,
  so the shared HTTP chokepoint plus the audit warning is the enforceable
  boundary; see :func:`_infer_scope` for their attribution.
* Python threads cannot be force-killed.  A call that overruns its deadline is
  abandoned (result never published by the caller) but keeps its concurrency
  slot until its socket timeout expires; the gate accounts for that instead of
  pretending the slot is free.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit, urlunsplit

from app.services.daily_audit_store import LeaseUnavailable, ProcessLock
from app.services.same_product_match_policy import (
    MAX_CONCURRENCY,
    MAX_REQUEST_TIMEOUT_SECONDS,
)

#: The single code hard ceiling for concurrently inflight model HTTP calls.
HARD_MODEL_MAX_CONCURRENCY = MAX_CONCURRENCY

#: Optional Provider concurrency contract.  When a Provider publishes a lower
#: concurrent-request quota (or an operator learns it from a 429 pattern), this
#: knob records it without touching code.  It may only *lower* the code ceiling;
#: an unparsable or non-positive value fails loudly instead of silently
#: overloading a Provider whose real quota we cannot observe from here.
MODEL_PROVIDER_QUOTA_ENV = "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY"

#: Durable 429 breaker knobs.
MODEL_RATE_LIMIT_BACKOFF_BASE_SECONDS = 60.0
MODEL_RATE_LIMIT_BACKOFF_CAP_SECONDS = 300.0
MODEL_RATE_LIMIT_PROBE_LEASE_SECONDS = 60.0
MODEL_AUDIT_FILENAME = "model_call_audit.jsonl"
MODEL_BREAKER_FILENAME_PREFIX = "model_rate_limit_"
MODEL_BATCH_DIRNAME = "model_batches"
#: Cross-process admission slot directory, relative to the shared runtime root.
#: The slot files are advisory OS byte locks; the file count is never the
#: concurrency authority (the gate's ramp/limits still clamp every process).
MODEL_GATE_SLOT_DIRNAME = "_model_gate"
MODEL_GATE_SLOT_FILE_PREFIX = "slot_"
#: One authoritative Provider quota document per Provider scope.  The first
#: process that starts with an explicit quota creates it under the cross-process
#: control lock; every later process must match it (or adopt it when its own
#: environment does not claim a quota).  The document contains no secrets.
MODEL_PROVIDER_QUOTA_FILENAME = "provider_quota.json"
MODEL_PROVIDER_QUOTA_LOCK_FILENAME = "provider_quota.lock"
#: Two-phase marker written before a quota change probes the slots.  Admissions
#: treat its presence as "wait, then re-read"; the updater removes it on success
#: or failure, so a crash leaves at most a stale marker that the next control
#: lock holder clears.  This is what makes a quota lowering race-free without
#: serialising every admission on the control lock.
MODEL_PROVIDER_QUOTA_UPDATING_FILENAME = "provider_quota.updating.json"
MODEL_PROVIDER_QUOTA_SCHEMA_VERSION = 1
#: Optional non-secret label that lets one deployment distinguish two accounts
#: that happen to share a Provider endpoint and model.  Without it the scope is
#: endpoint + model, which is conservative (two accounts can only share a
#: smaller pool, never exceed one).
MODEL_PROVIDER_ACCOUNT_LABEL_ENV = "CNNC_MODEL_PROVIDER_ACCOUNT_LABEL"
#: Explicit coordination root.  Used when several deployment roots/checkouts on
#: one host must share one Provider pool; otherwise the runtime root is derived
#: from the entry's run directory (``<runtime root>/<business date>``).
MODEL_GATE_ROOT_ENV = "CNNC_MODEL_GATE_ROOT"
#: Bounded wait for the short-lived quota control lock.  It is held only for a
#: slot scan or a quota document read/write, never for an HTTP call.
MODEL_GATE_CONTROL_LOCK_WAIT_SECONDS = 10.0
MODEL_GATE_CONTROL_LOCK_POLL_SECONDS = 0.002
#: Poll interval while every shared slot is held by another process.  A probe
#: sweep of a saturated 256-slot registry costs ~0.5 s on the production
#: filesystem, so the interval starts here and backs off to
#: :data:`MODEL_GATE_SLOT_POLL_MAX_SECONDS` instead of spinning.  Model calls
#: last seconds; sub-second admission latency is not user-visible.
MODEL_GATE_SLOT_POLL_SECONDS = 0.01
MODEL_GATE_SLOT_POLL_MAX_SECONDS = 0.25
#: Upper bound on one cross-process admission wait, matching the existing
#: process-local slot wait cap.  A scope deadline still wins when set.  The two
#: caps are sequential (local wait, then shared wait), so a call without a
#: scope deadline can wait at most roughly twice this value.
MODEL_GATE_SLOT_WAIT_CAP_SECONDS = 30.0
#: Bounded retry for this Windows-only sharing conflict on the shared Provider
#: quota document.  A reader opens the file for microseconds and a writer
#: publishes with one atomic ``os.replace``, so the conflicting window is tiny.
#: When a handle is stuck, the budget bounds the fail-closed delay; exhausting
#: it raises the normal quota state/unavailable error (never a fallback to 256
#: and never an unbounded sleep).  Backoff is exponential and capped.
MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS = 2.0
MODEL_PROVIDER_QUOTA_IO_RETRY_INITIAL_SECONDS = 0.002
MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_SECONDS = 0.05
MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_ATTEMPTS = 128
#: Bounded wait for the cross-process audit append lock.  Each append holds it
#: for one short line write, so this is orders of magnitude above normal
#: contention; it is deliberately short (0.5 s) so a wedged holder cannot stall
#: a model request for the old 10 s, and then the record goes to a
#: process-unique spill file instead of failing a model request or writing the
#: shared JSONL unlocked.
AUDIT_APPEND_LOCK_TIMEOUT_SECONDS = 0.5
AUDIT_APPEND_LOCK_POLL_SECONDS = 0.002
#: When the shared JSONL lock is wedged past the bounded wait, the record is
#: written to a process-unique spill file next to the audit file.  The shared
#: JSONL is never touched without the lock.  A short cooldown avoids every
#: thread of one process paying the full timeout again while the holder is
#: still wedged; recovery/next successful append merges the spill.
AUDIT_SPILL_DIRNAME_SUFFIX = ".spill"
AUDIT_SPILL_LIVE_GRACE_SECONDS = 60.0
AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS = 30.0
MODEL_BATCH_CLAIM_STALE_SECONDS = 900.0
#: A claim file whose payload is missing/unparsable was interrupted between the
#: exclusive create and the single short write.  It must not be stolen while a
#: live writer could still be filling it, but a crashed writer must not block
#: the batch forever: after this short grace the file is treated as abandoned.
MODEL_BATCH_CLAIM_INCOMPLETE_GRACE_SECONDS = 60.0

_BREAKER_STATE_CLOSED = "closed"
_BREAKER_STATE_OPEN = "open"

#: Breaker payload fields that decide whether a model call may start.  Two
#: payloads with the same fingerprint are decision-equivalent; only diagnostic
#: timestamps (``updated_at`` / ``last_success_at``) may differ, and no consumer
#: reads those for control flow.
_BREAKER_DECISION_KEYS = (
    "state",
    "consecutive_429",
    "ramp_limit",
    "open_until",
    "next_probe_at",
    "probe_lease_until",
    "last_rate_limited_at",
    "last_retry_after_seconds",
)
_BREAKER_DECISION_DEFAULTS = {
    "state": _BREAKER_STATE_CLOSED,
    "consecutive_429": 0,
    "ramp_limit": HARD_MODEL_MAX_CONCURRENCY,
}


def _breaker_decision_fingerprint(payload: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(
        payload.get(key, _BREAKER_DECISION_DEFAULTS.get(key))
        for key in _BREAKER_DECISION_KEYS
    )


class ModelGateError(RuntimeError):
    """Base class for gate refusals."""


class ModelGateConfigurationError(ModelGateError):
    """The entry's runtime roots/quota claim contradict the shared authority."""


class ProviderQuotaMismatch(ModelGateError):
    """The process-local Provider quota differs from the authoritative quota."""


class ProviderQuotaUpdateBusy(ModelGateError):
    """A quota change cannot be proven safe while another process holds a slot."""


class ProviderQuotaUnavailable(ModelGateError):
    """The shared quota/slot registry cannot be created or locked."""


class ProviderQuotaStateError(ModelGateError):
    """The shared quota document is missing, unreadable, or malformed."""


class ModelRateLimitedError(ModelGateError):
    """The durable breaker is open; no new model HTTP call may start."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class ModelSlotTimeout(TimeoutError):
    """No concurrency slot became free inside the granted timeout."""


class ModelBudgetExhausted(TimeoutError):
    """The calling scope's model deadline/budget is exhausted."""


class DuplicateModelBatch(ModelGateError):
    """The same model batch is already executing in another entry/process."""


def utc_now() -> datetime:
    """Timezone-aware wall clock seam (tests monkeypatch this)."""
    return datetime.now(UTC)


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_runtime_root() -> Path:
    configured = os.environ.get("CNNC_MODEL_RUNTIME_ROOT", "").strip()
    if configured:
        return Path(configured)
    return project_root() / "runtime" / "incremental_price_audit"


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _parse_iso(text: object) -> datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        return None
    return moment.astimezone(UTC)


def _safe_slug(name: str) -> str:
    return hashlib.sha256(str(name or "").encode("utf-8")).hexdigest()[:12]


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(document) if isinstance(document, Mapping) else {}


#: Process-wide append locks keyed by resolved audit file path.  The audit trail
#: is appended from every model worker thread and on Windows an ``O_APPEND``
#: text write is not atomic across separate handles: two threads can both seek
#: to the same end-of-file and the later write silently overwrites the earlier
#: line (proved by ``tests/test_issue55_model_persistence.py``: 16/30 runs lost
#: 1-2 of 32 concurrent lines).  Serializing the append inside one process keeps
#: every per-call line; the audit remains observability-only and never raises.
_AUDIT_APPEND_LOCKS: dict[str, threading.Lock] = {}
_AUDIT_APPEND_LOCKS_GUARD = threading.Lock()


def _audit_append_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _AUDIT_APPEND_LOCKS_GUARD:
        lock = _AUDIT_APPEND_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDIT_APPEND_LOCKS[key] = lock
        return lock


def _audit_append_lock_path(path: Path) -> Path:
    """Cross-process lock file guarding one JSONL append.

    Kept next to the audit file so the lock and the data share the same
    filesystem (and therefore the same atomic-append properties).  The name is
    deliberately derived from the data file: the lock is part of the audit
    contract, not a new durable state store.
    """
    return path.with_name(f"{path.name}.lock")


class _AuditLockUnavailable(RuntimeError):
    """The cross-process audit append lock could not be taken safely."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: One spill writer per audit file per process.  The spill file is unique to the
#: process, and its owner lock is held until the spill is drained, so recovery
#: can prove a writer is dead before merging its file.
_AUDIT_SPILL_WRITERS: dict[str, "_AuditSpillWriter"] = {}
_AUDIT_STATE_GUARD = threading.Lock()
_AUDIT_DEGRADED_UNTIL: dict[str, float] = {}
_PROCESS_TOKEN = secrets.token_hex(6)


@dataclass
class _AuditSpillWriter:
    path: Path
    owner: ProcessLock | None
    warned_reason: str | None = None
    #: Serialises exceptional-path appends from several threads of one process.
    #: The normal path holds the audit lock, but a spill can also be reached
    #: from the directory/encode/write error paths before/after that lock.
    lock: threading.Lock = field(default_factory=threading.Lock)


def _acquire_audit_process_lock(
    path: Path, *, timeout_seconds: float | None = None
) -> ProcessLock:
    """Take the cross-process audit append lock, waiting out normal contention.

    Raises :class:`_AuditLockUnavailable` when the lock location is unusable or
    a holder is wedged past the bounded wait.  The caller must then spill the
    record instead of writing the shared JSONL without the lock: an unlocked
    cross-process append is exactly the loss mode this closeout removes.
    """
    lock = ProcessLock(path)
    budget = (
        AUDIT_APPEND_LOCK_TIMEOUT_SECONDS
        if timeout_seconds is None
        else max(0.001, float(timeout_seconds))
    )
    deadline = time.monotonic() + budget
    verified_writable = False
    while True:
        try:
            lock.acquire()
            return lock
        except LeaseUnavailable:
            if not verified_writable:
                verified_writable = True
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("a", encoding="utf-8"):
                        pass
                except OSError as exc:
                    raise _AuditLockUnavailable("lock_unavailable") from exc
            if time.monotonic() >= deadline:
                print(
                    "model_gate_audit_lock_timeout path=%s" % path,
                    file=sys.stderr,
                    flush=True,
                )
                raise _AuditLockUnavailable("lock_timeout")
            time.sleep(AUDIT_APPEND_LOCK_POLL_SECONDS)
        except OSError as exc:
            raise _AuditLockUnavailable("lock_unavailable") from exc


def _release_process_lock(lock: ProcessLock | None) -> None:
    if lock is None:
        return
    try:
        lock.release()
    except OSError:  # pragma: no cover - release never breaks the caller
        pass


def _audit_spill_dir(audit_path: Path) -> Path:
    """Directory holding process-unique backup records for one audit file."""
    return audit_path.with_name(audit_path.name + AUDIT_SPILL_DIRNAME_SUFFIX)


def _audit_degraded_reason(audit_path: Path) -> str | None:
    if AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS <= 0:
        return None
    key = str(audit_path)
    now = time.monotonic()
    with _AUDIT_STATE_GUARD:
        until = _AUDIT_DEGRADED_UNTIL.get(key)
        if until is None:
            return None
        if now < until:
            return "degraded_cooldown"
        _AUDIT_DEGRADED_UNTIL.pop(key, None)
    return None


def _mark_audit_degraded(audit_path: Path) -> None:
    if AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS <= 0:
        return
    with _AUDIT_STATE_GUARD:
        _AUDIT_DEGRADED_UNTIL[str(audit_path)] = (
            time.monotonic() + AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS
        )


def _clear_audit_degraded(audit_path: Path) -> None:
    with _AUDIT_STATE_GUARD:
        _AUDIT_DEGRADED_UNTIL.pop(str(audit_path), None)


def _get_spill_writer(audit_path: Path) -> _AuditSpillWriter:
    key = str(audit_path)
    with _AUDIT_STATE_GUARD:
        writer = _AUDIT_SPILL_WRITERS.get(key)
        if writer is not None:
            return writer
        spill_dir = _audit_spill_dir(audit_path)
        spill_dir.mkdir(parents=True, exist_ok=True)
        path = spill_dir / (
            f"spill_{os.getpid()}_{_PROCESS_TOKEN}_{time.time_ns()}.jsonl"
        )
        owner_path = path.with_name(path.name + ".owner.lock")
        owner = ProcessLock(owner_path)
        try:
            owner.acquire()
        except (LeaseUnavailable, OSError):
            # The file name is still process-unique, so a fallback writer
            # cannot collide with another process.  Recovery treats a fresh
            # file without an owner lock as live for a bounded grace period.
            owner = None
        writer = _AuditSpillWriter(path=path, owner=owner)
        _AUDIT_SPILL_WRITERS[key] = writer
        return writer


def _spill_audit_record(
    audit_path: Path, record: Mapping[str, Any], reason: str
) -> bool:
    """Write one complete JSON line to this process's spill file.

    The audit path must never fail a model request, so every failure here is
    reported on stderr and swallowed.  No fsync is added: the shared path uses
    ``flush`` only and the spill follows the same durability contract.
    """
    try:
        writer = _get_spill_writer(audit_path)
        payload = dict(record)
        payload["audit_spill"] = True
        payload["audit_spill_reason"] = reason
        payload["audit_spill_file"] = writer.path.name
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        with writer.lock:
            with writer.path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(line)
                stream.flush()
        if writer.warned_reason != reason:
            writer.warned_reason = reason
            print(
                "model_gate_audit_spill path=%s reason=%s spill=%s"
                % (audit_path, reason, writer.path),
                file=sys.stderr,
                flush=True,
            )
        return True
    except Exception as exc:  # noqa: BLE001 - audit never breaks the caller
        print(
            "model_gate_audit_record_lost path=%s reason=%s error=%s kind=%s "
            "source=%s pid=%s"
            % (
                audit_path,
                reason,
                type(exc).__name__,
                record.get("kind"),
                record.get("source"),
                record.get("pid"),
            ),
            file=sys.stderr,
            flush=True,
        )
        return False


def _append_shared_audit_line(audit_path: Path, line: str) -> None:
    with audit_path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(line)
        stream.flush()


def _read_spill_lines(path: Path) -> tuple[list[str], int]:
    """Read one spill file; an OSError is surfaced, never treated as empty.

    Treating a transient read failure as "no lines" and then deleting the file
    would silently lose audit records.  Callers must keep the file and report
    the failure instead.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError("cannot read audit spill %s: %s" % (path, exc)) from exc
    valid: list[str] = []
    invalid = 0
    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        try:
            json.loads(raw_line)
        except ValueError:
            invalid += 1
            continue
        valid.append(raw_line + "\n")
    return valid, invalid


def _quarantine_spill(path: Path, suffix: str) -> Path | None:
    """Move a spill aside without deleting its records (best effort)."""
    target = path.with_name(f"{path.name}{suffix}.{time.time_ns()}")
    try:
        os.replace(path, target)
        return target
    except OSError:
        return None


def _drain_own_spill_locked(audit_path: Path) -> tuple[int, int, int]:
    """Merge this process's spill into the shared JSONL while holding its lock.

    Returns ``(files, records, invalid_lines)``.  Callers ignore the counts on
    the normal append path; recovery uses them for its report.
    """
    key = str(audit_path)
    with _AUDIT_STATE_GUARD:
        writer = _AUDIT_SPILL_WRITERS.pop(key, None)
    if writer is None:
        return (0, 0, 0)
    try:
        lines, invalid = _read_spill_lines(writer.path)
    except OSError as exc:
        # Keep the .jsonl file so recovery can retry; never report it empty and
        # delete it.  Release the owner lock but keep its marker: the file is
        # now recoverable immediately instead of waiting out the ownerless
        # grace period.
        _release_process_lock(writer.owner)
        print(
            "model_gate_audit_spill_read_failed path=%s error=%s"
            % (writer.path, exc),
            file=sys.stderr,
            flush=True,
        )
        return (0, 0, 0)
    try:
        if lines:
            with audit_path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.writelines(lines)
                stream.flush()
    except OSError as exc:
        # Preserve the records in a non-.jsonl name so recovery cannot
        # re-append a partially written file.  Never delete them.
        kept = _quarantine_spill(writer.path, ".failed")
        print(
            "model_gate_audit_spill_drain_failed path=%s kept=%s error=%s"
            % (writer.path, kept, exc),
            file=sys.stderr,
            flush=True,
        )
        return (0, 0, 0)
    finally:
        if writer.owner is not None:
            _release_process_lock(writer.owner)
            try:
                writer.owner.path.unlink(missing_ok=True)
            except OSError:
                pass
    if invalid:
        corrupt = _quarantine_spill(writer.path, ".corrupt")
        print(
            "model_gate_audit_spill_corrupt path=%s lines=%d moved=%s"
            % (writer.path, invalid, corrupt),
            file=sys.stderr,
            flush=True,
        )
    else:
        try:
            writer.path.unlink(missing_ok=True)
        except OSError:
            # Already merged: move it out of the recoverable .jsonl namespace
            # so a later recovery cannot append the same records again.
            _quarantine_spill(writer.path, ".recovered")
    return (1, len(lines), invalid)


def recover_spilled_audit(
    audit_path: Path | str,
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, int]:
    """Merge recoverable spill files into the shared JSONL under its lock.

    Safe to run while other model entries are active: a spill whose owner lock
    is still held is skipped (its writer is alive), and a fresh file without an
    owner lock is skipped until the grace period expires.  Recovery never writes
    the shared file without the cross-process lock.
    """
    path = Path(audit_path)
    spill_dir = _audit_spill_dir(path)
    result = {
        "recovered_files": 0,
        "recovered_records": 0,
        "skipped_live_files": 0,
        "read_failed_files": 0,
        "failed_files": 0,
        "invalid_lines": 0,
        "remaining_files": 0,
    }
    if not spill_dir.is_dir():
        return result
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError("cannot create the audit directory for %s: %s" % (path, exc)) from exc
    with _audit_append_lock(path):
        try:
            process_lock = _acquire_audit_process_lock(
                _audit_append_lock_path(path), timeout_seconds=timeout_seconds
            )
        except _AuditLockUnavailable as exc:
            raise TimeoutError(
                "audit recovery could not acquire the shared append lock for %s: %s"
                % (path, exc.reason)
            ) from exc
        try:
            # A recovery called by the same process that spilled can merge its
            # own file directly: the main lock is already held here, and the
            # owner lock is held by this very process (so the scan below would
            # otherwise mistake it for a live writer).
            own_files, own_records, own_invalid = _drain_own_spill_locked(path)
            result["recovered_files"] += own_files
            result["recovered_records"] += own_records
            result["invalid_lines"] += own_invalid
            for spill in sorted(spill_dir.glob("*.jsonl")):
                owner_path = spill.with_name(spill.name + ".owner.lock")
                had_owner = owner_path.exists()
                owner = ProcessLock(owner_path)
                try:
                    owner.acquire()
                except (LeaseUnavailable, OSError):
                    result["skipped_live_files"] += 1
                    continue
                consumed = False
                try:
                    if not had_owner:
                        try:
                            age = time.time() - spill.stat().st_mtime
                        except OSError:
                            age = 0.0
                        if age < AUDIT_SPILL_LIVE_GRACE_SECONDS:
                            result["skipped_live_files"] += 1
                            continue
                    try:
                        lines, invalid = _read_spill_lines(spill)
                    except OSError as exc:
                        # Keep the file for a later retry; never delete records
                        # we could not read.
                        result["read_failed_files"] += 1
                        print(
                            "model_gate_audit_spill_read_failed path=%s error=%s"
                            % (spill, exc),
                            file=sys.stderr,
                            flush=True,
                        )
                        continue
                    if lines:
                        try:
                            with path.open(
                                "a", encoding="utf-8", newline="\n"
                            ) as stream:
                                stream.writelines(lines)
                                stream.flush()
                        except OSError as exc:
                            # Preserve the records but stop retrying them
                            # automatically: a partial append must not be
                            # replayed as duplicate/torn lines.
                            kept = _quarantine_spill(spill, ".failed")
                            result["failed_files"] += 1
                            consumed = True
                            print(
                                "model_gate_audit_spill_recovery_failed path=%s "
                                "kept=%s error=%s" % (spill, kept, exc),
                                file=sys.stderr,
                                flush=True,
                            )
                            continue
                    result["recovered_files"] += 1
                    result["recovered_records"] += len(lines)
                    result["invalid_lines"] += invalid
                    if invalid:
                        corrupt = _quarantine_spill(spill, ".corrupt")
                        consumed = True
                        print(
                            "model_gate_audit_spill_corrupt path=%s lines=%d moved=%s"
                            % (spill, invalid, corrupt),
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        try:
                            spill.unlink(missing_ok=True)
                            consumed = True
                        except OSError:
                            _quarantine_spill(spill, ".recovered")
                            consumed = True
                finally:
                    _release_process_lock(owner)
                    # Only drop the liveness marker once the records were
                    # consumed or quarantined.  On a read/write failure the file
                    # and its marker stay, so the next recovery does not have to
                    # wait out the ownerless-file grace period.
                    if consumed:
                        try:
                            owner_path.unlink(missing_ok=True)
                        except OSError:
                            pass
        finally:
            _release_process_lock(process_lock)
    result["remaining_files"] = len(list(spill_dir.glob("*.jsonl")))
    return result


def _normalised_path(path: Path | str) -> Path:
    """Normalise a path across Windows case, ``..``, junctions and symlinks.

    Coordination is by filesystem identity, so two textual aliases of one
    deployment directory must resolve to one slot registry.  ``realpath`` also
    collapses Windows junctions, which is exactly what an operator-created
    alias needs.  Windows may return an extended-length ``\\\\?\\`` path for a
    partially existing path; strip it so two spellings compare equal.
    """
    try:
        text = os.path.realpath(os.fspath(path))
    except OSError:  # pragma: no cover - realpath is defensive on Windows
        text = os.path.abspath(os.fspath(path))
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return Path(text)


def _path_key(path: Path | str) -> str:
    """Filesystem-identity comparison key (case/alias normalised)."""
    return os.path.normcase(str(_normalised_path(path)))


_BUSINESS_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[_-].*)?$")


def _scope_runtime_root(scope: "ModelScope | None") -> Path | None:
    """Deployment root of a scope whose run dir is ``<root>/<business date>``.

    An arbitrary explicit run dir (offline experiment, tmp test) is treated as
    a root itself, so experiments stay isolated.  A business-date directory is
    stripped to its parent: different business dates must share one pool.
    """
    if scope is None or scope.run_dir is None:
        return None
    run_dir = _normalised_path(scope.run_dir)
    if _BUSINESS_DATE_DIR_RE.match(run_dir.name):
        return run_dir.parent
    return run_dir


def _model_gate_root(
    scope: "ModelScope | None" = None, *, environ: Mapping[str, str] | None = None
) -> Path:
    """The one authoritative coordination root for this entry.

    Precedence:
    1. ``CNNC_MODEL_GATE_ROOT`` — explicit cross-deployment coordination root.
    2. ``CNNC_MODEL_RUNTIME_ROOT`` — the deployment runtime contract.
    3. the scope's deployment root (business date stripped).
    4. the project runtime root.

    If both an explicit runtime root and a *different* scoped deployment root
    are present, the process cannot know which pool is authoritative.  It fails
    closed instead of silently creating a second pool.
    """
    env = os.environ if environ is None else environ
    explicit_gate_root = str(env.get(MODEL_GATE_ROOT_ENV, "") or "").strip()
    if explicit_gate_root:
        return _normalised_path(Path(explicit_gate_root))

    scope_root = _scope_runtime_root(scope)
    runtime_root = str(env.get("CNNC_MODEL_RUNTIME_ROOT", "") or "").strip()
    if runtime_root:
        resolved = _normalised_path(Path(runtime_root))
        if scope_root is not None and _path_key(scope_root) != _path_key(resolved):
            raise ModelGateConfigurationError(
                "model gate runtime root mismatch: CNNC_MODEL_RUNTIME_ROOT=%s but "
                "the scope run directory resolves to %s; set %s to one shared "
                "coordination root instead of running two independent pools"
                % (resolved, _normalised_path(scope_root), MODEL_GATE_ROOT_ENV)
            )
        return resolved
    if scope_root is not None:
        return _normalised_path(scope_root)
    return _normalised_path(project_root() / "runtime" / "incremental_price_audit")


def _normalise_provider_base_url(raw: object) -> str:
    """Stable non-secret Provider endpoint identity (no userinfo/query/fragment)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("unparsed-"):
        # Already an opaque, non-secret scope identifier (see the fallback
        # below); never hash it a second time when reading the document back.
        return text
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        # Never persist a raw unparsable URL: it may carry userinfo/query
        # credentials.  A stable hash keeps the scope distinct without leaking.
        return "unparsed-" + _safe_slug(text)
    if not parts.scheme or not parts.netloc or not host:
        return "unparsed-" + _safe_slug(text)
    scheme = parts.scheme.lower()
    netloc = host.lower()
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), "", ""))


def provider_scope_identity(
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Non-secret identity of the Provider quota scope.

    Two different Providers (different endpoint or model) must never share a
    quota just because they run on the same host.  ``account_label`` is the
    optional operator-supplied non-secret discriminator for two accounts behind
    the same endpoint/model; without it they conservatively share one pool
    (which can under-use but never over-run either account).
    """
    source = os.environ if environ is None else environ
    return {
        "base_url": _normalise_provider_base_url(
            source.get("TITLE_MATCH_MODEL_BASE_URL", "")
        ),
        "model": str(source.get("TITLE_MATCH_MODEL_NAME", "") or "").strip(),
        "account_label": str(
            source.get(MODEL_PROVIDER_ACCOUNT_LABEL_ENV, "") or ""
        ).strip(),
    }


def _provider_scope_slug(identity: Mapping[str, str]) -> str:
    key = json.dumps(dict(identity), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _model_gate_slot_dir(
    scope: "ModelScope | None" = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Directory holding the shared admission slots for this Provider scope.

    The layout is ``<coordination root>/_model_gate/<provider-scope>/``.  It
    deliberately contains no business date: two dates of one deployment must
    contend for the same Provider quota.  The Provider scope suffix keeps two
    different endpoints/models on independent pools.
    """
    root = _model_gate_root(scope, environ=environ)
    identity = provider_scope_identity(environ)
    return root / MODEL_GATE_SLOT_DIRNAME / _provider_scope_slug(identity)


def _model_gate_slot_path(
    index: int,
    scope: "ModelScope | None" = None,
    *,
    environ: Mapping[str, str] | None = None,
    slot_dir: Path | None = None,
) -> Path:
    base = slot_dir if slot_dir is not None else _model_gate_slot_dir(scope, environ=environ)
    return base / f"{MODEL_GATE_SLOT_FILE_PREFIX}{int(index):03d}.lock"


def provider_quota_config_path(
    scope: "ModelScope | None" = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Public path of the authoritative quota document for a Provider scope."""
    return _model_gate_slot_dir(scope, environ=environ) / MODEL_PROVIDER_QUOTA_FILENAME


def _acquire_gate_control_lock(
    lock_path: Path,
    *,
    deadline: float | None,
    budget_deadline: float | None = None,
) -> ProcessLock:
    """Acquire the short-lived quota control lock, bounded by the caller.

    The lock is held only for one slot scan or one quota document read/write.
    It is never held across an HTTP call, so a slow Provider cannot block the
    control plane.  A crashed holder is released by the OS.
    """
    lock = ProcessLock(lock_path)
    while True:
        try:
            lock.acquire()
            return lock
        except LeaseUnavailable:
            now = time.monotonic()
            if budget_deadline is not None and now >= budget_deadline:
                raise ModelBudgetExhausted(
                    "model budget/deadline exhausted while waiting for the "
                    "Provider quota control lock"
                )
            if deadline is not None and now >= deadline:
                raise ProviderQuotaStateError(
                    "timed out waiting for the Provider quota control lock: %s"
                    % lock_path
                )
            time.sleep(MODEL_GATE_CONTROL_LOCK_POLL_SECONDS)
        except OSError as exc:
            raise ProviderQuotaUnavailable(
                "cannot acquire the Provider quota control lock %s: %s"
                % (lock_path, exc)
            ) from exc


def _read_provider_quota_state(
    path: Path, identity: Mapping[str, str]
) -> dict[str, Any] | None:
    """Read + validate one quota document; ``None`` means "not initialised".

    On Windows an atomic ``os.replace`` by the quota updater can collide with a
    reader's open handle (``PermissionError`` / ``Errno 13``).  That conflict is
    transient: retry with exponential backoff inside a fixed time budget, then
    fail closed with ``ProviderQuotaStateError``.  A missing document still
    means "not initialised"; malformed JSON, an invalid quota or a foreign
    Provider scope are never retried and never treated as absent.
    """
    deadline = time.monotonic() + max(
        0.0, float(MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS)
    )
    attempts = 0
    while True:
        attempts += 1
        try:
            text = path.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return None
        except UnicodeDecodeError as exc:
            _bump_quota_io_stat("read_failures")
            raise ProviderQuotaStateError(
                "shared Provider quota document is not valid UTF-8 JSON: %s" % path
            ) from exc
        except OSError as exc:
            if not _is_transient_quota_io_error(exc):
                _bump_quota_io_stat("read_failures")
                raise ProviderQuotaStateError(
                    "cannot read the shared Provider quota document %s: %s" % (path, exc)
                ) from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0 or attempts >= MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_ATTEMPTS:
                _bump_quota_io_stat("read_failures")
                raise ProviderQuotaStateError(
                    "cannot read the shared Provider quota document %s after %d "
                    "attempts within the bounded retry budget: %s"
                    % (path, attempts, exc)
                ) from exc
            _bump_quota_io_stat("read_retries")
            time.sleep(min(remaining, _quota_io_retry_delay(attempts)))
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ProviderQuotaStateError(
            "shared Provider quota document is not valid JSON: %s" % path
        ) from exc
    if not isinstance(document, Mapping):
        raise ProviderQuotaStateError(
            "shared Provider quota document must be a JSON object: %s" % path
        )
    if document.get("schema_version") != MODEL_PROVIDER_QUOTA_SCHEMA_VERSION:
        raise ProviderQuotaStateError(
            "unsupported Provider quota schema in %s: %r"
            % (path, document.get("schema_version"))
        )
    quota = document.get("quota")
    if isinstance(quota, bool) or not isinstance(quota, int) or not (1 <= quota <= HARD_MODEL_MAX_CONCURRENCY):
        raise ProviderQuotaStateError(
            "Provider quota in %s must be an integer in 1..%d"
            % (path, HARD_MODEL_MAX_CONCURRENCY)
        )
    generation = document.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ProviderQuotaStateError(
            "Provider quota generation in %s must be a positive integer" % path
        )
    stored_scope = document.get("provider_scope")
    if not isinstance(stored_scope, Mapping):
        raise ProviderQuotaStateError(
            "Provider quota document in %s has no provider_scope" % path
        )
    normalised_scope = {
        "base_url": _normalise_provider_base_url(stored_scope.get("base_url", "")),
        "model": str(stored_scope.get("model", "") or "").strip(),
        "account_label": str(stored_scope.get("account_label", "") or "").strip(),
    }
    if normalised_scope != dict(identity):
        raise ProviderQuotaStateError(
            "Provider quota document in %s belongs to a different Provider scope"
            % path
        )
    return dict(document)


_QUOTA_IO_STATS_LOCK = threading.Lock()
_QUOTA_IO_STATS: dict[str, int] = {
    "read_retries": 0,
    "read_failures": 0,
    "write_retries": 0,
    "write_failures": 0,
    "cleanup_failures": 0,
}


def provider_quota_io_stats() -> dict[str, int]:
    """Cumulative in-process quota document I/O retry/failure counters."""
    with _QUOTA_IO_STATS_LOCK:
        return dict(_QUOTA_IO_STATS)


def _bump_quota_io_stat(key: str) -> None:
    with _QUOTA_IO_STATS_LOCK:
        _QUOTA_IO_STATS[key] = _QUOTA_IO_STATS.get(key, 0) + 1


def _is_transient_quota_io_error(exc: OSError) -> bool:
    """True only for sharing conflicts a short retry can resolve.

    Windows surfaces a competing open handle as ``WinError 5/32/33`` (Python
    maps the same condition to ``PermissionError`` / ``EACCES`` / ``EBUSY``).
    Everything else is a permanent/environmental failure and is classified
    immediately without retry.
    """
    if isinstance(exc, FileNotFoundError):
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror in (5, 32, 33):
        return True
    return isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
    )


def _quota_io_retry_delay(attempt: int) -> float:
    """Deterministic exponential backoff, 2 ms .. 50 ms, for retry ``attempt``."""
    exponential = MODEL_PROVIDER_QUOTA_IO_RETRY_INITIAL_SECONDS * (
        2 ** max(0, int(attempt) - 1)
    )
    return max(0.0, min(MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_SECONDS, exponential))


def _unlink_quota_artifact(path: Path) -> None:
    """Best-effort cleanup that can never mask the original write outcome.

    A leftover ``.tmp`` sibling is inert (only the quota document and the
    two-phase marker are authority, and every writer uses a unique temp name).
    Windows can deny even this cleanup while a scanner or racing handle still
    owns the temp file; count it and keep the original exception intact.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _bump_quota_io_stat("cleanup_failures")


def _write_provider_quota_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    description: str,
) -> None:
    """Write + fsync one temp sibling, then publish it with a bounded replace.

    ``os.replace`` on Windows fails with ``WinError 5`` while a reader's handle
    is still open.  Retry only that transient sharing conflict, with capped
    exponential backoff and a hard time/attempt budget.  The source temp file is
    written and fsynced once; retries only re-attempt the atomic publish, so a
    reader can only ever observe the previous or the complete new document.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            _bump_quota_io_stat("write_failures")
            raise ProviderQuotaUnavailable(
                "%s %s: %s" % (description, path, exc)
            ) from exc
        deadline = time.monotonic() + max(
            0.0, float(MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS)
        )
        attempts = 1
        while True:
            try:
                os.replace(temporary, path)
                return
            except OSError as exc:
                if not _is_transient_quota_io_error(exc):
                    _bump_quota_io_stat("write_failures")
                    raise ProviderQuotaUnavailable(
                        "%s %s: %s" % (description, path, exc)
                    ) from exc
                attempts += 1
                remaining = deadline - time.monotonic()
                if (
                    remaining <= 0
                    or attempts > MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_ATTEMPTS
                ):
                    _bump_quota_io_stat("write_failures")
                    raise ProviderQuotaUnavailable(
                        "%s %s after %d attempts within the bounded retry "
                        "budget: %s" % (description, path, attempts, exc)
                    ) from exc
                _bump_quota_io_stat("write_retries")
                time.sleep(min(remaining, _quota_io_retry_delay(attempts - 1)))
    finally:
        _unlink_quota_artifact(temporary)


def _write_provider_quota_state(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically replace the quota document (readers never see a partial file)."""
    _write_provider_quota_json(
        path,
        payload,
        description="cannot write the shared Provider quota document",
    )


def _assert_no_active_slots(slot_dir: Path) -> None:
    """Refuse a quota change while an existing in-flight slot lease is held.

    Only existing slot files are probed: slots are created lazily, so fewer
    files than the quota is normal.  This check alone cannot freeze racing
    admissions; the caller pairs it with the two-phase update marker: the first
    probe rejects an already-visible holder, the marker makes any admission that
    read the old document either revalidate-and-release or become visible to the
    second probe before the new document is written.
    """
    for lock_path in sorted(slot_dir.glob(f"{MODEL_GATE_SLOT_FILE_PREFIX}*.lock")):
        lock = ProcessLock(lock_path)
        try:
            lock.acquire()
        except LeaseUnavailable as exc:
            raise ProviderQuotaUpdateBusy(
                "cannot change the Provider quota while a model call is in "
                "flight (slot %s is held); stop the model entries first" % lock_path
            ) from exc
        except OSError as exc:
            raise ProviderQuotaUnavailable(
                "cannot probe the Provider slot %s: %s" % (lock_path, exc)
            ) from exc
        else:
            lock.release()


def _validate_local_quota(
    local_quota: int | None, state: Mapping[str, Any] | None, config_path: Path
) -> None:
    if (
        state is not None
        and local_quota is not None
        and int(local_quota) != int(state["quota"])
    ):
        raise ProviderQuotaMismatch(
            "Provider quota mismatch: this process is configured for %d but "
            "the authoritative shared quota is %d (%s). Set the same "
            "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY in every model entry "
            "or use the documented quota update procedure."
            % (int(local_quota), int(state["quota"]), config_path)
        )


def _ensure_shared_quota(
    slot_dir: Path,
    identity: Mapping[str, str],
    local_quota: int | None,
) -> dict[str, Any] | None:
    """Return the authoritative quota, initialising it once if needed.

    * Existing document: a different explicit local quota is a configuration
      error (fail closed; never widen the pool).
    * No document and no explicit local quota: the code ceiling is the agreed
      value (``None``), no file is needed.
    * No document and an explicit local quota: the first process initialises
      it under the control lock.  Lowering below the implicit 256 ceiling
      requires quiescence, because existing in-flight calls may already be
      using slots above the new value.
    """
    config_path = slot_dir / MODEL_PROVIDER_QUOTA_FILENAME
    state = _read_provider_quota_state(config_path, identity)
    if state is not None:
        _validate_local_quota(local_quota, state, config_path)
        return state
    if local_quota is None:
        return None
    now = _iso(utc_now())
    payload = {
        "schema_version": MODEL_PROVIDER_QUOTA_SCHEMA_VERSION,
        "provider_scope": dict(identity),
        "quota": int(local_quota),
        "generation": 1,
        "created_at": now,
        "updated_at": now,
        "updated_by_pid": os.getpid(),
        "source": "process-start",
    }
    if int(local_quota) < HARD_MODEL_MAX_CONCURRENCY:
        _assert_no_active_slots(slot_dir)
        _write_quota_update_marker(
            slot_dir, generation=1, quota=int(local_quota)
        )
        try:
            # Two-phase init, same protocol as an admin update: the marker makes
            # a quota-less process that acquired a slot after the first probe
            # revalidate and release it, and the second probe sees any holder
            # that revalidated before the marker became visible.
            _assert_no_active_slots(slot_dir)
            _write_provider_quota_state(config_path, payload)
        finally:
            _unlink_quota_artifact(_provider_quota_marker_path(slot_dir))
    else:
        _write_provider_quota_state(config_path, payload)
    return payload


def _provider_quota_marker_path(slot_dir: Path) -> Path:
    return slot_dir / MODEL_PROVIDER_QUOTA_UPDATING_FILENAME


def _quota_update_in_progress(slot_dir: Path) -> bool:
    try:
        return _provider_quota_marker_path(slot_dir).exists()
    except OSError:  # pragma: no cover - existence check is defensive
        return True


def _clear_stale_quota_marker(slot_dir: Path) -> None:
    """Clear a marker left by a crashed updater (caller holds the control lock).

    A live updater always holds the control lock, so acquiring it proves any
    remaining marker is stale.  Clearing it lets the pool recover instead of
    deadlocking every admission after one crashed update.
    """
    marker = _provider_quota_marker_path(slot_dir)
    try:
        if marker.exists():
            marker.unlink(missing_ok=True)
            print(
                "model_gate_stale_quota_marker_cleared path=%s" % marker,
                file=sys.stderr,
                flush=True,
            )
    except OSError as exc:
        # A marker that cannot be removed would make every admission loop back
        # here forever (and a call without a timeout would spin indefinitely).
        # Fail closed instead of swallowing the permission error.
        _bump_quota_io_stat("cleanup_failures")
        raise ProviderQuotaUnavailable(
            "cannot clear the stale Provider quota update marker %s: %s"
            % (marker, exc)
        ) from exc


def _write_quota_update_marker(slot_dir: Path, *, generation: int, quota: int) -> None:
    marker = _provider_quota_marker_path(slot_dir)
    payload = {
        "schema_version": MODEL_PROVIDER_QUOTA_SCHEMA_VERSION,
        "generation": int(generation),
        "quota": int(quota),
        "updated_by_pid": os.getpid(),
        "started_at": _iso(utc_now()),
    }
    _write_provider_quota_json(
        marker,
        payload,
        description="cannot write the Provider quota update marker",
    )


def set_provider_quota(
    quota: int,
    *,
    runtime_root: Path | str | None = None,
    scope: "ModelScope | None" = None,
    environ: Mapping[str, str] | None = None,
    base_url: str | None = None,
    model_name: str | None = None,
    account_label: str | None = None,
    wait_seconds: float = MODEL_GATE_CONTROL_LOCK_WAIT_SECONDS,
) -> dict[str, Any]:
    """Explicitly change the authoritative quota for one Provider scope.

    Safe update rule: all model entries for the scope must be stopped (or at
    least idle) first.  The update refuses while any slot lease is held, and it
    is the only supported way to replace an existing document.  Entries whose
    local claim still carries the old value will fail closed on their next
    admission until they are restarted with the new value.
    """
    if isinstance(quota, bool):
        raise ModelGateError("Provider quota must be an integer")
    try:
        value = int(quota)
    except (TypeError, ValueError) as exc:
        raise ModelGateError("Provider quota must be an integer") from exc
    if not (1 <= value <= HARD_MODEL_MAX_CONCURRENCY):
        raise ModelGateError(
            "Provider quota must be in 1..%d (got %r)"
            % (HARD_MODEL_MAX_CONCURRENCY, quota)
        )
    env = os.environ if environ is None else environ
    identity = provider_scope_identity(env)
    if base_url is not None or model_name is not None or account_label is not None:
        identity = {
            "base_url": _normalise_provider_base_url(
                identity["base_url"] if base_url is None else base_url
            ),
            "model": str(
                identity["model"] if model_name is None else model_name
            ).strip(),
            "account_label": str(
                identity["account_label"]
                if account_label is None
                else account_label
            ).strip(),
        }
    if not identity["base_url"] or not identity["model"]:
        # Without the model environment this would write an authoritative
        # document for the empty scope, which no model entry ever reads: the
        # operator would believe a quota was lowered while the real Provider
        # pool stayed at its previous value.  Fail closed and name the fix.
        raise ModelGateConfigurationError(
            "cannot resolve the Provider scope for set_provider_quota: set "
            "TITLE_MATCH_MODEL_BASE_URL and TITLE_MATCH_MODEL_NAME (or pass "
            "base_url/model_name) so the document is written to the pool the "
            "model entries actually use"
        )
    if runtime_root is not None:
        root = _normalised_path(Path(runtime_root))
    else:
        root = _model_gate_root(scope, environ=env)
    slot_dir = root / MODEL_GATE_SLOT_DIRNAME / _provider_scope_slug(identity)
    try:
        slot_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProviderQuotaUnavailable(
            "cannot create the Provider gate directory %s: %s" % (slot_dir, exc)
        ) from exc
    deadline = time.monotonic() + max(0.001, float(wait_seconds))
    control = _acquire_gate_control_lock(
        slot_dir / MODEL_PROVIDER_QUOTA_LOCK_FILENAME, deadline=deadline
    )
    try:
        state = _read_provider_quota_state(
            slot_dir / MODEL_PROVIDER_QUOTA_FILENAME, identity
        )
        _assert_no_active_slots(slot_dir)
        now = _iso(utc_now())
        generation = int(state["generation"]) + 1 if state is not None else 1
        payload = {
            "schema_version": MODEL_PROVIDER_QUOTA_SCHEMA_VERSION,
            "provider_scope": dict(identity),
            "quota": value,
            "generation": generation,
            "created_at": (
                str(state.get("created_at") or now) if state is not None else now
            ),
            "updated_at": now,
            "updated_by_pid": os.getpid(),
            "source": "admin-update",
        }
        # Phase 1: advertise the pending change, then probe again.  An
        # admission that already read the old document either holds a slot (the
        # second probe sees it, so the update fails) or revalidates after the
        # marker is visible (so it releases and retries).  A crash leaves a
        # stale marker that the next control-lock holder clears.
        _write_quota_update_marker(slot_dir, generation=generation, quota=value)
        try:
            _assert_no_active_slots(slot_dir)
            _write_provider_quota_state(
                slot_dir / MODEL_PROVIDER_QUOTA_FILENAME, payload
            )
        finally:
            _unlink_quota_artifact(_provider_quota_marker_path(slot_dir))
        return payload
    finally:
        _release_process_lock(control)


@contextlib.contextmanager
def _best_effort_file_lock(path: Path) -> Iterator[bool]:
    """Serialize breaker read-modify-write across threads/processes.

    Lock contention or an unavailable lock degrades to an unlocked best-effort
    update: the breaker is advisory safety, never a hard business dependency.
    """
    lock = ProcessLock(path)
    acquired = False
    try:
        lock.acquire()
        acquired = True
    except (LeaseUnavailable, OSError):
        acquired = False
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


@dataclass(frozen=True)
class BreakerDecision:
    allowed: bool
    probe: bool
    state: str
    ramp_limit: int
    consecutive_429: int
    open_until: str | None
    retry_after_seconds: float | None
    reason: str | None


@dataclass(frozen=True)
class ModelCallTicket:
    scope: "ModelScope"
    probe: bool
    started_monotonic: float
    breaker: "ModelRateLimitBreaker"
    global_slot: "ProcessLock | None" = None
    #: Time spent in begin_call waiting for the process-local + shared gate
    #: slots (observability only; never used for scheduling decisions).
    slot_wait_ms: float = 0.0


class ModelRateLimitBreaker:
    """Durable per business-date + model circuit breaker.

    The file lives under the day's run directory (``<runtime root>/<date>``)
    next to the SQLite state, so the state is bound to the business date and
    the model identifier and survives ticks and process restarts.
    """

    def __init__(
        self,
        *,
        run_dir: Path | str | None = None,
        runtime_root: Path | str | None = None,
        model_name: str,
        now: datetime | None = None,
    ) -> None:
        resolved = run_dir if run_dir is not None else runtime_root
        if resolved is None:
            resolved = default_runtime_root()
        self.run_dir = Path(resolved)
        self.model_name = str(model_name or "").strip() or "unconfigured-model"
        self.path = self.run_dir / f"{MODEL_BREAKER_FILENAME_PREFIX}{_safe_slug(self.model_name)}.json"
        self._thread_lock = threading.Lock()
        self._now = now

    # -- persistence -----------------------------------------------------
    def _read(self) -> dict[str, Any]:
        payload = _read_json(self.path)
        if payload.get("model") not in (None, self.model_name):
            return {}
        return payload

    def _write(self, payload: Mapping[str, Any]) -> None:
        try:
            _atomic_write_json(self.path, payload)
        except OSError:
            # A read-only/denied run dir must never break model execution; the
            # in-process decision still applies for the current call.
            pass

    def _clock(self) -> datetime:
        return self._now or utc_now()

    def _mutate(self, updater, *, now: datetime | None = None) -> dict[str, Any]:
        with self._thread_lock:
            with _best_effort_file_lock(self.path.with_name(f"{self.path.name}.lock")):
                payload = self._read()
                updated = updater(dict(payload))
                if updated is not None:
                    updated.setdefault("model", self.model_name)
                    updated.setdefault("business_date", self.run_dir.name)
                    updated["updated_at"] = _iso(now or self._clock())
                    self._write(updated)
                    return updated
                return payload

    # -- decision --------------------------------------------------------
    def evaluate(self, *, now: datetime | None = None) -> BreakerDecision:
        moment = now or self._clock()
        payload = self._read()
        state = str(payload.get("state") or _BREAKER_STATE_CLOSED)
        consecutive = int(payload.get("consecutive_429") or 0)
        ramp_limit = _clamp_limit(payload.get("ramp_limit", HARD_MODEL_MAX_CONCURRENCY))
        if state != _BREAKER_STATE_OPEN:
            return BreakerDecision(
                allowed=True,
                probe=False,
                state=_BREAKER_STATE_CLOSED,
                ramp_limit=ramp_limit,
                consecutive_429=consecutive,
                open_until=None,
                retry_after_seconds=None,
                reason=None,
            )
        open_until = _parse_iso(payload.get("open_until"))
        next_probe = _parse_iso(payload.get("next_probe_at")) or open_until
        retry_after = payload.get("last_retry_after_seconds")
        retry_after = float(retry_after) if isinstance(retry_after, (int, float)) else None
        if open_until is not None and moment < open_until:
            return BreakerDecision(
                allowed=False,
                probe=False,
                state=_BREAKER_STATE_OPEN,
                ramp_limit=ramp_limit,
                consecutive_429=consecutive,
                open_until=_iso(open_until),
                retry_after_seconds=retry_after,
                reason="model rate-limited; durable breaker is open",
            )
        if next_probe is not None and moment < next_probe:
            return BreakerDecision(
                allowed=False,
                probe=False,
                state=_BREAKER_STATE_OPEN,
                ramp_limit=ramp_limit,
                consecutive_429=consecutive,
                open_until=_iso(open_until) if open_until else None,
                retry_after_seconds=retry_after,
                reason="model rate-limited; waiting for the next probe window",
            )
        # Backoff elapsed: admit exactly one controlled probe.
        claimed = {"value": False}

        def _claim_probe(current: dict[str, Any]) -> dict[str, Any]:
            if str(current.get("state") or _BREAKER_STATE_CLOSED) != _BREAKER_STATE_OPEN:
                claimed["value"] = False
                return current
            lease_until = _parse_iso(current.get("probe_lease_until"))
            if lease_until is not None and moment < lease_until:
                claimed["value"] = False
                return current
            probe_until = moment + _seconds(MODEL_RATE_LIMIT_PROBE_LEASE_SECONDS)
            current["probe_lease_until"] = _iso(probe_until)
            current["last_probe_at"] = _iso(moment)
            claimed["value"] = True
            return current

        updated = self._mutate(_claim_probe, now=moment)
        if not claimed["value"]:
            return BreakerDecision(
                allowed=False,
                probe=False,
                state=_BREAKER_STATE_OPEN,
                ramp_limit=ramp_limit,
                consecutive_429=consecutive,
                open_until=_iso(open_until) if open_until else None,
                retry_after_seconds=retry_after,
                reason="model rate-limited; a controlled probe is already in flight",
            )
        return BreakerDecision(
            allowed=True,
            probe=True,
            state=_BREAKER_STATE_OPEN,
            ramp_limit=_clamp_limit(updated.get("ramp_limit", ramp_limit)),
            consecutive_429=consecutive,
            open_until=_iso(open_until) if open_until else None,
            retry_after_seconds=retry_after,
            reason="controlled probe admitted after backoff",
        )

    def record_rate_limited(
        self,
        *,
        now: datetime | None = None,
        retry_after_seconds: float | None = None,
    ) -> BreakerDecision:
        moment = now or self._clock()

        def _open(current: dict[str, Any]) -> dict[str, Any]:
            consecutive = int(current.get("consecutive_429") or 0) + 1
            backoff = min(
                MODEL_RATE_LIMIT_BACKOFF_CAP_SECONDS,
                MODEL_RATE_LIMIT_BACKOFF_BASE_SECONDS * (2 ** max(0, consecutive - 1)),
            )
            if retry_after_seconds is not None and retry_after_seconds > 0:
                backoff = max(backoff, min(float(retry_after_seconds), MODEL_RATE_LIMIT_BACKOFF_CAP_SECONDS))
            open_until = moment + _seconds(backoff)
            current.update(
                {
                    "state": _BREAKER_STATE_OPEN,
                    "consecutive_429": consecutive,
                    "open_until": _iso(open_until),
                    "next_probe_at": _iso(open_until),
                    "probe_lease_until": None,
                    "last_retry_after_seconds": (
                        float(retry_after_seconds) if retry_after_seconds is not None else None
                    ),
                    "last_rate_limited_at": _iso(moment),
                    "ramp_limit": max(1, _clamp_limit(current.get("ramp_limit", HARD_MODEL_MAX_CONCURRENCY)) // 2),
                }
            )
            return current

        payload = self._mutate(_open, now=moment)
        return BreakerDecision(
            allowed=False,
            probe=False,
            state=_BREAKER_STATE_OPEN,
            ramp_limit=_clamp_limit(payload.get("ramp_limit", 1)),
            consecutive_429=int(payload.get("consecutive_429") or 0),
            open_until=payload.get("open_until"),
            retry_after_seconds=retry_after_seconds,
            reason="model rate-limited; breaker opened",
        )

    def record_success(
        self,
        *,
        now: datetime | None = None,
        probe: bool = False,
    ) -> BreakerDecision:
        moment = now or self._clock()

        def _close(current: dict[str, Any]) -> dict[str, Any]:
            state = str(current.get("state") or _BREAKER_STATE_CLOSED)
            if state == _BREAKER_STATE_OPEN and not probe:
                # A success from a request submitted before the 429 proves the
                # provider still answers, but it must not close the breaker:
                # only the controlled probe may do that.
                current["last_success_at"] = _iso(moment)
                return current
            ramp = _clamp_limit(current.get("ramp_limit", HARD_MODEL_MAX_CONCURRENCY))
            if state == _BREAKER_STATE_OPEN:
                ramp = min(HARD_MODEL_MAX_CONCURRENCY, max(1, ramp))
            else:
                ramp = min(HARD_MODEL_MAX_CONCURRENCY, max(1, ramp * 2))
            current.update(
                {
                    "state": _BREAKER_STATE_CLOSED,
                    "consecutive_429": 0,
                    "open_until": None,
                    "next_probe_at": None,
                    "probe_lease_until": None,
                    "last_success_at": _iso(moment),
                    "ramp_limit": ramp,
                }
            )
            return current

        current = self._read()
        candidate = _close(dict(current))
        if _breaker_decision_fingerprint(current) == _breaker_decision_fingerprint(
            candidate
        ):
            # A healthy success at the hard ceiling (or any non-probe success
            # while the breaker is open) cannot change any decision field: only
            # the diagnostic timestamps would differ.  Rewriting the durable
            # JSON here used to cost 9-45 ms per model call (ProcessLock + fsync
            # + atomic replace) and was the dominant per-call persistence cost in
            # the steady state.  Skipping the no-op write keeps every arithmetic
            # transition (open, probe claim, close, ramp halving/doubling)
            # durable: those payloads always differ in a decision field.
            return BreakerDecision(
                allowed=True,
                probe=False,
                state=_BREAKER_STATE_CLOSED,
                ramp_limit=_clamp_limit(
                    candidate.get("ramp_limit", HARD_MODEL_MAX_CONCURRENCY)
                ),
                consecutive_429=int(candidate.get("consecutive_429") or 0),
                open_until=None,
                retry_after_seconds=None,
                reason=None,
            )

        payload = self._mutate(_close, now=moment)
        return BreakerDecision(
            allowed=True,
            probe=False,
            state=_BREAKER_STATE_CLOSED,
            ramp_limit=_clamp_limit(payload.get("ramp_limit", HARD_MODEL_MAX_CONCURRENCY)),
            consecutive_429=int(payload.get("consecutive_429") or 0),
            open_until=None,
            retry_after_seconds=None,
            reason=None,
        )

    def snapshot(self) -> dict[str, Any]:
        return self._read()


def _seconds(value: float) -> "timedelta_like":
    return _TimedeltaLike(float(value))


class _TimedeltaLike:
    """Small helper so no datetime.timedelta import clutter is needed."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def __radd__(self, moment: datetime) -> datetime:
        from datetime import timedelta

        return moment + timedelta(seconds=self.seconds)


def _clamp_limit(value: object) -> int:
    try:
        integer = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return HARD_MODEL_MAX_CONCURRENCY
    return max(1, min(integer, HARD_MODEL_MAX_CONCURRENCY))


def provider_concurrency_quota(environ: Mapping[str, str] | None = None) -> int | None:
    """Read the optional Provider concurrency quota; ``None`` means "unknown".

    "Unknown" is not the same as "unlimited": the caller still clamps to the
    code hard ceiling, and the run report records ``LIVE_PROVIDER_NOT_VERIFIED``
    because we never measured what the Provider actually sustains.
    """
    source = os.environ if environ is None else environ
    raw = str(source.get(MODEL_PROVIDER_QUOTA_ENV, "") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ModelGateError(
            "%s must be a positive integer (got %r)" % (MODEL_PROVIDER_QUOTA_ENV, raw)
        ) from exc
    if value <= 0:
        raise ModelGateError(
            "%s must be a positive integer (got %r)" % (MODEL_PROVIDER_QUOTA_ENV, raw)
        )
    return min(value, HARD_MODEL_MAX_CONCURRENCY)


def resolve_concurrency(
    configured: object, *, provider_quota: int | None = None
) -> int:
    """Resolve the effective concurrency: ``min(requested, Provider quota, ceiling)``.

    One place resolves it so the tick, the runtime loader and the process-wide
    gate cannot disagree.  ``provider_quota=None`` means "read the env knob";
    pass an explicit quota in tests to avoid depending on process state.
    """
    ceiling = HARD_MODEL_MAX_CONCURRENCY
    quota = provider_concurrency_quota() if provider_quota is None else provider_quota
    limit = ceiling if quota is None else max(1, min(int(quota), ceiling))
    try:
        requested = int(configured)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        requested = ceiling
    return max(1, min(requested, limit))


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelScope:
    source: str
    business_date: str
    batch_key: str | None = None
    row_count: int = 0
    run_dir: Path | None = None
    deadline_monotonic: float | None = None
    model_name: str = ""

    def resolved_run_dir(self) -> Path:
        if self.run_dir is not None:
            return self.run_dir
        root = default_runtime_root()
        return root / self.business_date


_SCOPE: contextvars.ContextVar[ModelScope | None] = contextvars.ContextVar(
    "cnnc_model_scope", default=None
)


def current_scope() -> ModelScope | None:
    return _SCOPE.get()


def _shanghai_today() -> str:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    except Exception:  # pragma: no cover - defensive
        return datetime.now(UTC).date().isoformat()


def _argv_value(flag: str) -> str | None:
    argv = list(sys.argv)
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(flag + "="):
            return token.split("=", 1)[1]
    return None


def _infer_scope() -> ModelScope:
    """Attribution for entries that do not set an explicit scope.

    In-tree CLIs (the one-shot file entry / work_01 / recover-model) all reach
    the adapter without composing a ``TickConfig``.  They are still bounded by
    the hard ceiling, the durable breaker and the audit trail; the source label
    is inferred from the process entry point, and the run directory falls back
    to the project runtime root.  Truly external commands can only be
    constrained through this shared chokepoint - that residual risk is recorded
    in the run report and surfaced by the audit warning line.
    """
    source = os.environ.get("CNNC_MODEL_ENTRY_SOURCE", "").strip()
    if not source:
        entry = Path(sys.argv[0]).name if sys.argv else "unknown-entry"
        source = entry or "unknown-entry"
    business_date = os.environ.get("CNNC_MODEL_BUSINESS_DATE", "").strip()
    if not business_date:
        business_date = _argv_value("--business-date") or _shanghai_today()
    return ModelScope(source=source, business_date=business_date)


@contextlib.contextmanager
def model_scope(
    *,
    source: str,
    business_date: str,
    batch_key: str | None = None,
    row_count: int = 0,
    runtime_root: Path | str | None = None,
    run_dir: Path | str | None = None,
    deadline_monotonic: float | None = None,
    model_name: str = "",
) -> Iterator[ModelScope]:
    resolved_run_dir: Path | None
    if run_dir is not None:
        resolved_run_dir = Path(run_dir)
    elif runtime_root is not None:
        resolved_run_dir = Path(runtime_root) / business_date
    else:
        resolved_run_dir = None
    scope = ModelScope(
        source=str(source or "unknown-source"),
        business_date=str(business_date),
        batch_key=batch_key,
        row_count=int(row_count or 0),
        run_dir=resolved_run_dir,
        deadline_monotonic=deadline_monotonic,
        model_name=str(model_name or ""),
    )
    gate = get_gate()
    claimed = False
    token = _SCOPE.set(scope)
    try:
        if scope.batch_key:
            gate.claim_batch(scope)
            claimed = True
        yield scope
    finally:
        if claimed:
            gate.release_batch(scope)
        # Best-effort end-of-scope recovery closes the loop for records that
        # spilled during this run (including a crash-left file from an earlier
        # writer).  It uses a short bounded wait so a live/wedged holder can
        # never add another 10 s to the run; failure is reported and ignored.
        try:
            recovery = recover_spilled_audit(
                gate._audit_path(scope), timeout_seconds=AUDIT_APPEND_LOCK_TIMEOUT_SECONDS
            )
            if (
                recovery["recovered_records"]
                or recovery["read_failed_files"]
                or recovery["failed_files"]
                or recovery["skipped_live_files"]
            ):
                print(
                    "model_gate_audit_scope_recovery path=%s recovered_files=%d "
                    "recovered_records=%d skipped_live=%d read_failed=%d failed=%d"
                    % (
                        gate._audit_path(scope),
                        recovery["recovered_files"],
                        recovery["recovered_records"],
                        recovery["skipped_live_files"],
                        recovery["read_failed_files"],
                        recovery["failed_files"],
                    ),
                    file=sys.stderr,
                    flush=True,
                )
        except Exception:  # noqa: BLE001 - audit recovery never breaks the run
            pass
        _SCOPE.reset(token)


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


class ModelExecutionGate:
    """Process-wide bounded admission + durable audit/breaker authority."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._active = 0
        quota = provider_concurrency_quota()
        self._configured_limit = resolve_concurrency(HARD_MODEL_MAX_CONCURRENCY, provider_quota=quota)
        self._ramp_limit = HARD_MODEL_MAX_CONCURRENCY
        self._batch_claims: dict[str, tuple[str, float]] = {}
        self._batch_claims_lock = threading.Lock()
        self._warned_unscoped = False

    # -- configuration ----------------------------------------------------
    def configure(self, *, limit: int | None = None) -> int:
        with self._condition:
            quota = provider_concurrency_quota()
            resolved = resolve_concurrency(
                HARD_MODEL_MAX_CONCURRENCY if limit is None else limit,
                provider_quota=quota,
            )
            self._configured_limit = resolved
            self._condition.notify_all()
            return resolved

    def effective_limit(self) -> int:
        with self._condition:
            return max(1, min(self._configured_limit, self._ramp_limit))

    # -- admission --------------------------------------------------------
    def begin_call(self, *, timeout: float | None = None) -> ModelCallTicket:
        scope = _SCOPE.get()
        if scope is None:
            scope = _infer_scope()
            if not self._warned_unscoped:
                self._warned_unscoped = True
                print(
                    "model_gate_unscoped_call source=%s business_date=%s"
                    % (scope.source, scope.business_date),
                    flush=True,
                )
        if scope.deadline_monotonic is not None and time.monotonic() >= scope.deadline_monotonic:
            raise ModelBudgetExhausted("model budget/deadline exhausted for this scope")
        breaker = self._breaker_for(scope)
        decision = breaker.evaluate()
        if not decision.allowed:
            raise ModelRateLimitedError(
                decision.reason or "model rate-limited; durable breaker is open",
                retry_after_seconds=decision.retry_after_seconds,
            )
        with self._condition:
            self._ramp_limit = _clamp_limit(decision.ramp_limit)
        slot_wait_started = time.monotonic()
        self._acquire_slot(timeout)
        try:
            global_slot = self._acquire_global_slot(scope, timeout)
        except BaseException:
            self._release_slot()
            raise
        acquired_monotonic = time.monotonic()
        return ModelCallTicket(
            scope=scope,
            probe=decision.probe,
            started_monotonic=acquired_monotonic,
            breaker=breaker,
            global_slot=global_slot,
            slot_wait_ms=max(0.0, (acquired_monotonic - slot_wait_started) * 1000.0),
        )

    def _breaker_for(self, scope: ModelScope) -> ModelRateLimitBreaker:
        model_name = scope.model_name or os.environ.get("TITLE_MATCH_MODEL_NAME", "").strip()
        return ModelRateLimitBreaker(
            run_dir=scope.resolved_run_dir(),
            model_name=model_name or "unconfigured-model",
        )

    def _acquire_slot(self, timeout: float | None) -> None:
        deadline = None
        if timeout is not None:
            deadline = time.monotonic() + max(0.001, min(float(timeout), 30.0))
        with self._condition:
            while self._active >= max(1, min(self._configured_limit, self._ramp_limit)):
                if deadline is None:
                    self._condition.wait(timeout=0.25)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ModelSlotTimeout("model concurrency gate timed out waiting for a slot")
                self._condition.wait(timeout=min(remaining, 0.1))
            self._active += 1

    def _release_slot(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    def _acquire_global_slot(
        self, scope: ModelScope, timeout: float | None
    ) -> ProcessLock | None:
        """Lease one slot from the authoritative Provider pool.

        The quota document, not this process's environment, decides the pool
        size.  A process whose explicit quota contradicts the document fails
        closed; a process with no explicit quota adopts the document.  A normal
        admission only reads the document and takes a slot; the control lock is
        used for first-time initialisation and by a concurrent quota update,
        never across the HTTP call.  The pool is a shared semaphore, not a
        global mutex.

        A crashed holder is released by the OS.  A coordination directory that
        cannot be created/locked also fails closed: admitting the call with a
        process-local bound would silently violate the shared ceiling.
        """
        identity = provider_scope_identity()
        local_quota = provider_concurrency_quota()
        slot_dir = _model_gate_slot_dir(scope)
        try:
            slot_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProviderQuotaUnavailable(
                "cannot create the shared Provider slot directory %s: %s"
                % (slot_dir, exc)
            ) from exc
        config_path = slot_dir / MODEL_PROVIDER_QUOTA_FILENAME
        control_path = slot_dir / MODEL_PROVIDER_QUOTA_LOCK_FILENAME
        deadline = None
        if timeout is not None:
            deadline = time.monotonic() + max(
                0.001, min(float(timeout), MODEL_GATE_SLOT_WAIT_CAP_SECONDS)
            )
        budget_deadline = scope.deadline_monotonic
        delay = MODEL_GATE_SLOT_POLL_SECONDS
        while True:
            now = time.monotonic()
            if budget_deadline is not None and now >= budget_deadline:
                raise ModelBudgetExhausted(
                    "model budget/deadline exhausted while waiting for a shared slot"
                )
            if deadline is not None and now >= deadline:
                raise ModelSlotTimeout(
                    "model concurrency gate timed out waiting for a cross-process slot"
                )
            state = _read_provider_quota_state(config_path, identity)
            if _quota_update_in_progress(slot_dir):
                # An update is in flight (or its writer crashed).  The control
                # lock resolves both cases: wait for the update, then clear a
                # marker whose owner no longer exists.
                control_deadline = now + MODEL_GATE_CONTROL_LOCK_WAIT_SECONDS
                if deadline is not None:
                    control_deadline = min(control_deadline, deadline)
                control = _acquire_gate_control_lock(
                    control_path,
                    deadline=control_deadline,
                    budget_deadline=budget_deadline,
                )
                try:
                    _clear_stale_quota_marker(slot_dir)
                finally:
                    _release_process_lock(control)
                continue
            if state is None and local_quota is not None:
                control_deadline = now + MODEL_GATE_CONTROL_LOCK_WAIT_SECONDS
                if deadline is not None:
                    control_deadline = min(control_deadline, deadline)
                control = _acquire_gate_control_lock(
                    control_path,
                    deadline=control_deadline,
                    budget_deadline=budget_deadline,
                )
                try:
                    state = _ensure_shared_quota(slot_dir, identity, local_quota)
                finally:
                    _release_process_lock(control)
                if _quota_update_in_progress(slot_dir):
                    continue
            _validate_local_quota(local_quota, state, config_path)
            quota = (
                int(state["quota"])
                if state is not None
                else int(local_quota or HARD_MODEL_MAX_CONCURRENCY)
            )
            quota = max(1, min(quota, HARD_MODEL_MAX_CONCURRENCY))
            lock = self._try_shared_slot(slot_dir, quota)
            if lock is None:
                # A full sweep of a saturated 256-slot registry costs ~0.5 s on
                # the production filesystem; back off so idle waiters do not
                # spin.
                time.sleep(delay)
                delay = min(MODEL_GATE_SLOT_POLL_MAX_SECONDS, delay * 2.0)
                continue
            # Revalidate after taking the slot.  A quota change never waits for
            # admission: the updater advertises a marker, probes the slots, and
            # only then writes the new document.  Seeing either a changed
            # generation/quota or the marker here means this lease was taken
            # against a stale authority, so drop it and retry.
            try:
                state_after = _read_provider_quota_state(config_path, identity)
                marker = _quota_update_in_progress(slot_dir)
            except BaseException:
                _release_process_lock(lock)
                raise
            changed = marker or (state_after is None) != (state is None)
            if not changed and state is not None and state_after is not None:
                changed = (
                    int(state_after["generation"]) != int(state["generation"])
                    or int(state_after["quota"]) != int(state["quota"])
                )
            if changed:
                _release_process_lock(lock)
                continue
            try:
                _validate_local_quota(local_quota, state_after, config_path)
            except BaseException:
                # Defensive: never leak a slot lease if a post-acquire check
                # raises (e.g. a future validation path).
                _release_process_lock(lock)
                raise
            return lock

    @staticmethod
    def _try_shared_slot(slot_dir: Path, quota: int) -> ProcessLock | None:
        # Rotate the scan start per process/thread so several entries that keep
        # only a few calls in flight do not all probe slot 0 first.
        start = (os.getpid() + threading.get_ident()) % quota
        for offset in range(quota):
            index = (start + offset) % quota
            path = _model_gate_slot_path(index, slot_dir=slot_dir)
            lock = ProcessLock(path)
            try:
                lock.acquire()
            except LeaseUnavailable:
                continue
            except OSError as exc:
                raise ProviderQuotaUnavailable(
                    "cannot lease the shared Provider slot %s: %s" % (path, exc)
                ) from exc
            return lock
        return None

    def _release_global_slot(self, ticket: ModelCallTicket) -> None:
        _release_process_lock(ticket.global_slot)

    def end_call(
        self,
        ticket: ModelCallTicket,
        *,
        outcome: str,
        http_status: int | None = None,
        retry_after_seconds: float | None = None,
        duration_ms: float | None = None,
        error_type: str | None = None,
    ) -> None:
        measured_ms = (
            max(0.0, (time.monotonic() - ticket.started_monotonic) * 1000.0)
            if duration_ms is None
            else max(0.0, float(duration_ms))
        )
        try:
            if outcome == "rate_limited":
                decision = ticket.breaker.record_rate_limited(
                    retry_after_seconds=retry_after_seconds
                )
                with self._condition:
                    self._ramp_limit = _clamp_limit(decision.ramp_limit)
            elif outcome == "ok":
                decision = ticket.breaker.record_success(probe=ticket.probe)
                with self._condition:
                    self._ramp_limit = _clamp_limit(decision.ramp_limit)
                    self._condition.notify_all()
            # Non-429 failures keep the breaker as-is (ambiguous transport).
        except Exception:  # noqa: BLE001 - breaker recording never breaks a call
            pass
        finally:
            self._release_global_slot(ticket)
            self._release_slot()
        self.write_call_audit(
            scope=ticket.scope,
            outcome=outcome,
            http_status=http_status,
            duration_ms=measured_ms,
            retry_after_seconds=retry_after_seconds,
            probe=ticket.probe,
            slot_wait_ms=ticket.slot_wait_ms,
            error_type=error_type,
        )

    # -- audit ------------------------------------------------------------
    def _audit_path(self, scope: ModelScope) -> Path:
        return scope.resolved_run_dir() / MODEL_AUDIT_FILENAME

    def write_call_audit(
        self,
        *,
        scope: ModelScope,
        outcome: str,
        http_status: int | None,
        duration_ms: float,
        retry_after_seconds: float | None,
        probe: bool,
        slot_wait_ms: float | None = None,
        error_type: str | None = None,
    ) -> None:
        record = {
            "kind": "model_call",
            "ts": _iso(utc_now()),
            "source": scope.source,
            "business_date": scope.business_date,
            "batch_key": scope.batch_key,
            "row_count": scope.row_count,
            "model": scope.model_name or os.environ.get("TITLE_MATCH_MODEL_NAME", "").strip(),
            "outcome": outcome,
            "http_status": http_status,
            "retry_after_seconds": retry_after_seconds,
            "duration_ms": round(duration_ms, 3),
            "probe": probe,
            "pid": os.getpid(),
            "slot_wait_ms": (
                round(max(0.0, float(slot_wait_ms)), 3)
                if slot_wait_ms is not None
                else None
            ),
            "error_type": error_type,
        }
        self._append_audit(scope, record)

    def write_batch_audit(self, scope: ModelScope, *, outcome: str, duration_ms: float, counts: Mapping[str, int]) -> None:
        record = {
            "kind": "model_batch",
            "ts": _iso(utc_now()),
            "source": scope.source,
            "business_date": scope.business_date,
            "batch_key": scope.batch_key,
            "row_count": scope.row_count,
            "outcome": outcome,
            "duration_ms": round(max(0.0, duration_ms), 3),
            "counts": {str(key): int(value) for key, value in counts.items()},
            "pid": os.getpid(),
        }
        self._append_audit(scope, record)

    def _append_audit(self, scope: ModelScope, record: Mapping[str, Any]) -> None:
        path = self._audit_path(scope)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            _spill_audit_record(path, record, "audit_dir_unavailable")
            return
        try:
            line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        except Exception:  # noqa: BLE001 - audit encoding never breaks the caller
            _spill_audit_record(path, record, "audit_encode_error")
            return
        try:
            # Windows append-mode writes are not atomic across separate handles,
            # and different entry processes can resolve the same audit path
            # (``_infer_scope`` falls back to the shared runtime root).  The
            # thread lock keeps one line per in-process writer; the short-lived
            # ProcessLock extends that guarantee across processes.  Both are
            # held only for the single short write; there is no per-record fsync.
            #
            # If the cross-process lock cannot be taken safely, the record goes
            # to a process-unique spill file instead.  Writing the shared JSONL
            # without the lock would reintroduce exactly the cross-process loss
            # mode this closeout removes.
            with _audit_append_lock(path):
                reason = _audit_degraded_reason(path)
                if reason is None:
                    try:
                        process_lock = _acquire_audit_process_lock(
                            _audit_append_lock_path(path)
                        )
                    except _AuditLockUnavailable as exc:
                        reason = exc.reason
                        if reason == "lock_timeout":
                            _mark_audit_degraded(path)
                    else:
                        try:
                            try:
                                _drain_own_spill_locked(path)
                                _append_shared_audit_line(path, line)
                            except OSError:
                                reason = "shared_write_error"
                        finally:
                            _release_process_lock(process_lock)
                        if reason is None:
                            _clear_audit_degraded(path)
                            return
                _spill_audit_record(path, record, reason)
        except Exception:  # noqa: BLE001 - audit never breaks the caller
            _spill_audit_record(path, record, "audit_error")

    # -- batch idempotency / mutual exclusion -----------------------------
    def _batch_claim_path(self, scope: ModelScope) -> Path | None:
        if not scope.batch_key:
            return None
        slug = _safe_slug(f"{scope.business_date}|{scope.batch_key}")
        return scope.resolved_run_dir() / MODEL_BATCH_DIRNAME / f"claim_{slug}.json"

    def claim_batch(self, scope: ModelScope) -> None:
        path = self._batch_claim_path(scope)
        if path is None:
            return
        key = f"{scope.business_date}|{scope.batch_key}"
        with self._batch_claims_lock:
            if key in self._batch_claims:
                raise DuplicateModelBatch(
                    f"model batch already running in this process: {scope.batch_key}"
                )
            # (owner source, wall-clock claim time) so release_batch can prove
            # the durable file is still this gate's own fresh claim.
            self._batch_claims[key] = (scope.source, time.time())
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "batch_key": scope.batch_key,
                "source": scope.source,
                "pid": os.getpid(),
                "claimed_at": _iso(utc_now()),
                "claimed_monotonic": time.time(),
            }
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            existing = _read_json(path)
            claimed_monotonic = existing.get("claimed_monotonic")
            if isinstance(claimed_monotonic, (int, float)):
                stale = (
                    time.time() - float(claimed_monotonic)
                    > MODEL_BATCH_CLAIM_STALE_SECONDS
                )
            else:
                # Half-written claim file: the writer was interrupted between
                # the exclusive create and its single short write.  The file is
                # the cross-process lock, so it must never be stolen while a
                # live writer could still be filling it - fall back to the
                # file's modification time and only recover after the short
                # incomplete-write grace.  Before this guard a missing
                # ``claimed_monotonic`` looked infinitely old and a live claim
                # could be stolen, running the same batch twice.
                try:
                    file_age = time.time() - path.stat().st_mtime
                except OSError:  # pragma: no cover - cannot inspect: fail closed
                    file_age = 0.0
                stale = file_age > MODEL_BATCH_CLAIM_INCOMPLETE_GRACE_SECONDS
            if stale:
                try:
                    path.unlink(missing_ok=True)
                    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    payload["claimed_monotonic"] = time.time()
                except OSError as exc:  # pragma: no cover - race fallback
                    self._drop_in_process_claim(key)
                    raise DuplicateModelBatch(
                        f"model batch already running: {scope.batch_key}"
                    ) from exc
            else:
                self._drop_in_process_claim(key)
                raise DuplicateModelBatch(
                    "model batch already running in another entry: "
                    f"batch_key={scope.batch_key} owner_pid={existing.get('pid')} "
                    f"source={existing.get('source')}"
                )
        except OSError:
            # A denied/unwritable run dir must not block model execution.  The
            # in-process ownership record registered above must be dropped with
            # the failed create: otherwise a later ``release_batch`` would take
            # the fresh-owner fast path and unlink a claim file this gate never
            # created (another entry's cross-process lock).  Fail closed.
            self._drop_in_process_claim(key)
            return
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush()
        except OSError:
            pass

    def _drop_in_process_claim(self, key: str) -> None:
        with self._batch_claims_lock:
            self._batch_claims.pop(key, None)

    def release_batch(self, scope: ModelScope) -> None:
        key = f"{scope.business_date}|{scope.batch_key}"
        with self._batch_claims_lock:
            owned = self._batch_claims.pop(key, None)
        path = self._batch_claim_path(scope)
        if path is None:
            return
        # The claim file is the cross-process lock, not a re-verification token:
        # while this gate instance holds a fresh in-process ownership record and
        # the claim is younger than the stale threshold, the only way another
        # entry could have replaced the file is the >stale-threshold takeover
        # branch (excluded here).  Re-reading the JSON right after writing it used
        # to cost ~12 ms on the production filesystem because of the write-back
        # cache; foreign/expired claims still take the verification read below.
        fresh_owned_claim = (
            owned is not None
            and (time.time() - owned[1]) < MODEL_BATCH_CLAIM_STALE_SECONDS
        )
        if fresh_owned_claim:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        try:
            payload = _read_json(path)
            if int(payload.get("pid") or -1) == os.getpid():
                path.unlink(missing_ok=True)
        except OSError:
            pass


_GATE: ModelExecutionGate | None = None
_GATE_LOCK = threading.Lock()


def get_gate() -> ModelExecutionGate:
    global _GATE
    if _GATE is None:
        with _GATE_LOCK:
            if _GATE is None:
                _GATE = ModelExecutionGate()
    return _GATE


def reset_gate_for_tests() -> None:
    """Recreate the singleton (tests only)."""
    global _GATE
    with _GATE_LOCK:
        _GATE = None


# ---------------------------------------------------------------------------
# Retry-After parsing (shared by the adapter)
# ---------------------------------------------------------------------------


def parse_retry_after_seconds(value: object) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        moment = _parse_http_date(raw)
        if moment is None:
            return None
        seconds = (moment - utc_now()).total_seconds()
    if not (seconds == seconds) or seconds <= 0:  # NaN guard
        return None
    return min(seconds, MODEL_RATE_LIMIT_BACKOFF_CAP_SECONDS)


def _parse_http_date(text: str) -> datetime | None:
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None


def retry_after_from_http_error(exc: BaseException) -> float | None:
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:  # noqa: BLE001 - duck-typed header containers
        return None
    return parse_retry_after_seconds(raw)
