from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from app.services.daily_audit_store import ProcessLock
from scripts import cnnc_auth_core as core
from scripts import cnnc_auth_refresh as refresh


ROOT = Path(__file__).resolve().parents[1]
CALENDAR = ROOT / "scripts" / "cnnc_workday_calendar.json"
NAMES = ("latest_cnnc_query.curl", "detail_request.curl", "cnnc_biaozhun.curl")
TOKEN = "AT-20261010-scheduletoken01234567"


def _scheduled(**kwargs):
    handler = getattr(refresh, "run_scheduled_curl_refresh", None)
    assert callable(handler), "The statutory-workday scheduled refresh entry is missing"
    return handler(**kwargs)


def _calendar(day, path=CALENDAR):
    handler = getattr(refresh, "is_china_workday", None)
    assert callable(handler), "The statutory-workday calendar guard is missing"
    return handler(date.fromisoformat(day), path)


def _at_1800(day="2026-10-10"):
    return datetime.fromisoformat(day + "T10:00:00+00:00")


def _tripwire(*args, **kwargs):
    raise AssertionError("Unexpected authentication, browser, or network operation")


@pytest.mark.parametrize("day,expected", [
    ("2026-01-01", False), ("2026-01-04", True),
    ("2026-02-14", True), ("2026-02-15", False), ("2026-02-23", False),
    ("2026-02-28", True), ("2026-04-06", False), ("2026-05-05", False),
    ("2026-05-09", True), ("2026-06-19", False), ("2026-09-20", True),
    ("2026-09-25", False), ("2026-09-27", False), ("2026-10-01", False),
    ("2026-10-07", False), ("2026-10-09", True), ("2026-10-10", True),
    ("2026-10-11", False), ("2026-10-12", True), ("2026-12-31", True),
])
def test_official_workday_calendar_includes_weekend_makeup_days(day, expected):
    assert _calendar(day) is expected


def test_shipped_calendar_covers_all_official_2026_adjustments():
    assert CALENDAR.is_file(), "The official calendar data is missing"
    calendar = json.loads(CALENDAR.read_text(encoding="utf-8"))
    year = calendar["years"]["2026"]
    assert len(year["holidays"]) == len(set(year["holidays"])) == 33
    assert set(year["makeup_workdays"]) == {
        "2026-01-04", "2026-02-14", "2026-02-28", "2026-05-09",
        "2026-09-20", "2026-10-10",
    }
    assert "gov.cn" in year["source"]
    assert all(_calendar(day) is False for day in year["holidays"])


@pytest.mark.parametrize("day", ["2025-12-31", "2027-01-04"])
def test_unknown_year_fails_closed_without_weekday_fallback(day):
    handler = getattr(refresh, "is_china_workday", None)
    assert callable(handler), "The statutory-workday calendar guard is missing"
    with pytest.raises(ValueError, match="year"):
        handler(date.fromisoformat(day), CALENDAR)


def _write_calendar(tmp_path, *, holidays=(), makeup=(), timezone_name="Asia/Shanghai"):
    path = tmp_path / "calendar.json"
    path.write_text(json.dumps({
        "schema_version": 1, "timezone": timezone_name,
        "years": {"2026": {
            "source": "https://www.gov.cn/test-official-notice",
            "holidays": list(holidays), "makeup_workdays": list(makeup),
        }},
    }), encoding="utf-8")
    return path


@pytest.mark.parametrize("holidays,makeup", [
    (["2026-10-10"], ["2026-10-10"]),
    (["2027-01-01"], []), (["2026-10-01", "2026-10-01"], []),
    (["2026-99-99"], []), (["20261001"], []), ([], ["not-a-date"]),
])
def test_invalid_calendar_is_not_treated_as_a_workday(tmp_path, holidays, makeup):
    handler = getattr(refresh, "is_china_workday", None)
    assert callable(handler), "The statutory-workday calendar guard is missing"
    with pytest.raises(ValueError):
        handler(date(2026, 10, 10), _write_calendar(tmp_path, holidays=holidays, makeup=makeup))


def test_wrong_calendar_timezone_fails_closed(tmp_path):
    handler = getattr(refresh, "is_china_workday", None)
    assert callable(handler), "The statutory-workday calendar guard is missing"
    with pytest.raises(ValueError):
        handler(date(2026, 10, 10), _write_calendar(tmp_path, timezone_name="UTC"))


@pytest.mark.parametrize("now,reason", [
    ("2026-10-01T10:00:00+00:00", "NON_WORKDAY"),
    ("2026-10-11T10:00:00+00:00", "NON_WORKDAY"),
    ("2026-10-10T09:59:59+00:00", "OUTSIDE_1800"),
    ("2026-10-10T11:00:00+00:00", "OUTSIDE_1800"),
])
def test_schedule_skips_holidays_and_other_hours_without_authentication(monkeypatch, capsys, now, reason):
    monkeypatch.setattr(refresh, "run_curl_refresh", _tripwire)
    monkeypatch.setattr(refresh, "_default_provider", _tripwire)
    assert _scheduled(now=datetime.fromisoformat(now)) == 0
    assert reason in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["missing", "invalid-json", "missing-year"])
def test_calendar_failure_is_visible_and_does_not_touch_auth(tmp_path, monkeypatch, capsys, kind):
    path = tmp_path / "calendar.json"
    now = _at_1800()
    if kind == "invalid-json":
        path.write_text("broken", encoding="utf-8")
    elif kind == "missing-year":
        path = CALENDAR
        now = _at_1800("2027-01-04")
    monkeypatch.setattr(refresh, "run_curl_refresh", _tripwire)
    monkeypatch.setattr(refresh, "_default_provider", _tripwire)
    assert _scheduled(now=now, calendar_path=path) == 6
    assert "WORKDAY_CALENDAR_UNAVAILABLE" in capsys.readouterr().err


def test_preview_is_read_only_and_uses_shanghai_date(monkeypatch, capsys):
    monkeypatch.setattr(refresh, "run_curl_refresh", _tripwire)
    monkeypatch.setattr(refresh, "_default_provider", _tripwire)
    assert _scheduled(now=_at_1800(), preview=True) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["business_date"] == "2026-10-10"
    assert plan["timezone"] == "Asia/Shanghai"
    assert plan["is_workday"] is True and plan["due"] is True
    assert plan["expected_curl_files"] == list(NAMES)


def test_naive_clock_is_rejected_without_authentication(monkeypatch, capsys):
    monkeypatch.setattr(refresh, "run_curl_refresh", _tripwire)
    assert _scheduled(now=datetime(2026, 10, 10, 18)) == 6
    assert "SCHEDULE_CLOCK_INVALID" in capsys.readouterr().err


def _provider(tmp_path, *, rejected=False, sync_broken=False):
    files = []
    for name in NAMES:
        path = tmp_path / name
        path.write_text('curl "https://cnnc.invalid/query" -H "access-token: AT-1-OLD123"', encoding="utf-8")
        files.append(path)
    state = tmp_path / "auth.json"
    state.write_text(json.dumps({"access_token": TOKEN}), encoding="utf-8")

    def verify(*args, **kwargs):
        if rejected:
            raise core.CnncAuthError(core.CnncAuthStatus.SSO_LOGIN_REQUIRED, "test SSO expired")
        return True

    provider = core.CnncAuthProvider(
        state_path=state, ledger_path=tmp_path / "ledger.jsonl", curl_files=tuple(files),
        harvest_func=_tripwire, exchange_func=_tripwire, verify_func=verify,
    )
    if sync_broken:
        provider.sync_curl_files = lambda at: []
    return provider


def test_makeup_saturday_runs_real_automatic_operation_and_syncs_all_three(tmp_path, capsys):
    provider = _provider(tmp_path)
    result_path = tmp_path / "result.json"
    assert _scheduled(now=_at_1800(), provider=provider, result_path=result_path,
                      lock_path=tmp_path / "maintenance.lock") == 0
    artifact = json.loads(result_path.read_text(encoding="utf-8"))
    assert artifact["trigger"] == "scheduled-1800" and artifact["business_date"] == "2026-10-10"
    assert artifact["outcome"] == "CURL_REFRESH_OK"
    assert artifact["curl_expected"] == artifact["curl_synced"] == 3
    assert all(TOKEN in path.read_text(encoding="utf-8") for path in provider.curl_files)
    assert TOKEN not in capsys.readouterr().out
    assert TOKEN not in result_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("rejected,broken,want", [(True, False, 2), (False, True, 4)])
def test_scheduled_auth_and_partial_sync_failures_are_not_hidden(tmp_path, rejected, broken, want):
    provider = _provider(tmp_path, rejected=rejected, sync_broken=broken)
    assert _scheduled(now=_at_1800(), provider=provider, result_path=tmp_path / "result.json",
                      lock_path=tmp_path / "maintenance.lock") == want


def test_scheduled_run_uses_existing_maintenance_lock(tmp_path):
    provider = _provider(tmp_path)
    provider.ensure_valid = _tripwire
    result_path = tmp_path / "result.json"
    lock = ProcessLock(tmp_path / "maintenance.lock")
    lock.acquire(owner={"command": "test-existing-maintenance"})
    try:
        assert _scheduled(now=_at_1800(), provider=provider, result_path=result_path,
                          lock_path=lock.path) == 5
        assert not result_path.exists()
    finally:
        lock.release()


def test_scheduled_operation_has_one_shared_finite_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(refresh, "time", SimpleNamespace(monotonic=lambda: 100))
    monkeypatch.setattr(refresh, "run_curl_refresh", lambda **kwargs: calls.append(kwargs) or 0)
    assert _scheduled(now=_at_1800()) == 0
    assert len(calls) == 1
    assert calls[0]["trigger"] == "scheduled-1800"
    assert calls[0]["business_date"] == "2026-10-10"
    assert calls[0]["deadline_monotonic"] == 340


@pytest.mark.parametrize("unsafe_target", ["result", "ledger"])
def test_scheduled_python_entry_refuses_c_drive_auth_outputs_before_any_operation(monkeypatch, capsys, unsafe_target):
    monkeypatch.setattr(refresh, "run_curl_refresh", _tripwire)
    kwargs = {}
    if unsafe_target == "result":
        kwargs["result_path"] = Path("C:/must-not-write/result.json")
    else:
        monkeypatch.setattr(core, "DEFAULT_LEDGER_PATH", Path("C:/must-not-write/ledger.jsonl"))
    assert _scheduled(now=_at_1800(), **kwargs) == 6
    assert "SCHEDULE_PATH_UNSAFE" in capsys.readouterr().err


def test_scheduled_cli_routes_only_to_automatic_entry(monkeypatch):
    calls = []
    monkeypatch.setattr(refresh, "run_scheduled_curl_refresh",
                        lambda **kwargs: calls.append(kwargs) or 4, raising=False)
    assert refresh.main(["--scheduled-refresh-curl", "--preview"]) == 4
    assert calls == [{"preview": True}]


def _registration(tmp_path, *, now="2026-10-09T17:30:00", mode="Apply", timezone_id="China Standard Time"):
    script = ROOT / "scripts" / "register_cnnc_curl_refresh_task.ps1"
    assert script.is_file(), "The scheduled refresh installer is missing"
    result = subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(ROOT / "tests" / "fixtures" / "cnnc_curl_task_registration.ps1"),
        "-ScriptPath", str(script), "-RepoRoot", str(ROOT),
        "-RuntimeRoot", str(tmp_path / "runtime"), "-Now", now, "-Mode", mode,
        "-TimezoneId", timezone_id,
    ], cwd=ROOT, capture_output=True, text=True, timeout=20, check=False)
    return result


@pytest.mark.parametrize("mode", ["Preview", "Default", "WhatIf"])
def test_installer_preview_and_whatif_never_register_or_start(tmp_path, mode):
    result = _registration(tmp_path, mode=mode)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.splitlines()[-1])
    assert report["Registered"] == []
    if mode != "WhatIf":
        assert report["ImportCalls"] == 0
        assert report["Plan"]["MultipleInstances"] == "IgnoreNew"
        assert report["Plan"]["WorkdayPolicy"] == "China statutory calendar including makeup workdays"


@pytest.mark.parametrize("now,want", [
    ("2026-10-09T17:59:00", "2026-10-09T18:00:00"),
    ("2026-10-09T18:00:00", "2026-10-10T18:00:00"),
    ("2026-10-09T23:59:00", "2026-10-10T18:00:00"),
])
def test_installer_registers_one_daily_1800_trigger_with_no_immediate_run(tmp_path, now, want):
    result = _registration(tmp_path, now=now)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.splitlines()[-1])
    assert len(report["Registered"]) == 1
    task = report["Registered"][0]
    assert task["TaskName"] == "CNNC-CurlRefresh-1800"
    assert task["Triggers"] == [{"Kind": "Daily", "StartBoundary": want}]
    assert task["Settings"]["MultipleInstances"] == "IgnoreNew"
    assert task["Settings"]["ExecutionTimeLimitSeconds"] == 360
    assert task["Settings"]["StartWhenAvailable"] is False
    assert task["Principal"]["LogonType"] == "Interactive"
    assert "-WindowStyle Hidden" in task["Action"]["Argument"]
    assert "run_cnnc_curl_refresh_scheduled.ps1" in task["Action"]["Argument"]


def test_installer_refuses_non_shanghai_system_timezone(tmp_path):
    result = _registration(tmp_path, mode="Preview", timezone_id="UTC")
    assert result.returncode != 0
    assert "China Standard Time" in result.stderr


def _runner(tmp_path, *, preview=False, child_code=4, writer_failed=False):
    script = ROOT / "scripts" / "run_cnnc_curl_refresh_scheduled.ps1"
    assert script.is_file(), "The bounded scheduled refresh runner is missing"
    repo = tmp_path / "fake repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "cnnc_auth_refresh.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'args': sys.argv[1:], 'temp': os.environ['TEMP'], "
        "'auth_dir': os.environ['CNNC_AUTH_DATA_DIR']}))\n"
        f"raise SystemExit({child_code})\n", encoding="utf-8",
    )
    (scripts / "cnnc_workday_calendar.json").write_text("{}", encoding="utf-8")
    runtime = tmp_path / "runtime"
    args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(script), "-RepoRoot", str(repo), "-RuntimeRoot", str(runtime),
            "-PythonExe", "E:\\Python314\\python.exe"]
    if writer_failed:
        args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(ROOT / "tests" / "fixtures" / "cnnc_curl_writer_failure.ps1"),
                "-ScriptPath", str(script), "-RepoRoot", str(repo), "-RuntimeRoot", str(runtime)]
    if preview:
        args.append("-Preview")
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=30, check=False)
    return result, repo, runtime


def test_runner_preview_does_not_launch_or_create_artifacts(tmp_path):
    result, _repo, runtime = _runner(tmp_path, preview=True)
    assert result.returncode == 0, result.stderr
    assert not runtime.exists()
    plan = json.loads(result.stdout)
    assert "--scheduled-refresh-curl" in plan["Arguments"]
    assert "--harvest" not in plan["Arguments"]
    assert plan["TimeoutSeconds"] == 300


def test_runner_preserves_failure_code_and_uses_only_e_drive(tmp_path):
    result, repo, runtime = _runner(tmp_path)
    assert result.returncode == 4, result.stderr
    logs = list((runtime / "logs").glob("*.log"))
    assert len(logs) == 1
    text = logs[0].read_text(encoding="utf-8")
    report = json.loads(text.splitlines()[0])
    assert "--scheduled-refresh-curl" in report["args"]
    assert "--refresh-curl" not in report["args"]
    assert report["temp"].startswith("E:\\")
    assert report["auth_dir"] == str(repo / "data")
    assert "CHILD_EXIT code=4" in text


def test_runner_preserves_writer_failure_code_without_writing_to_failed_writer(tmp_path):
    result, _repo, _runtime = _runner(tmp_path, writer_failed=True)
    assert result.returncode == 74, result.stderr


def test_runner_refuses_c_drive_runtime_before_any_launch(tmp_path):
    script = ROOT / "scripts" / "run_cnnc_curl_refresh_scheduled.ps1"
    assert script.is_file(), "The bounded scheduled refresh runner is missing"
    result = subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(script), "-Preview", "-RepoRoot", str(ROOT),
        "-RuntimeRoot", "C:\\must-not-write",
    ], cwd=ROOT, capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode != 0
    assert "E drive" in result.stderr


@pytest.mark.parametrize("script_name", [
    "register_cnnc_curl_refresh_task.ps1", "run_cnnc_curl_refresh_scheduled.ps1",
])
@pytest.mark.parametrize("target_drive", ["E", "C"])
@pytest.mark.parametrize("hide_alias", [False, True])
@pytest.mark.parametrize("alias_location", ["RuntimeRoot", "LogDirectory"])
def test_task_paths_follow_junction_targets_without_writing_through_them(tmp_path, script_name, target_drive, hide_alias, alias_location):
    args = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(ROOT / "tests" / "fixtures" / "cnnc_curl_task_junction.ps1"),
        "-ScriptPath", str(ROOT / "scripts" / script_name), "-RepoRoot", str(ROOT),
        "-TempRoot", str(tmp_path), "-TargetDrive", target_drive,
        "-AliasLocation", alias_location,
    ]
    if hide_alias:
        args.append("-HideAliasFromTestPath")
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=20, check=False)
    if target_drive == "E":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0, "An E-drive alias to C must fail before any write"
        assert "E drive" in result.stderr
    assert not (tmp_path / "actual-e-target" / "new-logs").exists()


@pytest.mark.parametrize("script_name", [
    "register_cnnc_curl_refresh_task.ps1", "run_cnnc_curl_refresh_scheduled.ps1",
])
def test_task_paths_reject_relative_link_reached_through_junction(tmp_path, script_name):
    result = subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(ROOT / "tests" / "fixtures" / "cnnc_curl_task_junction.ps1"),
        "-ScriptPath", str(ROOT / "scripts" / script_name), "-RepoRoot", str(ROOT),
        "-TempRoot", str(tmp_path), "-RelativeUnderJunction",
    ], cwd=ROOT, capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode != 0, "A relative link under a junction must not escape to C"
    assert "E drive" in result.stderr
    assert not list((tmp_path / "physical" / "deep" / "runtime").iterdir())
