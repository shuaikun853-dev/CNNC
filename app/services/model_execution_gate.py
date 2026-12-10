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
  concurrency bound even when they do not compose a ``TickConfig``.
* The durable 429 breaker state is a per business-date + model JSON file under
  the runtime run directory.  It survives ticks and processes, honours
  ``Retry-After``, backs off exponentially with a cap, admits exactly one
  controlled probe after the backoff and ramps the concurrency back up.
  Already-submitted requests settle normally: a success recorded by a
  non-probe call never closes the breaker.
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
import hashlib
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Mapping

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
        self._acquire_slot(timeout)
        return ModelCallTicket(
            scope=scope,
            probe=decision.probe,
            started_monotonic=time.monotonic(),
            breaker=breaker,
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

    def end_call(
        self,
        ticket: ModelCallTicket,
        *,
        outcome: str,
        http_status: int | None = None,
        retry_after_seconds: float | None = None,
        duration_ms: float | None = None,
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
            self._release_slot()
        self.write_call_audit(
            scope=ticket.scope,
            outcome=outcome,
            http_status=http_status,
            duration_ms=measured_ms,
            retry_after_seconds=retry_after_seconds,
            probe=ticket.probe,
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
        try:
            path = self._audit_path(scope)
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            # Windows append-mode writes are not atomic across separate handles;
            # serializing the append keeps one complete line per model call.
            with _audit_append_lock(path):
                with path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(line)
                    stream.flush()
        except OSError:
            pass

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
