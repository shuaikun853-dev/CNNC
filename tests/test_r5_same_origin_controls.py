"""R5 main-agent same-origin counterexamples (synthetic process strings only).

These tests cover related branches of the same three shared mechanisms:
* explicit write-target arguments other than --runtime-root (G3 pattern);
* a read-only input path that must not taint an independent external write (G4 pattern);
* malformed status rename records must fail closed before backup output (G1 pattern).

No synthetic command is executed.  Every temp repository/junction is below the
E-drive pytest basetemp; production is never read or modified.
"""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_MODULE_NAME = "_r5_same_origin_fixture_helpers"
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


def _rows(command: str, pid: int = 8510) -> list[dict]:
    return [{
        "pid": pid,
        "ppid": 1,
        "name": "powershell.exe" if any(op in command for op in (";", "&&", "||", "\n")) else "python.exe",
        "command_line": command,
    }]


def _external_script(tmp_path: Path, basename: str) -> Path:
    script = tmp_path / "other-repo" / "scripts" / basename
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# harmless synthetic external entry; never executed\n", encoding="utf-8")
    return script


def _writer_pids(command: str, repo: Path, runtime: Path) -> set[int]:
    return {item["pid"] for item in mrr.writer_process_candidates(
        _rows(command), prod_root=repo, runtime_root=runtime
    )}


def test_r5_related_external_approve_output_dir_alias_to_runtime_blocks(tmp_path, links):
    repo, _base, _deployed = trr._seed_repo(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    out_alias = tmp_path / "output-alias"
    _junction(out_alias, runtime, links)
    script = _external_script(tmp_path, "approve_saas_audit_excel.py")
    blocked = (
        f'python "{script}" --execute --input-xlsx x.xlsx '
        f'--output-dir "{out_alias}"'
    )
    safe_out = tmp_path / "external-output"
    safe_out.mkdir()
    allowed = (
        f'python "{script}" --execute --input-xlsx x.xlsx '
        f'--output-dir "{safe_out}"'
    )
    assert _writer_pids(blocked, repo, runtime) == {8510}, blocked
    assert _writer_pids(allowed, repo, runtime) == set(), allowed


def test_r5_related_scan_dry_run_prod_cache_input_does_not_taint_external_write(
    tmp_path,
):
    repo, _base, _deployed = trr._seed_repo(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    prod_cache = runtime / "shared_crawl_cache.sqlite3"
    script = _external_script(tmp_path, "customer_prewarm_scan.py")
    ext_runtime = tmp_path / "external" / "runtime"
    ext_sandbox = tmp_path / "external" / "sandbox"
    ext_json = tmp_path / "external" / "summary.json"
    command = (
        f'python "{script}" --runtime-root "{ext_runtime}" --dry-run '
        f'--sandbox-root "{ext_sandbox}" --cache-path "{prod_cache}" '
        f'--json-output "{ext_json}" --skip-detail'
    )
    assert _writer_pids(command, repo, runtime) == set(), command
    # In a non-dry-run invocation the same --cache-path really is a write target.
    non_dry = (
        f'python "{script}" --runtime-root "{ext_runtime}" '
        f'--cache-path "{prod_cache}" --json-output "{ext_json}"'
    )
    assert _writer_pids(non_dry, repo, runtime) == {8510}, non_dry


@pytest.mark.parametrize("target_option", ["-RuntimeRoot", "-RepoRoot"])
def test_r5_related_external_scheduled_wrapper_alias_targets_block(
    tmp_path, links, target_option
):
    repo, _base, _deployed = trr._seed_repo(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    script = _external_script(tmp_path, "run_incremental_price_audit_scheduled.ps1")
    alias = tmp_path / ("prod-alias-" + target_option[1:])
    _junction(alias, repo, links)
    command = f'powershell -NoProfile -File "{script}" {target_option} "{alias}"'
    assert _writer_pids(command, repo, runtime) == {8510}, command
    safe_repo = tmp_path / "external-safe-repo"
    safe_repo.mkdir()
    safe_runtime = tmp_path / "external-safe-runtime"
    safe_runtime.mkdir()
    safe_target = safe_repo if target_option == "-RepoRoot" else safe_runtime
    allowed = f'powershell -NoProfile -File "{script}" {target_option} "{safe_target}"'
    assert _writer_pids(allowed, repo, runtime) == set(), allowed


@pytest.mark.parametrize(
    "subcommand,option,leaf",
    [
        ("finalize", "--output", "final.xlsx"),
        ("export-review", "--output-path", "review.json"),
    ],
)
def test_r5_related_external_incremental_explicit_output_alias_blocks(
    tmp_path, links, subcommand, option, leaf
):
    repo, _base, _deployed = trr._seed_repo(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    script = _external_script(tmp_path, "incremental_price_audit.py")
    alias = tmp_path / "runtime-alias-for-output"
    _junction(alias, runtime, links)
    command = (
        f'python "{script}" {subcommand} --runtime-root "{tmp_path / "ext-runtime"}" '
        f'{option} "{alias / leaf}"'
    )
    assert _writer_pids(command, repo, runtime) == {8510}, command


def test_r5_related_truncated_status_rename_record_fails_closed_before_backup(
    tmp_path, monkeypatch
):
    repo, base, deployed = trr._seed_repo(tmp_path)
    real_git = mrr._git

    def malformed_status(repo_arg, *args, **kwargs):
        if args[:1] == ("status",) and "--porcelain=v1" in args and "-z" in args:
            return subprocess.CompletedProcess(
                args, 0, b"R  docs/new.txt\0", b""
            )
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(mrr, "_git", malformed_status)
    with pytest.raises(mrr.RollbackError):
        trr._create_backup(tmp_path, repo, base, deployed)
    assert not (tmp_path / "backup").exists()


def test_r5_related_ordinary_staged_rename_is_reversible_and_overlay_consistent(
    tmp_path,
):
    # Backup patch: a normal staged rename must include both endpoints, because
    # git diff --no-renames only emits a deletion/addition pair when both paths
    # are in the pathspec.  Omitting orig_path leaves the old file on restore.
    repo, base, deployed = trr._seed_repo(tmp_path)
    old_rel = "app/service.py"
    new_rel = "app/renamed_service.py"
    trr._git(repo, "mv", old_rel, new_rel)
    backup, result = trr._create_backup(tmp_path, repo, base, deployed)
    assert result["verification"]["ok"] is True
    patch = backup / "git-diff.patch"
    patch_bytes = patch.read_bytes()
    assert b"deleted file mode" in patch_bytes and old_rel.encode("utf-8") in patch_bytes
    assert b"new file mode" in patch_bytes and new_rel.encode("utf-8") in patch_bytes
    clone = tmp_path / "ordinary-rename-patch-checkout"
    restored = subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(clone)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=trr._git_env(),
    )
    assert restored.returncode == 0, restored.stderr
    trr._git(clone, "reset", "--hard", deployed)
    trr._git(clone, "apply", "--binary", str(patch))
    assert not (clone / old_rel).exists()
    assert (clone / new_rel).read_text(encoding="utf-8") == "VALUE = 2\n"

    # Rehearsal dirty overlay: the same ordinary staged rename must remove the
    # archived old path and copy the staged new path, not leave both files.
    holder = tmp_path / "rehearsal-overlay"
    holder.mkdir()
    repo2, old_sha, candidate_sha = trr._seed_rehearsal_repo(holder)
    overlay_old_rel = "app/services/new_feature.py"
    renamed_rel = "app/services/renamed_overlay.py"
    trr._git(repo2, "mv", overlay_old_rel, renamed_rel)
    db = trr._seed_rehearsal_db(holder)
    report = trr._run_rehearsal(
        holder,
        repo2,
        old_sha,
        candidate_sha,
        db,
        work_dir=holder / "work",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    tree = Path(report["work_dir"]) / "candidate-tree"
    assert not (tree / overlay_old_rel).exists()
    assert (tree / renamed_rel).exists()


# ---------------------------------------------------------------------------
# Post-audit remediation regressions (all synthetic commands are strings).
# ---------------------------------------------------------------------------
def _seed_repo_with_scripts(tmp_path: Path) -> tuple[Path, str, str]:
    repo, base, _old_deployed = trr._seed_repo(tmp_path)
    script = repo / "scripts" / "incremental_price_audit.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text("# harmless synthetic writer path; never executed\n", encoding="utf-8")
    trr._git(repo, "add", "--", "scripts/incremental_price_audit.py")
    trr._git(repo, "commit", "-m", "R5 audit fixture: writer script path")
    deployed = trr._git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, base, deployed


def test_r5_audit_ignored_sensitive_source_outside_known_dirs_backup(tmp_path):
    repo, base, deployed = trr._seed_repo(tmp_path)
    marker = "HARMLESS_R5_AUDIT_IGNORED_SOURCE_BACKUP_7D11"
    source = repo / "runtime" / "refresh_token_notes.txt"
    source.parent.mkdir(exist_ok=True)
    source.write_text(f"COOKIE={marker}\n", encoding="utf-8")
    destination = repo / "docs" / "handoff-summary.txt"
    destination.parent.mkdir(exist_ok=True)
    destination.write_bytes(source.read_bytes())
    trr._git(repo, "add", "--", "docs/handoff-summary.txt")
    (repo / "app" / "service.py").write_text(
        "VALUE = 2\n# HARMLESS_R5_AUDIT_NORMAL_CONTROL\n", encoding="utf-8"
    )
    backup, result = trr._create_backup(tmp_path, repo, base, deployed)
    assert result["verification"]["ok"] is True
    trr._assert_no_secret_anywhere(backup, (marker,))
    assert not (backup / "modified-working-files" / "docs" / "handoff-summary.txt").exists()
    assert (backup / "modified-working-files" / "app" / "service.py").is_file()


def test_r5_audit_ignored_sensitive_source_outside_known_dirs_rehearsal(tmp_path):
    repo, old, _candidate = trr._seed_rehearsal_repo(tmp_path)
    (repo / ".gitignore").write_text("runtime/\n", encoding="utf-8")
    trr._git(repo, "add", "--", ".gitignore")
    trr._git(repo, "commit", "-m", "R5 audit fixture: ignored runtime")
    candidate = trr._git(repo, "rev-parse", "HEAD").stdout.strip()
    marker = "HARMLESS_R5_AUDIT_IGNORED_SOURCE_REHEARSAL_9C42"
    (repo / "runtime").mkdir(exist_ok=True)
    source = repo / "runtime" / "refresh_token_notes.txt"
    source.write_text(f"COOKIE={marker}\n", encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    destination = repo / "docs" / "handoff-summary.txt"
    destination.write_bytes(source.read_bytes())
    ordinary = repo / "docs" / "ordinary-new.txt"
    ordinary.write_text("HARMLESS_R5_AUDIT_ORDINARY\n", encoding="utf-8")
    db = trr._seed_rehearsal_db(tmp_path)
    report = trr._run_rehearsal(
        tmp_path,
        repo,
        old,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-ignored-audit",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    trr._assert_no_secret_anywhere(Path(report["work_dir"]), (marker,))
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay["docs/handoff-summary.txt"]["action"] == "excluded_sensitive"
    assert overlay["docs/ordinary-new.txt"]["action"] == "copied"
    assert (Path(report["work_dir"]) / "candidate-tree" / "docs" / "ordinary-new.txt").is_file()


def test_r5_audit_incremental_write_option_unique_abbreviation_blocks(
    tmp_path,
):
    repo, _base, _deployed = trr._seed_repo(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    script = _external_script(tmp_path, "incremental_price_audit.py")
    prod_out = runtime / "2026-12-17" / "abbrev-output.xlsx"
    for subcommand, option, equals in [
        ("force-finalize", "--out", False),
        ("force-finalize", "--outp", False),
        ("finalize", "--out", False),
        ("export-review", "--out", False),
        ("export-review", "--outp", False),
        ("force-finalize", "--out", True),
        ("export-review", "--outp", True),
    ]:
        target = f"{option}={prod_out}" if equals else f'{option} "{prod_out}"'
        command = f'python "{script}" {subcommand} {target}'
        assert _writer_pids(command, repo, runtime) == {8510}, command
        ext_out = tmp_path / "external-output" / "out.xlsx"
        safe_target = f"{option}={ext_out}" if equals else f'{option} "{ext_out}"'
        allowed = f'python "{script}" {subcommand} {safe_target}'
        assert _writer_pids(allowed, repo, runtime) == set(), allowed


def test_r5_audit_tick_uppercase_header_flag_does_not_hide_writer(tmp_path):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    script = repo / "scripts" / "incremental_price_audit.py"
    command = f'python "{script}" tick -H "Authorization: Basic dXNlcjpwYXNzLXNlY3JldA=="'
    assert _writer_pids(command, repo, runtime) == {8510}
    backup, _ = trr._create_backup(tmp_path, repo, base, deployed)
    report = trr._precheck(
        backup,
        repo,
        process_collector=lambda: _rows(command),
    )
    assert report["ok"] is False
    assert "no_writer_process" in trr._failed_names(report)


def test_r5_audit_attached_m_writer_module_is_blocked_and_readonly_control_allowed(
    tmp_path,
):
    repo, _base, _deployed = trr._seed_repo(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    assert _writer_pids("python -mscripts.incremental_price_audit tick", repo, runtime) == {8510}
    assert _writer_pids("python -mcustomer_prewarm_dispatch --plan-only", repo, runtime) == set()
    assert _writer_pids("python -mjson.tool --help", repo, runtime) == set()


def test_r5_audit_encoded_powershell_writer_wrapper_is_decoded_and_blocked(tmp_path):
    repo, base, deployed = _seed_repo_with_scripts(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    payload = f"& '{ext_script}' tick --runtime-root '{runtime}'"
    encoded = base64.b64encode(payload.encode("utf-16-le")).decode("ascii")
    backup, _ = trr._create_backup(tmp_path, repo, base, deployed)
    for switch_index, switch in enumerate(("-EncodedCommand", "-ec", "-enc")):
        command = f"pwsh -NoProfile {switch} {encoded}"
        rows = _rows(command, pid=8515 + switch_index)
        assert {item["pid"] for item in mrr.writer_process_candidates(
            rows, prod_root=repo, runtime_root=runtime
        )} == {8515 + switch_index}, switch
        snapshot = mrr.build_process_snapshot(rows, prod_root=repo, runtime_root=runtime)
        assert {item["pid"] for item in snapshot["writer_candidates"]} == {8515 + switch_index}
    rows = _rows(f"pwsh -NoProfile -EncodedCommand {encoded}", pid=8515)
    report = trr._precheck(backup, repo, process_collector=lambda: rows)
    assert report["ok"] is False
    assert "no_writer_process" in trr._failed_names(report)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=trr._fake_states,
        process_collector=lambda: rows,
    )
    assert record["executed"] is False and record["ok"] is False
    assert trr._git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_r5_audit_powershell_scriptblock_does_not_hide_nested_writer(tmp_path):
    repo, _base, _deployed = _seed_repo_with_scripts(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    command = (
        'powershell -NoProfile -Command "1 | Where-Object '
        f'{{ python \'{ext_script}\' tick --runtime-root \'{runtime}\' }}"'
    )
    rows = _rows(command, pid=8519)
    assert {item["pid"] for item in mrr.writer_process_candidates(
        rows, prod_root=repo, runtime_root=runtime
    )} == {8519}, command
    snapshot = mrr.build_process_snapshot(rows, prod_root=repo, runtime_root=runtime)
    assert {item["pid"] for item in snapshot["writer_candidates"]} == {8519}


def test_r5_audit_powershell_command_then_encoded_combination_is_not_dropped(
    tmp_path,
):
    repo, _base, _deployed = _seed_repo_with_scripts(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    ext_script = _external_script(tmp_path, "incremental_price_audit.py")
    benign = base64.b64encode("Write-Output 'R5_AUDIT_BENIGN'".encode("utf-16-le")).decode("ascii")
    payload = (
        f"python '{ext_script}' tick --runtime-root '{runtime}' #"
    )
    command = (
        'powershell -NoProfile -NonInteractive -Command '
        f'"{payload}" -EncodedCommand {benign}'
    )
    rows = _rows(command, pid=8517)
    assert {item["pid"] for item in mrr.writer_process_candidates(
        rows, prod_root=repo, runtime_root=runtime
    )} == {8517}, command
    snapshot = mrr.build_process_snapshot(rows, prod_root=repo, runtime_root=runtime)
    assert {item["pid"] for item in snapshot["writer_candidates"]} == {8517}
    # Benign encoded-only control remains non-writer.
    benign_only = f"pwsh -NoProfile -EncodedCommand {benign}"
    assert mrr.writer_process_candidates(
        _rows(benign_only, pid=8518), prod_root=repo, runtime_root=runtime
    ) == []


def test_r5_audit_readonly_git_show_and_get_content_are_not_writers(tmp_path):
    repo, _base, _deployed = _seed_repo_with_scripts(tmp_path)
    runtime = repo / "runtime" / "incremental_price_audit"
    script = repo / "scripts" / "incremental_price_audit.py"
    commands = [
        f'git -C "{repo}" show HEAD:scripts/incremental_price_audit.py',
        f'powershell -NoProfile -Command "Get-Content \'{script}\'"',
    ]
    for command in commands:
        rows = _rows(command, pid=8516)
        assert mrr.writer_process_candidates(
            rows, prod_root=repo, runtime_root=runtime
        ) == [], command
        snapshot = mrr.build_process_snapshot(
            rows, prod_root=repo, runtime_root=runtime
        )
        assert snapshot["writer_candidates"] == [], command


def _run_cli_rollback(
    monkeypatch,
    *,
    backup: Path,
    rows: list[dict],
) -> tuple[int, dict]:
    monkeypatch.setattr(mrr, "collect_scheduled_task_states", lambda: list(rows))
    monkeypatch.setattr(mrr, "collect_processes", lambda: [])
    monkeypatch.setattr(mrr, "collect_scheduled_tasks_with_xml", lambda: list(rows))
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        returncode = mrr.main(
            [
                "rollback",
                "--execute",
                "--backup-dir",
                str(backup),
                "--restart-dashboard-task",
                "CNNC-Dashboard-ReadOnly",
                "--health-url",
                "http://127.0.0.1:9/r5-audit-unused-health",
            ]
        )
    return returncode, json.loads(stdout.getvalue())


def test_r5_audit_restart_timeout_after_reset_still_reports_incomplete_and_persists(
    tmp_path, links, monkeypatch
):
    info = trr._r4_make_alias_backup(tmp_path, links)
    repo, backup, base, deployed = (
        info["repo_a"],
        info["backup"],
        info["base"],
        info["deployed"],
    )
    rows = trr._dashboard_restart_rows(repo)
    resets = trr._count_reset_calls(monkeypatch)
    real_run = mrr._run

    def timeout_start_task(args, **kwargs):
        if any("Start-ScheduledTask" in str(item) for item in args):
            raise subprocess.TimeoutExpired(list(args), kwargs.get("timeout", 120))
        return real_run(args, **kwargs)

    monkeypatch.setattr(mrr, "_run", timeout_start_task)
    live = trr._r4_live_a(info)
    live_before = trr._sha(live)
    returncode, record = _run_cli_rollback(
        monkeypatch, backup=backup, rows=rows
    )
    assert len(resets) == 1
    assert trr._git(repo, "rev-parse", "HEAD").stdout.strip() == base
    assert record.get("executed") is True
    assert record.get("ok") is False
    assert record.get("verdict") == "ROLLBACK_INCOMPLETE"
    assert returncode not in (0, None)
    assert record.get("dashboard_restart", {}).get("restarted") is False
    assert record.get("dashboard_restart", {}).get("error_type") == "TimeoutExpired"
    disk = json.loads((backup / "ROLLBACK_EXECUTED.json").read_text(encoding="utf-8"))
    assert disk == record
    assert trr._sha(live) == live_before
