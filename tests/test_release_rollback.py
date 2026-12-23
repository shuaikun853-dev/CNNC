# -*- coding: utf-8 -*-
"""Tests for the 2026-12-18 release backup / code-only rollback tooling.

These tests use temporary git repositories and a tiny fake SQLite "state" DB;
they never read or write production, scheduled tasks or real release backups.
The real production rehearsal is an explicit operator step (see the release
report / evidence directory).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import manage_release_rollback as mrr

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "manage_release_rollback.py"
BUSINESS_DATE = "2026-12-17"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "TEMP": str(Path(os.environ.get("TEMP", r"E:\_zcode_tmp"))),
        }
    )
    return env


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dir_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _sha(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _assert_no_secret_anywhere(root: Path, secrets: tuple[str, ...]) -> None:
    """No file under a backup/rehearsal directory may contain a seeded secret."""
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        for secret in secrets:
            assert secret.encode("utf-8") not in payload, (
                f"secret {secret!r} leaked into {path.relative_to(root)}"
            )


def _make_state_db(path: Path, *, business_date: str = BUSINESS_DATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "CREATE TABLE daily_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "business_date TEXT, state TEXT, frozen_snapshot_id INTEGER)"
        )
        connection.execute(
            "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
            (business_date, "FINALIZING", 22),
        )
        connection.execute("CREATE TABLE crawl_work (id INTEGER PRIMARY KEY, state TEXT)")
        connection.execute("INSERT INTO crawl_work (state) VALUES ('SUCCESS')")
        connection.commit()
    finally:
        connection.close()


def _fake_tasks() -> list[dict]:
    return [
        {
            "task_name": "CNNC-PriceAudit-Incremental",
            "task_path": "\\",
            "state": "Ready",
            "xml": '<?xml version="1.0"?><Task><Actions><Exec><Command>fixture</Command></Exec></Actions></Task>',
        },
        {
            "task_name": "CNNC-Dashboard-ReadOnly",
            "task_path": "\\",
            "state": "Running",
            "xml": '<?xml version="1.0"?><Task><Actions><Exec><Command>dashboard</Command></Exec></Actions></Task>',
        },
    ]


def _fake_states() -> list[dict]:
    return [
        {"task_name": task["task_name"], "task_path": task["task_path"], "state": task["state"]}
        for task in _fake_tasks()
    ]


def _seed_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a temp git repo with base (rollback target) and candidate commits."""
    repo = tmp_path / "prod"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "app" / "__pycache__").mkdir()
    (repo / "app" / "__pycache__" / "fixture.cpython-314.pyc").write_bytes(b"\x00PYC-ORIGINAL\x00")
    (repo / "config").mkdir()
    (repo / "config" / "same_product_match.json").write_text(
        json.dumps({"schema_version": 1}) + "\n", encoding="utf-8"
    )
    (repo / "data").mkdir()
    (repo / "data" / "model.env").write_text(
        "TITLE_MATCH_MODEL_API_KEY=super-secret-model-key\n", encoding="utf-8"
    )
    (repo / "data" / "auth_state.json").write_text(
        json.dumps({"saas": "super-secret-auth-token"}) + "\n", encoding="utf-8"
    )
    (repo / "data" / "latest_saas.curl").write_text(
        "curl -H 'Cookie: super-secret-cookie'\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_smoke.py").write_text(
        "def test_smoke():\n    assert True\n", encoding="utf-8"
    )
    (repo / ".env.example").write_text("MODEL_API_KEY=placeholder\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (repo / ".gitignore").write_text("runtime/\n", encoding="utf-8")

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rollback-test@example.invalid")
    _git(repo, "config", "user.name", "Rollback Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / "app" / "service.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "app" / "new_module.py").write_text("NEW = True\n", encoding="utf-8")
    (repo / "README.md").write_text("# fixture\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "candidate")
    deployed = _git(repo, "rev-parse", "HEAD").stdout.strip()

    runtime_root = repo / "runtime" / "incremental_price_audit"
    _make_state_db(runtime_root / BUSINESS_DATE / "state.sqlite3")
    # A newer date directory that has no DB yet must not be selected; its stale
    # lock file is not "active" and must not block the precheck.
    newer = runtime_root / "2026-12-18"
    newer.mkdir(parents=True)
    (newer / "incremental_price_audit.lock").write_bytes(b"0")
    return repo, base, deployed


def _create_backup(
    tmp_path: Path,
    repo: Path,
    base: str,
    deployed: str,
    *,
    backup_dir: Path | None = None,
    **overrides,
) -> tuple[Path, dict]:
    backup = backup_dir or (tmp_path / "backup")
    overrides.setdefault("task_collector", _fake_tasks)
    overrides.setdefault("process_collector", lambda: [])
    overrides.setdefault("enforce_e_drive", False)
    target = overrides.pop("rollback_target_sha", base)
    result = mrr.create_backup(
        prod_root=repo,
        expected_head=deployed,
        rollback_target_sha=target,
        branch="main",
        backup_dir=backup,
        **overrides,
    )
    return backup, result


def _precheck(backup: Path, repo: Path, **overrides) -> dict:
    overrides.setdefault("prod_root", repo)
    overrides.setdefault("task_collector", _fake_states)
    overrides.setdefault("process_collector", lambda: [])
    return mrr.run_precheck(backup_dir=backup, **overrides)


def _failed_names(report: dict) -> set[str]:
    return {item["name"] for item in report["failures"]}


def _tamper_manifest(backup: Path, mutate) -> None:
    """Rewrite the manifest and re-seal RELEASE_MANIFEST.sha256 (tamper scenario)."""
    path = backup / mrr.MANIFEST_NAME
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (backup / mrr.MANIFEST_SHA_NAME).write_text(
        f"{_sha(path)}  {mrr.MANIFEST_NAME}\n", encoding="utf-8"
    )


@pytest.fixture
def seeded(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    backup, result = _create_backup(tmp_path, repo, base, deployed)
    return {"repo": repo, "base": base, "deployed": deployed, "backup": backup, "result": result}


# ---------------------------------------------------------------------------
# 1. backup generation
# ---------------------------------------------------------------------------
def test_backup_writes_full_manifest_and_artifacts(seeded):
    repo = seeded["repo"]
    base = seeded["base"]
    deployed = seeded["deployed"]
    backup = seeded["backup"]
    result = seeded["result"]
    manifest = result["manifest"]

    assert manifest["schema_version"] == 1
    assert manifest["deployed_sha"] == deployed
    assert manifest["rollback_target_sha"] == base
    assert manifest["deployed_sha"] != manifest["rollback_target_sha"]
    assert manifest["branch"] == "main"
    assert manifest["business_date"] == BUSINESS_DATE  # skipped newer empty date dir
    assert manifest["rollback_policy"]["code_only"] is True
    assert manifest["rollback_policy"]["database_restore"] == "never"
    assert manifest["rollback_policy"]["remote_writes"] == "never"
    assert manifest["created_at"] and manifest["created_at_utc"]

    # Exact SHAs and timestamp are recorded in a manifest whose checksum verifies.
    path = backup / mrr.MANIFEST_NAME
    assert _sha(path) == result["manifest_sha256"]
    checksum = (backup / mrr.MANIFEST_SHA_NAME).read_text(encoding="utf-8").strip()
    assert checksum == f"{result['manifest_sha256']}  {mrr.MANIFEST_NAME}"

    arts = {item["path"]: item for item in manifest["artifacts"]}
    for required in (
        "git-head.txt",
        "git-branch.txt",
        "git-status.txt",
        "git-diff.patch",
        "git-untracked.txt",
        "git-log.txt",
        "sqlite/state.sqlite3",
        "sqlite/manifest.json",
        "scheduled-tasks.json",
        "processes.json",
        "config-fingerprints.json",
    ):
        assert required in arts, required
        assert (backup / required).is_file()
    assert any(p.startswith("task-xml/") and p.endswith(".xml") for p in arts)
    assert (backup / "git-head.txt").read_text(encoding="utf-8").strip() == deployed
    assert (backup / "git-branch.txt").read_text(encoding="utf-8").strip() == "main"
    assert (backup / "git-diff.patch").stat().st_size == manifest["git"]["diff_bytes"]

    # SQLite online backup: self-contained, integrity-checked, hash-bound.
    sqlite_meta = manifest["sqlite"]
    db = backup / "sqlite" / "state.sqlite3"
    assert _sha(db) == sqlite_meta["sha256"]
    assert sqlite_meta["integrity_check"] == "ok"
    assert sqlite_meta["journal_mode"] == "delete"
    assert sqlite_meta["latest_run"][0:2] == [1, BUSINESS_DATE]
    assert [p.name for p in db.parent.iterdir() if p.name.startswith("state.sqlite3")] == ["state.sqlite3"]
    connection = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()

    # Tasks + processes snapshots.
    assert manifest["tasks"]["count"] == 2
    assert manifest["tasks"]["states"]["CNNC-Dashboard-ReadOnly"] == "Running"
    assert (backup / "task-xml" / "CNNC-PriceAudit-Incremental.xml").is_file()
    assert (backup / "processes.json").is_file()
    assert manifest["processes"]["writer_candidates"] == []

    # Config: only non-secret config is copied; credential-bearing files are
    # fingerprint-only and NO secret value may exist anywhere under the backup.
    secrets = ("super-secret-model-key", "super-secret-auth-token", "super-secret-cookie")
    _assert_no_secret_anywhere(backup, secrets)
    manifest_text = path.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in manifest_text
    assert not (backup / "config" / "data" / "model.env").exists()
    assert not (backup / "config" / "data" / "auth_state.json").exists()
    assert not any(p.suffix in {".env", ".curl"} for p in backup.rglob("*") if p.is_file())
    assert not any(p.name == "model.env" for p in backup.rglob("*"))
    assert (backup / "config" / "config" / "same_product_match.json").is_file()
    assert (backup / "config" / ".env.example").is_file()
    fingerprints = manifest["config"]["fingerprints"]
    assert fingerprints["data/model.env"]["backed_up"] is False
    assert fingerprints["data/model.env"]["sha256"] == _sha(repo / "data" / "model.env")
    assert "data/model.env" in manifest["config"]["fingerprint_only"]
    assert "data/model.env" not in manifest["config"]["backed_up"]
    assert fingerprints["data/auth_state.json"]["backed_up"] is False
    assert fingerprints["data/latest_saas.curl"]["backed_up"] is False
    assert result["verification"]["ok"] is True


def test_backup_refuses_head_mismatch_before_creating_anything(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    backup = tmp_path / "backup-refused"
    with pytest.raises(mrr.RollbackRefusal) as caught:
        mrr.create_backup(
            prod_root=repo,
            expected_head=base,  # current is deployed -> mismatch
            rollback_target_sha=base,
            branch="main",
            backup_dir=backup,
            task_collector=_fake_tasks,
            process_collector=lambda: [],
            enforce_e_drive=False,
        )
    assert caught.value.code == "HEAD_MISMATCH"
    assert not backup.exists()
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_backup_refuses_branch_mismatch(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    backup = tmp_path / "backup-refused"
    with pytest.raises(mrr.RollbackRefusal) as caught:
        mrr.create_backup(
            prod_root=repo,
            expected_head=deployed,
            rollback_target_sha=base,
            branch="not-the-current-branch",
            backup_dir=backup,
            task_collector=_fake_tasks,
            process_collector=lambda: [],
            enforce_e_drive=False,
        )
    assert caught.value.code == "BRANCH_MISMATCH"
    assert not backup.exists()


def test_backup_refuses_bad_rollback_targets(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)

    # target == deployed
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _create_backup(tmp_path, repo, base, deployed, rollback_target_sha=deployed, backup_dir=tmp_path / "b1")
    assert caught.value.code == "ROLLBACK_TARGET_EQUALS_DEPLOYED"

    # target does not exist
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _create_backup(tmp_path, repo, base, deployed, rollback_target_sha="0" * 40, backup_dir=tmp_path / "b2")
    assert caught.value.code == "ROLLBACK_TARGET_UNRESOLVED"

    # target exists but is not an ancestor of deployed (a sibling commit)
    _git(repo, "checkout", "-b", "side", base)
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-m", "side")
    side = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "main")
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _create_backup(tmp_path, repo, base, deployed, rollback_target_sha=side, backup_dir=tmp_path / "b3")
    assert caught.value.code == "ROLLBACK_TARGET_NOT_ANCESTOR"
    assert not (tmp_path / "b3").exists()


def test_backup_refuses_existing_backup_dir(seeded):
    backup = seeded["backup"]
    sentinel = backup / "user-kept.txt"
    sentinel.write_text("must not be overwritten\n", encoding="utf-8")
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _create_backup(
            seeded["repo"].parent,
            seeded["repo"],
            seeded["base"],
            seeded["deployed"],
        )
    assert caught.value.code == "BACKUP_DIR_EXISTS"
    assert sentinel.read_text(encoding="utf-8") == "must not be overwritten\n"


@pytest.mark.skipif(os.name != "nt", reason="drive-letter rule applies on Windows")
def test_backup_refuses_non_e_output_drive_without_writing(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    forbidden = Path("C:/_cnnc_rollback_must_never_exist")
    with pytest.raises(mrr.RollbackRefusal) as caught:
        mrr.create_backup(
            prod_root=repo,
            expected_head=deployed,
            rollback_target_sha=base,
            branch="main",
            backup_dir=forbidden,
            task_collector=_fake_tasks,
            process_collector=lambda: [],
            enforce_e_drive=True,
        )
    assert caught.value.code == "OUTPUT_NOT_ON_E_DRIVE"
    assert not forbidden.exists()


# ---------------------------------------------------------------------------
# 2. precheck: positive, read-only, strict SHA
# ---------------------------------------------------------------------------
def test_precheck_passes_and_is_read_only(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    deployed = seeded["deployed"]
    base = seeded["base"]

    backup_before = _dir_hashes(backup)
    runtime_db = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    live_before = _sha(runtime_db)
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    status_before = _git(repo, "status", "--porcelain=v1", "-z").stdout

    report = _precheck(
        backup, repo, expected_head=deployed, expected_target=base, expected_branch="main"
    )

    assert report["ok"] is True, report["failures"]
    assert report["verdict"] == "PASS"
    assert report["mode"] == "READ_ONLY_PRECHECK"
    assert report["rollback_kind"] == "CODE_ONLY"
    assert report["database_restore"] == "NEVER"
    assert report["remote_writes"] == "NEVER"
    assert report["current_head"] == deployed
    assert report["expected_deployed_sha"] == deployed
    assert report["rollback_target_sha"] == base
    checks = {item["name"]: item for item in report["checks"]}
    for name in (
        "head_matches_deployed",
        "branch_matches_manifest",
        "rollback_target_exists",
        "rollback_target_is_ancestor_of_deployed",
        "rollback_target_differs_from_deployed",
        "working_tree_no_unexpected_modified",
        "no_active_writer_lock",
        "no_writer_process",
        "no_running_writer_task",
        "live_state_db_unchanged_during_precheck",
        "manifest_checksum",
        "backup_sqlite_integrity",
        "task_snapshot_consistent",
    ):
        assert checks[name]["ok"] is True, (name, checks[name])
    assert report["human_summary"][0].startswith("[PASS]")

    # Strictly read-only: no new backup files, repo unchanged, live DB unchanged.
    assert _dir_hashes(backup) == backup_before
    assert _sha(runtime_db) == live_before
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "status", "--porcelain=v1", "-z").stdout == status_before
    assert not (backup / "PRECHECK_REPORT.json").exists()


def test_precheck_strict_head_check_refuses_even_when_current_is_target(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    base = seeded["base"]
    deployed = seeded["deployed"]

    _git(repo, "reset", "--hard", base)
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "head_matches_deployed" in _failed_names(report)
    assert report["current_head"] == base
    assert report["expected_deployed_sha"] == deployed
    # No fallback to "current == rollback target": the old release bug stays fixed.
    assert "head_matches_deployed" in report["human_summary"][0] or any(
        "head_matches_deployed" in line for line in report["human_summary"]
    )


def test_precheck_explicit_expectations_must_match_manifest(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    base = seeded["base"]
    deployed = seeded["deployed"]

    report = _precheck(backup, repo, expected_head=base)
    assert report["ok"] is False
    assert "expected_head_arg_matches_manifest" in _failed_names(report)

    report = _precheck(backup, repo, expected_target=deployed)
    assert report["ok"] is False
    assert "expected_target_arg_matches_manifest" in _failed_names(report)

    report = _precheck(backup, repo, expected_branch="main-branch-typo")
    assert report["ok"] is False
    assert "expected_branch_arg_matches_manifest" in _failed_names(report)


def test_precheck_branch_mismatch_refused(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    _git(repo, "checkout", "-b", "other-branch")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "branch_matches_manifest" in _failed_names(report)


def test_precheck_rejects_tampered_backup_artifacts(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]

    # 1) DB bytes tampered -> hash/integrity check fails
    db = backup / "sqlite" / "state.sqlite3"
    original_db = db.read_bytes()
    with db.open("ab") as handle:
        handle.write(b"TAMPER")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert _failed_names(report) & {
        "artifact_hashes",
        "backup_sqlite_sha256",
        "backup_sqlite_integrity",
    }
    db.write_bytes(original_db)

    # 2) scheduler XML tampered -> artifact hash fails
    xml = backup / "task-xml" / "CNNC-PriceAudit-Incremental.xml"
    original_xml = xml.read_bytes()
    xml.write_bytes(original_xml + b"\n<!-- tampered -->\n")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "artifact_hashes" in _failed_names(report)
    xml.write_bytes(original_xml)

    # 3) git-head.txt tampered -> artifact + consistency fail
    head_file = backup / "git-head.txt"
    original_head = head_file.read_text(encoding="utf-8")
    head_file.write_text("0" * 40 + "\n", encoding="utf-8")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "git_head_file_consistent" in _failed_names(report)
    head_file.write_text(original_head, encoding="utf-8")

    # 4) manifest tampered without re-sealing -> checksum fails
    manifest_path = backup / mrr.MANIFEST_NAME
    original_manifest = manifest_path.read_bytes()
    document = json.loads(original_manifest.decode("utf-8"))
    document["deployed_sha"] = "f" * 40
    manifest_path.write_text(json.dumps(document), encoding="utf-8")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "manifest_checksum" in _failed_names(report)
    manifest_path.write_bytes(original_manifest)

    # 5) required artifact missing -> artifact + required checks fail
    diff = backup / "git-diff.patch"
    original_diff = diff.read_bytes()
    diff.unlink()
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "required_artifacts" in _failed_names(report)
    diff.write_bytes(original_diff)

    # restore sanity
    assert _precheck(backup, repo)["ok"] is True


def test_precheck_rejects_resealed_manifest_with_wrong_target_tree(seeded):
    """Even if an attacker recomputes the manifest checksum, git object binding catches it."""
    repo = seeded["repo"]
    backup = seeded["backup"]

    def mutate(document):
        document["rollback_target_tree"] = "0" * 40

    _tamper_manifest(backup, mutate)
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "rollback_target_tree_matches_manifest" in _failed_names(report)


def test_precheck_rejects_non_code_only_policy(seeded):
    backup = seeded["backup"]
    repo = seeded["repo"]

    def mutate(document):
        document["rollback_policy"]["database_restore"] = "always"

    _tamper_manifest(backup, mutate)
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "policy_code_only" in _failed_names(report)


def test_precheck_allows_noise_and_recorded_modified_source(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]

    # A tracked .pyc is volatile noise: changing it after the backup must not block.
    pyc = repo / "app" / "__pycache__" / "fixture.cpython-314.pyc"
    pyc.write_bytes(b"\x00PYC-CHANGED-AFTER-BACKUP\x00")
    report = _precheck(backup, repo)
    assert report["ok"] is True, report["failures"]

    # A new, unbacked modification to source is "unexpected" and must block.
    service = repo / "app" / "service.py"
    original = service.read_text(encoding="utf-8")
    service.write_text("VALUE = 999  # not in backup\n", encoding="utf-8")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "working_tree_no_unexpected_modified" in _failed_names(report)
    service.write_text(original, encoding="utf-8")
    assert _precheck(backup, repo)["ok"] is True


def test_recorded_modified_source_is_backed_up_and_drift_is_detected(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    service = repo / "app" / "service.py"
    service.write_text("VALUE = 42  # uncommitted but must survive the backup\n", encoding="utf-8")
    backup, result = _create_backup(tmp_path, repo, base, deployed)

    manifest = result["manifest"]
    recorded = manifest["git"]["modified_tracked"]
    assert "app/service.py" in recorded
    assert recorded["app/service.py"]["backed_up"] is True
    copy = backup / "modified-working-files" / "app" / "service.py"
    assert copy.read_text(encoding="utf-8") == service.read_text(encoding="utf-8")

    # Unchanged recorded modification is expected -> precheck passes.
    assert _precheck(backup, repo)["ok"] is True

    # The recorded file drifting after the backup is refused (backup is stale).
    service.write_text("VALUE = 43  # drifted after backup\n", encoding="utf-8")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "working_tree_recorded_modifications_unchanged" in _failed_names(report)


def test_untracked_files_warn_and_strict_mode_refuses(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    (repo / "app" / "untracked_helper.py").write_text("HELPER = True\n", encoding="utf-8")

    report = _precheck(backup, repo)
    assert report["ok"] is True, report["failures"]
    assert any("untracked" in warning for warning in report["warnings"])
    assert any(item["name"] == "untracked_files_expected" and item["ok"] for item in report["checks"])

    report = _precheck(backup, repo, strict_untracked=True)
    assert report["ok"] is False
    assert "untracked_files_expected" in _failed_names(report)


# ---------------------------------------------------------------------------
# 2b. secret handling / redaction / operator runbook
# ---------------------------------------------------------------------------
def test_redaction_removes_whole_authorization_and_cookie_values():
    raw = (
        'curl -H "Authorization: Basic dXNlcjpwYXNzLXNlY3JldA==" '
        '-H "Cookie: a=1; session=COOKIESECRET123; csrf=CSRFSECRET456" '
        '-H "Proxy-Authorization: Bearer BEARERSECRET789" '
        '"https://user:URLPASS@example.invalid/api?token=QUERYSECRET1&api_key=APIKEYSECRET2&sig=SIGSECRET3" '
        '--user "alice:USERSECRET4" --cookie "sid=COOKIESECRET5"'
    )
    redacted = mrr._redact(raw)
    for secret in (
        "dXNlcjpwYXNzLXNlY3JldA==",
        "COOKIESECRET123",
        "CSRFSECRET456",
        "BEARERSECRET789",
        "URLPASS",
        "QUERYSECRET1",
        "APIKEYSECRET2",
        "SIGSECRET3",
        "USERSECRET4",
        "COOKIESECRET5",
    ):
        assert secret not in redacted, (secret, redacted)
    assert mrr._has_credential_material(raw) is True

    url_only = mrr._redact('curl "https://x.example/api?token=QTOK123&api_key=QKEY456&x=1"')
    assert "QTOK123" not in url_only
    assert "QKEY456" not in url_only
    assert "x=1" in url_only
    assert "USERSECRET4" not in mrr._redact('curl --user "alice:USERSECRET4" https://x')
    assert "COOKIESECRET5" not in mrr._redact('curl --cookie "sid=COOKIESECRET5" https://x')
    assert mrr._has_credential_material(
        "python scripts/incremental_price_audit.py status --business-date 2026-12-17"
    ) is False

    assert mrr._is_secret_path("data/model.env")
    assert mrr._is_secret_path("data/latest_saas.curl")
    assert mrr._is_secret_path(".env")
    assert mrr._is_secret_path("data/auth_state.json")
    assert mrr._is_secret_path("data/cnnc_auth_ledger.jsonl")
    assert not mrr._is_secret_path(".env.example")
    assert not mrr._is_secret_path("config/same_product_match.json")
    assert not mrr._is_secret_path("app/services/price_semantics.py")


def test_backup_process_snapshot_omits_credential_bearing_command_lines(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    auth_b64 = "dXNlcjpwYXNzLXNlY3JldA=="
    cookie_secret = "COOKIESECRET123"
    csrf_secret = "CSRFSECRET456"
    token_secret = "TOKENVALUE789"
    rows = [
        {
            "pid": 111,
            "ppid": 1,
            "name": "python.exe",
            "creation_date": "",
            "command_line": (
                f'python "{repo}\\scripts\\incremental_price_audit.py" tick '
                f'-H "Authorization: Basic {auth_b64}" '
                f'-H "Cookie: a=1; session={cookie_secret}; csrf={csrf_secret}"'
            ),
        },
        {
            "pid": 112,
            "ppid": 1,
            "name": "python.exe",
            "creation_date": "",
            "command_line": (
                f'python "{repo}\\scripts\\customer_prewarm_scan.py" '
                f'--runtime-root "{repo}\\runtime\\incremental_price_audit" --token={token_secret}'
            ),
        },
        {
            "pid": 113,
            "ppid": 1,
            "name": "python.exe",
            "creation_date": "",
            "command_line": f'python "{repo}\\scripts\\dashboard_service_guard.py" serve --repo-root "{repo}"',
        },
    ]
    backup, result = _create_backup(
        tmp_path, repo, base, deployed, process_collector=lambda: rows
    )
    secrets = (auth_b64, cookie_secret, csrf_secret, token_secret, "super-secret-model-key")
    _assert_no_secret_anywhere(backup, secrets)
    document = json.loads((backup / "processes.json").read_text(encoding="utf-8"))
    assert len(document["writer_candidates"]) == 2
    for candidate in document["writer_candidates"]:
        assert candidate["credential_bearing"] is True
        assert candidate["command_line"].startswith("<omitted")
        assert candidate["command_line_sha256"]
    safe = [row for row in document["processes"] if row["pid"] == 113]
    assert safe and safe[0]["credential_bearing"] is False
    assert "dashboard_service_guard.py" in safe[0]["command_line"]
    manifest_text = (backup / mrr.MANIFEST_NAME).read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in manifest_text


def test_modified_tracked_secret_file_is_never_copied_or_diffed(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    model = repo / "data" / "model.env"
    upper_secret = "super-secret-model-key-UPDATED"
    model.write_text(f"TITLE_MATCH_MODEL_API_KEY={upper_secret}\n", encoding="utf-8")
    backup, result = _create_backup(tmp_path, repo, base, deployed)

    _assert_no_secret_anywhere(backup, (upper_secret, "super-secret-model-key"))
    manifest = result["manifest"]
    record = manifest["git"]["modified_tracked"]["data/model.env"]
    assert record["backed_up"] is False
    assert record["excluded_sensitive"] is True
    assert record["sha256"] == _sha(model)
    assert manifest["git"]["diff_excluded_sensitive"] == ["data/model.env"]
    assert (backup / "git-diff.patch").stat().st_size == 0
    assert not (backup / "modified-working-files" / "data" / "model.env").exists()
    assert manifest["config"]["fingerprints"]["data/model.env"]["sha256"] == _sha(model)
    assert _precheck(backup, repo)["ok"] is True


def test_release_rollback_runbook_covers_operator_workflow():
    doc = REPO_ROOT / "docs" / "runbooks" / "RELEASE_ROLLBACK.md"
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    for needle in (
        "066c40d833ccb13a0ee23465f9f912710d6a5f17",
        "deployed_sha",
        "rollback_target_sha",
        "--execute",
        "code-only",
        "永不恢复",
        "不重放",
        "--rollback-target",
        "RELEASE_MANIFEST.json",
        "rehearsal",
        "重新生成",
        "授权",
        "model.env",
        "credential_bearing",
    ):
        assert needle in text, needle
    script_text = (REPO_ROOT / "scripts" / "manage_release_rollback.py").read_text(encoding="utf-8")
    assert "docs/runbooks/RELEASE_ROLLBACK.md" in script_text


# ---------------------------------------------------------------------------
# 3. precheck: live writer lock / process / task awareness
# ---------------------------------------------------------------------------
_LOCK_HOLDER = r'''
import sys
import time

path = sys.argv[1]
handle = open(path, "r+b")
if sys.platform == "win32":
    import msvcrt
    handle.seek(0)
    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print("LOCKED", flush=True)
time.sleep(120)
'''


def _spawn_lock_holder(lock_path: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCK_HOLDER, str(lock_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_git_env(),
    )
    line = proc.stdout.readline().strip() if proc.stdout else ""
    if line != "LOCKED":
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        pytest.fail(f"lock holder failed to acquire lock: {line!r} {err[:500]}")
    return proc


def test_precheck_refuses_active_writer_lock_then_passes_after_release(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    lock_path = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "incremental_price_audit.lock"
    lock_path.write_bytes(b"0")
    (lock_path.parent / f"{lock_path.name}.owner.json").write_text(
        json.dumps({"business_date": BUSINESS_DATE, "pid": 999999, "command": "tick --enable-remote-writes"}),
        encoding="utf-8",
    )
    assert _precheck(backup, repo)["ok"] is True

    holder = _spawn_lock_holder(lock_path)
    try:
        report = _precheck(backup, repo)
        assert report["ok"] is False
        assert "no_active_writer_lock" in _failed_names(report)
        observations = report["observations"]["locks"]
        assert len(observations["active"]) == 1
        assert observations["active"][0]["owner"]["command"] == "tick --enable-remote-writes"
    finally:
        holder.terminate()
        holder.wait(timeout=15)
    time.sleep(0.3)
    report = _precheck(backup, repo)
    assert report["ok"] is True, report["failures"]


def test_precheck_refuses_writer_process_and_passes_when_gone(seeded, monkeypatch):
    repo = seeded["repo"]
    backup = seeded["backup"]
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(120)",
            str(repo),
            "incremental_price_audit.py",
        ],
        env=_git_env(),
    )
    try:
        deadline = time.time() + 20
        seen = False
        while time.time() < deadline:
            rows = mrr.collect_processes()
            if any(row["pid"] == child.pid for row in rows):
                seen = True
                break
            time.sleep(0.3)
        if not seen:
            pytest.fail("spawned writer-like child process was not visible via process collector")
        report = _precheck(backup, repo, process_collector=None)
        assert report["ok"] is False
        assert "no_writer_process" in _failed_names(report)
        candidates = report["observations"]["processes"]["writer_candidates"]
        assert any(item["pid"] == child.pid for item in candidates)
    finally:
        child.terminate()
        child.wait(timeout=15)
    deadline = time.time() + 20
    while time.time() < deadline:
        rows = mrr.collect_processes()
        if not any(row["pid"] == child.pid for row in rows):
            break
        time.sleep(0.3)
    report = _precheck(backup, repo, process_collector=None)
    assert report["ok"] is True, report["failures"]


def test_writer_process_detection_works_under_pytest_named_temp_paths(tmp_path):
    """A pytest-of-... temp path must not hide a writer-like process."""
    prod = tmp_path / "pytest-of-auditor" / "pytest-7" / "prod"
    runtime = prod / "runtime" / "incremental_price_audit"
    rows = [
        {
            "pid": 201,
            "ppid": 1,
            "name": "python.exe",
            "command_line": (
                f'python -m pytest tests/test_incremental_price_audit.py '
                f'--basetemp="{prod}"'
            ),
        },
        {
            "pid": 202,
            "ppid": 1,
            "name": "python.exe",
            "command_line": f'python "{prod}\\scripts\\incremental_price_audit.py" tick',
        },
        {
            "pid": 203,
            "ppid": 1,
            "name": "python.exe",
            "command_line": f'python -c "import time; time.sleep(60)" "{prod}" incremental_price_audit.py',
        },
    ]
    writers = mrr.writer_process_candidates(rows, prod_root=prod, runtime_root=runtime)
    assert {item["pid"] for item in writers} == {202, 203}


def test_precheck_refuses_running_writer_task(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]

    def with_running_writer():
        return _fake_states() + [
            {"task_name": "CNNC-CustomerPrewarm-Scan", "task_path": "\\", "state": "Running"},
            {"task_name": "CNNC-KeepProxyBypass", "task_path": "\\", "state": "Running"},
        ]

    report = _precheck(backup, repo, task_collector=with_running_writer)
    assert report["ok"] is False
    assert "no_running_writer_task" in _failed_names(report)
    assert report["observations"]["tasks"]["running_writer_tasks"][0]["task_name"] == "CNNC-CustomerPrewarm-Scan"


# ---------------------------------------------------------------------------
# 4. rollback execution: strict guards, code-only, never DB restore
# ---------------------------------------------------------------------------
def test_rollback_execute_refuses_head_mismatch_without_mutating(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    base = seeded["base"]
    _git(repo, "reset", "--hard", base)  # now current is the target, not deployed

    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is False
    assert record["executed"] is False
    assert record["verdict"] == "REFUSED"
    assert "head_matches_deployed" in _failed_names(record["precheck"])
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == base
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()


def test_rollback_execute_preserves_post_backup_database_and_never_uses_network(seeded, monkeypatch):
    repo = seeded["repo"]
    base = seeded["base"]
    deployed = seeded["deployed"]
    backup = seeded["backup"]

    # Data written after the backup must survive the code-only rollback.
    live_db = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    connection = sqlite3.connect(str(live_db))
    try:
        connection.execute(
            "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
            (BUSINESS_DATE, "POST_DEPLOY_DATA", 99),
        )
        connection.commit()
    finally:
        connection.close()
    live_sha = _sha(live_db)
    backup_db_sha = _sha(backup / "sqlite" / "state.sqlite3")
    manifest_sha = _sha(backup / mrr.MANIFEST_NAME)

    def forbidden_network(*args, **kwargs):
        raise AssertionError("rollback execute must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden_network)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden_network)
    monkeypatch.setattr(socket, "create_connection", forbidden_network)

    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        expected_head=deployed,
        expected_target=base,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )

    assert record["ok"] is True, record.get("precheck", {}).get("failures")
    assert record["executed"] is True
    assert record["verdict"] == "ROLLED_BACK"
    assert record["head_after"] == base
    assert record["head_after_matches_target"] is True
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == base
    assert _git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert record["database_restore"] == "NEVER"
    assert record["remote_writes"] == "NEVER"
    assert record["database_untouched"] is True

    # The live DB still contains the post-backup row and has the same bytes; the
    # backup DB was not copied over it.
    assert _sha(live_db) == live_sha == record["live_state_db_sha256_after"]
    assert _sha(backup / "sqlite" / "state.sqlite3") == backup_db_sha
    assert _sha(backup / mrr.MANIFEST_NAME) == manifest_sha
    connection = sqlite3.connect(str(live_db))
    try:
        row = connection.execute(
            "SELECT state FROM daily_runs WHERE state = 'POST_DEPLOY_DATA'"
        ).fetchone()
        assert row is not None
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == 2
    finally:
        connection.close()

    executed = json.loads((backup / "ROLLBACK_EXECUTED.json").read_text(encoding="utf-8"))
    assert executed["ok"] is True
    assert executed["from_head"] == deployed
    assert executed["to_head"] == base
    assert executed["database_restore"] == "NEVER"
    # Backup evidence still verifies; precheck now refuses because HEAD moved.
    assert mrr.verify_backup(backup)["ok"] is True
    after = _precheck(backup, repo)
    assert after["ok"] is False
    assert "head_matches_deployed" in _failed_names(after)


def test_rollback_execute_refuses_tampered_backup(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    deployed = seeded["deployed"]
    with (backup / "sqlite" / "state.sqlite3").open("ab") as handle:
        handle.write(b"TAMPER")
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is False
    assert record["executed"] is False
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()


def test_rollback_execute_restores_tracked_local_modifications_byte_for_byte(tmp_path):
    """A code rollback must not destroy the operator's tracked working changes."""
    repo, base, deployed = _seed_repo(tmp_path)
    unchanged = repo / "tests" / "test_smoke.py"
    local_unchanged = (
        "def test_smoke():\n    assert True\n\n"
        "# operator local modification on a path unchanged by rollback\n"
    )
    unchanged.write_text(local_unchanged, encoding="utf-8")
    pyc = repo / "app" / "__pycache__" / "fixture.cpython-314.pyc"
    pyc.write_bytes(b"LOCAL-PYC-BEFORE-BACKUP")
    backup, _result = _create_backup(tmp_path, repo, base, deployed)

    # Volatile .pyc drift after backup is allowed by precheck; rollback must
    # preserve the current live bytes, not the older backup copy nor target.
    live_pyc = b"LOCAL-PYC-AFTER-BACKUP"
    pyc.write_bytes(live_pyc)
    unchanged_sha = _sha(unchanged)
    pyc_sha = _sha(pyc)

    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )

    assert record["ok"] is True, record.get("precheck", {}).get("failures")
    assert record["executed"] is True
    assert record["head_after"] == base
    assert unchanged.read_text(encoding="utf-8") == local_unchanged
    assert _sha(unchanged) == unchanged_sha
    assert pyc.read_bytes() == live_pyc
    assert _sha(pyc) == pyc_sha
    assert record["local_modifications_preserved"] is True
    preserved = {item["path"]: item["sha256"] for item in record["preserved_local_modifications"]}
    assert preserved["tests/test_smoke.py"] == unchanged_sha
    assert preserved["app/__pycache__/fixture.cpython-314.pyc"] == pyc_sha
    assert record["reset_mode"] == "keep"
    assert "tests/test_smoke.py" in record["status_after"]
    assert "app/__pycache__/fixture.cpython-314.pyc" in record["status_after"]
    executed = json.loads((backup / "ROLLBACK_EXECUTED.json").read_text(encoding="utf-8"))
    assert executed["local_modifications_preserved"] is True


def test_rollback_execute_refuses_local_change_overlapping_changed_path(tmp_path):
    """reset --keep must refuse instead of overwriting a local source change."""
    repo, base, deployed = _seed_repo(tmp_path)
    service = repo / "app" / "service.py"
    local_text = "VALUE = 42  # local change overlaps path changed by rollback\n"
    service.write_text(local_text, encoding="utf-8")
    backup, _result = _create_backup(tmp_path, repo, base, deployed)

    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )

    assert record["ok"] is False
    assert record["executed"] is False
    assert record["verdict"] == "REFUSED"
    assert record["error_code"] == "LOCAL_MODIFICATION_IN_ROLLBACK_SCOPE"
    assert record["overlapping_local_paths"] == ["app/service.py"]
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert service.read_text(encoding="utf-8") == local_text


def test_rollback_execute_refuses_active_writer_lock(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    deployed = seeded["deployed"]
    lock_path = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "incremental_price_audit.lock"
    lock_path.write_bytes(b"0")
    holder = _spawn_lock_holder(lock_path)
    try:
        record = mrr.execute_rollback(
            backup_dir=backup,
            prod_root=repo,
            task_collector=_fake_states,
            process_collector=lambda: [],
        )
        assert record["ok"] is False
        assert record["executed"] is False
        assert "no_active_writer_lock" in _failed_names(record["precheck"])
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    finally:
        holder.terminate()
        holder.wait(timeout=15)


def test_rollback_dry_run_does_not_write(seeded):
    repo = seeded["repo"]
    backup = seeded["backup"]
    deployed = seeded["deployed"]
    # execute_rollback is the only mutating entry point; the CLI without
    # --execute calls run_precheck.  Exercise the same precheck path here and
    # confirm HEAD/status/DB stay unchanged.
    before = _dir_hashes(backup)
    db = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    db_sha = _sha(db)
    report = _precheck(backup, repo)
    assert report["ok"] is True
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert _dir_hashes(backup) == before
    assert _sha(db) == db_sha


# ---------------------------------------------------------------------------
# 5. CLI boundary checks
# ---------------------------------------------------------------------------
def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        timeout=120,
    )


def test_cli_precheck_missing_backup_emits_json_and_exits_2(tmp_path):
    proc = _run_cli("precheck", "--backup-dir", str(tmp_path / "does-not-exist"))
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["verdict"] == "REFUSED"
    assert payload["rollback_kind"] == "CODE_ONLY"
    assert payload["database_restore"] == "NEVER"
    assert "[REFUSED]" in proc.stderr


def test_cli_backup_head_mismatch_exits_2_and_creates_no_dir(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    backup = tmp_path / "cli-backup"
    proc = _run_cli(
        "backup",
        "--prod-root",
        str(repo),
        "--expected-head",
        base,
        "--rollback-target",
        base,
        "--branch",
        "main",
        "--backup-dir",
        str(backup),
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error_code"] == "HEAD_MISMATCH"
    assert not backup.exists()
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_cli_version_and_unknown_command():
    assert _run_cli("--version").returncode == 0
    assert _run_cli("nonsense").returncode == 2


# ---------------------------------------------------------------------------
# 6. isolated rehearsal
# ---------------------------------------------------------------------------
_OLD_STATUS_TEMPLATE = '''# -*- coding: utf-8 -*-
"""Fixture status entry point (reader={reader})."""
import argparse
import json
import sqlite3
from pathlib import Path


def _status(runtime_root, business_date):
    path = Path(runtime_root) / business_date / "state.sqlite3"
{action}    connection = sqlite3.connect("file:" + path.as_posix() + "?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT id, business_date, state, frozen_snapshot_id FROM daily_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        columns = [info[1] for info in connection.execute("PRAGMA table_info(daily_runs)")]
    finally:
        connection.close()
    return {{
        "business_date": row[1],
        "run_id": row[0],
        "state": row[2],
        "frozen_snapshot_id": row[3],
        "columns": columns,
        "reader": "{reader}",
    }}


def main():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "lock-status"):
        child = subparsers.add_parser(name)
        child.add_argument("--business-date", required=True)
        child.add_argument("--runtime-root", required=True)
    args = parser.parse_args()
    if args.command == "status":
        print(json.dumps(_status(args.runtime_root, args.business_date), ensure_ascii=False))
        return 0
    print(json.dumps({{"active": False, "reader": "{reader}"}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

_OLD_STORE = '''class DailyAuditStore:
    """Old store: opens nothing (pre-migration reader)."""

    def __init__(self, path):
        self.path = str(path)
'''

_CANDIDATE_STORE = '''import sqlite3


class DailyAuditStore:
    """Candidate store: additive, nullable migration on open."""

    def __init__(self, path):
        self.path = str(path)
        connection = sqlite3.connect(self.path)
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(daily_runs)")}
            if "candidate_only_column" not in columns:
                connection.execute("ALTER TABLE daily_runs ADD COLUMN candidate_only_column TEXT")
                connection.commit()
        finally:
            connection.close()
'''


def _indent_action(action: str) -> str:
    if not action:
        return ""
    lines = action.strip("\n").splitlines()
    return "\n".join("    " + line for line in lines) + "\n"


def _seed_rehearsal_repo(
    tmp_path: Path, *, old_action: str = "", candidate_action: str = ""
) -> tuple[Path, str, str]:
    repo = tmp_path / "code"
    (repo / "app" / "services").mkdir(parents=True)
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "services" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "app" / "services" / "daily_audit_store.py").write_text(_OLD_STORE, encoding="utf-8")
    (repo / "scripts" / "incremental_price_audit.py").write_text(
        _OLD_STATUS_TEMPLATE.format(reader="old", action=_indent_action(old_action)),
        encoding="utf-8",
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rollback-test@example.invalid")
    _git(repo, "config", "user.name", "Rollback Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "old 066c40d-style baseline")
    old = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / "app" / "services" / "daily_audit_store.py").write_text(
        _CANDIDATE_STORE, encoding="utf-8"
    )
    (repo / "scripts" / "incremental_price_audit.py").write_text(
        _OLD_STATUS_TEMPLATE.format(reader="candidate", action=_indent_action(candidate_action)),
        encoding="utf-8",
    )
    (repo / "app" / "services" / "new_feature.py").write_text("FEATURE = True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "candidate with additive migration")
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, old, candidate


def _seed_rehearsal_db(tmp_path: Path) -> Path:
    db = tmp_path / "input-2026-12-17.sqlite3"
    connection = sqlite3.connect(str(db))
    try:
        connection.execute(
            "CREATE TABLE daily_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "business_date TEXT, state TEXT, frozen_snapshot_id INTEGER)"
        )
        connection.execute(
            "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
            (BUSINESS_DATE, "FINALIZING", 22),
        )
        connection.commit()
    finally:
        connection.close()
    return db


def _run_rehearsal(tmp_path: Path, repo: Path, old: str, candidate: str, db: Path, **overrides) -> dict:
    overrides.setdefault("candidate_root", repo)
    overrides.setdefault("candidate_sha", candidate)
    overrides.setdefault("rollback_sha", old)
    overrides.setdefault("db_path", db)
    overrides.setdefault("business_date", BUSINESS_DATE)
    overrides.setdefault("work_dir", tmp_path / "rehearsal")
    overrides.setdefault("enforce_e_drive", False)
    return mrr.run_rehearsal(**overrides)


def test_rehearsal_old_code_reads_candidate_migrated_db_and_keeps_hash(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    db = _seed_rehearsal_db(tmp_path)
    db_sha_before = _sha(db)
    report = _run_rehearsal(tmp_path, repo, old, candidate, db)

    assert report["ok"] is True, report["failures"]
    assert report["verdict"] == "PASS"
    assert report["rollback"]["sha"] == old
    assert report["candidate"]["head"] == candidate
    assert report["candidate"]["snapshot"]["digest"] != report["rollback"]["snapshot"]["digest"]
    assert report["database"]["hash_unchanged"] is True
    assert report["database"]["schema_unchanged"] is True
    assert report["database"]["sha256_after_old_reads"] == report["database"]["baseline_sha256"]
    assert report["guard"]["network_attempts"] == 0
    assert report["guard"]["writable_sqlite_attempts"] == 0
    assert report["old_code"]["status"]["returncode"] == 0
    assert report["old_code"]["status"]["summary"]["reader"] == "old"
    assert report["old_code"]["status"]["summary"]["state"] == "FINALIZING"
    assert report["old_code"]["status"]["summary"]["run_id"] == 1
    assert report["old_code"]["lock_status"]["returncode"] == 0

    # The candidate code performed an additive migration on the isolated copy,
    # and the old 066c40d-style reader read the migrated schema without error.
    state_db = Path(report["database"]["copy_path"])
    connection = sqlite3.connect(str(state_db))
    try:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(daily_runs)")]
        assert "candidate_only_column" in columns
        assert connection.execute("SELECT COUNT(*) FROM daily_runs").fetchone()[0] == 1
    finally:
        connection.close()
    old_status = json.loads(
        (Path(report["work_dir"]) / "evidence" / "old-status.json").read_text(encoding="utf-8")
    )
    assert "candidate_only_column" in old_status["columns"]
    assert "candidate_only_column" in old_status["columns"]

    # The source DB was never modified, and the manifest is reproducible.
    assert _sha(db) == db_sha_before
    work = Path(report["work_dir"])
    saved = json.loads((work / "rehearsal-report.json").read_text(encoding="utf-8"))
    assert saved["ok"] is True
    for rel in (
        "evidence/candidate-status.json",
        "evidence/candidate-migrate.json",
        "evidence/old-status.json",
        "evidence/old-lock-status.json",
        "evidence/guard.log",
    ):
        assert (work / rel).is_file(), rel

    checks = {item["name"]: item for item in report["checks"]}
    for name in (
        "candidate_status_ok",
        "candidate_store_init_ok",
        "candidate_status_post_migration_ok",
        "old_status_ok",
        "old_lock_status_ok",
        "db_hash_unchanged_after_old_reads",
        "no_network_calls_by_old_code",
        "no_writable_sqlite_by_old_code",
    ):
        assert checks[name]["ok"] is True, (name, checks[name])


def test_rehearsal_refuses_dirty_candidate_unless_explicitly_allowed(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    db = _seed_rehearsal_db(tmp_path)
    dirty_store = repo / "app" / "services" / "daily_audit_store.py"
    dirty_store.write_text(dirty_store.read_text(encoding="utf-8") + "\n# uncommitted WIP\n", encoding="utf-8")

    with pytest.raises(mrr.RollbackRefusal) as caught:
        _run_rehearsal(tmp_path, repo, old, candidate, db, work_dir=tmp_path / "rehearsal-dirty-refused")
    assert caught.value.code == "CANDIDATE_DIRTY"
    assert not (tmp_path / "rehearsal-dirty-refused").exists()

    report = _run_rehearsal(
        tmp_path,
        repo,
        old,
        candidate,
        db,
        allow_dirty_candidate=True,
        work_dir=tmp_path / "rehearsal-dirty-allowed",
    )
    assert report["ok"] is True, report["failures"]
    assert "app/services/daily_audit_store.py" in report["candidate"]["dirty_tracked"]
    overlay_paths = {item["path"] for item in report["candidate"]["overlay"]}
    assert "app/services/daily_audit_store.py" in overlay_paths
    assert report["candidate"]["snapshot"]["digest"] != report["rollback"]["snapshot"]["digest"]


def test_rehearsal_refuses_candidate_head_mismatch(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    db = _seed_rehearsal_db(tmp_path)
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _run_rehearsal(tmp_path, repo, old, candidate, db, candidate_sha=old)
    assert caught.value.code == "CANDIDATE_HEAD_MISMATCH"
    assert not (tmp_path / "rehearsal").exists()


def test_rehearsal_guard_blocks_network_calls_from_old_code(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(
        tmp_path,
        old_action="import socket\nsocket.create_connection(('127.0.0.1', 1), timeout=0.2)",
    )
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(tmp_path, repo, old, candidate, db)
    assert report["ok"] is False
    assert report["guard"]["network_attempts"] >= 1
    assert report["old_code"]["status"]["returncode"] != 0
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["no_network_calls_by_old_code"]["ok"] is False
    assert report["verdict"] == "REFUSED"


def test_rehearsal_guard_blocks_writable_sqlite_from_old_code(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(
        tmp_path,
        old_action="writable = sqlite3.connect(str(path))\nwritable.close()",
    )
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(tmp_path, repo, old, candidate, db)
    assert report["ok"] is False
    assert report["guard"]["writable_sqlite_attempts"] >= 1
    assert report["old_code"]["status"]["returncode"] != 0
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["no_writable_sqlite_by_old_code"]["ok"] is False
    assert report["verdict"] == "REFUSED"


def test_rehearsal_backup_dir_input_and_refusals(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(tmp_path, repo, old, candidate, db, work_dir=tmp_path / "rehearsal-1")
    assert report["ok"] is True
    work = Path(report["work_dir"])
    # Reusing an existing work dir is refused (no silent clobbering of evidence).
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _run_rehearsal(tmp_path, repo, old, candidate, db, work_dir=work)
    assert caught.value.code == "WORK_DIR_EXISTS"
    # Work dir inside the candidate worktree is refused.
    with pytest.raises(mrr.RollbackRefusal) as caught:
        _run_rehearsal(tmp_path, repo, old, candidate, db, work_dir=repo / "inside")
    assert caught.value.code == "WORK_DIR_INSIDE_CANDIDATE"
    assert not (repo / "inside").exists()


# ===========================================================================
# 2026-12-21 second independent audit: S1-S5 fault injection
# ===========================================================================


def _dashboard_restart_rows(
    repo: Path,
    *,
    task_name: str = "CNNC-Dashboard-ReadOnly",
    task_path: str = "\\",
    state: str = "Running",
    command: str | None = None,
    arguments: str | None = None,
    working_directory: str | None = None,
    duplicate: bool = False,
    xml_override: str | None = None,
) -> list[dict]:
    from xml.sax.saxutils import escape

    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    if not guard.exists():
        guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    command = command or sys.executable
    arguments = arguments or (
        f'-B "{guard}" serve --repo-root "{repo}" --log-root "{repo / "runtime" / "dashboard_service"}"'
    )
    working_directory = working_directory or str(repo)
    xml = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        "<Task><Actions><Exec>"
        f"<Command>{escape(command)}</Command>"
        f"<Arguments>{escape(arguments)}</Arguments>"
        f"<WorkingDirectory>{escape(working_directory)}</WorkingDirectory>"
        "</Exec></Actions></Task>"
    )
    if xml_override is not None:
        xml = xml_override
    row = {
        "task_name": task_name,
        "task_path": task_path,
        "state": state,
        "xml": xml,
    }
    return [row, row] if duplicate else [row]


def _count_reset_calls(monkeypatch) -> list[tuple]:
    real_git = mrr._git
    resets: list[tuple] = []

    def tracked_git(repo, *args, **kwargs):
        if args[:1] == ("reset",):
            resets.append(tuple(args))
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(mrr, "_git", tracked_git)
    return resets


@pytest.mark.parametrize(
    "bad_name",
    [
        "CNNC-PriceAudit-Incremental",
        "CNNC-CustomerPrewarm-Local",
        "CNNC-Dashboard-ReadOnly' ; Start-ScheduledTask -TaskName 'CNNC-PriceAudit-Incremental",
        "",
        "CNNC-Dashboard-HealthCheck",
    ],
)
def test_s1_rollback_rejects_non_whitelist_restart_before_any_side_effect(
    seeded, monkeypatch, bad_name
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    resets = _count_reset_calls(monkeypatch)
    restarted: list[str] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(str(args[0])) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
        restart_dashboard_task=bad_name,
    )
    assert record["ok"] is False
    assert record["executed"] is False
    assert record["error_code"] == "DASHBOARD_RESTART_NOT_ALLOWED"
    assert record["task_stop_count"] == 0 and record["task_start_count"] == 0
    assert resets == [] and restarted == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()


@pytest.mark.parametrize(
    "variant",
    [
        "wrong_path", "duplicate", "wrong_script", "wrong_repo_arg", "wrong_workdir",
        "wrong_interpreter", "python_c_wrapper", "missing_log_root", "extra_arg",
    ],
)
def test_s1_restart_requires_live_task_xml_and_repo_identity(seeded, monkeypatch, variant):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    base_args = f'-B "{guard}" serve --repo-root "{repo}" --log-root "{repo / "runtime" / "dashboard_service"}"'
    kwargs: dict = {}
    if variant == "wrong_path":
        kwargs["task_path"] = "\\Other\\"
    elif variant == "duplicate":
        kwargs["duplicate"] = True
    elif variant == "wrong_script":
        kwargs["arguments"] = f'"{repo / "scripts" / "approve_saas_audit_excel.py"}" --execute'
    elif variant == "wrong_repo_arg":
        kwargs["arguments"] = f'-B "{guard}" serve --repo-root "{repo.parent}" --log-root "{repo / "runtime" / "dashboard_service"}"'
    elif variant == "wrong_workdir":
        kwargs["working_directory"] = str(repo.parent)
    elif variant == "wrong_interpreter":
        kwargs["command"] = str(repo / "python.exe")
    elif variant == "python_c_wrapper":
        kwargs["arguments"] = (
            f'-c "print(1)" -B "{guard}" serve --repo-root "{repo}" '
            f'--log-root "{repo / "runtime" / "dashboard_service"}"'
        )
    elif variant == "missing_log_root":
        kwargs["arguments"] = f'-B "{guard}" serve --repo-root "{repo}"'
    elif variant == "extra_arg":
        kwargs["arguments"] = (
            f'-B "{guard}" serve --repo-root "{repo}" '
            f'--log-root "{repo / "runtime" / "dashboard_service"}" --unexpected x'
        )
    rows = _dashboard_restart_rows(repo, **kwargs)
    resets = _count_reset_calls(monkeypatch)
    restarted: list[str] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(str(args[0])) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] in {
        "DASHBOARD_TASK_PATH_UNEXPECTED",
        "DASHBOARD_TASK_IDENTITY_UNVERIFIED",
        "DASHBOARD_TASK_ACTION_UNEXPECTED",
        "DASHBOARD_TASK_SCRIPT_OUTSIDE_BOUND_REPO",
        "DASHBOARD_TASK_REPO_UNEXPECTED",
        "DASHBOARD_TASK_WORKDIR_UNEXPECTED",
        "DASHBOARD_TASK_EXECUTABLE_UNEXPECTED",
        "DASHBOARD_TASK_LOG_ROOT_UNEXPECTED",
    }
    assert record["task_stop_count"] == 0 and record["task_start_count"] == 0
    assert resets == [] and restarted == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s1_reset_failure_never_restarts_task(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    rows = _dashboard_restart_rows(repo)
    real_git = mrr._git
    restarted: list[str] = []

    def failing_git(repo_path, *args, **kwargs):
        if args[:1] == ("reset",):
            return subprocess.CompletedProcess(
                ["git", "reset"], 1, b"", b"simulated reset failure"
            )
        return real_git(repo_path, *args, **kwargs)

    monkeypatch.setattr(mrr, "_git", failing_git)
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(str(args[0])) or {"restarted": True, "health_ok": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["git_returncode"] == 1
    assert restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s1_only_fully_validated_rollback_restarts_readonly_dashboard(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    rows = _dashboard_restart_rows(repo)
    restarted: list[str] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda name, *args, **kwargs: restarted.append(name)
        or {"task": name, "restarted": True, "health_ok": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert record["ok"] is True and record["executed"] is True
    assert record["verdict"] == "ROLLED_BACK"
    assert restarted == ["CNNC-Dashboard-ReadOnly"]
    assert record["task_stop_count"] == record["task_start_count"] == 1
    assert record["dashboard_task_identity"]["subcommand"] == "serve"


def test_s1_dashboard_task_change_after_reset_is_rechecked_before_restart(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    valid_rows = _dashboard_restart_rows(repo)
    changed_rows = _dashboard_restart_rows(repo, task_path="\\Unexpected\\")
    calls = {"n": 0}

    def collector():
        calls["n"] += 1
        return changed_rows if calls["n"] >= 4 else valid_rows

    restarted: list[str] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(str(args[0])) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=collector,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert calls["n"] >= 4
    assert record["head_after"] == seeded["base"]
    assert record["executed"] is True and record["ok"] is False
    assert record["error_code"] == "DASHBOARD_TASK_CHANGED_BEFORE_RESTART"
    assert restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert record["dashboard_restart"]["skipped"] is True


# ---------------------------------------------------------------------------
# R3 2026-12-22: runtime real identity, full task XML, Unicode lineage
# ---------------------------------------------------------------------------


@pytest.fixture
def junction_links():
    """Track junctions created in tmp_path and remove only the links."""
    links: list[Path] = []
    yield links
    for link in reversed(links):
        try:
            if os.path.isjunction(link):
                os.rmdir(link)
        except OSError:
            pass


def _r3_make_junction(link: Path, target: Path, links: list[Path]) -> None:
    import _winapi

    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    links.append(link)


def _r3_seed_junction_backup(tmp_path: Path, links: list[Path]):
    repo, base, deployed = _seed_repo(tmp_path)
    # This is a disposable test repo: replace its ordinary runtime with a
    # production-like junction while the SQLite fixture lives outside the repo.
    shutil.rmtree(repo / "runtime")
    target_a = tmp_path / "runtime-target-A"
    live = target_a / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    _make_state_db(live)
    live.with_name("incremental_price_audit.lock").write_bytes(b"0")
    _r3_make_junction(repo / "runtime", target_a, links)
    backup, result = _create_backup(tmp_path, repo, base, deployed)
    return repo, base, deployed, target_a, backup, result


def _r3_repoint_runtime_copy(repo: Path, target_a: Path, tmp_path: Path, links: list[Path]) -> Path:
    target_b = tmp_path / "runtime-target-B"
    shutil.copytree(target_a / "incremental_price_audit", target_b / "incremental_price_audit")
    os.rmdir(repo / "runtime")
    _r3_make_junction(repo / "runtime", target_b, links)
    return target_b


def _r3_assert_refused_execute(monkeypatch, repo: Path, deployed: str, backup: Path, db_paths):
    before = {str(path): _sha(path) if path.exists() else None for path in db_paths}
    resets = _count_reset_calls(monkeypatch)
    restarted: list = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert record["ok"] is False
    assert record["executed"] is False
    assert resets == []
    assert restarted == []
    assert record["task_stop_count"] == 0
    assert record["task_start_count"] == 0
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert {str(path): _sha(path) if path.exists() else None for path in db_paths} == before
    return record


def test_r3_stable_runtime_junction_binding_survives_normal_growth_and_execute(
    tmp_path, junction_links, monkeypatch
):
    repo, base, deployed, target_a, backup, result = _r3_seed_junction_backup(
        tmp_path, junction_links
    )
    live = target_a / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    binding = result["manifest"]["runtime_binding"]
    assert binding["schema_version"] == 1
    assert binding["logical_runtime_root"] == str(repo / "runtime" / "incremental_price_audit")
    assert binding["resolved_runtime_root"] == os.path.realpath(target_a / "incremental_price_audit")
    assert binding["resolved_state_db"] == os.path.realpath(live)
    assert binding["business_date"] == BUSINESS_DATE
    for key in (
        "prod_root_identity", "runtime_dir_identity", "date_dir_identity", "state_db_identity"
    ):
        assert binding[key]["ok"] is True
        assert binding[key]["file_id"] and binding[key]["volume_id"]
    first = _precheck(backup, repo)
    assert first["ok"] is True, first["failures"]
    first_sha = _sha(live)
    connection = sqlite3.connect(str(live))
    try:
        connection.execute(
            "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
            (BUSINESS_DATE, "NORMAL_GROWTH", 77),
        )
        connection.commit()
    finally:
        connection.close()
    assert _sha(live) != first_sha  # normal production growth, same file object
    grown = _precheck(backup, repo)
    assert grown["ok"] is True, grown["failures"]
    grown_sha = _sha(live)
    resets = _count_reset_calls(monkeypatch)
    restarted: list = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is True and record["verdict"] == "ROLLED_BACK", record.get("error_code")
    assert record["head_after"] == base and len(resets) == 1
    assert record["database_untouched"] is True and _sha(live) == grown_sha
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert restarted == []


@pytest.mark.parametrize(
    "variant",
    [
        "repoint_same_bytes_same_date_same_shape",
        "target_replaced_at_same_canonical_path",
        "runtime_junction_missing",
        "identity_unavailable",
        "nested_database_junction_repointed",
    ],
)
def test_r3_runtime_binding_refuses_changed_unavailable_or_unknown_target(
    tmp_path, junction_links, monkeypatch, variant
):
    repo, base, deployed, target_a, backup, result = _r3_seed_junction_backup(
        tmp_path, junction_links
    )
    live = target_a / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    original_sha = _sha(live)
    db_paths = [live]
    if variant == "repoint_same_bytes_same_date_same_shape":
        target_b = _r3_repoint_runtime_copy(repo, target_a, tmp_path, junction_links)
        live_b = target_b / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
        assert _sha(live_b) == original_sha
        assert live_b.parent.name == live.parent.name
        db_paths.append(live_b)
    elif variant == "target_replaced_at_same_canonical_path":
        moved = tmp_path / "runtime-target-A-original"
        target_a.rename(moved)
        shutil.copytree(moved, target_a)
        assert _sha(live) == original_sha
    elif variant == "runtime_junction_missing":
        os.rmdir(repo / "runtime")
    elif variant == "identity_unavailable":
        monkeypatch.setattr(
            mrr,
            "_filesystem_identity",
            lambda path: {"ok": False, "error": "simulated_identity_probe_unavailable"},
            raising=False,
        )
    elif variant == "nested_database_junction_repointed":
        date_dir = live.parent
        moved_date = date_dir.with_name(BUSINESS_DATE + "-original")
        date_dir.rename(moved_date)
        target_b_db = tmp_path / "database-target-B"
        shutil.copytree(moved_date, target_b_db)
        _r3_make_junction(date_dir, target_b_db, junction_links)
        live_b = target_b_db / "state.sqlite3"
        assert _sha(live_b) == original_sha
        db_paths = [moved_date / "state.sqlite3", live_b]
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert report["verdict"] == "REFUSED"
    failed = _failed_names(report)
    if variant == "identity_unavailable":
        assert "runtime_root_matches_manifest" in failed
    elif variant == "nested_database_junction_repointed":
        assert failed & {
            "state_db_path_matches_manifest_source",
            "state_db_identity_matches_backup",
            "bound_state_db_available",
        }
    else:
        assert "runtime_root_matches_manifest" in failed
    record = _r3_assert_refused_execute(monkeypatch, repo, deployed, backup, db_paths)
    assert record["mode"] == "EXECUTE_REFUSED"
    assert record["precheck"]["ok"] is False
    if variant == "repoint_same_bytes_same_date_same_shape":
        binding = report["observations"]["runtime_binding"]
        assert binding["runtime_root_matches_manifest"] is False
        assert os.path.normcase(binding["current_manifest_runtime_realpath"]) != os.path.normcase(
            binding["recorded_runtime_realpath"]
        )


def test_r3_runtime_repoint_after_first_precheck_is_refused_before_reset(
    tmp_path, junction_links, monkeypatch
):
    repo, base, deployed, target_a, backup, _result = _r3_seed_junction_backup(
        tmp_path, junction_links
    )
    live = target_a / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def repoint_after_first(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            assert result["ok"] is True
            b = tmp_path / "runtime-target-B"
            shutil.copytree(
                target_a / "incremental_price_audit", b / "incremental_price_audit"
            )
            os.rmdir(repo / "runtime")
            _r3_make_junction(repo / "runtime", b, junction_links)
        return result

    monkeypatch.setattr(mrr, "run_precheck", repoint_after_first)
    resets = _count_reset_calls(monkeypatch)
    restarted: list = []
    valid_task_rows = _dashboard_restart_rows(repo)
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    before = _sha(live)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: valid_task_rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert calls["n"] >= 1
    assert record["ok"] is False and record["executed"] is False
    assert resets == [] and restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert _sha(live) == before


def test_r3_legacy_manifest_without_runtime_identity_is_integrity_only(
    seeded, monkeypatch
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    _tamper_manifest(backup, lambda document: document.pop("runtime_binding", None))
    verified = mrr.verify_backup(backup)
    assert verified["ok"] is True, verified["failures"]
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "runtime_identity_recorded" in _failed_names(report)
    live = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    record = _r3_assert_refused_execute(monkeypatch, repo, deployed, backup, [live])
    assert record["executed"] is False


def _r3_task_xml(repo: Path, variant: str) -> str:
    raw = _dashboard_restart_rows(repo)[0]["xml"]
    base = re.sub(r"^\s*<\?xml[^>]*\?>", "", raw, count=1)
    namespace = '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
    exec_node = re.search(r"<Exec>.*?</Exec>", base, re.S).group(0)
    actions_node = re.search(r"<Actions>.*?</Actions>", base, re.S).group(0)
    command_node = re.search(r"<Command>.*?</Command>", base, re.S).group(0)
    arguments_node = re.search(r"<Arguments>.*?</Arguments>", base, re.S).group(0)
    workdir_node = re.search(r"<WorkingDirectory>.*?</WorkingDirectory>", base, re.S).group(0)
    if variant == "valid":
        return base
    if variant == "valid_namespace":
        return base.replace("<Task>", namespace, 1).replace("<Actions>", '<Actions Context="Author">', 1)
    if variant == "comhandler":
        return base.replace("</Actions>", "<ComHandler><ClassId>{00000000-0000-0000-0000-000000000000}</ClassId></ComHandler></Actions>")
    if variant == "unknown_action":
        return base.replace("</Actions>", "<FutureAction><Payload>harmless-test</Payload></FutureAction></Actions>")
    if variant == "multiple_exec":
        return base.replace(exec_node, exec_node + exec_node, 1)
    if variant == "multiple_actions":
        return base.replace("</Task>", actions_node + "</Task>", 1)
    if variant == "multiple_actions_with_unknown":
        return base.replace("</Task>", "<Actions><FutureAction/></Actions></Task>", 1)
    if variant == "empty_actions":
        return base.replace(actions_node, "<Actions></Actions>", 1)
    if variant == "missing_workdir":
        return base.replace(workdir_node, "", 1)
    if variant == "empty_workdir":
        return base.replace(workdir_node, "<WorkingDirectory>   </WorkingDirectory>", 1)
    if variant == "wrong_workdir":
        return base.replace(workdir_node, f"<WorkingDirectory>{repo.parent}</WorkingDirectory>", 1)
    if variant == "duplicate_command":
        return base.replace(command_node, command_node + command_node, 1)
    if variant == "duplicate_arguments":
        return base.replace(arguments_node, arguments_node + arguments_node, 1)
    if variant == "duplicate_workdir":
        return base.replace(workdir_node, workdir_node + workdir_node, 1)
    if variant == "unknown_exec_child":
        return base.replace(arguments_node, arguments_node + "<Sleep>1</Sleep>", 1)
    if variant == "namespace_mismatch_exec":
        return base.replace("<Exec>", '<x:Exec xmlns:x="urn:cnnc-test:unexpected">', 1).replace("</Exec>", "</x:Exec>", 1)
    if variant == "extra_argument":
        return base.replace(arguments_node, arguments_node.replace("</Arguments>", ' --unexpected harmless' + "</Arguments>"), 1)
    raise AssertionError(f"unknown task XML variant: {variant}")


@pytest.mark.parametrize("variant", ["valid", "valid_namespace"])
def test_r3_dashboard_full_definition_accepts_only_normal_named_actions(tmp_path, variant):
    repo, _base, _deployed = _seed_repo(tmp_path)
    rows = _dashboard_restart_rows(repo, xml_override=_r3_task_xml(repo, variant))
    identity = mrr._validate_dashboard_task_identity(
        rows, task_name="CNNC-Dashboard-ReadOnly", prod_root=repo
    )
    assert identity["task_name"] == "CNNC-Dashboard-ReadOnly"
    assert identity["task_path"] == "\\"
    assert identity["action_count"] == 1
    assert identity["actions_container_count"] == 1
    assert len(identity["definition_sha256"]) == 64
    assert identity["working_directory"] == str(repo.resolve())


@pytest.mark.parametrize(
    "variant",
    [
        "comhandler", "unknown_action", "multiple_exec", "multiple_actions",
        "multiple_actions_with_unknown",
        "empty_actions", "missing_workdir", "empty_workdir", "wrong_workdir",
        "duplicate_command", "duplicate_arguments", "duplicate_workdir",
        "unknown_exec_child", "namespace_mismatch_exec", "extra_argument",
    ],
)
def test_r3_dashboard_full_definition_rejects_extra_or_ambiguous_actions(tmp_path, variant):
    repo, _base, _deployed = _seed_repo(tmp_path)
    rows = _dashboard_restart_rows(repo, xml_override=_r3_task_xml(repo, variant))
    with pytest.raises(mrr.RollbackRefusal) as caught:
        mrr._validate_dashboard_task_identity(
            rows, task_name="CNNC-Dashboard-ReadOnly", prod_root=repo
        )
    assert caught.value.code.startswith("DASHBOARD_TASK_")


@pytest.mark.parametrize("variant", ["comhandler", "missing_workdir", "duplicate_command"])
def test_r3_invalid_full_task_definition_refused_before_any_rollback_side_effect(
    seeded, monkeypatch, variant
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    rows = _dashboard_restart_rows(repo, xml_override=_r3_task_xml(repo, variant))
    resets = _count_reset_calls(monkeypatch)
    restarted: list = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"].startswith("DASHBOARD_TASK_")
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert resets == [] and restarted == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()


@pytest.mark.parametrize("after_variant", ["comhandler", "missing_workdir", "extra_argument"])
def test_r3_task_definition_change_after_reset_blocks_restart_and_reports_incomplete(
    seeded, monkeypatch, after_variant
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    valid_rows = _dashboard_restart_rows(repo)
    changed_rows = _dashboard_restart_rows(
        repo, xml_override=_r3_task_xml(repo, after_variant)
    )
    calls = {"n": 0}

    def collector():
        calls["n"] += 1
        return changed_rows if calls["n"] >= 4 else valid_rows

    restarted: list = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=collector,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert calls["n"] >= 4
    assert record["executed"] is True
    assert record["head_after"] == seeded["base"]
    assert record["ok"] is False and record["verdict"] == "ROLLBACK_INCOMPLETE"
    assert record["error_code"] == "DASHBOARD_TASK_CHANGED_BEFORE_RESTART"
    assert record["task_recheck_failure_code"].startswith("DASHBOARD_TASK_")
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert restarted == []
    assert record["dashboard_restart"]["skipped"] is True


@pytest.mark.parametrize("quotepath", ["true", "false"])
@pytest.mark.parametrize(
    "variant",
    [
        "english_sensitive_to_unicode_plain",
        "unicode_sensitive_to_ascii_plain",
        "unicode_sensitive_to_unicode_plain",
        "case_variant_sensitive_to_unicode_plain",
        "copy_keeps_source",
        "copy_then_delete_source",
        "multi_commit_rename_chain",
    ],
)
def test_r3_git_machine_paths_cover_unicode_rename_copy_and_history(
    tmp_path, quotepath, variant
):
    repo = tmp_path / "unicode-history"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "rollback-test@example.invalid")
    _git(repo, "config", "user.name", "Rollback Test")
    _git(repo, "config", "commit.gpgsign", "false")
    # Local-only configuration in the disposable repo; never touch global Git.
    _git(repo, "config", "core.quotepath", quotepath)
    paths = {
        "english_sensitive_to_unicode_plain": (
            "data/latest_saas.curl", "docs/说明 样本.txt"
        ),
        "unicode_sensitive_to_ascii_plain": (
            "资料/登录态.curl", "docs/neutral.txt"
        ),
        "unicode_sensitive_to_unicode_plain": (
            "资料/凭证.curl", "文档/最终 结果.txt"
        ),
        "case_variant_sensitive_to_unicode_plain": (
            "DATA/Latest_SaaS.CURL", "docs/说明大写.txt"
        ),
        "copy_keeps_source": ("data/latest_saas.curl", "说明/副本 保留源.txt"),
        "copy_then_delete_source": ("data/latest_saas.curl", "说明/副本 删除源.txt"),
        "multi_commit_rename_chain": ("data/latest_saas.curl", "资料/最终 名称.log"),
    }
    old_path, final_path = paths[variant]
    old_file = repo / old_path
    old_file.parent.mkdir(parents=True, exist_ok=True)
    payload = b"HARMLESS_R3_UNICODE_MARKER_5d3a\n"
    old_file.write_bytes(payload)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "sensitive-named harmless fixture")
    old_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if variant == "copy_keeps_source":
        target = repo / final_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old_file.read_bytes())
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "copy to ordinary unicode path, source remains")
    elif variant == "copy_then_delete_source":
        target = repo / final_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old_file.read_bytes())
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "copy to ordinary path")
        old_file.unlink()
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "delete original sensitive path")
    elif variant == "multi_commit_rename_chain":
        first = repo / "docs" / "说明 样本.txt"
        first.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", old_path, "docs/说明 样本.txt")
        _git(repo, "commit", "-m", "rename to unicode plain intermediate")
        (repo / "资料").mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", "docs/说明 样本.txt", "资料/最终 名称.log")
        _git(repo, "commit", "-m", "rename again to unicode plain final")
    else:
        target = repo / final_path
        target.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", old_path, final_path)
        _git(repo, "commit", "-m", "rename sensitive path to ordinary unicode path")
    new_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    # Prove the test really exercises Git's default quoted output rather than
    # a permissive global quoting configuration.
    if quotepath == "true":
        display = _git(repo, "diff", "--name-status", old_sha, new_sha).stdout
        assert "\\350" in display or "\\345" in display or "\\350" in display or "\\346" in display or "\\347" in display
    destinations = mrr._sensitive_rename_destinations(repo, old_sha, new_sha)
    history = mrr._sensitive_renamed_paths_in_history(repo, new_sha)
    assert final_path in destinations
    assert final_path in history
    if variant == "multi_commit_rename_chain":
        assert "docs/说明 样本.txt" in history
    # A harmless ordinary Unicode path is not excluded by the sensitive policy.
    assert not mrr._is_secret_path(final_path)


def test_r3_unicode_chain_excluded_from_candidate_rollback_archive_and_overlay(tmp_path):
    repo, old, original_candidate = _seed_rehearsal_repo(tmp_path)
    _git(repo, "config", "core.quotepath", "true")
    _git(repo, "checkout", old)
    marker = "HARMLESS_R3_UNICODE_CHAIN_SECRET_6e4b"
    overlay_marker = "HARMLESS_R3_UNICODE_OVERLAY_SECRET_7f5c"
    (repo / "data").mkdir(exist_ok=True)
    (repo / "data" / "latest_saas.curl").write_text(f"Cookie={marker}\n", encoding="utf-8")
    (repo / "data" / "second.curl").write_text(f"Cookie={overlay_marker}\n", encoding="utf-8")
    _git(repo, "add", "-f", "data/latest_saas.curl", "data/second.curl")
    _git(repo, "commit", "-m", "old fixture with harmless credential-like markers")
    (repo / "docs").mkdir(exist_ok=True)
    _git(repo, "mv", "data/latest_saas.curl", "docs/说明 样本.txt")
    _git(repo, "commit", "-m", "rename to unicode plain intermediary")
    (repo / "资料").mkdir(exist_ok=True)
    final_rel = "资料/最终 名称.log"
    _git(repo, "mv", "docs/说明 样本.txt", final_rel)
    _git(repo, "commit", "-m", "rename to final unicode plain path")
    rollback_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "cherry-pick", original_candidate)
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    dirty_rel = "未暂存/改名 说明.txt"
    (repo / "未暂存").mkdir(exist_ok=True)
    os.replace(repo / "data" / "second.curl", repo / dirty_rel)
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(
        tmp_path,
        repo,
        rollback_sha,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-unicode",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    _assert_no_secret_anywhere(Path(report["work_dir"]), (marker, overlay_marker))
    assert final_rel in report["candidate"]["sensitive_rename_exclusions"]
    assert final_rel in report["rollback"]["sensitive_rename_exclusions"]
    tree = Path(report["work_dir"])
    for name in ("candidate-tree", "rollback-tree"):
        assert not (tree / name / final_rel).exists()
        assert not (tree / name / dirty_rel).exists()
        assert not (tree / name / "data" / "second.curl").exists()
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay[dirty_rel]["action"] == "excluded_sensitive"
    assert report["rollback"]["archive_excluded_sensitive"]


def test_r3_ordinary_unicode_files_are_preserved_in_archive_staged_backup_and_overlay(
    tmp_path,
):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    normal_committed = repo / "docs" / "普通 中文说明.txt"
    normal_committed.parent.mkdir(exist_ok=True)
    normal_committed.write_text("HARMLESS_UNICODE_NORMAL=1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "ordinary unicode documentation")
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    normal_untracked = repo / "docs" / "追加 中文说明.txt"
    normal_untracked.write_text("HARMLESS_UNICODE_UNTRACKED=2\n", encoding="utf-8")
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(
        tmp_path,
        repo,
        old,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-unicode-normal",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    tree = Path(report["work_dir"]) / "candidate-tree"
    assert (tree / "docs" / "普通 中文说明.txt").read_text(encoding="utf-8") == "HARMLESS_UNICODE_NORMAL=1\n"
    assert (tree / "docs" / "追加 中文说明.txt").read_text(encoding="utf-8") == "HARMLESS_UNICODE_UNTRACKED=2\n"
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay["docs/追加 中文说明.txt"]["action"] == "copied"


def test_r3_unicode_sensitive_rename_excluded_but_ordinary_staged_file_preserved_in_backup(
    tmp_path,
):
    repo, base, deployed = _seed_repo(tmp_path)
    (repo / "docs").mkdir(exist_ok=True)
    _git(repo, "mv", "data/model.env", "docs/说明 样本.txt")
    ordinary = repo / "docs" / "普通 新增说明.txt"
    ordinary.write_text("HARMLESS_STAGED_UNICODE=3\n", encoding="utf-8")
    _git(repo, "add", "docs/普通 新增说明.txt")
    backup, _result = _create_backup(tmp_path, repo, base, deployed)
    secret_marker = b"super-secret-model-key"
    for path in backup.rglob("*"):
        if path.is_file():
            assert secret_marker not in path.read_bytes(), path
    copied = backup / "modified-working-files" / "docs" / "普通 新增说明.txt"
    assert copied.read_text(encoding="utf-8") == "HARMLESS_STAGED_UNICODE=3\n"
    assert "HARMLESS_STAGED_UNICODE=3".encode("utf-8") in (backup / "git-diff.patch").read_bytes()
    manifest = json.loads((backup / "RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["git"]["modified_tracked"]["docs/普通 新增说明.txt"]["backed_up"] is True
    assert not (backup / "modified-working-files" / "docs" / "说明 样本.txt").exists()


@pytest.mark.parametrize(
    "pid,command,expected",
    [
        (500, 'python "{prod}\\scripts\\manage_release_rollback.py" precheck --backup-dir E:\\evidence\\rollback', False),
        (501, 'python "{prod}\\scripts\\dashboard_service_guard.py" serve --repo-root "{prod}"', False),
        (502, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --file preview.xlsx', False),
        (503, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx', True),
        (504, 'python "{prod}\\scripts\\manage_release_rollback.py" precheck --backup-dir E:\\evidence\\rollback; python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx', True),
        (505, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx; python "{prod}\\scripts\\manage_release_rollback.py" precheck --backup-dir E:\\evidence\\rollback', True),
        (506, 'python {prod}\\scripts\\dashboard_service_guard.py serve --repo-root {prod}; python "{prod}\\scripts\\reject_saas_audit_excel.py" --execute --file y.xlsx', True),
        (507, 'python "{prod}\\scripts\\reject_saas_audit_excel.py" --execute --file y.xlsx; python {prod}\\scripts\\dashboard_service_guard.py serve --repo-root {prod}', True),
        (508, 'python "{prod}\\scripts\\incremental_price_audit.py" status; python "{prod}\\scripts\\incremental_price_audit.py" lock-status', False),
        (509, 'python "{prod}\\scripts\\incremental_price_audit.py" status; python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx', True),
        (510, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx; python "{prod}\\scripts\\incremental_price_audit.py" status', True),
        (511, 'python -m scripts.approve_saas_audit_excel --execute --file x.xlsx --repo "{prod}"', True),
        (512, 'python "E:\\another-repo\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx', False),
        (513, 'python -m pytest tests/test_approve_saas_audit_excel.py tests/test_release_rollback.py', False),
        (514, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --help', False),
        (515, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --preview --file preview.xlsx', False),
        (516, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --exe --file x.xlsx', True),
        (517, 'python "{prod}\\scripts\\manage_release_rollback.py" precheck; python "{prod}\\scripts\\incremental_price_audit.py" status; python "{prod}\\scripts\\reject_saas_audit_excel.py" --execute; python "{prod}\\scripts\\cnnc_auth_refresh.py" --status', True),
        (518, 'python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx; python "{prod}\\scripts\\reject_saas_audit_excel.py" --execute --file y.xlsx', True),
        (519, 'python "{prod}\\scripts\\dashboard_service_guard.py" serve --repo-root "{prod}"; python "{prod}\\scripts\\incremental_price_audit.py" status', False),
    ],
)
def test_r3_writer_candidates_allow_readonly_only_when_whole_command_is_readonly(pid, command, expected):
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    rows = [{
        "pid": pid,
        "ppid": 1,
        "name": "powershell.exe" if ";" in command else "python.exe",
        "command_line": command.format(prod=prod),
    }]
    writers = mrr.writer_process_candidates(rows, prod_root=prod, runtime_root=runtime)
    assert {item["pid"] for item in writers} == ({pid} if expected else set())


def test_r3_mixed_writer_wrapper_is_detected_before_and_after_child_appears():
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    wrapper = {
        "pid": 530,
        "ppid": 1,
        "name": "powershell.exe",
        "command_line": (
            f'powershell -NoProfile -Command "python {prod}\\scripts\\dashboard_service_guard.py serve; '
            f'python -m scripts.reject_saas_audit_excel --execute --file y.xlsx"'
        ),
    }
    child = {"pid": 531, "ppid": 530, "name": "node.exe", "command_line": "node helper.js"}
    before = mrr.writer_process_candidates([wrapper], prod_root=prod, runtime_root=runtime)
    assert [item["pid"] for item in before] == [530]
    after = mrr.writer_process_candidates([wrapper, child], prod_root=prod, runtime_root=runtime)
    assert {item["pid"] for item in after} == {530, 531}
    child_record = next(item for item in after if item["pid"] == 531)
    assert child_record["matched_by"] == "descendant_of:530"


def test_r3_mixed_readonly_writer_process_blocks_real_precheck(seeded):
    repo, backup = seeded["repo"], seeded["backup"]
    prod = repo.resolve()
    rows = [{
        "pid": 10420,
        "ppid": 1,
        "name": "powershell.exe",
        "command_line": (
            f'python "{prod}\\scripts\\manage_release_rollback.py" precheck --backup-dir E:\\evidence\\rollback; '
            f'python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx'
        ),
    }]
    report = _precheck(backup, repo, process_collector=lambda: rows)
    assert report["ok"] is False
    assert "no_writer_process" in _failed_names(report)


def test_s2_second_backup_verify_failure_refuses_before_reset(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    real_verify = mrr.verify_backup
    calls = {"n": 0}

    def flaky_verify(path):
        calls["n"] += 1
        result = real_verify(path)
        if calls["n"] == 2:
            result = dict(result)
            result["ok"] = False
            result["failures"] = [{"name": "simulated_second_verify_failure"}]
        return result

    resets = _count_reset_calls(monkeypatch)
    monkeypatch.setattr(mrr, "verify_backup", flaky_verify)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert calls["n"] >= 2
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] == "BACKUP_CHANGED_BEFORE_RESET"
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s2_backup_mutation_between_guard_stages_refuses_before_reset(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def mutating_precheck(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            with (backup / "git-log.txt").open("ab") as handle:
                handle.write(b"tampered after first precheck\n")
        return result

    resets = _count_reset_calls(monkeypatch)
    monkeypatch.setattr(mrr, "run_precheck", mutating_precheck)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] == "BACKUP_CHANGED_BEFORE_RESET"
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s2_resealed_manifest_with_new_checksum_cannot_switch_verified_object(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def resealing_precheck(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            _tamper_manifest(backup, lambda doc: doc.update({"created_at": doc["created_at"] + "+resealed"}))
        return result

    resets = _count_reset_calls(monkeypatch)
    monkeypatch.setattr(mrr, "run_precheck", resealing_precheck)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert mrr.verify_backup(backup)["ok"] is True  # attacker re-sealed consistently
    assert record["ok"] is False and record["executed"] is False
    assert record["first_manifest_sha256"] != record["second_manifest_sha256"]
    assert record["error_code"] == "BACKUP_CHANGED_BEFORE_RESET"
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s2_resealed_manifest_cannot_switch_to_a_different_ancestor_target(tmp_path, monkeypatch):
    work = tmp_path / "target-switch"
    work.mkdir()
    repo, base, deployed = _seed_repo(work)
    # Build a real older ancestor/root with plumbing, then repoint main to a
    # new candidate commit whose parent is the re-created base commit.
    base_tree = _git(repo, "rev-parse", f"{base}^{{tree}}").stdout.strip()
    deployed_tree = _git(repo, "rev-parse", f"{deployed}^{{tree}}").stdout.strip()
    old_root = _git(repo, "commit-tree", base_tree, "-m", "older-root").stdout.strip()
    new_base = _git(repo, "commit-tree", base_tree, "-p", old_root, "-m", "new-base").stdout.strip()
    new_deployed = _git(repo, "commit-tree", deployed_tree, "-p", new_base, "-m", "new-candidate").stdout.strip()
    _git(repo, "update-ref", "refs/heads/main", new_deployed, deployed)
    backup, _result = _create_backup(work, repo, new_base, new_deployed)
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def switching_precheck(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            _tamper_manifest(
                backup,
                lambda doc: doc.update(
                    {
                        "rollback_target_sha": old_root,
                        "rollback_target_requested": old_root,
                        "rollback_target_tree": base_tree,
                        "rollback_target_subject": "older-root",
                    }
                ),
            )
        return result

    resets = _count_reset_calls(monkeypatch)
    monkeypatch.setattr(mrr, "run_precheck", switching_precheck)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    # The attacker's manifest is internally valid and re-sealed; only binding
    # to the first verified manifest SHA prevents switching to the older root.
    assert mrr.verify_backup(backup)["ok"] is True
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] == "BACKUP_CHANGED_BEFORE_RESET"
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == new_deployed


def test_s2_branch_change_or_new_writer_after_first_precheck_refuses_before_reset(
    seeded, monkeypatch
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    real_precheck = mrr.run_precheck
    branch_calls = {"n": 0}

    def branch_mutating_precheck(**kwargs):
        result = real_precheck(**kwargs)
        branch_calls["n"] += 1
        if branch_calls["n"] == 1:
            _git(repo, "checkout", "-b", "unexpected-same-sha-branch")
        return result

    resets = _count_reset_calls(monkeypatch)
    monkeypatch.setattr(mrr, "run_precheck", branch_mutating_precheck)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] == "PRECONDITION_CHANGED_BEFORE_RESET"
    assert "branch_matches_manifest" in record["failed_preconditions"]
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s2_writer_appearing_on_final_recheck_refuses_before_reset(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    processes = {"n": 0}

    def collector():
        processes["n"] += 1
        if processes["n"] == 1:
            return []
        return [
            {
                "pid": 424242,
                "ppid": 1,
                "name": "python.exe",
                "command_line": f'python "{repo}\\scripts\\approve_saas_audit_excel.py" --execute',
            }
        ]

    resets = _count_reset_calls(monkeypatch)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=collector,
    )
    assert processes["n"] >= 2
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] == "PRECONDITION_CHANGED_BEFORE_RESET"
    assert "no_writer_process" in record["failed_preconditions"]
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s2_missing_backup_on_second_stage_refuses_before_reset(seeded, monkeypatch):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def removing_precheck(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            backup.rename(backup.with_name(backup.name + "-moved"))
        return result

    resets = _count_reset_calls(monkeypatch)
    monkeypatch.setattr(mrr, "run_precheck", removing_precheck)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is False and record["executed"] is False
    assert record["error_code"] == "BACKUP_CHANGED_BEFORE_RESET"
    assert resets == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


def test_s3_empty_decoy_runtime_is_refused_and_real_locks_db_still_bound(seeded, tmp_path):
    repo, backup = seeded["repo"], seeded["backup"]
    decoy = tmp_path / "empty-runtime"
    decoy.mkdir()
    probed: list[Path] = []
    report = _precheck(
        backup,
        repo,
        runtime_root=decoy,
        lock_probe=lambda root: probed.append(Path(root)) or [],
    )
    assert report["ok"] is False
    names = _failed_names(report)
    assert "runtime_root_matches_manifest" in names
    # It probes/reports the authentic manifest-bound runtime, never the decoy.
    assert probed and all(path.resolve() == (repo / "runtime" / "incremental_price_audit").resolve() for path in probed)
    assert report["runtime_root"] == str((repo / "runtime" / "incremental_price_audit").resolve())
    assert report["observations"]["live_state_db"].endswith(str(BUSINESS_DATE) + "\\state.sqlite3")
    assert report["observations"]["live_state_db_family_before"]["ok"] is True
    assert report["observations"]["live_state_db_family_after"]["ok"] is True


def test_s3_unreadable_lock_is_unknown_and_blocks_precheck(seeded, monkeypatch):
    repo, backup = seeded["repo"], seeded["backup"]
    lock_path = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "incremental_price_audit.lock"
    lock_path.write_bytes(b"0")
    original_open = Path.open

    def guarded_open(self, mode="r", *args, **kwargs):
        if Path(self) == lock_path and "b" in mode and "+" in mode:
            raise PermissionError("simulated inaccessible writer lock")
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "no_active_writer_lock" in _failed_names(report)
    locks = report["observations"]["locks"]
    assert locks["active"] == []
    assert len(locks["unknown"]) == 1
    assert "PermissionError" in locks["unknown"][0]["error"]
    # The historic 2026-12-18 stale lock is confirmed free; the unreadable
    # active-day lock remains unknown and therefore blocks.
    assert locks["confirmed_free"] == 1


def test_s3_wal_only_commit_during_precheck_changes_family_fingerprint(seeded):
    repo, backup = seeded["repo"], seeded["backup"]
    live_db = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    connection = sqlite3.connect(str(live_db))
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute(
            "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
            (BUSINESS_DATE, "WAL_ONLY_WRITE", 99),
        )
        connection.commit()
        main_before = _sha(live_db)

        committed = {"done": False}

        def commit_in_wal():
            if not committed["done"]:
                connection.execute(
                    "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
                    (BUSINESS_DATE, "WAL_ONLY_WRITE_2", 100),
                )
                connection.commit()
                committed["done"] = True
            return []

        report = _precheck(backup, repo, process_collector=commit_in_wal)
        main_after_precheck = _sha(live_db)
    finally:
        connection.close()
    assert committed["done"] is True
    assert main_after_precheck == main_before  # main file alone was deceptive
    assert report["ok"] is False
    assert "live_state_db_unchanged_during_precheck" in _failed_names(report)
    before = report["observations"]["live_state_db_family_before"]
    after = report["observations"]["live_state_db_family_after"]
    assert before["ok"] is True and after["ok"] is True
    assert before["files"]["main"]["sha256"] == after["files"]["main"]["sha256"]
    assert before["files"]["wal"]["sha256"] != after["files"]["wal"]["sha256"]
    assert before["family_sha256"] != after["family_sha256"]


def test_s3_missing_bound_db_does_not_fall_back_to_another_date(seeded):
    repo, backup = seeded["repo"], seeded["backup"]
    runtime = repo / "runtime" / "incremental_price_audit"
    (runtime / BUSINESS_DATE / "state.sqlite3").unlink()
    _make_state_db(runtime / "2099-01-01" / "state.sqlite3", business_date="2099-01-01")
    report = _precheck(backup, repo)
    assert report["ok"] is False
    assert "bound_state_db_available" in _failed_names(report)
    assert BUSINESS_DATE in report["observations"]["live_state_db"]
    assert "2099-01-01" not in report["observations"]["live_state_db"]


def test_s3_resealed_business_date_swap_is_rejected_against_sqlite_metadata(seeded):
    _repo, backup = seeded["repo"], seeded["backup"]

    def change_date(document):
        document["business_date"] = "2026-12-18"
        document["sqlite"]["business_date"] = "2026-12-18"

    _tamper_manifest(backup, change_date)
    result = mrr.verify_backup(backup)
    assert result["ok"] is False
    names = {item["name"] for item in result["failures"]}
    assert "sqlite_business_date_consistent" in names


def test_s3_reparse_directory_that_could_hide_a_lock_is_unknown(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    hidden = runtime / "linked_gate"
    hidden.mkdir(parents=True)
    (hidden / "provider_quota.lock").write_bytes(b"0")
    real_is_symlink = Path.is_symlink

    def simulated_reparse(self):
        if self == hidden:
            return True
        return real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", simulated_reparse)
    locks = mrr.probe_runtime_locks(runtime)
    assert len(locks) == 1
    assert locks[0]["status"] == "unknown"
    assert "link/reparse" in locks[0]["error"]
    assert locks[0]["active"] is False


def test_s4_writer_detection_covers_approval_auth_wrappers_modules_and_children():
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    rows = [
        {"pid": 401, "ppid": 1, "name": "python.exe",
         "command_line": f'python "{prod}\\scripts\\approve_saas_audit_excel.py" --execute --file x.xlsx'},
        {"pid": 402, "ppid": 1, "name": "python.exe",
         "command_line": "C:\\Python314\\python.exe scripts\\reject_saas_audit_excel.py --execute --file y.xlsx"},
        {"pid": 403, "ppid": 1, "name": "python.exe",
         "command_line": "python -m scripts.approve_saas_audit_excel --execute --file z.xlsx"},
        {"pid": 404, "ppid": 1, "name": "python.exe",
         "command_line": f'python "{prod}\\scripts\\approve_saas_audit_excel.py" --file preview-only.xlsx'},
        {"pid": 405, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\incremental_price_audit.py status --business-date 2026-12-21"},
        {"pid": 406, "ppid": 1, "name": "python.exe",
         "command_line": "python -m scripts.incremental_price_audit status"},
        {"pid": 407, "ppid": 1, "name": "python.exe",
         "command_line": "python -m pytest tests/test_approve_saas_audit_excel.py tests/test_release_rollback.py"},
        {"pid": 408, "ppid": 1, "name": "powershell.exe",
         "command_line": f'powershell -NoProfile -File "{prod}\\scripts\\run_incremental_price_audit_scheduled.ps1"'},
        {"pid": 409, "ppid": 1, "name": "python.exe",
         "command_line": f'python "{prod}\\scripts\\cnnc_auth_refresh.py" --run'},
        {"pid": 410, "ppid": 1, "name": "python.exe",
         "command_line": "python E:\\another-repo\\scripts\\approve_saas_audit_excel.py --execute"},
        {"pid": 411, "ppid": 1, "name": "python.exe",
         "command_line": f'python "{prod}\\scripts\\approve_saas_audit_excel.py" "--execute" --file q.xlsx'},
        {"pid": 412, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\reject_saas_audit_excel.py --exec --file r.xlsx"},
        {"pid": 413, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\incremental_price_audit.py doctor"},
        {"pid": 414, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\cnnc_auth_refresh.py --status"},
        {"pid": 415, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\cnnc_auth_refresh.py --selftest"},
        {"pid": 416, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\cnnc_auth_refresh.py --scheduled-refresh-curl --preview"},
        {"pid": 417, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\cnnc_auth_refresh.py --scheduled-refresh-curl"},
        {"pid": 418, "ppid": 1, "name": "python.exe",
         "command_line": "python scripts\\approve_saas_audit_excel.py --exe --file s.xlsx"},
        {"pid": 419, "ppid": 1, "name": "powershell.exe",
         "command_line": "python scripts\\incremental_price_audit.py status; python scripts\\approve_saas_audit_excel.py --execute --file t.xlsx"},
        {"pid": 421, "ppid": 1, "name": "powershell.exe",
         "command_line": "python scripts\\incremental_price_audit.py status; python scripts\\incremental_price_audit.py lock-status"},
        {"pid": 420, "ppid": 401, "name": "node.exe", "command_line": "node helper.js"},
    ]
    writers = mrr.writer_process_candidates(rows, prod_root=prod, runtime_root=runtime)
    assert {item["pid"] for item in writers} == {401, 402, 403, 408, 409, 411, 412, 417, 418, 419, 420}
    child = next(item for item in writers if item["pid"] == 420)
    assert child["matched_by"] == "descendant_of:401"


def test_s5_rehearsal_excludes_committed_dirty_and_untracked_sensitive_files(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    db = _seed_rehearsal_db(tmp_path)
    marker_committed = "CNNC_TEST_ONLY_COMMITTED_SECRET_MARKER_7f31"
    marker_dirty = "CNNC_TEST_ONLY_DIRTY_SECRET_MARKER_8a42"
    marker_untracked = "CNNC_TEST_ONLY_UNTRACKED_SECRET_MARKER_9b53"
    (repo / "data").mkdir(exist_ok=True)
    (repo / "data" / "model.env").write_text(f"KEY={marker_committed}\n", encoding="utf-8")
    (repo / "data" / "auth_state.json").write_text(f'{{"token":"{marker_committed}"}}\n', encoding="utf-8")
    (repo / "data" / "cnnc_auth_storage_state.json").write_text(
        f'{{"cookies":["{marker_committed}"]}}\n', encoding="utf-8"
    )
    (repo / "data" / "latest.curl").write_text(f"Cookie: {marker_committed}\n", encoding="utf-8")
    _git(repo, "add", "-f", "data/model.env", "data/auth_state.json", "data/cnnc_auth_storage_state.json", "data/latest.curl")
    _git(repo, "commit", "-m", "fixture secret-like files")
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    # Dirty tracked sensitive file, untracked sensitive file, and a normal code
    # modification that must still be overlaid for a meaningful rehearsal.
    (repo / "data" / "model.env").write_text(f"KEY={marker_dirty}\n", encoding="utf-8")
    (repo / "data" / "cnnc_auth_storage_state.json").write_text(
        f'{{"cookies":["{marker_dirty}"]}}\n', encoding="utf-8"
    )
    (repo / "data" / "untracked.curl").write_text(f"Cookie: {marker_untracked}\n", encoding="utf-8")
    (repo / "app" / "services" / "new_feature.py").write_text("FEATURE = 'overlay-ok'\n", encoding="utf-8")
    # Two additional rename/copy bypass shapes: a plain-name file with the
    # exact bytes of a sensitive tracked file, and a filesystem rename that
    # was never staged (git exposes delete + untracked, with no orig_path).
    plain_copy = repo / "app" / "services" / "plain_copy.txt"
    plain_copy.write_text((repo / "data" / "model.env").read_text(encoding="utf-8"), encoding="utf-8")
    unstaged_renamed = repo / "app" / "services" / "renamed_not_staged.txt"
    os.replace(repo / "data" / "latest.curl", unstaged_renamed)
    report = _run_rehearsal(
        tmp_path,
        repo,
        old,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-sensitive",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    marker_values = (marker_committed, marker_dirty, marker_untracked)
    _assert_no_secret_anywhere(Path(report["work_dir"]), marker_values)
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay["data/model.env"]["action"] == "excluded_sensitive"
    assert overlay["data/cnnc_auth_storage_state.json"]["action"] == "excluded_sensitive"
    assert overlay["data/untracked.curl"]["action"] == "excluded_sensitive"
    assert overlay["app/services/plain_copy.txt"]["action"] == "excluded_sensitive"
    assert overlay["app/services/renamed_not_staged.txt"]["action"] == "excluded_sensitive"
    assert overlay["app/services/new_feature.py"]["action"] == "copied"
    assert set(report["candidate"]["sensitive_copy_exclusions"]) >= {
        "app/services/plain_copy.txt", "app/services/renamed_not_staged.txt"
    }
    candidate_tree = Path(report["work_dir"]) / "candidate-tree"
    assert not (candidate_tree / "data" / "model.env").exists()
    assert not (candidate_tree / "data" / "auth_state.json").exists()
    assert not (candidate_tree / "data" / "cnnc_auth_storage_state.json").exists()
    assert not (candidate_tree / "data" / "latest.curl").exists()
    assert not (candidate_tree / "app" / "services" / "plain_copy.txt").exists()
    assert not (candidate_tree / "app" / "services" / "renamed_not_staged.txt").exists()
    assert "overlay-ok" in (candidate_tree / "app" / "services" / "new_feature.py").read_text(encoding="utf-8")


def test_s5_config_symlink_to_sensitive_target_is_not_followed_into_backup(tmp_path, monkeypatch):
    repo, base, deployed = _seed_repo(tmp_path)
    config_target = repo / "config" / "public.json"
    config_target.parent.mkdir(parents=True, exist_ok=True)
    config_target.write_text('{"note":"super-secret-cookie"}\n', encoding="utf-8")
    assert config_target.is_file()
    real_policy = mrr._path_has_reparse_component

    def simulated_link(root, relative):
        rel = Path(relative).as_posix()
        if rel in {"config/public.json", "data/model.env"} and Path(root) == repo.resolve():
            return True
        return real_policy(root, relative)

    monkeypatch.setattr(mrr, "_path_has_reparse_component", simulated_link)
    backup, _result = _create_backup(tmp_path, repo, base, deployed)
    marker = b"super-secret-cookie"
    for path in backup.rglob("*"):
        if path.is_file():
            assert marker not in path.read_bytes(), path
    assert not (backup / "config" / "public.json").exists()
    fingerprints = json.loads((backup / "config-fingerprints.json").read_text(encoding="utf-8"))
    assert "data/model.env" not in fingerprints["fingerprints"]


def test_s5_overlay_refuses_reparse_source_and_target(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    tree = tmp_path / "tree"
    (candidate / "app").mkdir(parents=True)
    (tree / "app").mkdir(parents=True)
    (candidate / "app" / "safe.py").write_text("SAFE = 1\n", encoding="utf-8")
    (candidate / "app" / "linked.py").write_text("SECRET = 'never-copy'\n", encoding="utf-8")
    (tree / "app" / "safe.py").write_text("SAFE = 0\n", encoding="utf-8")
    (tree / "app" / "target-link.py").write_text("TARGET = 0\n", encoding="utf-8")
    entries = [
        {"code": "M", "path": "app/safe.py"},
        {"code": "M", "path": "app/linked.py"},
        {"code": "M", "path": "app/target-link.py"},
    ]
    monkeypatch.setattr(mrr, "_status_entries", lambda _root: entries)
    real_policy = mrr._path_has_reparse_component

    def simulated_reparse(root, relative):
        rel = Path(relative).as_posix()
        if (Path(root) == candidate and rel == "app/linked.py") or (
            Path(root) == tree and rel == "app/target-link.py"
        ):
            return True
        return real_policy(root, relative)

    monkeypatch.setattr(mrr, "_path_has_reparse_component", simulated_reparse)
    overlay = mrr._overlay_candidate_dirty(candidate, tree)
    actions = {item["path"]: item["action"] for item in overlay}
    assert actions["app/safe.py"] == "copied"
    assert actions["app/linked.py"] == "excluded_unsafe_link"
    assert actions["app/target-link.py"] == "excluded_unsafe_link"
    assert not (tree / "app" / "linked.py").exists()
    assert (tree / "app" / "target-link.py").read_text(encoding="utf-8") == "TARGET = 0\n"


def test_s5_auth_storage_state_and_plain_rename_never_enter_backup(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    assert mrr._is_secret_path("data/cnnc_auth_storage_state.json")
    assert mrr._is_secret_path("data/Model.Env.BAK")
    assert mrr._is_secret_path("data/storageState.json")
    # Rename an existing tracked credential-bearing file to an innocuous path.
    # It remains sensitive by orig_path and by its blob hash from HEAD.
    plain = repo / "docs" / "renamed_plain.json"
    plain.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", "-f", "data/model.env", "docs/renamed_plain.json")
    backup, _result = _create_backup(tmp_path, repo, base, deployed)
    markers = (b"super-secret-model-key",)
    for path in backup.rglob("*"):
        if path.is_file():
            payload = path.read_bytes()
            for marker in markers:
                assert marker not in payload, path
    assert not (backup / "modified-working-files" / "docs" / "renamed_plain.json").exists()
    assert not (backup / "config" / "docs" / "renamed_plain.json").exists()


def test_s5_staged_new_safe_file_is_backed_up_and_in_diff(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    staged = repo / "app" / "staged_feature.py"
    staged.write_text("STAGED_SAFE_MARKER = 1\n", encoding="utf-8")
    _git(repo, "add", "app/staged_feature.py")
    backup, _result = _create_backup(tmp_path, repo, base, deployed)
    copied = backup / "modified-working-files" / "app" / "staged_feature.py"
    assert copied.is_file()
    assert "STAGED_SAFE_MARKER = 1" in copied.read_text(encoding="utf-8")
    assert b"STAGED_SAFE_MARKER = 1" in (backup / "git-diff.patch").read_bytes()
    manifest = json.loads((backup / "RELEASE_MANIFEST.json").read_text(encoding="utf-8"))
    record = manifest["git"]["modified_tracked"]["app/staged_feature.py"]
    assert record["backed_up"] is True


def test_s5_safe_name_file_copying_sensitive_bytes_is_fingerprint_only_in_backup(tmp_path):
    repo, base, deployed = _seed_repo(tmp_path)
    copied = repo / "app" / "service.py"
    copied.write_bytes((repo / "data" / "model.env").read_bytes())
    assert b"super-secret-model-key" in copied.read_bytes()
    backup, _result = _create_backup(tmp_path, repo, base, deployed)
    for path in backup.rglob("*"):
        if path.is_file():
            assert b"super-secret-model-key" not in path.read_bytes(), path
    assert not (backup / "modified-working-files" / "app" / "service.py").exists()


def test_s5_committed_rename_from_sensitive_name_is_excluded_from_rehearsal_archives(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    marker = "CNNC_TEST_ONLY_COMMITTED_RENAME_SECRET_3"
    _git(repo, "checkout", old)
    (repo / "data").mkdir(exist_ok=True)
    (repo / "data" / "auth_state.json").write_text(f'{{"token":"{marker}"}}\n', encoding="utf-8")
    _git(repo, "add", "-f", "data/auth_state.json")
    _git(repo, "commit", "-m", "old tree with a tracked credential-like file")
    old_with_secret = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "cherry-pick", candidate)
    copied_plain = repo / "app" / "services" / "copied_state.json"
    copied_plain.write_text((repo / "data" / "auth_state.json").read_text(encoding="utf-8"), encoding="utf-8")
    _git(repo, "add", "app/services/copied_state.json")
    _git(repo, "commit", "-m", "copy the credential-like content under a plain name")
    _git(repo, "mv", "data/auth_state.json", "app/services/renamed_state.json")
    _git(repo, "commit", "-m", "hide the credential-like file behind a plain name")
    renamed_candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(
        tmp_path,
        repo,
        old_with_secret,
        renamed_candidate,
        db,
        work_dir=tmp_path / "rehearsal-renamed-secret",
    )
    assert report["ok"] is True, report["failures"]
    assert report["candidate"]["sensitive_rename_exclusions"] == [
        "app/services/copied_state.json", "app/services/renamed_state.json"
    ]
    _assert_no_secret_anywhere(Path(report["work_dir"]), (marker,))
    assert not (Path(report["work_dir"]) / "candidate-tree" / "app" / "services" / "renamed_state.json").exists()
    assert not (Path(report["work_dir"]) / "candidate-tree" / "app" / "services" / "copied_state.json").exists()


def test_s5_gitignored_sensitive_source_cannot_bypass_as_copy_in_rehearsal(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    marker = "CNNC_TEST_ONLY_IGNORED_SOURCE_SECRET_4"
    (repo / ".gitignore").write_text("data/\n", encoding="utf-8")
    (repo / "data").mkdir(exist_ok=True)
    ignored_source = repo / "data" / "model.env"
    ignored_source.write_text(f"API_KEY={marker}\n", encoding="utf-8")
    committed_copy = repo / "app" / "services" / "committed_ignored_copy.txt"
    committed_copy.write_bytes(ignored_source.read_bytes())
    _git(repo, "add", ".gitignore", "app/services/committed_ignored_copy.txt")
    _git(repo, "commit", "-m", "commit a benign-named copy of an ignored credential-like source")
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    # The sensitive source is gitignored and therefore absent from status.
    assert all(entry["path"] != "data/model.env" for entry in mrr._status_entries(repo))
    untracked_copy = repo / "app" / "services" / "untracked_ignored_copy.txt"
    untracked_copy.write_bytes(ignored_source.read_bytes())
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(
        tmp_path,
        repo,
        old,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-ignored-source",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    _assert_no_secret_anywhere(Path(report["work_dir"]), (marker,))
    tree = Path(report["work_dir"]) / "candidate-tree"
    assert not (tree / "app" / "services" / "committed_ignored_copy.txt").exists()
    assert not (tree / "app" / "services" / "untracked_ignored_copy.txt").exists()
    assert "app/services/committed_ignored_copy.txt" in report["candidate"]["archive_excluded_sensitive"]
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay["app/services/untracked_ignored_copy.txt"]["action"] == "excluded_sensitive"
    assert "app/services/untracked_ignored_copy.txt" in report["candidate"]["sensitive_copy_exclusions"]


def test_s1_db_validation_failure_after_reset_skips_task_restart(seeded, monkeypatch):
    repo, backup = seeded["repo"], seeded["backup"]
    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    rows = _dashboard_restart_rows(repo)
    restarted: list[str] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(str(args[0])) or {"restarted": True},
    )
    real_fingerprint = mrr._sqlite_family_snapshot
    reset_done = {"value": False}
    real_git = mrr._git

    def marking_git(repo_path, *args, **kwargs):
        result = real_git(repo_path, *args, **kwargs)
        if args[:1] == ("reset",):
            reset_done["value"] = True
        return result

    def failing_post_fingerprint(path):
        if reset_done["value"]:
            return {"ok": False, "error": "simulated_unreadable_after_reset", "files": {}}
        return real_fingerprint(path)

    monkeypatch.setattr(mrr, "_git", marking_git)
    monkeypatch.setattr(mrr, "_sqlite_family_snapshot", failing_post_fingerprint)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert reset_done["value"] is True
    assert record["database_untouched"] is False
    assert record["ok"] is False and record["verdict"] == "ROLLBACK_INCOMPLETE"
    assert restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert record["dashboard_restart"]["skipped"] is True


def test_s1_local_file_preservation_failure_after_reset_skips_task_restart(tmp_path, monkeypatch):
    repo, base, deployed = _seed_repo(tmp_path)
    local = repo / "tests" / "test_smoke.py"
    local.write_text("def test_smoke():\n    assert True\n\n# local preserved change\n", encoding="utf-8")
    backup, _result = _create_backup(tmp_path, repo, base, deployed)
    guard = repo / "scripts" / "dashboard_service_guard.py"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text("# reviewed test guard; never executed\n", encoding="utf-8")
    rows = _dashboard_restart_rows(repo)
    restarted: list[str] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(str(args[0])) or {"restarted": True},
    )
    real_git = mrr._git

    def corrupt_local_after_reset(repo_path, *args, **kwargs):
        result = real_git(repo_path, *args, **kwargs)
        if args[:1] == ("reset",):
            local.write_text(local.read_text(encoding="utf-8") + "# unexpectedly lost\n", encoding="utf-8")
        return result

    monkeypatch.setattr(mrr, "_git", corrupt_local_after_reset)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert record["head_after"] == base
    assert record["local_modifications_preserved"] is False
    assert record["ok"] is False and record["verdict"] == "ROLLBACK_INCOMPLETE"
    assert restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert record["dashboard_restart"]["skipped"] is True


# ---------------------------------------------------------------------------
# R4 2026-12-22: F2 history-sensitive outputs, F3 logical default binding,
# F4 per-invocation writer ownership
# ---------------------------------------------------------------------------

_R4_F4_A = "python scripts/approve_saas_audit_excel.py --execute --file x.xlsx"
_R4_F4_B = 'python "E:/other/scripts/incremental_price_audit.py" status'


def _r4_writer_rows(command: str, pid: int = 801) -> list[dict]:
    return [{
        "pid": pid,
        "ppid": 1,
        "name": "powershell.exe" if any(sep in command for sep in (";", "&&", "||", "\n")) else "python.exe",
        "command_line": command,
    }]


@pytest.mark.parametrize(
    "command",
    [
        _R4_F4_A,
        f"{_R4_F4_A} ; {_R4_F4_B}",
        f"{_R4_F4_B} ; {_R4_F4_A}",
        f"{_R4_F4_A} && {_R4_F4_B}",
        f"{_R4_F4_B} && {_R4_F4_A}",
        f"{_R4_F4_A} || {_R4_F4_B}",
        f"{_R4_F4_B} || {_R4_F4_A}",
        f"{_R4_F4_A} | {_R4_F4_B}",
        f"{_R4_F4_B} | {_R4_F4_A}",
        f"{_R4_F4_A}\n{_R4_F4_B}",
        f"{_R4_F4_B}\n{_R4_F4_A}",
        f'python "scripts/with space/approve_saas_audit_excel.py" --execute --file "x y.xlsx"; {_R4_F4_B}',
        f"{_R4_F4_A}; python \"E:/other/scripts/approve_saas_audit_excel.py\" --help",
        f"python \"E:/other/scripts/approve_saas_audit_excel.py\" --preview --file p.xlsx; {_R4_F4_A}",
        f"python -m scripts.approve_saas_audit_excel --execute --file x.xlsx; {_R4_F4_B}",
        f"{_R4_F4_B}; python -m scripts.reject_saas_audit_excel --exec --file y.xlsx",
        f"python scripts/reject_saas_audit_excel.py --exe --file x.xlsx; {_R4_F4_B}",
        "python scripts/approve_saas_audit_excel.py --execute --file E:/other/scripts/incremental_price_audit.py",
        'python scripts/approve_saas_audit_excel.py --execute --file "E:/other/scripts/approve_saas_audit_excel.py"',
        f'powershell -NoProfile -Command \'{_R4_F4_A}; {_R4_F4_B}\'',
        f'powershell -NoProfile -Command \'{_R4_F4_B}; {_R4_F4_A}\'',
        'cmd.exe /c "python scripts\\approve_saas_audit_excel.py --execute --file x.xlsx && python E:\\other\\scripts\\incremental_price_audit.py status"',
        'cmd.exe /c "python E:\\other\\scripts\\incremental_price_audit.py status & python scripts\\approve_saas_audit_excel.py --execute --file x.xlsx"',
        'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file x.xlsx; python scripts/approve_saas_audit_excel.py --execute --file y.xlsx',
    ],
)
def test_r4_f4_each_invocation_binds_its_own_entry_and_ownership(command):
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    writers = mrr.writer_process_candidates(
        _r4_writer_rows(command), prod_root=prod, runtime_root=runtime
    )
    assert {item["pid"] for item in writers} == {801}, command


@pytest.mark.parametrize(
    "command",
    [
        _R4_F4_B,
        'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file x.xlsx',
        f'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file x.xlsx; {_R4_F4_B}',
        'python "E:/other/scripts/approve_saas_audit_excel.py" --preview --file p.xlsx; python "E:/other/scripts/incremental_price_audit.py" status',
        f'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file "E:/other/scripts/incremental_price_audit.py"',
        'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file "x; y.xlsx"',
        f'{_R4_F4_B} --note "x; python scripts/approve_saas_audit_excel.py --execute --file y.xlsx"',
        'python "E:/other/scripts/incremental_price_audit.py" status --note "x && python scripts/reject_saas_audit_excel.py --execute --file y.xlsx"',
        f'powershell -NoProfile -Command \'{_R4_F4_B}\'',
        'cmd.exe /c "python E:\\other\\scripts\\incremental_price_audit.py status"',
        'python "E:/other/scripts/approve_saas_audit_excel.py" --help',
        'python "E:/other/scripts/incremental_price_audit.py" lock-status --help',
    ],
)
def test_r4_f4_readonly_and_proven_external_writes_remain_allowed(command):
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    writers = mrr.writer_process_candidates(
        _r4_writer_rows(command), prod_root=prod, runtime_root=runtime
    )
    assert writers == [], command


def test_r4_f4_mixed_wrapper_marks_descendant_after_child_appears():
    prod = Path(r"E:\fixture\cnnc-prod")
    runtime = prod / "runtime" / "incremental_price_audit"
    wrapper = {
        "pid": 811,
        "ppid": 1,
        "name": "powershell.exe",
        "command_line": f"powershell -NoProfile -Command '{_R4_F4_A}; {_R4_F4_B}'",
    }
    child = {"pid": 812, "ppid": 811, "name": "node.exe", "command_line": "node helper.js"}
    before = mrr.writer_process_candidates([wrapper], prod_root=prod, runtime_root=runtime)
    assert [item["pid"] for item in before] == [811]
    after = mrr.writer_process_candidates([wrapper, child], prod_root=prod, runtime_root=runtime)
    assert {item["pid"] for item in after} == {811, 812}
    child_record = next(item for item in after if item["pid"] == 812)
    assert child_record["matched_by"] == "descendant_of:811"


def test_r4_f4_mixed_relative_writer_blocks_precheck_and_execute_without_side_effects(
    seeded, monkeypatch
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    blocked_rows = _r4_writer_rows(f"{_R4_F4_B} ; {_R4_F4_A}", pid=10430)
    report = _precheck(backup, repo, process_collector=lambda: blocked_rows)
    assert report["ok"] is False
    assert "no_writer_process" in _failed_names(report)
    for allowed in (
        _R4_F4_B,
        'python "E:/other/scripts/approve_saas_audit_excel.py" --execute --file x.xlsx',
        'python "E:/other/scripts/approve_saas_audit_excel.py" --help',
    ):
        allowed_report = _precheck(
            backup,
            repo,
            process_collector=lambda allowed=allowed: _r4_writer_rows(allowed, pid=10431),
        )
        assert allowed_report["ok"] is True, (allowed, allowed_report["failures"])
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    live = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    before = _sha(live)
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=lambda: blocked_rows,
    )
    assert record["ok"] is False and record["executed"] is False
    assert resets == [] and restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert _sha(live) == before
    assert not (backup / "ROLLBACK_EXECUTED.json").exists()


def test_r4_f4_mixed_writer_appearing_at_final_recheck_refuses_before_reset(
    seeded, monkeypatch
):
    repo, backup, deployed = seeded["repo"], seeded["backup"], seeded["deployed"]
    blocked_rows = _r4_writer_rows(f"{_R4_F4_A}; {_R4_F4_B}", pid=10432)
    calls = {"n": 0}

    def collector():
        calls["n"] += 1
        return [] if calls["n"] == 1 else blocked_rows

    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        prod_root=repo,
        task_collector=_fake_states,
        process_collector=collector,
    )
    assert calls["n"] >= 2
    assert record["ok"] is False and record["executed"] is False
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert resets == [] and restarted == []
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed


@pytest.mark.parametrize("quotepath", ["true", "false"])
@pytest.mark.parametrize(
    "variant",
    [
        "rename_unstaged_edit",
        "rename_staged_then_edit",
        "multi_rename_then_edit",
        "copy_keep_source_then_edit",
        "copy_delete_source_then_edit",
        "staged_copy_then_edit",
        "case_variant_rename_then_edit",
        "rename_into_config_then_edit",
    ],
)
def test_r4_f2_history_and_copy_lineage_excluded_from_all_backup_artifacts(
    tmp_path, quotepath, variant
):
    holder = tmp_path / "holder"
    holder.mkdir()
    repo, base, _orig = _seed_repo(holder)
    _git(repo, "config", "core.quotepath", quotepath)
    marker = f"HARMLESS_R4_F2_SECRET_{variant.upper()}_91E4"
    comment = f"HARMLESS_R4_F2_COMMENT_{variant.upper()}_72F0"
    source_rel = "data/latest_saas.curl"
    if variant == "case_variant_rename_then_edit":
        source_rel = "SENSITIVE/R4_Case_Credential_TOKEN.JSON"
        (repo / "SENSITIVE").mkdir(exist_ok=True)
    (repo / source_rel).write_text(f"Cookie={marker}\n", encoding="utf-8")
    _git(repo, "add", "-f", source_rel)
    _git(repo, "commit", "-m", "R4 harmless unique marker at sensitive path")
    (repo / "docs").mkdir(exist_ok=True)
    normal_committed_rel = "docs/普通 中文说明.txt"
    (repo / normal_committed_rel).write_text(
        "HARMLESS_R4_ORDINARY_COMMITTED=1\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R4 ordinary chinese file")
    sensitive_dest: str | None = None
    if variant == "rename_unstaged_edit":
        sensitive_dest = "docs/说明 样本.txt"
        _git(repo, "mv", source_rel, sensitive_dest)
        _git(repo, "commit", "-m", "R4 rename to unicode plain")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "\n", encoding="utf-8")
    elif variant == "rename_staged_then_edit":
        sensitive_dest = "docs/说明 样本.txt"
        _git(repo, "mv", source_rel, sensitive_dest)
        _git(repo, "commit", "-m", "R4 rename to unicode plain")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "-staged\n", encoding="utf-8")
        _git(repo, "add", sensitive_dest)
        path.write_text(path.read_text(encoding="utf-8") + comment + "-unstaged\n", encoding="utf-8")
    elif variant == "multi_rename_then_edit":
        mid = "docs/说明 中间.txt"
        _git(repo, "mv", source_rel, mid)
        _git(repo, "commit", "-m", "R4 first unicode rename")
        sensitive_dest = "资料/最终 名称.log"
        (repo / "资料").mkdir(exist_ok=True)
        _git(repo, "mv", mid, sensitive_dest)
        _git(repo, "commit", "-m", "R4 second unicode rename")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "\n", encoding="utf-8")
    elif variant == "copy_keep_source_then_edit":
        sensitive_dest = "docs/复制 保留源.txt"
        shutil.copyfile(repo / source_rel, repo / sensitive_dest)
        _git(repo, "add", sensitive_dest)
        _git(repo, "commit", "-m", "R4 committed copy keeps source")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "\n", encoding="utf-8")
    elif variant == "copy_delete_source_then_edit":
        sensitive_dest = "资料/复制 删除源.log"
        (repo / "资料").mkdir(exist_ok=True)
        shutil.copyfile(repo / source_rel, repo / sensitive_dest)
        _git(repo, "add", sensitive_dest)
        _git(repo, "commit", "-m", "R4 committed copy before deleting source")
        _git(repo, "rm", source_rel)
        _git(repo, "commit", "-m", "R4 delete original sensitive source")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "\n", encoding="utf-8")
    elif variant == "staged_copy_then_edit":
        sensitive_dest = "docs/暂存 复制说明.txt"
        shutil.copyfile(repo / source_rel, repo / sensitive_dest)
        _git(repo, "add", sensitive_dest)
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "-unstaged\n", encoding="utf-8")
    elif variant == "case_variant_rename_then_edit":
        sensitive_dest = "docs/大小写 样本.txt"
        _git(repo, "mv", source_rel, sensitive_dest)
        _git(repo, "commit", "-m", "R4 rename case-variant sensitive path")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "\n", encoding="utf-8")
    elif variant == "rename_into_config_then_edit":
        sensitive_dest = "config/r4-renamed-config.json"
        _git(repo, "mv", source_rel, sensitive_dest)
        _git(repo, "commit", "-m", "R4 rename into config copy policy")
        path = repo / sensitive_dest
        path.write_text(path.read_text(encoding="utf-8") + comment + "\n", encoding="utf-8")
    else:  # pragma: no cover - parameter guard
        raise AssertionError(variant)
    deployed = _git(repo, "rev-parse", "HEAD").stdout.strip()
    ordinary_added_rel = "docs/普通 追加 中文说明.txt"
    (repo / ordinary_added_rel).write_text(
        "HARMLESS_R4_ORDINARY_STAGED=2\n", encoding="utf-8"
    )
    _git(repo, "add", ordinary_added_rel)
    (repo / "app" / "service.py").write_text(
        (repo / "app" / "service.py").read_text(encoding="utf-8") + "# harmless ordinary edit R4\n",
        encoding="utf-8",
    )
    (repo / normal_committed_rel).write_text(
        (repo / normal_committed_rel).read_text(encoding="utf-8")
        + "# harmless ordinary unicode edit R4\n",
        encoding="utf-8",
    )
    backup, result = _create_backup(tmp_path, repo, base, deployed)
    assert result["verification"]["ok"] is True
    _assert_no_secret_anywhere(backup, (marker, comment))
    patch_bytes = (backup / "git-diff.patch").read_bytes()
    assert marker.encode("utf-8") not in patch_bytes
    assert comment.encode("utf-8") not in patch_bytes
    assert not (backup / "modified-working-files" / sensitive_dest).exists()
    assert not (backup / "config" / sensitive_dest).exists()
    manifest = json.loads((backup / mrr.MANIFEST_NAME).read_text(encoding="utf-8"))
    record = manifest["git"]["modified_tracked"].get(sensitive_dest)
    assert record is not None, sensitive_dest
    assert record["backed_up"] is False
    assert record.get("excluded_sensitive") or record.get("excluded_sensitive_copy")
    assert sensitive_dest in manifest["git"]["diff_excluded_sensitive"]
    assert (backup / "modified-working-files" / ordinary_added_rel).read_text(
        encoding="utf-8"
    ) == "HARMLESS_R4_ORDINARY_STAGED=2\n"
    assert "harmless ordinary edit R4" in (
        backup / "modified-working-files" / "app" / "service.py"
    ).read_text(encoding="utf-8")
    assert "harmless ordinary unicode edit R4" in (
        backup / "modified-working-files" / normal_committed_rel
    ).read_text(encoding="utf-8")
    assert b"HARMLESS_R4_ORDINARY_STAGED=2" in patch_bytes
    normal_config_rel = manifest["config"]["fingerprints"]["config/same_product_match.json"]["copy_rel"]
    assert (backup / normal_config_rel).read_text(encoding="utf-8") == json.dumps(
        {"schema_version": 1}
    ) + "\n"
    if variant in {"rename_unstaged_edit", "staged_copy_then_edit"}:
        clone = tmp_path / "patch-checkout"
        cloned = subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(clone)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env(),
        )
        assert cloned.returncode == 0, cloned.stderr
        _git(clone, "apply", "--binary", str(backup / "git-diff.patch"))
        assert (clone / ordinary_added_rel).read_text(
            encoding="utf-8"
        ) == "HARMLESS_R4_ORDINARY_STAGED=2\n"
        assert "harmless ordinary edit R4" in (clone / "app" / "service.py").read_text(
            encoding="utf-8"
        )
        assert "harmless ordinary unicode edit R4" in (
            clone / normal_committed_rel
        ).read_text(encoding="utf-8")
        if variant == "staged_copy_then_edit":
            assert not (clone / sensitive_dest).exists()


@pytest.mark.parametrize("target", ["backup", "rehearsal"])
def test_r4_f2_unparseable_history_refuses_before_creating_affected_output(
    tmp_path, monkeypatch, target
):
    real_git = mrr._git

    def broken_history(repo_arg, *args, **kwargs):
        if args[:1] == ("log",) and "--name-status" in args and "-z" in args:
            return subprocess.CompletedProcess(
                args, 0, b"R100\x00truncated-only-one\x00", b""
            )
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(mrr, "_git", broken_history)
    if target == "backup":
        repo, base, deployed = _seed_repo(tmp_path)
        with pytest.raises(mrr.RollbackError):
            _create_backup(tmp_path, repo, base, deployed)
        assert not (tmp_path / "backup").exists()
    else:
        repo, old, candidate = _seed_rehearsal_repo(tmp_path)
        db = _seed_rehearsal_db(tmp_path)
        work = tmp_path / "rehearsal-bad-history"
        with pytest.raises(mrr.RollbackError):
            _run_rehearsal(tmp_path, repo, old, candidate, db, work_dir=work)
        assert not work.exists()


def test_r4_f2_diff_generation_failure_refuses_before_backup(tmp_path, monkeypatch):
    repo, base, deployed = _seed_repo(tmp_path)
    real_git = mrr._git

    def broken_diff(repo_arg, *args, **kwargs):
        if args[:1] == ("diff",):
            return subprocess.CompletedProcess(args, 128, b"", b"simulated diff failure")
        return real_git(repo_arg, *args, **kwargs)

    monkeypatch.setattr(mrr, "_git", broken_diff)
    (repo / "app" / "service.py").write_text("VALUE = 99\n", encoding="utf-8")
    with pytest.raises(mrr.RollbackError):
        _create_backup(tmp_path, repo, base, deployed)
    assert not (tmp_path / "backup").exists()


def test_r4_f2_history_rename_modified_does_not_reenter_rehearsal_overlay(tmp_path):
    repo, old, original_candidate = _seed_rehearsal_repo(tmp_path)
    _git(repo, "config", "core.quotepath", "true")
    _git(repo, "checkout", old)
    marker = "HARMLESS_R4_F2_HISTORY_EDIT_SECRET_7B2D"
    overlay_marker = "HARMLESS_R4_F2_OVERLAY_SECRET_5E18"
    comment = "HARMLESS_R4_F2_HISTORY_EDIT_COMMENT_3C4A"
    (repo / "data").mkdir(exist_ok=True)
    (repo / "data" / "latest_saas.curl").write_text(f"Cookie={marker}\n", encoding="utf-8")
    (repo / "data" / "second.curl").write_text(
        f"Cookie={overlay_marker}\n", encoding="utf-8"
    )
    _git(repo, "add", "-f", "data/latest_saas.curl", "data/second.curl")
    _git(repo, "commit", "-m", "old fixture with harmless marker files")
    (repo / "docs").mkdir(exist_ok=True)
    _git(repo, "mv", "data/latest_saas.curl", "docs/说明 样本.txt")
    _git(repo, "commit", "-m", "rename to unicode plain intermediary")
    (repo / "资料").mkdir(exist_ok=True)
    final_rel = "资料/最终 名称.log"
    _git(repo, "mv", "docs/说明 样本.txt", final_rel)
    _git(repo, "commit", "-m", "rename to final unicode plain path")
    rollback_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "cherry-pick", original_candidate)
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
    dirty_rel = "未暂存/改名 说明.txt"
    (repo / "未暂存").mkdir(exist_ok=True)
    os.replace(repo / "data" / "second.curl", repo / dirty_rel)
    # The R4 minimal repro: only append a harmless comment after the rename
    # history has been committed; the historical path must stay excluded.
    with (repo / final_rel).open("a", encoding="utf-8") as stream:
        stream.write(comment + "\n")
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(
        tmp_path,
        repo,
        rollback_sha,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-unicode-edit",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    _assert_no_secret_anywhere(
        Path(report["work_dir"]), (marker, overlay_marker, comment)
    )
    assert final_rel in report["candidate"]["sensitive_rename_exclusions"]
    assert final_rel in report["rollback"]["sensitive_rename_exclusions"]
    tree = Path(report["work_dir"])
    for name in ("candidate-tree", "rollback-tree"):
        assert not (tree / name / final_rel).exists()
        assert not (tree / name / dirty_rel).exists()
        assert not (tree / name / "data" / "second.curl").exists()
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay[final_rel]["action"] == "excluded_sensitive"
    assert report["rollback"]["archive_excluded_sensitive"]


def test_r4_f2_staged_copy_then_edited_is_excluded_from_rehearsal_overlay(tmp_path):
    repo, old, candidate = _seed_rehearsal_repo(tmp_path)
    marker = "HARMLESS_R4_F2_STAGED_COPY_SECRET_4D61"
    comment = "HARMLESS_R4_F2_STAGED_COPY_COMMENT_2A75"
    source_rel = "data/latest_saas.curl"
    dest_rel = "docs/暂存 复制 说明.txt"
    (repo / "data").mkdir(exist_ok=True)
    (repo / "docs").mkdir(exist_ok=True)
    source = repo / source_rel
    source.write_text(f"Cookie={marker}\n", encoding="utf-8")
    dest = repo / dest_rel
    shutil.copyfile(source, dest)
    _git(repo, "add", dest_rel)
    with dest.open("a", encoding="utf-8") as stream:
        stream.write(comment + "\n")
    db = _seed_rehearsal_db(tmp_path)
    report = _run_rehearsal(
        tmp_path,
        repo,
        old,
        candidate,
        db,
        work_dir=tmp_path / "rehearsal-staged-copy-edit",
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report["failures"]
    _assert_no_secret_anywhere(Path(report["work_dir"]), (marker, comment))
    tree = Path(report["work_dir"]) / "candidate-tree"
    assert not (tree / dest_rel).exists()
    assert not (tree / source_rel).exists()
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay[dest_rel]["action"] == "excluded_sensitive"
    assert dest_rel in report["candidate"]["sensitive_copy_exclusions"]


def _r4_make_alias_backup(
    tmp_path: Path,
    links: list[Path],
    *,
    ancestor: bool = False,
    alias_name: str = "prod-alias",
):
    holder = tmp_path / "container-a"
    holder.mkdir()
    repo_a, base, deployed = _seed_repo(holder)
    alias = tmp_path / alias_name
    _r3_make_junction(alias, holder if ancestor else repo_a, links)
    logical_prod = alias / "prod" if ancestor else alias
    backup, result = _create_backup(tmp_path, logical_prod, base, deployed)
    return {
        "repo_a": repo_a,
        "holder": holder,
        "alias": alias,
        "ancestor": ancestor,
        "logical_prod": logical_prod,
        "backup": backup,
        "result": result,
        "base": base,
        "deployed": deployed,
    }


def _r4_copy_alias_target_and_retarget(info: dict, tmp_path: Path, links: list[Path]) -> None:
    alias = info["alias"]
    if info["ancestor"]:
        holder_b = tmp_path / "container-b"
        shutil.copytree(info["holder"], holder_b)
        os.rmdir(alias)
        _r3_make_junction(alias, holder_b, links)
        info["target_b"] = holder_b / "prod"
        info["live_b"] = holder_b / "prod" / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    else:
        repo_b = tmp_path / "repo-b"
        shutil.copytree(info["repo_a"], repo_b)
        os.rmdir(alias)
        _r3_make_junction(alias, repo_b, links)
        info["target_b"] = repo_b
        info["live_b"] = repo_b / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    info["retargeted"] = True


def _r4_live_a(info: dict) -> Path:
    return info["repo_a"] / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"


def test_r4_f3_stable_prod_alias_default_precheck_and_execute_survive_growth(
    tmp_path, junction_links, monkeypatch
):
    info = _r4_make_alias_backup(tmp_path, junction_links)
    binding = info["result"]["manifest"]["runtime_binding"]
    assert os.path.normcase(binding["logical_prod_root"]) == os.path.normcase(
        str(info["logical_prod"])
    )
    assert os.path.normcase(binding["logical_runtime_root"]) == os.path.normcase(
        str(info["logical_prod"] / "runtime" / "incremental_price_audit")
    )
    baseline = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert baseline["ok"] is True, baseline["failures"]
    explicit = mrr.run_precheck(
        backup_dir=info["backup"],
        prod_root=info["logical_prod"],
        runtime_root=binding["logical_runtime_root"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert explicit["ok"] is True, explicit["failures"]
    live = _r4_live_a(info)
    before_growth = _sha(live)
    connection = sqlite3.connect(str(live))
    try:
        connection.execute(
            "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
            (BUSINESS_DATE, "R4_NORMAL_GROWTH", 91),
        )
        connection.commit()
    finally:
        connection.close()
    assert _sha(live) != before_growth
    grown = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert grown["ok"] is True, grown["failures"]
    grown_sha = _sha(live)
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is True and record["verdict"] == "ROLLED_BACK", record.get("error_code")
    assert record["head_after"] == info["base"] and len(resets) == 1
    assert record["database_untouched"] is True and _sha(live) == grown_sha
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert restarted == []


@pytest.mark.parametrize("ancestor", [False, True])
def test_r4_f3_alias_retarget_refused_from_default_and_explicit_old_physical_entry(
    tmp_path, junction_links, monkeypatch, ancestor
):
    info = _r4_make_alias_backup(tmp_path, junction_links, ancestor=ancestor)
    binding = info["result"]["manifest"]["runtime_binding"]
    baseline = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert baseline["ok"] is True, baseline["failures"]
    _r4_copy_alias_target_and_retarget(info, tmp_path, junction_links)
    live_a, live_b = _r4_live_a(info), info["live_b"]
    before_a, before_b = _sha(live_a), _sha(live_b)
    default_report = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert default_report["ok"] is False
    assert _failed_names(default_report) & {
        "prod_root_matches_manifest", "runtime_root_matches_manifest",
        "state_db_path_matches_manifest_source", "state_db_identity_matches_backup",
        "date_dir_identity_matches_backup",
    }
    for kwargs in (
        {"prod_root": info["logical_prod"]},
        {"prod_root": info["repo_a"]},
        {
            "prod_root": info["logical_prod"],
            "runtime_root": binding["logical_runtime_root"],
        },
        {
            "prod_root": info["repo_a"],
            "runtime_root": binding["resolved_runtime_root"],
        },
    ):
        report = mrr.run_precheck(
            backup_dir=info["backup"],
            task_collector=_fake_states,
            process_collector=lambda: [],
            **kwargs,
        )
        assert report["ok"] is False, kwargs
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    for kwargs in ({}, {"prod_root": info["repo_a"]}, {"prod_root": info["logical_prod"]}):
        record = mrr.execute_rollback(
            backup_dir=info["backup"],
            task_collector=_fake_states,
            process_collector=lambda: [],
            **kwargs,
        )
        assert record["ok"] is False and record["executed"] is False, kwargs
        assert record["task_stop_count"] == record["task_start_count"] == 0
        assert resets == [] and restarted == []
        assert _git(info["repo_a"], "rev-parse", "HEAD").stdout.strip() == info["deployed"]
        assert _git(info["target_b"], "rev-parse", "HEAD").stdout.strip() == info["deployed"]
        assert _sha(live_a) == before_a and _sha(live_b) == before_b
        assert not (info["backup"] / "ROLLBACK_EXECUTED.json").exists()


def test_r4_f3_runtime_junction_retarget_refused_with_default_paths(
    tmp_path, junction_links, monkeypatch
):
    repo, base, deployed, target_a, backup, result = _r3_seed_junction_backup(
        tmp_path, junction_links
    )
    baseline = mrr.run_precheck(
        backup_dir=backup, task_collector=_fake_states, process_collector=lambda: []
    )
    assert baseline["ok"] is True, baseline["failures"]
    live_a = target_a / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    target_b = _r3_repoint_runtime_copy(repo, target_a, tmp_path, junction_links)
    live_b = target_b / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    before_a, before_b = _sha(live_a), _sha(live_b)
    default_report = mrr.run_precheck(
        backup_dir=backup, task_collector=_fake_states, process_collector=lambda: []
    )
    assert default_report["ok"] is False
    assert "runtime_root_matches_manifest" in _failed_names(default_report)
    record = _r3_assert_refused_execute(
        monkeypatch, repo, deployed, backup, [live_a, live_b]
    )
    assert record["executed"] is False
    assert _sha(live_a) == before_a and _sha(live_b) == before_b


def test_r4_f3_same_path_replaced_prod_object_refused_without_default_args(
    tmp_path, monkeypatch
):
    holder = tmp_path / "holder"
    holder.mkdir()
    repo, base, deployed = _seed_repo(holder)
    backup, result = _create_backup(tmp_path, repo, base, deployed)
    assert mrr.run_precheck(
        backup_dir=backup, task_collector=_fake_states, process_collector=lambda: []
    )["ok"] is True
    moved = tmp_path / "prod-original-moved"
    repo.rename(moved)
    shutil.copytree(moved, repo)
    live = repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    before = _sha(live)
    report = mrr.run_precheck(
        backup_dir=backup, task_collector=_fake_states, process_collector=lambda: []
    )
    assert report["ok"] is False
    assert _failed_names(report) & {
        "prod_root_matches_manifest", "runtime_root_matches_manifest"
    }
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    record = mrr.execute_rollback(
        backup_dir=backup,
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert record["ok"] is False and record["executed"] is False
    assert resets == [] and restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed
    assert _sha(live) == before


def test_r4_f3_dangling_alias_and_missing_logical_field_refused_safely(
    tmp_path, junction_links, monkeypatch
):
    info = _r4_make_alias_backup(tmp_path, junction_links)
    moved = tmp_path / "target-a-moved"
    info["repo_a"].rename(moved)
    report = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert report["ok"] is False
    assert report["verdict"] == "REFUSED"
    # Missing logical provenance is refused even if the remaining fields parse.
    seeded_repo, base, deployed = _seed_repo(tmp_path / "second")
    backup, _result = _create_backup(tmp_path / "second", seeded_repo, base, deployed)
    _tamper_manifest(
        backup, lambda document: document["runtime_binding"].pop("logical_prod_root", None)
    )
    report2 = _precheck(backup, seeded_repo)
    assert report2["ok"] is False
    assert "runtime_identity_recorded" in _failed_names(report2)


def test_r4_f3_alias_retarget_after_first_precheck_refused_before_reset(
    tmp_path, junction_links, monkeypatch
):
    info = _r4_make_alias_backup(tmp_path, junction_links)
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def retarget_after_first(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            assert result["ok"] is True, result["failures"]
            _r4_copy_alias_target_and_retarget(info, tmp_path, junction_links)
        return result

    monkeypatch.setattr(mrr, "run_precheck", retarget_after_first)
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    live_a = _r4_live_a(info)
    before = _sha(live_a)
    record = mrr.execute_rollback(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert calls["n"] >= 1
    assert record["ok"] is False and record["executed"] is False
    assert resets == [] and restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(info["repo_a"], "rev-parse", "HEAD").stdout.strip() == info["deployed"]
    assert _sha(live_a) == before
    assert not (info["backup"] / "ROLLBACK_EXECUTED.json").exists()


def test_r4_f3_alias_retarget_after_final_precheck_refused_before_reset(
    tmp_path, junction_links, monkeypatch
):
    info = _r4_make_alias_backup(tmp_path, junction_links)
    real_precheck = mrr.run_precheck
    calls = {"n": 0}

    def retarget_after_final(**kwargs):
        result = real_precheck(**kwargs)
        calls["n"] += 1
        if calls["n"] == 2:
            assert result["ok"] is True, result["failures"]
            _r4_copy_alias_target_and_retarget(info, tmp_path, junction_links)
        return result

    monkeypatch.setattr(mrr, "run_precheck", retarget_after_final)
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    live_a = _r4_live_a(info)
    before = _sha(live_a)
    record = mrr.execute_rollback(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: [],
    )
    assert calls["n"] == 2
    assert record["ok"] is False and record["executed"] is False
    assert resets == [] and restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(info["repo_a"], "rev-parse", "HEAD").stdout.strip() == info["deployed"]
    assert _sha(live_a) == before
    assert not (info["backup"] / "ROLLBACK_EXECUTED.json").exists()


def test_r4_f3_alias_retarget_after_reset_blocks_task_restart_and_reports_incomplete(
    tmp_path, junction_links, monkeypatch
):
    info = _r4_make_alias_backup(tmp_path, junction_links)
    rows = _dashboard_restart_rows(info["repo_a"])
    real_git = mrr._git
    state = {"resets": 0, "retargeted": False}

    def retarget_after_reset(repo_arg, *args, **kwargs):
        proc = real_git(repo_arg, *args, **kwargs)
        if args[:1] == ("reset",):
            state["resets"] += 1
            if proc.returncode == 0 and not state["retargeted"]:
                state["retargeted"] = True
                _r4_copy_alias_target_and_retarget(info, tmp_path, junction_links)
        return proc

    monkeypatch.setattr(mrr, "_git", retarget_after_reset)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    live_a = _r4_live_a(info)
    before = _sha(live_a)
    record = mrr.execute_rollback(
        backup_dir=info["backup"],
        task_collector=lambda: rows,
        process_collector=lambda: [],
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    assert state["resets"] == 1 and state["retargeted"] is True
    assert record["executed"] is True
    assert record["head_after"] == info["base"]
    assert record["ok"] is False and record["verdict"] == "ROLLBACK_INCOMPLETE"
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert restarted == []
    assert record["dashboard_restart"]["skipped"] is True
    assert _sha(live_a) == before


# ---------------------------------------------------------------------------
# R4 follow-up audit finding (F4 x F3): an absolute writer entry spelled
# through the logical production alias is still a production writer, even
# though precheck passes the resolved physical root as its ownership root.
# These are synthetic process strings only; nothing is executed by a shell.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "alias_name,spelling",
    [
        ("deployment-alias", "exact"),
        ("deployment-alias", "upper"),
        ("Deployment Alias 空格", "exact"),
        ("Deployment Alias 空格", "forward_case_slashes"),
    ],
)
def test_r4_f4_alias_absolute_writer_entry_bound_from_physical_and_logical_roots(
    tmp_path, junction_links, monkeypatch, alias_name, spelling
):
    info = _r4_make_alias_backup(tmp_path, junction_links, alias_name=alias_name)
    alias = info["logical_prod"]
    base = str(alias)
    if spelling == "upper":
        base = base.upper()
    elif spelling == "forward_case_slashes":
        base = base.replace("\\", "/").upper()
    command = (
        f'python "{base}/scripts/approve_saas_audit_excel.py" '
        "--execute --input-xlsx x.xlsx"
    )
    rows = _r4_writer_rows(command, pid=6410)
    runtime_root = info["repo_a"] / "runtime" / "incremental_price_audit"
    writers = mrr.writer_process_candidates(
        rows, prod_root=info["repo_a"], runtime_root=runtime_root
    )
    assert {item["pid"] for item in writers} == {6410}, command
    default_report = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: rows,
    )
    assert default_report["ok"] is False, command
    assert "no_writer_process" in _failed_names(default_report)
    assert {
        item["pid"]
        for item in default_report["observations"]["processes"]["writer_candidates"]
    } == {6410}
    for prod_arg in (alias, info["repo_a"]):
        explicit_report = mrr.run_precheck(
            backup_dir=info["backup"],
            prod_root=prod_arg,
            task_collector=_fake_states,
            process_collector=lambda: rows,
        )
        assert explicit_report["ok"] is False, (command, prod_arg)
        assert "no_writer_process" in _failed_names(explicit_report)
        assert {
            item["pid"]
            for item in explicit_report["observations"]["processes"]["writer_candidates"]
        } == {6410}
    # A different alias/junction to the same physical production objects is
    # still production; an unrelated absolute repository and pure read-only
    # invocations are not misclassified.
    same_target_alias = tmp_path / "another-alias-to-same-prod"
    _r3_make_junction(same_target_alias, info["repo_a"], junction_links)
    same_target_rows = _r4_writer_rows(
        f'python "{same_target_alias}/scripts/approve_saas_audit_excel.py" '
        "--execute --input-xlsx x.xlsx",
        pid=6413,
    )
    same_target_report = mrr.run_precheck(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=lambda: same_target_rows,
    )
    assert same_target_report["ok"] is False
    assert "no_writer_process" in _failed_names(same_target_report)
    other_repo = tmp_path / "other repo"
    other_script = other_repo / "scripts" / "approve_saas_audit_excel.py"
    other_script.parent.mkdir(parents=True)
    other_script.write_text("# harmless external-repo fixture\n", encoding="utf-8")
    sibling_script = (
        info["repo_a"].with_name("prod-other")
        / "scripts"
        / "approve_saas_audit_excel.py"
    )
    sibling_script.parent.mkdir(parents=True)
    sibling_script.write_text("# harmless sibling-repo fixture\n", encoding="utf-8")
    for allowed in (
        f'python "{other_script}" --execute --input-xlsx x.xlsx',
        f'python "{sibling_script}" --execute --input-xlsx x.xlsx',
        f'python "{base}/scripts/incremental_price_audit.py" status',
        f'python "{base}/scripts/incremental_price_audit.py" lock-status',
    ):
        allowed_report = mrr.run_precheck(
            backup_dir=info["backup"],
            task_collector=_fake_states,
            process_collector=lambda allowed=allowed: _r4_writer_rows(allowed, pid=6411),
        )
        assert allowed_report["ok"] is True, (allowed, allowed_report["failures"])
    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    live_a = _r4_live_a(info)
    before = _sha(live_a)
    for kwargs in ({}, {"prod_root": alias}, {"prod_root": info["repo_a"]}):
        record = mrr.execute_rollback(
            backup_dir=info["backup"],
            task_collector=_fake_states,
            process_collector=lambda: rows,
            **kwargs,
        )
        assert record["ok"] is False and record["executed"] is False, kwargs
        assert "no_writer_process" in {
            item["name"] for item in record["precheck"]["failures"]
        }
        assert record["task_stop_count"] == record["task_start_count"] == 0
        assert resets == [] and restarted == []
        assert _git(info["repo_a"], "rev-parse", "HEAD").stdout.strip() == info["deployed"]
        assert _sha(live_a) == before
        assert not (info["backup"] / "ROLLBACK_EXECUTED.json").exists()


def test_r4_f4_alias_absolute_writer_on_final_recheck_refuses_before_reset(
    tmp_path, junction_links, monkeypatch
):
    info = _r4_make_alias_backup(tmp_path, junction_links, alias_name="deployment-alias")
    command = (
        f'python "{info["logical_prod"]}/scripts/approve_saas_audit_excel.py" '
        "--execute --input-xlsx x.xlsx"
    )
    blocked_rows = _r4_writer_rows(command, pid=6412)
    calls = {"n": 0}

    def collector():
        calls["n"] += 1
        return [] if calls["n"] == 1 else blocked_rows

    resets = _count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args) or {"restarted": True},
    )
    live_a = _r4_live_a(info)
    before = _sha(live_a)
    record = mrr.execute_rollback(
        backup_dir=info["backup"],
        task_collector=_fake_states,
        process_collector=collector,
    )
    assert calls["n"] >= 2
    assert record["ok"] is False and record["executed"] is False
    assert resets == [] and restarted == []
    assert record["task_stop_count"] == record["task_start_count"] == 0
    assert _git(info["repo_a"], "rev-parse", "HEAD").stdout.strip() == info["deployed"]
    assert _sha(live_a) == before
    assert not (info["backup"] / "ROLLBACK_EXECUTED.json").exists()
