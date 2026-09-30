from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _registration(tmp_path, *, now="2026-09-30T17:35:00", mode="Apply", setup_delay=0):
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "tests" / "fixtures" / "prewarm_local_task_registration.ps1"),
         "-ScriptPath", str(ROOT / "scripts" / "register_customer_prewarm_local_task.ps1"),
         "-RepoRoot", str(ROOT), "-RuntimeRoot", str(tmp_path / "runtime"),
         "-Now", now, "-Mode", mode, "-SetupDelaySeconds", str(setup_delay)],
        cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr
    # WhatIf writes host text before the fixture's single JSON line.
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("mode", ["Preview", "Default"])
def test_registration_preview_does_not_register_or_load_scheduler(tmp_path, mode):
    report = _registration(tmp_path, mode=mode)
    plan = report["Plan"]
    assert plan["Apply"] is False
    assert plan["MultipleInstances"] == "IgnoreNew"
    assert plan["ExecutionTimeLimit"] == "PT5M"
    assert plan.get("FirstRunDelaySeconds") == 10
    assert plan["RepetitionIntervalMinutes"] == 5
    assert plan["RepetitionDurationMinutes"] == 1439
    assert report["Registered"] == []
    assert report["ImportCalls"] == 0


@pytest.mark.parametrize(("now", "want"), [
    ("2026-09-30T00:00:00", "2026-09-30T00:00:10"),
    ("2026-09-30T00:09:50", "2026-09-30T00:10:00"),
    ("2026-09-30T00:10:00", "2026-09-30T00:10:10"),
    ("2026-09-30T12:00:00", "2026-09-30T12:00:10"),
    ("2026-09-30T17:35:00", "2026-09-30T17:35:10"),
    ("2026-09-30T23:50:00", "2026-09-30T23:50:10"),
    ("2026-09-30T23:59:55", "2026-10-01T00:00:05"),
])
def test_first_opportunity_is_immediate_not_next_day(tmp_path, now, want):
    report = _registration(tmp_path, now=now)
    assert len(report["Registered"]) == 1
    task = report["Registered"][0]
    assert task["TaskName"] == "CNNC-CustomerPrewarm-Local"
    assert len(task["Triggers"]) == 1
    trigger = task["Triggers"][0]
    assert trigger["Kind"] == "Daily"
    assert trigger["StartBoundary"] == want
    assert trigger["Repetition"]["IntervalSeconds"] == 300
    assert trigger["Repetition"]["DurationSeconds"] == 86340
    assert trigger["Repetition"]["StopAtDurationEnd"] is False
    assert task["Settings"]["MultipleInstances"] == "IgnoreNew"
    assert task["Settings"]["ExecutionTimeLimitSeconds"] == 300
    assert task["Action"]["WorkingDirectory"] == str(ROOT)
    assert "-WindowStyle Hidden" in task["Action"]["Argument"]
    assert "run_customer_prewarm_local_scheduled.ps1" in task["Action"]["Argument"]


def test_registration_samples_clock_after_setup(tmp_path):
    report = _registration(tmp_path, now="2026-09-30T17:35:00", setup_delay=120)
    assert report["Registered"][0]["Triggers"][0]["StartBoundary"] == "2026-09-30T17:37:10"


def test_registered_cadence_covers_evening_midnight_and_next_day(tmp_path):
    task = _registration(tmp_path)["Registered"][0]
    trigger = task["Triggers"][0]
    start = datetime.fromisoformat(trigger["StartBoundary"])
    repetition = trigger["Repetition"]
    opportunities = [
        start + timedelta(days=day, seconds=offset)
        for day in range(2)
        for offset in range(0, repetition["DurationSeconds"], repetition["IntervalSeconds"])
    ]
    assert opportunities[0] == datetime(2026, 9, 30, 17, 35, 10)
    assert datetime(2026, 9, 30, 23, 55, 10) in opportunities
    assert datetime(2026, 10, 1, 0, 0, 10) in opportunities
    assert datetime(2026, 10, 1, 17, 35, 10) in opportunities
    assert len(opportunities) == 576
    assert all(later - earlier == timedelta(minutes=5)
               for earlier, later in zip(opportunities, opportunities[1:]))


def test_whatif_keeps_scheduler_unchanged(tmp_path):
    assert _registration(tmp_path, mode="WhatIf")["Registered"] == []


def test_scheduled_runner_is_sequential_and_uses_shared_crawler_lock():
    runner = (ROOT / "scripts" / "run_customer_prewarm_local_scheduled.ps1").read_text(encoding="utf-8-sig")
    staples = (ROOT / "scripts" / "staples_prewarm_run.py").read_text(encoding="utf-8")
    local = (ROOT / "app" / "services" / "customer_prewarm_local.py").read_text(encoding="utf-8")
    step1 = (ROOT / "app" / "services" / "incremental_local_fallback.py").read_text(encoding="utf-8")
    assert runner.index("$staplesArgs =") < runner.index("$localArgs =")
    assert "foreach ($argsForChild in @($staplesArgs, $localArgs))" in runner
    assert "[CnncScheduledProcessHost]::Run(" in runner
    assert "global_crawler_lock(runtime_root.parent)" in staples
    assert "global_lock.release()" in staples
    assert "with global_crawler_lock(root.parent):" in local
    assert "global_crawler_lock(runtime_root or Path(run_dir).parent)" in step1


def test_scheduled_staples_failure_does_not_starve_generic(tmp_path):
    repo = tmp_path / "fake-repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "staples_prewarm_run.py").write_text("raise SystemExit(2)\n", encoding="utf-8")
    (scripts / "customer_prewarm_local.py").write_text("print('GENERIC_CALLED')\n", encoding="utf-8")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "scripts" / "run_customer_prewarm_local_scheduled.ps1"),
         "-DryRun", "-RepoRoot", str(repo), "-RuntimeRoot", str(tmp_path / "runtime"),
         "-PythonExe", "E:\\Python314\\python.exe"],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    logs = list((repo / "runtime" / "customer_prewarm" / "local_scheduler_logs").glob("*.log"))
    assert result.returncode != 0
    assert logs
    assert logs[0].read_text(encoding="utf-8").count("GENERIC_CALLED") == 1
