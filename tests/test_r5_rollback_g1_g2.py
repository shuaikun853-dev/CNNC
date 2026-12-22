# -*- coding: utf-8 -*-
"""R5 independent failure-regression tests for rollback G1 and G2 only.

Only disposable Git repositories, Windows directory junctions and fake SQLite
state databases below pytest's E-drive basetemp are used.  The real
identification/lineage, archive/backup, binding and final-verdict paths in
``scripts/manage_release_rollback.py`` are executed; only external collectors,
task restart/health effects and a simulated I/O failure are injected.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from scripts import manage_release_rollback as mrr
from tests import test_release_rollback as r4


BUSINESS_DATE = r4.BUSINESS_DATE


# ---------------------------------------------------------------------------
# Independent observation helpers (never substitute for production calls)
# ---------------------------------------------------------------------------
def _sha(path: Path) -> str:
    return r4._sha(path)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return r4._git(repo, *args, check=check)


def _raw_status_entries(repo: Path) -> dict[str, dict[str, str | None]]:
    """Read porcelain-v1 NUL status directly, independent of mrr's parser."""
    proc = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo),
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ],
        capture_output=True,
        env=r4._git_env(),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    tokens = proc.stdout.split(b"\0")
    entries: dict[str, dict[str, str | None]] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        assert len(token) >= 4 and token[2:3] == b" ", token
        code = token[:2].decode("ascii")
        path = token[3:].decode("utf-8")
        orig_path = None
        if code[0] in "RC" or code[1] in "RC":
            orig_path = tokens[index].decode("utf-8")
            index += 1
        entries[path] = {"code": code, "orig_path": orig_path}
    return entries


def _marker_hits(root: Path, markers: tuple[str, ...]) -> list[dict[str, object]]:
    encoded = tuple((marker, marker.encode("utf-8")) for marker in markers)
    hits: list[dict[str, object]] = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        for marker, needle in encoded:
            count = payload.count(needle)
            if count:
                hits.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "marker": marker,
                        "count": count,
                    }
                )
    return hits


def _large_simulated_secret(marker: str, *, binary: bool = False) -> bytes:
    """Enough shared ordinary content for Git rename/copy similarity to hold."""
    first = f"SIMULATED_COOKIE={marker}"
    filler = [
        f"ordinary harmless fixture line {index:02d} shared for similarity" for index in range(28)
    ]
    if binary:
        return b"\x00\x01R5SIM\x00" + first.encode() + b"\n" + "\n".join(filler).encode() + b"\n\x00"
    return (first + "\n" + "\n".join(filler) + "\n").encode("utf-8")


def _append_bytes(path: Path, payload: bytes) -> None:
    with path.open("ab") as stream:
        stream.write(payload)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def junction_links():
    """Track temporary junctions and remove only the links (never targets)."""
    links: list[Path] = []
    yield links
    for link in reversed(links):
        try:
            if os.path.isjunction(link):
                os.rmdir(link)
        except OSError:
            pass


def _make_junction(link: Path, target: Path, links: list[Path]) -> None:
    r4._r3_make_junction(link, target, links)


def _repoint_junction(link: Path, target: Path, links: list[Path]) -> None:
    assert os.path.isjunction(link), f"expected a junction before repointing: {link}"
    os.rmdir(link)
    _make_junction(link, target, links)


# ---------------------------------------------------------------------------
# G1 original A: staged second rename after a harmless edit + unstaged edit
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("quotepath", ["true", "false"])
def test_r5_g1_original_a_staged_edit_rename_leaks_rehearsal(
    tmp_path, quotepath
):
    tag = quotepath.upper()
    repo, old, original_candidate = r4._seed_rehearsal_repo(tmp_path)
    _git(repo, "config", "core.quotepath", quotepath)
    _git(repo, "checkout", old)

    marker = f"HARMLESS_R5_G1A_SECRET_{tag}_91C2"
    comment = f"HARMLESS_R5_G1A_COMMENT_{tag}_B37E"
    source_rel = "data/latest_saas.curl"
    mid_rel = "docs/说明 过渡.txt"
    final_rel = "资料/最终 名称.log"
    work_rel = "资料/工作副本.txt"

    normal_rel = "docs/普通 中文说明.txt"
    normal_base = f"HARMLESS_R5_G1A_NORMAL_{tag}_BASE=1\n"
    normal_edit = f"HARMLESS_R5_G1A_NORMAL_{tag}_EDIT=2\n"
    rename_src = "docs/普通 改名源.txt"
    rename_dst = "docs/普通 改名目标.txt"
    rename_text = f"HARMLESS_R5_G1A_NORMAL_RENAME_{tag}=same-content\n"
    staged_rel = "docs/普通 暂存新增.txt"
    staged_text = f"HARMLESS_R5_G1A_NORMAL_STAGED_{tag}=2\n"

    (repo / "data").mkdir(exist_ok=True)
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "资料").mkdir(exist_ok=True)
    (repo / source_rel).write_bytes(_large_simulated_secret(marker))
    (repo / normal_rel).write_text(normal_base, encoding="utf-8")
    (repo / rename_src).write_text(rename_text, encoding="utf-8")
    _git(
        repo,
        "add",
        "-f",
        "--",
        source_rel,
        normal_rel,
        rename_src,
    )
    _git(repo, "commit", "-m", "R5 G1A old fixture with harmless marker")

    _git(repo, "mv", source_rel, mid_rel)
    _git(repo, "commit", "-m", "R5 G1A rename to unicode plain intermediary")
    _git(repo, "mv", mid_rel, final_rel)
    _git(repo, "commit", "-m", "R5 G1A rename to unicode plain final")
    rollback_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "cherry-pick", original_candidate)
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Preserve the R4 "append a harmless comment after rename" step, then
    # rename the edited plain file again and stage that directory change.
    with (repo / final_rel).open("a", encoding="utf-8") as stream:
        stream.write(comment + "\n")
    os.replace(repo / final_rel, repo / work_rel)
    _git(repo, "add", "-A", "--", "资料")

    raw = _raw_status_entries(repo)
    assert work_rel in raw, raw
    assert raw[work_rel]["code"][0] == "R", raw[work_rel]
    assert raw[work_rel]["orig_path"] == final_rel, raw[work_rel]
    parsed = {entry["path"]: entry for entry in mrr._status_entries(repo)}
    assert parsed[work_rel]["code"][0] == "R"
    assert parsed[work_rel]["orig_path"] == final_rel

    # Ordinary dirty controls: modified unicode file, staged addition and an
    # ordinary filesystem rename (tracked deletion + untracked destination).
    (repo / normal_rel).write_text(normal_base + normal_edit, encoding="utf-8")
    (repo / staged_rel).write_text(staged_text, encoding="utf-8")
    _git(repo, "add", "--", staged_rel)
    os.replace(repo / rename_src, repo / rename_dst)

    db = r4._seed_rehearsal_db(tmp_path)
    work = tmp_path / f"rehearsal-r5-g1a-{quotepath}"
    report = r4._run_rehearsal(
        tmp_path,
        repo,
        rollback_sha,
        candidate,
        db,
        work_dir=work,
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report.get("failures")

    hits = _marker_hits(work, (marker, comment))
    assert not hits, (
        "R5-G1A staged edit+rename after a sensitive lineage leaked harmless "
        f"marker into real rehearsal work_dir: {hits}"
    )
    assert report["ok"] is True

    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert work_rel in overlay, report["candidate"]["overlay"]
    assert overlay[work_rel]["action"] == "excluded_sensitive", overlay[work_rel]
    assert not (work / "candidate-tree" / work_rel).exists()
    assert not (work / "candidate-tree" / final_rel).exists()
    assert not (work / "rollback-tree" / final_rel).exists()

    # Ordinary controls must be present in the actual exported trees/overlay.
    candidate_tree = work / "candidate-tree"
    rollback_tree = work / "rollback-tree"
    assert (candidate_tree / normal_rel).read_text(encoding="utf-8") == normal_base + normal_edit
    assert (rollback_tree / normal_rel).read_text(encoding="utf-8") == normal_base
    assert (candidate_tree / staged_rel).read_text(encoding="utf-8") == staged_text
    assert not (rollback_tree / staged_rel).exists()
    assert (candidate_tree / rename_dst).read_text(encoding="utf-8") == rename_text
    assert not (candidate_tree / rename_src).exists()
    assert (rollback_tree / rename_src).read_text(encoding="utf-8") == rename_text
    assert not (rollback_tree / rename_dst).exists()
    assert overlay[normal_rel]["action"] == "copied"
    assert overlay[staged_rel]["action"] == "copied"
    assert overlay[rename_dst]["action"] == "copied"
    assert overlay[rename_src]["action"] == "removed"


# ---------------------------------------------------------------------------
# G1 original B: staged second rename + edit leaks into backup outputs
# ---------------------------------------------------------------------------
def _build_g1_backup_repo(tmp_path: Path, *, quotepath: str, with_risk: bool) -> dict:
    tag = quotepath.upper()
    holder = tmp_path / "holder"
    holder.mkdir()
    repo, base, _original_candidate = r4._seed_repo(holder)
    _git(repo, "config", "core.quotepath", quotepath)

    source_rel = "data/latest_saas.curl"
    first_rel = "docs/first.txt"
    second_rel = "docs/second.txt"
    marker = f"HARMLESS_R5_G1B_SECRET_{tag}_6D8A"
    comment1 = f"HARMLESS_R5_G1B_COMMENT_{tag}_1F47"
    normal_rel = "docs/普通 中文说明.txt"
    normal_base = f"HARMLESS_R5_G1B_NORMAL_CN_{tag}_BASE=1\n"
    normal_edit = f"HARMLESS_R5_G1B_NORMAL_CN_{tag}_EDIT=2\n"
    rename_src = "docs/普通 改名源.txt"
    rename_dst = "docs/普通 改名目标.txt"
    rename_text = f"HARMLESS_R5_G1B_ORDINARY_RENAME_{tag}=same-content\n"
    staged_rel = "docs/普通 暂存新增.txt"
    staged_text = f"HARMLESS_R5_G1B_NORMAL_STAGED_{tag}=3\n"
    service_rel = "app/service.py"
    service_edit = f"# HARMLESS_R5_G1B_NORMAL_PATCH_{tag}\n"
    binary_rel = "assets/普通 二进制.bin"
    binary_base = b"\x00\x01PNG-R5-G1B-BASE\x00" + bytes(range(32)) + b"\n"
    binary_edit = b"\x00R5-BINARY-PATCH\x00\xff\xfe\n"

    (repo / "docs").mkdir(exist_ok=True)
    (repo / "assets").mkdir(exist_ok=True)
    (repo / source_rel).write_bytes(_large_simulated_secret(marker))
    (repo / normal_rel).write_text(normal_base, encoding="utf-8")
    (repo / rename_src).write_text(rename_text, encoding="utf-8")
    (repo / binary_rel).write_bytes(binary_base)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "R5 G1B harmless normal controls and marker")

    if with_risk:
        _git(repo, "mv", source_rel, first_rel)
        _git(repo, "commit", "-m", "R5 G1B rename marker to ordinary first")
    deployed = _git(repo, "rev-parse", "HEAD").stdout.strip()

    if with_risk:
        _git(repo, "mv", first_rel, second_rel)
        with (repo / second_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment1 + "\n")
        _git(repo, "add", "--", second_rel)

    # Ordinary dirty changes that must survive backup and patch restoration.
    (repo / normal_rel).write_text(normal_base + normal_edit, encoding="utf-8")
    with (repo / service_rel).open("a", encoding="utf-8") as stream:
        stream.write(service_edit)
    (repo / binary_rel).write_bytes(binary_base + binary_edit)
    (repo / staged_rel).write_text(staged_text, encoding="utf-8")
    _git(repo, "add", "--", staged_rel)
    _git(repo, "mv", rename_src, rename_dst)

    return {
        "repo": repo,
        "base": base,
        "deployed": deployed,
        "markers": (marker, comment1),
        "source_rel": source_rel,
        "first_rel": first_rel,
        "second_rel": second_rel,
        "normal_rel": normal_rel,
        "normal_expected": normal_base + normal_edit,
        "rename_src": rename_src,
        "rename_dst": rename_dst,
        "rename_text": rename_text,
        "staged_rel": staged_rel,
        "staged_text": staged_text,
        "service_rel": service_rel,
        "service_edit": service_edit,
        "binary_rel": binary_rel,
        "binary_expected": binary_base + binary_edit,
        "with_risk": with_risk,
    }


def _assert_backup_normal_controls_restore(fx: dict, tmp_path: Path) -> None:
    """Check real backup copies and a real clone+git-apply restore."""
    backup = fx["backup"]
    work = backup / "modified-working-files"
    manifest = _read_json(backup / mrr.MANIFEST_NAME)

    assert (work / fx["normal_rel"]).read_text(encoding="utf-8") == fx["normal_expected"]
    assert fx["service_edit"] in (work / fx["service_rel"]).read_text(encoding="utf-8")
    assert (work / fx["binary_rel"]).read_bytes() == fx["binary_expected"]
    assert (work / fx["staged_rel"]).read_text(encoding="utf-8") == fx["staged_text"]
    assert (work / fx["rename_dst"]).read_text(encoding="utf-8") == fx["rename_text"]
    assert not (work / fx["rename_src"]).exists()
    rename_record = manifest["git"]["modified_tracked"][fx["rename_dst"]]
    assert rename_record["backed_up"] is True
    assert rename_record.get("orig_path") == fx["rename_src"]

    clone = tmp_path / "patch-checkout"
    cloned = subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(fx["repo"]), str(clone)],
        capture_output=True,
        env=r4._git_env(),
        timeout=120,
    )
    assert cloned.returncode == 0, cloned.stderr.decode("utf-8", "replace")
    apply = _git(clone, "apply", "--binary", str(backup / "git-diff.patch"))
    assert apply.returncode == 0

    assert (clone / fx["normal_rel"]).read_text(encoding="utf-8") == fx["normal_expected"]
    assert fx["service_edit"] in (clone / fx["service_rel"]).read_text(encoding="utf-8")
    assert (clone / fx["binary_rel"]).read_bytes() == fx["binary_expected"]
    assert (clone / fx["staged_rel"]).read_text(encoding="utf-8") == fx["staged_text"]
    assert (clone / fx["rename_dst"]).read_text(encoding="utf-8") == fx["rename_text"]
    assert not (clone / fx["rename_src"]).exists()
    if fx["with_risk"]:
        assert not (clone / fx["second_rel"]).exists()
        assert (clone / fx["first_rel"]).is_file()


@pytest.mark.parametrize("quotepath", ["true", "false"])
def test_r5_g1_original_b_staged_edit_rename_leaks_backup(tmp_path, quotepath):
    fx = _build_g1_backup_repo(tmp_path, quotepath=quotepath, with_risk=True)
    backup, result = r4._create_backup(
        tmp_path, fx["repo"], fx["base"], fx["deployed"]
    )
    fx["backup"] = backup
    assert result["verification"]["ok"] is True, result["verification"].get("failures")

    raw = _raw_status_entries(fx["repo"])
    entry = raw[fx["second_rel"]]
    assert entry["code"][0] == "R", entry
    assert entry["orig_path"] == fx["first_rel"], entry

    hits = _marker_hits(backup, fx["markers"])
    assert not hits, (
        "R5-G1B staged edit+rename after an ordinary committed rename leaked "
        f"harmless marker into real backup outputs: {hits}"
    )

    manifest = _read_json(backup / mrr.MANIFEST_NAME)
    record = manifest["git"]["modified_tracked"].get(fx["second_rel"])
    assert record is not None
    assert record["backed_up"] is False
    assert record.get("excluded_sensitive") is True
    assert fx["second_rel"] in manifest["git"]["diff_excluded_sensitive"]
    assert not (backup / "modified-working-files" / fx["second_rel"]).exists()

    _assert_backup_normal_controls_restore(fx, tmp_path)


def test_r5_g1_backup_normal_controls_restore_without_leak(tmp_path):
    """Green control: ordinary unicode/rename/staged/binary patch restore."""
    fx = _build_g1_backup_repo(tmp_path, quotepath="true", with_risk=False)
    backup, result = r4._create_backup(
        tmp_path, fx["repo"], fx["base"], fx["deployed"]
    )
    fx["backup"] = backup
    assert result["verification"]["ok"] is True, result["verification"].get("failures")
    assert _marker_hits(backup, fx["markers"]) == []
    _assert_backup_normal_controls_restore(fx, tmp_path)


# ---------------------------------------------------------------------------
# G2: reset completed, then the original logical production entry drifts
# ---------------------------------------------------------------------------
def _run_rollback_via_cli(
    monkeypatch,
    *,
    backup: Path,
    states: list[dict],
    xml_rows: list[dict] | None = None,
    prod_root: Path | None = None,
    runtime_root: Path | None = None,
    restart_task: str | None = None,
    health_url: str | None = None,
) -> tuple[int, dict, str]:
    """Invoke the real CLI without real Task Scheduler/process collectors."""
    monkeypatch.setattr(mrr, "collect_scheduled_task_states", lambda: list(states))
    monkeypatch.setattr(mrr, "collect_processes", lambda: [])
    rows = list(xml_rows if xml_rows is not None else states)
    monkeypatch.setattr(mrr, "collect_scheduled_tasks_with_xml", lambda: list(rows))
    argv = ["rollback", "--execute", "--backup-dir", str(backup)]
    if prod_root is not None:
        argv += ["--prod-root", str(prod_root)]
    if runtime_root is not None:
        argv += ["--runtime-root", str(runtime_root)]
    if restart_task is not None:
        argv += ["--restart-dashboard-task", restart_task]
    if health_url is not None:
        argv += ["--health-url", health_url]
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        returncode = mrr.main(argv)
    return returncode, json.loads(stdout.getvalue()), stderr.getvalue()


def _copy_alias_target_b_before_reset(info: dict, tmp_path: Path) -> dict:
    assert info["ancestor"] is False
    repo_b = tmp_path / "repo-b"
    shutil.copytree(info["repo_a"], repo_b)
    live_a = r4._r4_live_a(info)
    live_b = repo_b / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    assert _sha(live_a) == _sha(live_b)
    assert _git(repo_b, "rev-parse", "HEAD").stdout.strip() == info["deployed"]
    return {"repo_b": repo_b, "live_a": live_a, "live_b": live_b}


def _install_post_reset_mutation(monkeypatch, mutate) -> dict:
    real_git = mrr._git
    state: dict = {"resets": 0, "reset_args": [], "mutated": False}

    def wrapper(repo_arg, *args, **kwargs):
        proc = real_git(repo_arg, *args, **kwargs)
        if args[:1] == ("reset",):
            state["resets"] += 1
            state["reset_args"].append(tuple(args))
            if proc.returncode == 0 and not state["mutated"]:
                state["mutated"] = True
                mutate()
        return proc

    monkeypatch.setattr(mrr, "_git", wrapper)
    return state


@pytest.mark.parametrize("driver", ["api", "cli"])
def test_r5_g2_original_post_reset_alias_retarget_not_reported_success(
    tmp_path, junction_links, monkeypatch, driver
):
    info = r4._r4_make_alias_backup(tmp_path, junction_links)
    repo_a = info["repo_a"]
    alias = info["alias"]
    backup = info["backup"]
    base, deployed = info["base"], info["deployed"]
    assert _git(alias, "rev-parse", "HEAD").stdout.strip() == deployed
    first = mrr.run_precheck(
        backup_dir=backup,
        task_collector=r4._fake_states,
        process_collector=lambda: [],
    )
    assert first["ok"] is True, first["failures"]

    b = _copy_alias_target_b_before_reset(info, tmp_path)
    state = _install_post_reset_mutation(
        monkeypatch, lambda: _repoint_junction(alias, b["repo_b"], junction_links)
    )
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args)
        or {"restarted": True, "health_ok": True},
    )
    db_a_before, db_b_before = _sha(b["live_a"]), _sha(b["live_b"])

    returncode: int | None = None
    if driver == "api":
        record = mrr.execute_rollback(
            backup_dir=backup,
            task_collector=r4._fake_states,
            process_collector=lambda: [],
        )
    else:
        returncode, record, _stderr = _run_rollback_via_cli(
            monkeypatch, backup=backup, states=r4._fake_states()
        )

    assert state["resets"] == 1 and state["mutated"] is True, state
    assert len(state["reset_args"]) == 1
    assert state["reset_args"][0][:2] == ("reset", "--keep")
    assert state["reset_args"][0][-1] == base
    assert _git(repo_a, "rev-parse", "HEAD").stdout.strip() == base
    assert _git(alias, "rev-parse", "HEAD").stdout.strip() == deployed
    assert _git(b["repo_b"], "rev-parse", "HEAD").stdout.strip() == deployed
    assert _sha(b["live_a"]) == db_a_before and _sha(b["live_b"]) == db_b_before
    assert restarted == []

    assert record["executed"] is True, record.get("verdict")
    assert record["ok"] is False, (
        f"R5-G2 original ({driver}): alias was switched from rolled-back A to "
        f"still-deployed B after the single successful reset, yet ok={record['ok']!r}, "
        f"verdict={record['verdict']!r}, cli_returncode={returncode!r}"
    )
    assert record["verdict"] == "ROLLBACK_INCOMPLETE", record.get("verdict")
    if driver == "cli":
        assert returncode != 0, (
            f"R5-G2 original CLI returned success after post-reset alias drift: {returncode}"
        )
    assert record["task_stop_count"] == 0 and record["task_start_count"] == 0
    assert record["database_untouched"] is True
    assert record.get("error_code") or record.get("error")
    disk_record = _read_json(backup / "ROLLBACK_EXECUTED.json")
    assert disk_record == record


def _prepare_g2_matrix_scenario(
    tmp_path: Path, links: list[Path], monkeypatch, variant: str
) -> dict:
    """Build A/B/copy + a post-reset mutation for one G2 counterexample."""
    if variant == "runtime_junction_retarget":
        repo, base, deployed, target_a, backup, _result = r4._r3_seed_junction_backup(
            tmp_path, links
        )
        target_b = tmp_path / "runtime-target-B"
        shutil.copytree(target_a, target_b)
        live_a = target_a / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
        live_b = target_b / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
        assert _sha(live_a) == _sha(live_b)
        return {
            "variant": variant,
            "repo": repo,
            "alias": None,
            "logical_prod": repo,
            "target_b_repo": None,
            "backup": backup,
            "base": base,
            "deployed": deployed,
            "live_a": live_a,
            "live_b": live_b,
            "mutate": lambda: _repoint_junction(repo / "runtime", target_b, links),
            "prod_root_arg": None,
            "runtime_root_arg": None,
            "runtime_target_b": target_b,
        }

    ancestor = variant == "ancestor_alias_retarget"
    info = r4._r4_make_alias_backup(tmp_path, links, ancestor=ancestor)
    binding = info["result"]["manifest"]["runtime_binding"]
    live_a = r4._r4_live_a(info)
    if ancestor:
        target_b_holder = tmp_path / "container-b"
        shutil.copytree(info["holder"], target_b_holder)
        target_b_repo = target_b_holder / "prod"
        alias_target_b = target_b_holder
    else:
        target_b_repo = tmp_path / "repo-b"
        shutil.copytree(info["repo_a"], target_b_repo)
        alias_target_b = target_b_repo
    live_b = (
        target_b_repo / "runtime" / "incremental_price_audit" / BUSINESS_DATE / "state.sqlite3"
    )
    assert _sha(live_a) == _sha(live_b)
    assert _git(target_b_repo, "rev-parse", "HEAD").stdout.strip() == info["deployed"]

    alias = info["alias"]
    repo_a = info["repo_a"]
    prod_root_arg = None
    runtime_root_arg = None

    if variant in {
        "alias_retarget_repo",
        "explicit_old_physical",
        "explicit_logical",
    }:
        mutate = lambda: _repoint_junction(alias, alias_target_b, links)
    elif variant == "ancestor_alias_retarget":
        mutate = lambda: _repoint_junction(alias, alias_target_b, links)
    elif variant == "prod_copy_same_path":
        moved = tmp_path / "repo-a-after-reset-original"

        def mutate():
            repo_a.rename(moved)
            shutil.copytree(moved, repo_a)
    elif variant == "runtime_dir_copy_same_path":
        moved_runtime = tmp_path / "runtime-after-reset-original"

        def mutate():
            (repo_a / "runtime").rename(moved_runtime)
            shutil.copytree(moved_runtime, repo_a / "runtime")
    elif variant == "date_dir_copy_same_bytes":
        date_dir = live_a.parent
        moved_date = date_dir.with_name(BUSINESS_DATE + "-r5-original")

        def mutate():
            date_dir.rename(moved_date)
            shutil.copytree(moved_date, date_dir)
    elif variant == "state_db_copy_same_bytes":
        moved_db = live_a.with_name("state-r5-original.sqlite3")

        def mutate():
            live_a.rename(moved_db)
            # Keep bytes and mtime identical: only the filesystem object id
            # changes.  The R4 family hash does not include object identity.
            shutil.copy2(moved_db, live_a)
    elif variant == "alias_path_removed":
        mutate = lambda: os.rmdir(alias)
    elif variant == "identity_unavailable":

        def mutate():
            monkeypatch.setattr(
                mrr,
                "_filesystem_identity",
                lambda path: {"ok": False, "error": "R5 simulated post-reset identity unavailable"},
            )
    else:
        raise AssertionError(f"unknown G2 matrix variant: {variant}")

    if variant == "explicit_old_physical":
        prod_root_arg = repo_a
        runtime_root_arg = Path(binding["resolved_runtime_root"])
    elif variant == "explicit_logical":
        prod_root_arg = info["logical_prod"]
        runtime_root_arg = Path(binding["logical_runtime_root"])

    return {
        "variant": variant,
        "repo": repo_a,
        "alias": alias,
        "logical_prod": info["logical_prod"],
        "target_b_repo": target_b_repo,
        "backup": info["backup"],
        "base": info["base"],
        "deployed": info["deployed"],
        "live_a": live_a,
        "live_b": live_b,
        "mutate": mutate,
        "prod_root_arg": prod_root_arg,
        "runtime_root_arg": runtime_root_arg,
        "runtime_target_b": None,
    }


G2_MATRIX = [
    ("explicit_old_physical", False),
    ("explicit_logical", False),
    ("ancestor_alias_retarget", False),
    ("prod_copy_same_path", False),
    ("runtime_dir_copy_same_path", False),
    ("date_dir_copy_same_bytes", False),
    ("state_db_copy_same_bytes", False),
    ("runtime_junction_retarget", False),
    ("alias_path_removed", False),
    ("identity_unavailable", False),
    ("alias_retarget_repo", True),
    ("ancestor_alias_retarget", True),
    ("runtime_junction_retarget", True),
    ("state_db_copy_same_bytes", True),
]


@pytest.mark.parametrize("variant,restart", G2_MATRIX)
def test_r5_g2_post_reset_drift_matrix_is_incomplete_without_second_reset(
    tmp_path, junction_links, monkeypatch, variant, restart
):
    scenario = _prepare_g2_matrix_scenario(tmp_path, junction_links, monkeypatch, variant)
    backup = scenario["backup"]
    repo = scenario["repo"]
    base, deployed = scenario["base"], scenario["deployed"]
    prod_root_arg = scenario["prod_root_arg"]
    runtime_root_arg = scenario["runtime_root_arg"]

    rows = r4._dashboard_restart_rows(repo) if restart else None
    pre = mrr.run_precheck(
        backup_dir=backup,
        prod_root=prod_root_arg,
        runtime_root=runtime_root_arg,
        task_collector=(lambda: list(rows)) if rows is not None else r4._fake_states,
        process_collector=lambda: [],
    )
    assert pre["ok"] is True, pre["failures"]
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == deployed

    # After a post-reset replacement/failed identity probe the physical prod
    # root must not be used for Git again.  Only these two variants make the
    # physical prod-root identity unverifiable; other variants keep the
    # original prod root object and may read its physical HEAD safely.
    root_identity_unverifiable = variant in {
        "prod_copy_same_path",
        "identity_unavailable",
    }

    state = _install_post_reset_mutation(monkeypatch, scenario["mutate"])
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args)
        or {"restarted": True, "health_ok": True},
    )
    db_a_before, db_b_before = _sha(scenario["live_a"]), _sha(scenario["live_b"])
    backup_db_before = _sha(backup / "sqlite" / "state.sqlite3")

    returncode, record, _stderr = _run_rollback_via_cli(
        monkeypatch,
        backup=backup,
        states=(list(rows) if rows is not None else r4._fake_states()),
        xml_rows=rows,
        prod_root=prod_root_arg,
        runtime_root=runtime_root_arg,
        restart_task="CNNC-Dashboard-ReadOnly" if restart else None,
        health_url="http://127.0.0.1:9/r5-g2-matrix-health" if restart else None,
    )

    assert state["resets"] == 1 and state["mutated"] is True, state
    assert len(state["reset_args"]) == 1
    assert state["reset_args"][0][:2] == ("reset", "--keep")
    assert state["reset_args"][0][-1] == base
    if not root_identity_unverifiable:
        assert _git(repo, "rev-parse", "HEAD").stdout.strip() == base
    assert _sha(scenario["live_a"]) == db_a_before
    assert _sha(scenario["live_b"]) == db_b_before
    assert _sha(backup / "sqlite" / "state.sqlite3") == backup_db_before
    assert restarted == []
    if scenario["target_b_repo"] is not None:
        assert _git(scenario["target_b_repo"], "rev-parse", "HEAD").stdout.strip() == deployed
    if scenario["runtime_target_b"] is not None:
        assert os.path.isjunction(repo / "runtime")
        assert os.path.normcase(os.path.realpath(repo / "runtime")) == os.path.normcase(
            os.path.realpath(scenario["runtime_target_b"])
        )

    assert record["executed"] is True, record.get("verdict")
    assert record["ok"] is False, (
        f"R5-G2 matrix {variant} restart={restart}: post-reset physical/logical drift "
        f"was accepted: ok={record['ok']!r}, verdict={record['verdict']!r}, "
        f"cli_returncode={returncode!r}, error_code={record.get('error_code')!r}"
    )
    assert record["verdict"] == "ROLLBACK_INCOMPLETE", record.get("verdict")
    assert returncode != 0, returncode
    assert record["task_stop_count"] == 0 and record["task_start_count"] == 0
    assert record["database_untouched"] is True
    if root_identity_unverifiable:
        assert record.get("head_after") is None, (
            f"R5-G2 matrix {variant}: unverifiable/replaced physical prod root "
            f"must not yield a Git head_after, got {record.get('head_after')!r}"
        )
    else:
        assert record["head_after"] == base
    assert record.get("dashboard_restart", {}).get("skipped") is True
    assert record.get("error_code") or record.get("error")
    disk_record = _read_json(backup / "ROLLBACK_EXECUTED.json")
    assert disk_record == record

    if variant == "alias_path_removed":
        assert not os.path.lexists(scenario["alias"])
    elif not root_identity_unverifiable:
        assert _git(scenario["logical_prod"], "rev-parse", "HEAD").stdout.strip() == (
            deployed if variant in {
                "alias_retarget_repo",
                "explicit_old_physical",
                "explicit_logical",
                "ancestor_alias_retarget",
            } else base
        )


def _track_reset_calls(monkeypatch) -> list[tuple]:
    real_git = mrr._git
    calls: list[tuple] = []

    def wrapper(repo_arg, *args, **kwargs):
        proc = real_git(repo_arg, *args, **kwargs)
        if args[:1] == ("reset",):
            calls.append(tuple(args))
        return proc

    monkeypatch.setattr(mrr, "_git", wrapper)
    return calls


@pytest.mark.parametrize(
    "case",
    [
        "default_growth_no_restart",
        "explicit_logical_no_restart",
        "explicit_old_physical_no_restart",
        "restart_enabled_no_drift",
    ],
)
def test_r5_g2_stable_controls_still_succeed_with_consistent_outputs(
    tmp_path, junction_links, monkeypatch, case
):
    info = r4._r4_make_alias_backup(tmp_path, junction_links)
    binding = info["result"]["manifest"]["runtime_binding"]
    repo_a = info["repo_a"]
    alias = info["alias"]
    backup = info["backup"]
    base, deployed = info["base"], info["deployed"]
    live = r4._r4_live_a(info)
    restarted: list[tuple] = []
    restart_task = None
    health_url = None

    if case == "default_growth_no_restart":
        before_growth = _sha(live)
        connection = sqlite3.connect(str(live))
        try:
            connection.execute(
                "INSERT INTO daily_runs (business_date, state, frozen_snapshot_id) VALUES (?, ?, ?)",
                (BUSINESS_DATE, "R5_NORMAL_GROWTH", 77),
            )
            connection.commit()
        finally:
            connection.close()
        assert _sha(live) != before_growth

    rows = r4._dashboard_restart_rows(repo_a) if case == "restart_enabled_no_drift" else None
    if case == "restart_enabled_no_drift":
        restart_task = "CNNC-Dashboard-ReadOnly"
        health_url = "http://127.0.0.1:9/r5-g2-stable-health"
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append(args)
        or {"restarted": True, "health_ok": True},
    )
    resets = _track_reset_calls(monkeypatch)
    live_before = _sha(live)
    backup_db_before = _sha(backup / "sqlite" / "state.sqlite3")

    prod_root_arg = None
    runtime_root_arg = None
    if case == "explicit_logical_no_restart":
        prod_root_arg = info["logical_prod"]
        runtime_root_arg = Path(binding["logical_runtime_root"])
    elif case == "explicit_old_physical_no_restart":
        prod_root_arg = repo_a
        runtime_root_arg = Path(binding["resolved_runtime_root"])

    returncode, record, stderr = _run_rollback_via_cli(
        monkeypatch,
        backup=backup,
        states=(list(rows) if rows is not None else r4._fake_states()),
        xml_rows=rows,
        prod_root=prod_root_arg,
        runtime_root=runtime_root_arg,
        restart_task=restart_task,
        health_url=health_url,
    )

    assert len(resets) == 1, resets
    assert resets[0][:2] == ("reset", "--keep")
    assert resets[0][-1] == base
    assert returncode == 0, (returncode, record.get("verdict"), record.get("error_code"), stderr)
    assert record["ok"] is True and record["verdict"] == "ROLLED_BACK", record.get("error_code")
    assert record["executed"] is True
    assert record["head_after"] == base
    assert _git(repo_a, "rev-parse", "HEAD").stdout.strip() == base
    assert _git(alias, "rev-parse", "HEAD").stdout.strip() == base
    assert _sha(live) == live_before
    assert _sha(backup / "sqlite" / "state.sqlite3") == backup_db_before
    assert record["database_untouched"] is True
    assert _read_json(backup / "ROLLBACK_EXECUTED.json") == record
    if case == "default_growth_no_restart":
        connection = sqlite3.connect(str(live))
        try:
            assert connection.execute(
                "SELECT COUNT(*) FROM daily_runs WHERE state = ?", ("R5_NORMAL_GROWTH",)
            ).fetchone()[0] == 1
        finally:
            connection.close()
    if case == "restart_enabled_no_drift":
        assert len(restarted) == 1, restarted
        assert restarted[0][0] == restart_task
        assert restarted[0][1] == health_url
        assert record["task_stop_count"] == 1 and record["task_start_count"] == 1
        assert record["dashboard_restart"]["restarted"] is True
        assert record["dashboard_restart"]["health_ok"] is True
    else:
        assert restarted == []
        assert record["task_stop_count"] == 0 and record["task_start_count"] == 0


# ---------------------------------------------------------------------------
# G1 additional real-output counterexamples (backup, both quotepath values)
# ---------------------------------------------------------------------------
def _build_g1_extra_backup_repo(tmp_path: Path, *, variant: str, quotepath: str) -> dict:
    tag = f"{variant}_{quotepath}".upper()
    holder = tmp_path / "holder"
    holder.mkdir()
    repo, base, _original_candidate = r4._seed_repo(holder)
    _git(repo, "config", "core.quotepath", quotepath)
    marker = f"HARMLESS_R5_G1X_SECRET_{tag}_C1"
    comment1 = f"HARMLESS_R5_G1X_COMMENT1_{tag}_C2"
    comment2 = f"HARMLESS_R5_G1X_COMMENT2_{tag}_C3"
    source = "data/latest_saas.curl"
    risk_rel: str
    # Other ordinary repository files from _seed_repo remain unchanged in this
    # matrix so every scan is against genuine create_backup outputs.

    def commit(message: str) -> None:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", message)

    if variant == "staged_edit_rename_chain":
        (repo / source).write_bytes(_large_simulated_secret(marker))
        commit("R5 G1X sensitive marker payload")
        (repo / "资料").mkdir(exist_ok=True)
        first = "资料/R5 第一 副本.txt"
        second = "资料/R5 第二 中间.txt"
        risk_rel = "资料/R5 第三 副本.TXT"
        _git(repo, "mv", source, first)
        commit("R5 G1X commit rename to first plain")
        with (repo / first).open("a", encoding="utf-8") as stream:
            stream.write(comment1 + "\n")
        _git(repo, "add", "--", first)
        _git(repo, "mv", first, second)
        _git(repo, "mv", second, risk_rel)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment2 + "\n")
    elif variant in {"copy_keep_source_staged_edit", "copy_delete_source_staged_edit"}:
        (repo / source).write_bytes(_large_simulated_secret(marker))
        commit("R5 G1X sensitive marker payload")
        (repo / "docs").mkdir(exist_ok=True)
        if variant == "copy_keep_source_staged_edit":
            risk_rel = "docs/R5 复制 保留 副本.txt"
        else:
            risk_rel = "docs/R5 复制 删除源 副本.txt"
        shutil.copyfile(repo / source, repo / risk_rel)
        _git(repo, "add", "--", risk_rel)
        if variant == "copy_delete_source_staged_edit":
            # Delete only the worktree copy; the index still has the sensitive
            # source blob, so a fail-closed detector has a real source to bind.
            os.remove(repo / source)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment1 + "\n")
        _git(repo, "add", "--", risk_rel)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment2 + "\n")
    elif variant == "config_staged_edit_rename":
        (repo / source).write_bytes(_large_simulated_secret(marker))
        commit("R5 G1X sensitive marker payload")
        first = "config/R5 第一 配置.txt"
        risk_rel = "config/R5 第二 配置.txt"
        _git(repo, "mv", source, first)
        commit("R5 G1X commit rename into config first")
        with (repo / first).open("a", encoding="utf-8") as stream:
            stream.write(comment1 + "\n")
        _git(repo, "add", "--", first)
        _git(repo, "mv", first, risk_rel)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment2 + "\n")
    elif variant == "binary_staged_edit_rename":
        binary_source = "data/R5_Secret_Payload.bin"
        (repo / binary_source).write_bytes(
            _large_simulated_secret(marker, binary=True)
        )
        commit("R5 G1X binary sensitive marker payload")
        (repo / "资料").mkdir(exist_ok=True)
        first = "资料/R5 二进制 第一.bin"
        risk_rel = "资料/R5 二进制 最终.TXT"
        _git(repo, "mv", binary_source, first)
        commit("R5 G1X commit binary marker rename")
        _append_bytes(repo / first, b"\x00R5-BINARY-COMMENT1\x00")
        _git(repo, "add", "--", first)
        _git(repo, "mv", first, risk_rel)
        _append_bytes(repo / risk_rel, b"\x00R5-BINARY-COMMENT2\x00")
    else:
        raise AssertionError(f"unknown G1 extra variant: {variant}")

    deployed = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return {
        "repo": repo,
        "base": base,
        "deployed": deployed,
        "markers": (marker, comment1, comment2),
        "risk_rel": risk_rel,
        "variant": variant,
        "quotepath": quotepath,
    }


G1_EXTRA_VARIANTS = [
    "staged_edit_rename_chain",
    "copy_keep_source_staged_edit",
    "copy_delete_source_staged_edit",
    "config_staged_edit_rename",
    "binary_staged_edit_rename",
]


@pytest.mark.parametrize("quotepath", ["true", "false"])
@pytest.mark.parametrize("variant", G1_EXTRA_VARIANTS)
def test_r5_g1_extra_staged_edit_lineage_leaks_backup(
    tmp_path, variant, quotepath
):
    fx = _build_g1_extra_backup_repo(tmp_path, variant=variant, quotepath=quotepath)
    backup, result = r4._create_backup(
        tmp_path, fx["repo"], fx["base"], fx["deployed"]
    )
    assert result["verification"]["ok"] is True, result["verification"].get("failures")

    hits = _marker_hits(backup, fx["markers"])
    assert not hits, (
        f"R5-G1 extra {variant} quotepath={quotepath}: staged edit/rename lineage "
        f"leaked harmless markers into real backup outputs: {hits}"
    )
    assert not (backup / "modified-working-files" / fx["risk_rel"]).exists()
    assert not (backup / "config" / fx["risk_rel"]).exists()
    assert fx["risk_rel"].encode("utf-8") not in (backup / "git-diff.patch").read_bytes()


def test_r5_g1_backup_failure_residue_still_has_zero_marker(tmp_path, monkeypatch):
    fx = _build_g1_backup_repo(tmp_path, quotepath="true", with_risk=True)
    backup = tmp_path / "backup"

    def fail_after_git_outputs(*args, **kwargs):
        raise RuntimeError("R5 G1 simulated failure after git output was written")

    monkeypatch.setattr(mrr, "_collect_config", fail_after_git_outputs)
    with pytest.raises(RuntimeError, match="R5 G1 simulated failure after git output was written"):
        r4._create_backup(
            tmp_path,
            fx["repo"],
            fx["base"],
            fx["deployed"],
            backup_dir=backup,
        )

    assert (backup / "BACKUP_FAILED.txt").is_file()
    hits = _marker_hits(backup, fx["markers"])
    assert not hits, (
        "R5-G1 failure residue: a failed backup left harmless marker-bearing "
        f"output files behind: {hits}"
    )


# ---------------------------------------------------------------------------
# G1 extra rehearsal counterexamples (real old/candidate status subprocesses)
# ---------------------------------------------------------------------------
def _build_g1_extra_rehearsal_repo(
    tmp_path: Path, *, variant: str, quotepath: str
) -> dict:
    tag = f"{variant}_{quotepath}".upper()
    repo, old, original_candidate = r4._seed_rehearsal_repo(tmp_path)
    _git(repo, "config", "core.quotepath", quotepath)
    _git(repo, "checkout", old)
    marker = f"HARMLESS_R5_G1X_REH_SECRET_{tag}_D1"
    comment1 = f"HARMLESS_R5_G1X_REH_COMMENT1_{tag}_D2"
    comment2 = f"HARMLESS_R5_G1X_REH_COMMENT2_{tag}_D3"
    source = "data/latest_saas.curl"
    normal_rel = "docs/普通 中文说明.txt"
    normal_text = f"HARMLESS_R5_G1X_REH_NORMAL_{tag}=kept\n"
    (repo / "data").mkdir(exist_ok=True)
    (repo / "docs").mkdir(exist_ok=True)
    (repo / source).write_bytes(_large_simulated_secret(marker))
    (repo / normal_rel).write_text(normal_text, encoding="utf-8")
    _git(repo, "add", "-f", "--", source, normal_rel)
    _git(repo, "commit", "-m", "R5 G1X rehearsal old marker and ordinary control")
    rollback_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "cherry-pick", original_candidate)
    if variant == "staged_chain_worktree_edit":
        (repo / "资料").mkdir(exist_ok=True)
        first = "资料/R5 第一 副本.txt"
        second = "资料/R5 第二 中间.txt"
        risk_rel = "资料/R5 第三 副本.TXT"
        _git(repo, "mv", source, first)
        _git(repo, "commit", "-m", "R5 G1X rehearsal committed rename to plain first")
        candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
        with (repo / first).open("a", encoding="utf-8") as stream:
            stream.write(comment1 + "\n")
        _git(repo, "add", "--", first)
        _git(repo, "mv", first, second)
        _git(repo, "mv", second, risk_rel)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment2 + "\n")
    elif variant == "copy_keep_source_staged_edit":
        candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()
        risk_rel = "docs/R5 复制 保留 副本.txt"
        shutil.copyfile(repo / source, repo / risk_rel)
        _git(repo, "add", "--", risk_rel)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment1 + "\n")
        _git(repo, "add", "--", risk_rel)
        with (repo / risk_rel).open("a", encoding="utf-8") as stream:
            stream.write(comment2 + "\n")
    else:
        raise AssertionError(f"unknown G1 extra rehearsal variant: {variant}")

    return {
        "repo": repo,
        "rollback_sha": rollback_sha,
        "candidate": candidate,
        "markers": (marker, comment1, comment2),
        "risk_rel": risk_rel,
        "normal_rel": normal_rel,
        "normal_text": normal_text,
    }


@pytest.mark.parametrize("quotepath", ["true", "false"])
@pytest.mark.parametrize(
    "variant",
    ["staged_chain_worktree_edit", "copy_keep_source_staged_edit"],
)
def test_r5_g1_extra_staged_edit_lineage_leaks_rehearsal(
    tmp_path, variant, quotepath
):
    fx = _build_g1_extra_rehearsal_repo(tmp_path, variant=variant, quotepath=quotepath)
    db = r4._seed_rehearsal_db(tmp_path)
    work = tmp_path / f"rehearsal-r5-g1x-{variant}-{quotepath}"
    report = r4._run_rehearsal(
        tmp_path,
        fx["repo"],
        fx["rollback_sha"],
        fx["candidate"],
        db,
        work_dir=work,
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report.get("failures")
    hits = _marker_hits(work, fx["markers"])
    assert not hits, (
        f"R5-G1 extra rehearsal {variant} quotepath={quotepath}: staged edit/"
        f"rename lineage leaked harmless marker into work_dir: {hits}"
    )
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay[fx["risk_rel"]]["action"] == "excluded_sensitive"
    assert not (work / "candidate-tree" / fx["risk_rel"]).exists()
    assert not (work / "rollback-tree" / fx["risk_rel"]).exists()
    assert (work / "candidate-tree" / fx["normal_rel"]).read_text(encoding="utf-8") == fx["normal_text"]
    assert (work / "rollback-tree" / fx["normal_rel"]).read_text(encoding="utf-8") == fx["normal_text"]


def test_r5_g1_rehearsal_normal_controls_stay_present(tmp_path):
    repo, old, original_candidate = r4._seed_rehearsal_repo(tmp_path)
    _git(repo, "checkout", old)
    (repo / "docs").mkdir(exist_ok=True)
    normal_rel = "docs/普通 中文说明.txt"
    normal_base = "HARMLESS_R5_G1NORMAL_BASE=1\n"
    normal_edit = "HARMLESS_R5_G1NORMAL_EDIT=2\n"
    rename_src = "docs/普通 改名源.txt"
    rename_dst = "docs/普通 改名目标.txt"
    rename_text = "HARMLESS_R5_G1NORMAL_RENAME=same\n"
    staged_rel = "docs/普通 暂存新增.txt"
    staged_text = "HARMLESS_R5_G1NORMAL_STAGED=3\n"
    (repo / normal_rel).write_text(normal_base, encoding="utf-8")
    (repo / rename_src).write_text(rename_text, encoding="utf-8")
    _git(repo, "add", "--", normal_rel, rename_src)
    _git(repo, "commit", "-m", "R5 G1 ordinary rehearsal controls")
    rollback_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "cherry-pick", original_candidate)
    candidate = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (repo / normal_rel).write_text(normal_base + normal_edit, encoding="utf-8")
    (repo / staged_rel).write_text(staged_text, encoding="utf-8")
    _git(repo, "add", "--", staged_rel)
    os.replace(repo / rename_src, repo / rename_dst)

    db = r4._seed_rehearsal_db(tmp_path)
    work = tmp_path / "rehearsal-r5-g1-normal"
    report = r4._run_rehearsal(
        tmp_path,
        repo,
        rollback_sha,
        candidate,
        db,
        work_dir=work,
        allow_dirty_candidate=True,
    )
    assert report["ok"] is True, report.get("failures")
    candidate_tree = work / "candidate-tree"
    rollback_tree = work / "rollback-tree"
    assert (candidate_tree / normal_rel).read_text(encoding="utf-8") == normal_base + normal_edit
    assert (rollback_tree / normal_rel).read_text(encoding="utf-8") == normal_base
    assert (candidate_tree / staged_rel).read_text(encoding="utf-8") == staged_text
    assert not (rollback_tree / staged_rel).exists()
    assert (candidate_tree / rename_dst).read_text(encoding="utf-8") == rename_text
    assert not (candidate_tree / rename_src).exists()
    assert (rollback_tree / rename_src).read_text(encoding="utf-8") == rename_text
    assert not (rollback_tree / rename_dst).exists()
    overlay = {item["path"]: item for item in report["candidate"]["overlay"]}
    assert overlay[normal_rel]["action"] == "copied"
    assert overlay[staged_rel]["action"] == "copied"
    assert overlay[rename_dst]["action"] == "copied"
    assert overlay[rename_src]["action"] == "removed"
