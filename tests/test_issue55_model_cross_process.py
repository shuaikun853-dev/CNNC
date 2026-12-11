"""Issue #55 final acceptance round: REAL multi-process MODEL gate contracts.

The acceptance review found two gaps that only a real multi-process test can
prove (thread-level tests cannot):

1. ``ModelExecutionGate`` admission was process-local (``threading.Condition`` +
   ``_active``).  Two different Python entries (scheduled incremental tick,
   one-shot STEP_1 file entry, ``recover-model``, ...) each got their own
   concurrency allowance, so the same Provider could see the sum of both.
2. ``model_call_audit.jsonl`` was appended under a per-process thread lock
   only.  Two processes falling back to the same runtime root (``_infer_scope``
   does exactly that) could interleave/lose lines on Windows.

Every test here uses real child Python processes.  The fake Provider is a
loopback HTTP server; no real Provider, SaaS, Zhaoshang, production database or
production runtime path is touched.  Run from the worktree root (TEMP/TMP must
point to a writable non-system drive on the production host)::

    E:\\Python314\\python.exe -B -m pytest tests/test_issue55_model_cross_process.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

BUSINESS_DATE = "2026-12-11"
_SYNTHETIC_KEY = "issue55-cross-process-test-not-a-real-key"
_MODEL_NAME = "cross-process-fake-model"

#: Host environment keys that must never leak into a test child process.
_SCRUBBED_ENV = (
    "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY",
    "CNNC_MODEL_RUNTIME_ROOT",
    "CNNC_MODEL_GATE_ROOT",
    "CNNC_MODEL_PROVIDER_ACCOUNT_LABEL",
    "TITLE_MATCH_MODEL_MAX_CONCURRENCY",
    "TITLE_MATCH_MODEL_CONCURRENCY",
)


# ---------------------------------------------------------------------------
# Child-process helpers
# ---------------------------------------------------------------------------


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


def _spawn_child(
    script: str,
    *args: str,
    extra_env: dict[str, str] | None = None,
    stdin: bool = False,
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(PROJECT_ROOT), *args],
        cwd=PROJECT_ROOT,
        env=_child_env(extra_env),
        stdin=subprocess.PIPE if stdin else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_child(
    script: str,
    *args: str,
    extra_env: dict[str, str] | None = None,
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", script, str(PROJECT_ROOT), *args],
        cwd=PROJECT_ROOT,
        env=_child_env(extra_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Problem 1: cross-process audit JSONL append
# ---------------------------------------------------------------------------

#: Child writes ``count`` audit records through the real gate audit writer.
_AUDIT_APPEND_CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate

run_dir = Path(sys.argv[2])
count = int(sys.argv[3])
tag = sys.argv[4]
gate.reset_gate_for_tests()
scope = gate.ModelScope(
    source=tag,
    business_date="2026-12-11",
    batch_key=tag + "-batch",
    row_count=1,
    run_dir=run_dir,
    model_name="cross-process-audit-model",
)
writer = gate.get_gate()
for index in range(count):
    writer.write_call_audit(
        scope=scope,
        outcome="ok",
        http_status=200,
        duration_ms=float(index),
        retry_after_seconds=None,
        probe=False,
    )
print("DONE", flush=True)
"""


def test_two_processes_append_complete_jsonl(tmp_path):
    """Two real processes writing the same audit file must lose nothing.

    On Windows an ``O_APPEND`` text write is not atomic across separate file
    handles; without a cross-process lock two processes can both seek to the
    same EOF and one line silently disappears or interleaves.  The test proves
    every line is independently parseable, the total count is exact, and the
    PID/source attribution is correct.
    """
    from app.services import model_execution_gate as gate_module

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    # 400 lines per process is the smallest volume that reliably reproduced the
    # Windows cross-process append loss on the production host (4-76 lost or
    # interleaved lines in 5/5 pre-fix runs).
    per_process = 400
    tags = ("child-a", "child-b")
    children = [
        _spawn_child(_AUDIT_APPEND_CHILD, str(run_dir), str(per_process), tag)
        for tag in tags
    ]
    try:
        for child in children:
            stdout, stderr = child.communicate(timeout=180)
            assert child.returncode == 0, (stdout, stderr)
            assert "DONE" in stdout
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=30)

    # The 0.5 s audit wait can legitimately spill under a stalled holder; merge
    # any crash-free leftovers before asserting the exact total.  Recovery does
    # not weaken the claim: every record must still be present exactly once.
    gate_module.recover_spilled_audit(run_dir / gate_module.MODEL_AUDIT_FILENAME)
    records = _read_jsonl(run_dir / gate_module.MODEL_AUDIT_FILENAME)
    assert len(records) == per_process * len(children), (
        "cross-process audit append lost/duplicated lines: %d != %d"
        % (len(records), per_process * len(children))
    )
    assert Counter(record["source"] for record in records) == {tag: per_process for tag in tags}
    child_pids = {child.pid for child in children}
    assert {record["pid"] for record in records} == child_pids
    for tag in tags:
        assert sorted(
            record["duration_ms"] for record in records if record["source"] == tag
        ) == [float(index) for index in range(per_process)]


#: Child holds the cross-process audit append lock without writing.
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


def test_audit_append_waits_for_a_cross_process_holder(tmp_path):
    """Normal lock contention must be waited out, not silently dropped."""
    from app.services import model_execution_gate as gate_module

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate_module.MODEL_AUDIT_FILENAME
    lock_path = gate_module._audit_append_lock_path(audit_path)
    holder = _spawn_child(_AUDIT_LOCK_HOLDER, str(lock_path))
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "HELD"
        gate_module.reset_gate_for_tests()
        gate = gate_module.get_gate()
        scope = gate_module.ModelScope(
            source="waiting-writer",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name="cross-process-audit-model",
        )
        started = time.monotonic()
        writer = threading.Thread(
            target=lambda: gate.write_call_audit(
                scope=scope,
                outcome="ok",
                http_status=200,
                duration_ms=1.0,
                retry_after_seconds=None,
                probe=False,
            )
        )
        writer.start()
        time.sleep(0.35)
        assert writer.is_alive(), "a contended append must wait for the holder, not write past it"
        holder.terminate()
        holder.wait(timeout=30)
        writer.join(timeout=10)
        elapsed = time.monotonic() - started
    finally:
        if holder.poll() is None:
            holder.terminate()
            holder.wait(timeout=30)
    assert not writer.is_alive()
    assert elapsed >= 0.35
    records = _read_jsonl(audit_path)
    assert len(records) == 1
    assert records[0]["source"] == "waiting-writer"


def test_killed_audit_lock_holder_does_not_block_later_appends(tmp_path):
    """A crashed process must not permanently occupy the append lock."""
    from app.services import model_execution_gate as gate_module

    run_dir = tmp_path / "runtime" / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    audit_path = run_dir / gate_module.MODEL_AUDIT_FILENAME
    lock_path = gate_module._audit_append_lock_path(audit_path)
    holder = _spawn_child(_AUDIT_LOCK_HOLDER, str(lock_path))
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "HELD"
    finally:
        holder.terminate()
        holder.wait(timeout=30)

    gate_module.reset_gate_for_tests()
    gate = gate_module.get_gate()
    scope = gate_module.ModelScope(
        source="after-crash",
        business_date=BUSINESS_DATE,
        run_dir=run_dir,
        model_name="cross-process-audit-model",
    )
    started = time.monotonic()
    gate.write_call_audit(
        scope=scope,
        outcome="ok",
        http_status=200,
        duration_ms=1.0,
        retry_after_seconds=None,
        probe=False,
    )
    assert time.monotonic() - started < 5.0
    records = _read_jsonl(audit_path)
    assert [record["source"] for record in records] == ["after-crash"]


# ---------------------------------------------------------------------------
# Problem 2: cross-process model concurrency admission
# ---------------------------------------------------------------------------


class _LatencyProvider:
    """Loopback Provider double that records the true concurrent in-flight peak."""

    def __init__(self, latency_seconds: float) -> None:
        self.latency = latency_seconds
        self.lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.calls = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - stdlib naming
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                with provider.lock:
                    provider.inflight += 1
                    provider.calls += 1
                    provider.max_inflight = max(provider.max_inflight, provider.inflight)
                try:
                    time.sleep(provider.latency)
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
                finally:
                    with provider.lock:
                        provider.inflight -= 1

            def log_message(self, *_args) -> None:  # silence
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d/v1/chat/completions" % self.server.server_address[1]

    def __enter__(self) -> "_LatencyProvider":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()


_HTTP_MODEL_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from app.services import model_execution_gate as gate
from app.services.title_match_model_adapter import (
    TitleMatchModelRequest,
    call_title_match_model_batch,
)

run_dir = Path(sys.argv[2])
calls = int(sys.argv[3])
tag = sys.argv[4]
gate.reset_gate_for_tests()

def one(index):
    request = TitleMatchModelRequest(
        query_str="query-%s-%d" % (tag, index),
        sku_name="sku-%s-%d" % (tag, index),
        policy_version="attributes_binary_v1",
    )
    with gate.model_scope(
        source=tag,
        business_date="2026-12-11",
        batch_key=None,
        row_count=1,
        run_dir=run_dir,
        model_name="cross-process-fake-model",
    ):
        result = call_title_match_model_batch([request], timeout_seconds=60.0)[0]
    return result.match_result

# Cross-process start barrier: the parent releases both children together so the
# concurrency peak cannot be hidden by skewed interpreter startup time.
print("READY", flush=True)
sys.stdin.readline()
with ThreadPoolExecutor(max_workers=calls) as pool:
    results = list(pool.map(one, range(calls)))
print("RESULTS " + json.dumps(results), flush=True)
"""


def test_model_concurrency_is_bounded_across_two_processes(tmp_path):
    """Two processes must share one Provider-wide bound, not double it.

    Each child is configured with ``TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY=2``
    (the deployment-wide Provider contract knob) and runs 3 concurrent calls.
    Without cross-process admission the Provider observes up to 4 in-flight
    calls; the shared bound must keep the observed peak at 2 while still
    allowing real parallelism (not a single global mutex).
    """
    from app.services import model_execution_gate as gate_module

    coordination_root = tmp_path / "model-coordination"
    per_process = 3
    with _LatencyProvider(latency_seconds=0.4) as provider:
        shared_env = {
            "TITLE_MATCH_MODEL_API_KEY": _SYNTHETIC_KEY,
            "TITLE_MATCH_MODEL_BASE_URL": provider.base_url,
            "TITLE_MATCH_MODEL_NAME": _MODEL_NAME,
            "TITLE_MATCH_MODEL_TIMEOUT": "60",
            "TITLE_MATCH_MODEL_MAX_ATTEMPTS": "1",
            "TITLE_MATCH_MODEL_MAX_ELAPSED_SECONDS": "120",
            "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY": "2",
            "CNNC_MODEL_RUNTIME_ROOT": str(coordination_root),
        }
        # Both children share one deployment root (the scheduler exports this
        # same root to every model entry), so they resolve the same
        # Provider-scoped admission-slot registry.
        shared_run_dir = coordination_root / BUSINESS_DATE
        children = [
            _spawn_child(
                _HTTP_MODEL_CHILD,
                str(shared_run_dir),
                str(per_process),
                tag,
                extra_env=shared_env,
                stdin=True,
            )
            for tag in ("process-a", "process-b")
        ]
        try:
            for child in children:
                assert child.stdout is not None
                assert child.stdout.readline().strip() == "READY"
                assert child.stdin is not None
            for child in children:
                child.stdin.write("go\n")
                child.stdin.flush()
            outputs = []
            for child in children:
                stdout, stderr = child.communicate(timeout=180)
                assert child.returncode == 0, (stdout, stderr)
                outputs.append(stdout)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=30)

    results = []
    for stdout in outputs:
        line = [line for line in stdout.splitlines() if line.startswith("RESULTS ")][-1]
        results.extend(json.loads(line[len("RESULTS "):]))
    assert results == ["SAME"] * (per_process * len(children))
    assert provider.calls == per_process * len(children)
    assert provider.max_inflight <= 2, (
        "two entries exceeded the shared Provider concurrency bound: observed %d"
        % provider.max_inflight
    )
    assert provider.max_inflight >= 2, (
        "the shared bound must still admit real parallelism, observed %d"
        % provider.max_inflight
    )
    # The slot leases must be released after both processes exit.
    gate_module.reset_gate_for_tests()


#: Child acquires one global model slot and then sleeps until killed.
_SLOT_HOLDER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate

run_dir = Path(sys.argv[2])
gate.reset_gate_for_tests()
with gate.model_scope(
    source="slot-holder",
    business_date="2026-12-11",
    batch_key=None,
    row_count=1,
    run_dir=run_dir,
    model_name="cross-process-fake-model",
):
    ticket = gate.get_gate().begin_call(timeout=10.0)
    print("HELD", flush=True)
    time.sleep(120)
"""


def test_global_slot_is_shared_across_processes_and_released_on_kill(tmp_path, monkeypatch):
    """Cross-process admission + crash recovery, without any HTTP call.

    Two child processes each hold one of the two shared slots.  A third
    ``begin_call`` in this process must time out even though this process's own
    local allowance is free; that is the exact cross-process gap.  After both
    children are killed, the OS-released slots must be immediately usable
    (a crashed process must not leak its lease).
    """
    from app.services import model_execution_gate as gate_module

    coordination_root = tmp_path / "model-coordination"
    shared_env = {
        "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY": "2",
        "CNNC_MODEL_RUNTIME_ROOT": str(coordination_root),
    }
    run_dir = coordination_root / BUSINESS_DATE
    run_dir.mkdir(parents=True)
    children = [
        _spawn_child(_SLOT_HOLDER, str(run_dir), extra_env=shared_env) for _ in range(2)
    ]
    try:
        for child in children:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "HELD"

        monkeypatch.setenv("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", "2")
        monkeypatch.setenv("CNNC_MODEL_RUNTIME_ROOT", str(coordination_root))
        gate_module.reset_gate_for_tests()
        gate = gate_module.get_gate()
        with pytest.raises(gate_module.ModelSlotTimeout):
            with gate_module.model_scope(
                source="third-entry",
                business_date=BUSINESS_DATE,
                run_dir=run_dir,
                model_name="cross-process-fake-model",
            ):
                gate.begin_call(timeout=1.0)
    finally:
        for child in children:
            child.terminate()
            child.wait(timeout=30)

    started = time.monotonic()
    try:
        with gate_module.model_scope(
            source="after-crash",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name="cross-process-fake-model",
        ):
            ticket = gate.begin_call(timeout=5.0)
            try:
                assert time.monotonic() - started < 5.0
            finally:
                gate.end_call(ticket, outcome="ok", http_status=200)
            # Slots are reusable afterwards: sequential calls must not leak a lease.
            for _ in range(20):
                ticket = gate.begin_call(timeout=5.0)
                gate.end_call(ticket, outcome="ok", http_status=200)
    finally:
        gate_module.reset_gate_for_tests()
