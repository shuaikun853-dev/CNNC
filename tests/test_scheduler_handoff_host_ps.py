"""E2 real PowerShell-host integration with a fake CLI (no business writes)."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

from app.services.daily_audit_store import ProcessLock
from app.services.closeout_handoff import CloseoutHandoffStore, STATE_RUNNING


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "run_incremental_price_audit_scheduled.ps1"
PWSH = next(
    (candidate for candidate in (
        shutil.which("pwsh"),
        r"E:\_zcode_tmp\pwsh7\pwsh.exe",
    ) if candidate and Path(candidate).is_file()),
    None,
)


def _fake_cli_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "fake-repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    log = tmp_path / "fake-cli.log"
    marker = tmp_path / "child-returned.flag"
    (scripts / "incremental_price_audit.py").write_text(
        "\n".join([
            "import json, os, pathlib, sys",
            "args = sys.argv[1:]",
            "phase = args[0] if args else ''",
            "budget = args[args.index('--budget-seconds') + 1] if '--budget-seconds' in args else ''",
            "with open(os.environ['FAKE_CLI_LOG'], 'a', encoding='utf-8') as stream:",
            "    stream.write(phase + ' budget=' + budget + '\\n')",
            "pathlib.Path(os.environ['FAKE_CLI_MARKER']).write_text('returned', encoding='utf-8')",
            "if os.environ.get('FAKE_CLI_REPLACE_LEASE'):",
            "    state_path = pathlib.Path(os.environ['FAKE_CLI_STATE_PATH'])",
            "    doc = json.loads(state_path.read_text(encoding='utf-8'))",
            "    old_token = doc['intent']['lease_token']",
            "    doc['intent']['lease_token'] = 'newer-worker-lease'",
            "    pathlib.Path(os.environ['FAKE_CLI_OLD_LEASE_FILE']).write_text(old_token, encoding='utf-8')",
            "    temp_path = state_path.with_suffix('.fake-newer')",
            "    temp_path.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')",
            "    os.replace(temp_path, state_path)",
            "print('fake-phase ' + phase, flush=True)",
        ]) + "\n",
        encoding="utf-8",
    )
    return repo, log, marker


def _run_host(
    tmp_path: Path,
    repo: Path,
    log: Path,
    marker: Path,
    *,
    before="2026-12-21T17:57:00+08:00",
    after="2026-12-21T18:02:00.520+08:00",
    host_args=(),
    extra_env=None,
):
    runtime = tmp_path / "runtime"
    harness = tmp_path / "run-host.ps1"
    invocation = (
        "& $Runner -RepoRoot $Repo -PythonExe $Python -RuntimeRoot $RuntimeRoot "
        "-EnableRemoteWrites"
    )
    if host_args:
        invocation += " " + " ".join(host_args)
    else:
        invocation += (
            " -BudgetSeconds 720 -CloseoutBudgetSeconds 1680 "
            "-ProcessExitGraceSeconds 30 -HardTimeoutMinutes 32"
        )
    harness.write_text(
        "\n".join([
            "param([string] $Runner,[string] $Repo,[string] $RuntimeRoot,[string] $Marker,[string] $Python)",
            "function Get-Date {",
            "    if (Test-Path -LiteralPath $Marker) {",
            f"        return [datetime]'{after}'",
            "    }",
            f"    return [datetime]'{before}'",
            "}",
            invocation,
            "exit $LASTEXITCODE",
        ]) + "\n",
        encoding="ascii",
    )
    env = {
        **os.environ,
        "FAKE_CLI_LOG": str(log), "FAKE_CLI_MARKER": str(marker),
        "TEMP": r"E:\CodexData\temp", "TMP": r"E:\CodexData\temp",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra_env:
        env.update(extra_env)
    completed = subprocess.run(
        [PWSH, "-NoLogo", "-NoProfile", "-File", str(harness),
         "-Runner", str(RUNNER), "-Repo", str(repo), "-RuntimeRoot", str(runtime),
         "-Marker", str(marker), "-Python", sys.executable],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        # A writer-conflict case legitimately launches the host four times
        # (one try + three bounded retries).  On a busy machine each PowerShell
        # + Python startup can take several seconds, so the harness guard must
        # exceed the retry sequence itself; this is not a product timeout.
        env=env, timeout=180,
    )
    return completed, runtime


def test_host_natural_1757_tick_crosses_1802_and_queues_closeout_without_1800_event(tmp_path):
    if PWSH is None:
        pytest.skip("PowerShell 7 not available")
    repo, log, marker = _fake_cli_repo(tmp_path)
    completed, runtime = _run_host(tmp_path, repo, log, marker)
    assert completed.returncode == 0, completed.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls[0].startswith("tick budget=") and int(calls[0].split("=")[1]) < 720
    assert calls[1].startswith("closeout budget=1680")
    assert len(calls) == 2  # no 18:00 trigger was injected; host itself queued one closeout
    runtime_text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(encoding="utf-8-sig")
    assert "BUDGET phase=tick effective_seconds=" in runtime_text
    assert '"registered":true' in runtime_text
    assert "HANDOFF_QUEUE phase=closeout" in runtime_text
    assert "HANDOFF command=finish" in runtime_text
    handoff = json.loads(runtime.joinpath("2026-12-21", "closeout_handoff.json").read_text(encoding="utf-8"))
    # The fake child did not publish a formally verified workbook: exit 0 is
    # deliberately recorded as WAITING, never DONE.
    assert handoff["intent"]["state"] == "WAITING"
    assert handoff["intent"]["generation"] == 1
    assert handoff["intent"]["attempt_count"] == 1


def test_host_1800_writer_conflict_bounded_retries_and_never_claims_done(tmp_path):
    if PWSH is None:
        pytest.skip("PowerShell 7 not available")
    repo, log, marker = _fake_cli_repo(tmp_path)
    runtime = tmp_path / "runtime"
    lock_path = runtime / "2026-12-21" / "incremental_price_audit.lock"
    lock_path.parent.mkdir(parents=True)
    holder = ProcessLock(lock_path).acquire(owner={"pid": os.getpid(), "command": "manual-closeout"})
    try:
        completed, returned_runtime = _run_host(tmp_path, repo, log, marker)
    finally:
        holder.release()
    assert completed.returncode == 0, completed.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert len([c for c in calls if c.startswith("closeout")]) == 4  # 1 try + 3 bounded lock retries
    assert len([c for c in calls if c.startswith("tick")]) == 1
    text = returned_runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(encoding="utf-8-sig")
    assert text.count("HANDOFF_RETRY_LOCK_ONLY") == 3
    handoff = json.loads(returned_runtime.joinpath("2026-12-21", "closeout_handoff.json").read_text(encoding="utf-8"))
    assert handoff["intent"]["state"] == "WAITING"
    assert handoff["intent"]["reason_code"] == "OTHER_WRITER_ACTIVE"
    assert handoff["intent"]["attempt_count"] == 4


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_failed_tick_crossing_does_not_lease_a_child_that_was_never_started(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    with (repo / "scripts" / "incremental_price_audit.py").open("a", encoding="utf-8") as child:
        child.write("raise SystemExit(7)\n")
    completed, runtime = _run_host(tmp_path, repo, log, marker)
    assert completed.returncode == 7
    intent = json.loads((runtime / "2026-12-21" / "closeout_handoff.json").read_text("utf-8"))["intent"]
    assert intent["state"] == "PENDING" and intent["attempt_count"] == 0
    assert len(log.read_text("utf-8").splitlines()) == 1


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
@pytest.mark.parametrize(
    "stamp",
    [
        "2026-12-21T18:00:00.001+08:00",
        "2026-12-21T18:05:02+08:00",
        "2026-12-21T18:05:02.271+08:00",
    ],
)
def test_legal_scheduled_closeout_wake_accepts_seconds_or_fraction(tmp_path, stamp):
    repo, log, marker = _fake_cli_repo(tmp_path)
    marker.touch()
    completed, runtime = _run_host(tmp_path, repo, log, marker, before=stamp, after=stamp)
    assert completed.returncode == 0, completed.stderr
    assert log.read_text("utf-8").splitlines() == ["closeout budget=1680"]
    intent = json.loads((runtime / "2026-12-21" / "closeout_handoff.json").read_text("utf-8"))["intent"]
    assert intent["state"] == "WAITING" and intent["attempt_count"] == 1


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_last_2035_attempt_ended_before_2036_still_marks_manual(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    before = "2026-12-21T20:35:00.500+08:00"
    after = "2026-12-21T20:35:40.500+08:00"
    completed, runtime = _run_host(
        tmp_path, repo, log, marker, before=before, after=after
    )
    assert completed.returncode == 0, completed.stderr
    assert log.read_text("utf-8").splitlines() == ["closeout budget=1680"]
    handoff_path = runtime / "2026-12-21" / "closeout_handoff.json"
    intent = json.loads(handoff_path.read_text(encoding="utf-8"))["intent"]
    assert intent["state"] == "BLOCKED"
    assert intent["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    store = CloseoutHandoffStore(
        runtime, "2026-12-21", clock=lambda: datetime.fromisoformat(after)
    )
    view = store.read_view()
    assert view["manual_action_required"] is True
    assert "人工收口" in view["next_action"]
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(encoding="utf-8-sig")
    assert "HANDOFF_QUEUE" not in text  # scheduled closeout, no injected retry
    assert '"state":"BLOCKED"' in text


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_2036_cutoff_has_no_automatic_phase_or_marker_write(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    marker.touch()
    stamp = "2026-12-21T20:36:00.500+08:00"
    completed, runtime = _run_host(
        tmp_path, repo, log, marker, before=stamp, after=stamp
    )
    assert completed.returncode == 0, completed.stderr
    assert not log.exists()
    assert not runtime.exists()


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_cross_day_child_result_updates_original_business_day_only(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    before = "2026-12-21T20:35:00.500+08:00"
    after = "2026-12-22T00:02:00.500+08:00"
    completed, runtime = _run_host(
        tmp_path, repo, log, marker, before=before, after=after
    )
    assert completed.returncode == 0, completed.stderr
    assert log.read_text("utf-8").splitlines() == ["closeout budget=1680"]
    old_path = runtime / "2026-12-21" / "closeout_handoff.json"
    intent = json.loads(old_path.read_text(encoding="utf-8"))["intent"]
    assert intent["state"] == "BLOCKED"
    assert intent["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert intent["last_exit_code"] == 0
    assert intent["attempt_count"] == 1
    assert not (runtime / "2026-12-22" / "closeout_handoff.json").exists()
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(encoding="utf-8-sig")
    assert "HANDOFF_FINISH_FAILED" not in text


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
@pytest.mark.parametrize(
    ("stamp", "defer_line"),
    [
        ("2026-12-21T17:57:00.500+08:00", "DEFER phase=tick reason=CRITICAL_BUDGET_DEFERRED"),
        ("2026-12-21T18:00:00.500+08:00", "DEFER phase=closeout reason=insufficient_dispatch_budget"),
    ],
)
def test_host_insufficient_budget_never_dispatches_claims_or_leaves_running(
    tmp_path, stamp, defer_line
):
    repo, log, marker = _fake_cli_repo(tmp_path)
    marker.touch()
    completed, runtime = _run_host(
        tmp_path, repo, log, marker, before=stamp, after=stamp,
        host_args=(
            "-BudgetSeconds", "60", "-CloseoutBudgetSeconds", "30",
            "-HardTimeoutMinutes", "2",
        ),
    )
    assert completed.returncode == 0, completed.stderr
    assert not log.exists()
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(encoding="utf-8-sig")
    assert defer_line in text
    assert "HANDOFF command=claim" not in text
    assert not (runtime / "2026-12-21" / "closeout_handoff.json").exists()


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_stale_receipt_cannot_finish_a_replaced_lease(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    marker.touch()
    stamp = "2026-12-21T18:00:00.500+08:00"
    runtime = tmp_path / "runtime"
    state_path = runtime / "2026-12-21" / "closeout_handoff.json"
    old_token_file = tmp_path / "old-lease-token.txt"
    completed, runtime = _run_host(
        tmp_path, repo, log, marker, before=stamp, after=stamp,
        extra_env={
            "FAKE_CLI_REPLACE_LEASE": "1",
            "FAKE_CLI_STATE_PATH": str(state_path),
            "FAKE_CLI_OLD_LEASE_FILE": str(old_token_file),
        },
    )
    assert completed.returncode == 3, completed.stderr
    assert log.read_text("utf-8").splitlines() == ["closeout budget=1680"]
    doc = json.loads(state_path.read_text(encoding="utf-8"))
    assert doc["intent"]["state"] == STATE_RUNNING
    assert doc["intent"]["lease_token"] == "newer-worker-lease"
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(encoding="utf-8-sig")
    assert "HANDOFF_FINISH_FAILED" in text
    old_token = old_token_file.read_text(encoding="utf-8")
    assert old_token and old_token != "newer-worker-lease"
    store = CloseoutHandoffStore(runtime, "2026-12-21")
    stale = store.finish_after_child(
        now=datetime.fromisoformat(stamp), exit_code=0, authorized=True,
        lease_token=old_token, writer_active=False,
    )
    assert stale == {"updated": False, "reason_code": "STALE_CHILD_RESULT"}
    assert json.loads(state_path.read_text(encoding="utf-8"))["intent"]["state"] == STATE_RUNNING
    completed_current = store.finish_after_child(
        now=datetime.fromisoformat("2026-12-21T18:01:00+08:00"),
        exit_code=0, authorized=True, lease_token="newer-worker-lease",
        writer_active=False,
    )
    assert completed_current["state"] == "WAITING"
    late_old = store.finish_after_child(
        now=datetime.fromisoformat("2026-12-21T18:01:05+08:00"),
        exit_code=0, authorized=True, lease_token=old_token, writer_active=False,
    )
    assert late_old == {"updated": False, "reason_code": "STALE_CHILD_RESULT"}
    assert json.loads(state_path.read_text(encoding="utf-8"))["intent"]["state"] == "WAITING"


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_valid_receipt_returning_after_exhaustion_probe_still_finishes(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    with (repo / "scripts" / "incremental_price_audit.py").open(
        "a", encoding="utf-8"
    ) as child:
        child.write("\n".join([
            "import time",
            "while not pathlib.Path(os.environ['FAKE_CLI_RELEASE']).exists():",
            "    time.sleep(0.05)",
            "",
        ]))
    release = tmp_path / "release-fake-cli.flag"
    runtime = tmp_path / "runtime"
    outcome = {}
    errors = []

    def launch_host():
        try:
            outcome["completed"], _ = _run_host(
                tmp_path,
                repo,
                log,
                marker,
                before="2026-12-21T20:35:02+08:00",
                after="2026-12-21T20:35:50+08:00",
                extra_env={"FAKE_CLI_RELEASE": str(release)},
            )
        except BaseException as exc:  # surfaced after the thread joins
            errors.append(exc)

    thread = threading.Thread(target=launch_host, daemon=True)
    thread.start()
    mark_result = None
    try:
        deadline = time.monotonic() + 45
        while not marker.exists():
            if errors:
                raise errors[0]
            assert time.monotonic() < deadline, "fake CLI did not start"
            time.sleep(0.05)
        mark = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "scripts" / "closeout_handoff.py"),
                "mark-exhausted",
                "--runtime-root",
                str(runtime),
                "--business-date",
                "2026-12-21",
                "--at",
                "2026-12-21T20:35:45+08:00",
                "--authorized",
                "--final-attempt",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env={
                **os.environ,
                "TEMP": r"E:\CodexData\temp",
                "TMP": r"E:\CodexData\temp",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1",
            },
        )
        assert mark.returncode == 0, mark.stderr
        mark_result = json.loads(mark.stdout)
        # The real child is still sleeping. This probe must return a no-op and
        # must not turn the still-leased RUNNING intent into a terminal state.
        assert mark_result == {
            "updated": False,
            "state": STATE_RUNNING,
            "reason_code": "INTENT_RUNNING_ELSEWHERE",
        }
    finally:
        release.write_text("return now", encoding="utf-8")
        thread.join(timeout=200)
    assert not thread.is_alive()
    if errors:
        raise errors[0]
    completed = outcome["completed"]
    assert completed.returncode == 0, completed.stderr
    # Actual fake CLI calls: one. Completion of that original receipt proves
    # the earlier exhaustion probe neither invalidated nor replaced the lease.
    assert log.read_text(encoding="utf-8").splitlines() == ["closeout budget=1680"]
    assert marker.exists()
    doc = json.loads(
        runtime.joinpath("2026-12-21", "closeout_handoff.json").read_text(
            encoding="utf-8"
        )
    )
    intent = doc["intent"]
    assert intent["state"] == "BLOCKED"
    assert intent["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    assert intent["last_exit_code"] == 0
    assert intent["attempt_count"] == 1
    assert intent["lease_owner"] == ""
    assert intent["lease_token"] == ""
    assert intent["lease_expires_at"] is None
    assert doc["last_result"]["state"] == "BLOCKED"
    assert doc["last_result"]["reason_code"] == "AUTO_OPPORTUNITIES_EXHAUSTED"
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(
        encoding="utf-8-sig"
    )
    assert "HANDOFF_FINISH_FAILED" not in text
    assert text.count("HANDOFF command=claim") == 1
    assert text.count("HANDOFF command=finish") == 1


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_last_2035_nonzero_exit_preserves_specific_blocked_reason(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    with (repo / "scripts" / "incremental_price_audit.py").open(
        "a", encoding="utf-8"
    ) as child:
        child.write("raise SystemExit(7)\n")
    completed, runtime = _run_host(
        tmp_path,
        repo,
        log,
        marker,
        before="2026-12-21T20:35:00.500+08:00",
        after="2026-12-21T20:35:40.500+08:00",
    )
    assert completed.returncode == 7, completed.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "closeout budget=1680"
    ]  # actual fake CLI calls: one
    doc = json.loads(
        runtime.joinpath("2026-12-21", "closeout_handoff.json").read_text(
            encoding="utf-8"
        )
    )
    intent = doc["intent"]
    assert intent["state"] == "BLOCKED"
    assert intent["reason_code"] == "CLI_EXIT_7"
    assert intent["last_exit_code"] == 7
    assert intent["attempt_count"] == 1
    assert intent["lease_owner"] == ""
    assert intent["lease_token"] == ""
    assert intent["lease_expires_at"] is None
    assert doc["last_result"] == {
        "at": "2026-12-21T12:35:40+00:00",
        "state": "BLOCKED",
        "reason_code": "CLI_EXIT_7",
        "exit_code": 7,
    }
    assert "禁止自动重试" in intent["next_action"]
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(
        encoding="utf-8-sig"
    )
    assert "HANDOFF command=finish" in text
    assert "HANDOFF command=mark-exhausted" not in text
    assert "STOP reason=phase_failed phase=closeout exit_code=7" in text


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_last_2035_valid_running_lease_is_not_claimed_or_overwritten(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    runtime = tmp_path / "runtime"
    now = datetime.fromisoformat("2026-12-21T20:35:02+08:00")
    store = CloseoutHandoffStore(runtime, "2026-12-21", clock=lambda: now)
    claim = store.claim_for_closeout(
        now=now, authorized=True, owner="synthetic-running-host", lease_seconds=180
    )
    assert claim["claimed"] is True
    state_path = runtime / "2026-12-21" / "closeout_handoff.json"
    before = state_path.read_bytes()
    stamp = "2026-12-21T20:35:45+08:00"
    completed, _ = _run_host(
        tmp_path, repo, log, marker, before=stamp, after=stamp
    )
    assert completed.returncode == 3, completed.stderr
    assert not log.exists()  # actual fake CLI calls: zero
    assert state_path.read_bytes() == before
    doc = json.loads(state_path.read_text(encoding="utf-8"))
    assert doc["intent"]["state"] == STATE_RUNNING
    assert doc["intent"]["reason_code"] == ""
    assert doc["intent"]["attempt_count"] == 1
    assert doc["intent"]["lease_owner"] == "synthetic-running-host"
    assert doc["intent"]["lease_token"] == claim["lease_token"]
    assert doc["intent"]["lease_expires_at"] == "2026-12-21T12:38:02+00:00"
    assert doc.get("last_result") is None
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(
        encoding="utf-8-sig"
    )
    assert "HANDOFF_CLAIM_DENIED state=RUNNING reason=INTENT_RUNNING_ELSEWHERE" in text
    assert "HANDOFF command=mark-exhausted" not in text


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_last_2035_expired_orphan_persists_unknown_with_specific_reason(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    runtime = tmp_path / "runtime"
    now = datetime.fromisoformat("2026-12-21T20:35:02+08:00")
    store = CloseoutHandoffStore(runtime, "2026-12-21", clock=lambda: now)
    claim = store.claim_for_closeout(
        now=now, authorized=True, owner="synthetic-expired-host", lease_seconds=1
    )
    assert claim["claimed"] is True
    stamp = "2026-12-21T20:35:45+08:00"
    completed, _ = _run_host(
        tmp_path, repo, log, marker, before=stamp, after=stamp
    )
    assert completed.returncode == 3, completed.stderr
    assert not log.exists()  # actual fake CLI calls: zero
    state_path = runtime / "2026-12-21" / "closeout_handoff.json"
    doc = json.loads(state_path.read_text(encoding="utf-8"))
    intent = doc["intent"]
    assert intent["state"] == "OUTCOME_UNKNOWN"
    assert intent["reason_code"] == "RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL"
    assert intent["attempt_count"] == 1
    assert intent["lease_token"] == claim["lease_token"]
    assert intent["next_action"] == "人工核对正式状态与登记；禁止自动重做"
    assert doc.get("last_result") is None
    text = runtime.joinpath("scheduler_logs", "2026-12-21.log").read_text(
        encoding="utf-8-sig"
    )
    assert (
        "HANDOFF_CLAIM_DENIED state=OUTCOME_UNKNOWN "
        "reason=RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL"
    ) in text
    assert "HANDOFF command=mark-exhausted" not in text
    persisted = state_path.read_bytes()
    later = datetime.fromisoformat("2026-12-21T20:36:01+08:00")
    view = CloseoutHandoffStore(runtime, "2026-12-21", clock=lambda: later).read_view()
    assert view["state"] == "OUTCOME_UNKNOWN"
    assert view["reason_code"] == "RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL"
    assert view["last_result"] is None
    assert view["manual_action_required"] is True
    assert "禁止自动重做" in view["next_action"]
    assert state_path.read_bytes() == persisted


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 not available")
def test_host_next_business_day_does_not_replay_or_rewrite_old_unknown(tmp_path):
    repo, log, marker = _fake_cli_repo(tmp_path)
    runtime = tmp_path / "runtime"
    now = datetime.fromisoformat("2026-12-21T20:35:02+08:00")
    old = CloseoutHandoffStore(runtime, "2026-12-21", clock=lambda: now)
    claim = old.claim_for_closeout(
        now=now, authorized=True, owner="synthetic-old-day", lease_seconds=180
    )
    assert claim["claimed"] is True
    finished = old.finish_after_child(
        now=datetime.fromisoformat("2026-12-21T20:35:45+08:00"),
        exit_code=1,
        authorized=True,
        lease_token=claim["lease_token"],
        writer_active=False,
        unknown_write=True,
        final_verified=False,
    )
    assert finished["state"] == "OUTCOME_UNKNOWN"
    old_path = runtime / "2026-12-21" / "closeout_handoff.json"
    old_bytes = old_path.read_bytes()
    stamp = "2026-12-22T18:00:00.500+08:00"
    completed, _ = _run_host(
        tmp_path, repo, log, marker, before=stamp, after=stamp
    )
    assert completed.returncode == 0, completed.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "closeout budget=1680"
    ]  # actual fake CLI calls: one, for the new business day only
    assert old_path.read_bytes() == old_bytes
    assert (runtime / "2026-12-22" / "closeout_handoff.json").exists()
    new_doc = json.loads(
        runtime.joinpath("2026-12-22", "closeout_handoff.json").read_text(
            encoding="utf-8"
        )
    )
    assert new_doc["business_date"] == "2026-12-22"
    assert new_doc["intent"]["generation"] == 1
    assert new_doc["intent"]["state"] == "WAITING"
    assert new_doc["intent"]["attempt_count"] == 1
    old_doc = json.loads(old_path.read_text(encoding="utf-8"))
    assert old_doc["intent"]["state"] == "OUTCOME_UNKNOWN"
    assert old_doc["intent"]["reason_code"] == "UNKNOWN_WRITE_RESULT"
    text = runtime.joinpath("scheduler_logs", "2026-12-22.log").read_text(
        encoding="utf-8-sig"
    )
    assert "2026-12-22" in text
