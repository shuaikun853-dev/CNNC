"""Verified, bounded delivery registry for formal finals and instant snapshots."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Mapping

from app.services.cnnc_file_identity import inspect_audit_workbook
from app.services.incremental_audit_runtime import runtime_paths


TENANT_ID = "188605"
POOL_ID = "222"
EXPORT_ID_RE = re.compile(r"^exp_[0-9a-f]{32}$")
_CACHE_TTL_SECONDS = 15.0
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_SNAPSHOT_TX_STATES = {"PREPARED", "COMMITTED", "CONFIRMED", "ABORTED"}
_WIN_FILE_BASIC: Any = None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stat_signature(path: Path) -> tuple[Any, ...]:
    stat = path.stat()
    return (
        stat.st_dev,
        stat.st_ino,
        stat.st_ctime_ns,
        stat.st_mtime_ns,
        stat.st_size,
        _windows_change_time_ns(path),
    )


def _windows_change_time_ns(path: Path) -> int | None:
    """Return NTFS ChangeTime (not user-settable mtime) to detect in-place edits.

    Windows' stat.st_ctime is creation time, and st_mtime can be restored with
    os.utime after a same-size rewrite.  The file-basic ChangeTime advances on
    both data and timestamp changes, so it is part of the cached file identity.
    """

    if os.name != "nt":
        return None
    global _WIN_FILE_BASIC
    try:
        if _WIN_FILE_BASIC is None:
            import ctypes
            from ctypes import wintypes

            class _FileBasicInfo(ctypes.Structure):
                _fields_ = [
                    ("CreationTime", ctypes.c_longlong),
                    ("LastAccessTime", ctypes.c_longlong),
                    ("LastWriteTime", ctypes.c_longlong),
                    ("ChangeTime", ctypes.c_longlong),
                    ("FileAttributes", wintypes.DWORD),
                ]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            ]
            kernel.CreateFileW.restype = wintypes.HANDLE
            kernel.GetFileInformationByHandleEx.argtypes = [
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ]
            kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            _WIN_FILE_BASIC = (kernel, _FileBasicInfo, ctypes, wintypes)
        kernel, info_type, ctypes, wintypes = _WIN_FILE_BASIC
        handle = kernel.CreateFileW(str(path), 0x80, 0x7, None, 3, 0x02000000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            return None
        try:
            info = info_type()
            if not kernel.GetFileInformationByHandleEx(
                handle, 0, ctypes.byref(info), ctypes.sizeof(info)
            ):
                return None
            return int(info.ChangeTime)
        finally:
            kernel.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - optional identity strengthening
        return None


def _is_reparse(path: Path) -> bool:
    try:
        stat = path.lstat()
        if os.path.islink(path):
            return True
        attributes = getattr(stat, "st_file_attributes", 0)
        return bool(attributes & getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return True


def _safe_trusted_path(path: Path, trusted_root: Path) -> bool:
    try:
        root = trusted_root.resolve(strict=True)
        candidate = path.resolve(strict=True)
        if os.name == "nt":
            root_s = os.path.normcase(str(root))
            candidate_s = os.path.normcase(str(candidate))
            if os.path.commonpath([root_s, candidate_s]) != root_s:
                return False
        elif not candidate.is_relative_to(root):
            return False
        cursor = candidate
        while cursor != root and cursor.parent != cursor:
            if _is_reparse(cursor):
                return False
            cursor = cursor.parent
        if _is_reparse(root):
            return False
        return candidate.is_file()
    except (OSError, ValueError):
        return False


def _read_file_verified(path: Path) -> bytes:
    with path.open("rb") as stream:
        return stream.read()


def reset_delivery_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _public_result(result: Mapping[str, Any]) -> dict[str, Any]:
    public = {k: v for k, v in result.items() if not k.startswith("_")}
    return public


def _missing_formal(reason: str, *, state: str = "UNAVAILABLE") -> dict[str, Any]:
    return {
        "available": False,
        "kind": "formal_final",
        "state": state,
        "reason_code": reason,
        "delivery_id": None,
        "business_date": "",
        "display_version": "legacy",
        "mode": None,
        "attention": None,
    }


def verify_final_delivery(
    business_date: str, runtime_root: Path | str | None = None, *,
    _include_private: bool = False,
    fresh: bool = False,
) -> dict[str, Any]:
    """Verify durable FINALIZED registration against current file facts.

    Only the unchanged bytes of the workbook/manifest are reused from the short
    cache.  Registration scope/state/business date/frozen id/metrics and the
    trusted path binding are evaluated on every call.  Authoritative callers
    (closeout decisions and downloads) pass ``fresh=True`` to force a new read.
    """

    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    if not paths.state_path.is_file():
        return {
            **_missing_formal("FINAL_NOT_REGISTERED", state="NOT_READY"),
            "business_date": business_date,
        }
    try:
        uri = f"file:{paths.state_path.resolve().as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            run = connection.execute(
                """SELECT id, business_date, tenant_id, pool_id, state, frozen_snapshot_id,
                          final_output_path, final_manifest_hash, metrics_json
                   FROM daily_runs WHERE business_date=?""",
                (business_date,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return {**_missing_formal("STATE_READ_FAILED"), "business_date": business_date}
    if run is None:
        return {
            **_missing_formal("FINAL_NOT_REGISTERED", state="NOT_READY"),
            "business_date": business_date,
        }
    metrics = {}
    try:
        loaded_metrics = json.loads(str(run["metrics_json"] or "{}"))
        metrics = loaded_metrics if isinstance(loaded_metrics, dict) else {}
    except (TypeError, ValueError):
        metrics = {}
    base = {
        "business_date": business_date,
        "kind": "formal_final",
        "display_version": "legacy",
        "mode": "forced" if metrics.get("force_finalize") is True or metrics.get("forced") is True else "normal",
        "attention": None,
        "delivery_id": None,
        "manifest_sha256": None,
        "workbook_sha256": None,
        "frozen_snapshot_id": None,
        "row_count": None,
        "available": False,
        "state": "VERIFYING",
        "reason_code": "NOT_FINALIZED",
    }
    if str(run["tenant_id"]) != TENANT_ID or str(run["pool_id"]) != POOL_ID:
        return {**base, "state": "INVALID", "reason_code": "SCOPE_MISMATCH"}
    if str(run["state"]) != "FINALIZED":
        return {**base, "state": "VERIFYING", "reason_code": "NOT_FINALIZED"}
    frozen = run["frozen_snapshot_id"]
    registered_manifest_hash = str(run["final_manifest_hash"] or "")
    output_text = str(run["final_output_path"] or "")
    if frozen is None or not registered_manifest_hash or not output_text:
        return {**base, "state": "INVALID", "reason_code": "INCOMPLETE_FINAL_REGISTRATION"}
    try:
        frozen_int = int(frozen)
    except (TypeError, ValueError):
        return {**base, "state": "INVALID", "reason_code": "INVALID_FROZEN_ID"}
    base["frozen_snapshot_id"] = frozen_int
    output_path = Path(output_text)
    manifest_path = output_path.with_name(output_path.name + ".manifest.json")
    run_key = os.path.normcase(str(paths.run_dir.resolve(strict=False)))
    cache_key = (
        "formal_file_facts",
        business_date,
        run_key,
        os.path.normcase(output_text),
        registered_manifest_hash.lower(),
    )
    try:
        signature = (_stat_signature(output_path), _stat_signature(manifest_path))
    except OSError:
        return {**base, "state": "UNAVAILABLE", "reason_code": "REGISTERED_FILE_MISSING"}
    if not _safe_trusted_path(output_path, paths.run_dir) or not _safe_trusted_path(manifest_path, paths.run_dir):
        return {**base, "state": "INVALID", "reason_code": "TRUSTED_PATH_VIOLATION"}
    now = time.monotonic()
    facts: dict[str, Any] | None = None
    if not fresh:
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
            if (
                cached
                and cached.get("signature") == signature
                and now - float(cached.get("cached_at") or 0.0) < _CACHE_TTL_SECONDS
            ):
                candidate = cached.get("facts")
                if (
                    isinstance(candidate, dict)
                    and candidate.get("resolved_output") == str(output_path.resolve())
                ):
                    facts = candidate
    if facts is None:
        try:
            workbook_bytes = _read_file_verified(output_path)
            manifest_bytes = _read_file_verified(manifest_path)
        except OSError:
            return {**base, "state": "UNAVAILABLE", "reason_code": "REGISTERED_FILE_UNREADABLE"}
        actual_manifest_hash = sha256_bytes(manifest_bytes)
        if actual_manifest_hash.lower() != registered_manifest_hash.lower():
            return {**base, "state": "INVALID", "reason_code": "MANIFEST_HASH_MISMATCH"}
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeError, ValueError):
            return {**base, "state": "INVALID", "reason_code": "MANIFEST_UNREADABLE"}
        if not isinstance(manifest, dict):
            return {**base, "state": "INVALID", "reason_code": "MANIFEST_UNREADABLE"}
        actual_workbook_hash = sha256_bytes(workbook_bytes)
        if str(manifest.get("workbook_sha256") or "").lower() != actual_workbook_hash:
            return {**base, "state": "INVALID", "reason_code": "WORKBOOK_HASH_MISMATCH"}
        try:
            after_signature = (_stat_signature(output_path), _stat_signature(manifest_path))
        except OSError:
            return {**base, "state": "UNAVAILABLE", "reason_code": "REGISTERED_FILE_MISSING"}
        if after_signature != signature:
            return {**base, "state": "UNAVAILABLE", "reason_code": "REGISTERED_FILE_CHANGED_DURING_READ"}
        facts = {
            "manifest_sha256": actual_manifest_hash,
            "workbook_sha256": actual_workbook_hash,
            "manifest": manifest,
            "resolved_output": str(output_path.resolve()),
        }
        with _CACHE_LOCK:
            _CACHE[cache_key] = {"signature": signature, "cached_at": now, "facts": facts}

    manifest = facts["manifest"]
    actual_manifest_hash = str(facts["manifest_sha256"])
    actual_workbook_hash = str(facts["workbook_sha256"])
    if actual_manifest_hash.lower() != registered_manifest_hash.lower():
        return {**base, "state": "INVALID", "reason_code": "MANIFEST_HASH_MISMATCH"}
    if str(manifest.get("workbook_sha256") or "").lower() != actual_workbook_hash:
        return {**base, "state": "INVALID", "reason_code": "WORKBOOK_HASH_MISMATCH"}
    if str(manifest.get("business_date") or "") != business_date:
        return {**base, "state": "INVALID", "reason_code": "MANIFEST_DATE_MISMATCH"}
    scope = manifest.get("scope") or {}
    if (
        not isinstance(scope, dict)
        or str(scope.get("tenant_id")) != TENANT_ID
        or str(scope.get("commodity_pool_id")) != POOL_ID
    ):
        return {**base, "state": "INVALID", "reason_code": "MANIFEST_SCOPE_MISMATCH"}
    if str(manifest.get("frozen_snapshot_id") or "") != str(frozen_int):
        return {**base, "state": "INVALID", "reason_code": "FROZEN_ID_MISMATCH"}
    if metrics.get("frozen_snapshot_id") is not None and str(metrics.get("frozen_snapshot_id")) != str(frozen_int):
        return {**base, "state": "INVALID", "reason_code": "DURABLE_FROZEN_ID_MISMATCH"}
    completeness = metrics.get("completeness") if isinstance(metrics.get("completeness"), dict) else {}
    attention = completeness.get("state")
    base.update(
        available=True,
        state="AVAILABLE",
        reason_code="VERIFIED_FINALIZED",
        manifest_sha256=actual_manifest_hash,
        workbook_sha256=actual_workbook_hash,
        row_count=int(manifest.get("row_count") or 0),
        attention=attention if attention not in (None, "", "COMPLETE") else None,
        attention_text=(
            str(completeness.get("reason_code") or "")
            if attention not in (None, "", "COMPLETE") else ""
        ),
        delivery_id="final_" + hashlib.sha256(
            f"{business_date}|{frozen_int}|{actual_manifest_hash}".encode("utf-8")
        ).hexdigest()[:24],
        verified_at=time.time(),
        _file_path=str(output_path.resolve()),
    )
    return dict(base) if _include_private else _public_result(base)


_SNAPSHOT_COMMIT_KIND = "instant_snapshot_commit"
_SNAPSHOT_DELIVERY_FORMAT = "instant_snapshot_commit_v2"
_SNAPSHOT_COMMIT_SCHEMA = 2
_SNAPSHOT_ATTEMPT_RE = re.compile(r"^att_[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_INVALID_SNAPSHOT_REASONS = {
    "SNAPSHOT_REGISTRATION_MISMATCH",
    "TRUSTED_PATH_VIOLATION",
    "SNAPSHOT_COMMIT_INVALID",
    "SNAPSHOT_COMMIT_SCOPE_MISMATCH",
    "SNAPSHOT_COMMIT_RECORD_MISMATCH",
    "SNAPSHOT_WORKBOOK_HASH_MISMATCH",
    "SNAPSHOT_IDENTITY_INVALID",
    "SNAPSHOT_IDENTITY_MISMATCH",
    "SNAPSHOT_MARKER_ID_MISMATCH",
}


def _snapshot_registry_dir(business_date: str, runtime_root: Path | str | None = None) -> Path:
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    return paths.run_dir / "instant_exports" / "registry"


def _snapshot_attempts_dir_for_paths(paths: Any) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.attempts_dir(paths.run_dir)


def _snapshot_commits_dir_for_paths(paths: Any) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.commits_dir(paths.run_dir)


def _snapshot_commit_path_for_paths(paths: Any, export_id: str) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.commit_path(paths.run_dir, export_id)


def _snapshot_attempt_dir_for_paths(paths: Any, attempt_id: str) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.attempt_dir(paths.run_dir, attempt_id)


def _snapshot_revocations_dir_for_paths(paths: Any) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.revocations_dir(paths.run_dir)


def _snapshot_revocation_path_for_attempt(paths: Any, attempt_id: str) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.revocation_path(paths.run_dir, attempt_id)


def _snapshot_revoked_for_attempt(paths: Any, attempt_id: str) -> bool:
    """A durable revocation tombstone makes every reader reject this attempt."""

    from app.services.delivery_namespace import (
        INSTANT_SNAPSHOT_NAMESPACE,
        revoked_for_attempt,
    )

    return revoked_for_attempt(INSTANT_SNAPSHOT_NAMESPACE, paths, attempt_id)


def _snapshot_delivery_gate_path_for_paths(paths: Any) -> Path:
    from app.services.delivery_namespace import INSTANT_SNAPSHOT_NAMESPACE

    return INSTANT_SNAPSHOT_NAMESPACE.gate_lock_path(paths.run_dir)


def _delivery_gate_active_for_paths(paths: Any) -> bool:
    """Probe the publication gate without creating runtime state (GET read-only)."""

    from app.services.delivery_namespace import (
        INSTANT_SNAPSHOT_NAMESPACE,
        delivery_gate_active,
    )

    return delivery_gate_active(INSTANT_SNAPSHOT_NAMESPACE, paths)


def _snapshot_gate_blocks(paths: Any, export_id: str, attempt_id: str | None = None) -> bool:
    """Only the exact tentative v2 attempt is fenced; older/legacy stay readable."""

    from app.services.delivery_namespace import (
        INSTANT_SNAPSHOT_NAMESPACE,
        gate_blocks,
    )

    return gate_blocks(INSTANT_SNAPSHOT_NAMESPACE, paths, export_id, attempt_id)


def _snapshot_path_present(path: Path) -> bool:
    """Distinguish absent from unreadable/unknown; any uncertainty is present."""

    from app.services.delivery_namespace import path_present

    return path_present(path)


def _snapshot_json(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _snapshot_digest(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _snapshot_workbook_facts(
    path: Path,
    export_id: str,
    expected_hash: str,
    *,
    cache_kind: str,
    cache_identity: tuple[Any, ...],
    fresh: bool,
) -> tuple[dict[str, Any] | None, str]:
    """Read one registered workbook and return only facts bound to its inode."""

    try:
        signature = _stat_signature(path)
    except OSError:
        return None, "SNAPSHOT_FILE_MISSING"
    cache_key = (
        cache_kind,
        *cache_identity,
        expected_hash.lower(),
        os.path.normcase(str(path)),
    )
    now = time.monotonic()
    facts: dict[str, Any] | None = None
    if not fresh:
        with _CACHE_LOCK:
            cached = _CACHE.get(cache_key)
            if (
                cached
                and cached.get("signature") == signature
                and now - float(cached.get("cached_at") or 0.0) < _CACHE_TTL_SECONDS
            ):
                candidate = cached.get("facts")
                if isinstance(candidate, dict):
                    facts = candidate
    if facts is None:
        try:
            data = _read_file_verified(path)
        except OSError:
            return None, "SNAPSHOT_FILE_UNREADABLE"
        actual_hash = sha256_bytes(data)
        if not expected_hash or actual_hash.lower() != expected_hash.lower():
            return None, "SNAPSHOT_WORKBOOK_HASH_MISMATCH"
        try:
            identity = inspect_audit_workbook(path)
        except Exception as exc:  # noqa: BLE001
            return None, getattr(exc, "code", "SNAPSHOT_IDENTITY_INVALID")
        if identity.kind != "progress_snapshot" or identity.approval_allowed:
            return None, "SNAPSHOT_IDENTITY_MISMATCH"
        marker_export_id = str(identity.marker.get("export_id") or "")
        if marker_export_id != export_id:
            return None, "SNAPSHOT_MARKER_ID_MISMATCH"
        try:
            after_signature = _stat_signature(path)
        except OSError:
            return None, "SNAPSHOT_FILE_MISSING"
        if after_signature != signature:
            return None, "SNAPSHOT_FILE_CHANGED_DURING_READ"
        facts = {
            "actual_hash": actual_hash,
            "identity_kind": identity.kind,
            "approval_allowed": bool(identity.approval_allowed),
            "marker_export_id": marker_export_id,
        }
        with _CACHE_LOCK:
            _CACHE[cache_key] = {"signature": signature, "cached_at": now, "facts": facts}
    actual_hash = str(facts.get("actual_hash") or "")
    if facts.get("identity_kind") != "progress_snapshot" or facts.get("approval_allowed") is not False:
        return None, "SNAPSHOT_IDENTITY_MISMATCH"
    if facts.get("marker_export_id") != export_id:
        return None, "SNAPSHOT_MARKER_ID_MISMATCH"
    if not expected_hash or actual_hash.lower() != expected_hash.lower():
        return None, "SNAPSHOT_WORKBOOK_HASH_MISMATCH"
    return facts, ""


def _snapshot_v2_result(
    export_id: str,
    business_date: str,
    runtime_root: Path | str | None,
    *,
    fresh: bool,
    gate_held: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    root = paths.run_dir
    commit_path = _snapshot_commit_path_for_paths(paths, export_id)
    if not _snapshot_path_present(commit_path):
        return None, {}, "SNAPSHOT_NOT_REGISTERED"
    if not _safe_trusted_path(commit_path, root):
        return None, {}, "TRUSTED_PATH_VIOLATION"
    try:
        commit_raw = _read_file_verified(commit_path)
    except OSError:
        return None, {}, "SNAPSHOT_COMMIT_UNREADABLE"
    commit = _snapshot_json(commit_raw)
    if commit is None:
        return None, {}, "SNAPSHOT_COMMIT_INVALID"
    if (
        type(commit.get("schema_version")) is not int
        or commit.get("schema_version") != _SNAPSHOT_COMMIT_SCHEMA
        or commit.get("kind") != _SNAPSHOT_COMMIT_KIND
        or commit.get("delivery_format") != _SNAPSHOT_DELIVERY_FORMAT
        or commit.get("export_id") != export_id
        or commit.get("business_date") != business_date
    ):
        return None, {}, "SNAPSHOT_COMMIT_INVALID"
    attempt_id = commit.get("attempt_id")
    if not isinstance(attempt_id, str) or not _SNAPSHOT_ATTEMPT_RE.fullmatch(attempt_id):
        return None, {}, "SNAPSHOT_COMMIT_INVALID"
    if _snapshot_revoked_for_attempt(paths, attempt_id):
        return None, {}, "SNAPSHOT_PUBLICATION_REVOKED"
    # The gate publishes its exact attempt id before linking. An older commit
    # with the same business id (forced conflict) is not the tentative one.
    if not gate_held and _snapshot_gate_blocks(paths, export_id, attempt_id):
        return None, {}, "SNAPSHOT_PUBLICATION_IN_PROGRESS"
    if str(commit.get("tenant_id")) != TENANT_ID or str(commit.get("commodity_pool_id")) != POOL_ID:
        return None, {}, "SNAPSHOT_COMMIT_SCOPE_MISMATCH"
    if (
        commit.get("record_relative_path") != f"instant_exports/attempts/{attempt_id}/record.json"
        or commit.get("workbook_relative_path") != f"instant_exports/attempts/{attempt_id}/workbook.xlsx"
    ):
        return None, {}, "SNAPSHOT_COMMIT_INVALID"
    for name in (
        "record_sha256", "workbook_sha256", "capture_sha256",
        "idempotency_key_sha256", "request_fingerprint",
    ):
        if not _snapshot_digest(commit.get(name)):
            return None, {}, "SNAPSHOT_COMMIT_INVALID"
    attempt_dir = _snapshot_attempt_dir_for_paths(paths, attempt_id)
    record_path = root / str(commit["record_relative_path"])
    workbook_path = root / str(commit["workbook_relative_path"])
    if (
        attempt_dir.parent != _snapshot_attempts_dir_for_paths(paths)
        or record_path.parent != attempt_dir
        or workbook_path.parent != attempt_dir
        or not _safe_trusted_path(record_path, root)
        or not _safe_trusted_path(workbook_path, root)
    ):
        return None, {}, "TRUSTED_PATH_VIOLATION"
    try:
        record_raw = _read_file_verified(record_path)
    except OSError:
        return None, {}, "SNAPSHOT_COMMIT_RECORD_UNREADABLE"
    if sha256_bytes(record_raw) != commit["record_sha256"]:
        return None, {}, "SNAPSHOT_COMMIT_RECORD_MISMATCH"
    record = _snapshot_json(record_raw)
    if record is None:
        return None, {}, "SNAPSHOT_COMMIT_RECORD_MISMATCH"
    if (
        type(record.get("schema_version")) is not int
        or record.get("schema_version") != _SNAPSHOT_COMMIT_SCHEMA
        or record.get("delivery_format") != _SNAPSHOT_DELIVERY_FORMAT
        or record.get("export_id") != export_id
        or record.get("attempt_id") != attempt_id
        or record.get("business_date") != business_date
        or str(record.get("tenant_id")) != TENANT_ID
        or str(record.get("commodity_pool_id")) != POOL_ID
        or record.get("status") != "REGISTERED"
        or record.get("display_version") != "progress_snapshot_v1"
    ):
        return None, {}, "SNAPSHOT_COMMIT_RECORD_MISMATCH"
    bound = (
        "export_id", "attempt_id", "business_date", "tenant_id", "commodity_pool_id",
        "workbook_relative_path", "workbook_sha256", "capture_sha256",
        "idempotency_key_sha256", "request_fingerprint", "source_snapshot_id",
        "row_count", "completed_at", "requested_at", "rendered_at",
    )
    if any(record.get(name) != commit.get(name) for name in bound):
        return None, {}, "SNAPSHOT_COMMIT_RECORD_MISMATCH"
    expected_hash = str(commit["workbook_sha256"])
    run_key = os.path.normcase(str(root.resolve(strict=False)))
    facts, error = _snapshot_workbook_facts(
        workbook_path, export_id, expected_hash,
        cache_kind="snapshot_file_facts_v2",
        cache_identity=(business_date, run_key, export_id, attempt_id),
        fresh=fresh,
    )
    if error:
        # Keep the structurally bound record available to idempotency handling:
        # a committed-but-damaged workbook must yield REGISTERED_EXPORT_UNAVAILABLE,
        # never a fresh duplicate for the same key.
        return record, {}, error
    # A reader must not confirm while a writer holds the publication gate and
    # must not accept bytes that changed after its first read.
    if not gate_held and _snapshot_gate_blocks(paths, export_id, attempt_id):
        return None, {}, "SNAPSHOT_PUBLICATION_IN_PROGRESS"
    try:
        if (
            _read_file_verified(commit_path) != commit_raw
            or _read_file_verified(record_path) != record_raw
        ):
            return None, {}, "SNAPSHOT_COMMIT_RECORD_MISMATCH"
    except OSError:
        return None, {}, "SNAPSHOT_COMMIT_UNREADABLE"
    return record, {**facts, "_file_path": str(workbook_path)}, ""


def _snapshot_legacy_result(
    export_id: str,
    business_date: str,
    runtime_root: Path | str | None,
    *,
    fresh: bool,
    gate_held: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    root = paths.run_dir
    record_path = _snapshot_registry_dir(business_date, runtime_root) / (export_id + ".json")
    if not _snapshot_path_present(record_path):
        return None, {}, "SNAPSHOT_NOT_REGISTERED"
    if not gate_held and _snapshot_gate_blocks(paths, export_id, None):
        return None, {}, "SNAPSHOT_PUBLICATION_IN_PROGRESS"
    if not _safe_trusted_path(record_path, root):
        return None, {}, "SNAPSHOT_NOT_REGISTERED"
    try:
        record_raw = _read_file_verified(record_path)
    except FileNotFoundError:
        return None, {}, "SNAPSHOT_NOT_REGISTERED"
    except OSError:
        return None, {}, "SNAPSHOT_REGISTRY_UNREADABLE"
    if not gate_held and _snapshot_gate_blocks(paths, export_id, None):
        return None, {}, "SNAPSHOT_PUBLICATION_IN_PROGRESS"
    record = _snapshot_json(record_raw)
    if record is None:
        return None, {}, "SNAPSHOT_REGISTRY_UNREADABLE"
    if (
        type(record.get("schema_version")) is not int
        or record.get("schema_version") != 1
        or "attempt_id" in record
        or "delivery_format" in record
        or record.get("export_id") != export_id
        or record.get("business_date") != business_date
        or str(record.get("tenant_id")) != TENANT_ID
        or str(record.get("commodity_pool_id")) != POOL_ID
        or record.get("status") != "REGISTERED"
        or record.get("display_version") != "progress_snapshot_v1"
    ):
        return None, {}, "SNAPSHOT_REGISTRATION_MISMATCH"
    relative = str(record.get("workbook_relative_path") or "")
    expected_dir = (root / "instant_exports" / "files").resolve()
    try:
        path = (root / relative).resolve()
    except OSError:
        return None, {}, "TRUSTED_PATH_VIOLATION"
    expected_hash = str(record.get("workbook_sha256") or "")
    if (
        relative != f"instant_exports/files/{export_id}.xlsx"
        or path.parent != expected_dir
        or not _safe_trusted_path(path, root)
        or not _snapshot_digest(expected_hash)
    ):
        return None, {}, "TRUSTED_PATH_VIOLATION"
    run_key = os.path.normcase(str(root.resolve(strict=False)))
    facts, error = _snapshot_workbook_facts(
        path, export_id, expected_hash,
        cache_kind="snapshot_file_facts",
        cache_identity=(business_date, run_key, export_id),
        fresh=fresh,
    )
    if error:
        return record, {}, error
    if not gate_held and _snapshot_gate_blocks(paths, export_id, None):
        return None, {}, "SNAPSHOT_PUBLICATION_IN_PROGRESS"
    try:
        if _read_file_verified(record_path) != record_raw:
            return None, {}, "SNAPSHOT_REGISTRATION_MISMATCH"
    except OSError:
        return None, {}, "SNAPSHOT_REGISTRY_UNREADABLE"
    return record, {**facts, "_file_path": str(path)}, ""


def _evaluate_snapshot_delivery(
    export_id: str,
    business_date: str,
    runtime_root: Path | str | None = None,
    *,
    fresh: bool = False,
    _publication_gate_held: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """One snapshot decision used by writers and every reader path."""

    if not EXPORT_ID_RE.fullmatch(str(export_id or "")):
        return None, {}, "INVALID_DELIVERY_ID"
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    commit_path = _snapshot_commit_path_for_paths(paths, str(export_id))
    if _snapshot_path_present(commit_path):
        return _snapshot_v2_result(
            str(export_id), business_date, runtime_root,
            fresh=fresh, gate_held=_publication_gate_held,
        )
    # Any delivery_tx residue belongs to fix03's retired two-process protocol.
    # CONFIRMED cannot be distinguished from a crash residue by disk contents,
    # so it is explicitly pending and is never adopted or moved automatically.
    legacy_tx = paths.run_dir / "instant_exports" / "delivery_tx" / f"{export_id}.json"
    if _snapshot_path_present(legacy_tx):
        return None, {}, "SNAPSHOT_LEGACY_PUBLICATION_UNVERIFIED"
    return _snapshot_legacy_result(
        str(export_id), business_date, runtime_root,
        fresh=fresh, gate_held=_publication_gate_held,
    )


def _load_snapshot_record(
    export_id: str,
    business_date: str,
    runtime_root: Path | str | None = None,
    *,
    fresh: bool = False,
    _publication_gate_held: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    record, _facts, error = _evaluate_snapshot_delivery(
        export_id, business_date, runtime_root,
        fresh=fresh, _publication_gate_held=_publication_gate_held,
    )
    return record, error


def verify_snapshot_delivery(
    export_id: str,
    business_date: str,
    runtime_root: Path | str | None = None,
    *,
    _include_private: bool = False,
    fresh: bool = False,
    _publication_gate_held: bool = False,
) -> dict[str, Any]:
    base = {
        "available": False,
        "kind": "progress_snapshot",
        "state": "UNAVAILABLE",
        "reason_code": "",
        "delivery_id": str(export_id or ""),
        "business_date": business_date,
        "display_version": "progress_snapshot_v1",
        "mode": "snapshot",
        "attention": "当前快照 · 不可审批",
    }
    record, facts, error = _evaluate_snapshot_delivery(
        export_id, business_date, runtime_root,
        fresh=fresh, _publication_gate_held=_publication_gate_held,
    )
    if error or record is None:
        return {**base, "reason_code": error, "state": "INVALID" if error in _INVALID_SNAPSHOT_REASONS else "UNAVAILABLE"}
    result = {
        **base,
        "available": True,
        "state": "AVAILABLE",
        "reason_code": "VERIFIED_REGISTERED_SNAPSHOT",
        "workbook_sha256": facts["actual_hash"],
        "snapshot_id": record.get("source_snapshot_id"),
        "row_count": record.get("row_count"),
        "completed_at": record.get("completed_at"),
        "verified_at": time.time(),
        "_file_path": facts["_file_path"],
    }
    return dict(result) if _include_private else _public_result(result)


def _snapshot_candidate_ids(paths: Any, business_date: str, runtime_root: Path | str | None) -> list[str]:
    ids: set[str] = set()
    for directory in (_snapshot_commits_dir_for_paths(paths), _snapshot_registry_dir(business_date, runtime_root)):
        if not directory.is_dir():
            continue
        try:
            for path in directory.glob("exp_*.json"):
                export_id = path.name[:-5]
                if EXPORT_ID_RE.fullmatch(export_id):
                    ids.add(export_id)
        except OSError:
            continue
    return sorted(ids)


def latest_snapshot_delivery(
    business_date: str, runtime_root: Path | str | None = None
) -> dict[str, Any]:
    missing = {
        "available": False, "kind": "progress_snapshot", "state": "NONE",
        "reason_code": "NO_REGISTERED_SNAPSHOT", "delivery_id": None,
        "business_date": business_date, "display_version": "progress_snapshot_v1",
        "mode": "snapshot", "attention": "当前快照 · 不可审批",
    }
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    candidates = _snapshot_candidate_ids(paths, business_date, runtime_root)
    if not candidates:
        return missing
    available: list[dict[str, Any]] = []
    fallback: dict[str, Any] | None = None
    for export_id in candidates:
        checked = verify_snapshot_delivery(export_id, business_date, runtime_root)
        if checked.get("available"):
            available.append(checked)
        elif fallback is None:
            fallback = checked
    if available:
        available.sort(key=lambda item: (str(item.get("completed_at") or ""), str(item.get("delivery_id") or "")))
        return available[-1]
    return fallback if fallback is not None else missing


_EARLY_ATTEMPT_RE = re.compile(r"^att_[0-9a-f]{32}$")
_EARLY_BOUND_FIELDS = (
    "export_id",
    "attempt_id",
    "business_date",
    "tenant_id",
    "commodity_pool_id",
    "workbook_relative_path",
    "workbook_sha256",
    "capture_sha256",
    "idempotency_key_sha256",
    "request_fingerprint",
    "source_snapshot_id",
    "row_count",
    "role_counts",
    "role_digest",
    "completed_at",
    "requested_at",
    "rendered_at",
)


def _early_missing(business_date: str, reason: str, *, state: str = "UNAVAILABLE") -> dict[str, Any]:
    from app.services.delivery_namespace import EARLY_CLOSEOUT_NAMESPACE

    return {
        "available": False,
        "kind": "early_closeout",
        "state": state,
        "reason_code": reason,
        "delivery_id": None,
        "business_date": business_date,
        "display_version": EARLY_CLOSEOUT_NAMESPACE.display_version,
        "mode": "early_closeout",
        "attention": "临时提前出表",
    }


def _validate_early_readback_workbook(workbook: Any, record: Mapping[str, Any]) -> str:
    from app.services.early_closeout_contract import (
        EarlyCloseoutContractError,
        validate_workbook_header,
    )

    try:
        if list(workbook.sheetnames) != ["summary", "record_results"]:
            return "EARLY_WORKBOOK_STRUCTURE_INVALID"
        if any(str(workbook[name].sheet_state) != "visible" for name in workbook.sheetnames):
            return "EARLY_WORKBOOK_STRUCTURE_INVALID"
        layout = validate_workbook_header(workbook, record.get("headers") or [])
        sheet = workbook["record_results"]
        roles = record.get("roles")
        if not isinstance(roles, list) or any(role not in {"A", "B", "C"} for role in roles):
            return "EARLY_ROLE_INVALID"
        if int(sheet.max_row) != len(roles) + 1:
            return "EARLY_ROW_COUNT_MISMATCH"
        if int(sheet.max_column) != len(layout.display_headers):
            return "EARLY_COLUMN_COUNT_MISMATCH"
        if str(sheet.cell(1, 1).value or "") == "":
            return "EARLY_WORKBOOK_STRUCTURE_INVALID"
        for index, role in enumerate(roles):
            if role != "C":
                continue
            excel_row = index + 2
            for column in layout.appended_positions:
                if sheet.cell(excel_row, int(column)).value is not None:
                    return "EARLY_C_APPENDED_VALUE_NOT_EMPTY"
            for column in range(1, int(sheet.max_column) + 1):
                fill_type = str(sheet.cell(excel_row, column).fill.fill_type or "").lower()
                if fill_type not in {"", "none"}:
                    return "EARLY_C_FILL_NOT_CLEARED"
        summary = workbook["summary"]
        summary_headers = [
            str(summary.cell(1, column).value or "")
            for column in range(1, int(summary.max_column) + 1)
        ]
        if "总记录数" not in summary_headers:
            return "EARLY_WORKBOOK_STRUCTURE_INVALID"
        total_value = summary.cell(2, summary_headers.index("总记录数") + 1).value
        if int(total_value or 0) != len(roles):
            return "EARLY_SUMMARY_TOTAL_MISMATCH"
        return ""
    except EarlyCloseoutContractError as exc:
        return exc.code
    except Exception:  # noqa: BLE001 - malformed workbook is invalid, never a crash
        return "EARLY_WORKBOOK_STRUCTURE_INVALID"


def verify_early_closeout_delivery(
    export_id: str,
    business_date: str,
    runtime_root: Path | str | None = None,
    *,
    _include_private: bool = False,
    fresh: bool = False,
    _publication_gate_held: bool = False,
) -> dict[str, Any]:
    """Verify the independent early_exports R4 commit chain from raw bytes."""

    import io

    from app.services.delivery_namespace import (
        EARLY_CLOSEOUT_NAMESPACE as namespace,
        gate_blocks,
        revoked_for_attempt,
    )
    from app.services.early_closeout_contract import GOLD_SHA256
    from app.services.incremental_audit_materializer import WRITER_CONTRACT_VERSION

    base = _early_missing(business_date, "", state="UNAVAILABLE")
    if not EXPORT_ID_RE.fullmatch(str(export_id or "")):
        return {**base, "reason_code": "INVALID_DELIVERY_ID", "state": "INVALID"}
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    root = paths.run_dir
    commit_path = namespace.commit_path(root, str(export_id))
    if not _snapshot_path_present(commit_path):
        return {**base, "reason_code": "EARLY_NOT_REGISTERED", "state": "NOT_READY"}
    if not _safe_trusted_path(commit_path, root):
        return {**base, "reason_code": "TRUSTED_PATH_VIOLATION", "state": "INVALID"}
    try:
        before_commit_sig = _stat_signature(commit_path)
        commit_raw = _read_file_verified(commit_path)
    except OSError:
        return {**base, "reason_code": "EARLY_COMMIT_UNREADABLE", "state": "UNAVAILABLE"}
    commit = _snapshot_json(commit_raw)
    if commit is None:
        return {**base, "reason_code": "EARLY_COMMIT_INVALID", "state": "INVALID"}
    if (
        type(commit.get("schema_version")) is not int
        or commit.get("schema_version") != namespace.schema_version
        or commit.get("kind") != namespace.commit_kind
        or commit.get("delivery_format") != namespace.delivery_format
        or commit.get("export_id") != export_id
        or commit.get("business_date") != business_date
    ):
        return {**base, "reason_code": "EARLY_COMMIT_INVALID", "state": "INVALID"}
    attempt_id = commit.get("attempt_id")
    if not isinstance(attempt_id, str) or not _EARLY_ATTEMPT_RE.fullmatch(attempt_id):
        return {**base, "reason_code": "EARLY_COMMIT_INVALID", "state": "INVALID"}
    if revoked_for_attempt(namespace, paths, attempt_id):
        return {**base, "reason_code": "EARLY_PUBLICATION_REVOKED", "state": "INVALID"}
    if not _publication_gate_held and gate_blocks(namespace, paths, export_id, attempt_id):
        return {**base, "reason_code": "EARLY_PUBLICATION_IN_PROGRESS", "state": "UNAVAILABLE"}
    if str(commit.get("tenant_id")) != TENANT_ID or str(commit.get("commodity_pool_id")) != POOL_ID:
        return {**base, "reason_code": "EARLY_COMMIT_SCOPE_MISMATCH", "state": "INVALID"}
    if (
        commit.get("record_relative_path") != namespace.record_relative_path(attempt_id)
        or commit.get("workbook_relative_path") != namespace.workbook_relative_path(attempt_id)
    ):
        return {**base, "reason_code": "EARLY_COMMIT_INVALID", "state": "INVALID"}
    for name in (
        "record_sha256",
        "workbook_sha256",
        "capture_sha256",
        "idempotency_key_sha256",
        "request_fingerprint",
        "role_digest",
    ):
        if not _snapshot_digest(commit.get(name)):
            return {**base, "reason_code": "EARLY_COMMIT_INVALID", "state": "INVALID"}
    attempt_dir = namespace.attempt_dir(root, attempt_id)
    record_path = root / str(commit["record_relative_path"])
    workbook_path = root / str(commit["workbook_relative_path"])
    if (
        attempt_dir.parent != namespace.attempts_dir(root)
        or record_path.parent != attempt_dir
        or workbook_path.parent != attempt_dir
        or not _safe_trusted_path(record_path, root)
        or not _safe_trusted_path(workbook_path, root)
    ):
        return {**base, "reason_code": "TRUSTED_PATH_VIOLATION", "state": "INVALID"}
    try:
        record_raw = _read_file_verified(record_path)
    except OSError:
        return {**base, "reason_code": "EARLY_RECORD_UNREADABLE", "state": "UNAVAILABLE"}
    if sha256_bytes(record_raw) != commit["record_sha256"]:
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    record = _snapshot_json(record_raw)
    if record is None:
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    if (
        type(record.get("schema_version")) is not int
        or record.get("schema_version") != namespace.schema_version
        or record.get("kind") != namespace.record_kind
        or record.get("delivery_format") != namespace.delivery_format
        or record.get("export_id") != export_id
        or record.get("attempt_id") != attempt_id
        or record.get("business_date") != business_date
        or str(record.get("tenant_id")) != TENANT_ID
        or str(record.get("commodity_pool_id")) != POOL_ID
        or record.get("status") != "REGISTERED"
        or record.get("display_version") != namespace.display_version
        or record.get("record_results_layout") != "record_results"
        or record.get("writer_contract_version") != WRITER_CONTRACT_VERSION
        or record.get("writer_header_gold_sha256") != GOLD_SHA256
    ):
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    if any(record.get(name) != commit.get(name) for name in _EARLY_BOUND_FIELDS):
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    roles = record.get("roles")
    headers = record.get("headers")
    try:
        declared_rows = int(record.get("row_count"))
    except (TypeError, ValueError):
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    if declared_rows < 0:
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    if (
        not isinstance(roles, list)
        or len(roles) != declared_rows
        or any(role not in {"A", "B", "C"} for role in roles)
        or not isinstance(headers, list)
        or not headers
        or not all(isinstance(header, str) and header for header in headers)
    ):
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    from collections import Counter as _Counter

    expected_counts = {
        "A": roles.count("A"),
        "B": roles.count("B"),
        "C": roles.count("C"),
        "total": len(roles),
    }
    if record.get("role_counts") != expected_counts:
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    actual_role_digest = sha256_bytes(
        json.dumps(
            roles, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )
    if record.get("role_digest") != actual_role_digest:
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    expected_hash = str(commit["workbook_sha256"])
    try:
        before_workbook_sig = _stat_signature(workbook_path)
        workbook_raw = _read_file_verified(workbook_path)
    except OSError:
        return {**base, "reason_code": "EARLY_WORKBOOK_UNREADABLE", "state": "UNAVAILABLE"}
    actual_workbook_hash = sha256_bytes(workbook_raw)
    if actual_workbook_hash.lower() != expected_hash.lower() or record.get("workbook_sha256") != actual_workbook_hash:
        return {**base, "reason_code": "EARLY_WORKBOOK_HASH_MISMATCH", "state": "INVALID"}
    try:
        after_workbook_sig = _stat_signature(workbook_path)
    except OSError:
        return {**base, "reason_code": "EARLY_WORKBOOK_UNREADABLE", "state": "UNAVAILABLE"}
    if after_workbook_sig != before_workbook_sig:
        return {**base, "reason_code": "EARLY_WORKBOOK_CHANGED_DURING_READ", "state": "INVALID"}
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(workbook_raw), read_only=False, data_only=False)
    except Exception:  # noqa: BLE001
        return {**base, "reason_code": "EARLY_WORKBOOK_STRUCTURE_INVALID", "state": "INVALID"}
    try:
        structure_error = _validate_early_readback_workbook(workbook, record)
    finally:
        workbook.close()
    if structure_error:
        return {**base, "reason_code": structure_error, "state": "INVALID"}
    if not _publication_gate_held and gate_blocks(namespace, paths, export_id, attempt_id):
        return {**base, "reason_code": "EARLY_PUBLICATION_IN_PROGRESS", "state": "UNAVAILABLE"}
    if revoked_for_attempt(namespace, paths, attempt_id):
        return {**base, "reason_code": "EARLY_PUBLICATION_REVOKED", "state": "INVALID"}
    try:
        if (
            _read_file_verified(commit_path) != commit_raw
            or _read_file_verified(record_path) != record_raw
            or _stat_signature(commit_path) != before_commit_sig
            or _stat_signature(workbook_path) != before_workbook_sig
        ):
            return {**base, "reason_code": "EARLY_COMMIT_RECORD_MISMATCH", "state": "INVALID"}
    except OSError:
        return {**base, "reason_code": "EARLY_COMMIT_RECORD_UNREADABLE", "state": "UNAVAILABLE"}
    result = {
        **base,
        "available": True,
        "state": "AVAILABLE",
        "reason_code": "VERIFIED_EARLY_CLOSEOUT",
        "delivery_id": export_id,
        "workbook_sha256": actual_workbook_hash,
        "row_count": int(record["row_count"]),
        "role_counts": dict(record["role_counts"]),
        "completed_at": record.get("completed_at"),
        "requested_at": record.get("requested_at"),
        "rendered_at": record.get("rendered_at"),
        "source_snapshot_id": record.get("source_snapshot_id"),
        "source_snapshot_observed_at": record.get("source_snapshot_observed_at"),
        "idempotency_key_sha256": record.get("idempotency_key_sha256"),
        "request_fingerprint": record.get("request_fingerprint"),
        "verified_at": time.time(),
        "_file_path": str(workbook_path),
    }
    return dict(result) if _include_private else _public_result(result)


def latest_early_closeout_delivery(
    business_date: str, runtime_root: Path | str | None = None
) -> dict[str, Any]:
    """New namespace only; legacy instant snapshots never become page-latest."""

    from app.services.delivery_namespace import EARLY_CLOSEOUT_NAMESPACE

    missing = {
        **_early_missing(business_date, "NO_REGISTERED_EARLY_CLOSEOUT", state="NONE"),
    }
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    directory = EARLY_CLOSEOUT_NAMESPACE.commits_dir(paths.run_dir)
    ids: set[str] = set()
    try:
        if directory.is_dir():
            for path in directory.glob("exp_*.json"):
                export_id = path.name[:-5]
                if EXPORT_ID_RE.fullmatch(export_id):
                    ids.add(export_id)
    except OSError:
        pass
    candidates = sorted(ids)
    if not candidates:
        return missing
    available: list[dict[str, Any]] = []
    fallback: dict[str, Any] | None = None
    for export_id in candidates:
        checked = verify_early_closeout_delivery(export_id, business_date, runtime_root)
        if checked.get("available"):
            available.append(checked)
        elif fallback is None:
            fallback = checked
    if available:
        available.sort(
            key=lambda item: (
                str(item.get("completed_at") or ""),
                str(item.get("delivery_id") or ""),
            )
        )
        return available[-1]
    return fallback if fallback is not None else missing


def load_delivery_bytes(
    delivery_kind: str,
    delivery_id: str,
    business_date: str,
    runtime_root: Path | str | None = None,
) -> tuple[bytes | None, dict[str, Any]]:
    """Return bytes read from one open handle after rechecking content hash."""

    if delivery_kind == "formal":
        verified = verify_final_delivery(business_date, runtime_root, _include_private=True, fresh=True)
        expected_kind = "formal_final"
        expected_hash = verified.get("workbook_sha256")
    elif delivery_kind == "snapshot":
        verified = verify_snapshot_delivery(delivery_id, business_date, runtime_root, _include_private=True, fresh=True)
        expected_kind = "progress_snapshot"
        expected_hash = verified.get("workbook_sha256")
    elif delivery_kind in {"early", "early_closeout"}:
        verified = verify_early_closeout_delivery(
            delivery_id, business_date, runtime_root, _include_private=True, fresh=True
        )
        expected_kind = "early_closeout"
        expected_hash = verified.get("workbook_sha256")
    else:
        return None, {"available": False, "state": "INVALID", "reason_code": "INVALID_DELIVERY_TYPE"}
    if not verified.get("available") or verified.get("kind") != expected_kind:
        return None, verified
    if verified.get("delivery_id") != delivery_id:
        return None, {"available": False, "state": "INVALID", "reason_code": "DELIVERY_ID_MISMATCH"}
    path_text = str(verified.get("_file_path") or "")
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    if not path_text or not _safe_trusted_path(Path(path_text), paths.run_dir):
        return None, {"available": False, "state": "UNAVAILABLE", "reason_code": "FILE_NOT_REGISTERED"}
    path = Path(path_text)
    try:
        with path.open("rb") as stream:
            data = stream.read()
    except OSError:
        return None, {"available": False, "state": "UNAVAILABLE", "reason_code": "DELIVERY_READ_FAILED"}
    if sha256_bytes(data).lower() != str(expected_hash or "").lower():
        with _CACHE_LOCK:
            _CACHE.clear()
        return None, {"available": False, "state": "INVALID", "reason_code": "DELIVERY_CHANGED_DURING_READ"}
    # The read is authoritative: re-read current registration after the open
    # handle closes. This uses the just-verified file facts on the ordinary
    # path, so it adds no large read unless the files changed again.
    if delivery_kind == "formal":
        current = verify_final_delivery(business_date, runtime_root)
    elif delivery_kind in {"early", "early_closeout"}:
        current = verify_early_closeout_delivery(delivery_id, business_date, runtime_root)
    else:
        current = verify_snapshot_delivery(delivery_id, business_date, runtime_root)
    if (
        not current.get("available")
        or current.get("delivery_id") != delivery_id
        or str(current.get("workbook_sha256") or "").lower() != str(expected_hash or "").lower()
    ):
        return None, current
    return data, verified


__all__ = [
    "EXPORT_ID_RE",
    "latest_early_closeout_delivery",
    "load_delivery_bytes",
    "latest_snapshot_delivery",
    "reset_delivery_cache",
    "verify_final_delivery",
    "verify_early_closeout_delivery",
    "verify_snapshot_delivery",
]
