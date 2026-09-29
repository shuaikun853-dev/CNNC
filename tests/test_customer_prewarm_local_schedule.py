from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def test_registration_preview_covers_evening_and_preserves_task_limits(tmp_path):
    script = ROOT / "scripts" / "register_customer_prewarm_local_task.ps1"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script), "-Preview", "-RepoRoot", str(ROOT),
         "-RuntimeRoot", str(tmp_path / "runtime")],
        cwd=ROOT, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan["Apply"] is False
    assert plan["MultipleInstances"] == "IgnoreNew"
    assert plan["ExecutionTimeLimit"] == "PT5M"
    assert plan["StartTimeLocal"] == "00:10"
    assert plan["RepetitionIntervalMinutes"] == 30
    assert plan["RepetitionDurationMinutes"] == 1439
    start = datetime(2026, 9, 28, 0, 10)
    opportunities = {
        (start + timedelta(minutes=offset)).strftime("%H:%M")
        for offset in range(0, plan["RepetitionDurationMinutes"], plan["RepetitionIntervalMinutes"])
    }
    assert {"17:10", "18:10", "23:40"} <= opportunities
    source = script.read_text(encoding="utf-8-sig")
    assert "-RepetitionDuration $repeatDuration" in source
    assert "-RepetitionInterval $repeatInterval" in source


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
