"""QUOTA-RACE-01: Windows sharing-conflict reliability for provider_quota.json.

Baseline ``e31894c`` reproduced the race two ways in an isolated E: workspace:

* four reader processes plus one atomic replacer: readers saw ``[Errno 13]
  Permission denied`` and the writer saw ``[WinError 5]`` from ``os.replace``;
* the exact pytest node ``test_explicit_gate_root_unifies_independent_runtime_roots``
  failed inside a child with ``ProviderQuotaStateError: cannot read the shared
  Provider quota document ...: Permission denied``.

The tests below inject the same transient OS errors deterministically and also
exercise the real Windows multi-process path.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

MODEL_NAME = "quota-io-reliability-fake-model"
PROVIDER = "https://provider-quota-io.invalid/v1/chat/completions"
_SCRUBBED_ENV = (
    "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY",
    "TITLE_MATCH_MODEL_MAX_CONCURRENCY",
    "TITLE_MATCH_MODEL_CONCURRENCY",
    "CNNC_MODEL_RUNTIME_ROOT",
    "CNNC_MODEL_GATE_ROOT",
    "CNNC_MODEL_PROVIDER_ACCOUNT_LABEL",
    "TITLE_MATCH_MODEL_BASE_URL",
    "TITLE_MATCH_MODEL_NAME",
    "TITLE_MATCH_MODEL_API_KEY",
)


def _provider_env() -> dict[str, str]:
    return {
        "TITLE_MATCH_MODEL_BASE_URL": PROVIDER,
        "TITLE_MATCH_MODEL_NAME": MODEL_NAME,
    }


def _payload(identity: dict, generation: int = 1, quota: int = 2) -> dict:
    now = "2026-12-17T00:00:00+00:00"
    return {
        "schema_version": 1,
        "provider_scope": dict(identity),
        "quota": quota,
        "generation": generation,
        "created_at": now,
        "updated_at": now,
        "updated_by_pid": 0,
        "source": "quota-io-reliability-test",
    }


@pytest.fixture
def gate(monkeypatch):
    from app.services import model_execution_gate as module

    for key in _SCRUBBED_ENV:
        monkeypatch.delenv(key, raising=False)
    for key, value in _provider_env().items():
        monkeypatch.setenv(key, value)
    module.reset_gate_for_tests()
    try:
        yield module
    finally:
        module.reset_gate_for_tests()


def _valid_document(path: Path, gate) -> dict:
    document = _payload(gate.provider_scope_identity())
    path.write_text(json.dumps(document), encoding="utf-8")
    return document


# ---------------------------------------------------------------------------
# Controlled fault injection: retry classification and bounds
# ---------------------------------------------------------------------------


def test_reader_retries_transient_permission_error_then_succeeds(tmp_path, monkeypatch, gate):
    path = tmp_path / "provider_quota.json"
    _valid_document(path, gate)
    original = Path.read_text
    calls = {"count": 0, "remaining": 3}

    def flaky(self, *args, **kwargs):
        if Path(self) == path:
            calls["count"] += 1
            if calls["remaining"] > 0:
                calls["remaining"] -= 1
                raise PermissionError(13, "simulated Windows sharing conflict", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky)
    state = gate._read_provider_quota_state(path, gate.provider_scope_identity())
    assert state is not None and state["quota"] == 2 and state["generation"] == 1
    assert calls["count"] == 4


def test_reader_persistent_permission_error_is_bounded_and_fails_closed(
    tmp_path, monkeypatch, gate
):
    path = tmp_path / "provider_quota.json"
    _valid_document(path, gate)
    original = Path.read_text
    calls = {"count": 0}

    def denied(self, *args, **kwargs):
        if Path(self) == path:
            calls["count"] += 1
            raise PermissionError(13, "simulated persistent access denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied)
    monkeypatch.setattr(
        gate, "MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS", 0.05, raising=False
    )
    started = time.monotonic()
    with pytest.raises(gate.ProviderQuotaStateError) as excinfo:
        gate._read_provider_quota_state(path, gate.provider_scope_identity())
    elapsed = time.monotonic() - started
    assert isinstance(excinfo.value.__cause__, PermissionError)
    assert calls["count"] >= 2, "a transient permission error must be retried"
    assert elapsed < 1.0, "the retry budget must bound a permanent denial"


def test_reader_non_transient_io_error_is_not_retried(tmp_path, monkeypatch, gate):
    path = tmp_path / "provider_quota.json"
    _valid_document(path, gate)
    original = Path.read_text
    calls = {"count": 0}

    def io_error(self, *args, **kwargs):
        if Path(self) == path:
            calls["count"] += 1
            raise OSError(errno.EIO, "simulated permanent I/O error", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", io_error)
    with pytest.raises(gate.ProviderQuotaStateError) as excinfo:
        gate._read_provider_quota_state(path, gate.provider_scope_identity())
    assert isinstance(excinfo.value.__cause__, OSError)
    assert calls["count"] == 1


@pytest.mark.parametrize(
    "kind, fragment",
    [
        ("invalid-json", "not valid JSON"),
        ("invalid-utf8", "not valid"),
        ("wrong-scope", "different Provider scope"),
        ("quota-zero", "must be an integer"),
        ("quota-bool", "must be an integer"),
        ("quota-too-high", "must be an integer"),
        ("schema", "unsupported Provider quota schema"),
        ("generation", "positive integer"),
        ("no-scope", "no provider_scope"),
    ],
)
def test_malformed_shared_document_is_never_treated_as_uninitialised(
    tmp_path, gate, kind, fragment
):
    path = tmp_path / "provider_quota.json"
    identity = gate.provider_scope_identity()
    document = _payload(identity)
    if kind == "invalid-json":
        path.write_text("{not valid json", encoding="utf-8")
    elif kind == "invalid-utf8":
        path.write_bytes(b"\xff\xfe\x00\x01")
    elif kind == "wrong-scope":
        document["provider_scope"] = {**document["provider_scope"], "model": "another-model"}
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "quota-zero":
        document["quota"] = 0
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "quota-bool":
        document["quota"] = True
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "quota-too-high":
        document["quota"] = 257
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "schema":
        document["schema_version"] = 99
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "generation":
        document["generation"] = 0
        path.write_text(json.dumps(document), encoding="utf-8")
    elif kind == "no-scope":
        document.pop("provider_scope")
        path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(gate.ProviderQuotaStateError) as excinfo:
        state = gate._read_provider_quota_state(path, identity)
        assert state is not None, "a malformed authority document must never mean uninitialised"
    assert fragment in str(excinfo.value), str(excinfo.value)


def test_missing_document_still_means_uninitialised(tmp_path, gate):
    path = tmp_path / "provider_quota.json"
    assert gate._read_provider_quota_state(path, gate.provider_scope_identity()) is None
    assert not path.exists()


def test_writer_retries_transient_replace_conflict_then_succeeds(tmp_path, monkeypatch, gate):
    destination = tmp_path / "provider_quota.json"
    identity = gate.provider_scope_identity()
    _valid_document(destination, gate)
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst, *args, **kwargs):
        if os.path.normcase(str(dst)) == os.path.normcase(str(destination)):
            calls["count"] += 1
            if calls["count"] <= 2:
                raise PermissionError(5, "simulated Windows replace conflict", str(dst))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", flaky_replace)
    gate._write_provider_quota_state(destination, _payload(identity, generation=2))
    assert calls["count"] == 3
    written = json.loads(destination.read_text(encoding="utf-8"))
    assert written["generation"] == 2 and written["quota"] == 2
    assert list(tmp_path.glob("*.tmp")) == []


def test_writer_retry_budget_exhaustion_fails_closed_and_keeps_old_document(
    tmp_path, monkeypatch, gate
):
    destination = tmp_path / "provider_quota.json"
    identity = gate.provider_scope_identity()
    old_document = _valid_document(destination, gate)
    old_raw = destination.read_text(encoding="utf-8")
    monkeypatch.setattr(
        gate, "MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS", 0.05, raising=False
    )
    calls = {"count": 0}

    def always_denied(src, dst, *args, **kwargs):
        calls["count"] += 1
        raise PermissionError(5, "simulated persistent replace denial", str(dst))

    monkeypatch.setattr(os, "replace", always_denied)
    started = time.monotonic()
    with pytest.raises(gate.ProviderQuotaUnavailable) as excinfo:
        gate._write_provider_quota_state(destination, _payload(identity, generation=2))
    elapsed = time.monotonic() - started
    assert isinstance(excinfo.value.__cause__, PermissionError)
    assert calls["count"] >= 2, "a transient replace conflict must be retried"
    assert elapsed < 1.0, "the retry budget must bound a permanent denial"
    assert destination.read_text(encoding="utf-8") == old_raw
    assert json.loads(old_raw) == old_document
    assert list(tmp_path.glob("*.tmp")) == []


def test_writer_non_transient_error_is_not_retried(tmp_path, monkeypatch, gate):
    destination = tmp_path / "provider_quota.json"
    identity = gate.provider_scope_identity()
    _valid_document(destination, gate)
    old_raw = destination.read_text(encoding="utf-8")
    calls = {"count": 0}

    def io_error(src, dst, *args, **kwargs):
        calls["count"] += 1
        raise OSError(errno.EIO, "simulated permanent I/O failure", str(dst))

    monkeypatch.setattr(os, "replace", io_error)
    with pytest.raises(gate.ProviderQuotaUnavailable):
        gate._write_provider_quota_state(destination, _payload(identity, generation=2))
    assert calls["count"] == 1
    assert destination.read_text(encoding="utf-8") == old_raw


def test_temp_cleanup_failure_does_not_mask_the_original_write_error(
    tmp_path, monkeypatch, gate
):
    destination = tmp_path / "provider_quota.json"
    identity = gate.provider_scope_identity()
    _valid_document(destination, gate)
    monkeypatch.setattr(
        gate, "MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS", 0.05, raising=False
    )

    def always_denied(src, dst, *args, **kwargs):
        raise PermissionError(5, "simulated replace denial", str(dst))

    original_unlink = Path.unlink
    cleanup_calls = {"count": 0}

    def failing_unlink(self, *args, **kwargs):
        if self.name.endswith(".tmp") and self.parent == destination.parent:
            cleanup_calls["count"] += 1
            raise PermissionError(13, "simulated temp cleanup permission error", str(self))
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(os, "replace", always_denied)
    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with pytest.raises(gate.ProviderQuotaUnavailable) as excinfo:
        gate._write_provider_quota_state(destination, _payload(identity, generation=2))
    assert not isinstance(excinfo.value, PermissionError)
    assert isinstance(excinfo.value.__cause__, PermissionError)
    assert "cannot write the shared Provider quota document" in str(excinfo.value)
    assert cleanup_calls["count"] >= 1


def test_retry_backoff_is_bounded_and_starts_small(gate):
    assert hasattr(gate, "_quota_io_retry_delay"), "retry backoff helper is missing"
    delays = [gate._quota_io_retry_delay(attempt) for attempt in range(1, 12)]
    assert all(delay > 0 for delay in delays)
    assert delays[0] < delays[1] < delays[2]
    assert max(delays) <= gate.MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_SECONDS
    assert gate.MODEL_PROVIDER_QUOTA_IO_RETRY_MAX_SECONDS < gate.MODEL_PROVIDER_QUOTA_IO_RETRY_BUDGET_SECONDS


# ---------------------------------------------------------------------------
# Real Windows multi-process reader/replacer stress
# ---------------------------------------------------------------------------

_MULTIPROCESS_CHILD = r"""
import json, sys, time
from pathlib import Path

repo, mode, path_text, seconds_text = sys.argv[1:5]
sys.path.insert(0, repo)
from app.services import model_execution_gate as gate

path = Path(path_text)
identity = gate.provider_scope_identity()
deadline = time.monotonic() + float(seconds_text)

if mode == "writer":
    writes = 0
    errors = 0
    first_error = ""
    generation = 1
    while time.monotonic() < deadline:
        generation += 1
        now = "2026-12-17T00:00:00+00:00"
        payload = {
            "schema_version": gate.MODEL_PROVIDER_QUOTA_SCHEMA_VERSION,
            "provider_scope": dict(identity),
            "quota": 2,
            "generation": generation,
            "created_at": now,
            "updated_at": now,
            "updated_by_pid": 0,
            "source": "multiprocess-race-regression",
        }
        try:
            gate._write_provider_quota_state(path, payload)
            writes += 1
        except BaseException as exc:
            errors += 1
            if not first_error:
                first_error = type(exc).__name__ + ": " + str(exc)[:400]
        time.sleep(0.001)
    print(json.dumps({"mode": mode, "writes": writes, "errors": errors, "first_error": first_error}), flush=True)
else:
    reads = 0
    errors = 0
    first_error = ""
    generations = set()
    while time.monotonic() < deadline:
        reads += 1
        try:
            state = gate._read_provider_quota_state(path, identity)
            if state is None:
                raise AssertionError("reader observed an uninitialised document")
            if int(state["quota"]) != 2 or int(state["generation"]) < 1:
                raise AssertionError("reader observed an invalid authority state")
            generations.add(int(state["generation"]))
        except BaseException as exc:
            errors += 1
            if not first_error:
                first_error = type(exc).__name__ + ": " + str(exc)[:400]
        time.sleep(0.0005)
    print(json.dumps({"mode": mode, "reads": reads, "errors": errors, "first_error": first_error, "generations": len(generations)}), flush=True)
"""


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _SCRUBBED_ENV:
        env.pop(key, None)
    env.update(_provider_env())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _spawn_race_child(mode: str, path: Path, seconds: float) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-c",
            _MULTIPROCESS_CHILD,
            str(PROJECT_ROOT),
            mode,
            str(path),
            str(seconds),
        ],
        cwd=PROJECT_ROOT,
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _collect_race_child(child: subprocess.Popen[str]) -> dict:
    try:
        stdout, stderr = child.communicate(timeout=45)
    except subprocess.TimeoutExpired:
        child.kill()
        stdout, stderr = child.communicate()
        raise AssertionError("race child timed out; stdout=%r stderr=%r" % (stdout, stderr))
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert child.returncode == 0 and lines, "race child failed; stdout=%r stderr=%r" % (
        stdout,
        stderr,
    )
    return json.loads(lines[-1])


def test_real_multiprocess_readers_and_atomic_replacer_never_fail(tmp_path, gate):
    document_path = tmp_path / "shared" / "provider_quota.json"
    identity = gate.provider_scope_identity()
    gate._write_provider_quota_state(document_path, _payload(identity, generation=1))

    readers = [_spawn_race_child("reader", document_path, 2.2) for _ in range(3)]
    writer = _spawn_race_child("writer", document_path, 1.6)
    reader_results = [_collect_race_child(child) for child in readers]
    writer_result = _collect_race_child(writer)

    assert writer_result["writes"] > 0, writer_result
    assert writer_result["errors"] == 0, writer_result
    for result in reader_results:
        assert result["errors"] == 0, result
        assert result["reads"] > 0, result
    assert sum(result["generations"] for result in reader_results) >= 2
    final = json.loads(document_path.read_text(encoding="utf-8"))
    assert final["quota"] == 2 and final["generation"] >= 2


_ADMISSION_UPDATE_CHILD = r"""
import json, sys, time
from pathlib import Path

repo, run_dir_text, seconds_text = sys.argv[1:4]
sys.path.insert(0, repo)
from app.services import model_execution_gate as gate

run_dir = Path(run_dir_text)
gate.reset_gate_for_tests()
writer = gate.get_gate()
scope_for_path = gate.ModelScope(
    source="update-race-admission",
    business_date="2026-12-11",
    run_dir=run_dir,
    model_name="quota-io-reliability-fake-model",
)
document_path = gate.provider_quota_config_path(scope_for_path)
deadline = time.monotonic() + float(seconds_text)
admitted = 0
timeouts = 0
errors = 0
first_error = ""
max_quota_seen = 0
print("READY", flush=True)
with gate.model_scope(
    source="update-race-admission",
    business_date="2026-12-11",
    run_dir=run_dir,
    model_name="quota-io-reliability-fake-model",
):
    while time.monotonic() < deadline:
        try:
            ticket = writer.begin_call(timeout=1.5)
            admitted += 1
            try:
                state = gate._read_provider_quota_state(
                    document_path,
                    gate.provider_scope_identity(),
                )
                if state is not None:
                    max_quota_seen = max(max_quota_seen, int(state["quota"]))
            except BaseException:
                pass
            writer.end_call(ticket, outcome="ok", http_status=200)
        except gate.ModelSlotTimeout:
            timeouts += 1
        except BaseException as exc:
            errors += 1
            if not first_error:
                first_error = type(exc).__name__ + ": " + str(exc)[:400]
        time.sleep(0.02)
print(json.dumps({
    "admitted": admitted,
    "timeouts": timeouts,
    "errors": errors,
    "first_error": first_error,
    "max_quota_seen": max_quota_seen,
}), flush=True)
"""


def test_real_multiprocess_quota_update_and_admissions_do_not_false_fail(
    tmp_path, monkeypatch, gate
):
    """An admin update racing real admissions must not surface the I/O race.

    The admission child adopts whatever authority document exists (no explicit
    local quota), so a successful update is allowed to change its pool without
    a ProviderQuotaMismatch.  Update attempts that see a held slot raise
    ProviderQuotaUpdateBusy by design; the test treats only that busy refusal
    as retryable and requires the admission child to see no quota state or
    availability error.
    """
    root = tmp_path / "runtime"
    run_dir = root / "2026-12-11"
    identity = gate.provider_scope_identity()
    env = _provider_env()
    gate.set_provider_quota(2, runtime_root=root, environ=env)
    changes: list[tuple[int, int]] = []
    change_at: list[float] = []

    child_env = _child_env()
    child = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-c",
            _ADMISSION_UPDATE_CHILD,
            str(PROJECT_ROOT),
            str(run_dir),
            "4.0",
        ],
        cwd=PROJECT_ROOT,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "READY"
        started = time.monotonic()
        deadline = time.monotonic() + 8.0
        next_quota = 3
        while time.monotonic() < deadline and len(changes) < 4:
            try:
                payload = gate.set_provider_quota(
                    next_quota, runtime_root=root, environ=env, wait_seconds=0.5
                )
            except gate.ProviderQuotaUpdateBusy:
                time.sleep(0.002)
                continue
            changes.append((int(payload["quota"]), int(payload["generation"])))
            change_at.append(round(time.monotonic() - started, 3))
            next_quota = 2 if next_quota == 3 else 3
            # Leave a short observation window so the admission child actually
            # runs against the new quota before the next update; otherwise all
            # four toggles can complete inside one child sleep and the test
            # cannot observe the changed authority.
            if len(changes) < 4:
                time.sleep(0.12)
        result = _collect_race_child(child)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
    assert changes, "no quota update completed while admissions were running"
    assert [quota for quota, _generation in changes] == [
        3 if index % 2 == 0 else 2 for index in range(len(changes))
    ], changes
    assert all(generation >= 2 for _quota, generation in changes), changes
    assert result["admitted"] > 0, result
    assert result["errors"] == 0, result
    assert result["max_quota_seen"] >= 3, (result, changes, change_at)
    final = json.loads(
        (root / "_model_gate" / gate._provider_scope_slug(identity) / "provider_quota.json")
        .read_text(encoding="utf-8")
    )
    assert (final["quota"], final["generation"]) == changes[-1]


def test_unremovable_stale_marker_fails_closed_instead_of_spinning(
    tmp_path, monkeypatch, gate
):
    root = tmp_path / "runtime"
    run_dir = root / "2026-12-11"
    monkeypatch.setenv("CNNC_MODEL_RUNTIME_ROOT", str(root))
    monkeypatch.setenv("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", "2")
    gate.reset_gate_for_tests()
    writer = gate.get_gate()
    scope = gate.ModelScope(
        source="marker-unremovable",
        business_date="2026-12-11",
        run_dir=run_dir,
        model_name=MODEL_NAME,
    )
    slot_dir = gate._model_gate_slot_dir(scope)
    slot_dir.mkdir(parents=True, exist_ok=True)
    gate._write_provider_quota_state(
        slot_dir / "provider_quota.json",
        _payload(gate.provider_scope_identity(), generation=1),
    )
    marker = gate._provider_quota_marker_path(slot_dir)
    marker.write_text('{"schema_version": 1}\n', encoding="utf-8")
    original_unlink = Path.unlink

    def denied(self, *args, **kwargs):
        if Path(self) == marker:
            raise PermissionError(13, "simulated unremovable stale marker", str(self))
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied)
    started = time.monotonic()
    with gate.model_scope(
        source="marker-unremovable",
        business_date="2026-12-11",
        run_dir=run_dir,
        model_name=MODEL_NAME,
    ):
        with pytest.raises(gate.ProviderQuotaUnavailable):
            writer.begin_call(timeout=0.5)
    assert time.monotonic() - started < 0.5
