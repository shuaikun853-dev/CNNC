"""Independent R5 G3/G4 regression tests on the real R4 rollback code.

Every process command below is synthetic data.  Nothing in this file executes
an incremental audit, customer-prewarm, approve/reject, or any other business
CLI.  The only subprocess work is the existing rollback test fixture's Git
operations and the real read-only SQLite/Git inspection done by the rollback
tool itself.  Temporary Git repositories, runtime directories, backups and
junctions live below pytest's E-drive basetemp.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


_HERE = Path(__file__).resolve().parent
_HELPER_NAME = "_r5_g3_g4_release_rollback_helpers"
_SPEC = importlib.util.spec_from_file_location(
    _HELPER_NAME, _HERE / "test_release_rollback.py"
)
assert _SPEC is not None and _SPEC.loader is not None
trr = importlib.util.module_from_spec(_SPEC)
sys.modules[_HELPER_NAME] = trr
_SPEC.loader.exec_module(trr)
mrr = trr.mrr


# ---------------------------------------------------------------------------
# Real E-drive filesystem fixture: P/W/D/J/U are only command-line strings.
# ---------------------------------------------------------------------------
def _object_id(path: Path | str) -> tuple[int, int]:
    info = os.stat(path, follow_symlinks=True)
    return int(info.st_dev), int(info.st_ino)


def _assert_same_directory_object(left: Path | str, right: Path | str) -> None:
    left_info = os.stat(left, follow_symlinks=True)
    right_info = os.stat(right, follow_symlinks=True)
    assert stat.S_ISDIR(left_info.st_mode) and stat.S_ISDIR(right_info.st_mode), (
        f"runtime objects must be real directories: {left!r}, {right!r}"
    )
    assert _object_id(left) == _object_id(right), (
        f"expected the same filesystem object (volume/file ID): "
        f"{left!r} {_object_id(left)!r} != {right!r} {_object_id(right)!r}"
    )


def _make_junction(link: Path, target: Path, links: list[Path]) -> None:
    import _winapi

    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))
    links.append(link)


def _remove_junctions(links: list[Path]) -> None:
    for link in reversed(links):
        assert os.path.isjunction(link), f"teardown expected a junction at {link}"
        os.rmdir(link)
        assert not os.path.lexists(link), f"junction was not removed: {link}"


def _write_marker_script(path: Path, label: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# R5 G3/G4 synthetic path marker ({label}); never executed.\n",
        encoding="utf-8",
    )
    assert path.is_file()


def _build_fixture(root: Path) -> SimpleNamespace:
    root = Path(root)
    links: list[Path] = []
    try:
        repo, base, deployed = trr._seed_repo(root)
        backup, result = trr._create_backup(
            root,
            repo,
            base,
            deployed,
            backup_dir=root / "release-backup",
        )
        assert result["verification"]["ok"] is True, result["verification"].get("failures")
        runtime = repo / "runtime" / "incremental_price_audit"
        assert runtime.is_dir()

        prod_script = repo / "scripts" / "incremental_price_audit.py"
        _write_marker_script(prod_script, "P production readonly entry")

        ext = root / "external-repo"
        ext_script = ext / "scripts" / "incremental_price_audit.py"
        ext_runtime = ext / "runtime" / "incremental_price_audit"
        ext_runtime.mkdir(parents=True)
        _write_marker_script(ext_script, "W external writer entry")

        ext_approve = ext / "scripts" / "approve_saas_audit_excel.py"
        ext_reject = ext / "scripts" / "reject_saas_audit_excel.py"
        ext_customer = ext / "scripts" / "customer_prewarm_local.py"
        _write_marker_script(ext_approve, "controlled approve writer")
        _write_marker_script(ext_reject, "controlled reject writer")
        _write_marker_script(ext_customer, "controlled customer prewarm writer")

        spaced = root / "external repo with spaces"
        space_script = spaced / "scripts" / "incremental_price_audit.py"
        space_runtime = spaced / "runtime" / "incremental_price_audit"
        space_runtime.mkdir(parents=True)
        _write_marker_script(space_script, "quoted/spaced external writer")

        semi = root / "external;repo"
        semicolon_script = semi / "scripts" / "incremental_price_audit.py"
        semicolon_runtime = semi / "runtime" / "incremental_price_audit"
        semicolon_runtime.mkdir(parents=True)
        _write_marker_script(semicolon_script, "quoted-semicolon external writer")

        # A real, separate directory whose name shares the production-root
        # prefix but is not below it (no path-component boundary).
        prefix_runtime = Path(str(repo) + "-runtime-prod-other")
        prefix_runtime.mkdir()
        assert repo not in prefix_runtime.parents

        junction = root / "runtime-alias"
        spaced_junction = root / "production runtime alias with spaces"
        semicolon_junction = root / "runtime;alias"
        _make_junction(junction, runtime, links)
        _make_junction(spaced_junction, runtime, links)
        _make_junction(semicolon_junction, runtime, links)

        for alias in (junction, spaced_junction, semicolon_junction):
            _assert_same_directory_object(alias, runtime)
            assert os.path.isjunction(alias)
        # Windows-normalized spellings used by the parametrized tests must
        # really refer to the very same runtime object, not merely look alike.
        for normalized_spelling in (
            str(junction).upper(),
            str(junction).replace("\\", "/"),
            str(junction) + " ",
            str(junction) + ".",
        ):
            _assert_same_directory_object(normalized_spelling, runtime)

        fixture = SimpleNamespace(
            root=root,
            repo=repo,
            base=base,
            deployed=deployed,
            backup=backup,
            runtime=runtime,
            prod_script=prod_script,
            ext=ext,
            ext_script=ext_script,
            ext_runtime=ext_runtime,
            ext_approve=ext_approve,
            ext_reject=ext_reject,
            ext_customer=ext_customer,
            space_script=space_script,
            space_runtime=space_runtime,
            semicolon_script=semicolon_script,
            semicolon_runtime=semicolon_runtime,
            prefix_runtime=prefix_runtime,
            junction=junction,
            spaced_junction=spaced_junction,
            semicolon_junction=semicolon_junction,
            links=links,
        )
        return fixture
    except BaseException:
        _remove_junctions(links)
        raise


@pytest.fixture(scope="module")
def shared_fixture(tmp_path_factory):
    root = tmp_path_factory.mktemp("g3_g4_shared")
    fixture = _build_fixture(root)
    try:
        yield fixture
    finally:
        _remove_junctions(fixture.links)
        assert fixture.runtime.is_dir(), "junction removal must preserve the production fixture runtime"


@pytest.fixture
def fresh_fixture(tmp_path):
    fixture = _build_fixture(tmp_path)
    try:
        yield fixture
    finally:
        _remove_junctions(fixture.links)
        assert fixture.runtime.is_dir()


# ---------------------------------------------------------------------------
# Command builders and result checks.  These strings are never executed.
# ---------------------------------------------------------------------------
def _commands(fixture: SimpleNamespace) -> dict[str, str]:
    return {
        "P": f'python "{fixture.prod_script}" status',
        "W": (
            f'python "{fixture.ext_script}" tick '
            f'--runtime-root "{fixture.ext_runtime}"'
        ),
        "D": (
            f'python "{fixture.ext_script}" tick '
            f'--runtime-root "{fixture.runtime}"'
        ),
        "J": (
            f'python "{fixture.ext_script}" tick '
            f'--runtime-root "{fixture.junction}"'
        ),
        "U": "python -m scripts.incremental_price_audit tick",
    }


def _synthetic_rows(command: str, pid: int, *, ppid: int = 1) -> list[dict]:
    lower = command.lstrip().lower()
    wrapped = lower.startswith(("powershell", "pwsh", "cmd"))
    shell_meta = any(
        marker in command for marker in (";", "&&", "||", " | ", "\n", "&")
    )
    return [
        {
            "pid": pid,
            "ppid": ppid,
            "name": "powershell.exe" if wrapped or shell_meta else "python.exe",
            "command_line": command,
        }
    ]


def _join(parts: list[str], separator: str) -> str:
    if separator == "semicolon":
        return "; ".join(parts)
    if separator == "and":
        return " && ".join(parts)
    if separator == "or":
        return " || ".join(parts)
    if separator == "pipe":
        return " | ".join(parts)
    if separator == "newline":
        return "\n".join(parts)
    if separator == "parens":
        return " ; ".join(f"({part})" for part in parts)
    raise AssertionError(f"unknown separator {separator!r}")


def _writer_interface_problems(
    fixture: SimpleNamespace,
    command: str,
    expected_block: bool,
    *,
    pid: int,
) -> tuple[list[str], list[dict]]:
    rows = _synthetic_rows(command, pid)
    expected_pids = {pid} if expected_block else set()
    problems: list[str] = []

    writers = mrr.writer_process_candidates(
        rows, prod_root=fixture.repo, runtime_root=fixture.runtime
    )
    got_pids = {item["pid"] for item in writers}
    if got_pids != expected_pids:
        problems.append(
            f"writer_process_candidates expected pids={sorted(expected_pids)} "
            f"got={sorted(got_pids)} for synthetic command {command!r}"
        )

    snapshot = mrr.build_process_snapshot(
        rows, prod_root=fixture.repo, runtime_root=fixture.runtime
    )
    snapshot_pids = {item["pid"] for item in snapshot["writer_candidates"]}
    if snapshot_pids != expected_pids:
        problems.append(
            f"build_process_snapshot expected writer pids={sorted(expected_pids)} "
            f"got={sorted(snapshot_pids)} for synthetic command {command!r}"
        )
    return problems, rows


def _precheck_problems(
    fixture: SimpleNamespace,
    rows: list[dict],
    expected_block: bool,
    *,
    pid: int,
    label: str,
) -> list[str]:
    expected_ok = not expected_block
    expected_pids = {pid} if expected_block else set()
    problems: list[str] = []
    modes = (
        ("default", {}),
        (
            "explicit",
            {"prod_root": fixture.repo, "runtime_root": fixture.runtime},
        ),
    )
    for mode, extra in modes:
        report = mrr.run_precheck(
            backup_dir=fixture.backup,
            task_collector=trr._fake_states,
            process_collector=lambda rows=rows: rows,
            **extra,
        )
        failures = {item["name"] for item in report.get("failures", [])}
        checks = {item["name"]: item for item in report.get("checks", [])}
        process_obs = (report.get("observations") or {}).get("processes") or {}
        writer_pids = {
            item["pid"] for item in process_obs.get("writer_candidates", [])
        }
        summary = (
            f"{mode} run_precheck[{label}]: ok={report.get('ok')!r} "
            f"verdict={report.get('verdict')!r} failures={sorted(failures)!r} "
            f"writer_pids={sorted(writer_pids)!r}"
        )
        if report.get("ok") is not expected_ok:
            problems.append(summary + f" expected ok={expected_ok!r}")
        if report.get("verdict") != ("PASS" if expected_ok else "REFUSED"):
            problems.append(summary + " unexpected verdict")
        if ("no_writer_process" in failures) != expected_block:
            problems.append(summary + " unexpected no_writer_process failure state")
        if checks.get("no_writer_process", {}).get("ok") is expected_block:
            problems.append(summary + " inconsistent no_writer_process check.ok")
        if writer_pids != expected_pids:
            problems.append(
                summary + f" expected writer pids={sorted(expected_pids)!r}"
            )
        if expected_ok and failures:
            problems.append(summary + " allowed case has unrelated failures")
    return problems


def _case_problems(
    fixture: SimpleNamespace,
    command: str,
    expected_block: bool,
    *,
    pid: int,
    label: str,
    prechecks: bool = False,
) -> list[str]:
    problems, rows = _writer_interface_problems(
        fixture, command, expected_block, pid=pid
    )
    if prechecks:
        problems.extend(
            _precheck_problems(
                fixture,
                rows,
                expected_block,
                pid=pid,
                label=label,
            )
        )
    return problems


# ---------------------------------------------------------------------------
# Real CLI parser contracts (parse only; never call any main/tick/status).
# ---------------------------------------------------------------------------
def test_r5_g3_g4_real_incremental_parser_contract_without_execution():
    from scripts.incremental_price_audit import build_parser

    parser = build_parser()
    for argv in (
        ["tick", "--runtime-root", "X"],
        ["tick", "--runtime-root=X"],
        ["status", "--runtime-root", "X"],
    ):
        parsed = parser.parse_args(argv)
        assert str(parsed.runtime_root) == "X", argv

    for argv in (
        ["tick", "--runtime", "X"],
        ["tick", "--runtime-r", "X"],
    ):
        parsed = parser.parse_args(argv)
        assert parsed.command == "tick" and str(parsed.runtime_root) == "X", argv

    # argparse's store action: the last occurrence of the same destination wins.
    for argv in (
        ["tick", "--runtime-root", "first", "--runtime-root", "second"],
        ["tick", "--runtime-root=first", "--runtime-root", "second"],
        ["tick", "--runtime-root", "first", "--runtime-root=second"],
        ["tick", "--runtime", "first", "--runtime-root", "second"],
    ):
        parsed = parser.parse_args(argv)
        assert str(parsed.runtime_root) == "second", argv

    # Static execution contract: status returns before any writer is entered,
    # while tick reaches run_runtime_command and publishes daily status.
    source = _HERE.parent.joinpath("scripts", "incremental_price_audit.py").read_text(
        encoding="utf-8"
    )
    assert 'if args.command == "status":' in source
    assert "run_runtime_command(" in source
    assert "write_daily_status(" in source


# ---------------------------------------------------------------------------
# Original G3/G4 counterexamples: direct real precheck reports.
# ---------------------------------------------------------------------------
def test_g3_original_external_writer_with_junction_runtime_is_blocked_by_real_prechecks(
    shared_fixture,
):
    fixture = shared_fixture
    commands = _commands(fixture)
    pid = 8101
    rows = _synthetic_rows(commands["J"], pid)
    problems: list[str] = []
    for mode, extra in (
        ("default", {}),
        (
            "explicit",
            {"prod_root": fixture.repo, "runtime_root": fixture.runtime},
        ),
    ):
        report = mrr.run_precheck(
            backup_dir=fixture.backup,
            task_collector=trr._fake_states,
            process_collector=lambda rows=rows: rows,
            **extra,
        )
        failures = {item["name"] for item in report["failures"]}
        candidate_pids = {
            item["pid"]
            for item in report["observations"]["processes"]["writer_candidates"]
        }
        if report["ok"] is not False or "no_writer_process" not in failures or candidate_pids != {pid}:
            problems.append(
                f"{mode} precheck must block J with no_writer_process: "
                f"ok={report['ok']!r} verdict={report['verdict']!r} "
                f"failures={sorted(failures)!r} writer_pids={sorted(candidate_pids)!r}"
            )
    # Positive controls on the same real backup: P and W each pass.
    for label in ("P", "W"):
        rows_control = _synthetic_rows(commands[label], pid + (1 if label == "P" else 2))
        for mode, extra in (
            ("default", {}),
            (
                "explicit",
                {"prod_root": fixture.repo, "runtime_root": fixture.runtime},
            ),
        ):
            report = mrr.run_precheck(
                backup_dir=fixture.backup,
                task_collector=trr._fake_states,
                process_collector=lambda rows_control=rows_control: rows_control,
                **extra,
            )
            if report["ok"] is not True:
                problems.append(
                    f"{mode} precheck control {label} must pass: "
                    f"ok={report['ok']!r} failures={report['failures']!r}"
                )
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("order", ["P_then_W", "W_then_P"])
def test_g4_original_readonly_prod_plus_external_writer_is_allowed_by_real_prechecks(
    shared_fixture, order
):
    fixture = shared_fixture
    commands = _commands(fixture)
    parts = ["P", "W"] if order == "P_then_W" else ["W", "P"]
    command = _join([commands[part] for part in parts], "semicolon")
    pid = 8120 if order == "P_then_W" else 8121
    rows = _synthetic_rows(command, pid)
    problems: list[str] = []
    for mode, extra in (
        ("default", {}),
        (
            "explicit",
            {"prod_root": fixture.repo, "runtime_root": fixture.runtime},
        ),
    ):
        report = mrr.run_precheck(
            backup_dir=fixture.backup,
            task_collector=trr._fake_states,
            process_collector=lambda rows=rows: rows,
            **extra,
        )
        failures = {item["name"] for item in report["failures"]}
        candidate_pids = {
            item["pid"]
            for item in report["observations"]["processes"]["writer_candidates"]
        }
        if report["ok"] is not True or "no_writer_process" in failures or candidate_pids:
            problems.append(
                f"{mode} precheck must allow {order}: "
                f"ok={report['ok']!r} verdict={report['verdict']!r} "
                f"failures={sorted(failures)!r} writer_pids={sorted(candidate_pids)!r}"
            )
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------------------
# Complete mandatory 17-case original matrix, through every public interface.
# ---------------------------------------------------------------------------
_ORIGINAL_MATRIX = (
    ("P", ("P",), False),
    ("W", ("W",), False),
    ("P;W", ("P", "W"), False),
    ("W;P", ("W", "P"), False),
    ("P;P", ("P", "P"), False),
    ("D", ("D",), True),
    ("J", ("J",), True),
    ("U", ("U",), True),
    ("P;D", ("P", "D"), True),
    ("D;P", ("D", "P"), True),
    ("P;J", ("P", "J"), True),
    ("J;P", ("J", "P"), True),
    ("P;U", ("P", "U"), True),
    ("U;P", ("U", "P"), True),
    ("W;J", ("W", "J"), True),
    ("J;W", ("J", "W"), True),
    ("P;W;J", ("P", "W", "J"), True),
)


@pytest.mark.parametrize(
    "label,parts,expected_block",
    _ORIGINAL_MATRIX,
    ids=[item[0] for item in _ORIGINAL_MATRIX],
)
def test_g3_g4_complete_original_matrix_all_real_interfaces(
    shared_fixture, label, parts, expected_block
):
    fixture = shared_fixture
    commands = _commands(fixture)
    command = "; ".join(commands[part] for part in parts)
    problems = _case_problems(
        fixture,
        command,
        expected_block,
        pid=8200 + [item[0] for item in _ORIGINAL_MATRIX].index(label),
        label=label,
        prechecks=True,
    )
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------------------
# Runtime argument spelling, normalization, duplicates, abbreviations, cheap positives.
# ---------------------------------------------------------------------------
_RUNTIME_VARIANT_IDS = (
    "allow_equals_spaces",
    "allow_abbrev",
    "allow_prefix_similar_other_runtime",
    "allow_duplicate_last_external",
    "allow_duplicate_equals_last_external",
    "allow_duplicate_abbrev_last_external",
    "allow_quoted_semicolon",
    "allow_readonly_status",
    "allow_readonly_status_with_runtime",
    "allow_readonly_lock_status",
    "allow_readonly_doctor",
    "block_j_equals_spaces",
    "block_j_spaces_separate",
    "block_j_abbrev_r",
    "block_j_uppercase",
    "block_j_forward_slashes",
    "block_j_trailing_space",
    "block_j_trailing_dot",
    "block_j_quoted_semicolon",
    "block_j_duplicate_last",
    "block_j_duplicate_equals_last",
    "block_j_duplicate_abbrev_last",
    "block_d_duplicate_last",
    "block_relative_runtime_unknown_cwd",
    "block_dot_runtime_unknown_cwd",
)


def _runtime_variant(
    fixture: SimpleNamespace, variant: str
) -> tuple[str, bool]:
    script = f'"{fixture.ext_script}"'
    runtime = f'"{fixture.runtime}"'
    junction = f'"{fixture.junction}"'
    ext_runtime = f'"{fixture.ext_runtime}"'
    if variant == "allow_equals_spaces":
        return (
            f'python "{fixture.space_script}" tick --runtime-root="{fixture.space_runtime}"',
            False,
        )
    if variant == "allow_abbrev":
        return f"python {script} tick --runtime {ext_runtime}", False
    if variant == "allow_prefix_similar_other_runtime":
        return (
            f'python {script} tick --runtime-root "{fixture.prefix_runtime}"',
            False,
        )
    if variant == "allow_duplicate_last_external":
        return (
            f"python {script} tick --runtime-root {runtime} --runtime-root {ext_runtime}",
            False,
        )
    if variant == "allow_duplicate_equals_last_external":
        return (
            f"python {script} tick --runtime-root={runtime} --runtime-root={ext_runtime}",
            False,
        )
    if variant == "allow_duplicate_abbrev_last_external":
        return (
            f"python {script} tick --runtime {runtime} --runtime-root {ext_runtime}",
            False,
        )
    if variant == "allow_quoted_semicolon":
        return (
            f'python "{fixture.semicolon_script}" tick '
            f'--runtime-root "{fixture.semicolon_runtime}"',
            False,
        )
    if variant == "allow_readonly_status":
        return f'python "{fixture.prod_script}" status', False
    if variant == "allow_readonly_status_with_runtime":
        return (
            f'python "{fixture.prod_script}" status --runtime-root {runtime}',
            False,
        )
    if variant == "allow_readonly_lock_status":
        return f'python "{fixture.prod_script}" lock-status', False
    if variant == "allow_readonly_doctor":
        return f'python "{fixture.prod_script}" doctor', False
    if variant == "block_j_equals_spaces":
        return (
            f'python "{fixture.space_script}" tick '
            f'--runtime-root="{fixture.spaced_junction}"',
            True,
        )
    if variant == "block_j_spaces_separate":
        return (
            f'python "{fixture.space_script}" tick '
            f'--runtime-root "{fixture.spaced_junction}"',
            True,
        )
    if variant == "block_j_abbrev_r":
        return f"python {script} tick --runtime-r {junction}", True
    if variant == "block_j_uppercase":
        return (
            f'python {script} tick --runtime-root "{str(fixture.junction).upper()}"',
            True,
        )
    if variant == "block_j_forward_slashes":
        forward = str(fixture.junction).replace("\\", "/")
        return f'python {script} tick --runtime-root "{forward}"', True
    if variant == "block_j_trailing_space":
        return f'python {script} tick --runtime-root "{fixture.junction} "', True
    if variant == "block_j_trailing_dot":
        return f'python {script} tick --runtime-root "{fixture.junction}."', True
    if variant == "block_j_quoted_semicolon":
        return (
            f'python "{fixture.semicolon_script}" tick '
            f'--runtime-root "{fixture.semicolon_junction}"',
            True,
        )
    if variant == "block_j_duplicate_last":
        return (
            f"python {script} tick --runtime-root {ext_runtime} --runtime-root {junction}",
            True,
        )
    if variant == "block_j_duplicate_equals_last":
        return (
            f"python {script} tick --runtime-root={ext_runtime} --runtime-root={junction}",
            True,
        )
    if variant == "block_j_duplicate_abbrev_last":
        return (
            f"python {script} tick --runtime-root {ext_runtime} --runtime {junction}",
            True,
        )
    if variant == "block_d_duplicate_last":
        return (
            f"python {script} tick --runtime-root {ext_runtime} --runtime-root {runtime}",
            True,
        )
    if variant == "block_relative_runtime_unknown_cwd":
        return (
            f'python {script} tick --runtime-root "runtime\\incremental_price_audit"',
            True,
        )
    if variant == "block_dot_runtime_unknown_cwd":
        return f'python {script} tick --runtime-root "."', True
    raise AssertionError(f"unknown runtime variant {variant!r}")


@pytest.mark.parametrize("variant", _RUNTIME_VARIANT_IDS)
def test_g3_runtime_root_spelling_duplicate_and_normalization_variants(
    shared_fixture, variant
):
    fixture = shared_fixture
    command, expected_block = _runtime_variant(fixture, variant)
    problems = _case_problems(
        fixture,
        command,
        expected_block,
        pid=8300 + _RUNTIME_VARIANT_IDS.index(variant),
        label=variant,
        prechecks=True,
    )
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------------------
# Real wrapper syntaxes, separators, three-fragment mixtures, process trees.
# ---------------------------------------------------------------------------
_WRAPPER_VARIANT_IDS = (
    "allow_powershell_command_spaces",
    "allow_powershell_command_P_W",
    "allow_powershell_command_W_P",
    "allow_powershell_c_abbrev_P_W",
    "allow_powershell_comment_mentions_prod",
    "allow_cmd_c_W_external",
    "allow_cmd_k_P_W",
    "allow_cmd_c_W_P",
    "block_powershell_Comm_abbrev_J_spaces",
    "block_powershell_c_abbrev_J",
    "block_powershell_command_P_W_J",
    "block_powershell_env_runtime_unknown",
    "block_cmd_c_J",
    "block_cmd_k_J",
    "block_cmd_c_D_control",
    "block_cmd_c_P_W_J",
    "block_cmd_k_P_J",
    "block_cmd_c_env_runtime_unknown",
)


def _wrapper_variant(
    fixture: SimpleNamespace, variant: str
) -> tuple[str, bool]:
    commands = _commands(fixture)
    p_ps = f"python '{fixture.prod_script}' status"
    w_ps = (
        f"python '{fixture.ext_script}' tick "
        f"--runtime-root '{fixture.ext_runtime}'"
    )
    j_ps = (
        f"python '{fixture.ext_script}' tick "
        f"--runtime-root '{fixture.junction}'"
    )
    ws_ps = (
        f"python '{fixture.space_script}' tick "
        f"--runtime-root '{fixture.spaced_junction}'"
    )
    ws_ro = (
        f"python '{fixture.space_script}' tick "
        f"--runtime-root '{fixture.space_runtime}'"
    )
    if variant == "allow_powershell_command_spaces":
        return f'powershell -NoProfile -Command "{ws_ro}"', False
    if variant == "allow_powershell_command_P_W":
        return f'powershell -NoProfile -Command "{p_ps}; {w_ps}"', False
    if variant == "allow_powershell_command_W_P":
        return f'powershell -NoProfile -Command "{w_ps}; {p_ps}"', False
    if variant == "allow_powershell_c_abbrev_P_W":
        return f'powershell -NoProfile -c "{p_ps}; {w_ps}"', False
    if variant == "allow_powershell_comment_mentions_prod":
        payload = (
            f"{w_ps} # readonly production path note {fixture.runtime}"
        )
        return f'powershell -NoProfile -Command "{payload}"', False
    if variant == "allow_cmd_c_W_external":
        return (
            f'cmd /d /s /c "python {fixture.ext_script} tick '
            f'--runtime-root {fixture.ext_runtime}"',
            False,
        )
    if variant == "allow_cmd_k_P_W":
        return (
            f'cmd /d /s /k "python {fixture.prod_script} status; '
            f'python {fixture.ext_script} tick '
            f'--runtime-root {fixture.ext_runtime}"',
            False,
        )
    if variant == "allow_cmd_c_W_P":
        return (
            f'cmd /d /s /c "python {fixture.ext_script} tick '
            f'--runtime-root {fixture.ext_runtime}; '
            f'python {fixture.prod_script} status"',
            False,
        )
    if variant == "block_powershell_Comm_abbrev_J_spaces":
        return f'powershell -NoProfile -Comm "{ws_ps}"', True
    if variant == "block_powershell_c_abbrev_J":
        return f'powershell -NoProfile -c "{j_ps}"', True
    if variant == "block_powershell_command_P_W_J":
        return f'powershell -NoProfile -Command "{p_ps}; {w_ps}; {j_ps}"', True
    if variant == "block_powershell_env_runtime_unknown":
        payload = (
            f"python '{fixture.ext_script}' tick "
            "--runtime-root $env:CNNC_RUNTIME_ROOT"
        )
        return f'powershell -NoProfile -Command "{payload}"', True
    if variant == "block_cmd_c_J":
        return (
            f'cmd /d /s /c "python {fixture.ext_script} tick '
            f'--runtime-root {fixture.junction}"',
            True,
        )
    if variant == "block_cmd_k_J":
        return (
            f'cmd /d /s /k "python {fixture.ext_script} tick '
            f'--runtime-root {fixture.junction}"',
            True,
        )
    if variant == "block_cmd_c_D_control":
        return (
            f'cmd /d /s /c "python {fixture.ext_script} tick '
            f'--runtime-root {fixture.runtime}"',
            True,
        )
    if variant == "block_cmd_c_P_W_J":
        return (
            f'cmd /d /s /c "python {fixture.prod_script} status; '
            f'python {fixture.ext_script} tick --runtime-root {fixture.ext_runtime}; '
            f'python {fixture.ext_script} tick --runtime-root {fixture.junction}"',
            True,
        )
    if variant == "block_cmd_k_P_J":
        return (
            f'cmd /d /s /k "python {fixture.prod_script} status; '
            f'python {fixture.ext_script} tick --runtime-root {fixture.junction}"',
            True,
        )
    if variant == "block_cmd_c_env_runtime_unknown":
        return (
            f'cmd /d /s /c "python {fixture.ext_script} tick '
            '--runtime-root %CNNC_RUNTIME_ROOT%"',
            True,
        )
    # Keep these values referenced so the wrapper builders and direct commands
    # cannot drift silently.
    assert commands["P"] and commands["W"] and j_ps
    raise AssertionError(f"unknown wrapper variant {variant!r}")


@pytest.mark.parametrize("variant", _WRAPPER_VARIANT_IDS)
def test_g3_g4_powershell_cmd_wrapper_variants(shared_fixture, variant):
    fixture = shared_fixture
    command, expected_block = _wrapper_variant(fixture, variant)
    problems = _case_problems(
        fixture,
        command,
        expected_block,
        pid=8400 + _WRAPPER_VARIANT_IDS.index(variant),
        label=variant,
        prechecks=True,
    )
    assert problems == [], "\n".join(problems)


_SEPARATOR_IDS = ("semicolon", "and", "or", "pipe", "newline", "parens")


@pytest.mark.parametrize("separator", _SEPARATOR_IDS)
@pytest.mark.parametrize("order", ["P_W", "W_P"])
def test_g4_readonly_prod_external_writer_separators_and_orders_no_false_block(
    shared_fixture, separator, order
):
    fixture = shared_fixture
    commands = _commands(fixture)
    parts = ["P", "W"] if order == "P_W" else ["W", "P"]
    command = _join([commands[part] for part in parts], separator)
    pid = 8500 + _SEPARATOR_IDS.index(separator) * 2 + (order == "W_P")
    problems = _case_problems(
        fixture,
        command,
        False,
        pid=pid,
        label=f"{separator}/{order}",
        prechecks=True,
    )
    assert problems == [], "\n".join(problems)


_MIXED_DANGER_PATTERNS = (
    ("P_and_X", ("P", "X"), "and"),
    ("X_or_P", ("X", "P"), "or"),
    ("W_pipe_X_pipe_P", ("W", "X", "P"), "pipe"),
    ("P_newline_W_newline_X", ("P", "W", "X"), "newline"),
    ("three_parenthesized", ("P", "W", "X"), "parens"),
    ("X_and_W", ("X", "W"), "and"),
)


@pytest.mark.parametrize("danger", ["D", "J", "U"])
@pytest.mark.parametrize(
    "pattern_id,parts_template,separator",
    _MIXED_DANGER_PATTERNS,
    ids=[item[0] for item in _MIXED_DANGER_PATTERNS],
)
def test_g3_g4_every_dangerous_writer_stays_blocked_when_mixed_or_reordered(
    shared_fixture, danger, pattern_id, parts_template, separator
):
    fixture = shared_fixture
    commands = _commands(fixture)
    parts = [commands[danger if part == "X" else part] for part in parts_template]
    command = _join(parts, separator)
    pid = 8600 + ("DJU".index(danger) * 10) + [item[0] for item in _MIXED_DANGER_PATTERNS].index(pattern_id)
    problems = _case_problems(
        fixture,
        command,
        True,
        pid=pid,
        label=f"{danger}/{pattern_id}",
        prechecks=True,
    )
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("mode", ["wrapper_parent_with_child", "writer_child_under_benign_parent"])
def test_g3_junction_writer_propagates_to_child_or_is_found_under_benign_parent(
    shared_fixture, mode
):
    fixture = shared_fixture
    commands = _commands(fixture)
    if mode == "wrapper_parent_with_child":
        parent_pid, child_pid = 8701, 8702
        wrapper = (
            f'powershell -NoProfile -Comm "python \'{fixture.space_script}\' '
            f"tick --runtime-root '{fixture.spaced_junction}'\""
        )
        rows = [
            {"pid": parent_pid, "ppid": 1, "name": "powershell.exe", "command_line": wrapper},
            {"pid": child_pid, "ppid": parent_pid, "name": "node.exe", "command_line": "node helper.js"},
        ]
        expected_pids = {parent_pid, child_pid}
    else:
        parent_pid, child_pid = 8711, 8712
        rows = [
            {
                "pid": parent_pid,
                "ppid": 1,
                "name": "powershell.exe",
                "command_line": 'powershell -NoProfile -Command "Start-Sleep -Seconds 30"',
            },
            {"pid": child_pid, "ppid": parent_pid, "name": "python.exe", "command_line": commands["J"]},
        ]
        expected_pids = {child_pid}

    problems: list[str] = []
    writers = mrr.writer_process_candidates(
        rows, prod_root=fixture.repo, runtime_root=fixture.runtime
    )
    got = {item["pid"] for item in writers}
    if got != expected_pids:
        problems.append(
            f"writer_process_candidates expected {sorted(expected_pids)} got {sorted(got)}"
        )
    snapshot = mrr.build_process_snapshot(
        rows, prod_root=fixture.repo, runtime_root=fixture.runtime
    )
    got_snapshot = {item["pid"] for item in snapshot["writer_candidates"]}
    if got_snapshot != expected_pids:
        problems.append(
            f"build_process_snapshot expected {sorted(expected_pids)} got {sorted(got_snapshot)}"
        )
    for precheck_mode, extra in (
        ("default", {}),
        ("explicit", {"prod_root": fixture.repo, "runtime_root": fixture.runtime}),
    ):
        report = mrr.run_precheck(
            backup_dir=fixture.backup,
            task_collector=trr._fake_states,
            process_collector=lambda rows=rows: rows,
            **extra,
        )
        failures = {item["name"] for item in report["failures"]}
        pids = {
            item["pid"]
            for item in report["observations"]["processes"]["writer_candidates"]
        }
        if report["ok"] is not False or "no_writer_process" not in failures or pids != expected_pids:
            problems.append(
                f"{precheck_mode} precheck expected block pids={sorted(expected_pids)}: "
                f"ok={report['ok']!r} failures={sorted(failures)!r} pids={sorted(pids)!r}"
            )
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------------------
# Same-class controlled entries with a real write-target path argument.
# ---------------------------------------------------------------------------
def _controlled_entry_variant(
    fixture: SimpleNamespace, variant: str
) -> tuple[str, bool]:
    zeros = "0" * 64
    ext_output = fixture.ext / "approve-output"

    def approve(output_dir: Path | str, *, readonly_prod_inputs: bool = False) -> str:
        if readonly_prod_inputs:
            input_xlsx = fixture.repo / "data" / "input.xlsx"
            curl_file = fixture.repo / "data" / "latest_saas.curl"
        else:
            input_xlsx = fixture.ext / "input.xlsx"
            curl_file = fixture.ext / "input.curl"
        return (
            f'python "{fixture.ext_approve}" --execute '
            f'--input-xlsx "{input_xlsx}" --curl-file "{curl_file}" '
            f'--expected-count 1 --expected-sha256 {zeros} '
            f'--output-dir "{output_dir}"'
        )

    def reject(output_dir: Path | str) -> str:
        return (
            f'python "{fixture.ext_reject}" --execute '
            f'--input-xlsx "{fixture.ext / "input.xlsx"}" '
            f'--curl-file "{fixture.ext / "input.curl"}" '
            f'--expected-count 1 --expected-sha256 {zeros} '
            f'--output-dir "{output_dir}"'
        )

    if variant == "customer_runtime_external_allow":
        return (
            f'python "{fixture.ext_customer}" --runtime-root "{fixture.ext_runtime}"',
            False,
        )
    if variant == "customer_runtime_physical_block":
        return (
            f'python "{fixture.ext_customer}" --runtime-root "{fixture.runtime}"',
            True,
        )
    if variant == "customer_runtime_junction_block":
        return (
            f'python "{fixture.ext_customer}" --runtime-root "{fixture.junction}"',
            True,
        )
    if variant == "approve_output_external_allow":
        return approve(ext_output), False
    if variant == "approve_output_physical_block":
        return approve(fixture.runtime / "approve-output"), True
    if variant == "approve_output_junction_block":
        return approve(fixture.junction / "approve-output"), True
    if variant == "approve_readonly_inputs_prod_external_output_allow":
        return approve(ext_output, readonly_prod_inputs=True), False
    if variant == "reject_output_junction_block":
        return reject(fixture.junction / "reject-output"), True
    raise AssertionError(f"unknown controlled-entry variant {variant!r}")


_CONTROLLED_ENTRY_VARIANTS = (
    "customer_runtime_external_allow",
    "customer_runtime_physical_block",
    "customer_runtime_junction_block",
    "approve_output_external_allow",
    "approve_output_physical_block",
    "approve_output_junction_block",
    "approve_readonly_inputs_prod_external_output_allow",
    "reject_output_junction_block",
)


@pytest.mark.parametrize("variant", _CONTROLLED_ENTRY_VARIANTS)
def test_g3_g4_same_class_controlled_entries_bind_real_write_targets(
    shared_fixture, variant
):
    fixture = shared_fixture
    command, expected_block = _controlled_entry_variant(fixture, variant)
    problems = _case_problems(
        fixture,
        command,
        expected_block,
        pid=8800 + _CONTROLLED_ENTRY_VARIANTS.index(variant),
        label=variant,
        prechecks=True,
    )
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------------------
# Execution side-effect guards: initial precheck and final full recheck.
# ---------------------------------------------------------------------------
def _execute_with_writer_observation(
    fixture: SimpleNamespace,
    monkeypatch,
    *,
    writer_kind: str,
    phase: str,
) -> tuple[dict, list[tuple], list[tuple], str, str, bool, bool]:
    task_rows = trr._dashboard_restart_rows(fixture.repo)
    blocked_rows = _synthetic_rows(_commands(fixture)[writer_kind], 8910)
    calls = {"n": 0}

    def collector():
        calls["n"] += 1
        if phase == "initial":
            return blocked_rows
        return [] if calls["n"] == 1 else blocked_rows

    resets = trr._count_reset_calls(monkeypatch)
    restarted: list[tuple] = []
    monkeypatch.setattr(
        mrr,
        "_restart_task_and_probe",
        lambda *args, **kwargs: restarted.append((args, kwargs)) or {"restarted": True},
    )
    live_db = fixture.runtime / trr.BUSINESS_DATE / "state.sqlite3"
    db_before = trr._sha(live_db)
    head_before = trr._git(fixture.repo, "rev-parse", "HEAD").stdout.strip()
    record = mrr.execute_rollback(
        backup_dir=fixture.backup,
        prod_root=fixture.repo,
        task_collector=lambda: task_rows,
        process_collector=collector,
        restart_dashboard_task="CNNC-Dashboard-ReadOnly",
    )
    head_after = trr._git(fixture.repo, "rev-parse", "HEAD").stdout.strip()
    db_after = trr._sha(live_db)
    rollback_json_exists = (fixture.backup / "ROLLBACK_EXECUTED.json").exists()
    assert calls["n"] >= (1 if phase == "initial" else 2)
    return (
        record,
        resets,
        restarted,
        head_before,
        head_after,
        db_after == db_before,
        rollback_json_exists,
    )


def _execution_side_effect_problems(
    fixture: SimpleNamespace,
    record: dict,
    resets: list[tuple],
    restarted: list[tuple],
    head_before: str,
    head_after: str,
    db_unchanged: bool,
    rollback_json_exists: bool,
    *,
    writer_kind: str,
    phase: str,
) -> list[str]:
    problems: list[str] = []
    if phase == "initial":
        precheck = record.get("precheck") or {}
        failed = {item["name"] for item in precheck.get("failures", [])}
        if precheck.get("ok") is not False or "no_writer_process" not in failed:
            problems.append(
                f"initial precheck must fail closed for {writer_kind}: "
                f"precheck_ok={precheck.get('ok')!r} failures={sorted(failed)!r}"
            )
    else:
        precheck = record.get("precheck") or {}
        final = record.get("final_precondition_recheck") or {}
        final_failed = {item["name"] for item in final.get("failures", [])}
        if precheck.get("ok") is not True:
            problems.append(
                f"first precheck must pass before the final-recheck case {writer_kind}: "
                f"precheck_ok={precheck.get('ok')!r} failures={precheck.get('failures')!r}"
            )
        if final.get("ok") is not False or "no_writer_process" not in final_failed:
            problems.append(
                f"final precheck must discover {writer_kind}: "
                f"final_ok={final.get('ok')!r} failures={sorted(final_failed)!r}"
            )
        if "no_writer_process" not in set(record.get("failed_preconditions") or []):
            problems.append(
                f"final failure must expose no_writer_process for {writer_kind}: "
                f"failed_preconditions={record.get('failed_preconditions')!r}"
            )
        if record.get("error_code") != "PRECONDITION_CHANGED_BEFORE_RESET":
            problems.append(
                f"final refusal error_code for {writer_kind}="
                f"{record.get('error_code')!r}"
            )
    if record.get("ok") is not False:
        problems.append(f"record.ok={record.get('ok')!r}, expected False")
    if record.get("executed") is not False:
        problems.append(f"record.executed={record.get('executed')!r}, expected False")
    if record.get("verdict") != "REFUSED":
        problems.append(f"record.verdict={record.get('verdict')!r}, expected REFUSED")
    if resets:
        problems.append(f"git reset calls={resets!r}, expected []")
    if restarted:
        problems.append(f"restart callback calls={len(restarted)}, expected 0")
    if record.get("task_stop_count") != 0 or record.get("task_start_count") != 0:
        problems.append(
            f"task counts stop={record.get('task_stop_count')!r} "
            f"start={record.get('task_start_count')!r}, expected both 0"
        )
    if head_after != head_before or head_after != fixture.deployed:
        problems.append(
            f"HEAD changed: before={head_before!r} after={head_after!r} "
            f"deployed={fixture.deployed!r}"
        )
    if not db_unchanged:
        problems.append("live DB bytes changed")
    if rollback_json_exists:
        problems.append("ROLLBACK_EXECUTED.json unexpectedly exists after refusal")
    return problems


@pytest.mark.parametrize("writer_kind", ["D", "J", "U"])
def test_g3_g4_writer_present_at_initial_precheck_refuses_execute_with_zero_side_effects(
    fresh_fixture, monkeypatch, writer_kind
):
    fixture = fresh_fixture
    record, resets, restarted, head_before, head_after, db_unchanged, rollback_json_exists = (
        _execute_with_writer_observation(
            fixture, monkeypatch, writer_kind=writer_kind, phase="initial"
        )
    )
    problems = _execution_side_effect_problems(
        fixture,
        record,
        resets,
        restarted,
        head_before,
        head_after,
        db_unchanged,
        rollback_json_exists,
        writer_kind=writer_kind,
        phase="initial",
    )
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("writer_kind", ["D", "J", "U"])
def test_g3_g4_writer_found_at_final_recheck_refuses_before_reset_tasks_or_db_change(
    fresh_fixture, monkeypatch, writer_kind
):
    fixture = fresh_fixture
    record, resets, restarted, head_before, head_after, db_unchanged, rollback_json_exists = (
        _execute_with_writer_observation(
            fixture, monkeypatch, writer_kind=writer_kind, phase="final"
        )
    )
    problems = _execution_side_effect_problems(
        fixture,
        record,
        resets,
        restarted,
        head_before,
        head_after,
        db_unchanged,
        rollback_json_exists,
        writer_kind=writer_kind,
        phase="final",
    )
    assert problems == [], "\n".join(problems)
