"""Issue #55 priority 2 — MODEL per-call persistence: cost RED tests + fault recovery.

Every optimisation in this round is introduced by a regression test that fails on
the pre-optimisation code and passes after the minimal change:

1. ``PRAGMA journal_mode = WAL`` must be executed once per database file per
   process, not on every short-lived connection (the store deliberately opens a
   connection per operation; re-running the pragma dominated the MODEL hot
   path).
2. A healthy non-probe success must not rewrite the durable 429 breaker JSON
   (with fsync) when the persisted decision state cannot change.
3. ``release_batch`` must not re-read a claim file this gate instance created and
   still holds (the claim file is the cross-process lock, not a re-verification
   token), while foreign/stale claims keep the verification read.
4. urllib's default TLS context must be created once per process instead of once
   per worker thread (~100-140 ms each on this host; a 256-thread model phase
   paid tens of seconds of GIL-bound CPU before its first request).

The second half pins the durability/recovery invariants the optimisations must
preserve: multi-process claims and leases, a process killed mid-call (claim +
audit + breaker state stay consistent, no duplicate Provider request), 429
backoff + single probe across processes, half-written breaker/claim state file
recovery, durable stage-work claim recovery after a kill, and restart recovery.

Windows is the production target; every subprocess test uses real child
processes.  Run from the worktree root with TEMP/TMP redirected to the E: drive
and::

    E:\\Python314\\python.exe -B -m pytest tests/test_issue55_model_persistence.py \\
        -q -p no:cacheprovider
"""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

BUSINESS_DATE = "2026-12-10"
_SYNTHETIC_KEY = "issue55-persistence-test-not-a-real-key"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(PROJECT_ROOT) + (os.pathsep + existing if existing else "")
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    return env


def _run_child(script: str, *args: str, extra_env: dict[str, str] | None = None, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", script, str(PROJECT_ROOT), *args],
        cwd=PROJECT_ROOT,
        env=_child_env(extra_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _spawn_child(script: str, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(PROJECT_ROOT), *args],
        cwd=PROJECT_ROOT,
        env=_child_env(extra_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _breaker(run_dir: Path, *, now: datetime | None = None):
    from app.services.model_execution_gate import ModelRateLimitBreaker

    return ModelRateLimitBreaker(run_dir=run_dir, model_name="loopback-fake-model", now=now)


def _scope(run_dir: Path, batch_key: str | None = None):
    from app.services.model_execution_gate import ModelScope

    return ModelScope(
        source="issue55-persistence",
        business_date=BUSINESS_DATE,
        batch_key=batch_key,
        row_count=1,
        run_dir=run_dir,
        model_name="loopback-fake-model",
    )


def _seed_store(work_dir: Path, *, rows: int = 1):
    """Create a real store + run + lease + snapshot + audit items."""
    from app.services.daily_audit_store import DailyAuditStore

    work_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(work_dir / "state.sqlite3")
    store.ensure_run(BUSINESS_DATE)
    token = store.acquire_lease(BUSINESS_DATE, "issue55-persistence", 900)
    records = [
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
        for index in range(rows)
    ]
    ingested = store.ingest_snapshot(
        token,
        records,
        datetime(2026, 12, 10, 10, 1, tzinfo=UTC).isoformat(timespec="seconds"),
        source_fingerprints=["source-%d" % index for index in range(rows)],
        customer_fingerprints=["customer-%d" % index for index in range(rows)],
        headers=["vCommodityId"],
    )
    items = store.ordered_snapshot_items(int(ingested["snapshot"]["id"]))
    ensured = store.ensure_stage_work_batch(
        token, [(int(item["id"]), "MODEL", "fingerprint-0") for item in items]
    )
    work_ids = [int(work["id"]) for _item_id, work in sorted(ensured.items())]
    return store, token, work_ids


# ---------------------------------------------------------------------------
# RED cost regressions
# ---------------------------------------------------------------------------


def test_wal_pragma_is_executed_once_per_database_path(tmp_path, monkeypatch):
    """The store opens a connection per operation; WAL is a persistent property.

    Re-running ``PRAGMA journal_mode = WAL`` on every connection costs ~5 ms on
    the production host (measured by tools/capacity_lab/persistence_profile.py)
    and the MODEL hot path pays three store transactions per row.
    """
    import sqlite3

    from app.services import daily_audit_store as store_module

    statements: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store_module.sqlite3, "connect", tracing_connect)
    database = tmp_path / "state.sqlite3"
    store = store_module.DailyAuditStore(database)
    open_initialization = list(statements)
    assert any(
        re.search(r"journal_mode\s*=\s*WAL", statement, re.IGNORECASE)
        for statement in open_initialization
    ), "the first connection must put the database into WAL mode"

    statements.clear()
    store.ensure_run("2026-08-11")
    store.get_run("2026-08-11")
    reopened = store_module.DailyAuditStore(database)
    reopened.get_run("2026-08-11")
    repeated = [
        statement
        for statement in statements
        if re.search(r"journal_mode\s*=\s*WAL", statement, re.IGNORECASE)
    ]
    assert repeated == [], "journal_mode=WAL must not be re-executed on every connection"

    # The database is durably WAL: an unrelated raw connection still sees it.
    probe = real_connect(database)
    try:
        assert str(probe.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    finally:
        probe.close()


def test_steady_breaker_success_does_not_rewrite_the_durable_state(tmp_path, monkeypatch):
    """A healthy non-probe success cannot change any decision field.

    The pre-optimisation code rewrote the breaker JSON with fsync on every model
    call (~9-10 ms each on this host); only real transitions (open, probe claim,
    close, ramp) may pay that cost.
    """
    from app.services import model_execution_gate as gate_module

    writes: list[str] = []
    real_write = gate_module._atomic_write_json

    def counting_write(path, payload):
        writes.append(str(path))
        return real_write(path, payload)

    monkeypatch.setattr(gate_module, "_atomic_write_json", counting_write)
    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE

    # First call establishes the healthy closed state; afterwards every success
    # is provably a decision no-op.
    with gate_module.model_scope(
        source="red-test",
        business_date=BUSINESS_DATE,
        batch_key=None,
        row_count=1,
        run_dir=run_dir,
        model_name="loopback-fake-model",
    ):
        ticket = gate.begin_call(timeout=5.0)
        gate.end_call(ticket, outcome="ok", http_status=200)
    writes.clear()
    for _ in range(5):
        with gate_module.model_scope(
            source="red-test",
            business_date=BUSINESS_DATE,
            batch_key=None,
            row_count=1,
            run_dir=run_dir,
            model_name="loopback-fake-model",
        ):
            ticket = gate.begin_call(timeout=5.0)
            gate.end_call(ticket, outcome="ok", http_status=200)
    assert writes == [], "healthy successes must not rewrite the durable breaker"

    breaker = _breaker(run_dir)
    decision = breaker.evaluate()
    assert decision.allowed is True
    assert decision.state == "closed"
    assert decision.ramp_limit == gate_module.HARD_MODEL_MAX_CONCURRENCY


def test_breaker_transitions_and_ramp_arithmetic_still_persist(tmp_path):
    """The no-op skip must never suppress a decision-changing write."""
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    moment = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    breaker = _breaker(run_dir, now=moment)

    breaker.record_rate_limited(now=moment, retry_after_seconds=60)
    persisted = json.loads(breaker.path.read_text(encoding="utf-8"))
    assert persisted["state"] == "open"
    assert persisted["consecutive_429"] == 1
    assert persisted["ramp_limit"] == gate_module.HARD_MODEL_MAX_CONCURRENCY // 2

    # A non-probe success while open must keep the breaker open (never close it).
    later = moment + timedelta(seconds=120)
    breaker.record_success(now=later, probe=False)
    assert json.loads(breaker.path.read_text(encoding="utf-8"))["state"] == "open"
    assert _breaker(run_dir).evaluate(now=moment + timedelta(seconds=30)).allowed is False

    # Backoff elapsed: exactly one probe, then that probe's success closes.
    probe = _breaker(run_dir).evaluate(now=later)
    assert probe.allowed is True and probe.probe is True
    assert _breaker(run_dir).evaluate(now=later).allowed is False
    _breaker(run_dir).record_success(now=later, probe=True)
    closed = json.loads(breaker.path.read_text(encoding="utf-8"))
    assert closed["state"] == "closed"
    assert closed["probe_lease_until"] is None
    assert closed["ramp_limit"] == gate_module.HARD_MODEL_MAX_CONCURRENCY // 2

    # Ramp recovery is decision-relevant and must persist: a success below the
    # ceiling doubles the ramp; at the ceiling it is a no-op.
    _breaker(run_dir).record_success(now=later, probe=False)
    ramped = json.loads(breaker.path.read_text(encoding="utf-8"))
    assert ramped["ramp_limit"] == gate_module.HARD_MODEL_MAX_CONCURRENCY


def test_release_batch_does_not_re_read_its_own_fresh_claim(tmp_path, monkeypatch):
    from app.services import model_execution_gate as gate_module

    reads: list[str] = []
    real_read = gate_module._read_json

    def counting_read(path):
        reads.append(str(path))
        return real_read(path)

    monkeypatch.setattr(gate_module, "_read_json", counting_read)
    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    scope = _scope(tmp_path / "runtime" / BUSINESS_DATE, "release-read-test")
    gate.claim_batch(scope)
    claim_path = gate._batch_claim_path(scope)
    assert claim_path is not None and claim_path.is_file()
    reads.clear()
    gate.release_batch(scope)
    assert reads == [], "a fresh claim held by this gate must not be re-read on release"
    assert not claim_path.exists()


def test_release_batch_never_deletes_a_foreign_claim(tmp_path, monkeypatch):
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    scope = _scope(tmp_path / "runtime" / BUSINESS_DATE, "foreign-claim")
    path = gate._batch_claim_path(scope)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "batch_key": scope.batch_key,
        "source": "another-entry",
        "pid": os.getpid() + 1,
        "claimed_at": "2026-12-10T00:00:00+00:00",
        "claimed_monotonic": time.time(),
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    gate.release_batch(scope)
    assert path.is_file(), "release must not delete a claim owned by another process"


def test_claim_oserror_does_not_leave_a_foreign_claim_deletable(tmp_path, monkeypatch):
    """A claim-creation OSError must not register in-process ownership.

    ``claim_batch`` deliberately swallows a denied/unwritable run-dir OSError so
    the model path stays available, but the in-process ownership record was
    registered before the file existed.  ``release_batch`` would then take the
    fresh-owner fast path and unlink a claim file this gate never created — i.e.
    another entry's cross-process lock.  Audit finding (Issue #55, Spec review):
    the failed create must drop the ownership record and leave foreign claims
    alone.
    """
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    scope = _scope(tmp_path / "runtime" / BUSINESS_DATE, "oserror-claim")
    path = gate._batch_claim_path(scope)
    assert path is not None
    key = f"{scope.business_date}|{scope.batch_key}"

    def denied_open(*_args, **_kwargs):
        raise PermissionError("simulated unwritable run dir")

    monkeypatch.setattr(gate_module.os, "open", denied_open)
    gate.claim_batch(scope)  # must never raise: model execution stays available
    assert key not in gate._batch_claims, (
        "a failed claim must not keep in-process ownership"
    )

    # A concurrent entry owns this path; the failed claim must not delete it.
    path.parent.mkdir(parents=True, exist_ok=True)
    foreign = {
        "batch_key": scope.batch_key,
        "source": "another-entry",
        "pid": os.getpid() + 1,
        "claimed_at": "2026-12-10T00:00:00+00:00",
        "claimed_monotonic": time.time(),
    }
    path.write_text(json.dumps(foreign) + "\n", encoding="utf-8")
    gate.release_batch(scope)
    assert path.is_file(), "a failed claim must not delete another entry's claim"


def test_half_written_claim_file_is_not_stolen_while_fresh(tmp_path):
    """A crashed/partial claim file must fail closed before the grace window."""
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    scope = _scope(tmp_path / "runtime" / BUSINESS_DATE, "half-written-claim")
    path = gate._batch_claim_path(scope)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"batch_key": "half-written-claim"')  # truncated JSON

    with pytest.raises(gate_module.DuplicateModelBatch):
        gate.claim_batch(scope)
    assert path.is_file(), "a fresh partial claim must be left alone (its writer may still run)"

    # Older than the incomplete-write grace window: provably abandoned, recover.
    stale = time.time() - gate_module.MODEL_BATCH_CLAIM_INCOMPLETE_GRACE_SECONDS - 30.0
    os.utime(path, (stale, stale))
    gate.claim_batch(scope)
    recovered = json.loads(path.read_text(encoding="utf-8"))
    assert recovered["pid"] == os.getpid()
    gate.release_batch(scope)
    assert not path.exists()


def test_tls_default_context_is_created_once_for_many_worker_threads(monkeypatch):
    """``build_opener`` used to build a fresh default TLS context per thread.

    On this host that is ~100-140 ms of GIL-bound CPU per new model worker
    thread, which is how a 256-thread phase spent tens of seconds before its
    first request.  urllib's default HTTPS context must be created at most once
    per process and shared by the per-thread openers.
    """
    from app.services import title_match_model_adapter as adapter

    private_context_calls: list[int] = []
    real_private = ssl._create_default_https_context

    def counting_private(*args, **kwargs):
        private_context_calls.append(1)
        return real_private(*args, **kwargs)

    monkeypatch.setattr(ssl, "_create_default_https_context", counting_private)
    errors: list[BaseException] = []

    def build() -> None:
        try:
            opener = adapter._model_http_opener()
            assert opener is not None
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=build) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors
    assert len(private_context_calls) <= 1, (
        "urllib rebuilt a default TLS context per worker thread: %d"
        % len(private_context_calls)
    )


# ---------------------------------------------------------------------------
# Multi-process / kill / half-written state recovery
# ---------------------------------------------------------------------------


_CLAIM_CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate

run_dir = Path(sys.argv[2])
batch_key = sys.argv[3]
gate.reset_gate_for_tests()
scope = gate.ModelScope(
    source="claim-child",
    business_date="2026-12-10",
    batch_key=batch_key,
    row_count=1,
    run_dir=run_dir,
)
try:
    gate.get_gate().claim_batch(scope)
except gate.DuplicateModelBatch:
    print("DUPLICATE")
    raise SystemExit(0)
print("CLAIMED")
raise SystemExit(3)
"""


def test_duplicate_batch_claim_is_refused_across_processes(tmp_path):
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    scope = _scope(run_dir, "cross-process-batch")
    gate.claim_batch(scope)
    try:
        refused = _run_child(_CLAIM_CHILD, str(run_dir), "cross-process-batch")
        assert refused.returncode == 0, refused.stderr
        assert "DUPLICATE" in refused.stdout
        claim_file = gate._batch_claim_path(scope)
        assert claim_file is not None and claim_file.is_file()
    finally:
        gate.release_batch(scope)

    recovered = _run_child(_CLAIM_CHILD, str(run_dir), "cross-process-batch")
    assert recovered.returncode == 3, recovered.stderr
    assert "CLAIMED" in recovered.stdout


_LEASE_CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
from app.services.daily_audit_store import DailyAuditStore, LeaseUnavailable

store = DailyAuditStore(sys.argv[2])
try:
    token = store.acquire_lease(sys.argv[3], sys.argv[4], 300)
except LeaseUnavailable:
    print("REFUSED")
    raise SystemExit(0)
print("LEASED %d" % token.generation)
raise SystemExit(3)
"""


def test_daily_lease_is_exclusive_across_processes(tmp_path):
    store, token, _work_ids = _seed_store(tmp_path)
    database = tmp_path / "state.sqlite3"
    refused = _run_child(_LEASE_CHILD, str(database), BUSINESS_DATE, "second-tick")
    assert refused.returncode == 0, refused.stderr
    assert "REFUSED" in refused.stdout
    # Releasing the fenced lease lets the next process acquire a new generation.
    store.release_lease(token)
    acquired = _run_child(_LEASE_CHILD, str(database), BUSINESS_DATE, "second-tick")
    assert acquired.returncode == 3, acquired.stderr
    assert "LEASED" in acquired.stdout


_CLAIM_STAGE_CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
from app.services.daily_audit_store import DailyAuditStore, LeaseToken

store = DailyAuditStore(sys.argv[2])
token = LeaseToken(int(sys.argv[4]), sys.argv[5], sys.argv[6], int(sys.argv[7]))
claimed = store.claim_stage_work(
    token, int(sys.argv[3]), max_attempts=8, max_elapsed_seconds=600
)
if claimed is None:
    print("NONE")
    raise SystemExit(0)
print("CLAIMED")
raise SystemExit(3)
"""


def test_stage_work_claim_is_unique_across_processes(tmp_path):
    store, token, work_ids = _seed_store(tmp_path)
    work_id = work_ids[0]
    database = str(tmp_path / "state.sqlite3")
    first = _spawn_child(
        _CLAIM_STAGE_CHILD,
        database,
        str(work_id),
        str(token.run_id),
        token.business_date,
        token.owner,
        str(token.generation),
    )
    try:
        assert first.stdout is not None
        line = first.stdout.readline().strip()
        assert line == "CLAIMED", (line, first.stderr.read() if first.stderr else "")
        second = _run_child(
            _CLAIM_STAGE_CHILD,
            database,
            str(work_id),
            str(token.run_id),
            token.business_date,
            token.owner,
            str(token.generation),
        )
        assert second.returncode == 0, second.stderr
        assert "NONE" in second.stdout, "a CLAIMED row must not be claimable twice"
    finally:
        first.terminate()
        first.wait(timeout=30)
    recovered = store.recover_claimed_stage_work(token)
    assert recovered == 1
    assert store.get_stage_work(work_id)["state"] == "RETRYABLE_FAILED"


_STAGE_CLAIM_THEN_SLEEP = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from app.services.daily_audit_store import DailyAuditStore, LeaseToken

store = DailyAuditStore(sys.argv[2])
token = LeaseToken(int(sys.argv[4]), sys.argv[5], sys.argv[6], int(sys.argv[7]))
claimed = store.claim_stage_work(
    token, int(sys.argv[3]), max_attempts=8, max_elapsed_seconds=600
)
if claimed is None:
    print("NONE")
    raise SystemExit(0)
print("CLAIMED", flush=True)
time.sleep(120)
"""


def test_killed_process_leaves_durable_stage_claim_recoverable(tmp_path):
    store, token, work_ids = _seed_store(tmp_path)
    work_id = work_ids[0]
    child = _spawn_child(
        _STAGE_CLAIM_THEN_SLEEP,
        str(tmp_path / "state.sqlite3"),
        str(work_id),
        str(token.run_id),
        token.business_date,
        token.owner,
        str(token.generation),
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "CLAIMED"
        row = store.get_stage_work(work_id)
        assert row["state"] == "CLAIMED" and int(row["attempts"]) == 1
    finally:
        child.terminate()
        child.wait(timeout=30)

    # The killed process never completed the row: the durable attempt evidence
    # survives, the claim is recoverable, and a retry consumes exactly one more
    # attempt instead of being silently duplicated or reset.
    killed_row = store.get_stage_work(work_id)
    assert killed_row["state"] == "CLAIMED"
    assert int(killed_row["attempts"]) == 1
    assert store.recover_claimed_stage_work(token) == 1
    recovered = store.get_stage_work(work_id)
    assert recovered["state"] == "RETRYABLE_FAILED"
    assert int(recovered["attempts"]) == 1
    assert "interrupted before completion" in (recovered["error_text"] or "")
    reclaimed = store.claim_stage_work(
        token, work_id, max_attempts=8, max_elapsed_seconds=600
    )
    assert reclaimed is not None and int(reclaimed["attempts"]) == 2
    store.complete_stage_work(token, work_id, {"match_result": "SAME"})
    assert store.get_stage_work(work_id)["state"] == "SUCCESS"


_BREAKER_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from datetime import datetime
from pathlib import Path
from app.services import model_execution_gate as gate

run_dir = Path(sys.argv[2])
action = sys.argv[3]
now = datetime.fromisoformat(sys.argv[4])
breaker = gate.ModelRateLimitBreaker(run_dir=run_dir, model_name="loopback-fake-model", now=now)
if action == "open":
    breaker.record_rate_limited(retry_after_seconds=float(sys.argv[5]))
    print("OPENED")
    raise SystemExit(0)
decision = breaker.evaluate()
print(json.dumps({"allowed": decision.allowed, "probe": decision.probe, "state": decision.state}))
raise SystemExit(0)
"""


def test_429_backoff_and_single_probe_across_processes(tmp_path):
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True, exist_ok=True)
    started = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    opened = _run_child(
        _BREAKER_CHILD, str(run_dir), "open", started.isoformat(), "60"
    )
    assert opened.returncode == 0, opened.stderr
    breaker_path = _breaker(run_dir).path
    persisted = json.loads(breaker_path.read_text(encoding="utf-8"))
    assert persisted["state"] == "open"

    during_backoff = _run_child(
        _BREAKER_CHILD,
        str(run_dir),
        "evaluate",
        (started + timedelta(seconds=30)).isoformat(),
        "60",
    )
    assert during_backoff.returncode == 0, during_backoff.stderr
    assert json.loads(during_backoff.stdout.strip().splitlines()[-1])["allowed"] is False

    after_backoff = _run_child(
        _BREAKER_CHILD,
        str(run_dir),
        "evaluate",
        (started + timedelta(seconds=400)).isoformat(),
        "60",
    )
    assert after_backoff.returncode == 0, after_backoff.stderr
    probe = json.loads(after_backoff.stdout.strip().splitlines()[-1])
    assert probe["allowed"] is True and probe["probe"] is True

    competing = _run_child(
        _BREAKER_CHILD,
        str(run_dir),
        "evaluate",
        (started + timedelta(seconds=401)).isoformat(),
        "60",
    )
    assert competing.returncode == 0, competing.stderr
    assert json.loads(competing.stdout.strip().splitlines()[-1])["allowed"] is False


def test_corrupt_breaker_file_does_not_block_model_calls(tmp_path):
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True, exist_ok=True)
    breaker = _breaker(run_dir)
    breaker.path.write_bytes(b'{"state": "open", "open_until": ')  # truncated JSON
    assert breaker.evaluate().allowed is True  # advisory fail-open, documented

    breaker.record_rate_limited(retry_after_seconds=60)
    persisted = json.loads(breaker.path.read_text(encoding="utf-8"))
    assert persisted["state"] == "open"
    assert _breaker(run_dir).evaluate().allowed is False


# ---------------------------------------------------------------------------
# Process killed mid model call: claim/audit state consistent, no duplicate call
# ---------------------------------------------------------------------------


class _BlockingProvider:
    """Loopback provider that blocks the first request until the test releases it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests = 0
        self.request_seen = threading.Event()
        self.release = threading.Event()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self):  # noqa: N802 - stdlib naming
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                with provider.lock:
                    provider.requests += 1
                provider.request_seen.set()
                provider.release.wait(timeout=60)
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "\u662f\u5426\u540c\u6b3e": "\u662f\u540c\u6b3e",
                                            "\u539f\u56e0": "ok",
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):  # silence
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d/v1/chat/completions" % self.server.server_address[1]

    def __enter__(self) -> "_BlockingProvider":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


_KILLED_MODEL_CALL = r"""
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate
from app.services.title_match_model_adapter import (
    TitleMatchModelRequest,
    call_title_match_model_batch,
)

run_dir = Path(sys.argv[2])
gate.reset_gate_for_tests()
with gate.model_scope(
    source="killed-child",
    business_date="2026-12-10",
    batch_key="kill-batch",
    row_count=1,
    run_dir=run_dir,
    model_name="loopback-fake-model",
):
    print("READY", flush=True)
    request = TitleMatchModelRequest(
        query_str="query-0",
        sku_name="sku-0",
        policy_version="attributes_binary_v1",
    )
    call_title_match_model_batch([request], timeout_seconds=120.0)
print("DONE", flush=True)
"""


def test_process_killed_mid_call_recovers_without_duplicate_request(tmp_path):
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    env = {
        "TITLE_MATCH_MODEL_API_KEY": _SYNTHETIC_KEY,
        "TITLE_MATCH_MODEL_NAME": "loopback-fake-model",
        "TITLE_MATCH_MODEL_TIMEOUT": "120",
        "TITLE_MATCH_MODEL_MAX_ATTEMPTS": "1",
    }
    with _BlockingProvider() as provider:
        env["TITLE_MATCH_MODEL_BASE_URL"] = provider.base_url
        child = _spawn_child(_KILLED_MODEL_CALL, str(run_dir), extra_env=env)
        try:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "READY"
            assert provider.request_seen.wait(timeout=60), "child never issued the HTTP call"
            with provider.lock:
                assert provider.requests == 1
        finally:
            child.terminate()
            child.wait(timeout=30)
            provider.release.set()

    scope = _scope(run_dir, "kill-batch")
    claim_path = gate._batch_claim_path(scope)
    assert claim_path is not None and claim_path.is_file(), "the durable claim must survive the kill"
    claim = json.loads(claim_path.read_text(encoding="utf-8"))
    assert claim["pid"] == child.pid
    audit_path = run_dir / gate_module.MODEL_AUDIT_FILENAME
    if audit_path.is_file():
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)  # a killed process cannot leave a partial line

    # A restarted entry refuses the abandoned batch: no duplicate Provider call.
    with pytest.raises(gate_module.DuplicateModelBatch):
        gate.claim_batch(scope)

    # Restart recovery: once the durable claim is provably stale, it is
    # reclaimed exactly once (and the killed child's claim evidence is intact).
    claim["claimed_monotonic"] = time.time() - gate_module.MODEL_BATCH_CLAIM_STALE_SECONDS - 60.0
    claim_path.write_text(json.dumps(claim) + "\n", encoding="utf-8")
    gate.claim_batch(scope)
    assert json.loads(claim_path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    gate.release_batch(scope)
    assert not claim_path.exists()


# ---------------------------------------------------------------------------
# Single-process concurrency
# ---------------------------------------------------------------------------


def test_concurrent_duplicate_claims_have_exactly_one_winner(tmp_path):
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    scope = _scope(run_dir, "thread-race-batch")
    outcomes: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def attempt() -> None:
        start.wait(timeout=30)
        try:
            gate.claim_batch(scope)
            result = "claimed"
        except gate_module.DuplicateModelBatch:
            result = "duplicate"
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(outcomes) == ["claimed"] + ["duplicate"] * 7
    gate.release_batch(scope)


def test_concurrent_audit_appends_are_complete_json_lines(tmp_path):
    from app.services import model_execution_gate as gate_module

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    scope = _scope(run_dir, None)

    def write(index: int) -> None:
        gate.write_call_audit(
            scope=scope,
            outcome="ok",
            http_status=200,
            duration_ms=float(index),
            retry_after_seconds=None,
            probe=False,
        )

    threads = [threading.Thread(target=write, args=(index,)) for index in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    lines = [
        line
        for line in (run_dir / gate_module.MODEL_AUDIT_FILENAME)
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(lines) == 32
    for line in lines:
        record = json.loads(line)
        assert record["kind"] == "model_call"
        assert record["outcome"] == "ok"
