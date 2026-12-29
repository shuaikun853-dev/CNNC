"""Live registration gate for legacy colour-based approve/reject actions.

Authorization comes only from a fresh, successful ``verify_final_delivery``
against a real FINALIZED database record in the trusted runtime root and an
exact full-file workbook SHA-256 match.  File names, directories, colours,
layout and ``inspect_audit_workbook.approval_allowed`` are never authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import io
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any, Iterator, Mapping


TENANT_ID = "188605"
POOL_ID = "222"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_LOGGER = logging.getLogger(__name__)


class FormalActionGateError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"{self.code}: {message}" if message else self.code)


@dataclass(frozen=True)
class RegisteredFormalWorkbook:
    source_path: Path
    workbook_bytes: bytes
    workbook_sha256: str
    workbook: Any
    registration: Mapping[str, Any]


def _is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
        if os.path.islink(path):
            return True
        return bool(getattr(info, "st_file_attributes", 0) & _REPARSE)
    except OSError:
        return True


def _strict_date_name(name: str) -> bool:
    if not _DATE_RE.fullmatch(name):
        return False
    try:
        date.fromisoformat(name)
    except ValueError:
        return False
    return True


def _default_runtime_root() -> Path:
    from app.services.incremental_audit_runtime import DEFAULT_RUNTIME_ROOT

    return Path(DEFAULT_RUNTIME_ROOT)


def _trusted_root(runtime_root: Path | str | None) -> Path | None:
    root = Path(runtime_root) if runtime_root is not None else _default_runtime_root()
    try:
        os.lstat(root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise FormalActionGateError(
            "FORMAL_ACTION_ROOT_UNTRUSTED", "formal runtime root is unreadable"
        ) from exc
    if _is_reparse(root):
        raise FormalActionGateError(
            "FORMAL_ACTION_ROOT_UNTRUSTED", "formal runtime root is a link/reparse point"
        )
    try:
        info = os.lstat(root)
    except OSError as exc:
        raise FormalActionGateError("FORMAL_ACTION_ROOT_UNTRUSTED") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise FormalActionGateError(
            "FORMAL_ACTION_ROOT_UNTRUSTED", "formal runtime root is not a directory"
        )
    return root


def _candidate_rows(state_path: Path, business_date: str) -> list[dict[str, Any]]:
    uri = f"file:{state_path.resolve().as_posix()}?mode=ro"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT id, business_date, tenant_id, pool_id, state,
                      frozen_snapshot_id, final_output_path, final_manifest_hash,
                      metrics_json
               FROM daily_runs WHERE business_date=?""",
            (business_date,),
        ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise FormalActionGateError(
            "FORMAL_ACTION_STATE_UNREADABLE",
            "candidate state database/table is corrupt or unreadable",
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def _verified_candidate(
    entry: Path,
    root: Path,
    root_real: str,
    verify_final_delivery: Any,
) -> dict[str, Any] | None:
    """Return one authoritative candidate, or None when this date is not a candidate.

    Raising here describes only this candidate directory.  The outer iterator
    records that failure as a diagnostic and continues with unrelated dates.
    """

    try:
        info = os.lstat(entry)
    except OSError as exc:
        raise FormalActionGateError("FORMAL_ACTION_ENTRY_UNSAFE", "candidate cannot be inspected") from exc
    if bool(getattr(info, "st_file_attributes", 0) & _REPARSE) or stat.S_ISLNK(info.st_mode):
        raise FormalActionGateError(
            "FORMAL_ACTION_ENTRY_UNSAFE",
            "candidate is an unsafe link or reparse entry",
        )
    if not stat.S_ISDIR(info.st_mode):
        return None
    try:
        resolved = os.path.normcase(str(entry.resolve(strict=True)))
        if os.path.commonpath([root_real, resolved]) != root_real:
            raise FormalActionGateError("FORMAL_ACTION_PATH_ESCAPE")
    except ValueError as exc:
        raise FormalActionGateError("FORMAL_ACTION_PATH_ESCAPE") from exc
    if not _strict_date_name(entry.name):
        return None
    state_path = entry / "state.sqlite3"
    try:
        os.lstat(state_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise FormalActionGateError("FORMAL_ACTION_STATE_UNSAFE", "candidate state cannot be inspected") from exc
    state_info = os.lstat(state_path)
    if (
        not stat.S_ISREG(state_info.st_mode)
        or bool(getattr(state_info, "st_file_attributes", 0) & _REPARSE)
        or stat.S_ISLNK(state_info.st_mode)
    ):
        raise FormalActionGateError(
            "FORMAL_ACTION_STATE_UNSAFE",
            "candidate state.sqlite3 is not an ordinary regular file",
        )
    rows = _candidate_rows(state_path, entry.name)
    finalized = [
        row
        for row in rows
        if str(row.get("tenant_id")) == TENANT_ID
        and str(row.get("pool_id")) == POOL_ID
        and str(row.get("state")) == "FINALIZED"
    ]
    if not finalized:
        return None
    if len(finalized) != 1:
        raise FormalActionGateError(
            "FORMAL_ACTION_AMBIGUOUS_REGISTRATION",
            "multiple FINALIZED scope registrations exist for one date",
        )
    verified = verify_final_delivery(entry.name, root, fresh=True)
    if (
        verified.get("available") is not True
        or not _SHA256_RE.fullmatch(str(verified.get("workbook_sha256") or ""))
    ):
        raise FormalActionGateError(
            "FORMAL_ACTION_REGISTRATION_UNVERIFIABLE",
            str(verified.get("reason_code") or "FINAL_REGISTRATION_UNVERIFIABLE"),
        )
    if verified.get("business_date") != entry.name:
        raise FormalActionGateError(
            "FORMAL_ACTION_REGISTRATION_UNVERIFIABLE",
            "verified business date differs from the candidate directory",
        )
    return {
        **dict(verified),
        "registration_run_id": int(finalized[0]["id"]),
    }


def _record_candidate_diagnostic(
    diagnostics: list[dict[str, Any]] | None,
    *,
    candidate: str,
    stage: str,
    error: FormalActionGateError | Exception,
) -> None:
    if isinstance(error, FormalActionGateError):
        code = error.code
        reason_code = error.message if error.code == "FORMAL_ACTION_REGISTRATION_UNVERIFIABLE" else error.code
        message = error.message
    else:
        code = "FORMAL_ACTION_REGISTRATION_UNVERIFIABLE"
        reason_code = type(error).__name__
        message = "candidate verification raised an unexpected error"
    record = {
        "candidate": candidate,
        "business_date": candidate if _strict_date_name(candidate) else "",
        "stage": stage,
        "code": code,
        "reason_code": reason_code or code,
        "message": message,
        "exception_type": type(error).__name__,
    }
    if diagnostics is not None:
        diagnostics.append(record)
    _LOGGER.warning(
        "formal registration candidate skipped candidate=%s stage=%s code=%s reason_code=%s",
        candidate,
        stage,
        record["code"],
        record["reason_code"],
    )


def iter_registered_formal_deliveries(
    runtime_root: Path | str | None = None,
    *,
    diagnostics: list[dict[str, Any]] | None = None,
) -> Iterator[dict[str, Any]]:
    """Enumerate fresh-verified FINALIZED registrations without an index.

    Only failures that make the whole enumeration scope untrustworthy (an
    untrusted/unreadable root) fail globally.  Per-date bad state, manifests,
    files, hashes or unsafe entries become diagnostics and never become
    authorization candidates; unrelated valid dates continue to be checked.
    """

    from app.services.audit_deliveries import verify_final_delivery

    root = _trusted_root(runtime_root)
    if root is None:
        return
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise FormalActionGateError(
            "FORMAL_ACTION_ROOT_UNREADABLE", "formal runtime root cannot be listed"
        ) from exc
    try:
        root_real = os.path.normcase(str(root.resolve(strict=True)))
    except OSError as exc:
        raise FormalActionGateError(
            "FORMAL_ACTION_ROOT_UNREADABLE", "formal runtime root cannot be resolved"
        ) from exc
    for entry in entries:
        try:
            verified = _verified_candidate(entry, root, root_real, verify_final_delivery)
        except FormalActionGateError as exc:
            stage = "verification" if exc.code == "FORMAL_ACTION_REGISTRATION_UNVERIFIABLE" else "candidate"
            _record_candidate_diagnostic(
                diagnostics, candidate=entry.name, stage=stage, error=exc
            )
            continue
        except Exception as exc:  # noqa: BLE001 - one bad candidate must not disable the gate
            _record_candidate_diagnostic(
                diagnostics, candidate=entry.name, stage="verification", error=exc
            )
            continue
        if verified is not None:
            yield verified


def require_registered_formal_action_workbook(
    source: Path | str,
    action: str,
    runtime_root: Path | str | None = None,
) -> RegisteredFormalWorkbook:
    """Read one path snapshot, authorize its SHA against live registrations,
    and parse the workbook from those same in-memory bytes.
    """

    if action not in {"approve", "reject"}:
        raise ValueError("action must be approve or reject")
    path = Path(source)
    try:
        lstat_info = os.lstat(path)
    except OSError as exc:
        raise FormalActionGateError(
            "FORMAL_ACTION_WORKBOOK_UNREADABLE", "approval workbook cannot be opened"
        ) from exc
    if (
        not stat.S_ISREG(lstat_info.st_mode)
        or bool(getattr(lstat_info, "st_file_attributes", 0) & _REPARSE)
        or stat.S_ISLNK(lstat_info.st_mode)
    ):
        raise FormalActionGateError(
            "FORMAL_ACTION_WORKBOOK_UNSAFE", "approval workbook is not an ordinary file"
        )
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or bool(getattr(before, "st_file_attributes", 0) & _REPARSE)
            ):
                raise FormalActionGateError("FORMAL_ACTION_WORKBOOK_UNSAFE")
            data = stream.read()
            after = os.fstat(stream.fileno())
    except FormalActionGateError:
        raise
    except OSError as exc:
        raise FormalActionGateError(
            "FORMAL_ACTION_WORKBOOK_UNREADABLE", "approval workbook read failed"
        ) from exc
    identity_before = (
        int(before.st_dev),
        int(before.st_ino),
        int(before.st_size),
        int(before.st_mtime_ns),
        int(before.st_ctime_ns),
    )
    identity_after = (
        int(after.st_dev),
        int(after.st_ino),
        int(after.st_size),
        int(after.st_mtime_ns),
        int(after.st_ctime_ns),
    )
    if identity_before != identity_after or len(data) != int(before.st_size):
        raise FormalActionGateError(
            "FORMAL_ACTION_WORKBOOK_CHANGED_DURING_READ",
            "approval workbook identity/length changed while reading its one handle",
        )
    digest = hashlib.sha256(data).hexdigest()
    if not _SHA256_RE.fullmatch(digest):
        raise FormalActionGateError("FORMAL_ACTION_WORKBOOK_HASH_INVALID")
    matches = [
        entry
        for entry in iter_registered_formal_deliveries(runtime_root)
        if str(entry.get("workbook_sha256") or "").lower() == digest
    ]
    if not matches:
        raise FormalActionGateError(
            "FORMAL_ACTION_NOT_REGISTERED",
            "no fresh FINALIZED formal registration matches the workbook SHA-256",
        )
    if len(matches) != 1:
        raise FormalActionGateError(
            "FORMAL_ACTION_AMBIGUOUS_REGISTRATION",
            "more than one FINALIZED formal registration matches the workbook SHA-256",
        )
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except Exception as exc:  # noqa: BLE001
        raise FormalActionGateError(
            "FORMAL_ACTION_WORKBOOK_UNREADABLE", "workbook bytes cannot be parsed"
        ) from exc
    return RegisteredFormalWorkbook(
        source_path=path,
        workbook_bytes=data,
        workbook_sha256=digest,
        workbook=workbook,
        registration=dict(matches[0]),
    )


# An explicit alternate spelling; both names are the same strict gate.
read_registered_formal_action_workbook = require_registered_formal_action_workbook


__all__ = [
    "FormalActionGateError",
    "RegisteredFormalWorkbook",
    "iter_registered_formal_deliveries",
    "read_registered_formal_action_workbook",
    "require_registered_formal_action_workbook",
]
