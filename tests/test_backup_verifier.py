# -*- coding: utf-8 -*-
"""WP8 backup-verifier negative suite: every false-PASS class must FAIL.

The verifier is vendored at ``tools/backup_verify/verify_backup.py``.  These
tests build a fully synthetic backup tree, prove a positive PASS, then mutate
exactly one defect at a time and prove the verdict flips to FAIL.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools" / "backup_verify"
sys.path.insert(0, str(TOOLS_DIR))
import verify_backup  # noqa: E402


STAMP = "20261209T125323Z"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schema(connection: sqlite3.Connection) -> str:
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()
    payload = "\n".join("|".join("" if v is None else str(v) for v in row) for row in rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _make_backup(tmp_path: Path, *, restore: bool = True) -> dict[str, Path]:
    root = tmp_path / STAMP
    payload = root / "payload"
    meta = root / "backup_meta"
    (payload / "sub").mkdir(parents=True)
    (meta).mkdir(parents=True)
    (payload / "a.txt").write_text("alpha\n", encoding="utf-8")
    (payload / "sub" / "b.bin").write_bytes(b"\x01\x02\x03")

    db_path = payload / "db" / "x.sqlite3"
    db_path.parent.mkdir()
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        connection.execute("INSERT INTO t (v) VALUES ('x')")
        connection.commit()
        schema = _schema(connection)
        tables = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
    finally:
        connection.close()

    files = []
    for path in sorted(payload.rglob("*")):
        if path.is_file():
            rel = path.relative_to(payload).as_posix()
            files.append((rel, _sha256(path), path.stat().st_size))
    manifest = root / "manifest_sha256.tsv"
    manifest.write_text(
        "path\tsha256\tbytes\tmtime_utc\n"
        + "".join(f"{rel}\t{digest}\t{size}\t2026-12-09T00:00:00Z\n" for rel, digest, size in files),
        encoding="utf-8",
    )
    total_bytes = sum(size for _rel, _digest, size in files)
    (meta / "manifest_summary.json").write_text(
        json.dumps(
            {
                "action": "manifest",
                "files": len(files),
                "bytes": total_bytes,
                "manifest_sha256": _sha256(manifest),
            }
        ),
        encoding="utf-8",
    )
    db_record = {
        "rel": "db/x.sqlite3",
        "ok": True,
        "backup_bytes": db_path.stat().st_size,
        "backup_sha256": _sha256(db_path),
        "backup_integrity": "ok",
        "backup_schema_sha256": schema,
        "backup_table_count": tables,
    }
    (meta / "db_backup_manifest.jsonl").write_text(
        json.dumps(db_record) + "\n", encoding="utf-8"
    )
    (meta / "db_backup_summary.json").write_text(
        json.dumps(
            {
                "candidate_non_test_db_files": 1,
                "ok": 1,
                "failed": 0,
                "non_sqlite": 0,
                "skipped_test_db_files": 0,
                "records": [db_record],
            }
        ),
        encoding="utf-8",
    )
    (meta / "BACKUP_INFO.json").write_text(
        json.dumps(
            {
                "stamp": STAMP,
                "counts": {"payload_files": len(files), "payload_bytes": total_bytes},
                "consistency": {
                    "db_files": {"online_backed_up": 1, "failed": 0},
                    "cross_file_atomicity": "NOT_ATOMIC: test fixture",
                },
            }
        ),
        encoding="utf-8",
    )
    # SHA256SUMS.txt over metadata + ../manifest_sha256.tsv (like the real backup)
    sums = []
    for path in sorted(meta.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS.txt":
            sums.append(f"{_sha256(path)}  {path.relative_to(meta).as_posix()}")
    sums.append(f"{_sha256(manifest)}  ../manifest_sha256.tsv")
    (meta / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    paths = {"root": root, "payload": payload, "meta": meta, "manifest": manifest}
    if restore:
        restore_path = tmp_path / "restore" / "payload"
        shutil.copytree(payload, restore_path)
        paths["restore"] = restore_path
    return paths


def _verify(paths, **kwargs):
    verifier = verify_backup.Verifier(paths["root"], **kwargs)
    return verifier.run()


def _assert_fail(report, check: str):
    assert report["verdict"] == "FAIL", report["failures"][:3]
    assert any(failure["check"] == check for failure in report["failures"]), report["failures"][:5]


# ---- positive ---------------------------------------------------------------

def test_clean_synthetic_backup_passes(tmp_path):
    paths = _make_backup(tmp_path)
    report = _verify(paths, restore_root=paths["restore"], workers=2)
    assert report["verdict"] == "PASS", report["failures"][:5]
    assert report["counts"]["manifest_rows"] == 3
    assert report["counts"]["db_checked"] == 1


def test_clean_evidence_with_successful_run_record_passes(tmp_path):
    paths = _make_backup(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / f"backup_finish_run_{STAMP}.json").write_text(
        json.dumps({"exits": {"meta": 0, "restore_verify": 0, "robocopy": 1, "restore_robocopy": 1}}),
        encoding="utf-8",
    )
    (evidence / "backup_finish_console.log").write_text(
        "BACKUP_FINISH_STATUS=PASS\n", encoding="utf-8"
    )
    report = _verify(
        paths, restore_root=paths["restore"], evidence_dir=evidence, workers=2
    )
    assert report["verdict"] == "PASS", report["failures"][:5]
    assert report["counts"]["evidence_passed_runs"] == 1


# ---- false-PASS classes ------------------------------------------------------

def test_extra_payload_file_fails(tmp_path):
    paths = _make_backup(tmp_path)
    (paths["payload"] / "extra.txt").write_text("unexpected\n", encoding="utf-8")
    report = _verify(paths, restore_root=paths["restore"], workers=2)
    _assert_fail(report, "payload-extra")


def test_missing_payload_file_fails(tmp_path):
    paths = _make_backup(tmp_path)
    (paths["payload"] / "a.txt").unlink()
    report = _verify(paths, restore_root=paths["restore"], workers=2)
    _assert_fail(report, "payload")


def test_hash_mismatch_fails(tmp_path):
    paths = _make_backup(tmp_path)
    with (paths["payload"] / "sub" / "b.bin").open("ab") as handle:
        handle.write(b"tampered")
    report = _verify(paths, restore_root=paths["restore"], workers=2)
    _assert_fail(report, "payload")


def test_unreadable_file_is_never_skipped(tmp_path):
    paths = _make_backup(tmp_path)

    def exploding_sha256(path: Path):
        if Path(path).name == "a.txt":
            raise OSError("simulated permission denial")
        return verify_backup.sha256_file(path)

    verifier = verify_backup.Verifier(
        paths["root"], restore_root=paths["restore"], workers=2, sha256=exploding_sha256
    )
    report = verifier.run()
    _assert_fail(report, "payload")
    assert any("unreadable" in failure["detail"] for failure in report["failures"])


def test_empty_manifest_fails(tmp_path):
    paths = _make_backup(tmp_path)
    paths["manifest"].write_text("path\tsha256\tbytes\tmtime_utc\n", encoding="utf-8")
    report = _verify(paths, workers=2)
    _assert_fail(report, "manifest")


def test_manifest_count_mismatch_fails(tmp_path):
    paths = _make_backup(tmp_path)
    summary_path = paths["meta"] / "manifest_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["files"] = summary["files"] + 1
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    report = _verify(paths, workers=2)
    _assert_fail(report, "manifest-binding")


def test_failed_db_summary_fails(tmp_path):
    paths = _make_backup(tmp_path)
    summary_path = paths["meta"] / "db_backup_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["failed"] = 1
    summary["ok"] = 0
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    report = _verify(paths, workers=2)
    _assert_fail(report, "db")


def test_db_record_marked_not_ok_fails(tmp_path):
    paths = _make_backup(tmp_path)
    record_path = paths["meta"] / "db_backup_manifest.jsonl"
    record = json.loads(record_path.read_text(encoding="utf-8").splitlines()[0])
    record["ok"] = False
    record_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    report = _verify(paths, workers=2)
    _assert_fail(report, "db-record")


def test_fake_sqlite_in_db_record_fails(tmp_path):
    paths = _make_backup(tmp_path)
    fake = paths["payload"] / "db" / "x.sqlite3"
    fake.write_bytes(b"this is not a database" * 10)
    report = _verify(paths, workers=2)
    _assert_fail(report, "db-record")


def test_missing_stamp_binding_fails(tmp_path):
    paths = _make_backup(tmp_path)
    (paths["meta"] / "BACKUP_INFO.json").unlink()
    report = _verify(paths, workers=2)
    _assert_fail(report, "backup-info")


def test_meta_sha256sums_tamper_fails(tmp_path):
    paths = _make_backup(tmp_path)
    sums = paths["meta"] / "SHA256SUMS.txt"
    sums.write_text(sums.read_text(encoding="utf-8") + "0" * 64 + "  manifest_summary.json\n",
                    encoding="utf-8")
    report = _verify(paths, workers=2)
    _assert_fail(report, "meta-sums")


def test_restore_copy_mismatch_fails(tmp_path):
    paths = _make_backup(tmp_path)
    (paths["restore"] / "a.txt").write_text("different\n", encoding="utf-8")
    report = _verify(paths, restore_root=paths["restore"], workers=2)
    _assert_fail(report, "restore")


def test_restore_copy_extra_file_fails(tmp_path):
    paths = _make_backup(tmp_path)
    (paths["restore"] / "extra.bin").write_bytes(b"x")
    report = _verify(paths, restore_root=paths["restore"], workers=2)
    _assert_fail(report, "restore-extra")


def test_utf8_bom_run_record_is_read(tmp_path):
    """Windows PowerShell 5.1 writes BOM JSON; that must not be "unreadable"."""
    paths = _make_backup(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    record_path = evidence / f"backup_finish_run_{STAMP}.json"
    record_path.write_text(
        json.dumps({"exits": {"meta": 1, "restore_verify": 0}}), encoding="utf-8-sig"
    )
    report = _verify(paths, evidence_dir=evidence, workers=2)
    _assert_fail(report, "evidence")
    # The BOM record must be parsed and its failing exit reported (not an
    # "unreadable record" failure).
    assert any("failing exits" in failure["detail"] for failure in report["failures"])
    assert not any("unreadable" in failure["detail"] for failure in report["failures"])


def test_failed_orchestrator_run_record_fails(tmp_path):
    paths = _make_backup(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / f"backup_finish_run_{STAMP}.json").write_text(
        json.dumps({"exits": {"meta": 1, "restore_verify": 0}}), encoding="utf-8"
    )
    report = _verify(
        paths, restore_root=paths["restore"], evidence_dir=evidence, workers=2
    )
    _assert_fail(report, "evidence")


def test_console_fail_status_fails(tmp_path):
    paths = _make_backup(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / f"backup_finish_run_{STAMP}.json").write_text(
        json.dumps({"exits": {"meta": 0}}), encoding="utf-8"
    )
    (evidence / "backup_finish_console.log").write_text(
        "BACKUP_FINISH_STATUS=FAIL\n", encoding="utf-8"
    )
    report = _verify(
        paths, restore_root=paths["restore"], evidence_dir=evidence, workers=2
    )
    _assert_fail(report, "evidence")


def test_robocopy_exit_seven_is_success_but_eight_fails(tmp_path):
    paths = _make_backup(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / f"backup_run_{STAMP}.json").write_text(
        json.dumps({"exits": {"robocopy": 7, "restore_robocopy": 1, "dbs": 0, "manifest": 0, "meta": 0, "restore_verify": 0}}),
        encoding="utf-8",
    )
    report = _verify(paths, restore_root=paths["restore"], evidence_dir=evidence, workers=2)
    assert report["verdict"] == "PASS", report["failures"][:3]

    (evidence / f"backup_run_{STAMP}.json").write_text(
        json.dumps({"exits": {"robocopy": 8}}), encoding="utf-8"
    )
    report = _verify(
        paths, restore_root=paths["restore"], evidence_dir=evidence, workers=2
    )
    _assert_fail(report, "evidence")
