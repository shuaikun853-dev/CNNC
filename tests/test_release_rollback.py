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
