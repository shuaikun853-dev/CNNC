"""Issue #55 closeout: audit JSONL must never be written unlocked.

The previous round serialized ``model_call_audit.jsonl`` appends with a
cross-process ``ProcessLock`` and waited up to 10 s, but on timeout it fell back
to the old unlocked append.  Two processes could then interleave/lose lines
again, and a wedged lock could block the model path for up to 10 s per record.

The closeout contract implemented here:

* normal case: the same JSONL path/format, one cross-process lock cycle per
  record, no per-record fsync;
* lock timeout/unavailability: never touch the shared JSONL, write one complete
  JSON line to a process-unique spill file instead, record the degradation
  explicitly, and let a later recovery append it under the lock;
* a killed process leaves its spill file behind (the OS releases the owner
  lock), so recovery can still merge it;
* the model business call keeps working because the audit path never raises.

These tests use real child processes.  Run::

    E:\\Python314\\python.exe -B -m pytest tests/test_issue55_audit_spill.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

BUSINESS_DATE = "2026-12-11"
MODEL_NAME = "audit-spill-fake-model"
SYNTHETIC_KEY = "audit-spill-test-key-not-real"

_SCRUBBED_ENV = (
    "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY",
    "TITLE_MATCH_MODEL_MAX_CONCURRENCY",
    "CNNC_MODEL_RUNTIME_ROOT",
    "CNNC_MODEL_GATE_ROOT",
    "TITLE_MATCH_MODEL_BASE_URL",
    "TITLE_MATCH_MODEL_NAME",
    "TITLE_MATCH_MODEL_API_KEY",
)


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in _SCRUBBED_ENV:
        env.pop(key, None)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(PROJECT_ROOT) + (os.pathsep + existing if existing else "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def _spawn(script: str, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(PROJECT_ROOT), *args],
        cwd=PROJECT_ROOT,
        env=_child_env(extra_env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_line(child: subprocess.Popen[str], expected: str, timeout: float = 60.0) -> None:
    assert child.stdout is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = child.stdout.readline()
        if line.strip() == expected:
            return
        if not line:
            break
    raise AssertionError("child did not emit %r" % expected)


def _terminate(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        child.kill()
        child.wait(timeout=30)


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _spill_dir(audit_path: Path) -> Path:
    from app.services import model_execution_gate as gate

    return gate._audit_spill_dir(audit_path)


_AUDIT_LOCK_HOLDER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services.daily_audit_store import ProcessLock

lock = ProcessLock(Path(sys.argv[2]))
lock.acquire()
print("HELD", flush=True)
time.sleep(120)
"""

#: Child writes audit records with a deliberately short lock timeout, then
#: stays alive so the parent can kill it and inspect the spill file.
_AUDIT_SPILL_CHILD = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate

gate.AUDIT_APPEND_LOCK_TIMEOUT_SECONDS = float(sys.argv[4])
run_dir = Path(sys.argv[2])
tag = sys.argv[3]
count = int(sys.argv[5])
gate.reset_gate_for_tests()
writer = gate.get_gate()
scope = gate.ModelScope(
    source=tag,
    business_date="2026-12-11",
    run_dir=run_dir,
    model_name="audit-spill-fake-model",
)
for index in range(count):
    writer.write_call_audit(
        scope=scope,
        outcome="ok",
        http_status=200,
        duration_ms=float(index),
        retry_after_seconds=None,
        probe=False,
    )
print("WROTE", flush=True)
time.sleep(120)
"""


class _AuditProvider:
    """Loopback Provider double: one successful binary SAME response."""

    latency_seconds = 0.05

    def __init__(self) -> None:
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - stdlib naming
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                time.sleep(provider.latency_seconds)
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {"是否同款": "是同款", "原因": "ok"},
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d/v1/chat/completions" % self.server.server_address[1]

    def __enter__(self) -> "_AuditProvider":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()


class _LockHolder:
    def __init__(self, audit_path: Path) -> None:
        from app.services import model_execution_gate as gate

        self.lock_path = gate._audit_append_lock_path(audit_path)
        self.child = _spawn(_AUDIT_LOCK_HOLDER, str(self.lock_path))

    def __enter__(self) -> "_LockHolder":
        _wait_line(self.child, "HELD")
        return self

    def __exit__(self, *_exc) -> None:
        _terminate(self.child)


# ---------------------------------------------------------------------------
# Normal path
# ---------------------------------------------------------------------------


def test_normal_appends_keep_path_format_and_never_spill(tmp_path):
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    gate.reset_gate_for_tests()
    writer = gate.get_gate()
    scope = gate.ModelScope(
        source="normal-writer",
        business_date=BUSINESS_DATE,
        run_dir=run_dir,
        model_name=MODEL_NAME,
    )
    for index in range(3):
        writer.write_call_audit(
            scope=scope,
            outcome="ok",
            http_status=200,
            duration_ms=float(index),
            retry_after_seconds=None,
            probe=False,
        )
    records = _jsonl(audit_path)
    assert [record["duration_ms"] for record in records] == [0.0, 1.0, 2.0]
    assert all("audit_spill" not in record for record in records)
    assert not _spill_dir(audit_path).exists() or not list(
        _spill_dir(audit_path).glob("*.jsonl")
    )


# ---------------------------------------------------------------------------
# Timeout / unavailable lock: never write the shared file unlocked
# ---------------------------------------------------------------------------


def test_lock_timeout_spills_and_never_touches_shared_jsonl(tmp_path, monkeypatch, capsys):
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    monkeypatch.setattr(gate, "AUDIT_APPEND_LOCK_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(gate, "AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS", 0.0)

    with _LockHolder(audit_path):
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        scope = gate.ModelScope(
            source="timeout-writer",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name=MODEL_NAME,
        )
        started = time.monotonic()
        writer.write_call_audit(
            scope=scope,
            outcome="ok",
            http_status=200,
            duration_ms=7.0,
            retry_after_seconds=None,
            probe=False,
        )
        elapsed = time.monotonic() - started

    assert elapsed >= 0.35
    assert _jsonl(audit_path) == [], "timeout must not write the shared JSONL unlocked"
    spills = list(_spill_dir(audit_path).glob("*.jsonl"))
    assert len(spills) == 1, spills
    records = _jsonl(spills[0])
    assert len(records) == 1
    record = records[0]
    assert record["source"] == "timeout-writer"
    assert record["audit_spill"] is True
    assert record["audit_spill_reason"] == "lock_timeout"
    assert "model_gate_audit_spill" in capsys.readouterr().err


def test_degraded_cooldown_prevents_repeated_lock_stalls(tmp_path, monkeypatch):
    """After one timeout, later records spill immediately instead of re-waiting."""
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    monkeypatch.setattr(gate, "AUDIT_APPEND_LOCK_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(gate, "AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS", 30.0)
    with _LockHolder(audit_path):
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        scope = gate.ModelScope(
            source="cooldown-writer",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name=MODEL_NAME,
        )
        first = time.monotonic()
        writer.write_call_audit(
            scope=scope,
            outcome="ok",
            http_status=200,
            duration_ms=1.0,
            retry_after_seconds=None,
            probe=False,
        )
        first_elapsed = time.monotonic() - first
        second = time.monotonic()
        writer.write_call_audit(
            scope=scope,
            outcome="ok",
            http_status=200,
            duration_ms=2.0,
            retry_after_seconds=None,
            probe=False,
        )
        second_elapsed = time.monotonic() - second
    assert first_elapsed >= 0.35
    assert second_elapsed < 0.35, "degraded cooldown did not avoid a repeated stall"
    assert _jsonl(audit_path) == []
    spills = list(_spill_dir(audit_path).glob("*.jsonl"))
    assert len(spills) == 1, spills
    records = _jsonl(spills[0])
    assert [record["duration_ms"] for record in records] == [1.0, 2.0]
    assert {record["audit_spill_reason"] for record in records} == {
        "lock_timeout",
        "degraded_cooldown",
    }


def test_model_call_does_not_wait_ten_seconds_for_a_wedged_audit_lock(
    tmp_path, monkeypatch
):
    """A wedged audit lock must cost a short wait, not a 10 s business stall.

    The shared JSONL is still never written without its lock: after the short
    bounded wait the record goes to this process's spill file, which recovery
    merges once the lock is released.
    """
    from app.services import model_execution_gate as gate
    from app.services.title_match_model_adapter import (
        TitleMatchModelRequest,
        call_title_match_model_batch,
    )

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    with _AuditProvider() as provider:
        monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", SYNTHETIC_KEY)
        monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", provider.base_url)
        monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", MODEL_NAME)
        monkeypatch.setenv("TITLE_MATCH_MODEL_TIMEOUT", "30")
        monkeypatch.setattr(gate, "AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS", 0.0)
        with _LockHolder(audit_path):
            gate.reset_gate_for_tests()
            started = time.monotonic()
            with gate.model_scope(
                source="wedged-lock-model-call",
                business_date=BUSINESS_DATE,
                run_dir=run_dir,
                model_name=MODEL_NAME,
            ):
                result = call_title_match_model_batch(
                    [
                        TitleMatchModelRequest(
                            query_str="query-wedged-lock",
                            sku_name="sku-wedged-lock",
                            policy_version="attributes_binary_v1",
                        )
                    ],
                    timeout_seconds=30.0,
                )[0]
            elapsed = time.monotonic() - started

    assert result.match_result == "SAME"
    assert elapsed < 2.0, (
        "the audit lock must not block the model path for the old 10 s wait"
    )
    assert elapsed >= 0.2, "the bounded wait must still give normal contention a chance"
    assert _jsonl(audit_path) == []
    spills = list(_spill_dir(audit_path).glob("*.jsonl"))
    assert len(spills) == 1, spills
    assert len(_jsonl(spills[0])) == 1

    # Lock released: recovery must merge the spill into the normal JSONL.
    recovered = gate.recover_spilled_audit(audit_path)
    assert recovered["recovered_records"] == 1, recovered
    records = _jsonl(audit_path)
    assert len(records) == 1
    assert records[0]["source"] == "wedged-lock-model-call"
    assert records[0]["kind"] == "model_call"
    assert not list(_spill_dir(audit_path).glob("*.jsonl"))


def test_killed_process_spill_survives_and_is_recoverable(tmp_path, monkeypatch):
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    with _LockHolder(audit_path):
        child = _spawn(
            _AUDIT_SPILL_CHILD,
            str(run_dir),
            "killed-writer",
            "0.3",
            "3",
        )
        try:
            _wait_line(child, "WROTE", timeout=60.0)
            spills = list(_spill_dir(audit_path).glob("*.jsonl"))
            assert len(spills) == 1, spills
            assert len(_jsonl(spills[0])) == 3
        finally:
            _terminate(child)
        assert _jsonl(audit_path) == []

    recovered = gate.recover_spilled_audit(audit_path)
    assert recovered["recovered_records"] == 3, recovered
    records = _jsonl(audit_path)
    assert len(records) == 3
    assert {record["source"] for record in records} == {"killed-writer"}
    assert all(record["audit_spill"] is True for record in records)


def test_two_processes_use_distinct_spill_files_and_all_lines_survive(tmp_path):
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    children = []
    with _LockHolder(audit_path):
        try:
            children = [
                _spawn(
                    _AUDIT_SPILL_CHILD,
                    str(run_dir),
                    f"spill-{index}",
                    "0.3",
                    "2",
                )
                for index in range(2)
            ]
            for child in children:
                _wait_line(child, "WROTE", timeout=60.0)
            spills = list(_spill_dir(audit_path).glob("*.jsonl"))
            assert len(spills) == 2, spills
            assert sum(len(_jsonl(spill)) for spill in spills) == 4
        finally:
            for child in children:
                _terminate(child)
        assert _jsonl(audit_path) == []

    recovered = gate.recover_spilled_audit(audit_path)
    assert recovered["recovered_records"] == 4, recovered
    records = _jsonl(audit_path)
    assert len(records) == 4
    assert {record["source"] for record in records} == {"spill-0", "spill-1"}
    assert all(isinstance(record, dict) for record in records)


def test_recovery_preserves_spill_when_read_fails(tmp_path):
    """An unreadable spill must be kept and reported, never treated as empty."""
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    spill_dir = _spill_dir(audit_path)
    spill_dir.mkdir(parents=True)
    broken = spill_dir / "broken.jsonl"
    broken.mkdir()
    owner_path = broken.with_name(broken.name + ".owner.lock")
    owner_path.write_text("", encoding="utf-8")

    recovered = gate.recover_spilled_audit(audit_path)
    assert recovered["read_failed_files"] == 1, recovered
    assert recovered["recovered_records"] == 0, recovered
    assert broken.is_dir(), "an unreadable spill must not be deleted"
    assert recovered["remaining_files"] >= 1


def test_recovery_skips_a_live_spill_writer(tmp_path):
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    holder = _LockHolder(audit_path)
    holder.__enter__()
    child = None
    try:
        child = _spawn(
            _AUDIT_SPILL_CHILD,
            str(run_dir),
            "live-writer",
            "0.3",
            "1",
        )
        _wait_line(child, "WROTE", timeout=60.0)
        # Release the shared lock but leave the spill writer alive: recovery
        # must skip the file because its owner lock is still held.
        holder.__exit__(None, None, None)
        recovered = gate.recover_spilled_audit(audit_path)
        assert recovered["recovered_records"] == 0, recovered
        assert recovered["skipped_live_files"] >= 1, recovered
        assert _jsonl(audit_path) == []
    finally:
        if child is not None:
            _terminate(child)
        holder.__exit__(None, None, None)
    recovered = gate.recover_spilled_audit(audit_path)
    assert recovered["recovered_records"] == 1
    assert len(_jsonl(audit_path)) == 1

def test_model_scope_exit_recovers_a_crash_left_spill(tmp_path):
    """A finished model run must not leave recoverable records stranded.

    The scope's best-effort recovery uses a short bounded wait, skips a live
    writer, and merges a dead writer's spill before the command returns.
    """
    from app.services import model_execution_gate as gate

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate.MODEL_AUDIT_FILENAME
    spill_dir = audit_path.with_name(audit_path.name + gate.AUDIT_SPILL_DIRNAME_SUFFIX)
    spill_dir.mkdir()
    spill = spill_dir / "spill_999_deadbeef_1.jsonl"
    spill.write_text(
        json.dumps(
            {"kind": "model_call", "source": "crashed-writer", "outcome": "ok"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    # A released owner marker (file exists, OS lock free) is a dead writer.
    owner = spill.with_name(spill.name + ".owner.lock")
    owner.write_text("", encoding="utf-8")

    gate.reset_gate_for_tests()
    with gate.model_scope(
        source="scope-exit-recovery",
        business_date=BUSINESS_DATE,
        run_dir=run_dir,
    ):
        pass

    records = _jsonl(audit_path)
    assert len(records) == 1, records
    assert records[0]["source"] == "crashed-writer"
    assert not list(spill_dir.glob("*.jsonl")), list(spill_dir.iterdir())
