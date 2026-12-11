"""Per-call persistence overhead profile for the MODEL hot path (Issue #55 P2).

Why this module exists
----------------------
Round 1 of Issue #55 removed the per-call ``build_opener`` CPU cost and raised
the code concurrency ceiling back to 256, but the MODEL path still carries a
large *fixed* per-call persistence cost (durable 429 breaker file lock + JSON
rewrite, one audit JSONL line, one per-batch claim file, and per-row SQLite
stage-work transactions on the tick's main thread).  Issue #55 P2 requires us to
*measure first* and only then optimise what the profile proves material.

This tool is the repeatable evidence generator.  It measures, separately:

* ``file_primitives`` -- the raw Windows/NTFS costs the hot path is built from
  (``ProcessLock`` cycle, atomic JSON write with fsync, JSONL append).
* ``breaker`` -- the durable 429 breaker ``evaluate`` / ``record_success`` /
  ``record_rate_limited`` read-modify-write paths.
* ``audit`` -- one audit JSONL line per model call and one per finished batch.
* ``batch_claim`` -- the per-batch ``O_EXCL`` claim file create/release cycle.
* ``sqlite`` -- every stage-work store operation the tick uses, against a real
  temporary SQLite database, plus the composed per-row main-thread sequence
  (``claim -> renew -> complete``) that bounds tick throughput.
* ``client_e2e`` -- the real production ``ModelExecutionGate`` +
  ``title_match_model_adapter`` path over real threads and real loopback
  sockets, with per-call component attribution (breaker / audit / claim /
  slot / HTTP / residual).
* ``cprofile`` -- a sequential real-thread call profile of the gate/adapter
  boundary so synchronous blockers outside the persistence helpers show up.
* ``errors`` -- the 256-tier capacity run with every call classified by
  exception type, failure phase, elapsed time and whether the loopback
  provider ever saw the request.

Safety
------
* The only provider is a loopback ``http.server`` double; a non-loopback base
  URL is refused by :func:`tools.capacity_lab.real_concurrency._require_loopback`.
* No real credential is read or written; the synthetic key is process-local.
* Every artefact is written below the caller supplied ``--out`` directory
  (default: ``<repo>/_run/model_persistence_profile``); the tool never falls
  back to a system temp directory.

The 50 calls/s number quoted in Issue #55 is an *experimental reference*, not a
business SLO.  This tool reports what it measures and nothing more.

Usage (Windows, from the worktree root)::

    E:\\Python314\\python.exe -B -m tools.capacity_lab.persistence_profile \\
        --mode all --label before

    ... apply the optimisations, then ...

    E:\\Python314\\python.exe -B -m tools.capacity_lab.persistence_profile \\
        --mode all --label after

``--mode`` accepts ``all``, ``micro``, ``client``, ``cprofile`` or ``errors``.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import cProfile
import functools
import io
import json
import math
import os
import pstats
import re
import shutil
import statistics
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:  # pragma: no cover - import bootstrap
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.capacity_lab.real_concurrency import (  # noqa: E402
    RealConcurrencyError,
    _ProviderServer,
    _require_loopback,
)

BUSINESS_DATE = "2026-12-10"
LIVE_PROVIDER_MARKER = "LIVE_PROVIDER_NOT_VERIFIED"
DEFAULT_OUT_DIR = PROJECT_ROOT / "_run" / "model_persistence_profile"
ALLOWED_TEMP_ROOT = Path("E:/_zcode_tmp")

#: Binary response protocol labels (key = 是否同款, value = 是同款).
_LABEL_KEY = "\u662f\u5426\u540c\u6b3e"
_REASON_KEY = "\u539f\u56e0"
_SAME_VALUE = "\u662f\u540c\u6b3e"
_QUERY_RE = re.compile(r"query-(\d+)")


# ---------------------------------------------------------------------------
# Statistics helpers
# ---------------------------------------------------------------------------


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return float(ordered[index])


def _summarize_ms(samples: Sequence[float]) -> dict[str, Any]:
    """Distribution summary for a list of millisecond samples."""
    if not samples:
        return {"count": 0}
    ordered = sorted(float(value) for value in samples)
    return {
        "count": len(ordered),
        "mean_ms": round(statistics.fmean(ordered), 3),
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(_percentile(ordered, 0.95), 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
    }


def _measure(
    operation: Callable[[], Any],
    *,
    warmup: int,
    samples: int,
    sample_all: bool = True,
) -> list[float]:
    """Run ``operation`` and return per-call millisecond samples.

    ``sample_all`` measures every invocation with ``perf_counter``; when it is
    false only the whole loop is timed and the total is divided by ``samples``
    (used only for operations whose individual sample is sub-microsecond).
    """
    for _ in range(max(0, warmup)):
        operation()
    if not sample_all:
        started = time.perf_counter()
        for _ in range(samples):
            operation()
        return [((time.perf_counter() - started) * 1000.0) / max(1, samples)]
    times: list[float] = []
    for _ in range(samples):
        started = time.perf_counter()
        operation()
        times.append((time.perf_counter() - started) * 1000.0)
    return times


def _measured(operation: Callable[[], Any], *, warmup: int, samples: int) -> dict[str, Any]:
    return _summarize_ms(_measure(operation, warmup=warmup, samples=samples))


# ---------------------------------------------------------------------------
# Loopback provider double (records which logical calls actually arrived)
# ---------------------------------------------------------------------------


class _RecordingProvider:
    """Loopback HTTP double: latency, true in-flight count, received queries.

    Mirrors ``tools.capacity_lab.real_concurrency._FakeProvider`` but also
    records the logical call index parsed from the request body.  Comparing the
    recorded set with the scheduled set is how the error classifier proves
    whether a failing client call ever reached the Provider at all.
    """

    def __init__(self, latency_seconds: float) -> None:
        if latency_seconds < 0:
            raise RealConcurrencyError("latency_seconds must be non-negative")
        self.latency_seconds = float(latency_seconds)
        self._lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.calls = 0
        self.failures = 0
        self.received: set[int] = set()
        self.duplicate_receipts = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.0 + explicit Content-Length: one self-delimiting exchange
            # per request, exactly like the round-1 double.
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:  # noqa: N802 - stdlib naming
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                index: int | None = None
                try:
                    match = _QUERY_RE.search(body.decode("utf-8", "replace"))
                except Exception:  # pragma: no cover - defensive
                    match = None
                if match is not None:
                    index = int(match.group(1))
                with provider._lock:
                    provider.inflight += 1
                    provider.calls += 1
                    provider.max_inflight = max(provider.max_inflight, provider.inflight)
                    if index is not None:
                        if index in provider.received:
                            provider.duplicate_receipts += 1
                        provider.received.add(index)
                try:
                    if provider.latency_seconds > 0:
                        time.sleep(provider.latency_seconds)
                    inner = json.dumps(
                        {_LABEL_KEY: _SAME_VALUE, _REASON_KEY: "ok"},
                        ensure_ascii=False,
                    )
                    payload = json.dumps(
                        {"choices": [{"message": {"content": inner}}]},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except Exception:  # pragma: no cover - defensive
                    with provider._lock:
                        provider.failures += 1
                    raise
                finally:
                    with provider._lock:
                        provider.inflight -= 1

            def log_message(self, *args: Any) -> None:  # silence access log
                return

        self._server = _ProviderServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return "http://%s:%d/v1/chat/completions" % (host, port)

    def __enter__(self) -> "_RecordingProvider":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "calls": self.calls,
                "failures": self.failures,
                "max_inflight": self.max_inflight,
                "received": len(self.received),
                "received_indexes": sorted(self.received),
                "duplicate_receipts": self.duplicate_receipts,
            }


def _install_model_environment(provider: _RecordingProvider) -> dict[str, str]:
    _require_loopback(provider.base_url)
    previous = {
        key: os.environ.get(key, "")
        for key in (
            "TITLE_MATCH_MODEL_API_KEY",
            "TITLE_MATCH_MODEL_BASE_URL",
            "TITLE_MATCH_MODEL_NAME",
            "TITLE_MATCH_MODEL_TIMEOUT",
            "TITLE_MATCH_MODEL_MAX_ATTEMPTS",
            "TITLE_MATCH_MODEL_MAX_ELAPSED_SECONDS",
            "TITLE_MATCH_MODEL_RETRY_SLEEP",
        )
    }
    os.environ["TITLE_MATCH_MODEL_API_KEY"] = "synthetic-issue55-not-a-real-key"
    os.environ["TITLE_MATCH_MODEL_BASE_URL"] = provider.base_url
    os.environ["TITLE_MATCH_MODEL_NAME"] = "loopback-fake-model"
    os.environ["TITLE_MATCH_MODEL_TIMEOUT"] = "120"
    os.environ["TITLE_MATCH_MODEL_MAX_ATTEMPTS"] = "1"
    os.environ["TITLE_MATCH_MODEL_MAX_ELAPSED_SECONDS"] = "120"
    os.environ["TITLE_MATCH_MODEL_RETRY_SLEEP"] = "0"
    return previous


def _restore_model_environment(previous: Mapping[str, str]) -> None:
    for key, value in previous.items():
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def _new_work_dir(root: Path, name: str) -> Path:
    """Create a clean scratch directory below ``root`` (never a C: temp dir)."""
    path = root / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# Per-call component instrumentation (threaded client path)
# ---------------------------------------------------------------------------


@dataclass
class _CallStats:
    index: int
    total_ms: float = 0.0
    components: dict[str, float] = field(default_factory=dict)
    phase: str = "start"
    failed_phase: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    error_chain: list[tuple[str, str]] = field(default_factory=list)
    provider_saw_request: bool | None = None

    def add(self, label: str, milliseconds: float) -> None:
        self.components[label] = self.components.get(label, 0.0) + milliseconds

    def component_sum(self) -> float:
        return sum(self.components.values())


_CURRENT_CALL: contextvars.ContextVar[_CallStats | None] = contextvars.ContextVar(
    "cnnc_persistence_profile_call", default=None
)


def _instrumented(label: str, phase: str | None = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Wrap a callable so its wall time is attributed to the current call.

    When no call context is installed (micro benchmarks, single-threaded
    probing) the wrapper is a pass-through with a single context-var lookup.
    """

    def decorate(function: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            stats = _CURRENT_CALL.get()
            if stats is None:
                return function(*args, **kwargs)
            if phase is not None:
                stats.phase = phase
            started = time.perf_counter()
            try:
                return function(*args, **kwargs)
            except BaseException:
                if stats.failed_phase is None:
                    stats.failed_phase = phase or label
                raise
            finally:
                stats.add(label, (time.perf_counter() - started) * 1000.0)

        return wrapper

    return decorate


class _PhaseMarker:
    """Callable wrapper that only records which phase a call reached."""

    def __init__(self, function: Callable[..., Any], phase: str) -> None:
        self._function = function
        self._phase = phase
        functools.update_wrapper(self, function)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        stats = _CURRENT_CALL.get()
        if stats is not None:
            stats.phase = self._phase
        return self._function(*args, **kwargs)


@contextlib.contextmanager
def _instrumentation(enabled: bool) -> Iterator[None]:
    """Patch the gate/adapter hot calls; always restore the originals."""
    if not enabled:
        yield
        return
    from app.services import model_execution_gate as gate_module
    from app.services import title_match_model_adapter as adapter_module

    patches: list[tuple[Any, str, Any, Any]] = []

    def patch(target: Any, name: str, replacement: Any) -> None:
        original = getattr(target, name)
        patches.append((target, name, original, replacement))

    patch(gate_module.ModelRateLimitBreaker, "evaluate", _instrumented("breaker_evaluate", "gate_begin")(gate_module.ModelRateLimitBreaker.evaluate))
    patch(gate_module.ModelRateLimitBreaker, "record_success", _instrumented("breaker_record_success", "gate_end")(gate_module.ModelRateLimitBreaker.record_success))
    patch(gate_module.ModelRateLimitBreaker, "record_rate_limited", _instrumented("breaker_record_rate_limited", "gate_end")(gate_module.ModelRateLimitBreaker.record_rate_limited))
    patch(gate_module.ModelExecutionGate, "_acquire_slot", _instrumented("slot_wait", "gate_begin")(gate_module.ModelExecutionGate._acquire_slot))
    patch(gate_module.ModelExecutionGate, "_append_audit", _instrumented("audit_append", "audit")(gate_module.ModelExecutionGate._append_audit))
    patch(gate_module.ModelExecutionGate, "claim_batch", _instrumented("batch_claim", "batch_claim")(gate_module.ModelExecutionGate.claim_batch))
    patch(gate_module.ModelExecutionGate, "release_batch", _instrumented("batch_release", "batch_release")(gate_module.ModelExecutionGate.release_batch))
    patch(urllib.request.OpenerDirector, "open", _instrumented("http", "http")(urllib.request.OpenerDirector.open))
    # Phase-only markers make the failure phase precise without double timing.
    patch(adapter_module, "_post_model_payload", _PhaseMarker(adapter_module._post_model_payload, "adapter_call"))
    patch(adapter_module, "parse_binary_result", _PhaseMarker(adapter_module.parse_binary_result, "parse"))
    patch(adapter_module, "_parse_binary_response", _PhaseMarker(adapter_module._parse_binary_response, "parse"))
    patch(adapter_module, "_retry_model_call", _PhaseMarker(adapter_module._retry_model_call, "retry"))
    patch(adapter_module, "build_binary_prompt", _PhaseMarker(adapter_module.build_binary_prompt, "build_prompt"))
    try:
        for target, name, _original, replacement in patches:
            setattr(target, name, replacement)
        yield
    finally:
        for target, name, original, _replacement in patches:
            setattr(target, name, original)


# ---------------------------------------------------------------------------
# Micro profiles: raw file primitives / breaker / audit / batch claim
# ---------------------------------------------------------------------------


def profile_file_primitives(work_dir: Path, *, warmup: int, samples: int) -> dict[str, Any]:
    from app.services.daily_audit_store import ProcessLock
    from app.services.model_execution_gate import _atomic_write_json

    work_dir.mkdir(parents=True, exist_ok=True)
    lock_path = work_dir / "primitive.lock"
    json_path = work_dir / "primitive.json"
    audit_path = work_dir / "primitive.jsonl"
    payload = {"state": "closed", "ramp_limit": 256, "payload": "x" * 64}

    def lock_cycle() -> None:
        lock = ProcessLock(lock_path)
        lock.acquire()
        lock.release()

    return {
        "process_lock_acquire_release": _measured(lock_cycle, warmup=warmup, samples=samples),
        "atomic_json_write_fsync_replace": _measured(
            lambda: _atomic_write_json(json_path, payload), warmup=warmup, samples=samples
        ),
        "audit_jsonl_append_open_write_flush": _measured(
            lambda: _append_jsonl(audit_path, payload), warmup=warmup, samples=samples
        ),
        "note": (
            "raw NTFS costs the MODEL hot path is built from; "
            "fsync is only used by the breaker/claim state files, not by the audit line"
        ),
    }


def _append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()


def profile_breaker(work_dir: Path, *, warmup: int, samples: int) -> dict[str, Any]:
    from app.services import model_execution_gate as gate_module

    work_dir.mkdir(parents=True, exist_ok=True)
    healthy_dir = _new_work_dir(work_dir, "breaker_healthy")
    transition_dir = _new_work_dir(work_dir, "breaker_transition")

    def breaker(run_dir: Path) -> Any:
        return gate_module.ModelRateLimitBreaker(run_dir=run_dir, model_name="loopback-fake-model")

    healthy = breaker(healthy_dir)
    healthy.record_success()  # persist the steady-state closed payload once
    healthy_file = healthy.path

    def _count_atomic_writes(operation: Callable[[], Any], repetitions: int) -> int:
        writes = {"count": 0}
        original_write = gate_module._atomic_write_json

        def counting_write(path: Path, payload: Mapping[str, Any]) -> None:
            writes["count"] += 1
            return original_write(path, payload)

        gate_module._atomic_write_json = counting_write
        try:
            for _ in range(repetitions):
                operation()
        finally:
            gate_module._atomic_write_json = original_write
        return writes["count"]

    def evaluate_closed() -> None:
        # begin_call builds a fresh breaker per call and only reads it.
        breaker(healthy_dir).evaluate()

    def record_success_steady() -> None:
        # end_call records success on the ticket's breaker: healthy closed state.
        breaker(healthy_dir).record_success()

    evaluate_rewrites = _count_atomic_writes(
        lambda: breaker(healthy_dir).evaluate(), 5
    )
    steady_success_rewrites = _count_atomic_writes(healthy.record_success, 5)
    healthy_file_stat = healthy_file.stat() if healthy_file.is_file() else None

    transition = breaker(transition_dir)

    def record_rate_limited_open() -> None:
        transition.record_rate_limited(retry_after_seconds=1.0)

    probe_clock = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    def probe_close_cycle() -> None:
        # reset to OPEN with an elapsed backoff, claim the probe, then close it.
        transition.record_rate_limited(now=probe_clock, retry_after_seconds=1.0)
        later = probe_clock + timedelta(seconds=600)
        decision = transition.evaluate(now=later)
        if not decision.allowed:
            raise AssertionError("probe was not admitted: %s" % decision.reason)
        transition.record_success(now=later, probe=True)

    result = {
        "evaluate_closed_read_only": _measured(evaluate_closed, warmup=warmup, samples=samples),
        "record_success_steady_closed_rmw": _measured(record_success_steady, warmup=warmup, samples=samples),
        "record_rate_limited_open_rmw": _measured(
            record_rate_limited_open, warmup=warmup, samples=samples
        ),
        "probe_close_cycle": _measured(probe_close_cycle, warmup=warmup, samples=samples),
        "evaluate_rewrites_file_in_5_calls": evaluate_rewrites,
        "steady_success_rewrites_file_in_5_calls": steady_success_rewrites,
        "breaker_file_bytes": healthy_file_stat.st_size if healthy_file_stat else 0,
        "note": (
            "steady closed success currently rewrites the durable JSON with fsync on every "
            "call; the evaluate path is a read-only JSON read"
        ),
    }
    return result


def profile_audit(work_dir: Path, *, warmup: int, samples: int) -> dict[str, Any]:
    from app.services import model_execution_gate as gate_module

    run_dir = _new_work_dir(work_dir, "audit")
    scope = gate_module.ModelScope(
        source="persistence-profile",
        business_date=BUSINESS_DATE,
        batch_key="profile-batch",
        row_count=1,
        run_dir=run_dir,
        model_name="loopback-fake-model",
    )
    gate = gate_module.get_gate()
    return {
        "write_call_audit_line": _measured(
            lambda: gate.write_call_audit(
                scope=scope,
                outcome="ok",
                http_status=200,
                duration_ms=1.0,
                retry_after_seconds=None,
                probe=False,
            ),
            warmup=warmup,
            samples=samples,
        ),
        "write_batch_audit_line": _measured(
            lambda: gate.write_batch_audit(
                scope, outcome="ok", duration_ms=10.0, counts={"success": 1}
            ),
            warmup=warmup,
            samples=samples,
        ),
        "audit_file_bytes": (run_dir / gate_module.MODEL_AUDIT_FILENAME).stat().st_size,
        "note": "audit lines are append + flush, no fsync (as production)",
    }


def profile_batch_claim(work_dir: Path, *, warmup: int, samples: int) -> dict[str, Any]:
    from app.services import model_execution_gate as gate_module

    run_dir = _new_work_dir(work_dir, "batch_claim")
    gate = gate_module.get_gate()
    counter = {"value": 0}

    def claim_release_cycle() -> None:
        counter["value"] += 1
        scope = gate_module.ModelScope(
            source="persistence-profile",
            business_date=BUSINESS_DATE,
            batch_key="profile-batch-%d" % counter["value"],
            row_count=1,
            run_dir=run_dir,
            model_name="loopback-fake-model",
        )
        gate.claim_batch(scope)
        gate.release_batch(scope)

    return {
        "batch_claim_create_release_cycle": _measured(
            claim_release_cycle, warmup=warmup, samples=samples
        ),
        "note": (
            "one O_EXCL create + JSON write and one read + unlink per model batch; "
            "the tick's model batch size is 1 so this is a per-row cost in production"
        ),
    }


# ---------------------------------------------------------------------------
# SQLite stage-work profile
# ---------------------------------------------------------------------------


def _seed_store(work_dir: Path, *, row_count: int) -> dict[str, Any]:
    from app.services.daily_audit_store import DailyAuditStore

    work_dir.mkdir(parents=True, exist_ok=True)
    database = work_dir / "state.sqlite3"
    store = DailyAuditStore(database)
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "persistence-profile", 3600)
    rows = [
        {
            "vCommodityId": "doc-%d" % index,
            "documentId": "doc-%d" % index,
            "skuId": "sku-%d" % index,
            "extLink": "",
            "fourCategoryId": "cat",
            "list_reference_price": "10",
            "queryStr": "query-%d" % index,
            "skuName": "candidate-%d" % index,
            "mall_key": "mall-a",
        }
        for index in range(row_count)
    ]
    ingested = store.ingest_snapshot(
        token,
        rows,
        datetime(2026, 12, 10, 10, 1, tzinfo=UTC).isoformat(timespec="seconds"),
        source_fingerprints=["source-%d" % index for index in range(row_count)],
        customer_fingerprints=["customer-%d" % index for index in range(row_count)],
        headers=["vCommodityId"],
    )
    items = store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))
    return {
        "store": store,
        "token": token,
        "database": database,
        "items": items,
        "audit_item_ids": [int(item["id"]) for item in items],
    }


_SOFTWARE_RESULT = {
    "match_result": "SAME",
    "reason": "profile",
    "confidence": 1.0,
    "model_match": True,
    "spec_match": True,
    "brand_match": True,
}


def profile_sqlite(work_dir: Path, *, warmup: int, samples: int, row_count: int = 64) -> dict[str, Any]:
    setup = _seed_store(_new_work_dir(work_dir, "sqlite"), row_count=row_count)
    store = setup["store"]
    token = setup["token"]
    item_ids: list[int] = setup["audit_item_ids"]

    def connect_close() -> None:
        connection = store._connect()
        connection.close()

    def reader_transaction() -> None:
        with store._reader() as connection:
            connection.execute("SELECT 1").fetchone()

    def write_transaction() -> None:
        with store._transaction(immediate=True) as connection:
            connection.execute("SELECT 1").fetchone()

    # Model work rows are created once per tick; the per-row hot path is the
    # claim -> renew -> complete sequence below.
    ensured = store.ensure_stage_work_batch(
        token, [(item_id, "MODEL", "profile-fingerprint") for item_id in item_ids]
    )
    work_ids = [int(work["id"]) for item_id, work in sorted(ensured.items())]
    reset_counter = {"value": 0}

    def reset_work(work_id: int) -> None:
        reset_counter["value"] += 1
        store.ensure_stage_work_batch(
            token, [(work_id, "MODEL", "profile-fingerprint-%d" % reset_counter["value"])]
        )

    def claim_complete_reset_samples() -> tuple[list[float], list[float], list[float]]:
        claim_samples: list[float] = []
        complete_samples: list[float] = []
        reset_samples: list[float] = []
        for index in range(samples):
            work_id = work_ids[index % len(work_ids)]
            reset_work(work_id)  # ensure PENDING before the timed claim
            started = time.perf_counter()
            store.claim_stage_work(token, work_id, max_attempts=8, max_elapsed_seconds=600)
            claimed = time.perf_counter()
            store.complete_stage_work(token, work_id, _SOFTWARE_RESULT)
            completed = time.perf_counter()
            reset_work(work_id)
            reset = time.perf_counter()
            claim_samples.append((claimed - started) * 1000.0)
            complete_samples.append((completed - claimed) * 1000.0)
            reset_samples.append((reset - completed) * 1000.0)
        return claim_samples, complete_samples, reset_samples

    # Batch variants for the same primitives (B rows per transaction).
    batch_size = 8
    batch_item_ids = item_ids[: row_count // 2]
    batch_work_ids: list[int] = []
    batch_ensured = store.ensure_stage_work_batch(
        token, [(item_id, "MODEL", "profile-batch-fingerprint") for item_id in batch_item_ids]
    )
    batch_work_ids = [int(work["id"]) for item_id, work in sorted(batch_ensured.items())]
    batch_groups = [
        batch_work_ids[start : start + batch_size]
        for start in range(0, len(batch_work_ids), batch_size)
    ]
    batch_claim_samples: list[float] = []
    batch_complete_samples: list[float] = []
    batch_ensure_samples: list[float] = []
    batch_index = {"value": 0}
    for _ in range(max(1, samples)):
        group = batch_groups[batch_index["value"] % len(batch_groups)]
        batch_index["value"] += 1
        started = time.perf_counter()
        store.claim_stage_work_batch(
            token, group, max_attempts=8, max_elapsed_seconds=600
        )
        claimed = time.perf_counter()
        store.complete_stage_work_batch(token, [(work_id, _SOFTWARE_RESULT) for work_id in group])
        completed = time.perf_counter()
        batch_claim_samples.append((claimed - started) * 1000.0)
        batch_complete_samples.append((completed - claimed) * 1000.0)
        # reset via a single ensure batch with a rotating fingerprint
        started = time.perf_counter()
        store.ensure_stage_work_batch(
            token,
            [(work_id, "MODEL", "profile-batch-reset-%d" % batch_index["value"]) for work_id in group],
        )
        batch_ensure_samples.append((time.perf_counter() - started) * 1000.0)

    claim_samples, complete_samples, reset_samples = claim_complete_reset_samples()

    def renew_covered() -> None:
        store.renew_lease(token, 120)

    renew_samples = _measure(renew_covered, warmup=warmup, samples=samples)

    def renew_always_writes() -> None:
        # TTL far above any current expiry forces the durable max() branch.
        store.renew_lease(token, 7200)

    renew_force_samples = _measure(renew_always_writes, warmup=warmup, samples=samples)

    claim_summary = _summarize_ms(claim_samples)
    renew_summary = _summarize_ms(renew_samples)
    complete_summary = _summarize_ms(complete_samples)
    per_row_sequence_ms = (
        claim_summary.get("median_ms", 0.0)
        + renew_summary.get("median_ms", 0.0)
        + complete_summary.get("median_ms", 0.0)
    )
    return {
        "connect_close": _measured(connect_close, warmup=warmup, samples=samples),
        "read_transaction": _measured(reader_transaction, warmup=warmup, samples=samples),
        "write_transaction": _measured(write_transaction, warmup=warmup, samples=samples),
        "renew_lease_covered": renew_summary,
        "renew_lease_forced_new_expiry": _summarize_ms(renew_force_samples),
        "per_row_claim": claim_summary,
        "per_row_complete": complete_summary,
        "per_row_ensure_reset": _summarize_ms(reset_samples),
        "per_row_three_transaction_sequence_median_ms": round(per_row_sequence_ms, 3),
        "per_row_sequence_rows_per_second": (
            round(1000.0 / per_row_sequence_ms, 2) if per_row_sequence_ms > 0 else None
        ),
        "batch_claim_8_rows": _summarize_ms(batch_claim_samples),
        "batch_claim_8_rows_per_row_ms": round(
            _summarize_ms(batch_claim_samples)["median_ms"] / batch_size, 3
        ),
        "batch_complete_8_rows": _summarize_ms(batch_complete_samples),
        "batch_complete_8_rows_per_row_ms": round(
            _summarize_ms(batch_complete_samples)["median_ms"] / batch_size, 3
        ),
        "batch_ensure_8_rows": _summarize_ms(batch_ensure_samples),
        "batch_ensure_8_rows_per_row_ms": round(
            _summarize_ms(batch_ensure_samples)["median_ms"] / batch_size, 3
        ),
        "note": (
            "the tick's model batch size is 1, so the per-row three-transaction sequence "
            "bounds tick throughput from the main thread; batch variants show what the "
            "batched store API already amortises"
        ),
    }


# ---------------------------------------------------------------------------
# Real-thread client measurement (production gate + adapter, loopback provider)
# ---------------------------------------------------------------------------


def _drive_threaded(
    *,
    concurrency: int,
    calls: int,
    latency_seconds: float,
    run_dir: Path,
    instrument: bool,
) -> dict[str, Any]:
    from app.services import model_execution_gate as gate_module
    from app.services.title_match_model_adapter import (
        TitleMatchModelRequest,
        call_title_match_model_batch,
    )

    run_dir.mkdir(parents=True, exist_ok=True)
    budget = 60.0
    stats_list: list[_CallStats] = []
    stats_lock = threading.Lock()

    with _RecordingProvider(latency_seconds) as provider:
        previous_env = _install_model_environment(provider)
        try:
            gate_module.reset_gate_for_tests()
            gate_module.get_gate().configure(limit=concurrency)

            def one(index: int) -> None:
                stats = _CallStats(index=index)
                started = time.perf_counter()
                try:
                    _CURRENT_CALL.set(stats)
                    request = TitleMatchModelRequest(
                        query_str="query-%d" % index,
                        sku_name="sku-%d" % index,
                        policy_version="attributes_binary_v1",
                    )
                    with gate_module.model_scope(
                        source="persistence-profile",
                        business_date=BUSINESS_DATE,
                        batch_key="profile-%d-%d" % (concurrency, index),
                        row_count=1,
                        run_dir=run_dir,
                        model_name="loopback-fake-model",
                    ):
                        call_title_match_model_batch([request], timeout_seconds=budget)
                except BaseException as exc:  # recorded, never hidden
                    stats.error_type = type(exc).__name__
                    stats.error_message = str(exc)[:300]
                    stats.error_chain = _exception_chain(exc)
                    stats.failed_phase = stats.failed_phase or stats.phase
                finally:
                    stats.total_ms = (time.perf_counter() - started) * 1000.0
                    _CURRENT_CALL.set(None)
                    with stats_lock:
                        stats_list.append(stats)

            with _instrumentation(instrument):
                wall_started = time.monotonic()
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    list(pool.map(one, range(calls)))
                wall_seconds = time.monotonic() - wall_started
            provider_state = provider.snapshot()
        finally:
            _restore_model_environment(previous_env)

    seen = set(provider_state.get("received_indexes") or ())
    # Provider receipts are reconstructed from the recorded query indexes; the
    # error classifier compares them with the scheduled set to prove whether a
    # failing client call ever reached the Provider.
    return {
        "concurrency": concurrency,
        "calls": calls,
        "latency_seconds": latency_seconds,
        "wall_seconds": round(wall_seconds, 4),
        "provider": provider_state,
        "provider_qps": round(provider_state["calls"] / wall_seconds, 3) if wall_seconds else 0.0,
        "stats": stats_list,
        "seen_query_indexes": seen,
        "run_dir": str(run_dir),
    }


def _component_summary(stats_list: Sequence[_CallStats]) -> dict[str, Any]:
    ok = [stats for stats in stats_list if stats.error_type is None]
    if not ok:
        return {"ok_calls": 0}
    labels: set[str] = set()
    for stats in ok:
        labels.update(stats.components)
    total_mean = statistics.fmean(stats.total_ms for stats in ok)
    components: dict[str, Any] = {}
    accounted = 0.0
    for label in sorted(labels):
        mean_ms = statistics.fmean(stats.components.get(label, 0.0) for stats in ok)
        accounted += mean_ms
        components[label] = {
            "mean_ms_per_call": round(mean_ms, 3),
            "share_of_total_pct": round(100.0 * mean_ms / total_mean, 1) if total_mean else 0.0,
        }
    components["residual_python_parse_other"] = {
        "mean_ms_per_call": round(max(0.0, total_mean - accounted), 3),
        "share_of_total_pct": (
            round(max(0.0, 100.0 * (total_mean - accounted) / total_mean), 1) if total_mean else 0.0
        ),
    }
    totals = [stats.total_ms for stats in ok]
    return {
        "ok_calls": len(ok),
        "mean_total_ms": round(total_mean, 3),
        "median_total_ms": round(statistics.median(totals), 3),
        "p95_total_ms": round(_percentile(totals, 0.95), 3),
        "components": components,
    }


def profile_client_e2e(
    work_dir: Path,
    *,
    concurrency: int,
    calls: int,
    latency_seconds: float,
) -> dict[str, Any]:
    run_dir = _new_work_dir(work_dir, "client_e2e")
    raw = _drive_threaded(
        concurrency=concurrency,
        calls=calls,
        latency_seconds=latency_seconds,
        run_dir=run_dir,
        instrument=True,
    )
    stats_list: list[_CallStats] = raw.pop("stats")
    raw.pop("seen_query_indexes")
    errors = [
        {
            "index": stats.index,
            "type": stats.error_type,
            "message": stats.error_message,
            "phase": stats.failed_phase,
            "elapsed_ms": round(stats.total_ms, 3),
        }
        for stats in stats_list
        if stats.error_type is not None
    ]
    raw["errors"] = errors[:20]
    raw["error_count"] = len(errors)
    raw["components"] = _component_summary(stats_list)
    raw["live_provider"] = LIVE_PROVIDER_MARKER
    return raw


# ---------------------------------------------------------------------------
# cProfile of the gate/adapter boundary (sequential, no thread contention)
# ---------------------------------------------------------------------------


def profile_cprofile(
    work_dir: Path,
    *,
    calls: int = 60,
    concurrency: int = 1,
) -> dict[str, Any]:
    from app.services import model_execution_gate as gate_module
    from app.services.title_match_model_adapter import (
        TitleMatchModelRequest,
        call_title_match_model_batch,
    )

    run_dir = _new_work_dir(work_dir, "cprofile")
    run_dir.mkdir(parents=True, exist_ok=True)

    with _RecordingProvider(0.0) as provider:
        previous_env = _install_model_environment(provider)
        try:
            gate_module.reset_gate_for_tests()
            gate_module.get_gate().configure(limit=max(1, concurrency))
            profiler = cProfile.Profile()
            profiler.enable()
            for index in range(calls):
                request = TitleMatchModelRequest(
                    query_str="query-%d" % index,
                    sku_name="sku-%d" % index,
                    policy_version="attributes_binary_v1",
                )
                with gate_module.model_scope(
                    source="persistence-profile-cprofile",
                    business_date=BUSINESS_DATE,
                    batch_key="cprofile-%d" % index,
                    row_count=1,
                    run_dir=run_dir,
                    model_name="loopback-fake-model",
                ):
                    call_title_match_model_batch([request], timeout_seconds=30.0)
            profiler.disable()
        finally:
            _restore_model_environment(previous_env)

    stream = io.StringIO()
    stats = pstats.Stats(profiler, stream=stream)
    stats.sort_stats("cumulative")
    stats.print_stats(60)
    text = stream.getvalue()
    top: list[dict[str, Any]] = []
    for (filename, lineno, function_name), entry in stats.stats.items():
        _primitive_calls, total_calls, total_time, cumulative_time = entry[0:4]
        if total_calls <= 0:
            continue
        display = "%s:%s" % (
            str(filename).replace(str(PROJECT_ROOT) + os.sep, ""),
            function_name,
        )
        top.append(
            {
                "function": display,
                "line": lineno,
                "calls": total_calls,
                "self_ms_per_call": round(1000.0 * total_time / total_calls, 3),
                "cumulative_ms_per_call": round(1000.0 * cumulative_time / total_calls, 3),
                "total_s": round(total_time, 4),
            }
        )
    top.sort(key=lambda item: item["cumulative_ms_per_call"], reverse=True)
    return {
        "calls": calls,
        "concurrency": concurrency,
        "provider": provider.snapshot(),
        "top_by_cumulative": top[:30],
        "raw_head": text.splitlines()[:40],
        "live_provider": LIVE_PROVIDER_MARKER,
    }


# ---------------------------------------------------------------------------
# 256-tier error classification
# ---------------------------------------------------------------------------


_ERROR_CLASSES = (
    "client_scheduling",
    "client_deadline",
    "transport_connect",
    "transport_read_timeout",
    "transport_reset",
    "transport_other",
    "provider_http",
    "contract_parse",
    "other",
)


def _exception_chain(exc: BaseException) -> list[tuple[str, str]]:
    """All exception levels, outermost first, including ``URLError.reason``."""
    chain: list[tuple[str, str]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 10:
        seen.add(id(current))
        chain.append((type(current).__name__, str(current)[:300]))
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException) and id(reason) not in seen:
            chain.append(("URLError.reason:" + type(reason).__name__, str(reason)[:300]))
            seen.add(id(reason))
            next_cause: BaseException | None = getattr(reason, "__cause__", None)
        else:
            next_cause = None
        last_cause = getattr(current, "last_cause", None)
        if isinstance(last_cause, BaseException) and id(last_cause) not in seen:
            current = last_cause
        elif isinstance(current.__cause__, BaseException) and id(current.__cause__) not in seen:
            current = current.__cause__
        elif next_cause is not None and id(next_cause) not in seen:
            current = next_cause
        else:
            current = None
    return chain


_TRANSPORT_ERROR_TYPES = frozenset(
    {
        "URLError",
        "URLError.reason:OSError",
        "OSError",
        "TimeoutError",
        "socket.timeout",
        "ConnectionResetError",
        "ConnectionAbortedError",
        "ConnectionRefusedError",
        "gaierror",
    }
)


def _classify_exception(error_type: str | None, message: str | None, phase: str | None) -> str:
    text = "%s %s" % (error_type or "", message or "")
    lowered = text.lower()
    if error_type in {
        "ModelSlotTimeout",
        "ModelBudgetExhausted",
        "ModelRateLimitedError",
        "DuplicateModelBatch",
        "ModelGateError",
        "ModelSettleDeadlineExceeded",
    }:
        return "client_scheduling"
    if error_type in {
        "RuntimeError",
        "ModelConfigurationError",
        "CalibrationConfigurationError",
    }:
        return "other" if "configuration" in lowered else "client_scheduling"
    if error_type == "TimeoutError" and ("deadline" in lowered or phase == "client_deadline"):
        return "client_deadline"
    if error_type == "ModelCallRetryExhaustedError":
        # Wraps the real transport/parse cause; classification walks the chain.
        return "other"
    if error_type == "HTTPError":
        return "provider_http"
    if error_type in _TRANSPORT_ERROR_TYPES:
        if "10061" in lowered or "refused" in lowered or "getaddrinfo" in lowered or "name or service" in lowered:
            return "transport_connect"
        if "10054" in lowered or "reset" in lowered or "aborted" in lowered:
            return "transport_reset"
        if "10060" in lowered or "timed out" in lowered or "timeout" in lowered:
            return "transport_read_timeout"
        if "10055" in lowered:
            return "transport_other"  # Windows socket buffer exhaustion
        return "transport_other"
    if error_type in {
        "ModelResponseContractError",
        "CalibrationContractError",
        "JSONDecodeError",
        "ValueError",
        "KeyError",
        "IndexError",
        "TypeError",
        "AttributeError",
    }:
        return "contract_parse"
    if phase and phase.startswith("parse"):
        return "contract_parse"
    return "other"


def _error_class_of(stats: _CallStats) -> str:
    outer = _classify_exception(stats.error_type, stats.error_message, stats.failed_phase)
    if outer != "other":
        return outer
    # ModelCallRetryExhaustedError and friends only expose their real cause via
    # the wrapped chain; classify from the deepest cause first.
    for error_type, message in reversed(stats.error_chain):
        candidate = _classify_exception(
            error_type.split(":")[-1], message, stats.failed_phase
        )
        if candidate != "other":
            return candidate
    return "other"


def profile_errors_256(
    work_dir: Path,
    *,
    concurrency: int = 256,
    calls: int = 512,
    latency_seconds: float = 1.0,
) -> dict[str, Any]:
    run_dir = _new_work_dir(work_dir, "errors_%d" % concurrency)
    raw = _drive_threaded(
        concurrency=concurrency,
        calls=calls,
        latency_seconds=latency_seconds,
        run_dir=run_dir,
        instrument=True,
    )
    stats_list: list[_CallStats] = raw.pop("stats")
    seen: set[int] = raw.pop("seen_query_indexes")
    for stats in stats_list:
        stats.provider_saw_request = stats.index in seen

    successful: list[float] = []
    classified: dict[str, list[_CallStats]] = {}
    phase_counts: dict[str, dict[str, int]] = {}
    for stats in stats_list:
        if stats.error_type is None:
            successful.append(stats.total_ms)
            continue
        error_class = _error_class_of(stats)
        classified.setdefault(error_class, []).append(stats)
        phase = stats.failed_phase or "unknown"
        phase_counts.setdefault(error_class, {})
        phase_counts[error_class][phase] = phase_counts[error_class].get(phase, 0) + 1

    table: list[dict[str, Any]] = []
    for error_class in _ERROR_CLASSES:
        entries = classified.get(error_class)
        if not entries:
            continue
        elapsed = [entry.total_ms for entry in entries]
        types: dict[str, int] = {}
        for entry in entries:
            key = "%s @ %s" % (entry.error_type, entry.failed_phase or "unknown")
            types[key] = types.get(key, 0) + 1
        root_causes: dict[str, int] = {}
        for entry in entries:
            chain = entry.error_chain or [(entry.error_type or "unknown", entry.error_message or "")]
            root = chain[-1]
            root_causes["%s: %s" % (root[0], root[1][:120])] = (
                root_causes.get("%s: %s" % (root[0], root[1][:120]), 0) + 1
            )
        table.append(
            {
                "error_class": error_class,
                "count": len(entries),
                "share_of_errors_pct": round(100.0 * len(entries) / max(1, len(stats_list) - len(successful)), 1),
                "phase_counts": phase_counts.get(error_class, {}),
                "type_phase": dict(sorted(types.items(), key=lambda item: item[1], reverse=True)),
                "root_causes": dict(
                    sorted(root_causes.items(), key=lambda item: item[1], reverse=True)[:5]
                ),
                "elapsed_ms": _summarize_ms(elapsed),
                "provider_saw_request_count": sum(
                    1 for entry in entries if entry.provider_saw_request
                ),
                "sample_messages": [entry.error_message for entry in entries[:3]],
            }
        )

    wall = raw["wall_seconds"]
    return {
        "concurrency": concurrency,
        "calls": calls,
        "latency_seconds": latency_seconds,
        "wall_seconds": wall,
        "provider": raw["provider"],
        "provider_qps": raw["provider_qps"],
        "successful_calls": len(successful),
        "error_count": len(stats_list) - len(successful),
        "error_rate_pct": round(100.0 * (len(stats_list) - len(successful)) / max(1, len(stats_list)), 2),
        "success_elapsed_ms": _summarize_ms(successful),
        "error_table": table,
        "live_provider": LIVE_PROVIDER_MARKER,
    }


# ---------------------------------------------------------------------------
# Composition and rendering
# ---------------------------------------------------------------------------


def _render_markdown(payload: Mapping[str, Any]) -> str:
    label = payload.get("label", "unlabelled")
    lines: list[str] = [
        "# Issue #55 P2 — MODEL per-call persistence profile (%s)" % label,
        "",
        "Method: production `ModelExecutionGate` + `title_match_model_adapter` over",
        "real threads and a loopback fake Provider; micro costs measured in-process",
        "against a real temporary SQLite database. Provider row is always",
        "`%s`." % LIVE_PROVIDER_MARKER,
        "",
        "Generated: %s" % payload.get("generated_at", ""),
        "",
    ]
    micro = payload.get("file_primitives")
    if micro:
        lines += ["## Raw file primitives", "", "| primitive | median ms | p95 ms |", "|---|---:|---:|"]
        for key, value in micro.items():
            if not isinstance(value, Mapping) or "median_ms" not in value:
                continue
            lines.append("| `%s` | %.3f | %.3f |" % (key, value["median_ms"], value["p95_ms"]))
        lines.append("")

    sections: list[tuple[str, Mapping[str, Any], Sequence[str]]] = [
        (
            "Durable 429 breaker",
            payload.get("breaker") or {},
            ["evaluate_closed_read_only", "record_success_steady_closed_rmw", "record_rate_limited_open_rmw", "probe_close_cycle"],
        ),
        (
            "Audit JSONL",
            payload.get("audit") or {},
            ["write_call_audit_line", "write_batch_audit_line"],
        ),
        (
            "Per-batch claim file",
            payload.get("batch_claim") or {},
            ["batch_claim_create_release_cycle"],
        ),
        (
            "SQLite stage work",
            payload.get("sqlite") or {},
            [
                "connect_close",
                "read_transaction",
                "write_transaction",
                "renew_lease_covered",
                "renew_lease_forced_new_expiry",
                "per_row_claim",
                "per_row_complete",
                "per_row_ensure_reset",
                "batch_claim_8_rows",
                "batch_complete_8_rows",
                "batch_ensure_8_rows",
            ],
        ),
    ]
    for title, section, keys in sections:
        if not section:
            continue
        lines += ["## %s" % title, "", "| item | count | median ms | p95 ms | per-row ms |", "|---|---:|---:|---:|---:|"]
        for key in keys:
            value = section.get(key)
            if not isinstance(value, Mapping) or "median_ms" not in value:
                continue
            row_ms = ""
            if title == "SQLite stage work" and key.startswith("batch_"):
                row_ms = "%.3f" % (value["median_ms"] / 8.0)
            lines.append(
                "| `%s` | %d | %.3f | %.3f | %s |"
                % (key, value["count"], value["median_ms"], value["p95_ms"], row_ms)
            )
        if title == "Durable 429 breaker":
            lines.append(
                "Atomic breaker JSON writes observed during 5 `evaluate` calls: **%s**; "
                "during 5 steady closed `record_success` calls: **%s**."
                % (
                    section.get("evaluate_rewrites_file_in_5_calls"),
                    section.get("steady_success_rewrites_file_in_5_calls"),
                )
            )
        if section.get("note"):
            lines += ["", "> %s" % section["note"]]
        lines.append("")

    sqlite_section = payload.get("sqlite") or {}
    if sqlite_section:
        lines += [
            "Composed tick main-thread per-row sequence (batch size 1): "
            "**%.3f ms/row** => ceiling **~%.1f rows/s** (before any worker/HTTP cost)."
            % (
                sqlite_section.get("per_row_three_transaction_sequence_median_ms", 0.0),
                sqlite_section.get("per_row_sequence_rows_per_second") or 0.0,
            ),
            "",
        ]

    for section_name in ("client_e2e", "cprofile", "errors_256"):
        section = payload.get(section_name)
        if not section:
            continue
        lines += ["## %s" % section_name, ""]
        if section_name == "client_e2e":
            lines += [
                "- concurrency=%s calls=%s latency=%ss"
                % (section["concurrency"], section["calls"], section["latency_seconds"]),
                "- wall **%.3f s**, provider QPS **%.2f**, observed max in-flight **%s**"
                % (
                    section["wall_seconds"],
                    section["provider_qps"],
                    section["provider"]["max_inflight"],
                ),
                "- errors: %d" % section["error_count"],
                "",
                "| component | mean ms/call | share |",
                "|---|---:|---:|",
            ]
            for name, value in section["components"].get("components", {}).items():
                lines.append(
                    "| `%s` | %.3f | %.1f%% |"
                    % (name, value["mean_ms_per_call"], value["share_of_total_pct"])
                )
            lines.append("")
        elif section_name == "cprofile":
            lines += ["| function | calls | self ms/call | cumulative ms/call |", "|---|---:|---:|---:|"]
            for entry in section["top_by_cumulative"][:20]:
                lines.append(
                    "| `%s` | %d | %.3f | %.3f |"
                    % (
                        entry["function"],
                        entry["calls"],
                        entry["self_ms_per_call"],
                        entry["cumulative_ms_per_call"],
                    )
                )
            lines.append("")
        else:
            lines += [
                "- concurrency=%s calls=%s latency=%ss wall **%.3f s** provider QPS **%.2f**"
                % (
                    section["concurrency"],
                    section["calls"],
                    section["latency_seconds"],
                    section["wall_seconds"],
                    section["provider_qps"],
                ),
                "- successful **%d / %d** (error rate %.2f%%), observed max in-flight **%s**"
                % (
                    section["successful_calls"],
                    section["calls"],
                    section["error_rate_pct"],
                    section["provider"]["max_inflight"],
                ),
                "",
                "| error class | count | phase | elapsed ms (p50/p95) | provider saw request | root cause | type @ phase |",
                "|---|---:|---|---:|---:|---|---|",
            ]
            for row in section["error_table"]:
                elapsed = row["elapsed_ms"]
                lines.append(
                    "| `%s` | %d | %s | %.1f / %.1f | %d/%d | %s | %s |"
                    % (
                        row["error_class"],
                        row["count"],
                        ",".join(row["phase_counts"]),
                        elapsed.get("median_ms", 0.0),
                        elapsed.get("p95_ms", 0.0),
                        row["provider_saw_request_count"],
                        row["count"],
                        "; ".join(sorted(row.get("root_causes", {}))),
                        "; ".join(row["type_phase"]),
                    )
                )
            lines.append("")
    return "\n".join(lines) + "\n"


def _resolve_out(tmp_path: Path | None) -> Path:
    if tmp_path is None:
        return DEFAULT_OUT_DIR
    resolved = Path(tmp_path)
    if not resolved.is_absolute():
        resolved = PROJECT_ROOT / resolved
    text = str(resolved).lower()
    if text.startswith("c:") or text.startswith("c:/") or text.startswith("c:\\"):
        raise RealConcurrencyError("refusing to write artefacts to the C: drive")
    return resolved


def run_profile(
    *,
    label: str,
    modes: Sequence[str],
    out_dir: Path,
    concurrency: int,
    calls: int,
    latency_seconds: float,
    error_concurrency: int,
    error_calls: int,
    error_latency: float,
    warmup: int,
    samples: int,
    cprofile_calls: int,
) -> dict[str, Any]:
    selected = set(modes)
    if "all" in selected:
        selected = {"micro", "client", "cprofile", "errors"}
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = _new_work_dir(out_dir, "work_%s" % label)

    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    payload: dict[str, Any] = {
        "kind": "cnnc_model_persistence_profile",
        "label": label,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "live_provider": LIVE_PROVIDER_MARKER,
        "measurement": "real_threads_real_sockets_micro_benchmarks",
        "not_a_projection": True,
    }
    if "micro" in selected:
        payload["file_primitives"] = profile_file_primitives(
            work_dir, warmup=warmup, samples=samples
        )
        payload["breaker"] = profile_breaker(work_dir, warmup=warmup, samples=samples)
        payload["audit"] = profile_audit(work_dir, warmup=warmup, samples=samples)
        payload["batch_claim"] = profile_batch_claim(work_dir, warmup=warmup, samples=samples)
        payload["sqlite"] = profile_sqlite(work_dir, warmup=warmup, samples=samples)
    if "client" in selected:
        payload["client_e2e"] = profile_client_e2e(
            work_dir,
            concurrency=concurrency,
            calls=calls,
            latency_seconds=latency_seconds,
        )
    if "cprofile" in selected:
        payload["cprofile"] = profile_cprofile(work_dir, calls=cprofile_calls, concurrency=1)
    if "errors" in selected:
        payload["errors_256"] = profile_errors_256(
            work_dir,
            concurrency=error_concurrency,
            calls=error_calls,
            latency_seconds=error_latency,
        )

    json_path = out_dir / ("persistence_profile_%s.json" % label)
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    markdown = _render_markdown(payload)
    markdown_path = out_dir / ("persistence_profile_%s.md" % label)
    markdown_path.write_text(markdown, encoding="utf-8")
    payload["_artefacts"] = {"json": str(json_path), "markdown": str(markdown_path)}
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="run", help="evidence label, e.g. before/after")
    parser.add_argument(
        "--mode",
        default="all",
        help="comma separated subset of: all,micro,client,cprofile,errors",
    )
    parser.add_argument("--out", type=Path, default=None, help="evidence output directory")
    parser.add_argument("--concurrency", type=int, default=32, help="client e2e tier")
    parser.add_argument("--calls", type=int, default=320, help="client e2e calls")
    parser.add_argument("--latency", type=float, default=0.25, help="client e2e provider latency (s)")
    parser.add_argument("--error-concurrency", type=int, default=256)
    parser.add_argument("--error-calls", type=int, default=512)
    parser.add_argument("--error-latency", type=float, default=1.0)
    parser.add_argument("--cprofile-calls", type=int, default=60)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--samples", type=int, default=25)
    args = parser.parse_args(argv)
    modes = tuple(part.strip() for part in args.mode.split(",") if part.strip())
    payload = run_profile(
        label=args.label,
        modes=modes,
        out_dir=_resolve_out(args.out),
        concurrency=args.concurrency,
        calls=args.calls,
        latency_seconds=args.latency,
        error_concurrency=args.error_concurrency,
        error_calls=args.error_calls,
        error_latency=args.error_latency,
        warmup=args.warmup,
        samples=args.samples,
        cprofile_calls=args.cprofile_calls,
    )
    print(_render_markdown(payload))
    print("evidence written to %s" % payload["_artefacts"]["json"])
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
