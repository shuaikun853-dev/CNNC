"""Parameterized R4 private-attempt delivery namespace.

The frozen legacy ``instant_exports`` implementation remains the compatibility
reader/writer baseline.  New domains (``early_exports``) reuse this single
engine for their own export lock, publication gate, owner-proven private
attempts, immutable record/commit, revocation tombstones and quarantine.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import Any, Callable, Mapping

from app.services.daily_audit_store import ProcessLock


TENANT_ID = "188605"
POOL_ID = "222"
_ATTEMPT_RE = re.compile(r"^att_[0-9a-f]{32}$")
_EXPORT_ID_RE = re.compile(r"^exp_[0-9a-f]{32}$")
_ATTEMPT_FILES = {"owner.json", "workbook.xlsx", "record.json", "commit.json"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class DeliveryNamespace:
    name: str
    relative_root: str
    schema_version: int
    delivery_format: str
    record_kind: str
    commit_kind: str
    owner_kind: str
    revocation_kind: str
    display_version: str
    download_kind: str
    key_domain: str
    fingerprint_domain: str
    quarantine_relative_root: str
    busy_message: str
    command: str
    revocation_includes_format: bool = True
    legacy_registry_enabled: bool = False
    export_lock_name: str = ".export.lock"
    gate_lock_name: str = ".delivery-gate.lock"

    def root(self, run_dir: Path) -> Path:
        return run_dir / self.relative_root

    def attempts_dir(self, run_dir: Path) -> Path:
        return self.root(run_dir) / "attempts"

    def commits_dir(self, run_dir: Path) -> Path:
        return self.root(run_dir) / "commits"

    def revocations_dir(self, run_dir: Path) -> Path:
        return self.root(run_dir) / "revocations"

    def quarantine_dir(self, run_dir: Path) -> Path:
        return run_dir / self.quarantine_relative_root

    def quarantine_attempts_dir(self, run_dir: Path) -> Path:
        return self.quarantine_dir(run_dir) / "attempts"

    def quarantine_revoked_dir(self, run_dir: Path) -> Path:
        return self.quarantine_dir(run_dir) / "revoked"

    def export_lock_path(self, run_dir: Path) -> Path:
        return self.root(run_dir) / self.export_lock_name

    def gate_lock_path(self, run_dir: Path) -> Path:
        return self.root(run_dir) / self.gate_lock_name

    def gate_owner_path(self, run_dir: Path) -> Path:
        gate = self.gate_lock_path(run_dir)
        return gate.with_name(gate.name + ".owner.json")

    def attempt_dir(self, run_dir: Path, attempt_id: str) -> Path:
        return self.attempts_dir(run_dir) / attempt_id

    def record_relative_path(self, attempt_id: str) -> str:
        return f"{self.relative_root}/attempts/{attempt_id}/record.json"

    def workbook_relative_path(self, attempt_id: str) -> str:
        return f"{self.relative_root}/attempts/{attempt_id}/workbook.xlsx"

    def commit_relative_path(self, attempt_id: str) -> str:
        return f"{self.relative_root}/attempts/{attempt_id}/commit.json"

    def commit_path(self, run_dir: Path, export_id: str) -> Path:
        return self.commits_dir(run_dir) / f"{export_id}.json"

    def revocation_path(self, run_dir: Path, attempt_id: str) -> Path:
        return self.revocations_dir(run_dir) / f"{attempt_id}.json"

    def idempotency_key_hash(self, raw_key: str) -> str:
        raw = raw_key.encode("utf-8")
        if self.key_domain:
            raw = self.key_domain.encode("utf-8") + raw
        return hashlib.sha256(raw).hexdigest()

    def request_fingerprint(self, business_date: str, key_hash: str) -> str:
        if self.name == "early_closeout_v1":
            text = f"early_closeout_v1|{business_date}|{TENANT_ID}|{POOL_ID}|{key_hash}"
        else:
            text = f"{business_date}|{TENANT_ID}|{POOL_ID}|snapshot|{key_hash}"
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


INSTANT_SNAPSHOT_NAMESPACE = DeliveryNamespace(
    name="instant_exports",
    relative_root="instant_exports",
    schema_version=2,
    delivery_format="instant_snapshot_commit_v2",
    record_kind="instant_snapshot_record",
    commit_kind="instant_snapshot_commit",
    owner_kind="instant_snapshot_attempt_owner",
    revocation_kind="instant_snapshot_revocation",
    display_version="progress_snapshot_v1",
    download_kind="snapshot",
    key_domain="",
    fingerprint_domain="snapshot",
    quarantine_relative_root="quarantine/instant_exports",
    busy_message="已有即时出表正在进行，请稍后重试",
    command="instant-snapshot-export",
    revocation_includes_format=False,
    legacy_registry_enabled=True,
)

EARLY_CLOSEOUT_NAMESPACE = DeliveryNamespace(
    name="early_closeout_v1",
    relative_root="early_exports",
    schema_version=1,
    delivery_format="early_closeout_v1",
    record_kind="early_closeout_record",
    commit_kind="early_closeout_commit",
    owner_kind="early_closeout_attempt_owner",
    revocation_kind="early_closeout_revocation",
    display_version="early_closeout_v1",
    download_kind="early",
    key_domain="early_closeout_v1\0",
    fingerprint_domain="early_closeout_v1",
    quarantine_relative_root="early_exports/quarantine",
    busy_message="已有提前出表正在进行，请稍后重试",
    command="early-closeout-export",
)


def json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_exclusive_bytes(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def regular_info(path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _REPARSE
        or getattr(info, "st_nlink", 1) not in (1, 2)
    ):
        return None
    return info


def owned_file_identity(path: Path) -> dict[str, Any]:
    info = regular_info(path)
    if info is None:
        raise OSError(f"not an ordinary private attempt file: {path.name}")
    data = path.read_bytes()
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "device": int(getattr(info, "st_dev", 0)),
        "inode": int(getattr(info, "st_ino", 0)),
    }


def write_owner(attempt_dir: Path, owner: Mapping[str, Any]) -> None:
    raw = json_bytes(owner)
    temp = attempt_dir / f".owner.{secrets.token_hex(8)}.new"
    try:
        write_exclusive_bytes(temp, raw)
        os.replace(temp, attempt_dir / "owner.json")
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def record_owner_file(owner: dict[str, Any], attempt_dir: Path, name: str) -> None:
    owner.setdefault("files", {})[name] = owned_file_identity(attempt_dir / name)
    write_owner(attempt_dir, owner)


def owner_manifest_for_attempt(
    namespace: DeliveryNamespace, run_dir: Path, attempt_id: str
) -> dict[str, Any] | None:
    if not _ATTEMPT_RE.fullmatch(str(attempt_id or "")):
        return None
    attempt_dir = namespace.attempt_dir(run_dir, attempt_id)
    try:
        directory_info = os.lstat(attempt_dir)
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or getattr(directory_info, "st_file_attributes", 0) & _REPARSE
        ):
            return None
        entries = {entry.name for entry in attempt_dir.iterdir()}
    except OSError:
        return None
    if not entries or not entries.issubset(_ATTEMPT_FILES) or "owner.json" not in entries:
        return None
    owner_path = attempt_dir / "owner.json"
    if regular_info(owner_path) is None:
        return None
    try:
        owner = json.loads(owner_path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(owner, dict):
        return None
    if (
        type(owner.get("schema_version")) is not int
        or owner.get("schema_version") != 2
        or owner.get("kind") != namespace.owner_kind
        or owner.get("attempt_id") != attempt_id
        or not isinstance(owner.get("nonce"), str)
        or len(str(owner.get("nonce") or "")) != 32
    ):
        return None
    directory_identity = owner.get("directory_identity")
    if not isinstance(directory_identity, dict) or (
        directory_identity.get("device"), directory_identity.get("inode")
    ) != (int(getattr(directory_info, "st_dev", 0)), int(getattr(directory_info, "st_ino", 0))):
        return None
    files = owner.get("files")
    if not isinstance(files, dict) or not files:
        return None
    expected_entries = set(files) | {"owner.json"}
    if entries != expected_entries:
        return None
    for name, recorded in files.items():
        if name not in _ATTEMPT_FILES or name == "owner.json" or not isinstance(recorded, dict):
            return None
        path = attempt_dir / name
        info = regular_info(path)
        if info is None:
            return None
        if (
            int(getattr(info, "st_dev", 0)),
            int(getattr(info, "st_ino", 0)),
            int(info.st_size),
        ) != (recorded.get("device"), recorded.get("inode"), recorded.get("size")):
            return None
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() != recorded.get("sha256"):
                return None
        except OSError:
            return None
    return owner


def quarantine_owned_attempt(
    namespace: DeliveryNamespace, run_dir: Path, attempt_id: str
) -> int:
    if owner_manifest_for_attempt(namespace, run_dir, attempt_id) is None:
        return 0
    attempt_dir = namespace.attempt_dir(run_dir, attempt_id)
    parent = namespace.quarantine_attempts_dir(run_dir)
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    destination = parent / f"{attempt_id}.{secrets.token_hex(8)}"
    if owner_manifest_for_attempt(namespace, run_dir, attempt_id) is None:
        return 0
    try:
        os.replace(attempt_dir, destination)
        return 1
    except OSError:
        return 0


def path_present(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
        if os.path.islink(path):
            return True
        attributes = getattr(info, "st_file_attributes", 0)
        return bool(attributes & _REPARSE)
    except OSError:
        return True


def delivery_gate_active(namespace: DeliveryNamespace, paths: Any) -> bool:
    try:
        lock_path = namespace.gate_lock_path(paths.run_dir)
        if not os.path.lexists(lock_path):
            return False
        if is_reparse(lock_path):
            return True
        return bool(ProcessLock.inspect(lock_path).get("active"))
    except Exception:  # noqa: BLE001 - cannot prove idle => do not expose
        return True


def gate_blocks(
    namespace: DeliveryNamespace,
    paths: Any,
    export_id: str,
    attempt_id: str | None = None,
) -> bool:
    if not delivery_gate_active(namespace, paths):
        return False
    gate = namespace.gate_lock_path(paths.run_dir)
    try:
        meta = json.loads(namespace.gate_owner_path(paths.run_dir).read_text(encoding="utf-8"))
        if isinstance(meta, dict) and meta.get("lock_identity") == str(gate.resolve()):
            if attempt_id is None:
                return False
            return meta.get("export_id") == export_id and meta.get("attempt_id") == attempt_id
    except (OSError, ValueError, UnicodeError):
        pass
    return True


def revoke_attempt(
    namespace: DeliveryNamespace,
    paths: Any,
    export_id: str,
    attempt_id: str,
    business_date: str,
    reason: str,
) -> bool:
    marker = namespace.revocation_path(paths.run_dir, attempt_id)
    payload = {
        "schema_version": namespace.schema_version,
        "kind": namespace.revocation_kind,
        "export_id": export_id,
        "attempt_id": attempt_id,
        "business_date": business_date,
        "reason": reason,
    }
    if namespace.revocation_includes_format:
        payload["delivery_format"] = namespace.delivery_format
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        write_exclusive_bytes(marker, json_bytes(payload))
    except FileExistsError:
        pass
    except OSError:
        pass
    try:
        os.lstat(marker)
        return True
    except OSError:
        return False


def revoked_for_attempt(namespace: DeliveryNamespace, paths: Any, attempt_id: str) -> bool:
    return path_present(namespace.revocation_path(paths.run_dir, attempt_id))


def acquire_export_lock(
    namespace: DeliveryNamespace,
    paths: Any,
    deadline: float,
    monotonic: Callable[[], float],
    *,
    error_cls: type[Exception],
    wait_seconds: float = 2.0,
    owner: Mapping[str, Any] | None = None,
) -> Any:
    lock_path = namespace.export_lock_path(paths.run_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_deadline = min(deadline, monotonic() + wait_seconds)
    while True:
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        lock = ProcessLock(lock_path)
        try:
            return lock.acquire(owner=dict(owner or {"pid": os.getpid(), "command": namespace.name}))
        except Exception as exc:  # LeaseUnavailable
            now = monotonic()
            if now >= deadline:
                raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504) from exc
            if now >= lock_deadline:
                raise error_cls("EXPORT_BUSY", namespace.busy_message, status=429) from exc
            time.sleep(min(0.03, max(0.001, min(deadline, lock_deadline) - now)))


def acquire_publication_gate(
    namespace: DeliveryNamespace,
    paths: Any,
    deadline: float,
    monotonic: Callable[[], float],
    *,
    owner: Mapping[str, Any],
    error_cls: type[Exception],
) -> Any:
    gate = ProcessLock(namespace.gate_lock_path(paths.run_dir))
    while True:
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        try:
            return gate.acquire(owner=owner)
        except Exception as exc:
            now = monotonic()
            if now >= deadline:
                raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504) from exc
            time.sleep(min(0.02, max(0.001, deadline - now)))


def recover_unfinished_attempts(
    namespace: DeliveryNamespace,
    paths: Any,
    business_date: str,
    *,
    export_id_re: re.Pattern[str],
) -> int:
    """Writer-only cleanup of dead private attempts; never touches other namespaces."""

    if delivery_gate_active(namespace, paths):
        return 0
    attempts = namespace.attempts_dir(paths.run_dir)
    if not attempts.is_dir():
        return 0
    try:
        names = sorted(path.name for path in attempts.iterdir())
    except OSError:
        return 0
    moved = 0
    for attempt_id in names:
        attempt_dir = attempts / attempt_id
        owner_path = attempt_dir / "owner.json"
        if regular_info(owner_path) is None:
            continue
        try:
            quick_owner = json.loads(owner_path.read_bytes().decode("utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if not isinstance(quick_owner, dict):
            continue
        quick_export_id = str(quick_owner.get("export_id") or "")
        if not export_id_re.fullmatch(quick_export_id):
            continue
        if os.path.lexists(namespace.commit_path(paths.run_dir, quick_export_id)):
            continue
        owner = owner_manifest_for_attempt(namespace, paths.run_dir, attempt_id)
        if owner is None or owner.get("business_date") != business_date:
            continue
        export_id = str(owner.get("export_id") or "")
        if export_id != quick_export_id:
            continue
        moved += quarantine_owned_attempt(namespace, paths.run_dir, attempt_id)
    return moved


def quiesce_and_recover(
    namespace: DeliveryNamespace,
    paths: Any,
    business_date: str,
    monotonic: Callable[[], float],
    deadline: float,
    *,
    export_id_re: re.Pattern[str],
    error_cls: type[Exception],
) -> None:
    while delivery_gate_active(namespace, paths):
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        time.sleep(0.02)
    recover_unfinished_attempts(
        namespace, paths, business_date, export_id_re=export_id_re
    )
    if monotonic() >= deadline:
        raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)


def find_idempotent_delivery(
    namespace: DeliveryNamespace,
    paths: Any,
    *,
    key_hash: str,
    request_fingerprint: str,
    business_date: str,
    error_cls: type[Exception],
    inspect_candidate: Callable[[str], tuple[Mapping[str, Any] | None, str]],
    revoked_reason: str,
    uncertain_reasons: set[str],
) -> dict[str, Any] | None:
    """Scan this namespace's public registrations for one idempotent match.

    The candidate is only returned after the caller's fresh verifier has
    accepted it and its durable key binding agrees with the requested key.
    Legacy namespaces additionally consult the pre-v2 registry directory.
    """

    directories = [namespace.commits_dir(paths.run_dir)]
    if namespace.legacy_registry_enabled:
        directories.append(namespace.root(paths.run_dir) / "registry")
    ids: set[str] = set()
    for directory in directories:
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503) from exc
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        try:
            entries = list(directory.iterdir())
        except OSError as exc:
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503) from exc
        for path in entries:
            if not path.name.startswith("exp_") or not path.name.endswith(".json"):
                continue
            export_id = path.name[:-5]
            if _EXPORT_ID_RE.fullmatch(export_id):
                ids.add(export_id)
    for export_id in sorted(ids):
        commit_path = namespace.commit_path(paths.run_dir, export_id)
        lookup_path = commit_path
        if namespace.legacy_registry_enabled and not path_present(commit_path):
            lookup_path = namespace.root(paths.run_dir) / "registry" / f"{export_id}.json"
        try:
            lookup_info = os.lstat(lookup_path)
            if (
                not stat.S_ISREG(lookup_info.st_mode)
                or getattr(lookup_info, "st_file_attributes", 0) & _REPARSE
            ):
                raise OSError("lookup path is not an ordinary file")
            candidate = json.loads(lookup_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503) from exc
        if not isinstance(candidate, dict):
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        candidate_key = candidate.get("idempotency_key_sha256")
        candidate_fingerprint = candidate.get("request_fingerprint")
        key_valid = isinstance(candidate_key, str) and re.fullmatch(r"[0-9a-f]{64}", candidate_key) is not None
        fingerprint_valid = (
            isinstance(candidate_fingerprint, str)
            and re.fullmatch(r"[0-9a-f]{64}", candidate_fingerprint) is not None
        )
        if not key_valid and not fingerprint_valid:
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        same_key = (key_valid and candidate_key == key_hash) or (
            fingerprint_valid and candidate_fingerprint == request_fingerprint
        )
        if not same_key:
            continue
        record, error = inspect_candidate(export_id)
        if error == revoked_reason:
            continue
        if error in uncertain_reasons:
            raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
        if record is None:
            raise error_cls("REGISTERED_EXPORT_UNAVAILABLE", status=409)
        if record.get("idempotency_key_sha256") == key_hash:
            return dict(record)
        raise error_cls("EXPORT_REGISTRY_UNVERIFIABLE", status=503)
    return None


def timed_record_view(
    record: Mapping[str, Any],
    timings: Mapping[str, float],
    registration_started: float,
    started_perf: float,
) -> dict[str, Any]:
    """Return the caller-only timing view without mutating the durable record."""

    finished = time.perf_counter()
    observed = dict(timings)
    observed["register_ms"] = round((finished - registration_started) * 1000.0, 3)
    observed["total_server_ms"] = round((finished - started_perf) * 1000.0, 3)
    return {**dict(record), "timings_ms": observed}


def publish_delivery_attempt(
    namespace: DeliveryNamespace,
    *,
    paths: Any,
    runtime_root: Path | str,
    business_date: str,
    export_id: str,
    attempt_id: str,
    requested_at: str,
    deadline: float,
    monotonic: Callable[[], float],
    started_perf: float,
    started_monotonic: float,
    timings: dict[str, float],
    error_cls: type[Exception],
    iso_now: Callable[[], str],
    write_workbook: Callable[[Path], Mapping[str, Any] | None],
    validate_written_file: Callable[[Path], None] | None,
    build_record: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    build_commit: Callable[[Mapping[str, Any], Mapping[str, Any], str], Mapping[str, Any]],
    verify_delivery: Callable[..., Mapping[str, Any]],
    publication_conflict_guard: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Stage one private attempt and atomically publish a shared R4 commit.

    This is the single lifecycle used by the legacy instant namespace and the
    early-closeout namespace.  Domain callers supply only capture/render and
    record-format callbacks; ownership, lock/gate ordering, hard-link commit,
    timeout revocation, rollback and quarantine are shared here.
    """

    attempts_dir = namespace.attempts_dir(paths.run_dir)
    commits_dir = namespace.commits_dir(paths.run_dir)
    revocations_dir = namespace.revocations_dir(paths.run_dir)
    attempt_dir = namespace.attempt_dir(paths.run_dir, attempt_id)
    try:
        attempts_dir.mkdir(parents=True, exist_ok=True)
        commits_dir.mkdir(parents=True, exist_ok=True)
        revocations_dir.mkdir(parents=True, exist_ok=True)
        attempt_dir.mkdir(exist_ok=False)
    except FileExistsError as exc:
        raise error_cls("EXPORT_NAME_CONFLICT", status=409) from exc
    except OSError as exc:
        raise error_cls("EXPORT_PUBLISH_FAILED", status=503) from exc
    workbook_path = attempt_dir / "workbook.xlsx"
    record_path = attempt_dir / "record.json"
    commit_path = attempt_dir / "commit.json"
    public_commit_path = namespace.commit_path(paths.run_dir, export_id)
    try:
        directory_info = os.lstat(attempt_dir)
    except OSError as exc:
        raise error_cls("EXPORT_PUBLISH_FAILED", status=503) from exc
    owner: dict[str, Any] = {
        "schema_version": 2,
        "kind": namespace.owner_kind,
        "attempt_id": attempt_id,
        "export_id": export_id,
        "business_date": business_date,
        "tenant_id": TENANT_ID,
        "commodity_pool_id": POOL_ID,
        "nonce": secrets.token_hex(16),
        "created_pid": os.getpid(),
        "directory_identity": {
            "device": int(getattr(directory_info, "st_dev", 0)),
            "inode": int(getattr(directory_info, "st_ino", 0)),
        },
        "files": {},
    }
    committed = False
    public_commit_created = False
    gate: Any | None = None
    try:
        try:
            write_exclusive_bytes(attempt_dir / "owner.json", json_bytes(owner))
        except OSError as exc:
            raise error_cls("EXPORT_PUBLISH_FAILED", status=503) from exc
        render_started = time.perf_counter()
        rendered = write_workbook(workbook_path)
        timing_view = dict(rendered or {})
        timings["render_write_ms"] = round((time.perf_counter() - render_started) * 1000.0, 3)
        rendered_at = str(timing_view.get("rendered_at") or iso_now())
        try:
            record_owner_file(owner, attempt_dir, "workbook.xlsx")
        except OSError as exc:
            raise error_cls("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        readback_started = time.perf_counter()
        if validate_written_file is not None:
            validate_written_file(workbook_path)
        workbook_raw = workbook_path.read_bytes()
        workbook_hash = hashlib.sha256(workbook_raw).hexdigest()
        expected_workbook_hash = timing_view.get("expected_workbook_sha256")
        if (
            expected_workbook_hash is not None
            and str(expected_workbook_hash).lower() != workbook_hash
        ):
            raise error_cls("EXPORT_WORKBOOK_HASH_DRIFT", status=500)
        timings["reopen_validate_hash_ms"] = round(
            (time.perf_counter() - readback_started) * 1000.0, 3
        )
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        completed_at = iso_now()
        registration_started = time.perf_counter()
        timings["pre_register_ms"] = round(
            (registration_started - started_perf) * 1000.0, 3
        )
        context = {
            "namespace": namespace,
            "paths": paths,
            "runtime_root": runtime_root,
            "business_date": business_date,
            "export_id": export_id,
            "attempt_id": attempt_id,
            "attempt_dir": attempt_dir,
            "workbook_path": workbook_path,
            "record_path": record_path,
            "commit_path": commit_path,
            "public_commit_path": public_commit_path,
            "requested_at": requested_at,
            "rendered_at": rendered_at,
            "completed_at": completed_at,
            "workbook_sha256": workbook_hash,
            "timings": timings,
        }
        record = dict(build_record(context))
        record_raw = json_bytes(record)
        try:
            write_exclusive_bytes(record_path, record_raw)
            record_owner_file(owner, attempt_dir, "record.json")
        except OSError as exc:
            raise error_cls("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
        record_digest = sha256_bytes(record_raw)
        commit_payload = dict(build_commit(context, record, record_digest))
        try:
            write_exclusive_bytes(commit_path, json_bytes(commit_payload))
            directory_info = os.lstat(attempt_dir)
            owner["directory_identity"] = {
                "device": int(getattr(directory_info, "st_dev", 0)),
                "inode": int(getattr(directory_info, "st_ino", 0)),
            }
            record_owner_file(owner, attempt_dir, "commit.json")
        except OSError as exc:
            raise error_cls("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        gate = acquire_publication_gate(
            namespace,
            paths,
            deadline,
            monotonic,
            owner={
                "pid": os.getpid(),
                "command": namespace.command,
                "business_date": business_date,
                "export_id": export_id,
                "attempt_id": attempt_id,
            },
            error_cls=error_cls,
        )
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        if owner_manifest_for_attempt(namespace, paths.run_dir, attempt_id) is None:
            raise error_cls("EXPORT_PUBLISH_FAILED", status=503)
        if publication_conflict_guard is not None and publication_conflict_guard():
            raise error_cls("EXPORT_NAME_CONFLICT", status=409)
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        try:
            os.link(commit_path, public_commit_path)
        except FileExistsError as exc:
            raise error_cls("EXPORT_NAME_CONFLICT", status=409) from exc
        except OSError as exc:
            raise error_cls("EXPORT_REGISTRY_WRITE_FAILED", status=503) from exc
        public_commit_created = True
        if publication_conflict_guard is not None and publication_conflict_guard():
            raise error_cls("EXPORT_NAME_CONFLICT", status=409)
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        verified = verify_delivery(
            export_id,
            business_date,
            runtime_root,
            fresh=True,
            _publication_gate_held=True,
        )
        if (
            not verified.get("available")
            or str(verified.get("workbook_sha256") or "").lower() != workbook_hash
        ):
            raise error_cls("EXPORT_PUBLISH_FAILED", status=503)
        if monotonic() >= deadline:
            raise error_cls("EXPORT_TIMEOUT", "export deadline exceeded", status=504)
        committed = True
        return timed_record_view(record, timings, registration_started, started_perf)
    except BaseException as exc:
        revocation_written = False
        if gate is not None and not committed and public_commit_created:
            revocation_written = revoke_attempt(
                namespace,
                paths,
                export_id,
                attempt_id,
                business_date,
                "EXPORT_TIMEOUT"
                if isinstance(exc, error_cls) and getattr(exc, "code", "") == "EXPORT_TIMEOUT"
                else "EXPORT_FAILED",
            )
            revoked = False
            try:
                if os.path.samefile(public_commit_path, commit_path):
                    public_commit_path.unlink(missing_ok=True)
                    revoked = not os.path.lexists(public_commit_path)
            except OSError:
                pass
            if not revoked:
                try:
                    if os.path.samefile(public_commit_path, commit_path):
                        revoked_dir = namespace.quarantine_revoked_dir(paths.run_dir)
                        revoked_dir.mkdir(parents=True, exist_ok=True)
                        os.replace(
                            public_commit_path,
                            revoked_dir / f"{export_id}.{secrets.token_hex(8)}.json",
                        )
                        revoked = not os.path.lexists(public_commit_path)
                except OSError:
                    pass
            if not revoked and not revocation_written:
                try:
                    if os.path.samefile(public_commit_path, commit_path):
                        with commit_path.open("wb") as stream:
                            stream.write(b'{"revoked":true}')
                            stream.flush()
                            os.fsync(stream.fileno())
                except OSError:
                    pass
        if not committed:
            if (
                isinstance(exc, error_cls)
                and getattr(exc, "code", "") == "EXPORT_TIMEOUT"
                and gate is not None
                and public_commit_created
                and not revocation_written
            ):
                try:
                    still = verify_delivery(
                        export_id,
                        business_date,
                        runtime_root,
                        fresh=True,
                        _publication_gate_held=True,
                    )
                except Exception:  # noqa: BLE001 - unknown must not become success
                    still = {}
                if (
                    still.get("available")
                    and str(still.get("workbook_sha256") or "").lower() == workbook_hash
                ):
                    committed = True
                    return timed_record_view(record, timings, registration_started, started_perf)
            try:
                quarantine_owned_attempt(namespace, paths.run_dir, attempt_id)
            except OSError:
                pass
        raise
    finally:
        if gate is not None:
            gate.release()


__all__ = [
    "DeliveryNamespace",
    "EARLY_CLOSEOUT_NAMESPACE",
    "INSTANT_SNAPSHOT_NAMESPACE",
    "TENANT_ID",
    "POOL_ID",
    "acquire_export_lock",
    "acquire_publication_gate",
    "delivery_gate_active",
    "gate_blocks",
    "find_idempotent_delivery",
    "json_bytes",
    "owner_manifest_for_attempt",
    "quarantine_owned_attempt",
    "quiesce_and_recover",
    "recover_unfinished_attempts",
    "record_owner_file",
    "regular_info",
    "revoke_attempt",
    "revoked_for_attempt",
    "sha256_bytes",
    "publish_delivery_attempt",
    "timed_record_view",
    "write_exclusive_bytes",
    "write_owner",
]
