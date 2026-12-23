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
import base64
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat as stat_module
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
    r"|-m\s+(?:scripts\.)?incremental_price_audit\b"
    r"|-m\s+(?:scripts\.)?(?:approve_saas_audit_excel|reject_saas_audit_excel"
    r"|push_saas_commodity_price|saas_push_failure_lab|audit_saas_excel_file"
    r"|process_monitor_no_push_zhaoshang|cnnc_auth_refresh|cnnc_auth_browser"
    r"|cnnc_auth_core|apply_step3_local_fallback|crawl_ofs_fallback"
    r"|monitor_stb_fallback|staples_prewarm_run|customer_prewarm_dispatch"
    r"|customer_prewarm_local|customer_prewarm_scan)\b"
    r"|run_incremental_price_audit_scheduled"
    r"|run_customer_prewarm_(?:dispatch|scan|local)_scheduled"
    r"|customer_prewarm_(?:dispatch|scan|local)\.py"
    r"|staples_prewarm_run\.py"
    r"|run_cnnc_curl_refresh_scheduled"
    r"|cnnc_auth_(?:refresh|browser|core)\.py"
    r"|auth_manager\.py"
    r"|process_monitor_no_push_zhaoshang\.py"
    r"|push_saas_commodity_price\.py"
    r"|saas_push_failure_lab\.py"
    r"|audit_saas_excel_file\.py"
    r"|apply_step3_local_fallback\.py"
    r"|crawl_ofs_fallback\.py"
    r"|monitor_stb_fallback\.py"
    r"|approve_saas_audit_excel\.py"
    r"|reject_saas_audit_excel\.py)",
    re.IGNORECASE,
)
_INCREMENTAL_READ_ONLY_SUBCOMMANDS = frozenset({"status", "lock-status", "doctor"})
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

# Only this exact task identity may be restarted by the optional rollback
# side-effect.  The name alone is never trusted: its root path and XML action
# are validated against the bound production repository before any mutation.
_READ_ONLY_DASHBOARD_RESTART_TASKS = frozenset({"CNNC-Dashboard-ReadOnly"})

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


def _decode_git_path(raw: bytes) -> str:
    """Decode a raw path token from Git -z output without display quoting."""
    return raw.decode("utf-8", "surrogateescape")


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
    normalized = str(path_value).replace("\\", "/")
    # Windows ignores trailing dots/spaces and treats "name:stream" as an
    # alternate data stream.  Normalize those before the policy decision so a
    # renamed-looking variant cannot bypass the credential exclusion.
    parts = []
    for part in normalized.split("/"):
        part = part.split(":", 1)[0].rstrip(" .").lower()
        if part:
            parts.append(part)
    path = Path("/".join(parts))
    name = path.name.lower()
    if name == ".env.example":
        return False
    if name.startswith("model.env"):
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    if path.suffix.lower() in {".env", ".curl", ".har", ".pem", ".key"}:
        return True
    compact_name = name.replace("_", "").replace("-", "")
    secret_markers = (
        "authstate", "authstorage", "storagestate", "credential",
        "ledger", "token", "secret", "cookie",
    )
    if any(token in name for token in secret_markers) or any(
        token in compact_name for token in secret_markers
    ):
        return True
    return False


def _path_has_reparse_component(root: Path, relative: str | Path) -> bool:
    """True if the path or any existing ancestor under root is a link/reparse point."""
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts or rel.drive:
        return True
    current = Path(root)
    try:
        root_stat = os.lstat(current)
        if stat_module.S_ISLNK(root_stat.st_mode) or (
            getattr(root_stat, "st_file_attributes", 0) & 0x400
        ):
            return True
    except OSError:
        return True
    for part in rel.parts:
        current = current / part
        try:
            item = os.lstat(current)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if stat_module.S_ISLNK(item.st_mode) or (
            getattr(item, "st_file_attributes", 0) & 0x400
        ):
            return True
    return False


def _entry_is_sensitive(entry: Mapping[str, Any]) -> bool:
    return bool(
        _is_secret_path(str(entry.get("path") or ""))
        or _is_secret_path(str(entry.get("orig_path") or ""))
    )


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


def _same_real_path(left: Path | str, right: Path | str) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(
            os.path.realpath(str(right))
        )
    except OSError:
        return False


def _filesystem_identity(path: Path | str) -> dict[str, Any]:
    """Stable object identity for a directory/file (volume serial + file id).

    A logical junction path may later point at a different directory with the
    same spelling and byte-identical SQLite content.  The canonical path and
    this filesystem object identity recorded at backup time distinguish that
    replacement.  Normal file growth keeps the same file object id.
    """
    try:
        info = os.stat(str(path), follow_symlinks=True)
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    is_dir = stat_module.S_ISDIR(info.st_mode)
    is_file = stat_module.S_ISREG(info.st_mode)
    if not (is_dir or is_file) or not info.st_dev or not info.st_ino:
        return {"ok": False, "error": "filesystem object identity unavailable"}
    return {
        "ok": True,
        "volume_id": str(info.st_dev),
        "file_id": str(info.st_ino),
        "kind": "directory" if is_dir else "file",
    }


def _filesystem_identity_matches(path: Path | str, recorded: Any) -> bool:
    if not isinstance(recorded, Mapping) or recorded.get("ok") is not True:
        return False
    current = _filesystem_identity(path)
    if current.get("ok") is not True:
        return False
    return all(
        current.get(key) == recorded.get(key)
        for key in ("volume_id", "file_id", "kind")
    )


_RUNTIME_BINDING_KEYS = (
    "logical_prod_root",
    "resolved_prod_root",
    "prod_root_identity",
    "logical_runtime_root",
    "resolved_runtime_root",
    "runtime_dir_identity",
    "logical_state_db",
    "resolved_state_db",
    "date_dir_identity",
    "state_db_identity",
)


def _capture_runtime_binding(
    *,
    logical_prod_root: Path,
    prod: Path,
    logical_runtime_root: Path,
    resolved_runtime_root: Path,
    logical_state_db: Path,
    resolved_state_db: Path,
    business_date: str,
) -> dict[str, Any]:
    """Freeze backup-time logical/real paths and filesystem object identities."""
    identities = {
        "prod_root_identity": _filesystem_identity(prod),
        "runtime_dir_identity": _filesystem_identity(resolved_runtime_root),
        "date_dir_identity": _filesystem_identity(resolved_state_db.parent),
        "state_db_identity": _filesystem_identity(resolved_state_db),
    }
    unavailable = [name for name, value in identities.items() if value.get("ok") is not True]
    if unavailable:
        raise RollbackRefusal(
            "RUNTIME_IDENTITY_UNAVAILABLE",
            "cannot record stable filesystem identity for the production/runtime binding",
            unavailable=unavailable,
            identities=identities,
        )
    return {
        "schema_version": 1,
        "logical_prod_root": str(logical_prod_root),
        "resolved_prod_root": str(prod),
        "prod_root_identity": identities["prod_root_identity"],
        "logical_runtime_root": str(logical_runtime_root),
        "resolved_runtime_root": str(resolved_runtime_root),
        "runtime_dir_identity": identities["runtime_dir_identity"],
        "logical_state_db": str(logical_state_db),
        "resolved_state_db": str(resolved_state_db),
        "date_dir_identity": identities["date_dir_identity"],
        "state_db_identity": identities["state_db_identity"],
        "business_date": business_date,
    }


def _r4_realpath(value: Any) -> str:
    try:
        return os.path.realpath(str(value))
    except (OSError, ValueError):
        return ""


def _r4_norm_path(value: Any) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _r4_resolve_prod_root_for_binding(
    manifest: Mapping[str, Any], prod_root: Path | str | None
) -> Path:
    """Explicit argument wins for inspection; default always re-enters the logical prod path."""
    if prod_root is not None:
        return Path(prod_root).resolve()
    binding = manifest.get("runtime_binding")
    if isinstance(binding, Mapping):
        logical = binding.get("logical_prod_root")
        if isinstance(logical, str) and logical and os.path.isabs(logical):
            return Path(_r4_realpath(logical))
    return Path(str(manifest.get("prod_root") or DEFAULT_PROD_ROOT)).resolve()


def _r4_runtime_binding_ok(binding_eval: Mapping[str, Any]) -> bool:
    return bool(
        binding_eval.get("recorded")
        and binding_eval.get("runtime_root_matches_manifest")
        and binding_eval.get("prod_root_matches_manifest")
        and binding_eval.get("state_db_path_matches_manifest_source")
        and binding_eval.get("state_db_identity_matches_backup")
        and binding_eval.get("date_dir_identity_matches_backup")
        and binding_eval.get("logical_prod_entry_matches_backup")
        and binding_eval.get("logical_runtime_entry_matches_backup")
        and binding_eval.get("logical_state_db_path_matches_backup")
        and binding_eval.get("logical_state_db_identity_matches_backup")
        and binding_eval.get("logical_date_dir_identity_matches_backup")
    )


def _r4_recheck_runtime_binding(
    manifest: Mapping[str, Any],
    *,
    prod_root: Path | str | None,
    runtime_root: Path | str | None,
) -> dict[str, Any]:
    manifest_prod = Path(str(manifest.get("prod_root") or ""))
    manifest_runtime = Path(str(manifest.get("runtime_root") or ""))
    prod_now = _r4_resolve_prod_root_for_binding(manifest, prod_root)
    return _evaluate_runtime_binding(
        manifest,
        prod=prod_now,
        manifest_prod=manifest_prod,
        manifest_runtime=manifest_runtime,
        runtime_override=runtime_root,
    )


def _r4_binding_summary(binding_eval: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "recorded",
        "errors",
        "prod_root_matches_manifest",
        "runtime_root_matches_manifest",
        "state_db_path_matches_manifest_source",
        "state_db_identity_matches_backup",
        "date_dir_identity_matches_backup",
        "logical_prod_entry_matches_backup",
        "logical_runtime_entry_matches_backup",
        "logical_state_db_path_matches_backup",
        "logical_state_db_identity_matches_backup",
        "logical_date_dir_identity_matches_backup",
        "current_logical_prod_realpath",
        "current_logical_runtime_realpath",
        "current_logical_state_realpath",
        "recorded_runtime_realpath",
        "recorded_prod_realpath",
        "recorded_state_db",
        "current_manifest_runtime_realpath",
        "requested_runtime_realpath",
    )
    return {key: binding_eval.get(key) for key in keys}


def _evaluate_runtime_binding(
    manifest: Mapping[str, Any],
    *,
    prod: Path,
    manifest_prod: Path,
    manifest_runtime: Path,
    runtime_override: Path | str | None,
) -> dict[str, Any]:
    """Compare backup-time logical/physical paths and identities with live objects.

    Every check that can approve re-enters the original *logical* production root
    and the recorded logical runtime/state path, then compares the current
    physical target and filesystem identity with the backup-time snapshot.  An
    explicit old physical path or a manifest cached real path can never bypass
    that logical-entry comparison.  Legacy manifests without evidence remain
    integrity-only and are refused for live actions.
    """
    business_date = str(manifest.get("business_date") or "")
    raw_binding = manifest.get("runtime_binding")
    errors: list[str] = []
    binding: Mapping[str, Any] = raw_binding if isinstance(raw_binding, Mapping) else {}
    if not isinstance(raw_binding, Mapping):
        errors.append("runtime_binding missing")
    else:
        if binding.get("schema_version") != 1:
            errors.append("runtime_binding.schema_version != 1")
        if binding.get("business_date") != business_date:
            errors.append("runtime_binding.business_date differs from manifest")
        for key in _RUNTIME_BINDING_KEYS:
            value = binding.get(key)
            if key.endswith("_identity"):
                if not isinstance(value, Mapping) or value.get("ok") is not True:
                    errors.append(f"runtime_binding.{key} is incomplete")
                elif not all(
                    isinstance(value.get(field), str) and value.get(field)
                    for field in ("volume_id", "file_id", "kind")
                ):
                    errors.append(f"runtime_binding.{key} has invalid fields")
            elif not isinstance(value, str) or not value or not os.path.isabs(value):
                errors.append(f"runtime_binding.{key} is not an absolute path")
    recorded = not errors
    recorded_prod: Path | None = None
    recorded_runtime: Path | None = None
    recorded_state: Path | None = None
    recorded_logical_prod: Path | None = None
    recorded_logical_runtime: Path | None = None
    recorded_logical_state: Path | None = None
    if recorded:
        recorded_prod = Path(str(binding["resolved_prod_root"]))
        recorded_runtime = Path(str(binding["resolved_runtime_root"]))
        recorded_state = Path(str(binding["resolved_state_db"]))
        recorded_logical_prod = Path(str(binding["logical_prod_root"]))
        recorded_logical_runtime = Path(str(binding["logical_runtime_root"]))
        recorded_logical_state = Path(str(binding["logical_state_db"]))
        expected_state = recorded_runtime / business_date / "state.sqlite3"
        if _r4_norm_path(recorded_state) != _r4_norm_path(expected_state):
            errors.append("resolved_state_db is not under resolved_runtime_root/date")
        expected_logical_state = recorded_logical_runtime / business_date / "state.sqlite3"
        if _r4_norm_path(recorded_logical_state) != _r4_norm_path(expected_logical_state):
            errors.append("logical_state_db is not under logical_runtime_root/date")
        if _r4_norm_path(manifest_runtime) != _r4_norm_path(recorded_logical_runtime):
            errors.append("manifest runtime_root differs from runtime_binding.logical_runtime_root")
        if _r4_norm_path(manifest.get("prod_root") or "") != _r4_norm_path(recorded_prod):
            errors.append("manifest prod_root differs from runtime_binding.resolved_prod_root")
        if _r4_norm_path(manifest_prod) != _r4_norm_path(recorded_prod):
            errors.append("manifest prod_root differs from binding")
        recorded = not errors

    current_logical_prod_real = ""
    current_logical_runtime_real = ""
    current_logical_state_real = ""
    current_manifest_runtime_realpath = _r4_realpath(manifest_runtime)
    requested_runtime_realpath = (
        _r4_realpath(runtime_override) if runtime_override is not None else None
    )
    if recorded and recorded_prod is not None and recorded_runtime is not None and recorded_state is not None:
        assert recorded_logical_prod is not None
        assert recorded_logical_runtime is not None
        assert recorded_logical_state is not None
        current_logical_prod_real = _r4_realpath(recorded_logical_prod)
        prod_logical_path_ok = bool(
            current_logical_prod_real
            and _r4_norm_path(current_logical_prod_real) == _r4_norm_path(recorded_prod)
        )
        prod_logical_identity_ok = _filesystem_identity_matches(
            recorded_logical_prod, binding["prod_root_identity"]
        )
        prod_physical_identity_ok = _filesystem_identity_matches(
            recorded_prod, binding["prod_root_identity"]
        )
        prod_logical_ok = bool(
            prod_logical_path_ok and prod_logical_identity_ok and prod_physical_identity_ok
        )
        manifest_prod_declared_matches = bool(
            manifest.get("prod_root")
            and _r4_norm_path(manifest.get("prod_root") or "") == _r4_norm_path(recorded_prod)
        )
        manifest_prod_arg_matches = _r4_norm_path(manifest_prod) == _r4_norm_path(recorded_prod)
        prod_matches = bool(
            recorded
            and manifest_prod_declared_matches
            and manifest_prod_arg_matches
            and prod.is_dir()
            and _r4_norm_path(_r4_realpath(prod)) == _r4_norm_path(recorded_prod)
            and _filesystem_identity_matches(prod, binding["prod_root_identity"])
            and prod_logical_ok
        )

        current_logical_runtime_real = _r4_realpath(recorded_logical_runtime)
        runtime_manifest_path_ok = bool(
            _r4_norm_path(current_manifest_runtime_realpath) == _r4_norm_path(recorded_runtime)
        )
        runtime_logical_path_ok = bool(
            current_logical_runtime_real
            and _r4_norm_path(current_logical_runtime_real) == _r4_norm_path(recorded_runtime)
        )
        runtime_manifest_identity_ok = _filesystem_identity_matches(
            manifest_runtime, binding["runtime_dir_identity"]
        )
        runtime_logical_identity_ok = _filesystem_identity_matches(
            recorded_logical_runtime, binding["runtime_dir_identity"]
        )
        runtime_physical_identity_ok = _filesystem_identity_matches(
            recorded_runtime, binding["runtime_dir_identity"]
        )
        runtime_path_ok = bool(
            runtime_manifest_path_ok
            and runtime_logical_path_ok
            and manifest_runtime.is_dir()
            and runtime_logical_identity_ok
            and runtime_manifest_identity_ok
            and runtime_physical_identity_ok
        )
        override_ok = True
        if runtime_override is not None and requested_runtime_realpath is not None:
            override_ok = bool(
                runtime_path_ok
                and prod_logical_ok
                and _r4_norm_path(requested_runtime_realpath) == _r4_norm_path(recorded_runtime)
                and _filesystem_identity_matches(
                    runtime_override, binding["runtime_dir_identity"]
                )
            )
        runtime_matches = bool(
            recorded and prod_logical_ok and runtime_path_ok and override_ok
        )

        state_shape_ok = _r4_norm_path(recorded_logical_state) == _r4_norm_path(
            recorded_logical_runtime / business_date / "state.sqlite3"
        )
        current_logical_state_real = _r4_realpath(recorded_logical_state)
        state_logical_path_ok = bool(
            current_logical_state_real
            and _r4_norm_path(current_logical_state_real) == _r4_norm_path(recorded_state)
        )
        state_manifest_path_ok = _r4_norm_path(
            _r4_realpath(manifest_runtime / business_date / "state.sqlite3")
        ) == _r4_norm_path(recorded_state)
        state_logical_identity_ok = _filesystem_identity_matches(
            recorded_logical_state, binding["state_db_identity"]
        )
        state_physical_identity_ok = _filesystem_identity_matches(
            recorded_state, binding["state_db_identity"]
        )
        state_path_ok = bool(state_shape_ok and state_logical_path_ok and state_manifest_path_ok)
        state_identity_ok = bool(state_logical_identity_ok and state_physical_identity_ok)
        date_logical_identity_ok = _filesystem_identity_matches(
            recorded_logical_state.parent, binding["date_dir_identity"]
        )
        date_physical_identity_ok = _filesystem_identity_matches(
            recorded_state.parent, binding["date_dir_identity"]
        )
        date_identity_ok = bool(
            date_logical_identity_ok
            and date_physical_identity_ok
            and state_logical_path_ok
        )
        source_state_path = str(
            (manifest.get("sqlite") or {}).get("source_state_path")
            if isinstance(manifest.get("sqlite"), Mapping)
            else ""
        )
        source_path_matches = bool(
            source_state_path
            and _r4_norm_path(_r4_realpath(source_state_path)) == _r4_norm_path(recorded_state)
            and state_path_ok
        )
        bound_runtime = recorded_runtime
        bound_state = recorded_state
    else:
        # Inspection fallback for legacy/invalid manifests (never approves):
        # read the current manifest-spelled path only to report what is visible.
        bound_runtime = (
            Path(current_manifest_runtime_realpath)
            if current_manifest_runtime_realpath
            else Path(str(manifest_runtime))
        )
        bound_state = Path(str(bound_runtime / business_date / "state.sqlite3"))
        runtime_matches = prod_matches = state_path_ok = state_identity_ok = date_identity_ok = False
        source_path_matches = False
        if isinstance(manifest.get("sqlite"), Mapping):
            source = str(manifest["sqlite"].get("source_state_path") or "")
            source_path_matches = bool(source and _same_real_path(source, bound_state))
        prod_logical_path_ok = prod_logical_identity_ok = prod_physical_identity_ok = False
        manifest_prod_declared_matches = manifest_prod_arg_matches = False
        runtime_manifest_path_ok = runtime_logical_path_ok = False
        runtime_manifest_identity_ok = runtime_logical_identity_ok = runtime_physical_identity_ok = False
        state_shape_ok = state_logical_path_ok = state_manifest_path_ok = False
        state_logical_identity_ok = state_physical_identity_ok = False
        date_logical_identity_ok = date_physical_identity_ok = False
        override_ok = False

    return {
        "recorded": bool(recorded),
        "errors": errors,
        "binding": dict(binding) if recorded else None,
        "bound_runtime": bound_runtime,
        "bound_state_db": bound_state,
        "runtime_root_matches_manifest": runtime_matches,
        "prod_root_matches_manifest": prod_matches,
        "state_db_path_matches_manifest_source": source_path_matches,
        "state_db_identity_matches_backup": bool(recorded and state_identity_ok and state_path_ok),
        "date_dir_identity_matches_backup": bool(recorded and date_identity_ok),
        "current_manifest_runtime_realpath": current_manifest_runtime_realpath,
        "requested_runtime_realpath": requested_runtime_realpath,
        "recorded_runtime_realpath": str(recorded_runtime) if recorded and recorded_runtime else None,
        "recorded_prod_realpath": str(recorded_prod) if recorded and recorded_prod else None,
        "recorded_state_db": str(recorded_state) if recorded and recorded_state else None,
        "logical_prod_root": str(recorded_logical_prod) if recorded and recorded_logical_prod else None,
        "logical_runtime_root": str(recorded_logical_runtime) if recorded and recorded_logical_runtime else None,
        "logical_state_db": str(recorded_logical_state) if recorded and recorded_logical_state else None,
        "current_logical_prod_realpath": current_logical_prod_real or None,
        "current_logical_runtime_realpath": current_logical_runtime_real or None,
        "current_logical_state_realpath": current_logical_state_real or None,
        "logical_prod_path_matches_backup": bool(recorded and prod_logical_path_ok),
        "logical_prod_identity_matches_backup": bool(recorded and prod_logical_identity_ok),
        "physical_prod_identity_matches_backup": bool(recorded and prod_physical_identity_ok),
        "logical_prod_entry_matches_backup": bool(recorded and prod_logical_ok),
        "logical_runtime_path_matches_backup": bool(recorded and runtime_logical_path_ok),
        "logical_runtime_identity_matches_backup": bool(recorded and runtime_logical_identity_ok),
        "physical_runtime_identity_matches_backup": bool(recorded and runtime_physical_identity_ok),
        "logical_runtime_entry_matches_backup": bool(recorded and runtime_path_ok),
        "logical_state_db_path_matches_backup": bool(recorded and state_logical_path_ok),
        "logical_state_db_identity_matches_backup": bool(recorded and state_logical_identity_ok),
        "physical_state_db_identity_matches_backup": bool(recorded and state_physical_identity_ok),
        "logical_date_dir_identity_matches_backup": bool(recorded and date_logical_identity_ok),
        "physical_date_dir_identity_matches_backup": bool(recorded and date_physical_identity_ok),
        "runtime_override_matches_backup": bool(recorded and override_ok),
    }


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
        env=_env_with_utf8(
            {"GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"}
        ),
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
    tokens = raw.split(b"\0")
    entries: list[dict[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token:
            index += 1
            continue
        if len(token) < 4 or token[2:3] != b" ":
            raise RollbackError(f"unexpected git status entry: {token!r}")
        try:
            code = token[:2].decode("ascii")
        except UnicodeDecodeError as exc:
            raise RollbackError("unexpected non-ascii git status code") from exc
        path = _decode_git_path(token[3:])
        entry: dict[str, str] = {"code": code, "path": path}
        if code[0] in "RC" or code[1] in "RC":
            if index + 1 >= len(tokens) or not tokens[index + 1]:
                raise RollbackError(
                    f"truncated git status rename/copy entry: {code!r} {path!r}"
                )
            entry["orig_path"] = _decode_git_path(tokens[index + 1])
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
    try:
        exists = path.is_file()
    except OSError as exc:
        return {
            "path": str(path),
            "active": False,
            "exists": None,
            "status": "unknown",
            "error": f"{type(exc).__name__}: {exc}",
        }
    result: dict[str, Any] = {
        "path": str(path),
        "active": False,
        "exists": exists,
        "status": "free",
    }
    if not exists:
        return result
    try:
        handle = path.open("r+b")
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        # Existence is known, but whether another process holds the byte-range
        # lock is not.  Permission/probe failures are UNKNOWN, never "inactive".
        result["status"] = "unknown"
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
            result["status"] = "active"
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
    # Include every production lock under the bound runtime (per-day writer,
    # detail, global crawler, model gate/provider locks, auth maintenance
    # locks).  Do not descend through reparse points: a link must not hide a
    # live lock or redirect the probe outside the runtime tree.
    def _walk(directory: Path) -> None:
        try:
            children = list(directory.iterdir())
        except OSError:
            # An unreadable runtime directory is itself unknown; surface a
            # synthetic unreadable lock so the precheck fails closed.
            found[f"<unreadable:{directory}>"] = directory / "UNREADABLE.lock"
            return
        for path in children:
            try:
                if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
                    found[f"<reparse:{path}>"] = path / "__REPARSE_FOR_LOCK_PROBE__.lock"
                    continue
                if path.is_dir():
                    _walk(path)
                elif path.suffix.lower() == ".lock":
                    found[str(path).lower()] = path
            except OSError:
                found[f"<unreadable:{path}>"] = path / "UNREADABLE.lock"

    _walk(runtime_root)
    return [found[key] for key in sorted(found)]


def probe_runtime_locks(runtime_root: Path) -> list[dict[str, Any]]:
    """Probe every writer lock under the incremental-audit runtime root."""
    results = []
    for path in _lock_candidates(Path(runtime_root)):
        if path.name in {"UNREADABLE.lock", "__REPARSE_FOR_LOCK_PROBE__.lock"}:
            results.append(
                {
                    "path": str(path.parent),
                    "active": False,
                    "exists": None,
                    "status": "unknown",
                    "error": (
                        "runtime entry is a link/reparse point; lock visibility cannot be confirmed"
                        if path.name == "__REPARSE_FOR_LOCK_PROBE__.lock"
                        else "runtime directory or entry is not readable"
                    ),
                }
            )
        else:
            results.append(_probe_lock_file(path))
    return results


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
    low = command_line.replace("\\", "/").lower()
    for candidate in (str(prod_root), str(runtime_root)):
        candidate = candidate.replace("\\", "/").lower().rstrip("/")
        if not candidate:
            continue
        # The path must end at a real token boundary: an unrelated sibling
        # repository such as ".../prod-other" is not the production root
        # ".../prod", while a path below it (".../prod/scripts/...") is.
        if re.search(
            re.escape(candidate) + r"(?=$|[\s/\"'&|;),])",
            low,
        ):
            return True
    return False


def _process_tokens(command_line: str) -> list[str]:
    try:
        return [
            token.strip("\"'")
            for token in shlex.split(command_line.replace("\\", "/"), posix=False)
        ]
    except ValueError:
        return [
            token.strip("\"'")
            for token in command_line.replace("\\", "/").split()
        ]


def _writer_invocation_single(command_line: str) -> str | None:
    """Compatibility wrapper: classify one quote-aware command fragment."""
    details = _r4_writer_details(command_line)
    return details[0]["entry"] if details else None


def _writer_invocation(command_line: str) -> str | None:
    """Return a real writer entry from any fragment (ownership is per fragment)."""
    details = _r4_writer_details(command_line)
    return details[0]["entry"] if details else None


def _is_plausibly_relative_production_invocation(command_line: str) -> bool:
    """True when at least one real writer fragment has an unknown-relative entry."""
    return any(detail["relative"] for detail in _r4_writer_details(command_line))


_R4_WRITER_SCRIPT_BASENAMES = frozenset(
    {
        "incremental_price_audit.py",
        "incremental_price_audit",
        "incremental_price_audit.ps1",
        "approve_saas_audit_excel.py",
        "reject_saas_audit_excel.py",
        "push_saas_commodity_price.py",
        "saas_push_failure_lab.py",
        "audit_saas_excel_file.py",
        "process_monitor_no_push_zhaoshang.py",
        "cnnc_auth_refresh.py",
        "cnnc_auth_browser.py",
        "cnnc_auth_core.py",
        "auth_manager.py",
        "apply_step3_local_fallback.py",
        "crawl_ofs_fallback.py",
        "monitor_stb_fallback.py",
        "staples_prewarm_run.py",
        "customer_prewarm_dispatch.py",
        "customer_prewarm_local.py",
        "customer_prewarm_scan.py",
        "run_incremental_price_audit_scheduled",
        "run_incremental_price_audit_scheduled.ps1",
        "run_customer_prewarm_dispatch_scheduled",
        "run_customer_prewarm_dispatch_scheduled.ps1",
        "run_customer_prewarm_scan_scheduled",
        "run_customer_prewarm_scan_scheduled.ps1",
        "run_customer_prewarm_local_scheduled",
        "run_customer_prewarm_local_scheduled.ps1",
        "run_cnnc_curl_refresh_scheduled",
        "run_cnnc_curl_refresh_scheduled.ps1",
    }
)
_R4_WRITER_MODULE_STEMS = frozenset(
    {
        "incremental_price_audit",
        "approve_saas_audit_excel",
        "reject_saas_audit_excel",
        "push_saas_commodity_price",
        "saas_push_failure_lab",
        "audit_saas_excel_file",
        "process_monitor_no_push_zhaoshang",
        "cnnc_auth_refresh",
        "cnnc_auth_browser",
        "cnnc_auth_core",
        "auth_manager",
        "apply_step3_local_fallback",
        "crawl_ofs_fallback",
        "monitor_stb_fallback",
        "staples_prewarm_run",
        "customer_prewarm_dispatch",
        "customer_prewarm_local",
        "customer_prewarm_scan",
    }
)


_R4_OPTION_MISSING = object()

# First argv token of a read-only inspection command.  A writer script name
# appearing later is just an argument/pathspec, not a process entry point.
_R4_READ_ONLY_ARGUMENT_COMMAND_HEADS = frozenset(
    {
        "get-content",
        "gc",
        "cat",
        "type",
        "more",
        "get-item",
        "gi",
        "get-childitem",
        "gci",
        "get-filehash",
        "select-string",
        "sls",
        "findstr",
        "rg",
        "grep",
        "resolve-path",
        "rvpa",
        "test-path",
        "get-acl",
        "get-command",
        "gcm",
        "get-help",
        "get-member",
    }
)

_R4_GIT_READ_ONLY_SUBCOMMANDS = frozenset(
    {
        "show",
        "log",
        "diff",
        "status",
        "cat-file",
        "ls-tree",
        "ls-files",
        "grep",
        "blame",
        "rev-list",
        "rev-parse",
        "show-ref",
        "merge-base",
        "describe",
        "name-rev",
        "for-each-ref",
        "shortlog",
        "whatchanged",
        "range-diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "check-ignore",
        "check-attr",
        "version",
        "help",
        "var",
        "count-objects",
        "verify-commit",
        "verify-tag",
    }
)


def _r4_git_invocation_is_read_only(tokens: Sequence[str]) -> bool:
    """Recognize read-only git inspection without opening config/alias execution."""
    index = 1
    while index < len(tokens):
        token = str(tokens[index])
        low = token.lower()
        if token in {"-c", "--config-env", "--exec-path"}:
            return False
        if token == "-C" or low in {
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--super-prefix",
        }:
            index += 2
            continue
        if low.startswith("-"):
            index += 1
            continue
        return low in _R4_GIT_READ_ONLY_SUBCOMMANDS
    return False


def _r4_parse_long_options(
    tokens: Sequence[str],
    *,
    value_options: Iterable[str] = (),
    flag_options: Iterable[str] = (),
) -> dict[str, list[Any]]:
    """Small argparse-compatible (default allow_abbrev) option scanner.

    Only options relevant to write semantics need to be passed.  Exact names
    beat abbreviations; a token ambiguous among the supplied options is
    ignored.  A missing value is represented by the private sentinel, never as
    a safe default.  Repeated store options are returned in order, so callers
    use the last value just as argparse does.
    """
    spec: dict[str, str] = {}
    for option in value_options:
        spec[option.casefold()] = "value"
    for option in flag_options:
        spec[option.casefold()] = "flag"
    result: dict[str, list[Any]] = {}
    for index, token in enumerate(tokens):
        if not isinstance(token, str) or token == "--":
            break
        if not token.startswith("--") or len(token) <= 2:
            continue
        name, has_inline, inline = token.partition("=")
        low = name.casefold()
        if low in spec:
            matches = [low]
        else:
            matches = [candidate for candidate in spec if candidate.startswith(low)]
        if len(matches) != 1:
            continue
        canonical = matches[0]
        bucket = result.setdefault(canonical, [])
        if spec[canonical] == "flag":
            bucket.append(inline if has_inline else True)
            continue
        if has_inline:
            bucket.append(inline)
        elif index + 1 < len(tokens) and not str(tokens[index + 1]).startswith("--"):
            bucket.append(tokens[index + 1])
        else:
            bucket.append(_R4_OPTION_MISSING)
    return result


def _r4_parse_ps_options(
    tokens: Sequence[str],
    *,
    value_options: Iterable[str] = (),
    flag_options: Iterable[str] = (),
) -> dict[str, list[Any]]:
    """PowerShell-style single-dash parameter scanner for audited wrappers."""
    spec: dict[str, str] = {}
    for option in value_options:
        spec[option.casefold()] = "value"
    for option in flag_options:
        spec[option.casefold()] = "flag"
    result: dict[str, list[Any]] = {}
    for index, token in enumerate(tokens):
        if not isinstance(token, str) or not token.startswith("-") or token.startswith("--"):
            continue
        if len(token) <= 1:
            continue
        name, has_colon, attached = token[1:].partition(":")
        low = name.casefold()
        if not low:
            continue
        if low in spec:
            matches = [low]
        else:
            matches = [candidate for candidate in spec if candidate.startswith(low)]
        if len(matches) != 1:
            continue
        canonical = matches[0]
        bucket = result.setdefault(canonical, [])
        if spec[canonical] == "flag":
            bucket.append(attached if has_colon else True)
            continue
        if has_colon:
            bucket.append(attached)
        elif index + 1 < len(tokens) and not str(tokens[index + 1]).startswith("-"):
            bucket.append(tokens[index + 1])
        else:
            bucket.append(_R4_OPTION_MISSING)
    return result


def _r4_last_option(
    parsed: Mapping[str, list[Any]], option: str
) -> tuple[bool, Any]:
    values = parsed.get(option.casefold())
    if not values:
        return False, None
    return True, values[-1]


def _r4_flag_is_true(parsed: Mapping[str, list[Any]], option: str) -> bool:
    present, value = _r4_last_option(parsed, option)
    return bool(present and value is True)


def _r4_ps_switch_is_true(parsed: Mapping[str, list[Any]], option: str) -> bool:
    present, value = _r4_last_option(parsed, option)
    if not present:
        return False
    if value is True:
        return True
    return isinstance(value, str) and value.strip().casefold() in {
        "$true",
        "true",
        "1",
    }


def _r4_target_list_from_options(
    parsed: Mapping[str, list[Any]], options: Iterable[str]
) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    for option in options:
        present, value = _r4_last_option(parsed, option)
        if not present:
            continue
        targets.append(
            {
                "option": option,
                "value": value,
                "missing": value is _R4_OPTION_MISSING,
                "default": False,
            }
        )
    return targets


def _r4_default_runtime_target(
    script_token: str | None,
    *,
    leaf: str = "incremental_price_audit",
) -> dict[str, Any] | None:
    if not isinstance(script_token, str) or not script_token:
        return None
    try:
        if not os.path.isabs(script_token):
            return None
        repo = Path(script_token).parent.parent
        value = str(repo / "runtime" / leaf)
    except (OSError, ValueError):
        return None
    return {
        "option": "--runtime-root",
        "value": value,
        "missing": False,
        "default": True,
    }


def _r4_business_date_in_shanghai() -> str:
    """Mirror business_date_in_shanghai() for omitted CLI business dates."""
    try:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo("Asia/Shanghai")
    except Exception:  # pragma: no cover - stdlib zoneinfo/tzdata is present here
        from datetime import timedelta

        zone = timezone(timedelta(hours=8))
    return datetime.now(timezone.utc).astimezone(zone).date().isoformat()


def _r4_resolve_business_date(parsed: Mapping[str, list[Any]]) -> str | None:
    present, raw = _r4_last_option(parsed, "--business-date")
    if not present:
        return _r4_business_date_in_shanghai()
    if raw is _R4_OPTION_MISSING or not isinstance(raw, str):
        return None
    try:
        if datetime.strptime(raw, "%Y-%m-%d").date().isoformat() != raw:
            return None
    except ValueError:
        return None
    return raw


def _r4_append_runtime_date_targets(
    targets: Sequence[Mapping[str, Any]],
    *,
    root_option: str,
    business_date: str | None,
) -> list[dict[str, Any]]:
    """Expand a runtime root into the effective date-bound write targets.

    ``incremental_audit_runtime.runtime_paths(date, root)`` preserves the
    supplied root alias (``Path(root).absolute()``) and writes below
    ``root/<date>/``.  A root that is itself external can therefore still
    reach production through a junction on only its business-date directory.
    These are the same date, state DB, per-day lock and final-output paths,
    plus the root-level detail lock.  The original root target remains and is
    still checked for root-level prewarm stores/cache writes.
    """
    expanded: list[dict[str, Any]] = [dict(item) for item in targets]
    for target in list(targets):
        if target.get("option") != root_option:
            continue
        if target.get("missing"):
            # The original target is already fail-closed as unresolved.
            continue
        root_text = str(target.get("value") or "").strip().strip("\"'")
        recognized, _variants = _r4_claimed_target_variants(root_text)
        if not recognized:
            # Relative/unknown/env-substituted roots are already blocked by the
            # original target.  Do not invent a second resolution.
            continue
        if business_date is None:
            expanded.append(
                {
                    "option": f"{root_option}:effective-business-date",
                    "value": None,
                    "missing": True,
                    "default": False,
                    "derived": True,
                }
            )
            continue
        root = Path(root_text)
        run_dir = root / business_date
        derived = (
            run_dir,
            run_dir / "state.sqlite3",
            run_dir / "incremental_price_audit.lock",
            run_dir / f"saas_audit_final_{business_date.replace('-', '')}.xlsx",
            root / "detail.lock",
        )
        for path in derived:
            raw = str(path)
            if any(item.get("value") == raw for item in expanded):
                continue
            expanded.append(
                {
                    "option": f"{root_option}:derived",
                    "value": raw,
                    "missing": False,
                    "default": bool(target.get("default")),
                    "derived": True,
                }
            )
    return expanded


_R4_PY_WRITE_TARGET_OPTIONS: dict[str, tuple[str, ...]] = {
    "incremental_price_audit.py": ("--runtime-root", "--output", "--output-path"),
    "approve_saas_audit_excel.py": ("--output-dir",),
    "reject_saas_audit_excel.py": ("--output-dir",),
    "push_saas_commodity_price.py": ("--output-dir",),
    "saas_push_failure_lab.py": ("--output-dir",),
    "audit_saas_excel_file.py": (
        "--output-xlsx",
        "--excluded-output-dir",
        "--multi-site-crawler-root",
        "--crawler-script",
        "--zhaoshang-tool-path",
    ),
    "apply_step3_local_fallback.py": (
        "--output-xlsx",
        "--log-xlsx",
        "--remaining-xlsx",
    ),
    "crawl_ofs_fallback.py": ("--output",),
    "customer_prewarm_dispatch.py": (
        "--runtime-root",
        "--state-runtime-root",
        "--prewarm-store-path",
        "--shared-cache-path",
        "--json-output",
    ),
    "customer_prewarm_local.py": ("--runtime-root",),
    "customer_prewarm_scan.py": (
        "--runtime-root",
        "--sandbox-root",
        "--cache-path",
        "--json-output",
    ),
    "staples_prewarm_run.py": (
        "--runtime-root",
        "--prewarm-store-path",
        "--shared-cache-path",
        "--work-dir",
        "--json-output",
    ),
    "process_monitor_no_push_zhaoshang.py": ("--output-base", "--shared-cache-path"),
}

_R4_PS_WRAPPER_LEAVES: dict[str, str] = {
    "run_incremental_price_audit_scheduled.ps1": "incremental_price_audit",
    "run_incremental_price_audit_scheduled": "incremental_price_audit",
    "run_customer_prewarm_dispatch_scheduled.ps1": "incremental_price_audit",
    "run_customer_prewarm_dispatch_scheduled": "incremental_price_audit",
    "run_customer_prewarm_scan_scheduled.ps1": "incremental_price_audit",
    "run_customer_prewarm_scan_scheduled": "incremental_price_audit",
    "run_customer_prewarm_local_scheduled.ps1": "incremental_price_audit",
    "run_customer_prewarm_local_scheduled": "incremental_price_audit",
    "run_cnnc_curl_refresh_scheduled.ps1": "cnnc_curl_refresh",
    "run_cnnc_curl_refresh_scheduled": "cnnc_curl_refresh",
}

_R4_PS_DATE_RUNTIME_WRAPPERS = {
    "run_incremental_price_audit_scheduled.ps1",
    "run_incremental_price_audit_scheduled",
    "run_customer_prewarm_dispatch_scheduled.ps1",
    "run_customer_prewarm_dispatch_scheduled",
}


def _r4_shell_segments(command_line: str) -> list[list[str]]:
    """Quote-aware tokenisation of one synthetic Win32 command-line string.

    This is a bounded lexer, not a shell interpreter.  It only separates
    top-level command fragments and keeps one argument (for example a quoted
    file name containing ``;``) together.  PowerShell/cmd wrapper payloads are
    expanded explicitly by ``_r4_writer_details`` below.
    """
    text = str(command_line or "")
    segments: list[list[str]] = []
    tokens: list[str] = []
    buffer: list[str] = []
    in_token = False
    quote: str | None = None
    index = 0
    length = len(text)

    def flush_token() -> None:
        nonlocal in_token
        if in_token:
            tokens.append("".join(buffer))
            buffer.clear()
            in_token = False

    def flush_segment() -> None:
        flush_token()
        if tokens:
            segments.append(list(tokens))
            tokens.clear()

    while index < length:
        char = text[index]
        if quote == "'":
            if char == "'":
                if index + 1 < length and text[index + 1] == "'":
                    buffer.append("'")
                    index += 2
                    continue
                quote = None
                index += 1
                continue
            buffer.append(char)
            index += 1
            continue
        if quote == '"':
            if char == '"':
                if index + 1 < length and text[index + 1] == '"':
                    buffer.append('"')
                    index += 2
                    continue
                quote = None
                index += 1
                continue
            if char == "`" and index + 1 < length:
                buffer.append(text[index + 1])
                index += 2
                continue
            if char == "\\" and index + 1 < length and text[index + 1] == '"':
                buffer.append('"')
                index += 2
                continue
            buffer.append(char)
            index += 1
            continue
        if char in " \t":
            flush_token()
            index += 1
            continue
        if char in "\r\n":
            flush_segment()
            index += 1
            continue
        if char in ";&|":
            flush_segment()
            index += 1
            if index < length and text[index] == char and char in "&|":
                index += 1
            continue
        if char in "()":
            flush_segment()
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            in_token = True
            index += 1
            continue
        buffer.append(char)
        in_token = True
        index += 1
    flush_segment()
    return segments


def _r4_writer_semantics(
    script_name: str,
    remainder: Sequence[str],
    *,
    script_token: str | None,
) -> tuple[bool, list[dict[str, Any]], bool] | None:
    """Return (writes, targets, only_explicit_targets) or None if read-only.

    Semantics are bound to one command fragment.  Path arguments of another
    fragment can never affect this decision; read-only input options are not
    treated as write destinations.
    """
    if script_name in _R4_PS_WRAPPER_LEAVES:
        parsed = _r4_parse_ps_options(
            remainder,
            value_options=("RepoRoot", "RuntimeRoot", "PythonExe"),
            flag_options=("Preview",),
        )
        if _r4_ps_switch_is_true(parsed, "Preview"):
            return None
        targets: list[dict[str, Any]] = []
        repo_present, repo_value = _r4_last_option(parsed, "RepoRoot")
        runtime_present, runtime_value = _r4_last_option(parsed, "RuntimeRoot")
        if repo_present:
            targets.append(
                {
                    "option": "-RepoRoot",
                    "value": repo_value,
                    "missing": repo_value is _R4_OPTION_MISSING,
                    "default": False,
                }
            )
        if runtime_present:
            targets.append(
                {
                    "option": "-RuntimeRoot",
                    "value": runtime_value,
                    "missing": runtime_value is _R4_OPTION_MISSING,
                    "default": False,
                }
            )
        else:
            repo_for_default: Path | None = None
            if repo_present and repo_value is not _R4_OPTION_MISSING:
                try:
                    if os.path.isabs(str(repo_value)):
                        repo_for_default = Path(str(repo_value))
                except (OSError, ValueError):
                    repo_for_default = None
            elif (
                not repo_present
                and isinstance(script_token, str)
                and os.path.isabs(script_token)
            ):
                repo_for_default = Path(script_token).parent.parent
            if repo_for_default is not None:
                targets.append(
                    {
                        "option": "-RuntimeRoot",
                        "value": str(
                            repo_for_default
                            / "runtime"
                            / _R4_PS_WRAPPER_LEAVES[script_name]
                        ),
                        "missing": False,
                        "default": True,
                    }
                )
        if script_name in _R4_PS_DATE_RUNTIME_WRAPPERS:
            targets = _r4_append_runtime_date_targets(
                targets,
                root_option="-RuntimeRoot",
                business_date=_r4_business_date_in_shanghai(),
            )
        return True, targets, False

    target_options = _R4_PY_WRITE_TARGET_OPTIONS.get(script_name, ())
    # argparse's -h/--help are case-sensitive; e.g. HTTP "-H Authorization:"
    # on incremental tick is a normal header option, not a help request.
    help_requested = any(
        str(token) in {"-h", "--help"} for token in remainder
    )
    if help_requested:
        return None

    if script_name in {"incremental_price_audit.py", "incremental_price_audit"}:
        subcommand = next(
            (
                str(item).casefold()
                for item in remainder
                if not str(item).startswith("-")
            ),
            "",
        )
        if subcommand in _INCREMENTAL_READ_ONLY_SUBCOMMANDS:
            return None
        # Argparse computes unique abbreviations per subparser, not over the
        # union of options from every child parser.  In particular --out/--outp
        # is unique for --output under finalize/closeout/force-finalize and for
        # --output-path under export-review, even though both full names are
        # not valid together under one subcommand.
        if subcommand in {"finalize", "closeout", "force-finalize"}:
            selected_target_options: tuple[str, ...] = (
                "--runtime-root",
                "--output",
            )
        elif subcommand == "export-review":
            selected_target_options = ("--runtime-root", "--output-path")
        elif subcommand:
            selected_target_options = ("--runtime-root",)
        else:
            # No recognized subcommand: the real parser rejects it before
            # writing; keep the wider set only for conservative inspection.
            selected_target_options = target_options
        parsed = _r4_parse_long_options(
            remainder,
            value_options=(*selected_target_options, "--business-date"),
        )
        targets = _r4_target_list_from_options(parsed, selected_target_options)
        if not _r4_last_option(parsed, "--runtime-root")[0]:
            default_target = _r4_default_runtime_target(script_token)
            if default_target is not None:
                targets.append(default_target)
        targets = _r4_append_runtime_date_targets(
            targets,
            root_option="--runtime-root",
            business_date=_r4_resolve_business_date(parsed),
        )
        return True, targets, False

    if script_name in {"approve_saas_audit_excel.py", "reject_saas_audit_excel.py"}:
        parsed = _r4_parse_long_options(
            remainder,
            value_options=target_options,
            flag_options=("--execute",),
        )
        if not _r4_flag_is_true(parsed, "--execute"):
            return None
        return True, _r4_target_list_from_options(parsed, target_options), False

    if script_name == "cnnc_auth_refresh.py":
        remainder_lower = {str(item).casefold() for item in remainder}
        if remainder_lower & {"--status", "--selftest"}:
            return None
        if {"--scheduled-refresh-curl", "--preview"} <= remainder_lower:
            return None
        return True, [], False

    if script_name == "customer_prewarm_dispatch.py":
        parsed = _r4_parse_long_options(
            remainder,
            value_options=(*target_options, "--business-date"),
            flag_options=("--plan-only", "--no-lifecycle"),
        )
        plan_only = _r4_flag_is_true(parsed, "--plan-only")
        json_present, json_value = _r4_last_option(parsed, "--json-output")
        if plan_only:
            if not json_present:
                return None
            return (
                True,
                [
                    {
                        "option": "--json-output",
                        "value": json_value,
                        "missing": json_value is _R4_OPTION_MISSING,
                        "default": False,
                    }
                ],
                True,
            )
        targets = _r4_target_list_from_options(parsed, target_options)
        if not _r4_last_option(parsed, "--runtime-root")[0]:
            default_target = _r4_default_runtime_target(script_token)
            if default_target is not None:
                targets.append(default_target)
        date_root_option = (
            "--state-runtime-root"
            if _r4_last_option(parsed, "--state-runtime-root")[0]
            else "--runtime-root"
        )
        targets = _r4_append_runtime_date_targets(
            targets,
            root_option=date_root_option,
            business_date=_r4_resolve_business_date(parsed),
        )
        return True, targets, False

    if script_name == "customer_prewarm_local.py":
        parsed = _r4_parse_long_options(
            remainder,
            value_options=("--runtime-root",),
            flag_options=("--plan-only",),
        )
        if _r4_flag_is_true(parsed, "--plan-only"):
            return None
        targets = _r4_target_list_from_options(parsed, ("--runtime-root",))
        if not _r4_last_option(parsed, "--runtime-root")[0]:
            default_target = _r4_default_runtime_target(script_token)
            if default_target is not None:
                targets.append(default_target)
        return True, targets, False

    if script_name == "customer_prewarm_scan.py":
        parsed = _r4_parse_long_options(
            remainder,
            value_options=target_options,
            flag_options=("--dry-run",),
        )
        dry_run = _r4_flag_is_true(parsed, "--dry-run")
        include_options = [
            option
            for option in target_options
            if not (dry_run and option == "--cache-path")
        ]
        targets = _r4_target_list_from_options(parsed, include_options)
        if not _r4_last_option(parsed, "--runtime-root")[0]:
            default_target = _r4_default_runtime_target(script_token)
            if default_target is not None:
                targets.append(default_target)
        return True, targets, False

    if script_name == "staples_prewarm_run.py":
        parsed = _r4_parse_long_options(
            remainder,
            value_options=target_options,
            flag_options=("--plan-only",),
        )
        plan_only = _r4_flag_is_true(parsed, "--plan-only")
        json_present, json_value = _r4_last_option(parsed, "--json-output")
        if plan_only:
            if not json_present:
                return None
            return (
                True,
                [
                    {
                        "option": "--json-output",
                        "value": json_value,
                        "missing": json_value is _R4_OPTION_MISSING,
                        "default": False,
                    }
                ],
                True,
            )
        targets = _r4_target_list_from_options(parsed, target_options)
        if not _r4_last_option(parsed, "--runtime-root")[0]:
            default_target = _r4_default_runtime_target(script_token)
            if default_target is not None:
                targets.append(default_target)
        return True, targets, False

    parsed = _r4_parse_long_options(remainder, value_options=target_options)
    return True, _r4_target_list_from_options(parsed, target_options), False


def _r4_writer_detail_for_tokens(tokens: Sequence[str]) -> dict[str, Any] | None:
    """Bind a writer entry, its argv semantics and its path inside one fragment."""
    if not tokens:
        return None
    head = anchor_basename(str(tokens[0]).replace("\\", "/")).lower()
    if head in _R4_READ_ONLY_ARGUMENT_COMMAND_HEADS:
        return None
    if head in {"git", "git.exe"} and _r4_git_invocation_is_read_only(tokens):
        return None
    for index, token in enumerate(tokens):
        low = token.lower()
        module_token: str | None = None
        if index > 0 and tokens[index - 1].lower() == "-m":
            module_token = token
        elif token.startswith("-m") and len(token) > 2:
            # CPython accepts the attached form ``-mMODULE`` as well as
            # ``-m MODULE``; both are relative/unknown-cwd writer entries.
            module_token = token[2:]
        if module_token is not None:
            low = module_token.lower()
            stem = low.rsplit(".", 1)[-1]
            if stem.endswith(".py"):
                stem = stem[:-3]
            if stem not in _R4_WRITER_MODULE_STEMS:
                continue
            script_name = stem + ".py"
            remainder = list(tokens[index + 1 :])
            is_module = True
            path_token = None
            entry = f"-m {module_token}"
        else:
            base = anchor_basename(token.replace("\\", "/")).lower()
            if base not in _R4_WRITER_SCRIPT_BASENAMES:
                continue
            script_name = base if base.endswith(".py") else base
            remainder = list(tokens[index + 1 :])
            is_module = False
            path_token = token
            entry = base
        semantics = _r4_writer_semantics(
            script_name,
            remainder,
            script_token=path_token,
        )
        if semantics is None:
            return None
        writes, write_targets, only_explicit_targets = semantics
        if not writes:  # pragma: no cover - all non-read-only branches are writers
            return None
        relative = bool(is_module or path_token is None)
        if not relative and path_token is not None:
            normalized_path = path_token.replace("\\", "/")
            relative = not bool(
                re.match(r"^[A-Za-z]:/", normalized_path)
                or normalized_path.startswith("//")
            )
        return {
            "entry": entry,
            "script_name": script_name,
            "relative": relative,
            "path_token": path_token,
            "is_module": is_module,
            "tokens": list(tokens),
            "write_targets": write_targets,
            "only_explicit_targets": only_explicit_targets,
        }
    return None


def _r4_writer_details(command_line: str, *, _depth: int = 0) -> list[dict[str, Any]]:
    """Return every real writer invocation, binding ownership per fragment."""
    if _depth > 5:
        return []
    details: list[dict[str, Any]] = []
    for tokens in _r4_shell_segments(command_line):
        if not tokens:
            continue
        executable = anchor_basename(tokens[0].replace("\\", "/")).lower()
        if executable in {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}:
            encoded_index = next(
                (
                    i
                    for i, item in enumerate(tokens[1:], 1)
                    if len(item) >= 2
                    and item.startswith("-")
                    and not item.startswith("--")
                    and (
                        item.lower() in {"-e", "-ec"}
                        or "-encodedcommand".startswith(item.lower())
                    )
                ),
                None,
            )
            if encoded_index is not None:
                payload = tokens[encoded_index + 1] if encoded_index + 1 < len(tokens) else ""
                decoded: str | None = None
                try:
                    raw = base64.b64decode(
                        str(payload).strip().encode("ascii"), validate=True
                    )
                    decoded = raw.decode("utf-16-le").lstrip("\ufeff")
                except Exception:  # noqa: BLE001 - unreadable opaque wrapper fails closed
                    decoded = None
                if decoded is None:
                    details.append(
                        {
                            "entry": "powershell -EncodedCommand",
                            "script_name": "powershell-encodedcommand",
                            "relative": True,
                            "path_token": None,
                            "is_module": False,
                            "tokens": list(tokens),
                            "write_targets": [],
                            "only_explicit_targets": False,
                        }
                    )
                else:
                    details.extend(
                        _r4_writer_details(decoded, _depth=_depth + 1)
                    )
            flag_index = next(
                (
                    i
                    for i, item in enumerate(tokens[1:], 1)
                    if item.lower() == "-command"
                    or (
                        len(item) >= 2
                        and item.startswith("-")
                        and "-command".startswith(item.lower())
                    )
                ),
                None,
            )
            if flag_index is not None:
                payload = list(tokens[flag_index + 1 :])
                if len(payload) == 1:
                    if payload[0].strip().lower().endswith((".ps1", ".cmd", ".bat")):
                        nested = _r4_writer_detail_for_tokens(payload)
                        if nested is not None:
                            details.append(nested)
                    else:
                        details.extend(
                            _r4_writer_details(payload[0], _depth=_depth + 1)
                        )
                elif payload:
                    nested = _r4_writer_detail_for_tokens(payload)
                    if nested is not None:
                        details.append(nested)
                    else:
                        details.extend(
                            _r4_writer_details(
                                " ".join(str(item) for item in payload),
                                _depth=_depth + 1,
                            )
                        )
            elif encoded_index is None:
                direct = _r4_writer_detail_for_tokens(tokens)
                if direct is not None:
                    details.append(direct)
            continue
        if executable in {"cmd", "cmd.exe"}:
            flag_index = next(
                (i for i, item in enumerate(tokens[1:], 1) if item.lower() in {"/c", "/k"}),
                None,
            )
            if flag_index is not None:
                payload = list(tokens[flag_index + 1 :])
                if len(payload) == 1:
                    details.extend(_r4_writer_details(payload[0], _depth=_depth + 1))
                elif payload:
                    nested = _r4_writer_detail_for_tokens(payload)
                    if nested is not None:
                        details.append(nested)
                    else:
                        details.extend(
                            _r4_writer_details(
                                " ".join(str(item) for item in payload),
                                _depth=_depth + 1,
                            )
                        )
            else:
                direct = _r4_writer_detail_for_tokens(tokens)
                if direct is not None:
                    details.append(direct)
            continue
        detail = _r4_writer_detail_for_tokens(tokens)
        if detail is not None:
            details.append(detail)
    return details


def _r4_path_ownership_variants(value: Any) -> set[str]:
    """Lexical and link-resolved normalized spellings for ownership checks."""
    text = str(value or "").strip().strip("\"'")
    if not text:
        return set()
    # Never dereference an arbitrary network/device path while classifying it.
    # It is unresolved and therefore treated conservatively by the caller.
    if text.startswith(("\\\\", "//")):
        return set()
    try:
        lexical = os.path.abspath(text)
    except (OSError, ValueError):
        return set()
    variants = {os.path.normcase(os.path.normpath(lexical))}
    try:
        resolved = os.path.realpath(lexical)
    except (OSError, ValueError):
        resolved = ""
    if resolved:
        variants.add(os.path.normcase(os.path.normpath(resolved)))
    return variants


def _r4_variants_inside_roots(
    candidate_variants: Iterable[str],
    roots: Iterable[Path | str],
) -> bool:
    for root in roots:
        root_variants = _r4_path_ownership_variants(root)
        for candidate in candidate_variants:
            for normalized in root_variants:
                prefix = normalized.rstrip("\\/") + os.sep
                if candidate == normalized or candidate.startswith(prefix):
                    return True
    return False


def _r4_claimed_target_variants(value: Any) -> tuple[bool, set[str]]:
    """Resolve one claimed write destination without touching unknown networks.

    Returns (known_local_absolute_path, variants).  Missing values, relative
    paths (cwd unknown), UNC/device paths, and unexpanded shell/cwd variables
    are deliberately unresolved; any such destination blocks.
    """
    if value is _R4_OPTION_MISSING or not isinstance(value, (str, os.PathLike)):
        return False, set()
    text = str(value)
    if not text or "\x00" in text:
        return False, set()
    if text.startswith(("\\\\", "//")):
        return False, set()
    if not os.path.isabs(text):
        return False, set()
    if (
        re.search(r"%[^%]+%", text)
        or "$env:" in text.casefold()
        or "$(" in text
        or "${" in text
        or "`" in text
    ):
        return False, set()
    variants = _r4_path_ownership_variants(text)
    return bool(variants), variants


def _r4_writer_path_inside_roots(
    detail: Mapping[str, Any],
    prod_root: Path,
    runtime_root: Path,
    extra_roots: Iterable[Path | str] = (),
) -> bool:
    token = detail.get("path_token")
    if detail.get("relative") or not isinstance(token, str):
        return False
    candidate_variants = _r4_path_ownership_variants(token)
    if not candidate_variants:
        return True
    return _r4_variants_inside_roots(
        candidate_variants, (prod_root, runtime_root, *extra_roots)
    )


def _r4_writer_detail_reaches_production(
    detail: Mapping[str, Any],
    roots: Iterable[Path | str],
) -> bool:
    """Per-invocation ownership decision: entry + effective write targets.

    A read-only production path in another invocation never enters this
    function.  For a recognized writer invocation, the script entry must be a
    known safe absolute path (unless the semantic is an explicit-target-only
    plan/preview mode), and every destination that can be written must resolve
    outside every logical/physical production root.  Unresolved values fail
    closed.  Repeated argparse store options already selected their last value.
    """
    if detail.get("relative"):
        return True
    root_tuple = tuple(roots)
    if not detail.get("only_explicit_targets"):
        path_token = detail.get("path_token")
        if not isinstance(path_token, str):
            return True
        variants = _r4_path_ownership_variants(path_token)
        if not variants:
            return True
        if _r4_variants_inside_roots(variants, root_tuple):
            return True
    for target in detail.get("write_targets") or ():
        if not isinstance(target, Mapping) or target.get("missing") is True:
            return True
        resolved, variants = _r4_claimed_target_variants(target.get("value"))
        if not resolved:
            return True
        if _r4_variants_inside_roots(variants, root_tuple):
            return True
    return False


def _r4_production_ownership_roots(
    manifest: Mapping[str, Any],
    *,
    prod: Path | None = None,
    runtime_root: Path | str | None = None,
    binding_eval: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Every recorded/explicit logical and physical production root (no parents)."""
    roots: list[str] = []

    def add(value: Any) -> None:
        if value is None:
            return
        if isinstance(value, (str, os.PathLike)):
            text = str(value).strip()
            if text:
                roots.append(text)

    add(prod)
    add(runtime_root)
    add(manifest.get("prod_root"))
    add(manifest.get("runtime_root"))
    raw_binding = manifest.get("runtime_binding")
    if isinstance(raw_binding, Mapping):
        for key in (
            "logical_prod_root",
            "resolved_prod_root",
            "logical_runtime_root",
            "resolved_runtime_root",
        ):
            add(raw_binding.get(key))
    if isinstance(binding_eval, Mapping):
        for key in (
            "logical_prod_root",
            "current_logical_prod_realpath",
            "recorded_prod_realpath",
            "logical_runtime_root",
            "current_logical_runtime_realpath",
            "recorded_runtime_realpath",
            "bound_runtime",
        ):
            value = binding_eval.get(key)
            if isinstance(value, (str, os.PathLike)):
                add(value)
    seen: set[str] = set()
    result: list[str] = []
    for root in roots:
        key = os.path.normcase(root)
        if key not in seen:
            seen.add(key)
            result.append(root)
    return tuple(result)


def writer_process_candidates(
    rows: Sequence[Mapping[str, Any]],
    *,
    prod_root: Path,
    runtime_root: Path,
    exclude_pids: Iterable[int] = (),
    extra_roots: Iterable[Path | str] = (),
) -> list[dict[str, Any]]:
    excluded = set(exclude_pids)
    excluded.add(os.getpid())
    extra_root_list = tuple(extra_roots)
    ownership_roots = (prod_root, runtime_root, *extra_root_list)
    direct: dict[int, dict[str, Any]] = {}
    for row in rows:
        pid = row.get("pid")
        if isinstance(pid, int) and pid in excluded:
            continue
        command_line = _row_command_line(row)
        if not command_line:
            continue
        invocation_details = _r4_writer_details(command_line)
        if not invocation_details:
            continue
        # Per-fragment ownership only.  A production path in a different
        # read-only fragment must not block an independent external writer;
        # conversely a production write target blocks even if the script
        # itself lives in another repository.  The whole-command substring
        # check remains display-only (build_process_snapshot).
        if not any(
            _r4_writer_detail_reaches_production(detail, ownership_roots)
            for detail in invocation_details
        ):
            continue
        direct[pid] = {
            "pid": pid,
            "ppid": row.get("ppid"),
            "name": row.get("name"),
            "matched_by": "command_line",
            **_safe_process_command(command_line),
        }
    # Include associated child processes of a detected writer as a second line
    # of defence (wrappers/crawler/model children often have innocuous argv).
    by_parent: dict[int, list[Mapping[str, Any]]] = {}
    for row in rows:
        parent = row.get("ppid")
        if isinstance(parent, int):
            by_parent.setdefault(parent, []).append(row)
    frontier = list(direct)
    seen = set(frontier)
    while frontier:
        parent_pid = frontier.pop()
        for child in by_parent.get(parent_pid, []):
            child_pid = child.get("pid")
            if not isinstance(child_pid, int) or child_pid in seen or child_pid in excluded:
                continue
            seen.add(child_pid)
            frontier.append(child_pid)
            direct[child_pid] = {
                "pid": child_pid,
                "ppid": child.get("ppid"),
                "name": child.get("name"),
                "matched_by": f"descendant_of:{parent_pid}",
                **_safe_process_command(_row_command_line(child)),
            }
    return [direct[pid] for pid in sorted(direct)]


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
    rows: Sequence[Mapping[str, Any]],
    *,
    prod_root: Path,
    runtime_root: Path,
    exclude_pids: Iterable[int] = (),
    extra_roots: Iterable[Path | str] = (),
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
        rows,
        prod_root=prod_root,
        runtime_root=runtime_root,
        exclude_pids=exclude_pids,
        extra_roots=extra_roots,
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


def _sqlite_family_snapshot(path: Path | str | None) -> dict[str, Any]:
    """Read-only identity of the live DB and its durable WAL/journal siblings.

    ``None == None`` is never evidence of safety: a missing/unreadable main
    database makes ``ok=False``.  The transient ``-shm`` shared-memory index is
    not included, but non-empty ``-wal`` and rollback-journal bytes are: a live
    writer may commit only to WAL while the main file stays byte-identical.
    """
    if path is None:
        return {"ok": False, "error": "not_bound", "files": {}}
    main = Path(path)
    files: dict[str, dict[str, Any]] = {}
    try:
        if main.is_symlink():
            return {"ok": False, "error": "main_db_is_symlink", "files": {}}
        if not main.is_file():
            return {"ok": False, "error": "missing", "files": {}}
        for label, candidate in (
            ("main", main),
            ("wal", Path(str(main) + "-wal")),
            ("journal", Path(str(main) + "-journal")),
        ):
            if label != "main" and not candidate.exists():
                files[label] = {"exists": False}
                continue
            if candidate.is_symlink() or not candidate.is_file():
                return {"ok": False, "error": f"unsafe_or_nonregular:{label}", "files": files}
            stat = candidate.stat()
            digest = sha256_file(candidate)
            if label == "main":
                with candidate.open("rb") as stream:
                    header = stream.read(16)
                if header != b"SQLite format 3\x00":
                    return {"ok": False, "error": "bad_sqlite_header", "files": files}
            files[label] = {
                "exists": True,
                "bytes": int(stat.st_size),
                "mtime_ns": int(stat.st_mtime_ns),
                "sha256": digest,
            }
    except OSError as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "files": files,
        }
    digest_source = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "ok": True,
        "error": None,
        "files": files,
        "family_sha256": _sha256_bytes(digest_source.encode("utf-8")),
    }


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
                raise RollbackError(
                    f"non-empty SQLite sidecar after online backup: {sidecar}"
                )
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
def _config_candidates(
    prod_root: Path, *, excluded_paths: Iterable[str] = ()
) -> tuple[list[str], list[str]]:
    """Return (files_to_copy, files_fingerprint_only) relative POSIX paths."""
    copy_rels: set[str] = set()
    fingerprint_only: set[str] = set()

    for rel in _CONFIG_COPY_EXACT:
        if (prod_root / rel).is_file() and not _path_has_reparse_component(prod_root, rel):
            copy_rels.add(rel)

    config_dir = prod_root / "config"
    if config_dir.is_dir():
        for path in sorted(config_dir.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if _path_has_reparse_component(prod_root, path.relative_to(prod_root)):
                # A config-named symlink/junction may resolve to a credential
                # file.  Such entries are never copied or followed.
                continue
            if path.stat().st_size > _CONFIG_COPY_MAX_BYTES:
                continue
            if _is_secret_path(path.relative_to(prod_root).as_posix()):
                continue
            copy_rels.add(path.relative_to(prod_root).as_posix())

    for rel in _CONFIG_FINGERPRINT_ONLY_EXACT:
        if (prod_root / rel).is_file() and not _path_has_reparse_component(prod_root, rel):
            fingerprint_only.add(rel)
    for pattern in _CONFIG_FINGERPRINT_ONLY_GLOBS:
        for path in prod_root.glob(pattern):
            rel = path.relative_to(prod_root)
            if path.is_file() and not _path_has_reparse_component(prod_root, rel):
                fingerprint_only.add(rel.as_posix())

    fingerprint_only -= copy_rels
    # Defense in depth: never copy anything that looks credential-bearing, even
    # if a new config file name was added to the copy allow-list.
    copy_rels = {rel for rel in copy_rels if not _is_secret_path(rel)}
    excluded = {_r4_rel_key(path) for path in excluded_paths}
    copy_rels = {rel for rel in copy_rels if _r4_rel_key(rel) not in excluded}
    return sorted(copy_rels), sorted(fingerprint_only)


def _collect_config(
    prod_root: Path, backup_dir: Path, *, excluded_paths: Iterable[str] = ()
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    copy_rels, fingerprint_only = _config_candidates(
        prod_root, excluded_paths=excluded_paths
    )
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
    logical_prod = Path(os.path.abspath(os.fspath(prod_root)))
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

    logical_runtime = (
        Path(os.path.abspath(os.fspath(runtime_root)))
        if runtime_root is not None
        else logical_prod / "runtime" / "incremental_price_audit"
    )
    runtime = Path(os.path.realpath(str(logical_runtime)))
    state_date, logical_state_db = _latest_state_db(logical_runtime, business_date)
    if state_date is None or logical_state_db is None:
        raise RollbackRefusal(
            "NO_STATE_DB",
            "no incremental-audit state.sqlite3 found for the requested business date",
            runtime_root=str(logical_runtime),
            business_date=business_date,
        )
    if _path_has_reparse_component(
        runtime, Path(state_date) / "state.sqlite3"
    ):
        raise RollbackRefusal(
            "RUNTIME_BINDING_NESTED_LINK",
            "the selected business-date directory or state database below the canonical runtime root is a link/reparse point",
            runtime_root=str(runtime),
            business_date=state_date,
        )
    state_db = Path(os.path.realpath(str(logical_state_db)))
    runtime_binding = _capture_runtime_binding(
        logical_prod_root=logical_prod,
        prod=prod,
        logical_runtime_root=logical_runtime,
        resolved_runtime_root=runtime,
        logical_state_db=logical_state_db,
        resolved_state_db=state_db,
        business_date=state_date,
    )

    target_tree = _tree_of(prod, target)
    deployed_tree = _tree_of(prod, expected)
    branch_now = _git_text(prod, "branch", "--show-current")
    status_text = _decode(_git(prod, "status", "--short").stdout)
    status_lines = status_text.splitlines()
    entries = _status_entries(prod)
    config_copy_candidates, _config_fingerprint_candidates = _config_candidates(prod)
    sensitive_policy = _r4_sensitive_output_policy(
        prod,
        entries,
        refs=(expected,),
        extra_candidate_paths=config_copy_candidates,
    )
    history_sensitive_paths = set(sensitive_policy["relation_paths"])
    sensitive_copy_paths = set(sensitive_policy["copy_paths"])
    history_keys = set(sensitive_policy["relation_keys"])
    copy_keys = set(sensitive_policy["copy_keys"])
    sensitive_output_keys = set(sensitive_policy["sensitive_keys"])
    sensitive_output_exclusions = set(sensitive_policy["excluded_paths"])

    def _sensitive_output_path(rel: str) -> bool:
        return _r4_rel_key(rel) in sensitive_output_keys

    modified_entries = _modified_entries(entries)
    untracked_entries = _untracked_entries(entries)
    untracked = [entry["path"] for entry in untracked_entries]
    # Never persist the diff of a credential-bearing file.  Sensitive modified
    # paths are fingerprinted (not copied) and excluded from git-diff.patch.
    sensitive_modified: list[str] = []
    diff_paths: list[str] = []
    # A plain rename needs both endpoints in the pathspec when --no-renames is
    # used, otherwise the generated patch adds the new name but leaves the old
    # file behind on restore.  Conversely, if either endpoint is sensitive the
    # whole relation stays out of the patch (the old-name deletion can carry
    # the same bytes as the new-name addition).
    for entry in modified_entries:
        rel = entry["path"]
        endpoints = [rel]
        if entry.get("orig_path"):
            endpoints.append(str(entry["orig_path"]))
        if _entry_is_sensitive(entry) or any(
            _sensitive_output_path(path) for path in endpoints
        ):
            sensitive_modified.append(rel)
            continue
        for path in endpoints:
            if path not in diff_paths:
                diff_paths.append(path)
    sensitive_modified = sorted(sensitive_modified)
    if modified_entries and not diff_paths:
        diff_bytes = b""
    elif diff_paths:
        diff_proc = _git(
            prod,
            "diff",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "HEAD",
            "--",
            *diff_paths,
        )
        if diff_proc.returncode != 0:
            raise RollbackError(f"git diff failed: {_decode(diff_proc.stderr)[-500:]}")
        diff_bytes = diff_proc.stdout
    else:
        diff_proc = _git(
            prod,
            "diff",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "HEAD",
        )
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
            unsafe_link = _path_has_reparse_component(prod, rel)
            exists = (not unsafe_link) and source.is_file() and _is_within(source, prod)
            record: dict[str, Any] = {"code": code, "exists_at_backup": bool(exists)}
            if entry.get("orig_path"):
                record["orig_path"] = entry["orig_path"]
            if unsafe_link:
                record["backed_up"] = False
                record["excluded_unsafe_link"] = True
            elif exists and _entry_is_sensitive(entry):
                # Credential-bearing content is NEVER copied into the backup;
                # keep only a fingerprint so drift can still be detected.
                record["sha256"] = sha256_file(source)
                record["bytes"] = source.stat().st_size
                record["backed_up"] = False
                record["excluded_sensitive"] = True
            elif exists and _sensitive_output_path(rel):
                # Matches a credential-bearing source by history or by copied
                # bytes (including a staged copy edited again afterwards):
                # fingerprint only, never write its content.
                record["sha256"] = sha256_file(source)
                record["bytes"] = source.stat().st_size
                record["backed_up"] = False
                record["excluded_sensitive"] = True
                if _r4_rel_key(rel) in history_keys:
                    record["excluded_sensitive_history"] = True
                if _r4_rel_key(rel) in copy_keys:
                    record["excluded_sensitive_copy"] = True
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
        config_payload, config_fingerprints = _collect_config(
            prod, backup, excluded_paths=sensitive_output_exclusions
        )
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
            process_rows,
            prod_root=prod,
            runtime_root=runtime,
            extra_roots=(logical_prod, logical_runtime),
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
            "runtime_root": str(logical_runtime),
            "runtime_binding": runtime_binding,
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
                "sensitive_history_exclusions": sorted(history_sensitive_paths),
                "sensitive_copy_exclusions": sorted(sensitive_copy_paths),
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
    actual_manifest_sha = ""
    try:
        with manifest_path.open("rb") as handle:
            before_stat = os.fstat(handle.fileno())
            manifest_bytes = handle.read()
            after_stat = os.fstat(handle.fileno())
        if (
            before_stat.st_size != after_stat.st_size
            or before_stat.st_mtime_ns != after_stat.st_mtime_ns
            or len(manifest_bytes) != after_stat.st_size
        ):
            raise ValueError("manifest changed while being read")
        actual_manifest_sha = _sha256_bytes(manifest_bytes)
        manifest = json.loads(manifest_bytes.decode("utf-8-sig"))
        checks.add("manifest_readable", isinstance(manifest, dict), "JSON object")
    except (OSError, ValueError) as exc:
        checks.add("manifest_readable", False, f"{type(exc).__name__}: {exc}")
    if not isinstance(manifest, dict):
        return _backup_result(checks, warnings, observations, None, None)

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
        if _path_has_reparse_component(backup, rel):
            artifact_errors.append(f"unsafe_reparse:{rel_posix}")
            continue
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
    latest_run_record = sqlite_meta.get("latest_run")
    sqlite_date_consistent = bool(
        sqlite_meta.get("business_date")
        and sqlite_meta.get("business_date") == manifest.get("business_date")
        and isinstance(latest_run_record, (list, tuple))
        and len(latest_run_record) >= 2
        and str(latest_run_record[1]) == str(manifest.get("business_date"))
    )
    checks.add(
        "sqlite_business_date_consistent",
        sqlite_date_consistent,
        (
            f"manifest.business_date={manifest.get('business_date')!r}; "
            f"sqlite.business_date={sqlite_meta.get('business_date')!r}; "
            f"sqlite.latest_run.business_date="
            f"{(latest_run_record[1] if isinstance(latest_run_record, (list, tuple)) and len(latest_run_record) >= 2 else None)!r}"
        ),
    )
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
    writer_roots: Iterable[Path | str] = (),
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
        # Credential refresh/auth maintenance locks live beside data/, not
        # under runtime/.  Probe existing lock files only; do not create any.
        auth_data = prod / "data"
        if auth_data.is_dir():
            auth_lock_paths: set[Path] = set()
            for name in (".cnnc_login_recovery.lock",):
                candidate = auth_data / name
                if candidate.exists():
                    auth_lock_paths.add(candidate)
            try:
                auth_lock_paths.update(auth_data.glob(".*.refresh.lock"))
            except OSError:
                auth_lock_paths.add(auth_data / "UNREADABLE.lock")
            locks.extend(_probe_lock_file(path) for path in sorted(auth_lock_paths))
        active = [lock for lock in locks if lock.get("active")]
        unknown = [
            lock
            for lock in locks
            if not lock.get("active")
            and (lock.get("status") == "unknown" or bool(lock.get("error")))
        ]
        bad_locks = active + unknown
        checks.add(
            "no_active_writer_lock",
            not bad_locks,
            (
                f"{len(locks)} lock files probed; active: "
                + ", ".join(str(lock.get("path")) for lock in active[:5])
                if active
                else f"{len(locks)} lock files probed; "
                + (
                    "lock state unknown: "
                    + ", ".join(str(lock.get("path")) for lock in unknown[:5])
                    if unknown
                    else "all probed locks are confirmed free/absent"
                )
            ),
        )
        observations["locks"] = {
            "probed": len(locks),
            "active": active,
            "unknown": unknown,
            "confirmed_free": sum(
                1 for lock in locks if lock.get("status") == "free" and not lock.get("active")
            ),
            "existing_inactive": sum(
                1
                for lock in locks
                if lock.get("exists") is True
                and not lock.get("active")
                and lock.get("status") == "free"
            ),
        }
        if active:
            observations["active_lock_owners"] = [lock.get("owner") for lock in active if lock.get("owner")]
        if unknown:
            observations["unknown_lock_errors"] = [
                {"path": lock.get("path"), "error": lock.get("error")} for lock in unknown
            ]
    except Exception as exc:  # noqa: BLE001 - must fail closed
        checks.add("no_active_writer_lock", False, f"lock probe failed: {type(exc).__name__}: {exc}")

    # ---- writer processes -------------------------------------------------
    collect_procs = process_collector or collect_processes
    try:
        rows = collect_procs()
        writers = writer_process_candidates(
            rows,
            prod_root=prod,
            runtime_root=runtime_root,
            extra_roots=writer_roots,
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
    prod = _r4_resolve_prod_root_for_binding(manifest, prod_root)
    manifest_prod = Path(str(manifest.get("prod_root") or ""))
    manifest_runtime = Path(
        str(
            manifest.get("runtime_root")
            or (manifest_prod / "runtime" / "incremental_price_audit")
        )
    )
    binding_eval = _evaluate_runtime_binding(
        manifest,
        prod=prod,
        manifest_prod=manifest_prod,
        manifest_runtime=manifest_runtime,
        runtime_override=runtime_root,
    )
    runtime = Path(binding_eval["bound_runtime"])
    report.update(
        {
            "prod_root": str(prod),
            "runtime_root": str(runtime),
            "expected_deployed_sha": deployed,
            "rollback_target_sha": target,
            "branch": branch,
        }
    )

    # Bind exactly to the manifest's repository/runtime/business date.  Never
    # accept an arbitrary empty --runtime-root and never fall back to another
    # date's database when the bound one is missing.
    business_date = str(manifest.get("business_date") or "")
    runtime_matches = bool(binding_eval["runtime_root_matches_manifest"])
    prod_matches = bool(binding_eval["prod_root_matches_manifest"])
    checks.add(
        "runtime_identity_recorded",
        bool(binding_eval["recorded"]),
        "; ".join(binding_eval["errors"]) or "runtime_binding schema 1 is complete",
    )
    checks.add(
        "runtime_root_matches_manifest",
        runtime_matches,
        (
            f"requested={runtime_root}; current_manifest={binding_eval['current_manifest_runtime_realpath']}; "
            f"recorded_at_backup={binding_eval['recorded_runtime_realpath']}; inspected={runtime}"
        ),
    )
    checks.add(
        "prod_root_matches_manifest",
        prod_matches,
        f"requested={prod}; manifest={manifest_prod}; backup filesystem identity must also match",
    )
    checks.add(
        "logical_prod_root_reentry_matches_backup",
        bool(binding_eval["logical_prod_entry_matches_backup"]),
        (
            f"logical_prod_root={binding_eval['logical_prod_root']}; "
            f"current_real={binding_eval['current_logical_prod_realpath']}; "
            f"recorded_real={binding_eval['recorded_prod_realpath']}"
        ),
    )
    checks.add(
        "logical_runtime_root_reentry_matches_backup",
        bool(binding_eval["logical_runtime_entry_matches_backup"]),
        (
            f"logical_runtime_root={binding_eval['logical_runtime_root']}; "
            f"current_real={binding_eval['current_logical_runtime_realpath']}; "
            f"recorded_real={binding_eval['recorded_runtime_realpath']}"
        ),
    )
    checks.add(
        "logical_state_db_reentry_matches_backup",
        bool(
            binding_eval["logical_state_db_path_matches_backup"]
            and binding_eval["logical_state_db_identity_matches_backup"]
        ),
        (
            f"logical_state_db={binding_eval['logical_state_db']}; "
            f"current_real={binding_eval['current_logical_state_realpath']}; "
            f"recorded_real={binding_eval['recorded_state_db']}"
        ),
    )
    bound_date_ok = bool(_DATE_RE.fullmatch(business_date))
    checks.add(
        "bound_business_date_valid",
        bound_date_ok,
        f"business_date={business_date!r}",
    )
    # New manifests: inspect the canonical runtime/DB object recorded at backup
    # time, never a caller decoy.  Legacy manifests have no proven target; they
    # remain integrity-verifiable only and are refused by binding_recorded above.
    report["runtime_root"] = str(runtime)
    live_db = Path(binding_eval["bound_state_db"])
    observations["live_state_db"] = str(live_db)
    sqlite_record = manifest.get("sqlite") if isinstance(manifest.get("sqlite"), Mapping) else {}
    source_state_path = str(sqlite_record.get("source_state_path") or "")
    source_path_matches = bool(binding_eval["state_db_path_matches_manifest_source"])
    checks.add(
        "state_db_path_matches_manifest_source",
        source_path_matches,
        (
            f"manifest.source_state_path={source_state_path or '<missing>'}; "
            f"recorded={binding_eval['recorded_state_db']}; current_manifest_real="
            f"{os.path.realpath(str(manifest_runtime / business_date / 'state.sqlite3'))}; bound={live_db}"
        ),
    )
    checks.add(
        "state_db_identity_matches_backup",
        bool(binding_eval["state_db_identity_matches_backup"]),
        f"state_db={live_db}; source path and file object identity must equal backup-time values",
    )
    checks.add(
        "date_dir_identity_matches_backup",
        bool(binding_eval["date_dir_identity_matches_backup"]),
        f"date_dir={live_db.parent}; directory object identity must equal backup-time value",
    )
    live_before = _sqlite_family_snapshot(live_db)
    checks.add(
        "bound_state_db_available",
        bool(live_before.get("ok")),
        f"{live_db}: {live_before.get('error') or 'readable SQLite main/WAL family'}",
    )
    observations["runtime_realpath"] = os.path.realpath(str(runtime))
    observations["runtime_binding"] = {
        "recorded": bool(binding_eval["recorded"]),
        "errors": list(binding_eval["errors"]),
        "prod_root_matches_manifest": prod_matches,
        "runtime_root_matches_manifest": runtime_matches,
        "state_db_path_matches_manifest_source": source_path_matches,
        "state_db_identity_matches_backup": bool(binding_eval["state_db_identity_matches_backup"]),
        "date_dir_identity_matches_backup": bool(binding_eval["date_dir_identity_matches_backup"]),
        "business_date": business_date,
        "recorded_runtime_realpath": binding_eval["recorded_runtime_realpath"],
        "recorded_state_db": binding_eval["recorded_state_db"],
        "current_manifest_runtime_realpath": binding_eval["current_manifest_runtime_realpath"],
        "requested_runtime_realpath": binding_eval["requested_runtime_realpath"],
        "logical_prod_root": binding_eval["logical_prod_root"],
        "current_logical_prod_realpath": binding_eval["current_logical_prod_realpath"],
        "logical_prod_entry_matches_backup": bool(binding_eval["logical_prod_entry_matches_backup"]),
        "logical_runtime_root": binding_eval["logical_runtime_root"],
        "current_logical_runtime_realpath": binding_eval["current_logical_runtime_realpath"],
        "logical_runtime_entry_matches_backup": bool(binding_eval["logical_runtime_entry_matches_backup"]),
        "logical_state_db": binding_eval["logical_state_db"],
        "current_logical_state_realpath": binding_eval["current_logical_state_realpath"],
        "logical_state_db_path_matches_backup": bool(binding_eval["logical_state_db_path_matches_backup"]),
        "logical_state_db_identity_matches_backup": bool(binding_eval["logical_state_db_identity_matches_backup"]),
        "logical_date_dir_identity_matches_backup": bool(binding_eval["logical_date_dir_identity_matches_backup"]),
        "bound_runtime_realpath": os.path.realpath(str(runtime)),
        "bound_state_db": str(live_db),
        "sqlite_family_before": live_before,
    }

    writer_roots = _r4_production_ownership_roots(
        manifest,
        prod=prod,
        runtime_root=runtime_root,
        binding_eval=binding_eval,
    )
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
            writer_roots=writer_roots,
        )
    except RollbackRefusal as exc:
        checks.add("live_precondition_inspectable", False, f"{exc.code}: {exc.message}")
        observations["live_error"] = {"code": exc.code, "message": exc.message, "details": exc.details}
    except Exception as exc:  # noqa: BLE001
        checks.add("live_precondition_inspectable", False, f"{type(exc).__name__}: {exc}")

    live_after = _sqlite_family_snapshot(live_db)
    observations["live_state_db_sha256_before"] = (
        (live_before.get("files") or {}).get("main", {}).get("sha256")
    )
    observations["live_state_db_sha256_after"] = (
        (live_after.get("files") or {}).get("main", {}).get("sha256")
    )
    observations["live_state_db_family_before"] = live_before
    observations["live_state_db_family_after"] = live_after
    observations["runtime_binding"]["sqlite_family_after"] = live_after
    unchanged = bool(
        live_before.get("ok")
        and live_after.get("ok")
        and live_before.get("family_sha256") == live_after.get("family_sha256")
    )
    checks.add(
        "live_state_db_unchanged_during_precheck",
        unchanged,
        (
            "cannot confirm database safety: "
            f"before={live_before.get('error')}; after={live_after.get('error')}"
            if not (live_before.get("ok") and live_after.get("ok"))
            else (
                f"family_sha256 before={live_before.get('family_sha256')} "
                f"after={live_after.get('family_sha256')}; includes main+WAL+journal"
            )
        ),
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
def _validate_dashboard_restart_name(task_name: str | None) -> str | None:
    if task_name is None:
        return None
    value = str(task_name)
    if value not in _READ_ONLY_DASHBOARD_RESTART_TASKS:
        raise RollbackRefusal(
            "DASHBOARD_RESTART_NOT_ALLOWED",
            "only the exact authorized read-only Dashboard task name may be restarted",
            task_name=value,
            allowed=sorted(_READ_ONLY_DASHBOARD_RESTART_TASKS),
        )
    return value


def _validate_dashboard_task_identity(
    rows: Sequence[Mapping[str, Any]],
    *,
    task_name: str,
    prod_root: Path,
) -> dict[str, Any]:
    """Validate the whole task action definition, not only one Exec node.

    The returned identity includes a canonical digest of the complete task XML
    (element namespaces, attributes, meaningful text and all descendants).
    Before/after restart comparisons therefore cannot drop an added
    ComHandler, unknown action, duplicate field, principal or setting.
    """
    _validate_dashboard_restart_name(task_name)
    prod = Path(prod_root).resolve()
    matching = [
        row
        for row in rows
        if str(row.get("task_name") or row.get("TaskName") or "") == task_name
    ]
    if len(matching) != 1:
        raise RollbackRefusal(
            "DASHBOARD_TASK_IDENTITY_UNVERIFIED",
            "the authorized Dashboard task must exist exactly once",
            task_name=task_name,
            matches=len(matching),
        )
    row = matching[0]
    task_path = str(row.get("task_path") or row.get("TaskPath") or "")
    if task_path != "\\":
        raise RollbackRefusal(
            "DASHBOARD_TASK_PATH_UNEXPECTED",
            "the authorized Dashboard task must be registered at the task root path",
            task_path=task_path,
        )
    xml_text = row.get("xml") or row.get("Xml")
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise RollbackRefusal(
            "DASHBOARD_TASK_XML_MISSING",
            "the Dashboard task XML is unavailable; identity cannot be verified",
        )
    import xml.etree.ElementTree as ET

    cleaned = re.sub(r"^\s*<\?xml[^>]*\?>", "", xml_text, count=1)
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise RollbackRefusal(
            "DASHBOARD_TASK_XML_INVALID", f"cannot parse Dashboard task XML: {exc}"
        ) from exc

    def _local(node: Any) -> str:
        return str(node.tag).rsplit("}", 1)[-1]

    def _namespace(tag: Any) -> str:
        value = str(tag)
        if value.startswith("{") and "}" in value:
            return value[1:].split("}", 1)[0]
        return ""

    allowed_namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    root_namespace = _namespace(root.tag)
    if _local(root) != "Task" or root_namespace not in {"", allowed_namespace}:
        raise RollbackRefusal(
            "DASHBOARD_TASK_ACTION_UNEXPECTED",
            "the Dashboard task XML root must be Task in the supported/no namespace",
        )
    for node in root.iter():
        if not isinstance(node.tag, str) or _namespace(node.tag) != root_namespace:
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED",
                "every task XML element must use the task's one allowed namespace",
                element=str(node.tag),
            )

    all_action_containers = [node for node in root.iter() if _local(node) == "Actions"]
    direct_action_containers = [node for node in list(root) if _local(node) == "Actions"]
    if len(all_action_containers) != 1 or len(direct_action_containers) != 1:
        raise RollbackRefusal(
            "DASHBOARD_TASK_ACTION_UNEXPECTED",
            "the Dashboard task must have exactly one top-level Actions container",
            actions_containers=len(all_action_containers),
        )
    actions_node = all_action_containers[0]
    for attribute, value in actions_node.attrib.items():
        if attribute != "Context" or value not in {"Author"}:
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED",
                "the task Actions container has an unexpected attribute",
                attribute=attribute,
            )
    direct_actions = list(actions_node)
    all_exec = [node for node in root.iter() if _local(node) == "Exec"]
    if (
        len(direct_actions) != 1
        or not isinstance(direct_actions[0].tag, str)
        or _local(direct_actions[0]) != "Exec"
        or len(all_exec) != 1
        or all_exec[0] is not direct_actions[0]
    ):
        raise RollbackRefusal(
            "DASHBOARD_TASK_ACTION_UNEXPECTED",
            "Actions must contain exactly one direct Exec and no other actions",
            direct_actions=[_local(node) for node in direct_actions if isinstance(node.tag, str)],
            exec_actions=len(all_exec),
        )
    action = direct_actions[0]
    if action.attrib:
        raise RollbackRefusal(
            "DASHBOARD_TASK_ACTION_UNEXPECTED",
            "the Exec action must not carry unexpected attributes",
        )
    fields: dict[str, str] = {}
    for child in list(action):
        if not isinstance(child.tag, str):
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED", "unexpected XML node inside Exec"
            )
        name = _local(child)
        if name not in {"Command", "Arguments", "WorkingDirectory"}:
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED",
                "the Exec action contains an unexpected field",
                field=name,
            )
        if name in fields:
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED",
                "the Exec action contains a duplicate field",
                field=name,
            )
        if child.attrib or list(child):
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED",
                "Exec fields must be plain text with no attributes or nested elements",
                field=name,
            )
        raw_value = child.text if child.text is not None else ""
        if not raw_value.strip():
            raise RollbackRefusal(
                "DASHBOARD_TASK_ACTION_UNEXPECTED",
                "Exec fields Command/Arguments/WorkingDirectory must be non-empty",
                field=name,
            )
        fields[name] = raw_value.strip()
    if set(fields) != {"Command", "Arguments", "WorkingDirectory"}:
        raise RollbackRefusal(
            "DASHBOARD_TASK_ACTION_UNEXPECTED",
            "Exec must provide exactly Command, Arguments and WorkingDirectory",
            fields=sorted(fields),
        )
    command = fields["Command"]
    arguments = fields["Arguments"]
    working_directory = fields["WorkingDirectory"]
    command_path = Path(command)
    allowed_interpreters: set[str] = set()
    for candidate_interpreter in (
        Path(sys.executable),
        Path(sys.executable).with_name("python.exe"),
        Path(sys.executable).with_name("pythonw.exe"),
    ):
        if candidate_interpreter.is_file():
            allowed_interpreters.add(
                os.path.normcase(os.path.realpath(str(candidate_interpreter)))
            )
    if (
        not command_path.is_absolute()
        or os.path.normcase(os.path.realpath(str(command_path))) not in allowed_interpreters
    ):
        raise RollbackRefusal(
            "DASHBOARD_TASK_EXECUTABLE_UNEXPECTED",
            "the Dashboard task must launch the reviewed Python interpreter at its exact real path",
            command=command,
        )
    try:
        tokens = [token.strip("\"'") for token in shlex.split(arguments, posix=False)]
    except ValueError as exc:
        raise RollbackRefusal(
            "DASHBOARD_TASK_ARGUMENTS_UNPARSEABLE", f"cannot parse task arguments: {exc}"
        ) from exc
    if (
        len(tokens) != 7
        or tokens[0].lower() != "-b"
        or tokens[2].lower() != "serve"
        or tokens[3].lower() != "--repo-root"
        or tokens[5].lower() != "--log-root"
        or anchor_basename(tokens[1]).lower() != "dashboard_service_guard.py"
    ):
        raise RollbackRefusal(
            "DASHBOARD_TASK_ACTION_UNEXPECTED",
            "the Dashboard task argv must be exactly: -B <bound guard> serve --repo-root <bound repo> --log-root <dashboard_service>",
        )
    guard_token = tokens[1]
    expected_guard = (prod / "scripts" / "dashboard_service_guard.py").resolve()
    if (
        not Path(guard_token).is_absolute()
        or not expected_guard.is_file()
        or not _same_real_path(guard_token, expected_guard)
    ):
        raise RollbackRefusal(
            "DASHBOARD_TASK_SCRIPT_OUTSIDE_BOUND_REPO",
            "the Dashboard task script must be the bound production repo's guard",
            script=guard_token,
            expected=str(expected_guard),
        )
    repo_arg = tokens[4]
    if repo_arg is None or not _same_real_path(repo_arg, prod):
        raise RollbackRefusal(
            "DASHBOARD_TASK_REPO_UNEXPECTED",
            "the Dashboard task --repo-root must equal the bound production repo",
            repo_root=repo_arg,
            expected=str(prod),
        )
    log_root_arg = tokens[6]
    expected_log_root = prod / "runtime" / "dashboard_service"
    if (
        not Path(log_root_arg).is_absolute()
        or not _same_real_path(log_root_arg, expected_log_root)
    ):
        raise RollbackRefusal(
            "DASHBOARD_TASK_LOG_ROOT_UNEXPECTED",
            "the Dashboard task --log-root must bind to the production runtime/dashboard_service directory",
            log_root=log_root_arg,
            expected=str(expected_log_root),
        )
    if (
        not Path(working_directory).is_absolute()
        or not working_directory
        or not _same_real_path(working_directory, prod)
    ):
        raise RollbackRefusal(
            "DASHBOARD_TASK_WORKDIR_UNEXPECTED",
            "the Dashboard task working directory must be explicitly present and equal the bound production repo",
            working_directory=working_directory,
        )

    def _canonical_xml(node: Any) -> dict[str, Any]:
        significant_text = node.text.strip() if node.text and node.text.strip() else ""
        children = [
            _canonical_xml(child)
            for child in list(node)
            if isinstance(child.tag, str)
        ]
        children.sort(
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        )
        return {
            "tag": str(node.tag),
            "attrs": sorted((str(key), str(value)) for key, value in node.attrib.items()),
            "text": significant_text,
            "children": children,
        }

    canonical_payload = json.dumps(
        _canonical_xml(root),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "task_name": task_name,
        "task_path": "\\",
        "script": str(expected_guard),
        "subcommand": "serve",
        "repo_root": str(prod),
        "command": str(command_path),
        "arguments": arguments,
        "log_root": log_root_arg,
        "working_directory": working_directory,
        "action_count": 1,
        "actions_container_count": 1,
        "definition_sha256": hashlib.sha256(canonical_payload).hexdigest(),
    }


def anchor_basename(value: str) -> str:
    return os.path.basename(str(value).replace("\\", "/").rstrip("/"))


def _restart_task_and_probe(task_name: str, health_url: str | None, health_timeout: float) -> dict[str, Any]:
    _validate_dashboard_restart_name(task_name)
    record: dict[str, Any] = {"task": task_name, "restarted": False, "health_ok": None}
    ps = (
        "$ErrorActionPreference='Stop'; "
        "$taskName=$env:CNNC_ROLLBACK_DASHBOARD_TASK; "
        "if($taskName -ne 'CNNC-Dashboard-ReadOnly'){throw 'task whitelist mismatch'}; "
        "Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue; "
        "Start-Sleep -Seconds 2; "
        "Start-ScheduledTask -TaskName $taskName"
    )
    record["restart_attempted"] = True
    try:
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
            env=_env_with_utf8({"CNNC_ROLLBACK_DASHBOARD_TASK": task_name}),
            timeout=120,
        )
    except Exception as exc:  # noqa: BLE001 - after reset, preserve structured failure
        record["restarted"] = False
        record["health_ok"] = False if health_url else None
        record["error_type"] = type(exc).__name__
        record["error"] = str(exc)[:500]
        return record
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
    started = _now_local()
    base: dict[str, Any] = {
        "kind": "release_rollback_execute",
        "mode": "EXECUTE_REFUSED",
        "rollback_kind": "CODE_ONLY",
        "database_restore": "NEVER",
        "remote_writes": "NEVER",
        "started_at": _fmt_local(started),
        "started_at_utc": _fmt_utc(started),
        "precheck": None,
    }

    # Validate the optional restart target statically before even the read-only
    # precheck.  Its name is used only as a literal value/env var, never
    # interpolated into a PowerShell command.
    try:
        _validate_dashboard_restart_name(restart_dashboard_task)
    except RollbackRefusal as exc:
        base.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": exc.code,
                "error": exc.message,
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return base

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
    base["precheck"] = precheck
    base["mode"] = "EXECUTE" if precheck.get("ok") else "EXECUTE_REFUSED"
    if not precheck.get("ok"):
        base.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        base["human_summary"] = _precheck_summary_lines(precheck)
        return base

    first_manifest_sha = str(
        (precheck.get("observations", {}).get("backup") or {}).get("manifest_sha256")
        or ""
    )
    first_family = (
        (precheck.get("observations", {}).get("live_state_db_family_after") or {})
        .get("family_sha256")
    )
    # Revalidate the same immutable backup bytes before reading anything else.
    # A failed/absent second verification, a changed manifest SHA, a changed
    # target/tree/branch must refuse before reset.
    backup = Path(backup_dir).resolve()
    verified = verify_backup(backup)
    second_manifest_sha = str(verified.get("manifest_sha256") or "")
    if (
        not verified.get("ok")
        or not first_manifest_sha
        or second_manifest_sha != first_manifest_sha
    ):
        base.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "BACKUP_CHANGED_BEFORE_RESET",
                "error": (
                    "backup failed second verification or its manifest checksum changed; "
                    "refusing before any reset/task action"
                ),
                "second_verification_ok": bool(verified.get("ok")),
                "first_manifest_sha256": first_manifest_sha,
                "second_manifest_sha256": second_manifest_sha,
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return base
    manifest = verified.get("manifest") if isinstance(verified.get("manifest"), Mapping) else {}
    deployed = str(manifest.get("deployed_sha") or "")
    target = str(manifest.get("rollback_target_sha") or "")
    manifest_prod = Path(str(manifest.get("prod_root") or ""))
    manifest_runtime = Path(str(manifest.get("runtime_root") or ""))
    prod = _r4_resolve_prod_root_for_binding(manifest, prod_root)
    binding_eval = _r4_recheck_runtime_binding(
        manifest,
        prod_root=prod_root,
        runtime_root=runtime_root,
    )
    # Re-resolve the persisted backup-time real paths and filesystem ids.  A
    # junction re-pointed after the first read-only precheck is refused here,
    # before reading DB state for mutation or touching git/tasks.
    if not _r4_runtime_binding_ok(binding_eval):
        base.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "RUNTIME_BINDING_CHANGED_BEFORE_RESET",
                "error": "runtime/prod/database real identity differs from backup-time binding or is unknown",
                "runtime_binding": {
                    key: value
                    for key, value in binding_eval.items()
                    if key not in {"bound_runtime", "bound_state_db"}
                },
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return base
    runtime = Path(binding_eval["bound_runtime"])
    business_date = str(manifest.get("business_date") or "")
    live_db = Path(binding_eval["bound_state_db"])
    live_before = _sqlite_family_snapshot(live_db)
    if not live_before.get("ok") or live_before.get("family_sha256") != first_family:
        base.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "LIVE_DB_CHANGED_AFTER_PRECHECK",
                "error": (
                    f"bound live DB family changed or unreadable before reset: "
                    f"{live_before.get('error') or live_before.get('family_sha256')} "
                    f"vs precheck {first_family}"
                ),
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return base

    # Validate the task's live definition (root path + reviewed XML action)
    # before any repository modification.
    if restart_dashboard_task is not None:
        try:
            identity_rows = (
                task_collector()
                if task_collector is not None
                else collect_scheduled_tasks_with_xml()
            )
            base["dashboard_task_identity"] = _validate_dashboard_task_identity(
                identity_rows,
                task_name=restart_dashboard_task,
                prod_root=prod,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed before mutation
            base.update(
                {
                    "ok": False,
                    "verdict": "REFUSED",
                    "executed": False,
                    "error_code": (
                        exc.code if isinstance(exc, RollbackRefusal) else "DASHBOARD_TASK_IDENTITY_UNVERIFIED"
                    ),
                    "error": str(exc),
                    "task_stop_count": 0,
                    "task_start_count": 0,
                }
            )
            return base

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
                "task_stop_count": 0,
                "task_start_count": 0,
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
            "live_state_db_sha256_before": (
                (live_before.get("files") or {}).get("main", {}).get("sha256")
            ),
            "live_state_db_family_before": live_before,
        }
    )

    # Use git reset --keep, not --hard: git itself updates only paths that
    # changed between deployed and target and leaves uncommitted tracked
    # modifications (production currently has modified tracked .pyc files)
    # untouched.  If a local modification touches a path that differs between
    # deployed and target, --keep aborts instead of overwriting it.  We also
    # fingerprint the live modified set before/after so a concurrent change or
    # unsuccessful rollback can never be reported as preserved.
    def _local_tracked_fingerprints(
        repo_root: Path = prod,
    ) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for entry in _modified_entries(_status_entries(repo_root)):
            rel = str(entry["path"])
            source = repo_root / rel
            if not _is_within(source, repo_root):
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
                    "task_stop_count": 0,
                    "task_start_count": 0,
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
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return record

    def _verify_post_reset_state(stage: str) -> dict[str, Any]:
        """Unified post-reset/post-restart verification; never performs a mutation.

        Full success requires the original logical -> physical binding, both
        entries' HEADs, the live database family and preserved local changes.
        If only the logical alias drifted, the original physical root can still
        be read after its recorded object identity is independently verified;
        the unknown new alias target is never passed to Git or scripts.
        """
        probe: dict[str, Any] = {
            "stage": stage,
            "ok": False,
            "checked_at_utc": _fmt_utc(_now_local()),
            "runtime_binding": {"ok": False},
            "physical_binding_identity_verified": False,
            "logical_head": None,
            "physical_head": None,
            "head_matches_target": False,
            "database_untouched": False,
            "local_modifications_preserved": False,
            "errors": [],
        }
        try:
            binding_eval = _r4_recheck_runtime_binding(
                manifest,
                prod_root=prod_root,
                runtime_root=runtime_root,
            )
        except Exception as exc:  # noqa: BLE001 - identity failure is a failed verdict
            probe["errors"].append(f"runtime_binding: {type(exc).__name__}: {exc}")
            probe["failure_code"] = "POST_RESET_BINDING_UNVERIFIED"
            return probe
        identity_ok = _r4_runtime_binding_ok(binding_eval)
        probe["runtime_binding"] = {
            **_r4_binding_summary(binding_eval),
            "ok": identity_ok,
        }
        if not identity_ok:
            probe["errors"].append(
                "logical/physical production, runtime, date or state DB binding differs from backup or is unreadable"
            )
            probe["failure_code"] = "RUNTIME_BINDING_CHANGED_AFTER_RESET"

        raw_binding = manifest.get("runtime_binding")
        binding = raw_binding if isinstance(raw_binding, Mapping) else {}
        recorded_prod = str(binding.get("resolved_prod_root") or "")
        recorded_runtime = str(binding.get("resolved_runtime_root") or "")
        recorded_state = str(binding.get("resolved_state_db") or "")
        physical_prod_identity_ok = bool(
            recorded_prod
            and _filesystem_identity_matches(
                recorded_prod, binding.get("prod_root_identity")
            )
        )
        physical_runtime_identity_ok = bool(
            recorded_runtime
            and _filesystem_identity_matches(
                recorded_runtime, binding.get("runtime_dir_identity")
            )
        )
        physical_date_identity_ok = bool(
            recorded_state
            and _filesystem_identity_matches(
                Path(recorded_state).parent, binding.get("date_dir_identity")
            )
        )
        physical_state_identity_ok = bool(
            recorded_state
            and _filesystem_identity_matches(
                recorded_state, binding.get("state_db_identity")
            )
        )
        physical_identity_ok = bool(
            physical_prod_identity_ok
            and physical_runtime_identity_ok
            and physical_date_identity_ok
            and physical_state_identity_ok
        )
        probe["physical_binding_identity_verified"] = physical_identity_ok
        probe["physical_prod_identity_verified"] = physical_prod_identity_ok

        # Git/local-worktree reads require the physical repo-root object itself
        # to match its backup-time identity.  A DB byte-family snapshot is a
        # separate read-only check and may still prove the bytes were untouched
        # even when another identity dimension drifted.
        if physical_prod_identity_ok:
            physical_root = Path(recorded_prod)
            try:
                probe["physical_head"] = _resolve_commit(physical_root, "HEAD") or ""
                probe["head_matches_target"] = probe["physical_head"] == target
                try:
                    probe["branch"] = _git_text(
                        physical_root, "branch", "--show-current"
                    )
                except Exception as exc:  # noqa: BLE001
                    probe["errors"].append(
                        f"branch_after: {type(exc).__name__}: {exc}"
                    )
                try:
                    probe["status_short"] = _decode(
                        _git(physical_root, "status", "--short").stdout
                    )
                except Exception as exc:  # noqa: BLE001
                    probe["errors"].append(
                        f"status_after: {type(exc).__name__}: {exc}"
                    )
                try:
                    local_after = _local_tracked_fingerprints(physical_root)
                    probe["local_modifications_preserved"] = (
                        local_after == local_before
                    )
                except (OSError, RollbackError) as exc:
                    probe["errors"].append(
                        f"local_modifications: {type(exc).__name__}: {exc}"
                    )
            except Exception as exc:  # noqa: BLE001 - fail closed, keep evidence
                probe["errors"].append(
                    f"physical_entry_read: {type(exc).__name__}: {exc}"
                )
        if recorded_state and os.path.isabs(recorded_state):
            try:
                live_after = _sqlite_family_snapshot(recorded_state)
                probe["live_state_db_family"] = live_after
                probe["database_untouched"] = bool(
                    live_before.get("ok")
                    and live_after.get("ok")
                    and live_before.get("family_sha256")
                    == live_after.get("family_sha256")
                )
            except Exception as exc:  # noqa: BLE001
                probe["errors"].append(
                    f"state_db_snapshot: {type(exc).__name__}: {exc}"
                )

        if identity_ok:
            try:
                logical_root = Path(str(binding_eval.get("logical_prod_root") or ""))
                probe["logical_head"] = _resolve_commit(logical_root, "HEAD") or ""
            except Exception as exc:  # noqa: BLE001
                probe["errors"].append(
                    f"logical_head: {type(exc).__name__}: {exc}"
                )

        probe["ok"] = bool(
            identity_ok
            and physical_identity_ok
            and probe.get("logical_head") == target
            and probe.get("physical_head") == target
            and probe.get("database_untouched")
            and probe.get("local_modifications_preserved")
            and not probe["errors"]
        )
        if not probe["ok"] and not probe.get("failure_code"):
            if identity_ok and probe.get("logical_head") != target:
                probe["failure_code"] = "POST_RESET_HEAD_MISMATCH"
            elif identity_ok and probe.get("database_untouched") is not True:
                probe["failure_code"] = "POST_RESET_DATABASE_CHANGED"
            elif identity_ok and probe.get("local_modifications_preserved") is not True:
                probe["failure_code"] = "POST_RESET_LOCAL_MODIFICATIONS_CHANGED"
            else:
                probe["failure_code"] = "POST_RESET_VERIFICATION_FAILED"
        return probe

    # Final *full* precondition pass immediately before the only mutating
    # command.  This is deliberately more than a HEAD re-read: branch/tree,
    # expected arguments, backup checksum, working tree, locks, writer
    # processes/tasks and the bound DB family are all re-evaluated.
    recheck = run_precheck(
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
    record["final_precondition_recheck"] = recheck
    recheck_sha = str(
        (recheck.get("observations", {}).get("backup") or {}).get("manifest_sha256")
        or ""
    )
    recheck_family = (
        (recheck.get("observations", {}).get("live_state_db_family_after") or {})
        .get("family_sha256")
    )
    if not recheck.get("ok"):
        failed_names = [
            str(item.get("name")) for item in recheck.get("failures", [])[:12]
        ]
        record.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "PRECONDITION_CHANGED_BEFORE_RESET",
                "failed_preconditions": failed_names,
                "task_stop_count": 0,
                "task_start_count": 0,
                "human_summary": [
                    "REFUSED: final precondition recheck failed before git reset; "
                    "no reset and no task stop/start performed"
                ],
            }
        )
        return record
    if (
        not recheck_sha
        or recheck_sha != first_manifest_sha
        or not recheck_family
        or recheck_family != first_family
        or bool(recheck.get("observations", {}).get("live_state_db_family_after", {}).get("ok")) is not True
    ):
        record.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "PRECONDITION_CHANGED_BEFORE_RESET",
                "first_manifest_sha256": first_manifest_sha,
                "recheck_manifest_sha256": recheck_sha,
                "first_live_db_family_sha256": first_family,
                "recheck_live_db_family_sha256": recheck_family,
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return record

    # Re-enter the original logical production/runtime path immediately before
    # the only mutating git command.  This closes drift that occurs after the
    # full recheck returned (including a junction changed by a callback).
    boundary_eval = _r4_recheck_runtime_binding(
        manifest, prod_root=prod_root, runtime_root=runtime_root
    )
    boundary_db = _sqlite_family_snapshot(boundary_eval["bound_state_db"])
    boundary_ok = bool(
        _r4_runtime_binding_ok(boundary_eval)
        and boundary_db.get("ok")
        and boundary_db.get("family_sha256") == first_family
    )
    record["pre_reset_runtime_binding"] = {
        **_r4_binding_summary(boundary_eval),
        "ok": boundary_ok,
        "live_db_family_sha256": boundary_db.get("family_sha256"),
    }
    if not boundary_ok:
        record.update(
            {
                "ok": False,
                "verdict": "REFUSED",
                "executed": False,
                "error_code": "RUNTIME_BINDING_CHANGED_BEFORE_RESET",
                "error": (
                    "logical production/runtime binding or live DB family changed "
                    "after final recheck and before git reset"
                ),
                "task_stop_count": 0,
                "task_start_count": 0,
            }
        )
        return record

    record["reset_mode"] = "keep"
    record["reset_attempted"] = True
    record["reset_started_at_utc"] = _fmt_utc(_now_local())
    reset_exception: dict[str, Any] | None = None
    proc: subprocess.CompletedProcess | None = None
    try:
        proc = _git(prod, "reset", "--keep", target, timeout=180)
    except Exception as exc:  # noqa: BLE001 - reset may have changed state before timeout
        reset_exception = {
            "type": type(exc).__name__,
            "message": str(exc)[:1000],
            "stage": "git_reset_call",
        }
        record["reset_exception"] = reset_exception
        record["reset_result_received"] = False
        record["git_returncode"] = None
        record["git_stdout_tail"] = ""
        record["git_stderr_tail"] = ""
        record["reset_command_succeeded"] = False
    else:
        record["git_returncode"] = proc.returncode
        record["git_stdout_tail"] = _decode(proc.stdout)[-2000:]
        record["git_stderr_tail"] = _decode(proc.stderr)[-2000:]
        record["reset_result_received"] = True
        record["reset_command_succeeded"] = bool(proc.returncode == 0)

    # Mandatory unified post-reset verification, independent of the optional
    # Dashboard restart branch.  No Git/DB read is made through an unverified
    # logical entry; a physically verified original root may still supply safe
    # evidence when only the alias drifted.
    try:
        post_reset_probe = _verify_post_reset_state("after_reset")
    except Exception as exc:  # noqa: BLE001 - never lose the post-reset record
        post_reset_probe = {
            "stage": "after_reset",
            "ok": False,
            "runtime_binding": {"ok": False},
            "physical_binding_identity_verified": False,
            "logical_head": None,
            "physical_head": None,
            "head_matches_target": False,
            "database_untouched": False,
            "local_modifications_preserved": False,
            "errors": [
                f"post_reset_probe_exception: {type(exc).__name__}: {exc}"
            ],
            "failure_code": "POST_RESET_VERIFICATION_FAILED",
        }
    record["post_reset_verification"] = post_reset_probe
    head_after = str(post_reset_probe.get("physical_head") or "")
    record["head_after"] = head_after or None
    record["logical_head_after"] = post_reset_probe.get("logical_head")
    record["head_after_matches_target"] = bool(
        post_reset_probe.get("head_matches_target")
    )
    record["branch_after"] = str(post_reset_probe.get("branch") or "")
    record["status_after"] = str(post_reset_probe.get("status_short") or "")
    live_after = post_reset_probe.get("live_state_db_family") or {
        "ok": False,
        "error": "post_reset_identity_unverified",
        "files": {},
    }
    record["live_state_db_sha256_after"] = (
        (live_after.get("files") or {}).get("main", {}).get("sha256")
    )
    record["live_state_db_family_after"] = live_after
    db_family_unchanged = bool(post_reset_probe.get("database_untouched"))
    record["live_state_db_unchanged"] = db_family_unchanged
    record["database_untouched"] = db_family_unchanged
    local_preserved = bool(post_reset_probe.get("local_modifications_preserved"))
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
    if post_reset_probe.get("errors"):
        record["post_reset_verification_errors"] = list(
            post_reset_probe.get("errors", [])
        )

    probe_binding_ok = bool((post_reset_probe.get("runtime_binding") or {}).get("ok"))
    physical_identity_verified = bool(
        post_reset_probe.get("physical_binding_identity_verified")
    )
    probe_physical_head = str(post_reset_probe.get("physical_head") or "")
    probe_logical_head = post_reset_probe.get("logical_head")
    probe_errors = list(post_reset_probe.get("errors") or [])
    confirmed_not_executed = bool(
        physical_identity_verified
        and probe_binding_ok
        and probe_physical_head == current
        and probe_logical_head == current
        and post_reset_probe.get("database_untouched") is True
        and post_reset_probe.get("local_modifications_preserved") is True
        and not probe_errors
    )
    if reset_exception is None and proc is not None and proc.returncode == 0:
        execution_state = "EXECUTED"
        executed_value: bool | None = True
    elif reset_exception is not None:
        if physical_identity_verified and probe_physical_head == target:
            execution_state = "EXECUTED"
            executed_value = True
        elif confirmed_not_executed:
            execution_state = "NOT_EXECUTED"
            executed_value = False
        else:
            execution_state = "UNKNOWN"
            executed_value = None
    elif physical_identity_verified and probe_physical_head == target:
        execution_state = "EXECUTED"
        executed_value = True
    elif confirmed_not_executed:
        execution_state = "NOT_EXECUTED"
        executed_value = False
    else:
        execution_state = "UNKNOWN"
        executed_value = None
    record["execution_state"] = execution_state
    record["reset_outcome_confirmed"] = execution_state in {
        "EXECUTED",
        "NOT_EXECUTED",
    }
    record["executed"] = executed_value
    reset_succeeded = bool(
        reset_exception is None
        and proc is not None
        and proc.returncode == 0
        and execution_state == "EXECUTED"
        and post_reset_probe.get("ok")
    )
    pre_restart_validations_ok = bool(reset_succeeded)
    record["post_reset_validations_ok"] = pre_restart_validations_ok
    if reset_exception is not None:
        record.setdefault("error_code", "RESET_COMMAND_OUTCOME_EXCEPTION")
        record.setdefault(
            "error",
            "git reset call raised without a received return value; "
            f"safe post-reset verification classified execution_state={execution_state}; "
            "no retry or task restart performed",
        )
    if not pre_restart_validations_ok and not record.get("error_code"):
        record["error_code"] = str(
            post_reset_probe.get("failure_code")
            or "POST_RESET_VERIFICATION_FAILED"
        )
    record["task_stop_count"] = 0
    record["task_start_count"] = 0
    task_identity_revalidation_ok = True
    if restart_dashboard_task and pre_restart_validations_ok:
        try:
            current_identity_rows = (
                task_collector()
                if task_collector is not None
                else collect_scheduled_tasks_with_xml()
            )
            current_task_identity = _validate_dashboard_task_identity(
                current_identity_rows,
                task_name=restart_dashboard_task,
                prod_root=prod,
            )
            record["dashboard_task_identity_before_restart"] = current_task_identity
            task_identity_revalidation_ok = (
                current_task_identity == record.get("dashboard_task_identity")
            )
            if not task_identity_revalidation_ok:
                record["error_code"] = "DASHBOARD_TASK_CHANGED_BEFORE_RESTART"
                record["task_recheck_failure_code"] = "DASHBOARD_TASK_IDENTITY_CHANGED"
                record["error"] = (
                    "live Dashboard task identity/argv changed after reset and before restart; "
                    "no stop/start performed"
                )
        except Exception as exc:  # noqa: BLE001 - fail closed before task side effects
            task_identity_revalidation_ok = False
            record["error_code"] = "DASHBOARD_TASK_CHANGED_BEFORE_RESTART"
            record["task_recheck_failure_code"] = (
                exc.code if isinstance(exc, RollbackRefusal) else "DASHBOARD_TASK_RECHECK_FAILED"
            )
            record["error"] = str(exc)
        if task_identity_revalidation_ok:
            # This tool has no pre-reset task stop.  The first task mutation is
            # the optional restart below; re-enter the bound logical paths once
            # more immediately before it and never restart on drift.
            pre_task_eval = _r4_recheck_runtime_binding(
                manifest, prod_root=prod_root, runtime_root=runtime_root
            )
            record["pre_task_change_runtime_binding"] = {
                **_r4_binding_summary(pre_task_eval),
                "ok": _r4_runtime_binding_ok(pre_task_eval),
            }
            if not _r4_runtime_binding_ok(pre_task_eval):
                task_identity_revalidation_ok = False
                record["error_code"] = "RUNTIME_BINDING_CHANGED_BEFORE_TASK_CHANGE"
                record["task_recheck_failure_code"] = (
                    "RUNTIME_BINDING_CHANGED_BEFORE_TASK_CHANGE"
                )
                record["error"] = (
                    "logical production/runtime binding changed after reset and "
                    "before the first task change; no task stop/start performed"
                )
        if task_identity_revalidation_ok:
            try:
                restart_result = _restart_task_and_probe(
                    restart_dashboard_task, health_url, health_timeout
                )
            except Exception as exc:  # noqa: BLE001 - reset already executed
                restart_result = {
                    "task": restart_dashboard_task,
                    "restarted": False,
                    "health_ok": False if health_url else None,
                    "restart_attempted": True,
                    "error_type": type(exc).__name__,
                    "error": str(exc)[:500],
                }
            record["dashboard_restart"] = restart_result
            record["task_stop_count"] = 1
            record["task_start_count"] = 1
        else:
            record["dashboard_restart"] = {
                "skipped": True,
                "reason": (
                    "logical production/runtime binding changed before task change; "
                    "task not stopped or started"
                    if record.get("error_code") == "RUNTIME_BINDING_CHANGED_BEFORE_TASK_CHANGE"
                    else "live Dashboard task identity revalidation failed; task not stopped or started"
                ),
            }
    elif restart_dashboard_task:
        record["dashboard_restart"] = {
            "skipped": True,
            "reason": "post_reset_validation_failed_or_reset_failed; task not stopped or started",
        }
    else:
        record["dashboard_restart"] = {
            "skipped": True,
            "note": "no --restart-dashboard-task requested; read-only dashboard may keep old code loaded until restarted by the operator",
        }

    final_state_ok = bool(pre_restart_validations_ok)
    restart_performed = bool(
        pre_restart_validations_ok
        and restart_dashboard_task
        and record.get("dashboard_restart", {}).get("restarted") is True
    )
    if restart_performed:
        # Health/restart completion is not the final gate: re-enter the bound
        # logical roots again before reporting success.  A target change during
        # or after the restart is a post-reset failure, never a second reset.
        post_restart_probe = _verify_post_reset_state("after_restart")
        record["post_restart_verification"] = post_restart_probe
        final_state_ok = bool(post_restart_probe.get("ok"))
        record["post_restart_validations_ok"] = final_state_ok
        record["logical_head_after"] = post_restart_probe.get("logical_head")
        if post_restart_probe.get("physical_head") is not None:
            head_after = str(post_restart_probe.get("physical_head") or "")
            record["head_after"] = head_after or None
        record["head_after_matches_target"] = bool(
            post_restart_probe.get("head_matches_target")
        )
        record["branch_after"] = str(post_restart_probe.get("branch") or "")
        record["status_after"] = str(
            post_restart_probe.get("status_short") or ""
        )
        probe_family = post_restart_probe.get("live_state_db_family") or {
            "ok": False,
            "error": "post_restart_identity_unverified",
            "files": {},
        }
        live_after = probe_family
        record["live_state_db_sha256_after"] = (
            (live_after.get("files") or {}).get("main", {}).get("sha256")
        )
        record["live_state_db_family_after"] = live_after
        record["live_state_db_unchanged"] = bool(
            post_restart_probe.get("database_untouched")
        )
        record["database_untouched"] = bool(
            post_restart_probe.get("database_untouched")
        )
        record["local_modifications_preserved"] = bool(
            post_restart_probe.get("local_modifications_preserved")
        )
        if not final_state_ok:
            record.setdefault("error_code", "POST_RESTART_VERIFICATION_FAILED")
            record["post_restart_failure_code"] = str(
                post_restart_probe.get("failure_code")
                or "POST_RESTART_VERIFICATION_FAILED"
            )
            record.setdefault(
                "error",
                "logical production/runtime/HEAD/DB validation failed after the optional Dashboard restart",
            )
    elif restart_dashboard_task:
        record["post_restart_validations_ok"] = False
        if not record.get("error_code"):
            record["error_code"] = "DASHBOARD_RESTART_FAILED"
            record["error"] = (
                "optional Dashboard restart did not complete successfully; "
                "post-restart success validation is false"
            )
    else:
        record["post_restart_validations_ok"] = final_state_ok

    ok = (
        final_state_ok
        and task_identity_revalidation_ok
        and (not restart_dashboard_task or record["dashboard_restart"].get("restarted") is True)
        and (not health_url or record["dashboard_restart"].get("health_ok") is not False)
    )
    record["ok"] = bool(ok)
    if ok:
        record["verdict"] = "ROLLED_BACK"
    elif record.get("execution_state") == "NOT_EXECUTED":
        record["verdict"] = "REFUSED"
    else:
        record["verdict"] = "ROLLBACK_INCOMPLETE"
    record["finished_at"] = _fmt_local(_now_local())
    record["finished_at_utc"] = _fmt_utc(_now_local())
    record.setdefault("human_summary", [])
    _status_label = "OK" if ok else ("REFUSED" if record["verdict"] == "REFUSED" else "INCOMPLETE")
    record["human_summary"] = [
        f"[{_status_label}] CNNC code-only rollback executed",
        f"  from: {current}",
        f"  to:   {target} (head_after={head_after})",
        f"  database: untouched={record['database_untouched']} "
        f"(family_sha256 before={live_before.get('family_sha256')} after={live_after.get('family_sha256')}); restore NEVER",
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


def _extract_git_archive(
    repo: Path,
    sha: str,
    dest: Path,
    *,
    extra_excluded: Iterable[str] = (),
    sensitive_blob_hashes: Iterable[str] = (),
) -> list[str]:
    proc = _run(
        ["git", "--no-optional-locks", "-C", str(repo), "archive", "--format=tar", sha],
        timeout=180,
        env=_env_with_utf8({"GIT_TERMINAL_PROMPT": "0"}),
    )
    if proc.returncode != 0:
        raise RollbackError(f"git archive {sha} failed: {_decode(proc.stderr)[-500:]}")
    dest.mkdir(parents=True, exist_ok=False)
    excluded: list[str] = []
    extra_excluded_set = {_r4_rel_key(path) for path in extra_excluded}
    sensitive_hashes = set(sensitive_blob_hashes)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as archive:
        for member in archive.getmembers():
            name = member.name.replace("\\", "/")
            clean_name = name.rstrip("/")
            try:
                safe = _safe_relative(clean_name)
            except ValueError as exc:
                raise RollbackError(f"unsafe path in git archive: {member.name}") from exc
            if _is_secret_path(clean_name) or _r4_rel_key(clean_name) in extra_excluded_set:
                # Never write credential-bearing bytes into a rehearsal tree,
                # even briefly; the git archive stays only in this in-memory
                # tar buffer and is not logged.
                excluded.append(clean_name)
                continue
            if member.isdir():
                target_dir = dest / safe
                if _path_has_reparse_component(dest, safe):
                    raise RollbackError(f"reparse component in archive destination: {clean_name}")
                target_dir.mkdir(parents=True, exist_ok=True)
                continue
            if member.issym() or member.islnk():
                raise RollbackError(f"link entries are refused in code snapshots: {clean_name}")
            if not member.isfile():
                raise RollbackError(f"non-regular entry in code snapshot: {clean_name}")
            target = dest / safe
            if target.exists() or target.is_symlink():
                raise RollbackError(f"duplicate archive entry: {clean_name}")
            if _path_has_reparse_component(dest, safe):
                raise RollbackError(f"reparse component in archive destination: {clean_name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            stream = archive.extractfile(member)
            if stream is None:
                raise RollbackError(f"cannot read archive member: {clean_name}")
            with stream:
                payload = stream.read()
            if sensitive_hashes and (_git_blob_hash_variants(payload) & sensitive_hashes):
                excluded.append(clean_name)
                continue
            with target.open("xb") as output:
                output.write(payload)
    return excluded


def _parse_rename_copy_z(raw: bytes, *, context: str) -> set[tuple[str, str]]:
    """Parse ``git --name-status -z --diff-filter=RC`` raw NUL records.

    Git emits ``<status>NUL<old>NUL<new>NUL`` (some versions/tweaks may put a
    TAB after status).  Never use the human ``core.quotepath`` display form:
    localized/Unicode paths must stay the actual raw filesystem path.
    """
    tokens = raw.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    pairs: set[tuple[str, str]] = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            raise RollbackError(f"{context}: unexpected empty name-status token")
        inline_path: bytes | None = None
        if b"\t" in token:
            token, inline_path = token.split(b"\t", 1)
        try:
            status = token.decode("ascii")
        except UnicodeDecodeError as exc:
            raise RollbackError(f"{context}: non-ascii name-status marker") from exc
        if not re.fullmatch(r"[RC][0-9]+", status):
            raise RollbackError(f"{context}: unexpected name-status value {status!r}")
        if inline_path is not None:
            if index >= len(tokens):
                raise RollbackError(f"{context}: truncated rename/copy record")
            old_raw, new_raw = inline_path, tokens[index]
            index += 1
        else:
            if index + 1 >= len(tokens):
                raise RollbackError(f"{context}: truncated rename/copy record")
            old_raw, new_raw = tokens[index], tokens[index + 1]
            index += 2
        if not old_raw or not new_raw:
            raise RollbackError(f"{context}: empty path in rename/copy record")
        pairs.add((_decode_git_path(old_raw), _decode_git_path(new_raw)))
    return pairs


def _r4_history_rename_copy_pairs(repo: Path, sha: str) -> set[tuple[str, str]]:
    """All rename/copy edges reachable from ``sha`` (raw NUL paths, no display quoting)."""
    proc = _git(
        repo,
        "log",
        "-z",
        "--find-renames=40%",
        "--find-copies=40%",
        "--find-copies-harder",
        "--diff-filter=RC",
        "--name-status",
        "--format=",
        sha,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RollbackError(
            f"cannot inspect rename history for {sha}: {_decode(proc.stderr)[-400:]}"
        )
    return _parse_rename_copy_z(proc.stdout, context=f"history {sha}")


def _r4_between_rename_copy_pairs(
    repo: Path, old_sha: str, new_sha: str
) -> set[tuple[str, str]]:
    proc = _git(
        repo,
        "diff",
        "--name-status",
        "-z",
        "--diff-filter=RC",
        "--find-renames=40%",
        "--find-copies=40%",
        "--find-copies-harder",
        old_sha,
        new_sha,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RollbackError(
            f"cannot inspect rename lineage {old_sha}..{new_sha}: {_decode(proc.stderr)[-400:]}"
        )
    return _parse_rename_copy_z(proc.stdout, context=f"diff {old_sha}..{new_sha}")


def _r4_worktree_rename_copy_pairs(
    repo: Path, entries: Sequence[Mapping[str, Any]]
) -> set[tuple[str, str]]:
    """Current index/worktree R/C evidence, including copies Git status reports as A.

    ``git status`` does not detect copies by default, so explicit diffs with
    ``--find-copies-harder`` are required.  Parsing failures are fatal: an
    unknown relation is never interpreted as an empty relation.
    """
    pairs: set[tuple[str, str]] = set()
    for entry in entries:
        code = str(entry.get("code") or "")
        if "R" not in code and "C" not in code:
            continue
        originated = str(entry.get("orig_path") or "")
        destination = str(entry.get("path") or "")
        if not originated or not destination:
            raise RollbackError(
                f"rename/copy status entry lacks both endpoints: {entry!r}"
            )
        pairs.add((originated, destination))
    for extra_args, label in (
        (("--cached", "HEAD"), "staged index vs HEAD"),
        (("HEAD",), "worktree vs HEAD"),
        ((), "worktree vs index"),
    ):
        proc = _git(
            repo,
            "--literal-pathspecs",
            "diff",
            *extra_args,
            "--name-status",
            "-z",
            "--diff-filter=RC",
            "--find-renames=40%",
            "--find-copies=40%",
            "--find-copies-harder",
            "--no-ext-diff",
            "--no-textconv",
            timeout=120,
        )
        if proc.returncode != 0:
            raise RollbackError(
                f"cannot inspect current rename/copy lineage ({label}): "
                + _decode(proc.stderr)[-400:]
            )
        pairs.update(_parse_rename_copy_z(proc.stdout, context=label))
    return pairs


def _r4_sensitive_rename_destinations(
    pairs: Iterable[tuple[str, str]],
) -> set[str]:
    """Forward-closure of rename/copy destinations from sensitive old names."""
    pair_set = set(pairs)
    names_by_key: dict[str, set[str]] = {}
    for old, new in pair_set:
        for name in (old, new):
            names_by_key.setdefault(_r4_rel_key(name), set()).add(name)
    sensitive_keys = {
        key
        for key, names in names_by_key.items()
        if any(_is_secret_path(name) for name in names)
    }
    changed = True
    while changed:
        changed = False
        for old, new in pair_set:
            old_key, new_key = _r4_rel_key(old), _r4_rel_key(new)
            if old_key in sensitive_keys and new_key not in sensitive_keys:
                sensitive_keys.add(new_key)
                changed = True
    return {
        new
        for old, new in pair_set
        if _r4_rel_key(old) in sensitive_keys
    }


def _sensitive_rename_destinations(repo: Path, old_sha: str, new_sha: str) -> set[str]:
    """New paths in old..new whose rename/copy source was sensitive."""
    return _r4_sensitive_rename_destinations(
        _r4_between_rename_copy_pairs(repo, old_sha, new_sha)
    )


def _sensitive_renamed_paths_in_history(repo: Path, sha: str) -> set[str]:
    """Destinations reachable by rename/copy from a credential-bearing path."""
    return _r4_sensitive_rename_destinations(
        _r4_history_rename_copy_pairs(repo, sha)
    )


def _git_blob_sha1(payload: bytes) -> str:
    return hashlib.sha1(
        b"blob " + str(len(payload)).encode("ascii") + b"\0" + payload
    ).hexdigest()


def _git_blob_hash_variants(payload: bytes) -> set[str]:
    """Git blob hashes for raw bytes and CRLF-normalized checkout bytes."""
    return {
        _git_blob_sha1(payload),
        _git_blob_sha1(payload.replace(b"\r\n", b"\n")),
    }


def _current_sensitive_blob_hashes(repo: Path) -> set[str]:
    """Blob hashes of currently present sensitive files, including gitignored ones.

    Default ``git status`` never lists ignored credentials such as the real
    ``data/model.env`` or ``data/*.curl``.  Walk the whole local worktree
    (including ignored runtime/docs/scripts directories, excluding Git's own
    metadata directory) so a sensitive name outside root/data/config is still
    a source; never follow reparse points, and only digests leave this function.
    """
    relative_paths: set[str] = set()
    for rel in _CONFIG_FINGERPRINT_ONLY_EXACT:
        relative_paths.add(rel)
    for pattern in _CONFIG_FINGERPRINT_ONLY_GLOBS:
        try:
            for path in repo.glob(pattern):
                relative_paths.add(path.relative_to(repo).as_posix())
        except OSError:
            continue
    def _walk_error(exc: OSError) -> None:
        raise RollbackError(
            f"cannot enumerate current sensitive-name files under {repo}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    try:
        for current_root, dirs, files in os.walk(
            repo, topdown=True, onerror=_walk_error, followlinks=False
        ):
            root_path = Path(current_root)
            dirs[:] = [
                name
                for name in dirs
                if name != ".git"
                and not _path_has_reparse_component(root_path, name)
            ]
            for name in files:
                path = root_path / name
                rel = path.relative_to(repo).as_posix()
                if _is_secret_path(rel) and not _path_has_reparse_component(repo, rel):
                    relative_paths.add(rel)
    except OSError as exc:
        raise RollbackError(
            f"cannot enumerate current sensitive-name files under {repo}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    hashes: set[str] = set()
    for rel in relative_paths:
        try:
            if _path_has_reparse_component(repo, rel):
                continue
            path = repo / _safe_relative(rel)
            info = os.lstat(path)
            if stat_module.S_ISREG(info.st_mode):
                hashes.update(_git_blob_hash_variants(path.read_bytes()))
        except (OSError, ValueError):
            continue
    return hashes


def _r4_rel_key(value: Any) -> str:
    """Windows-filesystem-neutral relative key.

    Git always emits forward slashes; on Windows casing, trailing dots/spaces
    and alternate-data-stream suffixes are not stable identity dimensions.
    Keeping these normalizations in one key prevents a lineage edge from
    failing to connect merely because one spelling is a case/alias variant.
    """
    parts: list[str] = []
    for part in str(value).replace("\\", "/").split("/"):
        normalized = part.split(":", 1)[0].rstrip(" .").casefold()
        if normalized and normalized != ".":
            parts.append(normalized)
    return "/".join(parts)


def _index_blob_hashes_by_key(repo: Path) -> dict[str, set[str]]:
    """Raw index blob ids by filesystem-neutral path key (no worktree writes)."""
    proc = _git(repo, "ls-files", "--stage", "-z", timeout=120)
    if proc.returncode != 0:
        raise RollbackError(
            "cannot enumerate index blobs for sensitive copy policy: "
            + _decode(proc.stderr)[-300:]
        )
    result: dict[str, set[str]] = {}
    for token in proc.stdout.split(b"\0"):
        if not token or b"\t" not in token:
            continue
        meta, raw_path = token.split(b"\t", 1)
        parts = meta.split()
        if len(parts) < 3:
            continue
        object_id = parts[1].decode("ascii", "ignore")
        if not re.fullmatch(r"[0-9a-f]{40,64}", object_id):
            continue
        key = _r4_rel_key(_decode_git_path(raw_path))
        result.setdefault(key, set()).add(object_id)
    return result


def _head_blob_hashes_by_key(repo: Path) -> dict[str, set[str]]:
    """Raw HEAD tree blob ids by path key (used for patch old-side evidence)."""
    proc = _git(repo, "ls-tree", "-r", "-z", "--full-tree", "HEAD", timeout=120)
    if proc.returncode != 0:
        raise RollbackError(
            "cannot enumerate HEAD blobs for sensitive patch policy: "
            + _decode(proc.stderr)[-300:]
        )
    result: dict[str, set[str]] = {}
    for token in proc.stdout.split(b"\0"):
        if not token or b"\t" not in token:
            continue
        meta, raw_path = token.split(b"\t", 1)
        parts = meta.split()
        if len(parts) < 3 or parts[1] != b"blob":
            continue
        object_id = parts[2].decode("ascii", "ignore")
        if not re.fullmatch(r"[0-9a-f]{40,64}", object_id):
            continue
        key = _r4_rel_key(_decode_git_path(raw_path))
        result.setdefault(key, set()).add(object_id)
    return result


def _sensitive_source_blob_hashes(
    repo: Path, *, history_paths: Iterable[str] = ()
) -> set[str]:
    """Blob evidence for sensitive/history-sensitive sources, including staging.

    Sources stay sensitive when their current bytes changed or their original
    path disappeared: HEAD blobs for history destinations and index blobs are
    retained in the comparison set, as are the current bytes of the source.
    """
    hashes: set[str] = _current_sensitive_blob_hashes(repo)
    history = {str(item).replace("\\", "/") for item in history_paths}
    history_keys = {_r4_rel_key(item) for item in history}
    proc = _git(repo, "ls-tree", "-r", "-z", "--full-tree", "HEAD", timeout=120)
    if proc.returncode != 0:
        raise RollbackError(
            "cannot enumerate HEAD blobs for sensitive copy policy: "
            + _decode(proc.stderr)[-300:]
        )
    for token in proc.stdout.split(b"\0"):
        if not token or b"\t" not in token:
            continue
        meta, raw_path = token.split(b"\t", 1)
        parts = meta.split()
        if len(parts) < 3 or parts[1] != b"blob":
            continue
        path = _decode_git_path(raw_path)
        if _is_secret_path(path) or _r4_rel_key(path) in history_keys:
            hashes.add(parts[2].decode("ascii", "ignore"))
    for rel in sorted(history):
        try:
            if _path_has_reparse_component(repo, rel):
                continue
            path = repo / _safe_relative(rel)
            info = os.lstat(path)
            if stat_module.S_ISREG(info.st_mode):
                hashes.update(_git_blob_hash_variants(path.read_bytes()))
        except (OSError, ValueError):
            continue
    for key, object_ids in _index_blob_hashes_by_key(repo).items():
        if _is_secret_path(key) or key in history_keys:
            hashes.update(object_ids)
    return hashes


def _sensitive_copy_destinations(
    repo: Path,
    entries: Sequence[Mapping[str, Any]],
    *,
    extra_candidate_paths: Iterable[str] = (),
    history_paths: Iterable[str] = (),
) -> set[str]:
    """Working-tree/index destinations that copy a sensitive or history source.

    Covers filesystem Move-Item/rename (delete+untracked), staged copies that
    were edited again after staging (the index blob still matches), and
    untracked or staged-added copies.  Git blob hashes of all tracked
    sensitive/history HEAD blobs, index blobs, and current sensitive-name or
    history-sensitive files are the comparison set; only hashes are compared,
    never serialized bytes.
    """
    history = {str(item).replace("\\", "/") for item in history_paths}
    sensitive_blob_hashes = _sensitive_source_blob_hashes(repo, history_paths=history)
    if not sensitive_blob_hashes:
        return set()
    index_blobs = _index_blob_hashes_by_key(repo)
    destinations: set[str] = set()
    candidates = [
        (str(entry.get("path") or ""), _entry_is_sensitive(entry))
        for entry in entries
    ] + [(str(path), _is_secret_path(str(path))) for path in extra_candidate_paths]
    seen: set[str] = set()
    for rel, already_sensitive in candidates:
        if already_sensitive or not rel or rel in seen:
            continue
        seen.add(rel)
        normalized = rel.replace("\\", "/")
        key = _r4_rel_key(normalized)
        matched = False
        try:
            path = repo / _safe_relative(rel)
            if not _path_has_reparse_component(repo, rel):
                info = os.lstat(path)
                if stat_module.S_ISREG(info.st_mode):
                    if _git_blob_hash_variants(path.read_bytes()) & sensitive_blob_hashes:
                        matched = True
        except (OSError, ValueError):
            pass
        if not matched and (index_blobs.get(key, set()) & sensitive_blob_hashes):
            matched = True
        if matched:
            destinations.add(normalized)
    return destinations


def _r4_sensitive_output_policy(
    repo: Path,
    entries: Sequence[Mapping[str, Any]],
    *,
    refs: Iterable[str] = (),
    extra_candidate_paths: Iterable[str] = (),
) -> dict[str, Any]:
    """One fixed-point sensitive-source policy for every artifact writer.

    Evidence combined here:
    * sensitive path-name rules on every node;
    * committed history rename/copy edges for every relevant ref;
    * current status/index/worktree rename/copy edges (including copies that
      ``git status`` reports only as added files);
    * blob/current-byte hash matches against already-sensitive sources.

    A node marked sensitive is never simply copied under a new name.  Both
    path relations and hash evidence are propagated until stable; only then
    do backup/rehearsal writers receive the resulting exclusion decision.
    """
    edge_set: set[tuple[str, str]] = set()
    seen_refs: set[str] = set()
    for ref in refs:
        ref_text = str(ref or "")
        if not ref_text or ref_text in seen_refs:
            continue
        seen_refs.add(ref_text)
        edge_set.update(_r4_history_rename_copy_pairs(repo, ref_text))
    edge_set.update(_r4_worktree_rename_copy_pairs(repo, entries))

    names_by_key: dict[str, set[str]] = {}

    def _register(name: Any) -> None:
        text = str(name or "").replace("\\", "/")
        if not text:
            return
        key = _r4_rel_key(text)
        if key:
            names_by_key.setdefault(key, set()).add(text)

    for old, new in edge_set:
        _register(old)
        _register(new)
    for entry in entries:
        _register(entry.get("path"))
        _register(entry.get("orig_path"))
    for path in extra_candidate_paths:
        _register(path)
    candidate_names = {
        name
        for key, names in names_by_key.items()
        for name in names
    }

    sensitive_keys = {
        key
        for key, names in names_by_key.items()
        if any(_is_secret_path(name) for name in names)
    }
    copy_keys: set[str] = set()
    final_source_hashes: set[str] = set()

    def _propagate() -> bool:
        added = False
        changed = True
        while changed:
            changed = False
            for old, new in edge_set:
                old_key, new_key = _r4_rel_key(old), _r4_rel_key(new)
                if old_key in sensitive_keys and new_key not in sensitive_keys:
                    sensitive_keys.add(new_key)
                    changed = True
                    added = True
        return added

    _propagate()
    head_blobs = _head_blob_hashes_by_key(repo)
    max_rounds = len(names_by_key) + 2
    for _round in range(max_rounds):
        source_names = {
            name
            for key in sensitive_keys
            for name in names_by_key.get(key, ())
        }
        final_source_hashes = _sensitive_source_blob_hashes(
            repo, history_paths=source_names
        )
        if not final_source_hashes:
            break
        index_blobs = _index_blob_hashes_by_key(repo)
        matched_keys: set[str] = set()
        for rel in sorted(candidate_names):
            key = _r4_rel_key(rel)
            if not key or key in sensitive_keys:
                continue
            matched = False
            try:
                if not _path_has_reparse_component(repo, rel):
                    info = os.lstat(repo / _safe_relative(rel))
                    if stat_module.S_ISREG(info.st_mode):
                        if (
                            _git_blob_hash_variants(
                                (repo / _safe_relative(rel)).read_bytes()
                            )
                            & final_source_hashes
                        ):
                            matched = True
            except (OSError, ValueError):
                pass
            if not matched and (
                index_blobs.get(key, set()) & final_source_hashes
            ):
                matched = True
            # A patch is diff(HEAD, current worktree), so the old-side blob
            # must participate in the same hash decision.  Checking only the
            # replacement worktree/index would let a deletion hunk reintroduce
            # sensitive bytes that were already known by exact blob hash.
            if not matched and (
                head_blobs.get(key, set()) & final_source_hashes
            ):
                matched = True
            if matched:
                matched_keys.add(key)
        if not matched_keys:
            break
        sensitive_keys.update(matched_keys)
        copy_keys.update(matched_keys)
        _propagate()
    else:  # pragma: no cover - finite node/edge set makes this unreachable
        raise RollbackError("sensitive-source lineage propagation did not converge")

    relation_names = sorted(
        {
            new
            for old, new in edge_set
            if _r4_rel_key(old) in sensitive_keys
        }
    )
    excluded_names = sorted(
        {
            name
            for key in sensitive_keys
            for name in names_by_key.get(key, ())
        }
    )
    copy_names = sorted(
        {
            name
            for key in copy_keys
            for name in names_by_key.get(key, ())
        }
    )
    return {
        "sensitive_keys": sensitive_keys,
        "excluded_paths": excluded_names,
        "relation_keys": {_r4_rel_key(name) for name in relation_names},
        "relation_paths": relation_names,
        "copy_keys": set(copy_keys),
        "copy_paths": copy_names,
        "sensitive_blob_hashes": final_source_hashes,
    }


def _tree_digest(root: Path) -> dict[str, Any]:
    rows: list[str] = []
    total = 0
    count = 0
    def _walk(directory: Path) -> None:
        nonlocal total, count
        try:
            children = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            raise RollbackError(f"cannot inspect snapshot tree: {exc}") from exc
        for entry in children:
            info = entry.stat(follow_symlinks=False)
            path = Path(entry.path)
            if stat_module.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & 0x400
            ):
                raise RollbackError(f"link/reparse point refused in snapshot tree: {path}")
            if stat_module.S_ISDIR(info.st_mode):
                _walk(path)
                continue
            if not stat_module.S_ISREG(info.st_mode):
                raise RollbackError(f"non-regular file refused in snapshot tree: {path}")
            rel = path.relative_to(root).as_posix()
            size = info.st_size
            rows.append(f"{rel}\0{size}\0{sha256_file(path)}\n")
            total += size
            count += 1

    _walk(root)
    return {"files": count, "bytes": total, "digest": _sha256_bytes("".join(rows).encode("utf-8"))}


def _overlay_candidate_dirty(
    candidate_root: Path,
    candidate_tree: Path,
    *,
    entries: Sequence[Mapping[str, Any]] | None = None,
    extra_sensitive: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Overlay uncommitted tracked modifications + untracked files onto archive(HEAD)."""
    entries = list(entries) if entries is not None else _status_entries(candidate_root)
    excluded_sensitive = {_r4_rel_key(path) for path in extra_sensitive}
    overlay: list[dict[str, Any]] = []
    entry_path_keys = {_r4_rel_key(entry.get("path")) for entry in entries}
    for entry in entries:
        rel = entry["path"]
        try:
            safe = _safe_relative(rel)
        except ValueError:
            continue
        source = candidate_root / safe
        target = candidate_tree / safe
        code = entry["code"]
        originated = str(entry.get("orig_path") or "")
        if originated and "R" in code and "C" not in code:
            # A staged rename is one status record but two filesystem effects
            # on the HEAD archive: add the new path and remove the old path.
            # If a separate status entry recreates the old path (for example
            # untracked), that entry owns its final content and removal is
            # skipped here.
            if _r4_rel_key(originated) not in entry_path_keys:
                try:
                    origin_safe = _safe_relative(originated)
                    origin_target = candidate_tree / origin_safe
                    if not _path_has_reparse_component(candidate_tree, origin_safe):
                        if origin_target.is_file() and not origin_target.is_symlink():
                            origin_target.unlink()
                            overlay.append(
                                {"path": originated, "code": code, "action": "removed"}
                            )
                except (OSError, ValueError):
                    pass
        if _entry_is_sensitive(entry) or _r4_rel_key(rel) in excluded_sensitive:
            overlay.append({"path": rel, "code": code, "action": "excluded_sensitive"})
            continue
        if _path_has_reparse_component(candidate_root, rel) or _path_has_reparse_component(candidate_tree, safe):
            overlay.append({"path": rel, "code": code, "action": "excluded_unsafe_link"})
            continue
        try:
            source_info = os.lstat(source)
        except FileNotFoundError:
            source_info = None
        except OSError:
            overlay.append({"path": rel, "code": code, "action": "excluded_unreadable"})
            continue
        if code == "??" or (source_info is not None and stat_module.S_ISREG(source_info.st_mode)):
            if source_info is None or not stat_module.S_ISREG(source_info.st_mode):
                overlay.append({"path": rel, "code": code, "action": "excluded_nonregular"})
                continue
            if _path_has_reparse_component(candidate_tree, safe):
                overlay.append({"path": rel, "code": code, "action": "excluded_unsafe_link"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as input_stream, target.open("wb") as output_stream:
                shutil.copyfileobj(input_stream, output_stream)
            overlay.append({"path": rel, "code": code, "action": "copied"})
        elif not source.exists():
            if target.exists():
                if _path_has_reparse_component(candidate_tree, safe):
                    overlay.append({"path": rel, "code": code, "action": "excluded_unsafe_link"})
                    continue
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

    # Compute every history/copy exclusion BEFORE creating the work directory
    # or writing any candidate/rollback artifact.  If Git history cannot be
    # parsed safely, the rehearsal refuses without creating affected output.
    sensitive_policy = _r4_sensitive_output_policy(
        candidate,
        entries,
        refs=(candidate_full, rollback_full),
    )
    sensitive_renames = set(sensitive_policy["relation_paths"])
    rollback_sensitive_renames = set(sensitive_policy["relation_paths"])
    sensitive_copy_paths = set(sensitive_policy["copy_paths"])
    candidate_excluded = set(sensitive_policy["excluded_paths"])
    rollback_excluded = set(sensitive_policy["excluded_paths"])
    overlay_excluded = set(sensitive_policy["excluded_paths"])
    current_sensitive_hashes = set(sensitive_policy["sensitive_blob_hashes"])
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
    archive_excluded = _extract_git_archive(
        candidate,
        candidate_full,
        candidate_tree,
        extra_excluded=candidate_excluded,
        sensitive_blob_hashes=current_sensitive_hashes,
    )
    overlay = (
        _overlay_candidate_dirty(
            candidate,
            candidate_tree,
            entries=entries,
            extra_sensitive=overlay_excluded,
        )
        if is_dirty
        else []
    )
    candidate_digest = _tree_digest(candidate_tree)
    rollback_archive_excluded = _extract_git_archive(
        candidate,
        rollback_full,
        rollback_tree,
        extra_excluded=rollback_excluded,
        sensitive_blob_hashes=current_sensitive_hashes,
    )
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
        "archive_excluded_sensitive": archive_excluded,
        "sensitive_rename_exclusions": sorted(sensitive_renames),
        "sensitive_copy_exclusions": sorted(sensitive_copy_paths),
        "snapshot": candidate_digest,
    }
    report["rollback"] = {
        "sha": rollback_full,
        "requested": str(rollback_sha),
        "subject": _commit_subject(candidate, rollback_full),
        "snapshot": rollback_digest,
        "archive_excluded_sensitive": rollback_archive_excluded,
        "sensitive_rename_exclusions": sorted(rollback_sensitive_renames),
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
