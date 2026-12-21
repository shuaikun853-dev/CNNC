#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CNNC release backup, code-only rollback precheck, rollback and rehearsal.

This tool was added for the 2026-12-18 final-fix release after the previous
release's ROLLBACK.py was found to require the wrong current HEAD (it checked
``current == 2ada5e2`` while production had already moved on to ``066c40d``).

Operator runbook: ``docs/runbooks/RELEASE_ROLLBACK.md``.

Safety contract
---------------
* Rollback is **code-only** (``git reset --keep <rollback_target_sha>``).  Git
  itself keeps uncommitted tracked changes on paths unchanged by the rollback
  (including production's tracked ``.pyc`` files); if a local changed path
  overlaps the rollback scope the command refuses before moving HEAD.  Before
  and after SHA-256 fingerprints prove preservation.  It NEVER restores /
  overwrites a SQLite database and NEVER replays remote writes.  The database
  snapshot taken here is evidence only.
* The strict HEAD guard is mandatory: precheck and execute refuse unless the
  current production HEAD equals the ``deployed_sha`` recorded in the release
  manifest (which is the final merge commit).  There is no bypass flag.
* ``precheck`` is read-only: it writes nothing to the production repo, the
  runtime directory, the backup directory or scheduled tasks.  Machine-readable
  JSON goes to stdout; the human summary goes to stderr.
* ``rehearsal`` runs only in an isolated work directory on E: using exported
  code snapshots and a copy of the database, with a network / writable-SQLite
  guard installed for the old-code reads.
* Backup output directories must be on E: (project rule: ZCode never writes C:).
* Secrets are never copied or logged: ``data/model.env``, ``data/*.env``,
  ``data/*.curl``, auth state/ledger and similar files are SHA-256 fingerprinted
  only; credential-bearing process command lines are omitted (or fully redacted).

Subcommands::

    backup     create a full release backup + RELEASE_MANIFEST.json
    precheck   read-only verification of backup + live preconditions
    rollback   dry-run check, or --execute the code-only worktree rollback
    rehearsal  isolated "old code reads candidate DB" verification on E:

Exit codes: 0 = success / PASS, 2 = refused / failed precondition, 1 = error.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

TOOL_NAME = "scripts/manage_release_rollback.py"
TOOL_VERSION = "1.0.0"
MANIFEST_NAME = "RELEASE_MANIFEST.json"
MANIFEST_SHA_NAME = "RELEASE_MANIFEST.sha256"
MANIFEST_SCHEMA_VERSION = 1

DEFAULT_PROD_ROOT = Path(r"E:\.A中核运维\cnnc-prod-runtime")
DEFAULT_TMP_PARENT = Path(r"E:\_zcode_tmp\cnnc-final-fix-20261218")
DEFAULT_BRANCH = "fix/cnnc-new-portal-auth-20261207"
RELEASE_LABEL = "cnnc-final-fix-20261218"

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Tracked files matching these patterns are volatile interpreter/test noise and
# are tolerated when they change after a backup (for example a tracked .pyc
# rewritten by simply running the application).
_NOISE_SUFFIXES = (".pyc", ".pyo")
_NOISE_PARTS = ("__pycache__", ".pytest_cache")

# Runtime lock files under runtime/incremental_price_audit.  All of these are
# writers (or per-run serialization) for code covered by this release.
_LOCK_GLOBS = ("*.lock", "_locks/*.lock")

# Writer entry points whose processes must not overlap a code rollback.
_WRITER_SCRIPT_RE = re.compile(
    r"(?<!test_)(?:incremental_price_audit\.py"
    r"|run_incremental_price_audit_scheduled"
    r"|run_customer_prewarm_(?:dispatch|scan|local)_scheduled"
    r"|customer_prewarm_(?:dispatch|scan|local)\.py"
    r"|staples_prewarm_run\.py"
    r"|run_cnnc_curl_refresh_scheduled"
    r"|cnnc_auth_refresh\.py"
    r"|process_monitor_no_push_zhaoshang\.py"
    r"|push_saas_commodity_price\.py"
    r"|saas_push_failure_lab\.py"
    r"|audit_saas_excel_file\.py)",
    re.IGNORECASE,
)
_NON_WRITER_PROCESS_RE = re.compile(
    # Only precise read-only tool invocations and this audit tool itself.  Do
    # NOT exclude generic "pytest": a pytest temp path such as "pytest-of-..."
    # can legitimately belong to a writer-like process and must stay visible.
    r"(?:dashboard_service_guard\.py\s+(?:serve|watchdog)\b|manage_release_rollback\.py\b)",
    re.IGNORECASE,
)

# Scheduled tasks that are read-only (or proxy plumbing) and may keep running
# while the code is rolled back.  Every other CNNC-* task in state "Running"
# (or "Queued") blocks the precheck.
_READ_ONLY_RUNNING_TASKS = frozenset(
    {
        "CNNC-Dashboard-ReadOnly",
        "CNNC-Dashboard-HealthCheck",
        "CNNC-KeepProxyBypass",
    }
)

_CONFIG_COPY_EXACT = (
    ".env.example",
    "requirements.txt",
    ".github/constraints-ci.txt",
    ".github/workflows/critical-safety-tests.yml",
)
_CONFIG_FINGERPRINT_ONLY_EXACT = (
    ".env",
    "data/model.env",
    "data/auth_state.json",
    "data/cnnc_auth_state.json",
    "data/cnnc_auth_storage_state.json",
    "data/cnnc_login_credentials.json",
    "data/CNNC_DIAG_DB.env",
    "data/ZHAOSHANG_DB.env",
    "data/cnnc_auth_ledger.jsonl",
)
_CONFIG_FINGERPRINT_ONLY_GLOBS = ("data/*.curl", "data/*.env")
_CONFIG_COPY_MAX_BYTES = 5 * 1024 * 1024

# Artifact paths that must be present in a release backup.
_REQUIRED_ARTIFACT_PATHS = (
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
)
_REQUIRED_TASK_XML_GLOB = "task-xml/*.xml"

# Files written into a backup directory after the manifest (rollback evidence,
# operator reports) are tolerated and never treated as tampering.
_ALLOWED_EXTRA_ROOT_PATTERNS = (
    re.compile(r"^ROLLBACK_EXECUTED.*\.json$"),
    re.compile(r"^ROLLBACK_REFUSED.*\.json$"),
    re.compile(r"^PRECHECK.*\.json$"),
    re.compile(r"^rehearsal-report\.json$"),
)

class RollbackRefusal(RuntimeError):
    """A precondition failed; the operation must not proceed."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class RollbackError(RuntimeError):
    """An unexpected tool/runtime failure occurred."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _now_local() -> datetime:
    return datetime.now().astimezone()


def _fmt_local(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _fmt_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sha256_opt(path: Path) -> str | None:
    return sha256_file(path) if Path(path).is_file() else None


def _write_json(path: Path, payload: Any) -> None:
    Path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _run(
    args: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess:
    """Run a command and capture bytes (never inherits the parent's stdout)."""
    return subprocess.run(
        list(args),
        cwd=str(cwd) if cwd else None,
        env=dict(env) if env is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def _decode(payload: bytes) -> str:
    return payload.decode("utf-8", "replace")


_SECRET_HEADER_KEYWORDS = (
    "proxy-authorization",
    "authorization",
    "set-cookie",
    "cookie",
    "x-api-key",
    "x-auth-token",
    "x-access-token",
    "api-key",
)
_SECRET_PARAM_KEYWORDS = (
    "access[_-]?token",
    "refresh[_-]?token",
    "id[_-]?token",
    "api[_-]?key",
    "apikey",
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "signature",
    "sig",
    "sessionid",
    "session",
    "auth",
    "authorization",
    "cookie",
)
_SECRET_HEADER_KEY = r"\b(?:" + "|".join(_SECRET_HEADER_KEYWORDS) + r")\b\s*[:=]\s*"
_SECRET_PARAM_KEY = r"(?:(?:[?&])|\b)(?:" + "|".join(_SECRET_PARAM_KEYWORDS) + r")\s*[=:]\s*"
_SECRET_HEADER_QUOTED_RE = re.compile(r"(?i)(" + _SECRET_HEADER_KEY + r")([\"'])(.*?)\2")
_SECRET_HEADER_LINE_RE = re.compile(r"(?i)(" + _SECRET_HEADER_KEY + r")[^\r\n]*")
_SECRET_PARAM_QUOTED_RE = re.compile(r"(?i)(" + _SECRET_PARAM_KEY + r")([\"'])(.*?)\2")
_SECRET_PARAM_VALUE_RE = re.compile(r"(?i)(" + _SECRET_PARAM_KEY + r")([^\s&;\"'<>]+)")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+(?!<redacted>)[A-Za-z0-9._~+/=-]{3,}")
_URL_USERINFO_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_COOKIE_OPTION_RE = re.compile(r"(?i)(--cookie\s+)([\"'])(.*?)\2")
_COOKIE_OPTION_BARE_RE = re.compile(r"(?i)(--cookie\s+)([^\s\"']+)")
_USER_OPTION_RE = re.compile(r"(?i)((?:^|\s)(?:-u|--user)\s+)([\"']?)([^\"'\s]+)\2")


def _redact(text: str) -> str:
    """Remove credential values, including the whole header/query value.

    ``Authorization: Basic <b64>`` / ``Cookie: a=1; session=...`` must not leave
    their remainder behind: a header keyword redacts to end-of-line.  Secret
    query parameters, URL userinfo, Bearer/Basic tokens and ``--cookie`` /
    ``-u user:pass`` values are redacted as backstops.
    """
    value = str(text)

    def _quoted_header(match: re.Match[str]) -> str:
        return f"{match.group(1)}{match.group(2)}<redacted>{match.group(2)}"

    value = _SECRET_HEADER_QUOTED_RE.sub(_quoted_header, value)
    # Backstop: header keyword -> entire remainder of the line is removed.
    value = _SECRET_HEADER_LINE_RE.sub(r"\1<redacted>", value)
    value = _SECRET_PARAM_QUOTED_RE.sub(_quoted_header, value)
    value = _SECRET_PARAM_VALUE_RE.sub(r"\1<redacted>", value)
    value = _BEARER_RE.sub(r"\1 <redacted>", value)
    value = _URL_USERINFO_RE.sub(r"\1<redacted>@", value)
    value = _COOKIE_OPTION_RE.sub(_quoted_header, value)
    value = _COOKIE_OPTION_BARE_RE.sub(r"\1<redacted>", value)
    value = _USER_OPTION_RE.sub(r"\1<redacted>", value)
    return value


def _has_credential_material(text: str) -> bool:
    """True when a command line may carry a credential value."""
    value = str(text or "")
    if not value:
        return False
    if _SECRET_HEADER_LINE_RE.search(value):
        return True
    if _BEARER_RE.search(value):
        return True
    if _SECRET_PARAM_VALUE_RE.search(value):
        return True
    if _URL_USERINFO_RE.search(value):
        return True
    if re.search(r"(?i)(?:^|\s)(?:-u|--user|--cookie)\s+\S+", value):
        return True
    if re.search(r"(?i)-----(?:BEGIN|END) [A-Z ]*PRIVATE KEY-----", value):
        return True
    return False


def _safe_process_command(command_line: str) -> dict[str, Any]:
    """Persist either a fully redacted command line, or only a safe marker."""
    raw = str(command_line or "")
    result: dict[str, Any] = {
        "command_line": "",
        "credential_bearing": False,
        "command_line_sha256": None,
    }
    if not raw:
        return result
    result["command_line_sha256"] = _sha256_bytes(raw.encode("utf-8", "replace"))
    if _has_credential_material(raw):
        result["credential_bearing"] = True
        result["command_line"] = "<omitted: credential-bearing command line>"
    else:
        result["command_line"] = _redact(raw)[:1000]
    return result


def _row_command_line(row: Mapping[str, Any]) -> str:
    internal = row.get("_raw_command_line")
    if isinstance(internal, str):
        return internal
    return str(row.get("command_line") or "")


def _public_process_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pid": row.get("pid"),
        "ppid": row.get("ppid"),
        "name": row.get("name"),
        "creation_date": row.get("creation_date"),
        **_safe_process_command(_row_command_line(row)),
    }


def _is_secret_path(path_value: str) -> bool:
    """Paths that may hold credentials must never be copied into a backup."""
    path = Path(path_value)
    name = path.name.lower()
    if name == ".env.example":
        return False
    if name == ".env" or name.startswith(".env."):
        return True
    if path.suffix.lower() in {".env", ".curl", ".har", ".pem", ".key"}:
        return True
    if any(token in name for token in ("auth_state", "credential", "ledger", "token", "secret", "cookie")):
        return True
    return False


def _require_e_drive(path: Path, label: str) -> None:
    """Enforce the project's hard rule: ZCode writes only to E:."""
    if os.name == "nt" and path.drive.upper() != "E:":
        raise RollbackRefusal(
            "OUTPUT_NOT_ON_E_DRIVE",
            f"{label} must be on E: (got {path}); ZCode is forbidden from writing C:",
            path=str(path),
        )


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _safe_relative(path_value: str) -> Path:
    """Validate a manifest artifact / sqlite path as a safe relative path."""
    raw = str(path_value)
    if not raw or raw != raw.strip():
        raise ValueError(f"invalid relative path: {path_value!r}")
    candidate = Path(raw)
    if candidate.is_absolute() or candidate.drive or ".." in candidate.parts:
        raise ValueError(f"unsafe relative path: {path_value!r}")
    return candidate


def _is_noise(path_value: str) -> bool:
    path = Path(path_value)
    if path.suffix.lower() in _NOISE_SUFFIXES:
        return True
    return any(part in _NOISE_PARTS for part in path.parts)


def _env_with_utf8(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, name: str, ok: bool, detail: Any = "") -> bool:
        self.items.append({"name": name, "ok": bool(ok), "detail": str(detail)[:2000]})
        return bool(ok)

    def extend(self, other: "Checks") -> None:
        self.items.extend(other.items)

    @property
    def ok(self) -> bool:
        return bool(self.items) and all(item["ok"] for item in self.items)

    def failures(self) -> list[dict[str, Any]]:
        return [item for item in self.items if not item["ok"]]


# ---------------------------------------------------------------------------
# Git helpers (all read-only git calls use --no-optional-locks)
# ---------------------------------------------------------------------------
def _git(repo: Path, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return _run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        timeout=timeout,
        env=_env_with_utf8({"GIT_TERMINAL_PROMPT": "0"}),
    )


def _git_text(repo: Path, *args: str) -> str:
    proc = _git(repo, *args)
    if proc.returncode != 0:
        raise RollbackError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {_decode(proc.stderr)[-500:]}"
        )
    return _decode(proc.stdout).strip()


def _resolve_commit(repo: Path, ref: str) -> str | None:
    if not ref or ref.startswith("-"):
        return None
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if proc.returncode != 0:
        return None
    value = _decode(proc.stdout).strip()
    return value if _SHA40_RE.match(value) else None


def _commit_subject(repo: Path, sha: str) -> str:
    proc = _git(repo, "log", "-1", "--format=%s", sha)
    return _decode(proc.stdout).strip() if proc.returncode == 0 else ""


def _tree_of(repo: Path, sha: str) -> str:
    return _git_text(repo, "rev-parse", f"{sha}^{{tree}}")


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool | None:
    proc = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _parse_status_z(raw: bytes) -> list[dict[str, str]]:
    """Parse ``git status --porcelain=v1 -z --untracked-files=all``."""
    text = _decode(raw)
    tokens = text.split("\0")
    entries: list[dict[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token:
            index += 1
            continue
        if len(token) < 4 or token[2] != " ":
            raise RollbackError(f"unexpected git status entry: {token!r}")
        code, path = token[:2], token[3:]
        entry: dict[str, str] = {"code": code, "path": path}
        if code[0] in "RC" or code[1] in "RC":
            if index + 1 < len(tokens) and tokens[index + 1]:
                entry["orig_path"] = tokens[index + 1]
                index += 1
        entries.append(entry)
        index += 1
    return entries


def _status_entries(repo: Path) -> list[dict[str, str]]:
    proc = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if proc.returncode != 0:
        raise RollbackError(f"git status failed: {_decode(proc.stderr)[-500:]}")
    return _parse_status_z(proc.stdout)


def _modified_entries(entries: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    return [entry for entry in entries if entry["code"] != "??"]


def _untracked_entries(entries: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    return [entry for entry in entries if entry["code"] == "??"]


def _repo_toplevel(repo: Path) -> Path | None:
    proc = _git(repo, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        return None
    value = _decode(proc.stdout).strip()
    return Path(value).resolve() if value else None


def _require_repo_root(repo: Path) -> Path:
    repo = Path(repo).resolve()
    top = _repo_toplevel(repo)
    if top is None:
        raise RollbackRefusal(
            "PROD_ROOT_NOT_A_GIT_REPO", f"not a git worktree: {repo}", prod_root=str(repo)
        )
    if top != repo:
        raise RollbackRefusal(
            "PROD_ROOT_NOT_GIT_TOPLEVEL",
            f"prod root must be the git worktree root ({top})",
            prod_root=str(repo),
            toplevel=str(top),
        )
    return repo


# ---------------------------------------------------------------------------
# Lock probing (read-only; mirrors app.services.daily_audit_store.ProcessLock)
# ---------------------------------------------------------------------------
def _probe_lock_file(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"path": str(path), "active": False, "exists": path.is_file()}
    if not result["exists"]:
        return result
    try:
        handle = path.open("r+b")
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover - production target is Windows
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            result["active"] = True
    finally:
        handle.close()
    if result["active"]:
        owner_path = path.with_name(f"{path.name}.owner.json")
        try:
            owner = json.loads(owner_path.read_text(encoding="utf-8"))
            if isinstance(owner, dict):
                result["owner"] = {
                    key: _redact(owner[key]) if isinstance(owner[key], str) else owner[key]
                    for key in ("business_date", "pid", "command", "started_at", "invocation")
                    if owner.get(key) not in (None, "")
                }
        except (OSError, ValueError, TypeError):
            pass
    return result


def _lock_candidates(runtime_root: Path) -> list[Path]:
    if not runtime_root.is_dir():
        return []
    found: dict[str, Path] = {}
    for pattern in _LOCK_GLOBS:
        for path in runtime_root.glob(pattern):
            if path.is_file():
                found[str(path).lower()] = path
    for date_dir in runtime_root.iterdir():
        if date_dir.is_dir() and _DATE_RE.match(date_dir.name):
            for path in date_dir.glob("*.lock"):
                if path.is_file():
                    found[str(path).lower()] = path
    return [found[key] for key in sorted(found)]


def probe_runtime_locks(runtime_root: Path) -> list[dict[str, Any]]:
    """Probe every writer lock under the incremental-audit runtime root."""
    return [_probe_lock_file(path) for path in _lock_candidates(Path(runtime_root))]


# ---------------------------------------------------------------------------
# Scheduled task and process snapshots (read-only PowerShell probes)
# ---------------------------------------------------------------------------
def _powershell_exe() -> str:
    return shutil.which("pwsh") or shutil.which("powershell.exe") or "powershell.exe"


_PS_PREFIX = (
    "$ErrorActionPreference='Stop';"
    "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
    "$OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
)

_PS_TASKS_WITH_XML = _PS_PREFIX + """
$tasks = @(Get-ScheduledTask | Where-Object { $_.TaskName -like 'CNNC-*' } | Sort-Object TaskName,TaskPath);
$rows = @();
foreach ($task in $tasks) {
  $xml = $null; $err = $null;
  try { $xml = Export-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath } catch { $err = $_.Exception.Message };
  $rows += [pscustomobject]@{ TaskName=[string]$task.TaskName; TaskPath=[string]$task.TaskPath; State=[string]$task.State; Xml=$xml; ExportError=$err };
};
ConvertTo-Json -InputObject @($rows) -Depth 6 -Compress
"""

_PS_TASK_STATES = _PS_PREFIX + """
$tasks = @(Get-ScheduledTask | Where-Object { $_.TaskName -like 'CNNC-*' } | Sort-Object TaskName,TaskPath);
$rows = @();
foreach ($task in $tasks) {
  $rows += [pscustomobject]@{ TaskName=[string]$task.TaskName; TaskPath=[string]$task.TaskPath; State=[string]$task.State };
};
ConvertTo-Json -InputObject @($rows) -Depth 4 -Compress
"""

_PS_PROCESSES = _PS_PREFIX + """
$rows = @(Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CreationDate,CommandLine);
ConvertTo-Json -InputObject @($rows) -Depth 3 -Compress
"""


def _run_ps_json(script: str, *, timeout: float = 120.0) -> Any:
    proc = _run(
        [
            _powershell_exe(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RollbackError(
            f"PowerShell probe failed (rc={proc.returncode}): {_decode(proc.stderr)[-800:]}"
        )
    text = _decode(proc.stdout).lstrip("\ufeff").strip()
    if not text:
        return []
    return json.loads(text)


def _normalise_task_rows(rows: Any) -> list[dict[str, Any]]:
    if isinstance(rows, Mapping):
        rows = [rows]
    result: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        result.append(
            {
                "task_name": str(row.get("TaskName") or ""),
                "task_path": str(row.get("TaskPath") or ""),
                "state": str(row.get("State") or ""),
                "xml": row.get("Xml"),
                "export_error": row.get("ExportError"),
            }
        )
    return result


def collect_scheduled_tasks_with_xml(*, timeout: float = 120.0) -> list[dict[str, Any]]:
    return _normalise_task_rows(_run_ps_json(_PS_TASKS_WITH_XML, timeout=timeout))


def collect_scheduled_task_states(*, timeout: float = 60.0) -> list[dict[str, Any]]:
    return _normalise_task_rows(_run_ps_json(_PS_TASK_STATES, timeout=timeout))


def _normalise_process_rows(rows: Any) -> list[dict[str, Any]]:
    if isinstance(rows, Mapping):
        rows = [rows]
    result: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        pid = row.get("ProcessId", row.get("pid"))
        ppid = row.get("ParentProcessId", row.get("ppid"))
        try:
            pid = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            pid = None
        try:
            ppid = int(ppid) if ppid is not None else None
        except (TypeError, ValueError):
            ppid = None
        raw_command = str(row.get("CommandLine", row.get("command_line")) or "")
        result.append(
            {
                "pid": pid,
                "ppid": ppid,
                "name": str(row.get("Name", row.get("name")) or ""),
                "creation_date": str(row.get("CreationDate", row.get("creation_date")) or ""),
                # ``_raw_command_line`` is used for matching only and is never
                # serialized; only the safe fields below are written out.
                "_raw_command_line": raw_command,
                **_safe_process_command(raw_command),
            }
        )
    return result


def collect_processes(*, timeout: float = 90.0) -> list[dict[str, Any]]:
    return _normalise_process_rows(_run_ps_json(_PS_PROCESSES, timeout=timeout))


def _ancestor_pids(rows: Sequence[Mapping[str, Any]], start_pid: int | None) -> set[int]:
    by_pid = {
        row.get("pid"): row.get("ppid")
        for row in rows
        if isinstance(row.get("pid"), int)
    }
    result: set[int] = set()
    current = start_pid
    while isinstance(current, int) and current not in result:
        result.add(current)
        current = by_pid.get(current)
        if not isinstance(current, int) or current <= 0:
            break
    return result


def _process_references_prod(command_line: str, prod_root: Path, runtime_root: Path) -> bool:
    low = command_line.lower()
    for candidate in (str(prod_root).lower(), str(runtime_root).lower()):
        if candidate and candidate in low:
            return True
    return False


def writer_process_candidates(
    rows: Sequence[Mapping[str, Any]],
    *,
    prod_root: Path,
    runtime_root: Path,
    exclude_pids: Iterable[int] = (),
) -> list[dict[str, Any]]:
    excluded = set(exclude_pids)
    excluded |= _ancestor_pids(rows, os.getpid())
    result: list[dict[str, Any]] = []
    for row in rows:
        pid = row.get("pid")
        if isinstance(pid, int) and pid in excluded:
            continue
        command_line = _row_command_line(row)
        if not command_line:
            continue
        if _NON_WRITER_PROCESS_RE.search(command_line):
            continue
        if not _WRITER_SCRIPT_RE.search(command_line):
            continue
        if not _process_references_prod(command_line, prod_root, runtime_root):
            continue
        result.append(
            {
                "pid": pid,
                "ppid": row.get("ppid"),
                "name": row.get("name"),
                **_safe_process_command(command_line),
            }
        )
    return result


def running_writer_tasks(tasks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for task in tasks:
        name = str(task.get("task_name") or task.get("TaskName") or "")
        state = str(task.get("state") or task.get("State") or "")
        if not name.startswith("CNNC-"):
            continue
        if state.lower() not in {"running", "queued"}:
            continue
        if name in _READ_ONLY_RUNNING_TASKS:
            continue
        result.append({"task_name": name, "state": state})
    return result


def build_process_snapshot(
    rows: Sequence[Mapping[str, Any]], *, prod_root: Path, runtime_root: Path, exclude_pids: Iterable[int] = ()
) -> dict[str, Any]:
    relevant: list[dict[str, Any]] = []
    for row in rows:
        command_line = _row_command_line(row)
        name = str(row.get("name") or "").lower()
        if _process_references_prod(command_line, prod_root, runtime_root):
            relevant.append(_public_process_row(row))
        elif "cnnc" in command_line.lower() and name.startswith("python"):
            relevant.append(_public_process_row(row))
        elif name.startswith("python") and re.search(
            r"incremental_price_audit|customer_prewarm|dashboard_service|staples_prewarm", command_line
        ):
            relevant.append(_public_process_row(row))
    writers = writer_process_candidates(
        rows, prod_root=prod_root, runtime_root=runtime_root, exclude_pids=exclude_pids
    )
    return {
        "collected_at": _fmt_local(_now_local()),
        "collector": "Get-CimInstance Win32_Process",
        "total_scanned": len(rows),
        "relevant_count": len(relevant),
        "processes": relevant,
        "writer_candidates": writers,
    }


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------
def _latest_state_db(
    runtime_root: Path, business_date: str | None = None
) -> tuple[str | None, Path | None]:
    """Return the newest business date directory that actually has state.sqlite3."""
    runtime_root = Path(runtime_root)
    if business_date:
        db = runtime_root / business_date / "state.sqlite3"
        return (business_date, db) if db.is_file() else (None, None)
    if not runtime_root.is_dir():
        return (None, None)
    candidates = sorted(
        (
            directory
            for directory in runtime_root.iterdir()
            if directory.is_dir()
            and _DATE_RE.match(directory.name)
            and (directory / "state.sqlite3").is_file()
        ),
        key=lambda item: item.name,
    )
    if not candidates:
        return (None, None)
    chosen = candidates[-1]
    return chosen.name, chosen / "state.sqlite3"


def _sqlite_readonly_uri(path: Path, *, immutable: bool = False) -> str:
    suffix = "&immutable=1" if immutable else ""
    return "file:" + Path(path).resolve().as_posix() + "?mode=ro" + suffix


def _schema_digest(connection: sqlite3.Connection) -> str:
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()
    payload = "\n".join("|".join("" if value is None else str(value) for value in row) for row in rows)
    return _sha256_bytes(payload.encode("utf-8"))


def _table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    tables = [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    counts: dict[str, int] = {}
    for name in tables:
        quoted = '"' + name.replace('"', '""') + '"'
        try:
            counts[name] = int(connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
        except sqlite3.Error:
            counts[name] = -1
    return counts


def _db_fingerprint(path: Path) -> dict[str, Any]:
    """Read-only fingerprint: main-file sha256, schema digest, table row counts."""
    digest = sha256_file(path)
    connection = sqlite3.connect(_sqlite_readonly_uri(path, immutable=True), uri=True, timeout=30)
    try:
        schema = _schema_digest(connection)
        counts = _table_counts(connection)
        quick = str(connection.execute("PRAGMA quick_check").fetchone()[0])
        journal = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        connection.close()
    return {
        "sha256": digest,
        "bytes": Path(path).stat().st_size,
        "schema_sha256": schema,
        "table_counts": counts,
        "quick_check": quick,
        "journal_mode": journal,
    }


def _normalise_sqlite_copy(path: Path) -> dict[str, Any]:
    """Checkpoint + switch a rehearsal copy to DELETE journal mode (single file)."""
    connection = sqlite3.connect(str(path), timeout=60)
    try:
        try:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.commit()
    finally:
        connection.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            if sidecar.stat().st_size == 0:
                sidecar.unlink()
            else:
                raise RollbackError(f"non-empty SQLite sidecar after normalisation: {sidecar}")
    return _db_fingerprint(path)


def _online_backup(source: Path, target: Path) -> dict[str, Any]:
    """Consistent SQLite snapshot via the online backup API, read-only on source."""
    source = Path(source)
    target = Path(target)
    if not source.is_file():
        raise RollbackError(f"source SQLite DB not found: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise RollbackError(f"refusing to overwrite existing backup DB: {target}")
    source_bytes = source.stat().st_size
    source_mtime = datetime.fromtimestamp(source.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    src = sqlite3.connect(_sqlite_readonly_uri(source), uri=True, timeout=60)
    dst = sqlite3.connect(str(target), timeout=60)
    try:
        src.backup(dst)
        src_journal = str(src.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        integrity = str(dst.execute("PRAGMA integrity_check").fetchone()[0])
        quick = str(dst.execute("PRAGMA quick_check").fetchone()[0])
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
        tables = [
            str(row[0])
            for row in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        latest_run = None
        if "daily_runs" in tables:
            columns = {str(row[1]) for row in dst.execute("PRAGMA table_info(daily_runs)")}
            wanted = [name for name in ("id", "business_date", "state", "frozen_snapshot_id") if name in columns]
            if "id" in columns:
                row = dst.execute(
                    f"SELECT {', '.join(wanted)} FROM daily_runs ORDER BY id DESC LIMIT 1"
                ).fetchone()
                latest_run = list(row) if row is not None else None
        schema_sha = _schema_digest(dst)
    finally:
        dst.close()
        src.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(target) + suffix)
        if sidecar.exists():
            if sidecar.stat().st_size == 0:
                sidecar.unlink()
            else:
                sidecar.unlink()
    sha = sha256_file(target)
    record = {
        "source_state_path": str(source),
        "backup_path": str(target),
        "backup_rel": "sqlite/state.sqlite3",
        "sha256": sha,
        "bytes": target.stat().st_size,
        "integrity_check": integrity,
        "quick_check": quick,
        "journal_mode": "delete",
        "source_journal_mode": src_journal,
        "source_bytes": source_bytes,
        "source_mtime": source_mtime,
        "tables": tables,
        "latest_run": latest_run,
        "schema_sha256": schema_sha,
        "backup_api": "sqlite3.Connection.backup (source opened mode=ro)",
        "created_at": _fmt_utc(_now_local()),
    }
    return record


# ---------------------------------------------------------------------------
# Config backup / fingerprints
# ---------------------------------------------------------------------------
def _config_candidates(prod_root: Path) -> tuple[list[str], list[str]]:
    """Return (files_to_copy, files_fingerprint_only) relative POSIX paths."""
    copy_rels: set[str] = set()
    fingerprint_only: set[str] = set()

    for rel in _CONFIG_COPY_EXACT:
        if (prod_root / rel).is_file():
            copy_rels.add(rel)

    config_dir = prod_root / "config"
    if config_dir.is_dir():
        for path in sorted(config_dir.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.stat().st_size > _CONFIG_COPY_MAX_BYTES:
                continue
            if _is_secret_path(path.relative_to(prod_root).as_posix()):
                continue
            copy_rels.add(path.relative_to(prod_root).as_posix())

    for rel in _CONFIG_FINGERPRINT_ONLY_EXACT:
        if (prod_root / rel).is_file():
            fingerprint_only.add(rel)
    for pattern in _CONFIG_FINGERPRINT_ONLY_GLOBS:
        for path in prod_root.glob(pattern):
            if path.is_file():
                fingerprint_only.add(path.relative_to(prod_root).as_posix())

    fingerprint_only -= copy_rels
    # Defense in depth: never copy anything that looks credential-bearing, even
    # if a new config file name was added to the copy allow-list.
    copy_rels = {rel for rel in copy_rels if not _is_secret_path(rel)}
    return sorted(copy_rels), sorted(fingerprint_only)


def _collect_config(
    prod_root: Path, backup_dir: Path
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    copy_rels, fingerprint_only = _config_candidates(prod_root)
    fingerprints: dict[str, dict[str, Any]] = {}
    copies: dict[str, str] = {}
    for rel in copy_rels:
        source = prod_root / rel
        target = backup_dir / "config" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        fingerprints[rel] = {
            "sha256": sha256_file(target),
            "bytes": target.stat().st_size,
            "backed_up": True,
            "copy_rel": f"config/{rel}",
        }
        copies[rel] = f"config/{rel}"
    for rel in fingerprint_only:
        source = prod_root / rel
        fingerprints[rel] = {
            "sha256": sha256_file(source),
            "bytes": source.stat().st_size,
            "backed_up": False,
        }
    payload = {
        "collected_at": _fmt_local(_now_local()),
        "note": "fingerprints only; no values are written to this file or logs",
        "fingerprints": fingerprints,
        "copies": copies,
        "fingerprint_only": fingerprint_only,
    }
    return payload, fingerprints


# ---------------------------------------------------------------------------
# Backup generation
# ---------------------------------------------------------------------------
def _artifact_role(rel_path: str) -> str:
    if rel_path == "sqlite/state.sqlite3":
        return "sqlite_database"
    if rel_path.startswith("sqlite/"):
        return "sqlite_metadata"
    if rel_path.startswith("task-xml/"):
        return "scheduled_task_xml"
    if rel_path == "scheduled-tasks.json":
        return "scheduled_task_state"
    if rel_path == "processes.json":
        return "process_snapshot"
    if rel_path == "config-fingerprints.json":
        return "config_fingerprints"
    if rel_path.startswith("config/"):
        return "config_backup"
    if rel_path.startswith("modified-working-files/"):
        return "modified_working_file"
    if rel_path.startswith("git-"):
        return "git_state"
    return "other"


def _describe_artifacts(backup_dir: Path) -> list[dict[str, Any]]:
    manifest_files = {MANIFEST_NAME, MANIFEST_SHA_NAME}
    artifacts: list[dict[str, Any]] = []
    for path in sorted(backup_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(backup_dir).as_posix()
        if rel in manifest_files:
            continue
        artifacts.append(
            {
                "path": rel,
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
                "role": _artifact_role(rel),
            }
        )
    return artifacts


def _safe_task_xml_name(name: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "task"
    candidate = f"{base}.xml"
    counter = 2
    while candidate.lower() in used:
        candidate = f"{base}_{counter}.xml"
        counter += 1
    used.add(candidate.lower())
    return candidate


def create_backup(
    *,
    prod_root: Path | str = DEFAULT_PROD_ROOT,
    expected_head: str,
    rollback_target_sha: str,
    branch: str,
    backup_dir: Path | str,
    business_date: str | None = None,
    runtime_root: Path | str | None = None,
    release: str = RELEASE_LABEL,
    task_collector: Callable[[], list[dict[str, Any]]] | None = None,
    process_collector: Callable[[], list[dict[str, Any]]] | None = None,
    enforce_e_drive: bool = True,
) -> dict[str, Any]:
    """Create a complete release backup and manifest.  Refuses on HEAD mismatch."""
    started = _now_local()
    prod = Path(prod_root).resolve()
    backup = Path(backup_dir).resolve()
    if enforce_e_drive:
        _require_e_drive(backup, "backup_dir")
    prod = _require_repo_root(prod)

    current = _resolve_commit(prod, "HEAD") or ""
    expected = _resolve_commit(prod, expected_head)
    if expected is None:
        raise RollbackRefusal(
            "EXPECTED_HEAD_UNRESOLVED",
            f"expected head is not a commit in the production repo: {expected_head}",
            expected_head=str(expected_head),
        )
    if current != expected:
        raise RollbackRefusal(
            "HEAD_MISMATCH",
            "refusing backup: current production HEAD differs from --expected-head",
            current_head=current,
            expected_head=expected,
        )

    branch_actual = _git_text(prod, "branch", "--show-current")
    if branch_actual != branch:
        raise RollbackRefusal(
            "BRANCH_MISMATCH",
            "refusing backup: current branch differs from --branch",
            current_branch=branch_actual,
            expected_branch=branch,
        )

    target = _resolve_commit(prod, rollback_target_sha)
    if target is None:
        raise RollbackRefusal(
            "ROLLBACK_TARGET_UNRESOLVED",
            f"rollback target is not a commit in the production repo: {rollback_target_sha}",
            rollback_target_sha=str(rollback_target_sha),
        )
    if target == expected:
        raise RollbackRefusal(
            "ROLLBACK_TARGET_EQUALS_DEPLOYED",
            "rollback target must differ from the deployed HEAD",
            rollback_target_sha=target,
            deployed_sha=expected,
        )
    ancestor = _is_ancestor(prod, target, expected)
    if ancestor is not True:
        raise RollbackRefusal(
            "ROLLBACK_TARGET_NOT_ANCESTOR",
            "rollback target must be an ancestor of the deployed HEAD",
            rollback_target_sha=target,
            deployed_sha=expected,
            is_ancestor=ancestor,
        )

    if backup.exists():
        raise RollbackRefusal(
            "BACKUP_DIR_EXISTS",
            "refusing to overwrite an existing backup directory",
            backup_dir=str(backup),
        )
    if _is_within(backup, prod):
        raise RollbackRefusal(
            "BACKUP_DIR_INSIDE_PROD",
            "backup directory must not be inside the production worktree",
            backup_dir=str(backup),
            prod_root=str(prod),
        )

    runtime = Path(runtime_root).resolve() if runtime_root else prod / "runtime" / "incremental_price_audit"
    state_date, state_db = _latest_state_db(runtime, business_date)
    if state_date is None or state_db is None:
        raise RollbackRefusal(
            "NO_STATE_DB",
            "no incremental-audit state.sqlite3 found for the requested business date",
            runtime_root=str(runtime),
            business_date=business_date,
        )

    target_tree = _tree_of(prod, target)
    deployed_tree = _tree_of(prod, expected)
    branch_now = _git_text(prod, "branch", "--show-current")
    status_text = _decode(_git(prod, "status", "--short").stdout)
    status_lines = status_text.splitlines()
    entries = _status_entries(prod)
    modified_entries = _modified_entries(entries)
    untracked_entries = _untracked_entries(entries)
    untracked = [entry["path"] for entry in untracked_entries]
    # Never persist the diff of a credential-bearing file.  Sensitive modified
    # paths are fingerprinted (not copied) and excluded from git-diff.patch.
    sensitive_modified = sorted(
        entry["path"] for entry in modified_entries if _is_secret_path(entry["path"])
    )
    diff_paths = [entry["path"] for entry in modified_entries if not _is_secret_path(entry["path"])]
    if modified_entries and not diff_paths:
        diff_bytes = b""
    elif diff_paths:
        diff_proc = _git(prod, "diff", "--binary", "HEAD", "--", *diff_paths)
        if diff_proc.returncode != 0:
            raise RollbackError(f"git diff failed: {_decode(diff_proc.stderr)[-500:]}")
        diff_bytes = diff_proc.stdout
    else:
        diff_proc = _git(prod, "diff", "--binary", "HEAD")
        if diff_proc.returncode != 0:
            raise RollbackError(f"git diff failed: {_decode(diff_proc.stderr)[-500:]}")
        diff_bytes = diff_proc.stdout
    git_log_text = _decode(_git(prod, "log", "-5", "--oneline", "--decorate").stdout)

    backup.mkdir(parents=True, exist_ok=False)
    try:
        # ---- git state ----------------------------------------------------
        (backup / "git-head.txt").write_text(expected + "\n", encoding="utf-8")
        (backup / "git-branch.txt").write_text(branch_now + "\n", encoding="utf-8")
        (backup / "git-status.txt").write_text(status_text, encoding="utf-8")
        (backup / "git-untracked.txt").write_text(
            "".join(f"{path}\n" for path in untracked), encoding="utf-8"
        )
        (backup / "git-log.txt").write_text(git_log_text, encoding="utf-8")
        (backup / "git-diff.patch").write_bytes(diff_bytes)

        # ---- modified working files (preserve before a reset can touch them)
        modified_record: dict[str, dict[str, Any]] = {}
        modified_root = backup / "modified-working-files"
        for entry in modified_entries:
            rel = entry["path"]
            code = entry["code"]
            source = prod / rel
            exists = source.is_file() and _is_within(source, prod)
            record: dict[str, Any] = {"code": code, "exists_at_backup": bool(exists)}
            if entry.get("orig_path"):
                record["orig_path"] = entry["orig_path"]
            if exists and _is_secret_path(rel):
                # Credential-bearing content is NEVER copied into the backup;
                # keep only a fingerprint so drift can still be detected.
                record["sha256"] = sha256_file(source)
                record["bytes"] = source.stat().st_size
                record["backed_up"] = False
                record["excluded_sensitive"] = True
            elif exists:
                target_file = modified_root / rel
                target_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target_file)
                record["sha256"] = sha256_file(target_file)
                record["bytes"] = target_file.stat().st_size
                record["backed_up"] = True
            else:
                record["backed_up"] = False
            modified_record[rel] = record

        # ---- config backups + fingerprints (no secret values in logs) -----
        config_payload, config_fingerprints = _collect_config(prod, backup)
        _write_json(backup / "config-fingerprints.json", config_payload)

        # ---- consistent SQLite snapshot -----------------------------------
        sqlite_dir = backup / "sqlite"
        sqlite_dir.mkdir(parents=True)
        sqlite_record = _online_backup(state_db, sqlite_dir / "state.sqlite3")
        sqlite_record["business_date"] = state_date
        _write_json(sqlite_dir / "manifest.json", sqlite_record)

        # ---- scheduled tasks snapshot -------------------------------------
        collect_tasks = task_collector or collect_scheduled_tasks_with_xml
        tasks = collect_tasks()
        if not tasks:
            raise RollbackError("scheduled task snapshot returned no CNNC-* tasks")
        task_dir = backup / "task-xml"
        task_dir.mkdir()
        used_names: set[str] = set()
        task_rows: list[dict[str, Any]] = []
        for task in tasks:
            name = str(task.get("task_name") or task.get("TaskName") or "")
            state = str(task.get("state") or task.get("State") or "")
            xml = task.get("xml", task.get("Xml"))
            error = task.get("export_error", task.get("ExportError"))
            if not xml:
                raise RollbackError(
                    f"scheduled task XML export missing for {name}: {error or 'empty export'}"
                )
            filename = _safe_task_xml_name(name, used_names)
            (task_dir / filename).write_text(str(xml).rstrip("\n") + "\n", encoding="utf-8")
            task_rows.append(
                {
                    "task_name": name,
                    "task_path": str(task.get("task_path") or task.get("TaskPath") or ""),
                    "state": state,
                    "xml_file": f"task-xml/{filename}",
                    "xml_sha256": sha256_file(task_dir / filename),
                }
            )
        scheduled_tasks_payload = {
            "collected_at": _fmt_local(_now_local()),
            "source": "Get-ScheduledTask / Export-ScheduledTask (read-only)",
            "count": len(task_rows),
            "tasks": task_rows,
            "states": {row["task_name"]: row["state"] for row in task_rows},
        }
        _write_json(backup / "scheduled-tasks.json", scheduled_tasks_payload)

        # ---- process snapshot ---------------------------------------------
        collect_procs = process_collector or collect_processes
        process_rows = collect_procs()
        process_payload = build_process_snapshot(
            process_rows, prod_root=prod, runtime_root=runtime
        )
        _write_json(backup / "processes.json", process_payload)

        # ---- manifest ------------------------------------------------------
        artifacts = _describe_artifacts(backup)
        manifest: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "tool": TOOL_NAME,
            "tool_version": TOOL_VERSION,
            "release": release,
            "created_at": _fmt_local(started),
            "created_at_utc": _fmt_utc(started),
            "prod_root": str(prod),
            "branch": branch_now,
            "deployed_sha": expected,
            "deployed_sha_requested": str(expected_head),
            "deployed_tree": deployed_tree,
            "deployed_subject": _commit_subject(prod, expected),
            "rollback_target_sha": target,
            "rollback_target_requested": str(rollback_target_sha),
            "rollback_target_tree": target_tree,
            "rollback_target_subject": _commit_subject(prod, target),
            "business_date": state_date,
            "runtime_root": str(runtime),
            "rollback_policy": {
                "code_only": True,
                "database_restore": "never",
                "remote_writes": "never",
                "head_guard": "strict_current_equals_deployed_sha",
                "reset_command": "git reset --keep <rollback_target_sha>",
                "deletes_untracked": False,
            },
            "git": {
                "head": expected,
                "branch": branch_now,
                "status_short": status_lines,
                "modified_tracked": modified_record,
                "untracked": untracked,
                "diff_sha256": _sha256_bytes(diff_bytes),
                "diff_bytes": len(diff_bytes),
                "diff_excluded_sensitive": sensitive_modified,
            },
            "config": {
                "fingerprints": config_fingerprints,
                "backed_up": sorted(config_payload["copies"].keys()),
                "fingerprint_only": config_payload["fingerprint_only"],
            },
            "tasks": {
                "count": len(task_rows),
                "states": {row["task_name"]: row["state"] for row in task_rows},
                "snapshot": "scheduled-tasks.json",
                "xml_dir": "task-xml",
            },
            "processes": {
                "count": len(process_rows),
                "snapshot": "processes.json",
                "writer_candidates": process_payload["writer_candidates"],
            },
            "sqlite": sqlite_record,
            "artifacts": artifacts,
        }
        _write_json(backup / MANIFEST_NAME, manifest)
        manifest_sha = sha256_file(backup / MANIFEST_NAME)
        (backup / MANIFEST_SHA_NAME).write_text(
            f"{manifest_sha}  {MANIFEST_NAME}\n", encoding="utf-8"
        )

        # ---- immediate self-verification (backup integrity only) ----------
        verified = verify_backup(backup)
        if not verified["ok"]:
            raise RollbackError(
                "backup self-verification failed: "
                + "; ".join(f"{item['name']}: {item['detail']}" for item in verified["failures"])
            )
        return {
            "manifest": manifest,
            "manifest_sha256": manifest_sha,
            "verification": verified,
        }
    except Exception as exc:
        try:
            (backup / "BACKUP_FAILED.txt").write_text(
                f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
            )
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Backup verification (no live/production access)
# ---------------------------------------------------------------------------
def _load_manifest(backup: Path) -> dict[str, Any]:
    path = backup / MANIFEST_NAME
    if not path.is_file():
        raise RollbackRefusal(
            "MANIFEST_MISSING", f"release manifest not found: {path}", backup_dir=str(backup)
        )
    try:
        manifest = _read_json(path)
    except (OSError, ValueError) as exc:
        raise RollbackRefusal(
            "MANIFEST_UNREADABLE", f"cannot parse {path}: {exc}", backup_dir=str(backup)
        ) from exc
    if not isinstance(manifest, dict):
        raise RollbackRefusal("MANIFEST_INVALID", "manifest root is not an object")
    return manifest


def _manifest_field_errors(manifest: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        errors.append(f"schema_version != {MANIFEST_SCHEMA_VERSION}")
    deployed = manifest.get("deployed_sha")
    target = manifest.get("rollback_target_sha")
    if not isinstance(deployed, str) or not _SHA40_RE.match(deployed):
        errors.append("deployed_sha is not a full 40-hex SHA")
    if not isinstance(target, str) or not _SHA40_RE.match(target):
        errors.append("rollback_target_sha is not a full 40-hex SHA")
    if isinstance(deployed, str) and deployed == target:
        errors.append("deployed_sha equals rollback_target_sha")
    tree = manifest.get("rollback_target_tree")
    if not isinstance(tree, str) or not _SHA40_RE.match(tree):
        errors.append("rollback_target_tree is not a full 40-hex SHA")
    if not isinstance(manifest.get("branch"), str) or not manifest.get("branch"):
        errors.append("branch is missing")
    for key in ("created_at", "created_at_utc", "prod_root", "business_date"):
        if not isinstance(manifest.get(key), str) or not manifest.get(key):
            errors.append(f"{key} is missing")
    policy = manifest.get("rollback_policy")
    if not isinstance(policy, Mapping):
        errors.append("rollback_policy is missing")
    else:
        if policy.get("code_only") is not True:
            errors.append("rollback_policy.code_only must be true")
        if policy.get("database_restore") != "never":
            errors.append("rollback_policy.database_restore must be 'never'")
        if policy.get("remote_writes") != "never":
            errors.append("rollback_policy.remote_writes must be 'never'")
    sqlite_meta = manifest.get("sqlite")
    if not isinstance(sqlite_meta, Mapping):
        errors.append("sqlite record is missing")
    else:
        for key in ("sha256", "bytes", "backup_rel", "integrity_check", "business_date"):
            if key not in sqlite_meta:
                errors.append(f"sqlite.{key} is missing")
        if not isinstance(sqlite_meta.get("sha256"), str) or not re.fullmatch(
            r"[0-9a-f]{64}", str(sqlite_meta.get("sha256"))
        ):
            errors.append("sqlite.sha256 is not 64-hex")
    if not isinstance(manifest.get("artifacts"), list) or not manifest.get("artifacts"):
        errors.append("artifacts is missing or empty")
    if not isinstance(manifest.get("git"), Mapping):
        errors.append("git record is missing")
    if not isinstance(manifest.get("config"), Mapping):
        errors.append("config record is missing")
    return errors


def verify_backup(backup_dir: Path | str) -> dict[str, Any]:
    """Verify manifest checksum, artifact hashes, SQLite backup and required files."""
    checks = Checks()
    warnings: list[str] = []
    backup = Path(backup_dir).resolve()
    observations: dict[str, Any] = {"backup_dir": str(backup)}
    checks.add("backup_dir_exists", backup.is_dir(), str(backup))
    if not backup.is_dir():
        return _backup_result(checks, warnings, observations, None, None)

    manifest_path = backup / MANIFEST_NAME
    checksum_path = backup / MANIFEST_SHA_NAME
    if not manifest_path.is_file():
        checks.add("manifest_present", False, f"missing {manifest_path}")
        return _backup_result(checks, warnings, observations, None, None)
    checks.add("manifest_present", True, str(manifest_path))

    manifest: dict[str, Any] | None = None
    try:
        manifest = _read_json(manifest_path)
        checks.add("manifest_readable", isinstance(manifest, dict), "JSON object")
    except (OSError, ValueError) as exc:
        checks.add("manifest_readable", False, f"{type(exc).__name__}: {exc}")
    if not isinstance(manifest, dict):
        return _backup_result(checks, warnings, observations, None, None)

    actual_manifest_sha = sha256_file(manifest_path)
    observations["manifest_sha256"] = actual_manifest_sha
    checksum_ok = False
    checksum_detail = "missing RELEASE_MANIFEST.sha256"
    if checksum_path.is_file():
        try:
            line = checksum_path.read_text(encoding="utf-8").strip().splitlines()[0]
            match = re.fullmatch(r"([0-9a-f]{64})\s+\*?RELEASE_MANIFEST\.json", line)
            if match is None:
                checksum_detail = "malformed checksum line"
            elif match.group(1) != actual_manifest_sha:
                checksum_detail = "manifest sha256 differs from RELEASE_MANIFEST.sha256"
            else:
                checksum_ok = True
                checksum_detail = "manifest sha256 matches"
        except (OSError, IndexError, ValueError) as exc:
            checksum_detail = f"cannot read checksum file: {exc}"
    checks.add("manifest_checksum", checksum_ok, checksum_detail)

    field_errors = _manifest_field_errors(manifest)
    checks.add("manifest_schema", not field_errors, "; ".join(field_errors) or "schema ok")
    policy = manifest.get("rollback_policy") if isinstance(manifest.get("rollback_policy"), Mapping) else {}
    checks.add(
        "policy_code_only",
        policy.get("code_only") is True and policy.get("database_restore") == "never" and policy.get("remote_writes") == "never",
        "code-only; database restore NEVER; remote writes NEVER",
    )

    # ---- artifacts --------------------------------------------------------
    artifacts = manifest.get("artifacts") if isinstance(manifest.get("artifacts"), list) else []
    artifact_paths: set[str] = set()
    artifact_errors: list[str] = []
    unsafe_paths: list[str] = []
    for item in artifacts:
        if not isinstance(item, Mapping) or "path" not in item:
            artifact_errors.append("malformed artifact entry")
            continue
        try:
            rel = _safe_relative(str(item["path"]))
        except ValueError:
            unsafe_paths.append(str(item.get("path")))
            continue
        rel_posix = rel.as_posix()
        artifact_paths.add(rel_posix)
        target = backup / rel
        if not target.is_file():
            artifact_errors.append(f"missing:{rel_posix}")
            continue
        actual = sha256_file(target)
        if actual != item.get("sha256"):
            artifact_errors.append(f"sha256:{rel_posix}")
        elif target.stat().st_size != item.get("bytes"):
            artifact_errors.append(f"bytes:{rel_posix}")
    checks.add(
        "artifact_hashes",
        not artifact_errors and not unsafe_paths,
        "; ".join(artifact_errors[:8] + [f"unsafe:{p}" for p in unsafe_paths[:5]])
        or f"{len(artifact_paths)} artifacts verified",
    )

    missing_required: list[str] = []
    for rel in _REQUIRED_ARTIFACT_PATHS:
        if rel not in artifact_paths or not (backup / rel).is_file():
            missing_required.append(rel)
    if not any(
        (backup / rel).is_file() for rel in artifact_paths if rel.startswith("task-xml/") and rel.endswith(".xml")
    ):
        missing_required.append(_REQUIRED_TASK_XML_GLOB)
    checks.add(
        "required_artifacts",
        not missing_required,
        "missing: " + ", ".join(missing_required) if missing_required else "all required artifacts present",
    )

    # unexpected files in the backup directory (tamper / stray output)
    allowed_extra = {MANIFEST_NAME, MANIFEST_SHA_NAME}
    extra: list[str] = []
    for path in sorted(backup.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(backup).as_posix()
        if rel in allowed_extra or rel in artifact_paths:
            continue
        if "/" not in rel and any(pattern.match(rel) for pattern in _ALLOWED_EXTRA_ROOT_PATTERNS):
            continue
        extra.append(rel)
    checks.add(
        "no_unexpected_backup_files",
        not extra,
        "unexpected: " + ", ".join(extra[:10]) if extra else "no unexpected files",
    )

    # ---- sqlite backup ----------------------------------------------------
    sqlite_meta = manifest.get("sqlite") if isinstance(manifest.get("sqlite"), Mapping) else {}
    backup_rel = sqlite_meta.get("backup_rel", "sqlite/state.sqlite3")
    try:
        sqlite_rel = _safe_relative(str(backup_rel))
    except ValueError:
        sqlite_rel = Path("sqlite/state.sqlite3")
    sqlite_path = backup / sqlite_rel
    checks.add("backup_sqlite_exists", sqlite_path.is_file(), str(sqlite_rel))
    if sqlite_path.is_file():
        actual_db_sha = sha256_file(sqlite_path)
        observations["backup_sqlite_sha256"] = actual_db_sha
        checks.add(
            "backup_sqlite_sha256",
            actual_db_sha == sqlite_meta.get("sha256"),
            f"sha256={actual_db_sha}",
        )
        checks.add(
            "backup_sqlite_bytes",
            sqlite_path.stat().st_size == sqlite_meta.get("bytes"),
            f"bytes={sqlite_path.stat().st_size}",
        )
        integrity = ""
        quick = ""
        journal = ""
        tables: list[str] = []
        latest_run: Any = None
        schema_sha = ""
        try:
            connection = sqlite3.connect(
                _sqlite_readonly_uri(sqlite_path, immutable=True), uri=True, timeout=30
            )
            try:
                integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
                quick = str(connection.execute("PRAGMA quick_check").fetchone()[0])
                journal = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                tables = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                    )
                ]
                schema_sha = _schema_digest(connection)
                if "daily_runs" in tables:
                    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(daily_runs)")}
                    wanted = [
                        name
                        for name in ("id", "business_date", "state", "frozen_snapshot_id")
                        if name in columns
                    ]
                    if "id" in columns:
                        row = connection.execute(
                            f"SELECT {', '.join(wanted)} FROM daily_runs ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                        latest_run = list(row) if row is not None else None
            finally:
                connection.close()
            checks.add("backup_sqlite_integrity", integrity == "ok" and quick == "ok", f"integrity={integrity}; quick={quick}")
            checks.add("backup_sqlite_journal_mode", journal == "delete", f"journal_mode={journal}")
            checks.add(
                "backup_sqlite_tables",
                tables == list(sqlite_meta.get("tables") or []),
                f"{len(tables)} tables",
            )
            checks.add(
                "backup_sqlite_latest_run",
                latest_run == sqlite_meta.get("latest_run"),
                f"latest_run={latest_run}",
            )
            checks.add(
                "backup_sqlite_schema_sha256",
                schema_sha == sqlite_meta.get("schema_sha256"),
                f"schema_sha256={schema_sha[:16]}...",
            )
            observations["backup_sqlite"] = {
                "sha256": actual_db_sha,
                "bytes": sqlite_path.stat().st_size,
                "integrity_check": integrity,
                "quick_check": quick,
                "journal_mode": journal,
                "latest_run": latest_run,
                "table_count": len(tables),
            }
        except sqlite3.Error as exc:
            checks.add("backup_sqlite_integrity", False, f"cannot open/read backup DB: {exc}")
        sidecar = [
            name
            for name in ("state.sqlite3-wal", "state.sqlite3-shm", "state.sqlite3-journal")
            if (sqlite_path.parent / name).exists()
        ]
        checks.add("backup_sqlite_single_file", not sidecar, f"sidecars={sidecar}" if sidecar else "no sidecars")

    # cross-check sqlite/manifest.json
    sqlite_manifest_path = backup / "sqlite" / "manifest.json"
    sqlite_manifest_ok = False
    sqlite_manifest_detail = "missing"
    if sqlite_manifest_path.is_file():
        try:
            sqlite_doc = _read_json(sqlite_manifest_path)
            sqlite_manifest_ok = (
                isinstance(sqlite_doc, Mapping)
                and sqlite_doc.get("sha256") == sqlite_meta.get("sha256")
                and sqlite_doc.get("integrity_check") == "ok"
                and sqlite_doc.get("backup_rel") == sqlite_meta.get("backup_rel")
                and sqlite_doc.get("latest_run") == sqlite_meta.get("latest_run")
            )
            sqlite_manifest_detail = "consistent with manifest" if sqlite_manifest_ok else "sqlite/manifest.json disagrees with manifest"
        except (OSError, ValueError) as exc:
            sqlite_manifest_detail = f"unreadable: {exc}"
    checks.add("sqlite_manifest_consistent", sqlite_manifest_ok, sqlite_manifest_detail)

    # ---- git evidence cross-checks ---------------------------------------
    def _text(rel: str) -> str:
        path = backup / rel
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    checks.add(
        "git_head_file_consistent",
        _text("git-head.txt").strip() == manifest.get("deployed_sha"),
        f"git-head.txt={_text('git-head.txt').strip()}",
    )
    checks.add(
        "git_branch_file_consistent",
        _text("git-branch.txt").strip() == manifest.get("branch"),
        f"git-branch.txt={_text('git-branch.txt').strip()}",
    )
    git_meta = manifest.get("git") if isinstance(manifest.get("git"), Mapping) else {}
    status_lines = _text("git-status.txt").splitlines()
    checks.add(
        "git_status_file_consistent",
        status_lines == list(git_meta.get("status_short") or []),
        f"{len(status_lines)} status lines",
    )
    untracked_lines = [line for line in _text("git-untracked.txt").splitlines() if line]
    checks.add(
        "git_untracked_file_consistent",
        untracked_lines == list(git_meta.get("untracked") or []),
        f"{len(untracked_lines)} untracked paths",
    )
    diff_path = backup / "git-diff.patch"
    if diff_path.is_file():
        checks.add(
            "git_diff_file_consistent",
            sha256_file(diff_path) == git_meta.get("diff_sha256")
            and diff_path.stat().st_size == git_meta.get("diff_bytes"),
            f"diff_bytes={diff_path.stat().st_size}",
        )

    # ---- scheduled tasks snapshot -----------------------------------------
    tasks_path = backup / "scheduled-tasks.json"
    task_ok = False
    task_detail = "missing scheduled-tasks.json"
    task_count = 0
    if tasks_path.is_file():
        try:
            task_doc = _read_json(tasks_path)
            rows = task_doc.get("tasks") if isinstance(task_doc, Mapping) else None
            task_ok = isinstance(rows, list) and len(rows) > 0
            task_count = len(rows) if isinstance(rows, list) else 0
            if task_ok:
                for row in rows:
                    rel = str(row.get("xml_file") or "")
                    xml_path = backup / rel
                    if not rel or not xml_path.is_file():
                        task_ok = False
                        task_detail = f"missing XML for task {row.get('task_name')}"
                        break
                    if sha256_file(xml_path) != row.get("xml_sha256"):
                        task_ok = False
                        task_detail = f"XML sha256 mismatch for task {row.get('task_name')}"
                        break
                    if "<Task" not in xml_path.read_text(encoding="utf-8", errors="replace"):
                        task_ok = False
                        task_detail = f"XML looks invalid for task {row.get('task_name')}"
                        break
                else:
                    task_detail = f"{task_count} task XML snapshots verified"
            else:
                task_detail = "task snapshot empty or malformed"
        except (OSError, ValueError, AttributeError) as exc:
            task_detail = f"unreadable: {exc}"
    checks.add("task_snapshot_consistent", task_ok, task_detail)

    # ---- process snapshot ------------------------------------------------
    proc_path = backup / "processes.json"
    proc_ok = False
    proc_detail = "missing processes.json"
    if proc_path.is_file():
        try:
            proc_doc = _read_json(proc_path)
            proc_ok = isinstance(proc_doc, Mapping) and isinstance(proc_doc.get("processes"), list)
            proc_detail = f"{len(proc_doc.get('processes') or [])} relevant processes captured" if proc_ok else "malformed"
            if proc_ok and proc_doc.get("writer_candidates"):
                warnings.append(
                    "backup process snapshot contained writer candidates: "
                    + ", ".join(str(p.get("pid")) for p in proc_doc["writer_candidates"][:5])
                )
        except (OSError, ValueError) as exc:
            proc_detail = f"unreadable: {exc}"
    checks.add("process_snapshot_consistent", proc_ok, proc_detail)

    # ---- config fingerprints ---------------------------------------------
    cfg_path = backup / "config-fingerprints.json"
    cfg_ok = False
    cfg_detail = "missing config-fingerprints.json"
    if cfg_path.is_file():
        try:
            cfg_doc = _read_json(cfg_path)
            fingerprints = cfg_doc.get("fingerprints") if isinstance(cfg_doc, Mapping) else None
            cfg_ok = isinstance(fingerprints, Mapping)
            if cfg_ok:
                mismatch = [
                    rel
                    for rel, rec in fingerprints.items()
                    if rec.get("backed_up") and (
                        not (backup / str(rec.get("copy_rel") or "")).is_file()
                        or sha256_file(backup / str(rec.get("copy_rel"))) != rec.get("sha256")
                    )
                ]
                cfg_ok = not mismatch
                cfg_detail = (
                    f"{len(fingerprints)} fingerprints; {len(mismatch)} backup copy mismatches"
                )
            else:
                cfg_detail = "malformed fingerprints"
        except (OSError, ValueError, AttributeError) as exc:
            cfg_detail = f"unreadable: {exc}"
    checks.add("config_fingerprint_consistent", cfg_ok, cfg_detail)

    return _backup_result(checks, warnings, observations, manifest, actual_manifest_sha)


def _backup_result(
    checks: Checks,
    warnings: list[str],
    observations: dict[str, Any],
    manifest: dict[str, Any] | None,
    manifest_sha: str | None,
) -> dict[str, Any]:
    return {
        "ok": checks.ok,
        "checks": checks.items,
        "failures": checks.failures(),
        "warnings": warnings,
        "observations": observations,
        "manifest": manifest,
        "manifest_sha256": manifest_sha,
    }


# ---------------------------------------------------------------------------
# Live precheck
# ---------------------------------------------------------------------------
def _check_working_tree(
    prod: Path,
    manifest: Mapping[str, Any],
    checks: Checks,
    warnings: list[str],
    observations: dict[str, Any],
    *,
    strict_untracked: bool,
) -> None:
    entries = _status_entries(prod)
    modified = _modified_entries(entries)
    untracked = [entry["path"] for entry in _untracked_entries(entries)]
    git_meta = manifest.get("git") if isinstance(manifest.get("git"), Mapping) else {}
    recorded = git_meta.get("modified_tracked") if isinstance(git_meta.get("modified_tracked"), Mapping) else {}
    recorded_untracked = set(git_meta.get("untracked") or [])

    expected_present: list[str] = []
    tolerated_noise: list[str] = []
    unexpected: list[dict[str, Any]] = []
    drifted: list[dict[str, Any]] = []

    for entry in modified:
        rel = entry["path"]
        code = entry["code"]
        if _is_noise(rel):
            tolerated_noise.append(rel)
            continue
        record = recorded.get(rel)
        if not isinstance(record, Mapping):
            unexpected.append({"path": rel, "code": code})
            continue
        current_file = prod / rel
        exists = current_file.is_file()
        current_sha = sha256_file(current_file) if exists else None
        if (
            str(record.get("code")) != code
            or bool(record.get("exists_at_backup")) != exists
            or record.get("sha256") != current_sha
        ):
            drifted.append(
                {"path": rel, "code": code, "backup_sha256": record.get("sha256"), "current_sha256": current_sha}
            )
        else:
            expected_present.append(rel)

    new_untracked = sorted(path for path in untracked if path not in recorded_untracked)
    checks.add(
        "working_tree_no_unexpected_modified",
        not unexpected,
        "unexpected modified tracked files: " + ", ".join(item["path"] for item in unexpected[:10])
        if unexpected
        else f"{len(expected_present)} recorded modifications, {len(tolerated_noise)} volatile noise files",
    )
    checks.add(
        "working_tree_recorded_modifications_unchanged",
        not drifted,
        "recorded modified files changed since backup: "
        + ", ".join(item["path"] for item in drifted[:10])
        if drifted
        else "recorded modified files match the backup snapshot",
    )
    if new_untracked:
        warnings.append(
            "untracked files not present in backup: " + ", ".join(new_untracked[:10])
            + (" ..." if len(new_untracked) > 10 else "")
        )
    checks.add(
        "untracked_files_expected",
        (not strict_untracked) or not new_untracked,
        f"{len(new_untracked)} new untracked files"
        + (" (strict mode)" if strict_untracked else " (warning only; pass --strict-untracked to fail)"),
    )
    observations["working_tree"] = {
        "modified_tracked": [
            {"path": entry["path"], "code": entry["code"]} for entry in modified
        ],
        "tolerated_noise": tolerated_noise,
        "expected_recorded_modifications": expected_present,
        "unexpected_modified": unexpected,
        "drifted_modifications": drifted,
        "untracked": untracked,
        "new_untracked": new_untracked,
    }


def _check_live(
    *,
    prod: Path,
    manifest: Mapping[str, Any],
    runtime_root: Path,
    checks: Checks,
    warnings: list[str],
    observations: dict[str, Any],
    expected_head: str | None,
    expected_target: str | None,
    expected_branch: str | None,
    strict_untracked: bool,
    task_collector: Callable[[], list[dict[str, Any]]] | None,
    process_collector: Callable[[], list[dict[str, Any]]] | None,
    lock_probe: Callable[[Path], list[dict[str, Any]]] | None,
) -> None:
    deployed = str(manifest.get("deployed_sha") or "")
    target = str(manifest.get("rollback_target_sha") or "")
    branch = str(manifest.get("branch") or "")

    # ---- HEAD / branch strictness ----------------------------------------
    current = _resolve_commit(prod, "HEAD") or ""
    observations["current_head"] = current
    checks.add(
        "head_matches_deployed",
        current == deployed,
        f"current={current}; deployed_sha={deployed}",
    )
    current_branch = _git_text(prod, "branch", "--show-current") if current else ""
    observations["current_branch"] = current_branch
    checks.add(
        "branch_matches_manifest",
        current_branch == branch,
        f"current={current_branch}; manifest={branch}",
    )

    if expected_head is not None:
        explicit = _resolve_commit(prod, expected_head)
        checks.add(
            "expected_head_arg_matches_manifest",
            explicit is not None and explicit == deployed,
            f"--expected-head resolved={explicit}; manifest deployed_sha={deployed}",
        )
    if expected_target is not None:
        explicit_target = _resolve_commit(prod, expected_target)
        checks.add(
            "expected_target_arg_matches_manifest",
            explicit_target is not None and explicit_target == target,
            f"--expected-target resolved={explicit_target}; manifest rollback_target_sha={target}",
        )
    if expected_branch is not None:
        checks.add(
            "expected_branch_arg_matches_manifest",
            expected_branch == branch,
            f"--branch={expected_branch}; manifest branch={branch}",
        )

    # ---- rollback target commit ------------------------------------------
    resolved_target = _resolve_commit(prod, target)
    checks.add("rollback_target_exists", resolved_target == target, f"target={target}")
    target_tree_ok = False
    tree_detail = "target commit missing"
    if resolved_target is not None:
        try:
            actual_tree = _tree_of(prod, resolved_target)
            target_tree_ok = actual_tree == manifest.get("rollback_target_tree")
            tree_detail = f"tree={actual_tree}"
        except RollbackError as exc:
            tree_detail = str(exc)
    checks.add("rollback_target_tree_matches_manifest", target_tree_ok, tree_detail)
    if resolved_target is not None and _SHA40_RE.match(deployed):
        checks.add(
            "rollback_target_differs_from_deployed",
            resolved_target != deployed,
            f"target={resolved_target}; deployed={deployed}",
        )
        ancestor = _is_ancestor(prod, resolved_target, deployed)
        checks.add(
            "rollback_target_is_ancestor_of_deployed",
            ancestor is True,
            f"target={resolved_target}; deployed={deployed}; is_ancestor={ancestor}",
        )

    # ---- live working tree -----------------------------------------------
    _check_working_tree(
        prod,
        manifest,
        checks,
        warnings,
        observations,
        strict_untracked=strict_untracked,
    )

    # ---- active writer locks ---------------------------------------------
    probe = lock_probe or probe_runtime_locks
    locks: list[dict[str, Any]] = []
    try:
        locks = probe(runtime_root)
        active = [lock for lock in locks if lock.get("active")]
        checks.add(
            "no_active_writer_lock",
            not active,
            f"{len(locks)} lock files probed; active: "
            + ", ".join(str(lock.get("path")) for lock in active[:5])
            if active
            else f"{len(locks)} lock files probed; none active",
        )
        observations["locks"] = {
            "probed": len(locks),
            "active": active,
            "existing_inactive": sum(1 for lock in locks if lock.get("exists") and not lock.get("active")),
        }
        if active:
            observations["active_lock_owners"] = [lock.get("owner") for lock in active if lock.get("owner")]
    except Exception as exc:  # noqa: BLE001 - must fail closed
        checks.add("no_active_writer_lock", False, f"lock probe failed: {type(exc).__name__}: {exc}")

    # ---- writer processes -------------------------------------------------
    collect_procs = process_collector or collect_processes
    try:
        rows = collect_procs()
        writers = writer_process_candidates(
            rows, prod_root=prod, runtime_root=runtime_root
        )
        checks.add(
            "no_writer_process",
            not writers,
            "writer processes: "
            + ", ".join(f"pid={item['pid']} {item['name']}" for item in writers[:5])
            if writers
            else f"{len(rows)} processes scanned; no writer process for this production repo",
        )
        observations["processes"] = {
            "scanned": len(rows),
            "writer_candidates": writers,
        }
    except Exception as exc:  # noqa: BLE001 - must fail closed
        checks.add("no_writer_process", False, f"process probe failed: {type(exc).__name__}: {exc}")

    # ---- running scheduled tasks -----------------------------------------
    collect_tasks = task_collector or collect_scheduled_task_states
    try:
        task_rows = collect_tasks()
        running_writers = running_writer_tasks(task_rows)
        checks.add(
            "no_running_writer_task",
            not running_writers,
            "running writer tasks: "
            + ", ".join(f"{item['task_name']} [{item['state']}]" for item in running_writers[:5])
            if running_writers
            else f"{len(task_rows)} CNNC tasks inspected; only read-only tasks may be running",
        )
        observations["tasks"] = {
            "count": len(task_rows),
            "states": {
                str(task.get("task_name") or task.get("TaskName") or ""): str(
                    task.get("state") or task.get("State") or ""
                )
                for task in task_rows
            },
            "running_writer_tasks": running_writers,
        }
    except Exception as exc:  # noqa: BLE001 - must fail closed
        checks.add(
            "no_running_writer_task",
            False,
            f"scheduled-task probe failed (cannot confirm no writer task is running): {type(exc).__name__}: {exc}",
        )


def run_precheck(
    *,
    backup_dir: Path | str,
    prod_root: Path | str | None = None,
    expected_head: str | None = None,
    expected_target: str | None = None,
    expected_branch: str | None = None,
    runtime_root: Path | str | None = None,
    strict_untracked: bool = False,
    task_collector: Callable[[], list[dict[str, Any]]] | None = None,
    process_collector: Callable[[], list[dict[str, Any]]] | None = None,
    lock_probe: Callable[[Path], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Read-only precheck: backup integrity plus live production preconditions."""
    backup = Path(backup_dir).resolve()
    generated = _now_local()
    checks = Checks()
    warnings: list[str] = []
    observations: dict[str, Any] = {}

    backup_result = verify_backup(backup)
    checks.extend(Checks_from(backup_result["checks"]))
    warnings.extend(backup_result["warnings"])
    manifest = backup_result.get("manifest")
    observations["backup"] = backup_result.get("observations", {})

    report: dict[str, Any] = {
        "kind": "release_rollback_precheck",
        "tool": TOOL_NAME,
        "tool_version": TOOL_VERSION,
        "generated_at": _fmt_local(generated),
        "generated_at_utc": _fmt_utc(generated),
        "mode": "READ_ONLY_PRECHECK",
        "rollback_kind": "CODE_ONLY",
        "database_restore": "NEVER",
        "remote_writes": "NEVER",
        "backup_dir": str(backup),
        "ok": False,
        "verdict": "REFUSED",
        "current_head": None,
        "expected_deployed_sha": None,
        "rollback_target_sha": None,
        "branch": None,
        "checks": checks.items,
        "failures": [],
        "warnings": warnings,
        "observations": observations,
    }

    if not isinstance(manifest, dict):
        report.update(_finalise_report(checks, warnings, observations))
        return report

    deployed = str(manifest.get("deployed_sha") or "")
    target = str(manifest.get("rollback_target_sha") or "")
    branch = str(manifest.get("branch") or "")
    prod = Path(prod_root).resolve() if prod_root else Path(str(manifest.get("prod_root") or DEFAULT_PROD_ROOT)).resolve()
    runtime = (
        Path(runtime_root).resolve()
        if runtime_root
        else Path(str(manifest.get("runtime_root") or (prod / "runtime" / "incremental_price_audit"))).resolve()
    )
    report.update(
        {
            "prod_root": str(prod),
            "runtime_root": str(runtime),
            "expected_deployed_sha": deployed,
            "rollback_target_sha": target,
            "branch": branch,
        }
    )

    # live state DB fingerprint before/after: precheck must not change it, and
    # a change also means a writer overlapped this precheck.
    _, live_db = _latest_state_db(runtime, str(manifest.get("business_date") or "") or None)
    if live_db is None:
        _, live_db = _latest_state_db(runtime)
    observations["live_state_db"] = str(live_db) if live_db else None
    live_before = _sha256_opt(live_db) if live_db else None

    try:
        prod = _require_repo_root(prod)
        _check_live(
            prod=prod,
            manifest=manifest,
            runtime_root=runtime,
            checks=checks,
            warnings=warnings,
            observations=observations,
            expected_head=expected_head,
            expected_target=expected_target,
            expected_branch=expected_branch,
            strict_untracked=strict_untracked,
            task_collector=task_collector,
            process_collector=process_collector,
            lock_probe=lock_probe,
        )
    except RollbackRefusal as exc:
        checks.add("live_precondition_inspectable", False, f"{exc.code}: {exc.message}")
        observations["live_error"] = {"code": exc.code, "message": exc.message, "details": exc.details}
    except Exception as exc:  # noqa: BLE001
        checks.add("live_precondition_inspectable", False, f"{type(exc).__name__}: {exc}")

    live_after = _sha256_opt(live_db) if live_db else None
    observations["live_state_db_sha256_before"] = live_before
    observations["live_state_db_sha256_after"] = live_after
    checks.add(
        "live_state_db_unchanged_during_precheck",
        live_before == live_after,
        "no live state DB found (nothing to compare)"
        if live_db is None
        else f"sha256 before={live_before} after={live_after}",
    )

    report.update(_finalise_report(checks, warnings, observations))
    report["current_head"] = observations.get("current_head")
    report["human_summary"] = _precheck_summary_lines(report)
    return report


def Checks_from(items: Iterable[Mapping[str, Any]]) -> Checks:  # noqa: N802 - tiny adapter
    checks = Checks()
    for item in items:
        checks.add(str(item.get("name")), bool(item.get("ok")), item.get("detail", ""))
    return checks


def _finalise_report(
    checks: Checks, warnings: list[str], observations: dict[str, Any]
) -> dict[str, Any]:
    failures = checks.failures()
    ok = checks.ok and not failures
    return {
        "ok": ok,
        "verdict": "PASS" if ok else "REFUSED",
        "checks": checks.items,
        "failures": failures,
        "warnings": warnings,
        "observations": observations,
        "counts": {
            "checks": len(checks.items),
            "passed": sum(1 for item in checks.items if item["ok"]),
            "failed": len(failures),
            "warnings": len(warnings),
        },
    }


def _precheck_summary_lines(report: Mapping[str, Any]) -> list[str]:
    status = "PASS" if report.get("ok") else "REFUSED"
    lines = [
        f"[{status}] CNNC code-only rollback precheck ({report.get('mode')})",
        f"  backup: {report.get('backup_dir')}",
        f"  prod:   {report.get('prod_root')}",
        f"  HEAD:   {report.get('current_head')} (must equal deployed {report.get('expected_deployed_sha')})",
        f"  target: {report.get('rollback_target_sha')} (must exist, be an ancestor and differ from deployed)",
        f"  branch: {report.get('branch')}",
        f"  rollback policy: CODE_ONLY; database restore NEVER; remote writes NEVER",
    ]
    counts = report.get("counts") or {}
    lines.append(
        f"  checks: {counts.get('passed', 0)} passed, {counts.get('failed', 0)} failed, "
        f"{counts.get('warnings', 0)} warnings"
    )
    for item in report.get("failures", [])[:20]:
        lines.append(f"  FAIL {item['name']}: {item['detail']}")
    for warning in report.get("warnings", [])[:10]:
        lines.append(f"  WARN {warning}")
    return lines


# ---------------------------------------------------------------------------
# Code-only rollback execution
# ---------------------------------------------------------------------------
def _restart_task_and_probe(task_name: str, health_url: str | None, health_timeout: float) -> dict[str, Any]:
    record: dict[str, Any] = {"task": task_name, "restarted": False, "health_ok": None}
    ps = (
        "$ErrorActionPreference='Stop'; "
        f"Stop-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
        "Start-Sleep -Seconds 2; "
        f"Start-ScheduledTask -TaskName '{task_name}'"
    )
    proc = _run(
        [
            _powershell_exe(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            ps,
        ],
        timeout=120,
    )
    record["restart_returncode"] = proc.returncode
    record["restart_stderr_tail"] = _decode(proc.stderr)[-500:]
    record["restarted"] = proc.returncode == 0
    if health_url:
        deadline = time.monotonic() + max(1.0, health_timeout)
        healthy = False
        last_error = ""
        while time.monotonic() < deadline:
            try:
                import urllib.request

                with urllib.request.urlopen(health_url, timeout=5) as response:
                    payload = json.loads(response.read().decode("utf-8", "replace"))
                healthy = payload.get("status") == "ok"
                if healthy:
                    break
                last_error = f"status={payload.get('status')!r}"
            except Exception as exc:  # noqa: BLE001 - probe loop
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(2)
        record["health_ok"] = healthy
        record["health_last_error"] = last_error
    return record


def execute_rollback(
    *,
    backup_dir: Path | str,
    prod_root: Path | str | None = None,
    expected_head: str | None = None,
    expected_target: str | None = None,
    expected_branch: str | None = None,
    runtime_root: Path | str | None = None,
    strict_untracked: bool = False,
    task_collector: Callable[[], list[dict[str, Any]]] | None = None,
    process_collector: Callable[[], list[dict[str, Any]]] | None = None,
    lock_probe: Callable[[Path], list[dict[str, Any]]] | None = None,
    restart_dashboard_task: str | None = None,
    health_url: str | None = None,
    health_timeout: float = 90.0,
) -> dict[str, Any]:
    """Run the read-only precheck, then (only if it passes) reset code to target.

    The database is never touched: the pre-execution sha256 of the live state DB
    is compared with the post-execution sha256 to prove nothing was overwritten.
    ``git reset --keep`` preserves tracked local modifications on paths not
    changed by the rollback; overlapping local changes are refused before any
    mutation, and before/after SHA-256 fingerprints verify preservation.
    """
    precheck = run_precheck(
        backup_dir=backup_dir,
        prod_root=prod_root,
        expected_head=expected_head,
        expected_target=expected_target,
        expected_branch=expected_branch,
        runtime_root=runtime_root,
        strict_untracked=strict_untracked,
        task_collector=task_collector,
        process_collector=process_collector,
        lock_probe=lock_probe,
    )
    started = _now_local()
    base: dict[str, Any] = {
        "kind": "release_rollback_execute",
        "mode": "EXECUTE" if precheck.get("ok") else "EXECUTE_REFUSED",
        "rollback_kind": "CODE_ONLY",
        "database_restore": "NEVER",
        "remote_writes": "NEVER",
        "started_at": _fmt_local(started),
        "started_at_utc": _fmt_utc(started),
        "precheck": precheck,
    }
    if not precheck.get("ok"):
        base.update({"ok": False, "verdict": "REFUSED", "executed": False})
        base["human_summary"] = _precheck_summary_lines(precheck)
        return base

    manifest = precheck.get("observations", {}).get("backup", {})
    # The manifest itself is loaded again from the verified backup path.
    backup = Path(backup_dir).resolve()
    verified = verify_backup(backup)
    manifest = verified.get("manifest") or {}
    deployed = str(manifest.get("deployed_sha") or "")
    target = str(manifest.get("rollback_target_sha") or "")
    prod = Path(prod_root or manifest.get("prod_root") or DEFAULT_PROD_ROOT).resolve()
    runtime = Path(runtime_root or manifest.get("runtime_root") or (prod / "runtime" / "incremental_price_audit")).resolve()
    _, live_db = _latest_state_db(runtime, str(manifest.get("business_date") or "") or None)
    if live_db is None:
        _, live_db = _latest_state_db(runtime)
    live_before = _sha256_opt(live_db) if live_db else None

    # Strict guard re-checked immediately before mutating git.  No bypass.
    current = _resolve_commit(prod, "HEAD") or ""
    if current != deployed:
        base.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "HEAD_CHANGED_BEFORE_RESET",
                "current_head": current,
                "deployed_sha": deployed,
            }
        )
        return base

    record: dict[str, Any] = dict(base)
    record.update(
        {
            "prod_root": str(prod),
            "from_head": current,
            "to_head": target,
            "database_restore": "NEVER",
            "remote_writes": "NEVER",
            "live_state_db": str(live_db) if live_db else None,
            "live_state_db_sha256_before": live_before,
        }
    )

    # Use git reset --keep, not --hard: git itself updates only paths that
    # changed between deployed and target and leaves uncommitted tracked
    # modifications (production currently has modified tracked .pyc files)
    # untouched.  If a local modification touches a path that differs between
    # deployed and target, --keep aborts instead of overwriting it.  We also
    # fingerprint the live modified set before/after so a concurrent change or
    # unsuccessful rollback can never be reported as preserved.
    def _local_tracked_fingerprints() -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for entry in _modified_entries(_status_entries(prod)):
            rel = str(entry["path"])
            source = prod / rel
            if not _is_within(source, prod):
                raise RollbackError("modified tracked path escapes production root")
            if source.is_symlink():
                raise RollbackError("modified tracked symlink is not supported for live preservation")
            if source.is_file():
                items[rel] = {
                    "code": str(entry["code"]),
                    "exists": True,
                    "bytes": source.stat().st_size,
                    "sha256": sha256_file(source),
                }
            elif source.exists():
                raise RollbackError("modified tracked path is not a regular file")
            else:
                items[rel] = {
                    "code": str(entry["code"]),
                    "exists": False,
                    "bytes": None,
                    "sha256": None,
                }
        return items

    local_before: dict[str, dict[str, Any]] = {}
    try:
        local_before = _local_tracked_fingerprints()
        overlap: list[str] = []
        for rel in sorted(local_before):
            probe = _git(prod, "diff", "--quiet", current, target, "--", rel)
            if probe.returncode == 1:
                overlap.append(rel)
            elif probe.returncode not in {0}:
                raise RollbackError("failed to compare local modification with rollback scope")
        if overlap:
            record.update(
                {
                    "ok": False,
                    "verdict": "REFUSED",
                    "executed": False,
                    "error_code": "LOCAL_MODIFICATION_IN_ROLLBACK_SCOPE",
                    "overlapping_local_paths": overlap,
                    "human_summary": [
                        "REFUSED: local tracked changes overlap paths changed by this rollback; "
                        "not overwriting operator changes"
                    ],
                }
            )
            return record
    except (OSError, RollbackError) as exc:
        record.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "LOCAL_MODIFICATION_FINGERPRINT_FAILED",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return record

    proc = _git(prod, "reset", "--keep", target, timeout=180)
    record["git_returncode"] = proc.returncode
    record["git_stdout_tail"] = _decode(proc.stdout)[-2000:]
    record["git_stderr_tail"] = _decode(proc.stderr)[-2000:]
    record["reset_mode"] = "keep"
    head_after = _resolve_commit(prod, "HEAD") or ""
    record["head_after"] = head_after
    try:
        local_after = _local_tracked_fingerprints()
        local_preserved = local_after == local_before
        local_error = None
    except (OSError, RollbackError) as exc:
        local_after = {}
        local_preserved = False
        local_error = f"{type(exc).__name__}: {exc}"
    record["preserved_local_modifications"] = [
        {
            "path": rel,
            "existed": bool(item["exists"]),
            "sha256": item["sha256"],
            "bytes": item["bytes"],
        }
        for rel, item in sorted(local_before.items())
    ]
    record["local_modifications_preserved"] = bool(local_preserved)
    if local_error:
        record["local_modification_check_error"] = local_error
    record["branch_after"] = _git_text(prod, "branch", "--show-current") if head_after else ""
    record["status_after"] = _decode(_git(prod, "status", "--short").stdout)
    live_after = _sha256_opt(live_db) if live_db else None
    record["live_state_db_sha256_after"] = live_after
    record["live_state_db_unchanged"] = live_before == live_after
    record["database_untouched"] = live_before == live_after
    record["head_after_matches_target"] = head_after == target

    if restart_dashboard_task:
        record["dashboard_restart"] = _restart_task_and_probe(
            restart_dashboard_task, health_url, health_timeout
        )
    else:
        record["dashboard_restart"] = {
            "skipped": True,
            "note": "no --restart-dashboard-task requested; read-only dashboard may keep old code loaded until restarted by the operator",
        }

    ok = (
        proc.returncode == 0
        and record["head_after_matches_target"]
        and record["database_untouched"]
        and record["local_modifications_preserved"]
        and (not restart_dashboard_task or record["dashboard_restart"].get("restarted") is True)
        and (not health_url or record["dashboard_restart"].get("health_ok") is not False)
    )
    record["ok"] = bool(ok)
    record["executed"] = bool(proc.returncode == 0 and head_after == target)
    if ok:
        record["verdict"] = "ROLLED_BACK"
    elif not record["executed"] and head_after == current:
        record["verdict"] = "REFUSED"
    else:
        record["verdict"] = "ROLLBACK_INCOMPLETE"
    record["finished_at"] = _fmt_local(_now_local())
    record["finished_at_utc"] = _fmt_utc(_now_local())
    record.setdefault("human_summary", [])
    record["human_summary"] = [
        f"[{'OK' if ok else 'INCOMPLETE'}] CNNC code-only rollback executed",
        f"  from: {current}",
        f"  to:   {target} (head_after={head_after})",
        f"  database: untouched={record['database_untouched']} (sha256 before={live_before} after={live_after}); restore NEVER",
        f"  remote writes: NEVER",
        f"  tracked local modifications preserved: {record['local_modifications_preserved']} "
        f"({len(record['preserved_local_modifications'])} files fingerprinted; reset --keep)",
    ]
    # Evidence written after the manifest; precheck tolerates this filename.
    try:
        _write_json(backup / "ROLLBACK_EXECUTED.json", record)
    except OSError as exc:
        record["evidence_write_error"] = f"{type(exc).__name__}: {exc}"
        record["ok"] = False
        record["verdict"] = "ROLLBACK_INCOMPLETE"
    return record


# ---------------------------------------------------------------------------
# Isolated rehearsal
# ---------------------------------------------------------------------------
_GUARD_SITECUSTOMIZE = r'''# Auto-installed by scripts/manage_release_rollback.py for rehearsal only.
import json
import os
import socket
import sqlite3

_LOG = os.environ.get("CNNC_REHEARSAL_GUARD_LOG")


def _record(kind, detail):
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": kind, "detail": str(detail)[:500]}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _deny(kind, detail):
    _record(kind + "_ATTEMPT", detail)
    raise RuntimeError("CNNC_REHEARSAL_GUARD_BLOCKED: " + kind)


_orig_sqlite_connect = sqlite3.connect


def _guarded_sqlite_connect(database, *args, **kwargs):
    target = str(database)
    uri_flag = kwargs.get("uri", args[6] if len(args) >= 7 else False)
    read_only = bool(uri_flag) and target.startswith("file:") and ("mode=ro" in target or "mode=ro" in target.replace(" ", ""))
    memory = target in (":memory:", "") or target.startswith("file::memory:") or "mode=memory" in target
    if not read_only and not memory:
        _deny("WRITABLE_SQLITE", target)
    return _orig_sqlite_connect(database, *args, **kwargs)


sqlite3.connect = _guarded_sqlite_connect


def _guarded_socket_connect(self, address):
    _deny("NETWORK_CONNECT", "socket.connect:" + repr(address))


def _guarded_socket_connect_ex(self, address):
    _deny("NETWORK_CONNECT", "socket.connect_ex:" + repr(address))


def _guarded_create_connection(address, *args, **kwargs):
    _deny("NETWORK_CONNECT", "socket.create_connection:" + repr(address))


socket.socket.connect = _guarded_socket_connect
socket.socket.connect_ex = _guarded_socket_connect_ex
socket.create_connection = _guarded_create_connection
'''

_CANDIDATE_STORE_INIT_SNIPPET = r'''
import json
import sqlite3
import sys
from pathlib import Path

root, db_path = sys.argv[1], sys.argv[2]
sys.path.insert(0, root)
result = {"ok": False, "store": "app.services.daily_audit_store.DailyAuditStore"}
try:
    from app.services.daily_audit_store import DailyAuditStore
    DailyAuditStore(db_path)
except Exception as exc:
    result["error_type"] = type(exc).__name__
    result["error"] = str(exc)[:800]
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(1)
connection = sqlite3.connect("file:" + Path(db_path).as_posix() + "?mode=ro", uri=True)
try:
    result["tables"] = [str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    result["schema_version"] = connection.execute("PRAGMA user_version").fetchone()[0]
finally:
    connection.close()
result["ok"] = True
print(json.dumps(result, ensure_ascii=False))
'''

_REHEARSAL_STATUS_READ_FIELDS = ("business_date", "run_id", "state", "frozen_snapshot_id", "reader")


def _extract_git_archive(repo: Path, sha: str, dest: Path) -> None:
    proc = _run(
        ["git", "--no-optional-locks", "-C", str(repo), "archive", "--format=tar", sha],
        timeout=180,
        env=_env_with_utf8({"GIT_TERMINAL_PROMPT": "0"}),
    )
    if proc.returncode != 0:
        raise RollbackError(f"git archive {sha} failed: {_decode(proc.stderr)[-500:]}")
    dest.mkdir(parents=True, exist_ok=False)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            name = member.name.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise RollbackError(f"unsafe path in git archive: {member.name}")
        archive.extractall(dest, filter="data")


def _tree_digest(root: Path) -> dict[str, Any]:
    rows: list[str] = []
    total = 0
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        size = path.stat().st_size
        rows.append(f"{rel}\0{size}\0{sha256_file(path)}\n")
        total += size
        count += 1
    return {"files": count, "bytes": total, "digest": _sha256_bytes("".join(rows).encode("utf-8"))}


def _overlay_candidate_dirty(candidate_root: Path, candidate_tree: Path) -> list[dict[str, Any]]:
    """Overlay uncommitted tracked modifications + untracked files onto archive(HEAD)."""
    entries = _status_entries(candidate_root)
    overlay: list[dict[str, Any]] = []
    for entry in entries:
        rel = entry["path"]
        try:
            safe = _safe_relative(rel)
        except ValueError:
            continue
        source = candidate_root / safe
        target = candidate_tree / safe
        code = entry["code"]
        if code == "??" or source.is_file():
            if not source.is_file():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            overlay.append({"path": rel, "code": code, "action": "copied"})
        elif not source.exists():
            if target.exists():
                target.unlink()
                overlay.append({"path": rel, "code": code, "action": "removed"})
    return overlay


def _run_candidate_status(
    tree: Path, runtime_root: Path, business_date: str, evidence: Path, name: str
) -> dict[str, Any]:
    script = tree / "scripts" / "incremental_price_audit.py"
    if not script.is_file():
        raise RollbackError(f"status entry point missing in candidate snapshot: {script}")
    proc = _run(
        [
            sys.executable,
            "-B",
            str(script),
            "status",
            "--business-date",
            business_date,
            "--runtime-root",
            str(runtime_root),
        ],
        cwd=str(tree),
        env=_env_with_utf8({"TEMP": str(evidence / "tmp"), "TMP": str(evidence / "tmp")}),
        timeout=300,
    )
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)
    (evidence / f"{name}.json").write_text(stdout, encoding="utf-8")
    (evidence / f"{name}.err").write_text(stderr, encoding="utf-8")
    parsed: Any = None
    error = None
    try:
        parsed = json.loads(stdout)
    except ValueError as exc:
        error = f"stdout is not valid JSON: {exc}"
    return {
        "returncode": proc.returncode,
        "ok": proc.returncode == 0 and isinstance(parsed, Mapping) and error is None,
        "parsed": parsed if isinstance(parsed, Mapping) else None,
        "parse_error": error,
        "stdout_path": f"evidence/{name}.json",
        "stderr_path": f"evidence/{name}.err",
        "stderr_tail": stderr[-800:],
    }


def _run_candidate_store_init(
    tree: Path, db_path: Path, evidence: Path
) -> dict[str, Any]:
    proc = _run(
        [sys.executable, "-B", "-c", _CANDIDATE_STORE_INIT_SNIPPET, str(tree), str(db_path)],
        cwd=str(tree),
        env=_env_with_utf8({"TEMP": str(evidence / "tmp"), "TMP": str(evidence / "tmp")}),
        timeout=300,
    )
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)
    (evidence / "candidate-migrate.json").write_text(stdout, encoding="utf-8")
    (evidence / "candidate-migrate.err").write_text(stderr, encoding="utf-8")
    parsed: Any = None
    error = None
    try:
        parsed = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else None
    except ValueError as exc:
        error = f"stdout is not valid JSON: {exc}"
    return {
        "returncode": proc.returncode,
        "ok": proc.returncode == 0 and isinstance(parsed, Mapping) and bool(parsed.get("ok")),
        "parsed": parsed if isinstance(parsed, Mapping) else None,
        "parse_error": error,
        "stdout_path": "evidence/candidate-migrate.json",
        "stderr_path": "evidence/candidate-migrate.err",
        "stderr_tail": stderr[-800:],
    }


def _run_old_read(
    *,
    tree: Path,
    runtime_root: Path,
    business_date: str,
    evidence: Path,
    guard_dir: Path,
    guard_log: Path,
    name: str,
    subcommand: str,
) -> dict[str, Any]:
    script = tree / "scripts" / "incremental_price_audit.py"
    if not script.is_file():
        raise RollbackError(f"old-code entry point missing in rollback snapshot: {script}")
    env = _env_with_utf8(
        {
            "PYTHONPATH": str(guard_dir) + os.pathsep + os.environ.get("PYTHONPATH", ""),
            "CNNC_REHEARSAL_GUARD_LOG": str(guard_log),
            "TEMP": str(evidence / "tmp"),
            "TMP": str(evidence / "tmp"),
        }
    )
    proc = _run(
        [
            sys.executable,
            "-B",
            str(script),
            subcommand,
            "--business-date",
            business_date,
            "--runtime-root",
            str(runtime_root),
        ],
        cwd=str(tree),
        env=env,
        timeout=300,
    )
    stdout = _decode(proc.stdout)
    stderr = _decode(proc.stderr)
    (evidence / f"{name}.json").write_text(stdout, encoding="utf-8")
    (evidence / f"{name}.err").write_text(stderr, encoding="utf-8")
    parsed: Any = None
    error = None
    try:
        parsed = json.loads(stdout)
    except ValueError as exc:
        error = f"stdout is not valid JSON: {exc}"
    return {
        "subcommand": subcommand,
        "returncode": proc.returncode,
        "ok": proc.returncode == 0 and isinstance(parsed, Mapping) and error is None,
        "parsed": parsed if isinstance(parsed, Mapping) else None,
        "parse_error": error,
        "stdout_path": f"evidence/{name}.json",
        "stderr_path": f"evidence/{name}.err",
        "stderr_tail": stderr[-1200:],
    }


def _read_guard_log(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            events.append({"kind": "UNPARSEABLE_GUARD_LINE", "detail": line[:300]})
    return events


def _default_rehearsal_workdir() -> Path:
    stamp = _now_local().strftime("%Y%m%d-%H%M%S")
    return DEFAULT_TMP_PARENT / f"rollback-rehearsal-{stamp}"


def run_rehearsal(
    *,
    candidate_root: Path | str | None = None,
    candidate_sha: str | None = None,
    allow_dirty_candidate: bool = False,
    rollback_sha: str | None = None,
    backup_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    business_date: str | None = None,
    work_dir: Path | str | None = None,
    enforce_e_drive: bool = True,
    keep_worktrees: bool = True,
) -> dict[str, Any]:
    """Isolated rehearsal: deploy candidate code on a DB copy, then read it as old code."""
    started = _now_local()
    work = Path(work_dir).resolve() if work_dir else _default_rehearsal_workdir().resolve()
    if enforce_e_drive:
        _require_e_drive(work, "work_dir")
    candidate = Path(candidate_root or DEFAULT_PROD_ROOT).resolve()
    manifest: dict[str, Any] | None = None
    if backup_dir:
        verified = verify_backup(Path(backup_dir))
        if not verified["ok"]:
            raise RollbackRefusal(
                "BACKUP_INVALID_FOR_REHEARSAL",
                "backup failed verification: "
                + "; ".join(f"{item['name']}: {item['detail']}" for item in verified["failures"][:5]),
                backup_dir=str(Path(backup_dir).resolve()),
            )
        manifest = verified["manifest"]
        candidate_sha = candidate_sha or str(manifest["deployed_sha"])
        rollback_sha = rollback_sha or str(manifest["rollback_target_sha"])
        if db_path is None:
            db_path = Path(backup_dir).resolve() / str(manifest["sqlite"]["backup_rel"])
        if business_date is None:
            business_date = str(manifest.get("business_date") or "") or None
    if candidate_sha is None:
        candidate_sha = _resolve_commit(candidate, "HEAD") or ""
    if rollback_sha is None:
        raise RollbackRefusal(
            "ROLLBACK_SHA_REQUIRED",
            "rehearsal needs --rollback-sha (or --backup-dir with a manifest)",
        )
    if db_path is None:
        raise RollbackRefusal(
            "DB_REQUIRED",
            "rehearsal needs --db <sqlite copy> (or --backup-dir with a backup DB)",
        )

    candidate = _require_repo_root(candidate)
    candidate_full = _resolve_commit(candidate, candidate_sha)
    if candidate_full is None:
        raise RollbackRefusal(
            "CANDIDATE_SHA_UNRESOLVED", f"candidate commit not found: {candidate_sha}"
        )
    current = _resolve_commit(candidate, "HEAD") or ""
    if current != candidate_full:
        raise RollbackRefusal(
            "CANDIDATE_HEAD_MISMATCH",
            "candidate root HEAD differs from --candidate-sha (run after the final merge or pass the worktree HEAD)",
            current_head=current,
            candidate_sha=candidate_full,
        )
    rollback_full = _resolve_commit(candidate, rollback_sha)
    if rollback_full is None:
        raise RollbackRefusal(
            "ROLLBACK_SHA_UNRESOLVED", f"rollback commit not found in candidate repo: {rollback_sha}"
        )
    db_source = Path(db_path).resolve()
    if not db_source.is_file():
        raise RollbackRefusal("DB_SOURCE_MISSING", f"database copy not found: {db_source}")
    if work.exists():
        raise RollbackRefusal("WORK_DIR_EXISTS", f"refusing to reuse existing work dir: {work}")
    if _is_within(work, candidate):
        raise RollbackRefusal(
            "WORK_DIR_INSIDE_CANDIDATE",
            "rehearsal work dir must be outside the candidate/production worktree",
            work_dir=str(work),
            candidate_root=str(candidate),
        )
    if manifest is not None and _is_within(work, Path(str(manifest.get("prod_root") or candidate))):
        raise RollbackRefusal("WORK_DIR_INSIDE_PROD", "rehearsal work dir must be outside production")

    entries = _status_entries(candidate)
    dirty_entries = [entry for entry in entries if entry["code"] != "??"]
    untracked_entries = _untracked_entries(entries)
    is_dirty = bool(dirty_entries or untracked_entries)
    if is_dirty and not allow_dirty_candidate:
        raise RollbackRefusal(
            "CANDIDATE_DIRTY",
            "candidate worktree has uncommitted changes; commit them or pass --allow-dirty-candidate for a pre-merge rehearsal",
            modified=[entry["path"] for entry in dirty_entries],
            untracked=[entry["path"] for entry in untracked_entries],
        )

    if business_date is None:
        business_date = _latest_business_date_from_db(db_source)
    if not business_date or not _DATE_RE.match(business_date):
        raise RollbackRefusal(
            "BUSINESS_DATE_REQUIRED",
            "rehearsal needs --business-date (or a DB with a daily_runs.business_date row)",
        )

    source_sha_before = sha256_file(db_source)
    work.mkdir(parents=True, exist_ok=False)
    evidence = work / "evidence"
    evidence.mkdir()
    (evidence / "tmp").mkdir()
    candidate_tree = work / "candidate-tree"
    rollback_tree = work / "rollback-tree"
    runtime_root = work / "runtime" / "incremental_price_audit"
    state_db = runtime_root / business_date / "state.sqlite3"
    guard_dir = work / "guard"
    guard_dir.mkdir()
    (guard_dir / "sitecustomize.py").write_text(_GUARD_SITECUSTOMIZE, encoding="utf-8")
    guard_log = evidence / "guard.log"
    guard_log.write_text("", encoding="utf-8")

    checks = Checks()
    warnings: list[str] = []
    report: dict[str, Any] = {
        "kind": "release_rollback_rehearsal",
        "tool": TOOL_NAME,
        "tool_version": TOOL_VERSION,
        "started_at": _fmt_local(started),
        "started_at_utc": _fmt_utc(started),
        "mode": "ISOLATED_REHEARSAL_READ_ONLY_OLD_CODE",
        "rollback_kind": "CODE_ONLY",
        "database_restore": "NEVER (rehearsal only reads an isolated copy)",
        "remote_writes": "NEVER",
        "work_dir": str(work),
        "evidence_dir": str(evidence),
        "candidate_root": str(candidate),
        "db_source": str(db_source),
        "business_date": business_date,
        "ok": False,
        "verdict": "REFUSED",
        "checks": [],
        "failures": [],
        "warnings": warnings,
    }

    # ---- build code snapshots --------------------------------------------
    _extract_git_archive(candidate, candidate_full, candidate_tree)
    overlay = _overlay_candidate_dirty(candidate, candidate_tree) if is_dirty else []
    candidate_digest = _tree_digest(candidate_tree)
    _extract_git_archive(candidate, rollback_full, rollback_tree)
    rollback_digest = _tree_digest(rollback_tree)
    candidate_status_script = candidate_tree / "scripts" / "incremental_price_audit.py"
    rollback_status_script = rollback_tree / "scripts" / "incremental_price_audit.py"
    snapshots_ok = candidate_status_script.is_file() and rollback_status_script.is_file()
    checks.add(
        "code_snapshots_built",
        snapshots_ok,
        f"candidate={candidate_full} files={candidate_digest['files']} digest={candidate_digest['digest'][:16]}...; "
        f"rollback={rollback_full} files={rollback_digest['files']} digest={rollback_digest['digest'][:16]}...",
    )
    report["candidate"] = {
        "root": str(candidate),
        "head": candidate_full,
        "deployed_sha_from_manifest": manifest.get("deployed_sha") if manifest else None,
        "dirty_overlay_allowed": allow_dirty_candidate,
        "dirty_tracked": [entry["path"] for entry in dirty_entries],
        "untracked": [entry["path"] for entry in untracked_entries],
        "overlay": overlay,
        "snapshot": candidate_digest,
    }
    report["rollback"] = {
        "sha": rollback_full,
        "requested": str(rollback_sha),
        "subject": _commit_subject(candidate, rollback_full),
        "snapshot": rollback_digest,
    }

    # ---- database copy + candidate code ----------------------------------
    state_db.parent.mkdir(parents=True)
    backup_record = _online_backup(db_source, state_db)
    initial_fp = _db_fingerprint(state_db)
    report["database"] = {
        "source": str(db_source),
        "source_sha256_before": source_sha_before,
        "copy_path": str(state_db),
        "copy_sha256_initial": initial_fp["sha256"],
        "copy_integrity": backup_record["integrity_check"],
        "initial_table_counts": initial_fp["table_counts"],
    }

    candidate_status = _run_candidate_status(
        candidate_tree, runtime_root, business_date, evidence, "candidate-status"
    )
    checks.add(
        "candidate_status_ok",
        candidate_status["ok"],
        f"rc={candidate_status['returncode']}" + (f"; {candidate_status['parse_error']}" if candidate_status["parse_error"] else ""),
    )

    candidate_init = _run_candidate_store_init(candidate_tree, state_db, evidence)
    checks.add(
        "candidate_store_init_ok",
        candidate_init["ok"],
        f"rc={candidate_init['returncode']}; store={((candidate_init['parsed'] or {}).get('store'))}"
        + (f"; {candidate_init['parse_error']}" if candidate_init["parse_error"] else ""),
    )

    post_init_fp = _normalise_sqlite_copy(state_db)
    candidate_status_post = _run_candidate_status(
        candidate_tree, runtime_root, business_date, evidence, "candidate-status-post-migration"
    )
    checks.add(
        "candidate_status_post_migration_ok",
        candidate_status_post["ok"],
        f"rc={candidate_status_post['returncode']} after candidate store init",
    )

    # Baseline AFTER candidate code has opened/migrated the DB.  Old-code reads
    # must leave this hash and schema byte-for-byte unchanged.
    baseline_fp = _db_fingerprint(state_db)
    baseline_tree_digest = _tree_digest(rollback_tree)
    report["database"].update(
        {
            "candidate_normalised_sha256": post_init_fp["sha256"],
            "candidate_normalised_table_counts": post_init_fp["table_counts"],
            "baseline_sha256": baseline_fp["sha256"],
            "baseline_schema_sha256": baseline_fp["schema_sha256"],
            "baseline_table_counts": baseline_fp["table_counts"],
            "baseline_journal_mode": baseline_fp["journal_mode"],
            "baseline_bytes": baseline_fp["bytes"],
        }
    )
    report["candidate"]["status_summary"] = _pick_status_fields(candidate_status["parsed"])
    report["candidate"]["status_post_migration_summary"] = _pick_status_fields(candidate_status_post["parsed"])
    report["candidate"]["store_init"] = candidate_init["parsed"]
    report["candidate"]["schema_before_init"] = initial_fp["schema_sha256"]
    report["candidate"]["schema_after_init"] = post_init_fp["schema_sha256"]

    # ---- old-code read-only runs under the guard -------------------------
    old_status = _run_old_read(
        tree=rollback_tree,
        runtime_root=runtime_root,
        business_date=business_date,
        evidence=evidence,
        guard_dir=guard_dir,
        guard_log=guard_log,
        name="old-status",
        subcommand="status",
    )
    old_lock = _run_old_read(
        tree=rollback_tree,
        runtime_root=runtime_root,
        business_date=business_date,
        evidence=evidence,
        guard_dir=guard_dir,
        guard_log=guard_log,
        name="old-lock-status",
        subcommand="lock-status",
    )
    after_fp = _db_fingerprint(state_db)
    after_tree_digest = _tree_digest(rollback_tree)
    guard_events = _read_guard_log(guard_log)
    network_attempts = [event for event in guard_events if str(event.get("kind", "")).startswith("NETWORK")]
    writable_attempts = [event for event in guard_events if str(event.get("kind", "")).startswith("WRITABLE_SQLITE")]
    report["old_code"] = {
        "status": {
            "returncode": old_status["returncode"],
            "ok": old_status["ok"],
            "summary": _pick_status_fields(old_status["parsed"]),
            "stdout_path": old_status["stdout_path"],
            "stderr_path": old_status["stderr_path"],
            "stderr_tail": old_status["stderr_tail"],
        },
        "lock_status": {
            "returncode": old_lock["returncode"],
            "ok": old_lock["ok"],
            "stdout_path": old_lock["stdout_path"],
            "stderr_path": old_lock["stderr_path"],
            "stderr_tail": old_lock["stderr_tail"],
        },
        "commands": [
            f"{sys.executable} -B <rollback-tree>/scripts/incremental_price_audit.py status --business-date {business_date} --runtime-root <work>/runtime/incremental_price_audit",
            f"{sys.executable} -B <rollback-tree>/scripts/incremental_price_audit.py lock-status --business-date {business_date} --runtime-root <work>/runtime/incremental_price_audit",
        ],
        "network_guard": {
            "log": "evidence/guard.log",
            "events": len(guard_events),
            "network_attempts": network_attempts,
            "writable_sqlite_attempts": writable_attempts,
        },
    }
    report["database"].update(
        {
            "sha256_after_old_reads": after_fp["sha256"],
            "schema_sha256_after_old_reads": after_fp["schema_sha256"],
            "table_counts_after_old_reads": after_fp["table_counts"],
            "journal_mode_after_old_reads": after_fp["journal_mode"],
            "bytes_after_old_reads": after_fp["bytes"],
            "hash_unchanged": baseline_fp["sha256"] == after_fp["sha256"],
            "schema_unchanged": baseline_fp["schema_sha256"] == after_fp["schema_sha256"],
            "table_counts_unchanged": baseline_fp["table_counts"] == after_fp["table_counts"],
            "files_after_old_reads": sorted(p.name for p in state_db.parent.iterdir()),
        }
    )

    checks.add(
        "old_status_ok",
        old_status["ok"],
        f"rc={old_status['returncode']} state={(old_status['parsed'] or {}).get('state')}; "
        f"run_id={(old_status['parsed'] or {}).get('run_id')}"
        + (f"; {old_status['parse_error']}" if old_status["parse_error"] else ""),
    )
    old_status_parsed = old_status["parsed"] or {}
    checks.add(
        "old_status_reads_existing_run",
        old_status_parsed.get("run_id") is not None
        and str(old_status_parsed.get("state") or "MISSING") != "MISSING",
        f"run_id={old_status_parsed.get('run_id')}; state={old_status_parsed.get('state')}; "
        f"business_date={old_status_parsed.get('business_date')}",
    )
    checks.add(
        "old_lock_status_ok",
        old_lock["ok"],
        f"rc={old_lock['returncode']} active={(old_lock['parsed'] or {}).get('active')}",
    )
    checks.add(
        "db_hash_unchanged_after_old_reads",
        baseline_fp["sha256"] == after_fp["sha256"],
        f"before={baseline_fp['sha256']} after={after_fp['sha256']}",
    )
    checks.add(
        "db_schema_unchanged_after_old_reads",
        baseline_fp["schema_sha256"] == after_fp["schema_sha256"]
        and baseline_fp["table_counts"] == after_fp["table_counts"],
        f"schema={after_fp['schema_sha256'][:16]}...; tables={len(after_fp['table_counts'])}",
    )
    checks.add(
        "old_code_tree_unchanged",
        baseline_tree_digest["digest"] == after_tree_digest["digest"],
        f"tree_digest={after_tree_digest['digest'][:16]}...",
    )
    checks.add(
        "no_network_calls_by_old_code",
        not network_attempts and not any(
            str(event.get("kind", "")).startswith("NETWORK") for event in guard_events
        ),
        f"network attempts={len(network_attempts)}; guard events={len(guard_events)}",
    )
    checks.add(
        "no_writable_sqlite_by_old_code",
        not writable_attempts,
        f"writable sqlite attempts={len(writable_attempts)}; guard events={len(guard_events)}",
    )
    checks.add(
        "old_code_commands_read_only",
        old_status["ok"] and old_lock["ok"],
        "only 'status' and 'lock-status' were invoked on the old tree; no write/remote subcommand",
    )
    checks.add(
        "candidate_snapshot_matches_source",
        candidate_digest["digest"] == _tree_digest(candidate_tree)["digest"],
        "candidate snapshot is stable after rehearsal",
    )
    checks.add(
        "source_db_unchanged_by_rehearsal",
        source_sha_before == sha256_file(db_source),
        f"source_db_sha256={source_sha_before}",
    )
    checks.add(
        "no_database_overwrite_used",
        True,
        "old code was never given a writable handle (guard) and only read the isolated copy; "
        "the live DB is not used by rehearsal",
    )

    report["guard"] = {
        "sitecustomize": "guard/sitecustomize.py",
        "log": "evidence/guard.log",
        "events": guard_events,
        "network_attempts": len(network_attempts),
        "writable_sqlite_attempts": len(writable_attempts),
    }
    report["failed_old_code_reads_kept_as_evidence"] = not (old_status["ok"] and old_lock["ok"])
    report["checks"] = checks.items
    report["ok"] = checks.ok
    report["verdict"] = "PASS" if checks.ok else "REFUSED"
    report["failures"] = checks.failures()
    report["finished_at"] = _fmt_local(_now_local())
    report["finished_at_utc"] = _fmt_utc(_now_local())

    if not keep_worktrees:
        for path in (candidate_tree, rollback_tree, runtime_root):
            shutil.rmtree(path, ignore_errors=True)
        report["worktrees_removed"] = True

    report["human_summary"] = _rehearsal_summary_lines(report)
    _write_json(work / "rehearsal-report.json", report)
    _write_json(evidence / "rehearsal-report.json", report)
    return report


def _pick_status_fields(parsed: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(parsed, Mapping):
        return None
    picked: dict[str, Any] = {}
    for field in _REHEARSAL_STATUS_READ_FIELDS:
        if field in parsed:
            picked[field] = parsed[field]
    final = parsed.get("final")
    if isinstance(final, Mapping):
        picked["final"] = {
            key: final.get(key)
            for key in ("pending", "computed_pending", "frozen", "finalized", "output_exists")
            if key in final
        }
    writer = parsed.get("production_writer")
    if isinstance(writer, Mapping):
        picked["production_writer_active"] = writer.get("active")
    return picked


def _latest_business_date_from_db(db_path: Path) -> str | None:
    try:
        connection = sqlite3.connect(_sqlite_readonly_uri(db_path, immutable=True), uri=True, timeout=30)
    except sqlite3.Error:
        return None
    try:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "daily_runs" not in tables:
            return None
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(daily_runs)")}
        if not {"id", "business_date"} <= columns:
            return None
        row = connection.execute(
            "SELECT business_date FROM daily_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return str(row[0]) if row and row[0] else None
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _rehearsal_summary_lines(report: Mapping[str, Any]) -> list[str]:
    status = "PASS" if report.get("ok") else "REFUSED"
    candidate = report.get("candidate") or {}
    rollback = report.get("rollback") or {}
    database = report.get("database") or {}
    guard = report.get("guard") or {}
    lines = [
        f"[{status}] CNNC isolated rollback rehearsal (old 066c40d-style code reads candidate DB copy)",
        f"  work dir: {report.get('work_dir')}",
        f"  candidate: {candidate.get('head')} dirty={bool(candidate.get('dirty_tracked') or candidate.get('untracked'))} digest={((candidate.get('snapshot') or {}).get('digest') or '')[:16]}...",
        f"  rollback : {rollback.get('sha')} digest={((rollback.get('snapshot') or {}).get('digest') or '')[:16]}...",
        f"  db copy  : {database.get('copy_path')} baseline={database.get('baseline_sha256')}",
        f"  old reads: status_ok={((report.get('old_code') or {}).get('status') or {}).get('ok')} db_hash_unchanged={database.get('hash_unchanged')}",
        f"  guard    : network_attempts={guard.get('network_attempts')} writable_sqlite_attempts={guard.get('writable_sqlite_attempts')}",
    ]
    for item in report.get("failures", [])[:20]:
        lines.append(f"  FAIL {item['name']}: {item['detail']}")
    return lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CNNC release backup / code-only rollback manifest / precheck / rehearsal",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {TOOL_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup", help="create a full release backup + manifest")
    backup.add_argument("--prod-root", default=str(DEFAULT_PROD_ROOT))
    backup.add_argument("--expected-head", required=True, help="final merged production HEAD (full SHA)")
    backup.add_argument(
        "--rollback-target",
        required=True,
        help="previous production HEAD to roll back to (e.g. 066c40d833ccb13a0ee23465f9f912710d6a5f17)",
    )
    backup.add_argument("--branch", required=True)
    backup.add_argument("--backup-dir", required=True, help="new output directory on E:")
    backup.add_argument("--business-date", default=None)
    backup.add_argument("--runtime-root", default=None)
    backup.add_argument("--release", default=RELEASE_LABEL)

    precheck = sub.add_parser("precheck", help="read-only backup + live preconditions check (JSON stdout)")
    precheck.add_argument("--backup-dir", required=True)
    precheck.add_argument("--prod-root", default=None)
    precheck.add_argument("--expected-head", default=None)
    precheck.add_argument("--expected-target", default=None)
    precheck.add_argument("--branch", default=None)
    precheck.add_argument("--runtime-root", default=None)
    precheck.add_argument("--strict-untracked", action="store_true")

    rollback = sub.add_parser("rollback", help="dry-run precheck, or --execute code-only rollback")
    rollback.add_argument("--backup-dir", required=True)
    rollback.add_argument("--prod-root", default=None)
    rollback.add_argument("--expected-head", default=None)
    rollback.add_argument("--expected-target", default=None)
    rollback.add_argument("--branch", default=None)
    rollback.add_argument("--runtime-root", default=None)
    rollback.add_argument("--strict-untracked", action="store_true")
    rollback.add_argument("--execute", action="store_true", help="actually run git reset --keep <target>")
    rollback.add_argument("--restart-dashboard-task", default=None)
    rollback.add_argument("--health-url", default=None)
    rollback.add_argument("--health-timeout", type=float, default=90.0)

    rehearsal = sub.add_parser("rehearsal", help="isolated E: rehearsal with exported snapshots + DB copy")
    rehearsal.add_argument("--candidate-root", default=str(DEFAULT_PROD_ROOT))
    rehearsal.add_argument("--candidate-sha", default=None)
    rehearsal.add_argument("--allow-dirty-candidate", action="store_true")
    rehearsal.add_argument("--rollback-sha", default=None)
    rehearsal.add_argument("--backup-dir", default=None)
    rehearsal.add_argument("--db", default=None)
    rehearsal.add_argument("--business-date", default=None)
    rehearsal.add_argument("--work-dir", default=None)
    rehearsal.add_argument("--no-keep-worktrees", action="store_true", help="delete code exports after the run")
    return parser


def _print_json(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def _print_summary(lines: Iterable[str]) -> None:
    for line in lines:
        sys.stderr.write(str(line) + "\n")
    sys.stderr.flush()


def _cmd_backup(args: argparse.Namespace) -> int:
    try:
        result = create_backup(
            prod_root=args.prod_root,
            expected_head=args.expected_head,
            rollback_target_sha=args.rollback_target,
            branch=args.branch,
            backup_dir=args.backup_dir,
            business_date=args.business_date,
            runtime_root=args.runtime_root,
            release=args.release,
            enforce_e_drive=True,
        )
    except RollbackRefusal as exc:
        _print_json(
            {
                "mode": "backup",
                "ok": False,
                "verdict": "REFUSED",
                "error_code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        )
        _print_summary([f"[REFUSED] backup: {exc.code}: {exc.message}"])
        return 2
    manifest = result["manifest"]
    summary = {
        "mode": "backup",
        "ok": True,
        "verdict": "CREATED",
        "backup_dir": str(Path(args.backup_dir).resolve()),
        "created_at": manifest["created_at"],
        "deployed_sha": manifest["deployed_sha"],
        "rollback_target_sha": manifest["rollback_target_sha"],
        "branch": manifest["branch"],
        "business_date": manifest["business_date"],
        "sqlite_sha256": manifest["sqlite"]["sha256"],
        "sqlite_integrity_check": manifest["sqlite"]["integrity_check"],
        "artifact_count": len(manifest["artifacts"]),
        "task_count": manifest["tasks"]["count"],
        "manifest_sha256": result["manifest_sha256"],
        "backup_self_check": "PASS",
    }
    _print_json(summary)
    _print_summary(
        [
            "[CREATED] CNNC release backup",
            f"  backup dir : {summary['backup_dir']}",
            f"  deployed   : {manifest['deployed_sha']}",
            f"  target     : {manifest['rollback_target_sha']}",
            f"  branch     : {manifest['branch']}",
            f"  sqlite     : sha256={manifest['sqlite']['sha256']} integrity={manifest['sqlite']['integrity_check']}",
            f"  manifest   : sha256={result['manifest_sha256']}",
        ]
    )
    return 0


def _cmd_precheck(args: argparse.Namespace) -> int:
    report = run_precheck(
        backup_dir=args.backup_dir,
        prod_root=args.prod_root,
        expected_head=args.expected_head,
        expected_target=args.expected_target,
        expected_branch=args.branch,
        runtime_root=args.runtime_root,
        strict_untracked=args.strict_untracked,
    )
    _print_json(report)
    _print_summary(report.get("human_summary") or _precheck_summary_lines(report))
    return 0 if report.get("ok") else 2


def _cmd_rollback(args: argparse.Namespace) -> int:
    if not args.execute:
        report = run_precheck(
            backup_dir=args.backup_dir,
            prod_root=args.prod_root,
            expected_head=args.expected_head,
            expected_target=args.expected_target,
            expected_branch=args.branch,
            runtime_root=args.runtime_root,
            strict_untracked=args.strict_untracked,
        )
        report["mode"] = "ROLLBACK_DRY_RUN"
        report["rollback_kind"] = "CODE_ONLY"
        report["database_restore"] = "NEVER"
        _print_json(report)
        _print_summary(report.get("human_summary") or _precheck_summary_lines(report))
        return 0 if report.get("ok") else 2
    record = execute_rollback(
        backup_dir=args.backup_dir,
        prod_root=args.prod_root,
        expected_head=args.expected_head,
        expected_target=args.expected_target,
        expected_branch=args.branch,
        runtime_root=args.runtime_root,
        strict_untracked=args.strict_untracked,
        restart_dashboard_task=args.restart_dashboard_task,
        health_url=args.health_url,
        health_timeout=args.health_timeout,
    )
    _print_json(record)
    _print_summary(record.get("human_summary") or [])
    return 0 if record.get("ok") else 2


def _cmd_rehearsal(args: argparse.Namespace) -> int:
    try:
        report = run_rehearsal(
            candidate_root=args.candidate_root,
            candidate_sha=args.candidate_sha,
            allow_dirty_candidate=args.allow_dirty_candidate,
            rollback_sha=args.rollback_sha,
            backup_dir=args.backup_dir,
            db_path=args.db,
            business_date=args.business_date,
            work_dir=args.work_dir,
            enforce_e_drive=True,
            keep_worktrees=not args.no_keep_worktrees,
        )
    except RollbackRefusal as exc:
        _print_json(
            {
                "mode": "rehearsal",
                "ok": False,
                "verdict": "REFUSED",
                "error_code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        )
        _print_summary([f"[REFUSED] rehearsal: {exc.code}: {exc.message}"])
        return 2
    _print_json(report)
    _print_summary(report.get("human_summary") or _rehearsal_summary_lines(report))
    return 0 if report.get("ok") else 2


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - non-TextIO streams
            pass
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "backup":
            return _cmd_backup(args)
        if args.command == "precheck":
            return _cmd_precheck(args)
        if args.command == "rollback":
            return _cmd_rollback(args)
        if args.command == "rehearsal":
            return _cmd_rehearsal(args)
    except RollbackRefusal as exc:
        _print_json(
            {
                "mode": args.command,
                "ok": False,
                "verdict": "REFUSED",
                "error_code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        )
        _print_summary([f"[REFUSED] {args.command}: {exc.code}: {exc.message}"])
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        _print_json(
            {
                "mode": args.command,
                "ok": False,
                "verdict": "ERROR",
                "error_type": type(exc).__name__,
                "message": str(exc)[:1500],
            }
        )
        _print_summary([f"[ERROR] {args.command}: {type(exc).__name__}: {exc}"])
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
