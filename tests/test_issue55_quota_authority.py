"""Issue #55 closeout: one authoritative Provider quota across processes.

The previous round added cross-process *slot* leases but each process sized the
slot registry from its own ``TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY``.  Two
processes configured 2 and 4 therefore each scanned their own ceiling and could
hold 2 + 2 = 4 Provider calls at once.  These tests use real child Python
processes and prove the shared authority, the fail-closed mismatch path, the
crash-release path, the update rule, and the Provider scoping boundary.

No real Provider, SaaS, Zhaoshang, production database or production runtime
path is touched: children only construct the gate and hold slot leases.  Run::

    E:\\Python314\\python.exe -B -m pytest tests/test_issue55_quota_authority.py -q
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

BUSINESS_DATE = "2026-12-11"
MODEL_NAME = "quota-authority-fake-model"
PROVIDER_A = "https://provider-a.invalid/v1/chat/completions"
PROVIDER_B = "https://provider-b.invalid/v1/chat/completions"
#: Must never be persisted into the shared quota document.
SYNTHETIC_KEY = "quota-authority-test-secret-never-persist"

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


def _spawn(script: str, *args: str, extra_env: dict[str, str]) -> subprocess.Popen[str]:
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(PROJECT_ROOT), *args],
        cwd=PROJECT_ROOT,
        env=_child_env(extra_env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert child.stdin is not None and child.stdout is not None
    return child


def _read_json_result(child: subprocess.Popen[str], timeout: float = 60.0) -> dict:
    """Read one result line without hanging the CI job on a wedged child."""
    assert child.stdout is not None
    lines: queue.Queue[str] = queue.Queue()

    def _reader() -> None:
        lines.put(child.stdout.readline())

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    reader.join(timeout=timeout)
    if reader.is_alive():
        _kill(child)
        raise AssertionError("child produced no result within %.1fs" % timeout)
    line = lines.get_nowait() if not lines.empty() else ""
    if not line:
        stderr = ""
        if child.stderr is not None:
            try:
                stderr = child.stderr.read()
            except OSError:
                stderr = ""
        raise AssertionError("child produced no result line; stderr=%r" % stderr)
    return json.loads(line)


def _release(child: subprocess.Popen[str]) -> None:
    assert child.stdin is not None
    try:
        child.stdin.close()
    except OSError:
        pass
    child.wait(timeout=60)


def _kill(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        child.kill()
    child.wait(timeout=30)


def _provider_env(base_url: str = PROVIDER_A) -> dict[str, str]:
    return {
        "TITLE_MATCH_MODEL_API_KEY": SYNTHETIC_KEY,
        "TITLE_MATCH_MODEL_BASE_URL": base_url,
        "TITLE_MATCH_MODEL_NAME": MODEL_NAME,
    }


#: Child acquires ``want`` shared slots then reports how many it got and waits.
#: ``mode=barrier`` makes every child start its admission at the same instant.
_SLOT_HOLD_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate

run_dir = Path(sys.argv[2])
tag = sys.argv[3]
want = int(sys.argv[4])
timeout = float(sys.argv[5])
mode = sys.argv[6] if len(sys.argv) > 6 else "wait"
gate.reset_gate_for_tests()
writer = gate.get_gate()
if mode == "barrier":
    print("READY", flush=True)
    sys.stdin.readline()
tickets = []
error = None
with gate.model_scope(
    source=tag,
    business_date="2026-12-11",
    batch_key=None,
    row_count=1,
    run_dir=run_dir,
    model_name="quota-authority-fake-model",
):
    for _ in range(want):
        try:
            tickets.append(writer.begin_call(timeout=timeout))
        except BaseException as exc:
            error = type(exc).__name__ + ": " + str(exc)
            break
    print(json.dumps({"held": len(tickets), "error": error}), flush=True)
    sys.stdin.readline()
    for ticket in tickets:
        writer.end_call(ticket, outcome="ok", http_status=200)
"""


def _quota_env(
    quota: int,
    root: Path,
    *,
    provider: str = PROVIDER_A,
    gate_root: Path | None = None,
) -> dict[str, str]:
    env = _provider_env(provider)
    env["TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY"] = str(quota)
    env["CNNC_MODEL_RUNTIME_ROOT"] = str(root)
    if gate_root is not None:
        env["CNNC_MODEL_GATE_ROOT"] = str(gate_root)
    return env


def _slot_scope(run_dir: Path):
    from app.services.model_execution_gate import ModelScope

    return ModelScope(
        source="quota-path-probe",
        business_date=BUSINESS_DATE,
        run_dir=run_dir,
        model_name=MODEL_NAME,
    )


def _config_path(run_dir: Path, *, provider: str = PROVIDER_A) -> Path:
    from app.services import model_execution_gate as gate

    return gate.provider_quota_config_path(
        _slot_scope(run_dir), environ=_provider_env(provider)
    )


# ---------------------------------------------------------------------------
# Shared quota authority
# ---------------------------------------------------------------------------


def test_two_processes_with_quota_two_share_exactly_two_slots(tmp_path):
    """A=2 and B=2 may together hold at most two Provider slots."""
    root = tmp_path / "runtime"
    run_dirs = [root / "2026-12-11", root / "2026-12-12"]
    children = [
        _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            f"quota-two-{index}",
            "1",
            "5.0",
            "barrier",
            extra_env=_quota_env(2, root),
        )
        for index, run_dir in enumerate(run_dirs)
    ]
    third = None
    try:
        for child in children:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "READY"
        for child in children:
            assert child.stdin is not None
            child.stdin.write("go\n")
            child.stdin.flush()
        results = [_read_json_result(child) for child in children]
        # Both processes must get one slot: this is a shared pool, not a mutex.
        assert [result["held"] for result in results] == [1, 1], results
        assert all(result["error"] is None for result in results), results

        # With both slots held, a third process must time out rather than
        # creating a third slot from its own quota claim.
        third = _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dirs[0]),
            "third-process",
            "1",
            "1.0",
            extra_env=_quota_env(2, root),
        )
        third_result = _read_json_result(third)
    finally:
        for child in children:
            _release(child)
        if third is not None:
            _release(third)
    assert third_result["held"] == 0
    assert third_result["error"] and "ModelSlotTimeout" in third_result["error"], third_result


def test_higher_local_quota_is_rejected_when_shared_quota_is_lower(tmp_path):
    """A=2 (authority), B=4 must fail closed instead of scanning four slots."""
    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    holder = _spawn(
        _SLOT_HOLD_CHILD,
        str(run_dir),
        "authority-two",
        "1",
        "5.0",
        extra_env=_quota_env(2, root),
    )
    intruder = None
    try:
        assert _read_json_result(holder)["held"] == 1
        intruder = _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            "intruder-four",
            "1",
            "5.0",
            extra_env=_quota_env(4, root),
        )
        result = _read_json_result(intruder)
    finally:
        _release(holder)
        if intruder is not None:
            _release(intruder)
    assert result["held"] == 0
    assert result["error"] and "ProviderQuotaMismatch" in result["error"], result


def test_lower_local_quota_is_rejected_when_shared_quota_is_higher(tmp_path):
    """The reverse mismatch is also a configuration error, not a silent clamp."""
    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    holder = _spawn(
        _SLOT_HOLD_CHILD,
        str(run_dir),
        "authority-four",
        "1",
        "5.0",
        extra_env=_quota_env(4, root),
    )
    intruder = None
    try:
        assert _read_json_result(holder)["held"] == 1
        intruder = _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            "intruder-two",
            "1",
            "5.0",
            extra_env=_quota_env(2, root),
        )
        result = _read_json_result(intruder)
    finally:
        _release(holder)
        if intruder is not None:
            _release(intruder)
    assert result["held"] == 0
    assert result["error"] and "ProviderQuotaMismatch" in result["error"], result


def test_simultaneous_start_creates_one_quota_document(tmp_path):
    """Two processes racing to initialise must converge on one quota document."""
    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    children = [
        _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            f"racing-{index}",
            "2",
            "5.0",
            "barrier",
            extra_env=_quota_env(2, root),
        )
        for index in range(2)
    ]
    try:
        for child in children:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "READY"
        for child in children:
            assert child.stdin is not None
            child.stdin.write("go\n")
            child.stdin.flush()
        results = [_read_json_result(child) for child in children]
    finally:
        for child in children:
            _release(child)
    assert sum(result["held"] for result in results) == 2, results
    for result in results:
        assert result["error"] is None or "ModelSlotTimeout" in result["error"], result
    config_path = _config_path(run_dir)
    assert config_path.is_file()
    document = json.loads(config_path.read_text(encoding="utf-8"))
    assert document["quota"] == 2
    assert document["generation"] == 1
    assert document["provider_scope"]["base_url"].startswith("https://provider-a.invalid")
    serialized = config_path.read_text(encoding="utf-8")
    assert SYNTHETIC_KEY not in serialized
    for forbidden in ("api_key", "API_KEY", "cookie", "token"):
        assert forbidden not in serialized.lower()


def test_simultaneous_different_quotas_have_exactly_one_winner(tmp_path):
    """Concurrent 2 and 4 cannot both create a quota; the loser fails closed."""
    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    children = [
        _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            "race-two",
            "1",
            "5.0",
            "barrier",
            extra_env=_quota_env(2, root),
        ),
        _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            "race-four",
            "1",
            "5.0",
            "barrier",
            extra_env=_quota_env(4, root),
        ),
    ]
    try:
        for child in children:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "READY"
        for child in children:
            assert child.stdin is not None
            child.stdin.write("go\n")
            child.stdin.flush()
        results = [_read_json_result(child) for child in children]
    finally:
        for child in children:
            _release(child)
    winners = [result for result in results if result["error"] is None]
    losers = [result for result in results if result["error"] is not None]
    assert len(winners) == 1, results
    assert len(losers) == 1, results
    assert "ProviderQuotaMismatch" in losers[0]["error"], results
    document = json.loads(_config_path(run_dir).read_text(encoding="utf-8"))
    assert document["quota"] in (2, 4)
    assert document["generation"] >= 1


def test_crashed_slot_holder_does_not_leak_a_slot(tmp_path):
    """A killed holder's OS lease is released; the same quota is reusable."""
    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    child = _spawn(
        _SLOT_HOLD_CHILD,
        str(run_dir),
        "crash-holder",
        "2",
        "5.0",
        extra_env=_quota_env(2, root),
    )
    try:
        assert _read_json_result(child)["held"] == 2
    finally:
        _kill(child)

    from app.services import model_execution_gate as gate

    for key, value in _quota_env(2, root).items():
        os.environ[key] = value
    try:
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        scope = _slot_scope(run_dir)
        started = time.monotonic()
        for _ in range(2):
            ticket = writer.begin_call(timeout=5.0)
            writer.end_call(ticket, outcome="ok", http_status=200)
        assert time.monotonic() - started < 5.0
    finally:
        for key in _quota_env(2, root):
            os.environ.pop(key, None)
        gate.reset_gate_for_tests()


#: Child holds the quota control lock and then sleeps until killed.
_CONTROL_LOCK_HOLDER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from app.services import model_execution_gate as gate
from app.services.daily_audit_store import ProcessLock

run_dir = Path(sys.argv[2])
gate.reset_gate_for_tests()
scope = gate.ModelScope(
    source="control-holder",
    business_date="2026-12-11",
    run_dir=run_dir,
    model_name="quota-authority-fake-model",
)
slot_dir = gate._model_gate_slot_dir(scope)
slot_dir.mkdir(parents=True, exist_ok=True)
lock = ProcessLock(slot_dir / gate.MODEL_PROVIDER_QUOTA_LOCK_FILENAME)
lock.acquire()
print("HELD", flush=True)
time.sleep(120)
"""


def _wait_stdout_line(child: subprocess.Popen[str], expected: str, timeout: float = 60.0) -> None:
    assert child.stdout is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = child.stdout.readline()
        if line.strip() == expected:
            return
        if not line:
            break
    raise AssertionError("child did not emit %r" % expected)


def test_crashed_control_lock_holder_does_not_lock_the_pool(tmp_path):
    """A dead initialiser must not prevent the next process from initialising."""
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    env = _quota_env(2, root)
    for key, value in env.items():
        os.environ[key] = value
    gate.reset_gate_for_tests()
    writer = gate.get_gate()
    child = _spawn(_CONTROL_LOCK_HOLDER, str(run_dir), extra_env=env)
    thread: threading.Thread | None = None
    result: dict[str, object] = {}
    try:
        _wait_stdout_line(child, "HELD")
        assert _config_path(run_dir).exists() is False

        def _call() -> None:
            try:
                with gate.model_scope(
                    source="control-waiter",
                    business_date=BUSINESS_DATE,
                    run_dir=run_dir,
                    model_name=MODEL_NAME,
                ):
                    result["ticket"] = writer.begin_call(timeout=10.0)
            except BaseException as exc:  # pragma: no cover - reported by assertion
                result["error"] = exc

        thread = threading.Thread(target=_call)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive(), "the control lock must make initialisation wait"
    finally:
        _kill(child)
    assert thread is not None
    thread.join(timeout=15)
    try:
        assert not thread.is_alive()
        assert "error" not in result, result
        ticket = result["ticket"]
        writer.end_call(ticket, outcome="ok", http_status=200)
        assert _config_path(run_dir).is_file()
    finally:
        for key in env:
            os.environ.pop(key, None)
        gate.reset_gate_for_tests()


def test_stale_quota_marker_does_not_lock_the_pool(tmp_path):
    """A marker left by a crashed updater is cleared by the next admission."""
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    for key, value in _quota_env(2, root).items():
        os.environ[key] = value
    try:
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        scope = _slot_scope(run_dir)
        with gate.model_scope(
            source="marker-init",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name=MODEL_NAME,
        ):
            ticket = writer.begin_call(timeout=5.0)
            writer.end_call(ticket, outcome="ok", http_status=200)
        slot_dir = gate._model_gate_slot_dir(scope)
        marker = gate._provider_quota_marker_path(slot_dir)
        marker.write_text('{"schema_version": 1}\n', encoding="utf-8")
        with gate.model_scope(
            source="marker-recovery",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name=MODEL_NAME,
        ):
            ticket = writer.begin_call(timeout=5.0)
            writer.end_call(ticket, outcome="ok", http_status=200)
        assert not marker.exists()
    finally:
        for key in _quota_env(2, root):
            os.environ.pop(key, None)
        gate.reset_gate_for_tests()


def test_different_providers_do_not_share_the_same_pool(tmp_path):
    """Provider A quota 1 must not consume Provider B's quota 2."""
    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    provider_a = _spawn(
        _SLOT_HOLD_CHILD,
        str(run_dir),
        "provider-a",
        "1",
        "5.0",
        extra_env=_quota_env(1, root, provider=PROVIDER_A),
    )
    provider_b = None
    try:
        assert _read_json_result(provider_a)["held"] == 1
        provider_b = _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            "provider-b",
            "2",
            "5.0",
            extra_env=_quota_env(2, root, provider=PROVIDER_B),
        )
        result = _read_json_result(provider_b)
    finally:
        _release(provider_a)
        if provider_b is not None:
            _release(provider_b)
    assert result["held"] == 2, result
    assert _config_path(run_dir).is_file()
    documents = list((run_dir.parent / "_model_gate").glob("*/provider_quota.json"))
    assert len(documents) == 2, documents


# ---------------------------------------------------------------------------
# Runtime-root authority
# ---------------------------------------------------------------------------


def test_conflicting_runtime_root_and_scope_root_fail_closed(tmp_path):
    """An entry whose run dir is under a different runtime root must not split."""
    env_root = tmp_path / "runtime-env"
    scope_root = tmp_path / "runtime-scope"
    run_dir = scope_root / BUSINESS_DATE
    child = _spawn(
        _SLOT_HOLD_CHILD,
        str(run_dir),
        "root-conflict",
        "1",
        "5.0",
        extra_env=_quota_env(2, env_root),
    )
    try:
        result = _read_json_result(child)
    finally:
        _release(child)
    assert result["held"] == 0
    assert result["error"] and "ModelGate" in result["error"], result


def test_explicit_gate_root_unifies_independent_runtime_roots(tmp_path):
    """One explicit coordination root lets separate deployment roots agree."""
    root_a = tmp_path / "runtime-a"
    root_b = tmp_path / "runtime-b"
    shared = tmp_path / "shared-gate"
    children = [
        _spawn(
            _SLOT_HOLD_CHILD,
            str(root_a / BUSINESS_DATE),
            "root-a",
            "2",
            "1.0",
            extra_env=_quota_env(2, root_a, gate_root=shared),
        ),
        _spawn(
            _SLOT_HOLD_CHILD,
            str(root_b / BUSINESS_DATE),
            "root-b",
            "2",
            "1.0",
            extra_env=_quota_env(2, root_b, gate_root=shared),
        ),
    ]
    try:
        results = [_read_json_result(child) for child in children]
    finally:
        for child in children:
            _release(child)
    assert sum(result["held"] for result in results) == 2, results
    for result in results:
        assert result["error"] is None or "ModelSlotTimeout" in result["error"], result
    assert (shared / "_model_gate").is_dir()
    documents = list((shared / "_model_gate").glob("*/provider_quota.json"))
    assert len(documents) == 1, documents


def test_business_dates_share_one_pool(tmp_path):
    """Different business dates under one deployment root must share slots."""
    root = tmp_path / "runtime"
    run_dirs = [root / "2026-12-11", root / "2026-12-12", root / "2026-12-13"]
    children = [
        _spawn(
            _SLOT_HOLD_CHILD,
            str(run_dir),
            f"date-{index}",
            "1",
            "1.0",
            extra_env=_quota_env(2, root),
        )
        for index, run_dir in enumerate(run_dirs)
    ]
    try:
        results = [_read_json_result(child) for child in children]
    finally:
        for child in children:
            _release(child)
    assert sum(result["held"] for result in results) == 2, results
    for result in results:
        assert result["error"] is None or "ModelSlotTimeout" in result["error"], result


def test_production_entry_roots_are_identical(tmp_path, monkeypatch):
    """The real tick/file/API entry patterns resolve one deployment root."""
    from app.services import model_execution_gate as gate
    from app.services.incremental_audit_runtime import (
        DEFAULT_RUNTIME_ROOT,
        runtime_paths,
    )

    monkeypatch.delenv("CNNC_MODEL_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("CNNC_MODEL_GATE_ROOT", raising=False)
    tick_scope = gate.ModelScope(
        source="scheduler-tick",
        business_date=BUSINESS_DATE,
        run_dir=runtime_paths(BUSINESS_DATE).run_dir,
        model_name=MODEL_NAME,
    )
    assert gate._path_key(gate._model_gate_root(tick_scope)) == gate._path_key(
        DEFAULT_RUNTIME_ROOT
    )
    # work_01 / audit_saas_json_file / Dashboard are unscoped at the gate.
    assert gate._path_key(gate._model_gate_root(None)) == gate._path_key(
        DEFAULT_RUNTIME_ROOT
    )

    # Entry-level assertion: the tick, recover-model, unscoped work_01/JSON and
    # the next business date must resolve the same Provider slot directory, not
    # only the same coordination root.
    monkeypatch.setenv(
        "TITLE_MATCH_MODEL_BASE_URL", "https://provider-prod.invalid/v1/chat/completions"
    )
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "prod-shared-model")
    monkeypatch.delenv("CNNC_MODEL_PROVIDER_ACCOUNT_LABEL", raising=False)
    tick_slot = gate._model_gate_slot_dir(tick_scope)
    recover_scope = gate.ModelScope(
        source="recover-model",
        business_date=BUSINESS_DATE,
        run_dir=runtime_paths(BUSINESS_DATE).run_dir,
        model_name=MODEL_NAME,
    )
    next_day_scope = gate.ModelScope(
        source="scheduler-tick-next-day",
        business_date="2026-12-12",
        run_dir=runtime_paths("2026-12-12").run_dir,
        model_name=MODEL_NAME,
    )
    for scope in (None, recover_scope, next_day_scope):
        assert gate._path_key(gate._model_gate_slot_dir(scope)) == gate._path_key(
            tick_slot
        ), scope

    custom = tmp_path / "custom-runtime"
    monkeypatch.setenv("CNNC_MODEL_RUNTIME_ROOT", str(custom))
    custom_scope = gate.ModelScope(
        source="scheduler-tick",
        business_date=BUSINESS_DATE,
        run_dir=runtime_paths(BUSINESS_DATE, custom).run_dir,
        model_name=MODEL_NAME,
    )
    assert gate._path_key(gate._model_gate_root(custom_scope)) == gate._path_key(
        custom
    )
    assert gate._path_key(gate._model_gate_root(None)) == gate._path_key(custom)


def test_junction_alias_resolves_to_same_slot_directory(tmp_path):
    """A Windows junction/symlink/case alias must not create a second pool."""
    from app.services import model_execution_gate as gate

    real = tmp_path / "runtime"
    real.mkdir(parents=True)
    link = tmp_path / "runtime-link"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(real)],
        capture_output=True,
        text=True,
    )
    if created.returncode != 0:
        pytest.skip("junction creation is not permitted: %s" % created.stderr)
    env = {
        "CNNC_MODEL_RUNTIME_ROOT": str(real),
        "CNNC_MODEL_GATE_ROOT": "",
        "TITLE_MATCH_MODEL_BASE_URL": PROVIDER_A,
        "TITLE_MATCH_MODEL_NAME": MODEL_NAME,
    }
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        via_real = gate._model_gate_slot_dir(_slot_scope(real / BUSINESS_DATE))
        via_link = gate._model_gate_slot_dir(_slot_scope(link / BUSINESS_DATE))
        via_upper = gate._model_gate_slot_dir(
            _slot_scope(Path(str(real).upper()) / BUSINESS_DATE)
        )
        symlink = tmp_path / "runtime-symlink"
        try:
            os.symlink(real, symlink, target_is_directory=True)
        except OSError:
            symlink = None
        via_symlink = (
            gate._model_gate_slot_dir(_slot_scope(symlink / BUSINESS_DATE))
            if symlink is not None
            else via_real
        )
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    expected = os.path.normcase(str(via_real))
    assert os.path.normcase(str(via_link)) == expected
    assert os.path.normcase(str(via_upper)) == expected
    assert os.path.normcase(str(via_symlink)) == expected


def test_slot_directory_normalises_windows_case_and_dotdot(tmp_path):
    """Case/`..` aliases of the same deployment root resolve to one directory."""
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    env = {
        "CNNC_MODEL_RUNTIME_ROOT": str(root),
        "CNNC_MODEL_GATE_ROOT": "",
        "TITLE_MATCH_MODEL_BASE_URL": PROVIDER_A,
        "TITLE_MATCH_MODEL_NAME": MODEL_NAME,
    }
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        plain = gate._model_gate_slot_dir(_slot_scope(root / BUSINESS_DATE))
        upper = gate._model_gate_root(_slot_scope(root / BUSINESS_DATE))
        dotted = gate._model_gate_slot_dir(
            _slot_scope(root / ".." / root.name / BUSINESS_DATE)
        )
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    assert os.path.normcase(str(plain)) == os.path.normcase(str(dotted))
    assert os.path.normcase(str(upper)) == os.path.normcase(str(root))


# ---------------------------------------------------------------------------
# Quota change rules (update is an explicit, quiescent operation)
# ---------------------------------------------------------------------------


def test_quota_update_requires_quiescence_and_bumps_generation(tmp_path):
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    env = _quota_env(2, root)
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        # Initialise through the public admission path first.
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        ticket = writer.begin_call(timeout=5.0)
        with pytest.raises(gate.ProviderQuotaUpdateBusy):
            gate.set_provider_quota(4)
        writer.end_call(ticket, outcome="ok", http_status=200)

        payload = gate.set_provider_quota(4)
        assert payload["quota"] == 4
        assert payload["generation"] == 2
        # The local claim must now match the new authority.
        os.environ["TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY"] = "4"
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        tickets = [writer.begin_call(timeout=5.0) for _ in range(4)]
        for item in tickets:
            writer.end_call(item, outcome="ok", http_status=200)
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        gate.reset_gate_for_tests()


def test_stale_local_quota_after_update_fails_closed(tmp_path):
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    env = _quota_env(2, root)
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        gate.reset_gate_for_tests()
        writer = gate.get_gate()
        ticket = writer.begin_call(timeout=5.0)
        writer.end_call(ticket, outcome="ok", http_status=200)

        gate.set_provider_quota(4)
        gate.reset_gate_for_tests()
        with pytest.raises(gate.ProviderQuotaMismatch):
            gate.get_gate().begin_call(timeout=5.0)
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        gate.reset_gate_for_tests()


def test_first_init_uses_two_phase_marker(tmp_path, monkeypatch):
    """First initialisation must advertise the change like an admin update."""
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    env = _quota_env(2, root)
    old = {key: os.environ.get(key) for key in env}
    original_write = gate._write_provider_quota_state
    marker_seen: list[bool] = []

    def _wrapped(path, payload):
        marker_seen.append(gate._provider_quota_marker_path(path.parent).exists())
        return original_write(path, payload)

    monkeypatch.setattr(gate, "_write_provider_quota_state", _wrapped)
    try:
        os.environ.update(env)
        gate.reset_gate_for_tests()
        with gate.model_scope(
            source="first-init",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name=MODEL_NAME,
        ):
            ticket = gate.get_gate().begin_call(timeout=5.0)
            gate.get_gate().end_call(ticket, outcome="ok", http_status=200)
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        gate.reset_gate_for_tests()
    assert marker_seen == [True], marker_seen


def test_malformed_provider_url_never_persists_raw_secret(tmp_path):
    """An unparsable URL is hashed, not copied into provider_quota.json."""
    from app.services import model_execution_gate as gate

    root = tmp_path / "runtime"
    run_dir = root / BUSINESS_DATE
    secret = "quota-url-secret-never-persist"
    env = _quota_env(2, root)
    env["TITLE_MATCH_MODEL_BASE_URL"] = "http://[::1/" + secret
    old = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        gate.reset_gate_for_tests()
        with gate.model_scope(
            source="malformed-url",
            business_date=BUSINESS_DATE,
            run_dir=run_dir,
            model_name=MODEL_NAME,
        ):
            ticket = gate.get_gate().begin_call(timeout=5.0)
            gate.get_gate().end_call(ticket, outcome="ok", http_status=200)
        document = gate.provider_quota_config_path(
            _slot_scope(run_dir), environ=env
        ).read_text(encoding="utf-8")
        assert secret not in document
        assert "unparsed-" in document
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        gate.reset_gate_for_tests()


def test_quota_gate_failures_are_retryable_not_terminal():
    """A quota/config failure must not durably terminal-fail claimed rows."""
    from app.services import model_execution_gate as gate
    from app.workflows.incremental_price_audit import _is_retryable_model_failure

    failures = [
        gate.ModelGateConfigurationError("runtime root mismatch"),
        gate.ProviderQuotaMismatch("quota mismatch"),
        gate.ProviderQuotaStateError("bad document"),
        gate.ProviderQuotaUnavailable("unwritable registry"),
        gate.ProviderQuotaUpdateBusy("concurrent first initialisation"),
    ]
    for failure in failures:
        assert _is_retryable_model_failure(failure) is True, failure


def test_runtime_loader_applies_provider_quota_from_shared_tuning(monkeypatch):
    """The tick's data/model.env quota must reach both the log and the gate."""
    from app.services import incremental_audit_runtime as runtime
    from app.services.incremental_audit_runtime import RuntimeConfigurationError
    from app.services.same_product_match_policy import (
        BINARY_POLICY_VERSION,
        SameProductPolicy,
    )

    tuning = {
        "TITLE_MATCH_MODEL_MAX_CONCURRENCY": "256",
        "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY": "2",
    }
    assert runtime._runtime_model_max_concurrency_from(tuning) == 2
    with pytest.raises(RuntimeConfigurationError):
        runtime._runtime_model_max_concurrency_from(
            {**tuning, "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY": "0"}
        )

    policy = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        selected=True,
        max_concurrency=256,
        model_name=MODEL_NAME,
    )
    monkeypatch.setattr(runtime, "_read_model_runtime_tuning", lambda path=None: dict(tuning))
    monkeypatch.setattr(runtime, "_runtime_model_batch_size", lambda path=None: 1)
    monkeypatch.delenv("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", raising=False)
    try:
        payload = runtime._resolve_effective_model_config(
            day=BUSINESS_DATE, policy=policy, invocation="manual"
        )
        assert payload["provider_quota"] == 2
        assert payload["provider_quota_source"] == "env-or-model-env"
        assert os.environ["TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY"] == "2"
    finally:
        os.environ.pop("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", None)

def test_set_provider_quota_refuses_an_unresolvable_provider_scope(tmp_path, monkeypatch):
    """Writing the authority document for the empty scope would be a silent no-op.

    No model entry would ever read that document, so the operator could believe
    a quota was lowered while the real pool stayed unchanged.  Fail closed and
    name the missing configuration instead.
    """
    from app.services import model_execution_gate as gate

    monkeypatch.delenv("TITLE_MATCH_MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("TITLE_MATCH_MODEL_NAME", raising=False)
    monkeypatch.delenv("CNNC_MODEL_PROVIDER_ACCOUNT_LABEL", raising=False)
    with pytest.raises(gate.ModelGateConfigurationError):
        gate.set_provider_quota(2, runtime_root=tmp_path)
