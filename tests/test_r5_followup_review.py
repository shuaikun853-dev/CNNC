"""Regression tests for the 2026-12-23 R5 single-review follow-up.

Synthetic process strings only.  All Git repositories, SQLite fixtures and
Windows junctions are disposable E-drive pytest artifacts; production is never
read or modified.  These tests exercise actual backup/rehearsal files, actual
return values, actual logical entry points and actual side effects.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

_HERE = Path(__file__).resolve().parent
_MODULE_NAME = "_r5_followup_review_fixture_helpers"
_SPEC = importlib.util.spec_from_file_location(_MODULE_NAME, _HERE / "test_release_rollback.py")
assert _SPEC is not None and _SPEC.loader is not None
trr = importlib.util.module_from_spec(_SPEC)
sys.modules[_MODULE_NAME] = trr
_SPEC.loader.exec_module(trr)
mrr = trr.mrr


@pytest.fixture
def links():
    values: list[Path] = []
    yield values
    for link in reversed(values):
        try:
            if os.path.isjunction(link):
                os.rmdir(link)
        except OSError:
            pass


def _junction(link: Path, target: Path, links: list[Path]) -> None:
    import _winapi

    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    links.append(link)


def _rows(command: str, pid: int = 8801) -> list[dict]:
    return [{
        "pid": pid,
        "ppid": 1,
        "name": "powershell.exe" if any(op in command for op in (";", "&&", "||", "\n")) else "python.exe",
        "command_line": command,
    }]


def _marker_hits(root: Path, markers: tuple[bytes, ...]) -> list[str]:
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        if any(marker and marker in payload for marker in markers):
            hits.append(path.relative_to(root).as_posix())
    return hits


def _seed_repo_with_scripts(tmp_path: Path) -> tuple[Path, str, str]:
    repo, base, _old = trr._seed_repo(tmp_path)
    script = repo / "scripts" / "incremental_price_audit.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text("# harmless synthetic script path; never executed\n", encoding="utf-8")
    trr._git(repo, "add", "--", "scripts/incremental_price_audit.py")
    trr._git(repo, "commit", "-m", "R5 follow-up fixture: writer path")
    return repo, base, trr._git(repo, "rev-parse", "HEAD").stdout.strip()


def _run_cli_execute(monkeypatch, tmp_path: Path, backup: Path, repo: Path) -> tuple[int, dict]:
    monkeypatch.setattr(mrr, "collect_scheduled_task_states", lambda: trr._fake_states())
    monkeypatch.setattr(mrr, "collect_scheduled_tasks_with_xml", lambda: trr._fake_tasks())
    monkeypatch.setattr(mrr, "collect_processes", lambda: [])
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mrr.main([
            "rollback", "--execute", "--backup-dir", str(backup), "--prod-root", str(repo),
        ])
    return code, json.loads(out.getvalue())


# ---------------------------------------------------------------------------
# P1: deletion side of a patch must not reintroduce known sensitive content.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ignored_source", [True, False])
@pytest.mark.parametrize("variant", ["modify", "delete", "rename", "binary"])
def test_followup_sensitive_head_blob_is_excluded_from_backup_patch_before_write(
    tmp_path, ignored_source, variant
):
    repo, base, _deployed = trr._seed_repo(tmp_path)
    marker_text = "R5_FOLLOWUP_SENSITIVE_OLD_SIDE_8F31"
    marker = marker_text.encode("utf-8")
    filler = "\n".join(f"ordinary shared similarity line {i:02d}" for i in range(30)) + "\n"
    if variant == "binary":
        target_rel = "docs/temp_binary.bin"
        old_payload = b"\x00\x01BIN\xff" + marker + b"\x00TRAIL\xfe"
        new_payload = b"\x00\x01BIN\xffSAFE-REPLACEMENT\x00TRAIL\xfe"
    elif variant == "rename":
        target_rel = "docs/temp_notes.txt"
        old_payload = (marker_text + "\n" + filler).encode("utf-8")
        # Change only the marker line; the remaining 30 identical lines keep
        # Git's rename similarity above 40% while the new-side bytes are safe.
        new_payload = filler.encode("utf-8")
    else:
        target_rel = "docs/temp_notes.txt"
        old_payload = (marker_text + "\n").encode("utf-8")
        new_payload = b"safe replacement text\n"
    target = repo / target_rel
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(old_payload)
    control_rel = "docs/normal_control.txt"
    control = repo / control_rel
    control.write_text("before\n", encoding="utf-8")
    if ignored_source:
        ignore = repo / ".gitignore"
        ignore.write_text(ignore.read_text(encoding="utf-8") + "data/not_tracked_fixture.curl\n", encoding="utf-8")
        trr._git(repo, "add", "--", ".gitignore")
    trr._git(repo, "add", "--", target_rel, control_rel)
    trr._git(repo, "commit", "-m", "fixture: ordinary tracked file whose blob is known sensitive content")
    deployed = trr._git(repo, "rev-parse", "HEAD").stdout.strip()
    sensitive_source = repo / "data" / "not_tracked_fixture.curl"
    sensitive_source.write_bytes(old_payload)
    check = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-v", "data/not_tracked_fixture.curl"],
        capture_output=True, text=True, env=trr._git_env(),
    )
    if ignored_source:
        assert check.returncode == 0, check.stderr
    else:
        assert check.returncode != 0
    control.write_text("after\n", encoding="utf-8")
    trr._git(repo, "add", "--", control_rel)
    renamed_rel: str | None = None
    if variant == "modify":
        target.write_bytes(new_payload)
        trr._git(repo, "add", "--", target_rel)
    elif variant == "delete":
        trr._git(repo, "rm", "-q", target_rel)
    elif variant == "rename":
        renamed_rel = "docs/renamed_temp_notes.txt"
        trr._git(repo, "mv", target_rel, renamed_rel)
        renamed_path = repo / renamed_rel
        renamed_path.write_bytes(new_payload)
        trr._git(repo, "add", "--", renamed_rel)
        status_entries = mrr._status_entries(repo)
        assert any(
            "R" in item.get("code", "") and item.get("orig_path") == target_rel for item in status_entries
        ), status_entries
    elif variant == "binary":
        target.write_bytes(new_payload)
        trr._git(repo, "add", "--", target_rel)
    backup, result = trr._create_backup(tmp_path, repo, base, deployed)
    assert result["verification"]["ok"] is True, result["verification"].get("failures")
    patch_path = backup / "git-diff.patch"
    patch_bytes = patch_path.read_bytes()
    assert _marker_hits(backup, (marker,)) == []
    assert target_rel.encode("utf-8") not in patch_bytes
    assert b"docs/renamed_temp" not in patch_bytes
    manifest = json.loads((backup / mrr.MANIFEST_NAME).read_text(encoding="utf-8"))
    assert (renamed_rel or target_rel) in manifest["git"]["diff_excluded_sensitive"]
    # The ordinary control is still present in the patch and can be restored.
    assert (backup / "modified-working-files" / control_rel).read_text(encoding="utf-8") == "after\n"
    clone = tmp_path / "patch-checkout"
    subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(clone)],
        check=True, capture_output=True, env=trr._git_env(),
    )
    trr._git(clone, "reset", "--hard", deployed)
    trr._git(clone, "apply", "--binary", "--check", str(patch_path))
    trr._git(clone, "apply", "--binary", str(patch_path))
    assert (clone / control_rel).read_text(encoding="utf-8") == "after\n"


# ---------------------------------------------------------------------------
# P2: reset result uncertainty must be confirmed by safe read-only recheck and
# persisted as NOT_EXECUTED / EXECUTED / UNKNOWN rather than escaping.
# ---------------------------------------------------------------------------
def _install_reset_outcome_wrapper(monkeypatch, *, mode: str, calls: list[tuple], state: dict) -> None:
    real_git = mrr._git

    def wrapper(repo, *args, **kwargs):
        if args[:1] == ("reset",):
            calls.append(tuple(args))
            if mode == "timeout_before":
                raise subprocess.TimeoutExpired(["git", "reset"], 180)
            result = real_git(repo, *args, **kwargs)
            if mode == "timeout_after":
                state["mutated"] = result.returncode == 0
                raise subprocess.TimeoutExpired(["git", "reset"], 180)
            return result
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(mrr, "_git", wrapper)


@pytest.mark.parametrize(
    "mode,expected_executed,expected_state,expected_verdict,expected_ok",
    [
        ("timeout_before", False, "NOT_EXECUTED", "REFUSED", False),
        ("timeout_after", True, "EXECUTED", "ROLLBACK_INCOMPLETE", False),
    ],
)
def test_followup_reset_timeout_is_persisted_and_never_retried(
    tmp_path, monkeypatch, mode, expected_executed, expected_state, expected_verdict, expected_ok
):
    repo, base, deployed = trr._seed_repo(tmp_path)
    backup, _result = trr._create_backup(tmp_path, repo, base, deployed)
    calls: list[tuple] = []
    state = {"mutated": False}
    _install_reset_outcome_wrapper(monkeypatch, mode=mode, calls=calls, state=state)
    returncode, record = _run_cli_execute(monkeypatch, tmp_path, backup, repo)
    assert returncode != 0
    assert len(calls) == 1
    assert record["ok"] is expected_ok
    assert record["executed"] is expected_executed
    assert record["execution_state"] == expected_state
    assert record["reset_attempted"] is True
    assert record["reset_result_received"] is False
    assert record["reset_exception"]["type"] == "TimeoutExpired"
    assert record["git_returncode"] is None
    assert record["verdict"] == expected_verdict
    assert record["task_stop_count"] == record["task_start_count"] == 0
    actual_head = trr._git(repo, "rev-parse", "HEAD").stdout.strip()
    assert actual_head == (base if mode == "timeout_after" else deployed)
    assert record["preserved_local_modifications"] == []
    assert record["local_modifications_preserved"] is True
    assert record["database_untouched"] is True
    disk = json.loads((backup / "ROLLBACK_EXECUTED.json").read_text(encoding="utf-8"))
    assert disk == record


def test_followup_reset_result_lost_with_unreadable_identity_is_unknown_incomplete(
    tmp_path, monkeypatch
):
    repo, base, deployed = trr._seed_repo(tmp_path)
    backup, _result = trr._create_backup(tmp_path, repo, base, deployed)
    calls: list[tuple] = []
    state = {"mutated": False}
    _install_reset_outcome_wrapper(monkeypatch, mode="timeout_after", calls=calls, state=state)
    real_identity = mrr._filesystem_identity_matches

    def identity_after_reset(path, identity):
        if state["mutated"]:
            return False
        return real_identity(path, identity)

    monkeypatch.setattr(mrr, "_filesystem_identity_matches", identity_after_reset)
    returncode, record = _run_cli_execute(monkeypatch, tmp_path, backup, repo)
    assert returncode != 0
    assert len(calls) == 1
    assert record["ok"] is False
    assert record["executed"] is None
    assert record["execution_state"] == "UNKNOWN"
    assert record["reset_attempted"] is True
    assert record["reset_result_received"] is False
    assert record["verdict"] == "ROLLBACK_INCOMPLETE"
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert trr._git(repo, "rev-parse", "HEAD").stdout.strip() == base
    disk = json.loads((backup / "ROLLBACK_EXECUTED.json").read_text(encoding="utf-8"))
    assert disk == record


# ---------------------------------------------------------------------------
# P2: external runtime-root with only a shared business-date junction must
# still be recognized, using the real date/state/lock layout.
# ---------------------------------------------------------------------------
def _external_script(tmp_path: Path, basename: str) -> Path:
    script = tmp_path / "other-repo" / "scripts" / basename
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# harmless synthetic external entry; never executed\n", encoding="utf-8")
    return script


def _shanghai_today() -> str:
    return datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()


def _assert_blocked(rows: list[dict], repo: Path, runtime: Path) -> None:
    assert {item["pid"] for item in mrr.writer_process_candidates(
        rows, prod_root=repo, runtime_root=runtime
    )} == {8801}
    snapshot = mrr.build_process_snapshot(rows, prod_root=repo, runtime_root=runtime)
    assert {item["pid"] for item in snapshot["writer_candidates"]} == {8801}


def _assert_allowed(rows: list[dict], repo: Path, runtime: Path) -> None:
    assert mrr.writer_process_candidates(rows, prod_root=repo, runtime_root=runtime) == []
    snapshot = mrr.build_process_snapshot(rows, prod_root=repo, runtime_root=runtime)
    assert snapshot["writer_candidates"] == []


def test_followup_shared_business_date_junction_is_blocked_for_explicit_and_default_dates(
    tmp_path, links
):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    prod_runtime = repo / "runtime" / "incremental_price_audit"
    backup, _result = trr._create_backup(tmp_path, repo, base, deployed)
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    explicit_date = trr.BUSINESS_DATE
    prod_day = prod_runtime / explicit_date
    # Explicit date: only <external-runtime>/<date> is a junction to production.
    ext_runtime = tmp_path / "external-date-runtime"
    _junction(ext_runtime / explicit_date, prod_day, links)
    explicit_command = (
        f'python "{ext_script}" tick --runtime-root "{ext_runtime}" '
        f'--business-date "{explicit_date}"'
    )
    explicit_rows = _rows(explicit_command)
    _assert_blocked(explicit_rows, repo, prod_runtime)
    pre = trr._precheck(backup, repo, process_collector=lambda: explicit_rows)
    assert pre["ok"] is False
    assert "no_writer_process" in trr._failed_names(pre)
    # Default date: omitted --business-date resolves in Asia/Shanghai.
    today = _shanghai_today()
    today_dir = prod_runtime / today
    today_dir.mkdir(parents=True, exist_ok=True)
    default_runtime = tmp_path / "external-default-date-runtime"
    _junction(default_runtime / today, today_dir, links)
    default_command = f'python "{ext_script}" tick --runtime-root "{default_runtime}"'
    default_rows = _rows(default_command)
    _assert_blocked(default_rows, repo, prod_runtime)
    # Different declared date: the production junction is not the effective target.
    other_day = prod_runtime / explicit_date
    declared = "2099-01-02"
    different_runtime = tmp_path / "external-different-date-runtime"
    (different_runtime / declared).mkdir(parents=True, exist_ok=True)
    _junction(different_runtime / "2099-01-03", other_day, links)
    different_command = (
        f'python "{ext_script}" tick --runtime-root "{different_runtime}" '
        f'--business-date "{declared}"'
    )
    _assert_allowed(_rows(different_command), repo, prod_runtime)
    # Fully independent external root remains allowed.
    independent_runtime = tmp_path / "independent-date-runtime"
    (independent_runtime / explicit_date).mkdir(parents=True, exist_ok=True)
    independent_command = (
        f'python "{ext_script}" tick --runtime-root "{independent_runtime}" '
        f'--business-date "{explicit_date}"'
    )
    independent_rows = _rows(independent_command)
    _assert_allowed(independent_rows, repo, prod_runtime)
    assert trr._precheck(backup, repo, process_collector=lambda: independent_rows)["ok"] is True


@pytest.mark.parametrize("bad_root", ["relative\\runtime", "%CNNC_RUNTIME_ROOT%", ""])
def test_followup_unparseable_runtime_destination_is_blocked(tmp_path, bad_root):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    prod_runtime = repo / "runtime" / "incremental_price_audit"
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    command = (
        f'python "{ext_script}" tick --runtime-root "{bad_root}" '
        f'--business-date "{trr.BUSINESS_DATE}"'
    )
    _assert_blocked(_rows(command), repo, prod_runtime)


@pytest.mark.parametrize("kind", ["dispatch", "incremental_wrapper", "dispatch_wrapper"])
def test_followup_date_junction_is_blocked_for_other_real_runtime_consumers(
    tmp_path, links, kind
):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    prod_runtime = repo / "runtime" / "incremental_price_audit"
    ext_runtime = tmp_path / f"external-{kind}-runtime"
    effective_date = _shanghai_today() if kind.endswith("wrapper") else trr.BUSINESS_DATE
    (prod_runtime / effective_date).mkdir(parents=True, exist_ok=True)
    _junction(ext_runtime / effective_date, prod_runtime / effective_date, links)
    if kind == "dispatch":
        script = _external_script(tmp_path, "customer_prewarm_dispatch.py")
        command = (
            f'python "{script}" --business-date "{trr.BUSINESS_DATE}" '
            f'--runtime-root "{ext_runtime}"'
        )
    elif kind == "incremental_wrapper":
        wrapper = tmp_path / "other-repo" / "scripts" / "run_incremental_price_audit_scheduled.ps1"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text("# harmless synthetic wrapper\n", encoding="utf-8")
        command = f'powershell.exe -File "{wrapper}" -RuntimeRoot "{ext_runtime}"'
    else:
        wrapper = tmp_path / "other-repo" / "scripts" / "run_customer_prewarm_dispatch_scheduled.ps1"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text("# harmless synthetic wrapper\n", encoding="utf-8")
        command = f'powershell.exe -File "{wrapper}" -RuntimeRoot "{ext_runtime}"'
    _assert_blocked(_rows(command), repo, prod_runtime)


def test_followup_shared_date_junction_refuses_initial_precheck_with_zero_side_effects(
    tmp_path, links, monkeypatch
):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    prod_runtime = repo / "runtime" / "incremental_price_audit"
    backup, _result = trr._create_backup(tmp_path, repo, base, deployed)
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    ext_runtime = tmp_path / "external-initial-runtime"
    _junction(ext_runtime / trr.BUSINESS_DATE, prod_runtime / trr.BUSINESS_DATE, links)
    rows = _rows(
        f'python "{ext_script}" tick --runtime-root "{ext_runtime}" '
        f'--business-date "{trr.BUSINESS_DATE}"'
    )
    resets = trr._count_reset_calls(monkeypatch)
    db = prod_runtime / trr.BUSINESS_DATE / "state.sqlite3"
    db_before = trr._sha(db)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=trr._fake_states,
        process_collector=lambda: rows,
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["verdict"] == "REFUSED"
    assert "no_writer_process" in {item["name"] for item in record["precheck"]["failures"]}
    assert resets == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert trr._git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert trr._sha(db) == db_before
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()


def test_followup_shared_date_junction_refuses_final_recheck_before_reset(
    tmp_path, links, monkeypatch
):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    prod_runtime = repo / "runtime" / "incremental_price_audit"
    backup, _result = trr._create_backup(tmp_path, repo, base, deployed)
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    ext_runtime = tmp_path / "external-final-runtime"
    _junction(ext_runtime / trr.BUSINESS_DATE, prod_runtime / trr.BUSINESS_DATE, links)
    rows = _rows(
        f'python "{ext_script}" tick --runtime-root "{ext_runtime}" '
        f'--business-date "{trr.BUSINESS_DATE}"'
    )
    calls = {"n": 0}

    def collector():
        calls["n"] += 1
        return [] if calls["n"] == 1 else rows

    resets = trr._count_reset_calls(monkeypatch)
    db = prod_runtime / trr.BUSINESS_DATE / "state.sqlite3"
    db_before = trr._sha(db)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=trr._fake_states,
        process_collector=collector,
    )
    assert calls["n"] >= 2
    assert record["ok"] is False and record["executed"] is False
    assert record["verdict"] == "REFUSED"
    assert record["error_code"] == "PRECONDITION_CHANGED_BEFORE_RESET"
    final = record.get("final_precondition_recheck") or {}
    assert "no_writer_process" in {item["name"] for item in final.get("failures", [])}
    assert resets == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert trr._git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert trr._sha(db) == db_before
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()
