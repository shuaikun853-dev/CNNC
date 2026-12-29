"""Early-namespace equivalents of the restored legacy R4 reliability matrix."""

from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from app.services import audit_deliveries as deliveries
from app.services import delivery_namespace as dn
from app.services import early_audit_export as early
from app.services import instant_audit_export as instant
from app.services.audit_deliveries import (
    latest_early_closeout_delivery,
    load_delivery_bytes,
    verify_early_closeout_delivery,
)
from app.services.delivery_namespace import (
    EARLY_CLOSEOUT_NAMESPACE,
    INSTANT_SNAPSHOT_NAMESPACE,
)
from app.services.daily_audit_store import ProcessLock
from app.services.incremental_audit_runtime import runtime_paths
from tests.test_fix06_early_closeout import DAY, NOW, _build_day, _export
from tests.test_fix06_r4_namespace import _AdvanceMono, _WinExclusiveHandle


def _repo_root() -> str:
    return str(Path(__file__).resolve().parents[1])


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return env


def _run_child(code: str, *args: object, timeout: int = 45) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", code, *map(str, args)],
        cwd=_repo_root(),
        env=_child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


CRASH_AFTER_PUBLIC = """
import os, sys
from pathlib import Path
from app.services import early_audit_export as early
from app.services.incremental_audit_runtime import runtime_paths
root, day, key = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
commits = early.EARLY_CLOSEOUT_NAMESPACE.commits_dir(runtime_paths(day, root).run_dir).resolve()
original_link = os.link
def crash_after_link(source, target, *args, **kwargs):
    result = original_link(source, target, *args, **kwargs)
    target_path = Path(target)
    if target_path.parent == commits and target_path.name.startswith("exp_"):
        os._exit(91)
    return result
os.link = crash_after_link
early.create_early_closeout_export(
    business_date=day, runtime_root=root, idempotency_key=key, timeout_seconds=30.0
)
os._exit(92)
"""

CRASH_BEFORE_PUBLIC = """
import json, os, sys
from pathlib import Path
from app.services import early_audit_export as early
from app.services.incremental_audit_runtime import runtime_paths
root, day, key, observation = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
commits = early.EARLY_CLOSEOUT_NAMESPACE.commits_dir(runtime_paths(day, root).run_dir).resolve()
original_link = os.link
def crash_before_link(source, target, *args, **kwargs):
    target_path = Path(target)
    if target_path.parent == commits and target_path.name.startswith("exp_"):
        observation.write_text(json.dumps({
            "phase": "before_public_link", "export_id": target_path.stem
        }), encoding="utf-8")
        os._exit(93)
    return original_link(source, target, *args, **kwargs)
os.link = crash_before_link
early.create_early_closeout_export(
    business_date=day, runtime_root=root, idempotency_key=key, timeout_seconds=30.0
)
os._exit(92)
"""

EXPORT_CHILD = """
import json, os, sys, time
from app.services import early_audit_export as early
root, day, key, go = sys.argv[1:5]
while not os.path.exists(go):
    time.sleep(0.01)
try:
    result = early.create_early_closeout_export(
        business_date=day, runtime_root=root, idempotency_key=key, timeout_seconds=30.0
    )
    record = result["record"]
    print("RESULT=" + json.dumps({
        "export_id": result["export_id"], "reused": result["reused"],
        "workbook_sha256": record["workbook_sha256"],
        "row_count": record["row_count"], "roles": record["roles"],
    }))
except BaseException as exc:
    print("ERROR=" + type(exc).__name__ + ":" + str(exc))
    sys.exit(2)
"""


def _parallel_exports(root: Path, keys: list[str], go_path: Path) -> list[dict]:
    children = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", EXPORT_CHILD, str(root), DAY, key, str(go_path)],
            cwd=_repo_root(),
            env=_child_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for key in keys
    ]
    go_path.write_text("go", encoding="ascii")
    results = []
    for child in children:
        stdout, stderr = child.communicate(timeout=90)
        assert child.returncode == 0, (child.returncode, stdout, stderr)
        lines = [line[7:] for line in stdout.splitlines() if line.startswith("RESULT=")]
        assert lines, (stdout, stderr)
        results.append(json.loads(lines[-1]))
    return results


def _attempt_for_export(run_dir: Path, export_id: str) -> Path:
    for owner_path in EARLY_CLOSEOUT_NAMESPACE.attempts_dir(run_dir).glob("*/owner.json"):
        owner = json.loads(owner_path.read_text(encoding="utf-8"))
        if owner.get("export_id") == export_id:
            return owner_path.parent
    raise AssertionError(f"attempt not found for {export_id}")


def test_early_r4_public_commit_crash_is_reusable_and_bytes_survive(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    proc = _run_child(CRASH_AFTER_PUBLIC, root, DAY, "early-crash-key")
    assert proc.returncode == 91, (proc.returncode, proc.stdout, proc.stderr)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = list(EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("exp_*.json"))
    assert len(commits) == 1
    crashed_id = commits[0].stem
    verified = verify_early_closeout_delivery(crashed_id, DAY, root, fresh=True)
    assert verified["available"] is True
    data, checked = load_delivery_bytes("early", crashed_id, DAY, root)
    assert data is not None and checked["workbook_sha256"] == verified["workbook_sha256"]
    assert hashlib.sha256(data).hexdigest() == verified["workbook_sha256"]
    assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == crashed_id
    replayed = _export(
        root, key="early-crash-key", timeout_seconds=20.0, now=NOW + timedelta(seconds=1)
    )
    assert replayed["reused"] is True and replayed["export_id"] == crashed_id
    assert replayed["workbook_sha256"] == verified["workbook_sha256"]
    assert len(list(EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("exp_*.json"))) == 1


def test_early_r4_crash_before_public_commit_is_hidden_and_retry_quarantines(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    observation = tmp_path / "early-before-public.json"
    proc = _run_child(CRASH_BEFORE_PUBLIC, root, DAY, "early-before-key", observation)
    assert proc.returncode == 93, (proc.returncode, proc.stdout, proc.stderr)
    crashed_id = json.loads(observation.read_text(encoding="utf-8"))["export_id"]
    orphan = _attempt_for_export(run_dir, crashed_id)
    assert verify_early_closeout_delivery(crashed_id, DAY, root, fresh=True)["available"] is False
    assert load_delivery_bytes("early", crashed_id, DAY, root)[0] is None
    assert latest_early_closeout_delivery(DAY, root)["state"] == "NONE"
    assert not EARLY_CLOSEOUT_NAMESPACE.commit_path(run_dir, crashed_id).exists()
    retry = _export(root, key="early-before-key", now=NOW + timedelta(seconds=1))
    assert retry["reused"] is False and retry["export_id"] != crashed_id
    assert verify_early_closeout_delivery(retry["export_id"], DAY, root, fresh=True)["available"] is True
    assert not orphan.exists()
    quarantined = list(EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())
    assert len(quarantined) == 1
    assert (quarantined[0] / "workbook.xlsx").is_file()


def test_early_r4_different_key_concurrent_processes_both_publish_without_mixing(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    results = _parallel_exports(root, ["early-tab-a", "early-tab-b"], tmp_path / "early-go")
    assert len({item["export_id"] for item in results}) == 2
    assert all(item["reused"] is False for item in results)
    run_dir = runtime_paths(DAY, root).run_dir
    for item in results:
        verified = verify_early_closeout_delivery(item["export_id"], DAY, root, fresh=True)
        assert verified["available"] is True
        assert item["row_count"] == 2 and item["roles"] == ["A", "A"]
        assert verified["workbook_sha256"] == item["workbook_sha256"]
        data, checked = load_delivery_bytes("early", item["export_id"], DAY, root)
        assert data is not None and hashlib.sha256(data).hexdigest() == item["workbook_sha256"]
        commit = json.loads(
            EARLY_CLOSEOUT_NAMESPACE.commit_path(run_dir, item["export_id"]).read_text(encoding="utf-8")
        )
        stored = json.loads(
            (EARLY_CLOSEOUT_NAMESPACE.attempt_dir(run_dir, commit["attempt_id"]) / "record.json").read_text(
                encoding="utf-8"
            )
        )
        assert stored["export_id"] == item["export_id"]
        assert stored["workbook_sha256"] == item["workbook_sha256"]
    assert len(list(EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir).glob("exp_*.json"))) == 2


def test_early_r4_registry_link_disk_full_keeps_previous_export_downloadable(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    keep = _export(root, key="early-disk-full-keep")
    keep_bytes = load_delivery_bytes("early", keep["export_id"], DAY, root)[0]
    original_link = os.link

    def disk_full(source, target, *args, **kwargs):
        if Path(target).parent == commits:
            raise OSError(28, "synthetic disk full at early public link")
        return original_link(source, target, *args, **kwargs)

    monkeypatch.setattr(early.os, "link", disk_full)
    with pytest.raises(early.EarlyExportError) as raised:
        _export(root, key="early-disk-full-new")
    assert raised.value.code == "EXPORT_REGISTRY_WRITE_FAILED"
    assert [p.name for p in commits.glob("exp_*.json")] == [keep["export_id"] + ".json"]
    assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("early", keep["export_id"], DAY, root)[0] == keep_bytes
    assert list(EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())


def test_early_r4_post_link_validation_crossing_deadline_is_revoked_not_late_success(
    tmp_path, monkeypatch
):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    keep = _export(root, key="early-post-link-keep")
    keep_bytes = load_delivery_bytes("early", keep["export_id"], DAY, root)[0]
    mono = _AdvanceMono()
    original_verify = early.verify_early_closeout_delivery
    hits = []

    def verify_then_exceed(*args, **kwargs):
        result = original_verify(*args, **kwargs)
        if kwargs.get("_publication_gate_held") and not hits:
            hits.append(str(args[0]))
            mono.advance(5.5)
        return result

    monkeypatch.setattr(early, "verify_early_closeout_delivery", verify_then_exceed)
    with pytest.raises(early.EarlyExportError) as raised:
        _export(root, key="early-post-link-late", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    assert len(hits) == 1
    rejected = hits[0]
    checked = verify_early_closeout_delivery(rejected, DAY, root, fresh=True)
    assert checked["available"] is False
    assert checked["reason_code"] == "EARLY_NOT_REGISTERED"
    assert load_delivery_bytes("early", rejected, DAY, root)[0] is None
    assert [p.name for p in commits.glob("exp_*.json")] == [keep["export_id"] + ".json"]
    assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("early", keep["export_id"], DAY, root)[0] == keep_bytes
    assert list(EARLY_CLOSEOUT_NAMESPACE.revocations_dir(run_dir).glob("att_*.json"))


def test_early_r4_idempotent_revalidation_budget_expiry_keeps_existing_export(
    tmp_path, monkeypatch
):
    root, _store, _snapshot = _build_day(tmp_path)
    existing = _export(root, key="early-reuse-budget", timeout_seconds=10.0)
    existing_bytes = load_delivery_bytes("early", existing["export_id"], DAY, root)[0]
    mono = _AdvanceMono()
    original_verify = early.verify_early_closeout_delivery
    calls = []

    def slow_verify(*args, **kwargs):
        result = original_verify(*args, **kwargs)
        calls.append(result.get("available"))
        mono.advance(5.5)
        return result

    monkeypatch.setattr(early, "verify_early_closeout_delivery", slow_verify)
    with pytest.raises(early.EarlyExportError) as raised:
        _export(root, key="early-reuse-budget", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    assert calls
    monkeypatch.setattr(early, "verify_early_closeout_delivery", original_verify)
    assert verify_early_closeout_delivery(existing["export_id"], DAY, root, fresh=True)["available"] is True
    assert load_delivery_bytes("early", existing["export_id"], DAY, root)[0] == existing_bytes
    replay = _export(root, key="early-reuse-budget", timeout_seconds=10.0)
    assert replay["reused"] is True and replay["export_id"] == existing["export_id"]
    assert replay["workbook_sha256"] == existing["workbook_sha256"]


def test_early_r4_revocation_stays_fail_closed_if_unlink_and_move_fail(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    keep = _export(root, key="early-revoke-keep")
    keep_bytes = load_delivery_bytes("early", keep["export_id"], DAY, root)[0]
    mono = _AdvanceMono()
    original_link = os.link
    original_unlink = Path.unlink
    original_replace = os.replace
    hits = []

    def link_then_late(source, target, *args, **kwargs):
        result = original_link(source, target, *args, **kwargs)
        if Path(target).parent == commits and not hits:
            hits.append(Path(target).stem)
            mono.advance(5.5)
        return result

    def refuse_unlink(self, *args, **kwargs):
        if hits and self == commits / f"{hits[0]}.json":
            raise PermissionError("synthetic unlink failure during early rollback")
        return original_unlink(self, *args, **kwargs)

    def refuse_move(source, target, *args, **kwargs):
        if hits and Path(source) == commits / f"{hits[0]}.json":
            raise PermissionError("synthetic move failure during early rollback")
        return original_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(early.os, "link", link_then_late)
    monkeypatch.setattr(Path, "unlink", refuse_unlink)
    monkeypatch.setattr(early.os, "replace", refuse_move)
    with pytest.raises(early.EarlyExportError) as raised:
        _export(root, key="early-revoke-fail-closed", timeout_seconds=5.0, monotonic=mono)
    assert raised.value.code == "EXPORT_TIMEOUT"
    rejected = hits[0]
    checked = verify_early_closeout_delivery(rejected, DAY, root, fresh=True)
    assert checked["available"] is False
    assert checked["reason_code"] == "EARLY_PUBLICATION_REVOKED"
    assert load_delivery_bytes("early", rejected, DAY, root)[0] is None
    assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    assert load_delivery_bytes("early", keep["export_id"], DAY, root)[0] == keep_bytes
    assert list(EARLY_CLOSEOUT_NAMESPACE.revocations_dir(run_dir).glob("att_*.json"))
    monkeypatch.setattr(early.os, "link", original_link)
    monkeypatch.setattr(Path, "unlink", original_unlink)
    monkeypatch.setattr(early.os, "replace", original_replace)
    retried = _export(root, key="early-revoke-fail-closed", timeout_seconds=10.0)
    assert retried["reused"] is False and retried["export_id"] != rejected
    assert verify_early_closeout_delivery(retried["export_id"], DAY, root, fresh=True)["available"] is True


def test_early_r4_unrevocable_late_commit_returns_success_consistently(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    keep = _export(root, key="early-unrevocable-keep")
    mono = _AdvanceMono(1000.0)
    original_link = os.link
    original_revoke = dn.revoke_attempt
    holds: list[_WinExclusiveHandle] = []

    def link_then_lock_and_expire(source, target, *args, **kwargs):
        result = original_link(source, target, *args, **kwargs)
        target_path = Path(target)
        if not holds and target_path.parent == commits and target_path.name != keep["export_id"] + ".json":
            holds.append(_WinExclusiveHandle(target_path, 1))
            holds.append(_WinExclusiveHandle(Path(source).parent, 3, directory=True))
            mono.advance(5.5)
        return result

    monkeypatch.setattr(early.os, "link", link_then_lock_and_expire)
    monkeypatch.setattr(dn, "revoke_attempt", lambda *args, **kwargs: False)
    try:
        result = _export(
            root, key="early-unrevocable-key", timeout_seconds=5.0, monotonic=mono,
            now=NOW + timedelta(seconds=1),
        )
        assert result["reused"] is False and mono() >= 1005.0
        assert verify_early_closeout_delivery(result["export_id"], DAY, root, fresh=True)["available"] is True
        data, checked = load_delivery_bytes("early", result["export_id"], DAY, root)
        assert data is not None and checked["workbook_sha256"] == result["workbook_sha256"]
        assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == result["export_id"]
    finally:
        for hold in holds:
            hold.close()
    monkeypatch.setattr(dn, "revoke_attempt", original_revoke)
    assert _export(root, key="early-unrevocable-key", timeout_seconds=10.0)["reused"] is True


def test_early_r4_same_id_conflict_keeps_existing_commit_downloadable(tmp_path, monkeypatch):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    commits = EARLY_CLOSEOUT_NAMESPACE.commits_dir(run_dir)
    keep = _export(root, key="early-same-id-keep")
    keep_bytes = load_delivery_bytes("early", keep["export_id"], DAY, root)[0]
    original_link = os.link
    entered = threading.Event()
    release = threading.Event()
    outcome = {}

    def pause_conflicting_link(source, target, *args, **kwargs):
        target_path = Path(target)
        if target_path.parent == commits and target_path.name == keep["export_id"] + ".json":
            entered.set()
            assert release.wait(15)
        return original_link(source, target, *args, **kwargs)

    def writer():
        try:
            _export(root, key="early-same-id-conflict")
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    monkeypatch.setattr(early.os, "link", pause_conflicting_link)
    monkeypatch.setattr(
        early, "uuid4", lambda: SimpleNamespace(hex=keep["export_id"][4:])
    )
    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        assert entered.wait(8)
        assert verify_early_closeout_delivery(keep["export_id"], DAY, root, fresh=True)["available"] is True
        assert load_delivery_bytes("early", keep["export_id"], DAY, root)[0] == keep_bytes
        assert latest_early_closeout_delivery(DAY, root)["delivery_id"] == keep["export_id"]
    finally:
        release.set()
        thread.join(timeout=20)
    assert isinstance(outcome.get("error"), early.EarlyExportError)
    assert outcome["error"].code == "EXPORT_NAME_CONFLICT"
    assert load_delivery_bytes("early", keep["export_id"], DAY, root)[0] == keep_bytes
    assert verify_early_closeout_delivery(keep["export_id"], DAY, root, fresh=True)["available"] is True


def test_early_r4_replaced_orphan_is_not_claimed_and_recovery_is_idempotent(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    keep = _export(root, key="early-orphan-keep")
    observation = tmp_path / "early-orphan.json"
    proc = _run_child(CRASH_BEFORE_PUBLIC, root, DAY, "early-orphan-key", observation)
    assert proc.returncode == 93, (proc.returncode, proc.stdout, proc.stderr)
    crashed_id = json.loads(observation.read_text(encoding="utf-8"))["export_id"]
    orphan = _attempt_for_export(run_dir, crashed_id)
    workbook = orphan / "workbook.xlsx"
    replaced = b"third party replaced this private early workbook"
    workbook.write_bytes(replaced)
    first = _export(root, key="early-orphan-key", now=NOW + timedelta(seconds=1))
    assert first["reused"] is False and first["export_id"] != crashed_id
    assert workbook.read_bytes() == replaced and orphan.is_dir()
    quarantine_attempts = EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir)
    assert not (list(quarantine_attempts.iterdir()) if quarantine_attempts.is_dir() else [])
    assert verify_early_closeout_delivery(keep["export_id"], DAY, root, fresh=True)["available"] is True
    second = _export(root, key="early-orphan-again", now=NOW + timedelta(seconds=2))
    assert second["reused"] is False
    assert workbook.read_bytes() == replaced and orphan.is_dir()
    assert not (list(quarantine_attempts.iterdir()) if quarantine_attempts.is_dir() else [])


def test_both_public_exporters_use_the_same_shared_r4_primitives():
    assert instant.publish_delivery_attempt is early.publish_delivery_attempt
    assert instant.publish_delivery_attempt is dn.publish_delivery_attempt
    assert instant.find_idempotent_delivery is early.find_idempotent_delivery
    assert instant.find_idempotent_delivery is dn.find_idempotent_delivery
    assert instant.quiesce_and_recover is early.quiesce_and_recover
    assert instant.quiesce_and_recover is dn.quiesce_and_recover


def _write_owned_orphan(namespace, run_dir: Path, attempt_id: str) -> Path:
    export_id = "exp_" + attempt_id[4:]
    attempt_dir = namespace.attempt_dir(run_dir, attempt_id)
    attempt_dir.mkdir(parents=True)
    info = attempt_dir.lstat()
    owner = {
        "schema_version": 2,
        "kind": namespace.owner_kind,
        "attempt_id": attempt_id,
        "export_id": export_id,
        "business_date": DAY,
        "tenant_id": "188605",
        "commodity_pool_id": "222",
        "nonce": "a" * 32,
        "created_pid": 1,
        "directory_identity": {
            "device": int(info.st_dev),
            "inode": int(info.st_ino),
        },
        "files": {},
    }
    dn.write_owner(attempt_dir, owner)
    dn.write_exclusive_bytes(attempt_dir / "workbook.xlsx", b"private orphan workbook")
    dn.record_owner_file(owner, attempt_dir, "workbook.xlsx")
    dn.write_exclusive_bytes(attempt_dir / "record.json", b"{}")
    dn.record_owner_file(owner, attempt_dir, "record.json")
    return attempt_dir


def test_legacy_and_early_recovery_only_quarantine_their_own_private_attempts(tmp_path):
    root, _store, _snapshot = _build_day(tmp_path)
    run_dir = runtime_paths(DAY, root).run_dir
    old_attempt = _write_owned_orphan(
        INSTANT_SNAPSHOT_NAMESPACE, run_dir, "att_" + "a" * 32
    )
    new_attempt = _write_owned_orphan(
        EARLY_CLOSEOUT_NAMESPACE, run_dir, "att_" + "b" * 32
    )
    dn.recover_unfinished_attempts(
        INSTANT_SNAPSHOT_NAMESPACE,
        runtime_paths(DAY, root),
        DAY,
        export_id_re=deliveries.EXPORT_ID_RE,
    )
    assert not old_attempt.exists()
    assert new_attempt.is_dir()
    assert len(list(INSTANT_SNAPSHOT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())) == 1
    early_quarantine = EARLY_CLOSEOUT_NAMESPACE.quarantine_attempts_dir(run_dir)
    assert not (early_quarantine.exists() and list(early_quarantine.iterdir()))
    dn.recover_unfinished_attempts(
        EARLY_CLOSEOUT_NAMESPACE,
        runtime_paths(DAY, root),
        DAY,
        export_id_re=deliveries.EXPORT_ID_RE,
    )
    assert not new_attempt.exists()
    assert len(list(early_quarantine.iterdir())) == 1
    assert len(list(INSTANT_SNAPSHOT_NAMESPACE.quarantine_attempts_dir(run_dir).iterdir())) == 1


@pytest.mark.parametrize(
    ("namespace", "busy_message"),
    [
        (INSTANT_SNAPSHOT_NAMESPACE, "已有即时出表正在进行，请稍后重试"),
        (EARLY_CLOSEOUT_NAMESPACE, "已有提前出表正在进行，请稍后重试"),
    ],
)
def test_export_lock_busy_preserves_original_error_and_retries_sleep(
    tmp_path, monkeypatch, namespace, busy_message
):
    run_dir = tmp_path / "runtime" / DAY
    paths = SimpleNamespace(run_dir=run_dir)
    holder = ProcessLock(namespace.export_lock_path(run_dir))
    holder.acquire(owner={"pid": 999, "command": "lock-holder"})
    sleep_calls = []

    class AdvanceEveryRead:
        def __init__(self):
            self.value = 1000.0

        def __call__(self):
            self.value += 0.06
            return self.value

    monkeypatch.setattr(dn.time, "sleep", lambda seconds: sleep_calls.append(seconds))
    try:
        with pytest.raises(instant.InstantExportError) as raised:
            dn.acquire_export_lock(
                namespace,
                paths,
                1005.0,
                AdvanceEveryRead(),
                error_cls=instant.InstantExportError,
                wait_seconds=0.3,
                owner={"pid": 1, "command": "waiter"},
            )
        assert raised.value.code == "EXPORT_BUSY"
        assert raised.value.status == 429
        assert str(raised.value) == busy_message
        assert sleep_calls
        assert all(0 < seconds <= 0.03 for seconds in sleep_calls)
    finally:
        holder.release()
