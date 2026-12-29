"""Fix06 R4 early_exports namespace isolation, publication and recovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import ctypes.wintypes as wt
from datetime import timedelta
from importlib import import_module
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from app.services import early_audit_export as early
from app.services.audit_deliveries import (
    latest_early_closeout_delivery,
    load_delivery_bytes,
    verify_early_closeout_delivery,
)
from app.services.daily_audit_store import ProcessLock
from app.services.delivery_namespace import (
    EARLY_CLOSEOUT_NAMESPACE,
    INSTANT_SNAPSHOT_NAMESPACE,
    record_owner_file,
    write_exclusive_bytes,
)
from app.services.incremental_audit_runtime import runtime_paths
from tests.test_fix06_early_closeout import DAY, NOW, _build_day, _export


class _WinExclusiveHandle:
    """Windows handle with explicit share mode (denies what share omits)."""

    def __init__(self, path: Path, share: int, *, directory: bool = False):
        if os.name != "nt":
            pytest.skip("Windows file sharing semantics required")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
            wt.DWORD, wt.DWORD, wt.HANDLE,
        ]
        kernel.CreateFileW.restype = wt.HANDLE
        kernel.CloseHandle.argtypes = [wt.HANDLE]
        kernel.CloseHandle.restype = wt.BOOL
        self._close = kernel.CloseHandle
        flags = 0x02000000 if directory else 0
        handle = kernel.CreateFileW(str(path), 0x80000000, share, None, 3, flags, None)
        if handle in (None, 0, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = handle

    def close(self) -> None:
        if getattr(self, "handle", None):
            self._close(self.handle)
            self.handle = None


class _AdvanceMono:
    def __init__(self, start: float = 0.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


def test_new_namespace_paths_and_old_gate_lock_do_not_block_or_clean_each_other(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    old_gate = ProcessLock(INSTANT_SNAPSHOT_NAMESPACE.gate_lock_path(run_dir))
    old_gate.acquire(owner={"pid": 999, "command": "old-test"})
    try:
        result = _export(root, timeout_seconds=30)
        assert result["counts"]["total"] == 2
    finally:
        old_gate.release()
    assert EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).is_dir()
    assert INSTANT_SNAPSHOT_NAMESPACE.gate_lock_path(run_dir).exists()
    assert list(INSTANT_SNAPSHOT_NAMESPACE.commits_dir(run_dir).glob("*")) == []
    assert EARLY_CLOSEOUT_NAMESPACE.root(run_dir) == run_dir / "early_exports"
    assert EARLY_CLOSEOUT_NAMESPACE.gate_lock_path(run_dir).name == ".delivery-gate.lock"
    assert EARLY_CLOSEOUT_NAMESPACE.export_lock_path(run_dir).name == ".export.lock"
    assert EARLY_CLOSEOUT_NAMESPACE.quarantine_dir(run_dir).parent == EARLY_CLOSEOUT_NAMESPACE.root(run_dir)


def test_same_key_concurrent_requests_publish_exactly_one_new_domain_delivery(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)

    def invoke():
        return _export(root, key="shared-key", timeout_seconds=30)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: invoke(), range(2)))
    ids = {result["export_id"] for result in results}
    assert len(ids) == 1
    assert sorted(bool(result["reused"]) for result in results) == [False, True]
    run_dir = runtime_paths(DAY, root).run_dir
    commits = list(EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("exp_*.json"))
    assert len(commits) == 1
    assert latest_early_closeout_delivery(DAY, root)["delivery_id"] in ids


def test_publication_failure_quarantines_private_attempt_and_retry_still_publishes(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    original_link = early.os.link

    def fail_link(source, target):
        raise OSError("synthetic disk full during public os.link")

    monkeypatch.setattr(early.os, "link", fail_link)
    import pytest

    with pytest.raises(early.EarlyExportError):
        _export(root, key="failure-key", timeout_seconds=30)
    attempts = list(EARLY_CLOSEOUT_NAMESPACE.attempts_dir(run_dir).iterdir())
    quarantined = list(EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())
    assert attempts == []
    assert len(quarantined) == 1
    assert list(EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("*.json")) == []
    monkeypatch.setattr(early.os, "link", original_link)
    result = _export(root, key="failure-key", timeout_seconds=30)
    assert result["reused"] is False
    assert verify_early_closeout_delivery(result["export_id"], DAY, root)["available"] is True


def test_revocation_tombstone_and_gate_fence_new_reader_only(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    result = _export(root, key="fence-key")
    export_id = result["export_id"]
    run_dir = runtime_paths(DAY, root).run_dir
    record = json.loads(
        (EARLY_CLOSEOUT_NAMESPACE.attempts_dir(run_dir) / json.loads(
            (EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir) / f"{export_id}.json").read_text(encoding="utf-8")
        )["attempt_id"] / "record.json").read_text(encoding="utf-8")
    )
    attempt_id = record["attempt_id"]
    gate_lock = ProcessLock(EARLY_CLOSEOUT_NAMESPACE.gate_lock_path(run_dir))
    gate_lock.acquire(
        owner={"pid": 1234, "command": "test", "export_id": export_id, "attempt_id": attempt_id}
    )
    try:
        blocked = verify_early_closeout_delivery(export_id, DAY, root)
        assert blocked["available"] is False
        assert blocked["reason_code"] == "EARLY_PUBLICATION_IN_PROGRESS"
    finally:
        gate_lock.release()
    assert verify_early_closeout_delivery(export_id, DAY, root)["available"] is True
    marker = EARLY_CLOSEOUT_NAMESPACE.revocation_path(run_dir, attempt_id)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}", encoding="utf-8")
    revoked = verify_early_closeout_delivery(export_id, DAY, root)
    assert revoked["available"] is False and revoked["reason_code"] == "EARLY_PUBLICATION_REVOKED"
    data, _verified = load_delivery_bytes("early", export_id, DAY, root)
    assert data is None


def test_latest_early_reads_only_new_root_and_old_new_downloads_are_disjoint(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    assert latest_early_closeout_delivery(DAY, root)["state"] == "NONE"
    result = _export(root, key="latest-key")
    # A legacy-root commit record with a different id must never become latest
    # or be visible through the new verifier.
    run_dir = runtime_paths(DAY, root).run_dir
    old_commits = run_dir / "instant_exports" / "commits"
    old_commits.mkdir(parents=True, exist_ok=True)
    (old_commits / ("exp_" + "b" * 32 + ".json")).write_text("{}", encoding="utf-8")
    latest = latest_early_closeout_delivery(DAY, root)
    assert latest["available"] is True and latest["delivery_id"] == result["export_id"]
    assert verify_early_closeout_delivery("exp_" + "b" * 32, DAY, root)["reason_code"] == "EARLY_NOT_REGISTERED"
    assert load_delivery_bytes("snapshot", result["export_id"], DAY, root)[0] is None


def test_private_staging_timeout_quarantines_and_retry_publishes(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    original = early._render_early_attempt_workbook

    class ManualMono:
        def __init__(self):
            self.t = 0.0

        def __call__(self):
            return self.t

    clock = ManualMono()

    def slow(path, artifact, *, now):
        result = original(path, artifact, now=now)
        clock.t += 100.0
        return result

    monkeypatch.setattr(early, "_render_early_attempt_workbook", slow)
    import pytest

    with pytest.raises(early.EarlyExportError) as caught:
        early.create_early_closeout_export(
            business_date=DAY,
            runtime_root=root,
            idempotency_key="timeout-key",
            now=NOW,
            monotonic=clock,
            timeout_seconds=10.0,
        )
    assert caught.value.code == "EXPORT_TIMEOUT"
    assert list(EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("*.json")) == []
    assert list(EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())
    monkeypatch.setattr(early, "_render_early_attempt_workbook", original)
    result = _export(root, key="timeout-key")
    assert result["counts"]["total"] == 2


def test_name_conflict_never_overwrites_existing_public_commit(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    fixed_export = "exp_" + "d" * 32
    public = EARLY_CLOSEOUT_NAMESPACE.commit_path(run_dir, fixed_export)
    public.parent.mkdir(parents=True, exist_ok=True)
    sentinel = json.dumps(
        {
            "idempotency_key_sha256": "1" * 64,
            "request_fingerprint": "2" * 64,
            "sentinel": "must survive",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    public.write_bytes(sentinel)
    monkeypatch.setattr(early, "uuid4", lambda: SimpleNamespace(hex="d" * 32))
    import pytest

    with pytest.raises(early.EarlyExportError) as caught:
        _export(root, key="conflict-key")
    assert caught.value.code == "EXPORT_NAME_CONFLICT"
    assert public.read_bytes() == sentinel
    assert list(EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())


def test_damaged_same_key_commit_binding_blocks_duplicate_publication(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    key_hash = EARLY_CLOSEOUT_NAMESPACE.idempotency_key_hash("damaged-key")
    directory = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    export_id = "exp_" + "e" * 32
    (directory / f"{export_id}.json").write_text(
        json.dumps(
            {
                "idempotency_key_sha256": key_hash,
                "request_fingerprint": "",
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    import pytest

    with pytest.raises(early.EarlyExportError) as caught:
        _export(root, key="damaged-key")
    assert caught.value.code == "REGISTERED_EXPORT_UNAVAILABLE"
    assert list(directory.glob("*.json")) == [directory / f"{export_id}.json"]


def test_orphan_owned_private_attempt_is_quarantined_only_in_new_namespace(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    attempt_id = "att_" + "f" * 32
    attempt_dir = EARLY_CLOSEOUT_NAMESPACE.attempt_dir(run_dir, attempt_id)
    attempt_dir.mkdir(parents=True)
    owner = {
        "schema_version": 2,
        "kind": EARLY_CLOSEOUT_NAMESPACE.owner_kind,
        "attempt_id": attempt_id,
        "export_id": "exp_" + "f" * 32,
        "business_date": DAY,
        "tenant_id": "188605",
        "commodity_pool_id": "222",
        "nonce": "a" * 32,
        "created_pid": 1,
        "files": {},
    }
    write_exclusive_bytes(attempt_dir / "owner.json", early._json_bytes(owner))
    write_exclusive_bytes(attempt_dir / "workbook.xlsx", b"orphan-workbook")
    write_exclusive_bytes(attempt_dir / "record.json", b"{}")
    record_owner_file(owner, attempt_dir, "workbook.xlsx")
    record_owner_file(owner, attempt_dir, "record.json")
    info = attempt_dir.lstat()
    owner["directory_identity"] = {"device": int(info.st_dev), "inode": int(info.st_ino)}
    # Persist the directory identity without adding a commit file.
    from app.services.delivery_namespace import write_owner

    write_owner(attempt_dir, owner)
    result = _export(root, key="after-orphan")
    assert result["counts"]["total"] == 2
    assert not attempt_dir.exists()
    assert list(EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())


def test_stage_timings_are_distinct_and_externally_reconciled(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    started = time.perf_counter()
    result = _export(root, key="timing-key")
    external_ms = (time.perf_counter() - started) * 1000.0
    timings = result["record"]["timings_ms"]
    for key in (
        "capture_ms",
        "render_write_ms",
        "reopen_validate_hash_ms",
        "pre_register_ms",
        "register_ms",
        "total_server_ms",
    ):
        assert key in timings and float(timings[key]) >= 0
    assert "completed_at" in result["record"] and "requested_at" in result["record"]
    assert "rendered_at" in result["record"]
    assert result["record"]["requested_at"] <= result["record"]["rendered_at"] <= result["record"]["completed_at"]
    three = {name: float(timings[name]) for name in ("pre_register_ms", "register_ms", "total_server_ms")}
    assert all(value > 0 for value in three.values())
    assert len(set(three.values())) == 3
    assert three["total_server_ms"] >= three["pre_register_ms"]
    assert three["total_server_ms"] >= three["register_ms"]
    assert abs(three["total_server_ms"] - (three["pre_register_ms"] + three["register_ms"])) <= 0.005
    assert three["total_server_ms"] <= round(external_ms, 3) + 0.005
    run_dir = runtime_paths(DAY, root).run_dir
    commit = json.loads(
        EARLY_CLOSEOUT_NAMESPACE.commit_path(run_dir, result["export_id"]).read_text(encoding="utf-8")
    )
    stored = json.loads(
        (EARLY_CLOSEOUT_NAMESPACE.attempt_dir(run_dir, commit["attempt_id"]) / "record.json").read_text(encoding="utf-8")
    )
    assert stored["timings_ms"]["pre_register_ms"] == three["pre_register_ms"]
    # The immutable pre-commit record cannot know future durations.
    assert "register_ms" not in stored["timings_ms"]
    assert "total_server_ms" not in stored["timings_ms"]


def test_r4_p1_locked_commit_and_attempt_dir_timeout_revokes_and_keeps_visible_export(
    tmp_path, monkeypatch
):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    keep = _export(root, key="p1-keep", timeout_seconds=10.0)
    mono = _AdvanceMono(1000.0)
    original_link = early.os.link
    holds: list[_WinExclusiveHandle] = []
    locked: list[str] = []

    def link_then_hold(source, target):
        result = original_link(source, target)
        target_path = Path(target)
        if not holds and target_path.parent == commits and target_path.name != keep["export_id"] + ".json":
            locked.append(target_path.stem)
            holds.append(_WinExclusiveHandle(target_path, 1))  # read only
            holds.append(_WinExclusiveHandle(Path(source).parent, 3, directory=True))  # no rename/delete
            mono.advance(5.5)
        return result

    monkeypatch.setattr(early.os, "link", link_then_hold)
    try:
        with pytest.raises(early.EarlyExportError) as raised:
            _export(root, key="p1-key", timeout_seconds=5.0, monotonic=mono)
        assert raised.value.code == "EXPORT_TIMEOUT"
        rejected = locked[0]
        checked = verify_early_closeout_delivery(rejected, DAY, root, fresh=True)
        assert checked["available"] is False
        assert checked["reason_code"] == "EARLY_PUBLICATION_REVOKED"
        assert load_delivery_bytes("early", rejected, DAY, root)[0] is None
        assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == keep["export_id"]
        commit = json.loads((commits / f"{rejected}.json").read_bytes())
        assert (
            EARLY_CLOSEOUT_NAMESPACE.revocation_path(run_dir, commit["attempt_id"])
        ).is_file()
        retried = _export(
            root, key="p1-key", timeout_seconds=10.0, now=NOW + timedelta(seconds=1)
        )
        assert retried["reused"] is False and retried["export_id"] != rejected
        assert verify_early_closeout_delivery(retried["export_id"], DAY, root, fresh=True)["available"] is True
        assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == retried["export_id"]
    finally:
        for hold in holds:
            hold.close()


@pytest.mark.parametrize("locked_name", ["record", "commit"])
def test_r4_p2_unreadable_existing_registration_refuses_duplicate_until_released(
    tmp_path, locked_name
):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    first = _export(root, key="same-locked-key", timeout_seconds=10.0)
    commit_path = EARLY_CLOSEOUT_NAMESPACE.commit_path(run_dir, first["export_id"])
    commit = json.loads(commit_path.read_text(encoding="utf-8"))
    record_path = EARLY_CLOSEOUT_NAMESPACE.attempt_dir(run_dir, commit["attempt_id"]) / "record.json"
    handle = _WinExclusiveHandle(commit_path if locked_name == "commit" else record_path, 0)
    try:
        with pytest.raises(early.EarlyExportError) as raised:
            _export(root, key="same-locked-key", timeout_seconds=10.0)
        assert raised.value.code == "EXPORT_REGISTRY_UNVERIFIABLE"
        assert raised.value.status == 503
        assert [path.name for path in EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("exp_*.json")] == [
            first["export_id"] + ".json"
        ]
    finally:
        handle.close()
    replayed = _export(root, key="same-locked-key", timeout_seconds=10.0)
    assert replayed["reused"] is True and replayed["export_id"] == first["export_id"]
    assert load_delivery_bytes("early", first["export_id"], DAY, root)[0] is not None
