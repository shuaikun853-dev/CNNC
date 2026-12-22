"""R4 main-agent independent rollback counterexamples.

Process strings are synthetic data only and are never executed.  Temporary
Git repositories and junctions live exclusively below pytest's E-drive
basetemp.  No production path, scheduled task, or real credential is touched.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_MODULE_NAME = "_r4_main_rollback_fixture_helpers"
_SPEC = importlib.util.spec_from_file_location(
    _MODULE_NAME, _HERE / "test_release_rollback.py"
)
assert _SPEC is not None and _SPEC.loader is not None
trr = importlib.util.module_from_spec(_SPEC)
sys.modules[_MODULE_NAME] = trr
_SPEC.loader.exec_module(trr)
mrr = trr.mrr


def _make_junction(link: Path, target: Path, links: list[Path]) -> None:
    import _winapi

    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    links.append(link)


def _cleanup_junctions(links: list[Path]) -> None:
    for link in reversed(links):
        try:
            if os.path.isjunction(link):
                os.rmdir(link)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# F2: historical sensitive path is edited after rename
# ---------------------------------------------------------------------------
def test_r4_main_backup_excludes_edited_renamed_sensitive_and_keeps_unicode_safe(tmp_path):
    repo, base, _old_deployed = trr._seed_repo(tmp_path)
    git = trr._git
    (repo / "docs").mkdir()
    git(repo, "mv", "data/latest_saas.curl", "docs/说明样本.txt")
    normal = repo / "docs" / "普通 中文.txt"
    normal.write_text("普通中文基线\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "fixture: rename sensitive source to ordinary unicode path")
    deployed = git(repo, "rev-parse", "HEAD").stdout.strip()

    secret_marker = "R4_MAIN_F2_BACKUP_SECRET_7a1c"
    safe_modified = "R4_MAIN_F2_SAFE_MODIFIED_8b2d"
    safe_staged = "R4_MAIN_F2_SAFE_STAGED_9c3e"
    with (repo / "docs" / "说明样本.txt").open("a", encoding="utf-8") as fh:
        fh.write(f"\ncomment={secret_marker}\n")
    with normal.open("a", encoding="utf-8") as fh:
        fh.write(f"note={safe_modified}\n")
    staged = repo / "docs" / "暂存 新增.txt"
    staged.write_text(f"staged={safe_staged}\n", encoding="utf-8")
    git(repo, "add", "docs/暂存 新增.txt")

    backup, result = trr._create_backup(
        tmp_path, repo, base, deployed, backup_dir=tmp_path / "backup-r4-main"
    )
    assert result["verification"]["ok"] is True
    leaks = [
        path.relative_to(backup).as_posix()
        for path in backup.rglob("*")
        if path.is_file() and secret_marker.encode("utf-8") in path.read_bytes()
    ]
    assert leaks == [], f"sensitive marker leaked into actual backup artifacts: {leaks}"

    # Ordinary Unicode tracked/staged additions are not collateral damage.
    copied = backup / "modified-working-files" / "docs" / "普通 中文.txt"
    copied_staged = backup / "modified-working-files" / "docs" / "暂存 新增.txt"
    assert safe_modified in copied.read_text(encoding="utf-8")
    assert safe_staged in copied_staged.read_text(encoding="utf-8")
    patch = (backup / "git-diff.patch").read_bytes()
    assert safe_modified.encode("utf-8") in patch
    assert safe_staged.encode("utf-8") in patch
    assert r"docs/\350\257\264\346\230\216\346\240\267\346\234\254.txt".encode("ascii") not in patch


def test_r4_main_rehearsal_editing_renamed_sensitive_leaks_no_marker(tmp_path):
    repo, old, original_candidate = trr._seed_rehearsal_repo(tmp_path)
    git = trr._git
    git(repo, "checkout", old)
    (repo / "data").mkdir(exist_ok=True)
    secret_marker = "R4_MAIN_F2_REHEARSAL_SECRET_5d4f"
    (repo / "data" / "latest_saas.curl").write_text(
        f"Cookie={secret_marker}\n", encoding="utf-8"
    )
    git(repo, "add", "-f", "data/latest_saas.curl")
    git(repo, "commit", "-m", "old fixture with harmless sensitive marker")
    (repo / "资料").mkdir(exist_ok=True)
    final_rel = "资料/最终 名称.log"
    git(repo, "mv", "data/latest_saas.curl", final_rel)
    git(repo, "commit", "-m", "rename to ordinary Chinese path")
    rollback_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "cherry-pick", original_candidate)
    candidate = git(repo, "rev-parse", "HEAD").stdout.strip()

    # The exact R3 counterexample: only append an ordinary comment after rename.
    with (repo / final_rel).open("a", encoding="utf-8") as fh:
        fh.write(f"\nnormal-looking edit {secret_marker}\n")
    safe_rel = "docs/普通 保留说明.txt"
    safe_marker = "R4_MAIN_F2_REHEARSAL_SAFE_6e5a"
    (repo / "docs").mkdir(exist_ok=True)
    (repo / safe_rel).write_text(f"safe={safe_marker}\n", encoding="utf-8")
    db = trr._seed_rehearsal_db(tmp_path)

    report = trr._run_rehearsal(
        tmp_path,
        repo,
        rollback_sha,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-r4-main",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report.get("failures")
    work = Path(report["work_dir"])
    leaks = [
        path.relative_to(work).as_posix()
        for path in work.rglob("*")
        if path.is_file() and secret_marker.encode("utf-8") in path.read_bytes()
    ]
    assert leaks == [], f"sensitive marker leaked into rehearsal products: {leaks}"
    candidate_tree = work / "candidate-tree"
    assert not (candidate_tree / final_rel).exists()
    assert safe_marker in (candidate_tree / safe_rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# F3: logical prod-root junction retarget
# ---------------------------------------------------------------------------
def test_r4_main_root_alias_retarget_default_precheck_and_execute_refuse_safely(
    tmp_path, monkeypatch
):
    repo_a, base, deployed = trr._seed_repo(tmp_path)
    # The alias spelling must not merely be a textual prefix of the resolved
    # repo path, otherwise the old substring heuristic would hide the defect.
    alias = tmp_path / "deployment-alias"
    links: list[Path] = []
    try:
        _make_junction(alias, repo_a, links)
        backup, result = trr._create_backup(
            tmp_path, alias, base, deployed, backup_dir=tmp_path / "backup-root-alias"
        )
        binding = result["manifest"]["runtime_binding"]
        assert Path(binding["logical_prod_root"]) == alias
        assert Path(binding["resolved_prod_root"]) == repo_a.resolve()

        # Control: a stable alias, with the production root omitted, passes.
        stable = mrr.run_precheck(
            backup_dir=backup,
            task_collector=trr._fake_states,
            process_collector=lambda: [],
        )
        assert stable["ok"] is True, stable.get("failures")

        repo_b = tmp_path / "prod-B"
        shutil.copytree(repo_a, repo_b)
        os.rmdir(alias)  # remove only the junction itself
        _make_junction(alias, repo_b, links)

        default = mrr.run_precheck(
            backup_dir=backup,
            task_collector=trr._fake_states,
            process_collector=lambda: [],
        )
        explicit = mrr.run_precheck(
            backup_dir=backup,
            prod_root=alias,
            task_collector=trr._fake_states,
            process_collector=lambda: [],
        )
        assert default["ok"] is False, "default precheck followed backup-time A after alias -> B"
        assert default["verdict"] == "REFUSED"
        assert explicit["ok"] is False

        head_a = trr._git(repo_a, "rev-parse", "HEAD").stdout.strip()
        head_b = trr._git(repo_b, "rev-parse", "HEAD").stdout.strip()
        db_a = repo_a / "runtime" / "incremental_price_audit" / trr.BUSINESS_DATE / "state.sqlite3"
        db_b = repo_b / "runtime" / "incremental_price_audit" / trr.BUSINESS_DATE / "state.sqlite3"
        before = {str(p): trr._sha(p) for p in (db_a, db_b)}
        resets: list[tuple] = []
        real_git = mrr._git

        def trap_reset(repo, *args, **kwargs):
            if args[:1] == ("reset",):
                resets.append(tuple(args))
                raise AssertionError("unsafe git reset reached after root junction retarget")
            return real_git(repo, *args, **kwargs)

        monkeypatch.setattr(mrr, "_git", trap_reset)
        restarted: list[object] = []
        monkeypatch.setattr(
            mrr,
            "_restart_task_and_probe",
            lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
        )
        record = mrr.execute_rollback(
            backup_dir=backup,
            task_collector=trr._fake_states,
            process_collector=lambda: [],
            restart_dashboard_task="CNNC-Dashboard-ReadOnly",
        )
        assert record["ok"] is False and record["executed"] is False
        assert resets == [] and restarted == []
        assert record["task_stop_count"] == 0 and record["task_start_count"] == 0
        assert trr._git(repo_a, "rev-parse", "HEAD").stdout.strip() == head_a == deployed
        assert trr._git(repo_b, "rev-parse", "HEAD").stdout.strip() == head_b
        assert {str(p): trr._sha(p) for p in (db_a, db_b)} == before
    finally:
        _cleanup_junctions(links)


def test_r4_main_root_alias_retarget_after_first_precheck_refuses_before_reset(
    tmp_path, monkeypatch
):
    repo_a, base, deployed = trr._seed_repo(tmp_path)
    alias = tmp_path / "prod-alias"
    links: list[Path] = []
    try:
        _make_junction(alias, repo_a, links)
        backup, _result = trr._create_backup(
            tmp_path, alias, base, deployed, backup_dir=tmp_path / "backup-root-alias-2"
        )
        real_precheck = mrr.run_precheck
        calls = {"n": 0}

        def retarget_after_first(**kwargs):
            result = real_precheck(**kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                assert result["ok"] is True, result.get("failures")
                repo_b = tmp_path / "prod-B"
                shutil.copytree(repo_a, repo_b)
                os.rmdir(alias)
                _make_junction(alias, repo_b, links)
            return result

        monkeypatch.setattr(mrr, "run_precheck", retarget_after_first)
        resets: list[tuple] = []
        real_git = mrr._git

        def trap_reset(repo, *args, **kwargs):
            if args[:1] == ("reset",):
                resets.append(tuple(args))
                raise AssertionError("unsafe git reset reached after precheck drift")
            return real_git(repo, *args, **kwargs)

        monkeypatch.setattr(mrr, "_git", trap_reset)
        db_a = repo_a / "runtime" / "incremental_price_audit" / trr.BUSINESS_DATE / "state.sqlite3"
        before = trr._sha(db_a)
        record = mrr.execute_rollback(
            backup_dir=backup,
            task_collector=trr._fake_states,
            process_collector=lambda: [],
        )
        assert calls["n"] >= 1
        assert record["ok"] is False and record["executed"] is False
        assert resets == []
        assert record["task_stop_count"] == record["task_start_count"] == 0
        assert trr._git(repo_a, "rev-parse", "HEAD").stdout.strip() == deployed
        assert trr._sha(db_a) == before
    finally:
        _cleanup_junctions(links)


# ---------------------------------------------------------------------------
# F4: mixed-call fragment ownership
# ---------------------------------------------------------------------------
A = "python scripts/approve_saas_audit_excel.py --execute --file x.xlsx"
B = 'python "E:/other/scripts/incremental_price_audit.py" status'
B_WRITE = 'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file x.xlsx'


@pytest.mark.parametrize(
    "command,expected",
    [
        (A, True),
        (B, False),
        (B + "; " + A, True),
        (A + "; " + B, True),
        (B + " && " + A, True),
        (A + " && " + B, True),
        (B + " || " + A, True),
        (B + "\n" + A, True),
        (B + " | " + A, True),
        (A + " & " + B, True),
        (B + "; python -m scripts.approve_saas_audit_excel --execute --file x.xlsx", True),
        (B + '; powershell -NoProfile -Command "python scripts/approve_saas_audit_excel.py --execute --file x.xlsx"', True),
        (B + '; cmd /d /s /c "python scripts/approve_saas_audit_excel.py --execute --file x.xlsx"', True),
        (A + '; powershell -NoProfile -Command "python E:/other/scripts/incremental_price_audit.py status"', True),
        ('powershell -NoProfile -Command "python scripts/approve_saas_audit_excel.py --execute --file x.xlsx; python E:/other/scripts/incremental_price_audit.py status"', True),
        ('cmd /d /s /c "python scripts/approve_saas_audit_excel.py --execute --file x.xlsx && python E:/other/scripts/incremental_price_audit.py status"', True),
        (B_WRITE, False),
        ('python "E:/other repo/scripts/approve_saas_audit_excel.py" --execute --file "x y.xlsx"', False),
        (B_WRITE + "; " + A, True),
        (B + "; python scripts/incremental_price_audit.py status", False),
        (B + "; python scripts/approve_saas_audit_excel.py --preview --file x.xlsx", False),
        (B + "; python scripts/approve_saas_audit_excel.py --help", False),
        ('python "E:/other repo/scripts/incremental_price_audit.py" status', False),
    ],
)
def test_r4_main_writer_candidate_binds_path_and_action_per_fragment(command, expected):
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    rows = [
        {
            "pid": 6401,
            "ppid": 1,
            "name": "powershell.exe" if any(op in command for op in (";", "&&", "||", "\n", "|")) else "python.exe",
            "command_line": command,
        }
    ]
    writers = mrr.writer_process_candidates(rows, prod_root=prod, runtime_root=runtime)
    # These strings are data only; prove no synthetic path was executed.
    assert {item["pid"] for item in writers} == ({6401} if expected else set()), command


def test_r4_main_real_precheck_blocks_mixed_external_readonly_plus_relative_writer(tmp_path):
    repo, base, deployed = trr._seed_repo(tmp_path)
    backup, _result = trr._create_backup(
        tmp_path, repo, base, deployed, backup_dir=tmp_path / "backup-mixed-writer"
    )
    synthetic = {
        "pid": 6402,
        "ppid": 1,
        "name": "powershell.exe",
        "command_line": A + "; " + B,
    }
    report = mrr.run_precheck(
        backup_dir=backup,
        prod_root=repo,
        task_collector=trr._fake_states,
        process_collector=lambda: [synthetic],
    )
    assert report["ok"] is False
    assert "no_writer_process" in {item["name"] for item in report["failures"]}


@pytest.mark.parametrize("case_variant", [False, True])
def test_r4_main_logical_alias_spelled_writer_is_not_exempted_as_other_repo(
    tmp_path, case_variant
):
    """Audit follow-up: an absolute writer path through the production alias is still ours."""
    repo_a, base, deployed = trr._seed_repo(tmp_path)
    # Do not make the alias a textual prefix of the resolved repo path: the
    # old substring heuristic would otherwise hide this ownership defect.
    alias = tmp_path / "deployment-alias"
    links: list[Path] = []
    try:
        _make_junction(alias, repo_a, links)
        backup, _result = trr._create_backup(
            tmp_path, alias, base, deployed, backup_dir=tmp_path / "backup-alias-writer"
        )
        logical = str(alias).upper() if case_variant else str(alias)
        command = (
            f'python "{logical}\\scripts\\approve_saas_audit_excel.py" '
            "--execute --input-xlsx x.xlsx"
        )
        rows = [{"pid": 6403, "ppid": 1, "name": "python.exe", "command_line": command}]
        resolved = Path(os.path.realpath(alias))
        direct = mrr.writer_process_candidates(
            rows,
            prod_root=resolved,
            runtime_root=resolved / "runtime" / "incremental_price_audit",
        )
        assert {item["pid"] for item in direct} == {6403}, command
        report = mrr.run_precheck(
            backup_dir=backup,
            task_collector=trr._fake_states,
            process_collector=lambda: rows,
        )
        assert report["ok"] is False, "writer through the logical production alias was missed"
        assert "no_writer_process" in {item["name"] for item in report["failures"]}
    finally:
        _cleanup_junctions(links)
