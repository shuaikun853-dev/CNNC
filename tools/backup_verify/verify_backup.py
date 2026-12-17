# -*- coding: utf-8 -*-
"""Fail-closed runtime-backup verifier (WP8).

Read-only verifier for the CNNC production-runtime consistency backup layout::

    <backup_root>/
        manifest_sha256.tsv        path<TAB>sha256<TAB>bytes<TAB>mtime_utc
        payload/                   full runtime file tree (DBs are online backups)
        backup_meta/
            manifest_summary.json  files/bytes produced by the manifest step
            db_backup_summary.json + db_backup_manifest.jsonl
            BACKUP_INFO.json       stamp + counts + consistency statement
            SHA256SUMS.txt         metadata self-check (optional but verified)
            exclusions.json

Verdict semantics (monotonic): the verdict is ``FAIL`` as soon as **any** check
fails; there is no override, no "known failure" allow-list and no print-only
degradation.  Checks cover every false-PASS class found by the 2026-12-10 recon:

* manifest count/size mismatch vs the independent manifest summary,
* missing / extra payload files,
* sha256 or size mismatch,
* unreadable files / scan errors (never silently skipped),
* empty or malformed manifest,
* DB summary failure counters and DB record failures (real ``PRAGMA
  integrity_check`` on the backup bytes, read-only immutable URI),
* missing stamp/count binding between BACKUP_INFO and the actual payload,
* unlogged or failed orchestrator runs in an evidence directory,
* restore copy that does not actually match the manifest (when requested).

Usage::

    python -B tools/backup_verify/verify_backup.py \
        --backup-root D:\\CNNC_PROD_BACKUP\\cnnc-prod-runtime\\20261209T125323Z \
        [--restore-root E:\\...\\restore_verify_20261209T125323Z\\payload] \
        [--evidence-dir E:\\...\\_run\\cnnc-phase1-exec-20261209\\evidence] \
        [--require-evidence] [--report <json>] [--emit-run-record <json>]

Exit code: 0 = PASS, 1 = FAIL, 2 = usage/CLI error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import quote

TOOL_VERSION = "wp8-backup-verifier-1"
MANIFEST_NAME = "manifest_sha256.tsv"
MAX_FAILURES_IN_REPORT = 500
CHUNK = 4 << 20


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path, chunk: int = CHUNK) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def schema_fingerprint(connection: sqlite3.Connection) -> str:
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()
    payload = "\n".join("|".join("" if v is None else str(v) for v in row) for row in rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ro_immutable_uri(path: Path) -> str:
    """Read-only, no-lock URI so verification never creates -wal/-shm files."""
    return path.resolve().as_uri() + "?mode=ro&immutable=1"


def _safe_relative(rel: str) -> bool:
    candidate = Path(rel)
    return bool(rel) and not candidate.is_absolute() and ".." not in candidate.parts


def _walk_files(root: Path) -> tuple[list[Path], list[str]]:
    """All regular files under root + scan errors (never silently skipped)."""
    files: list[Path] = []
    errors: list[str] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                        attributes = getattr(entry_stat, "st_file_attributes", 0)
                        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or entry.is_symlink():
                            errors.append(
                                f"reparse point inside tree: {entry.path}"
                            )
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            files.append(Path(entry.path))
                    except OSError as exc:
                        errors.append(f"scan error {entry.path}: {type(exc).__name__}")
        except OSError as exc:
            errors.append(f"scan error {current}: {type(exc).__name__}")
    return files, errors


class Verifier:
    def __init__(
        self,
        backup_root: Path,
        *,
        restore_root: Path | None = None,
        evidence_dir: Path | None = None,
        require_evidence: bool = False,
        workers: int = 16,
        sha256=sha256_file,
    ) -> None:
        self.backup_root = Path(backup_root)
        self.restore_root = Path(restore_root) if restore_root is not None else None
        self.evidence_dir = Path(evidence_dir) if evidence_dir is not None else None
        self.require_evidence = bool(require_evidence)
        self.workers = max(1, int(workers))
        self._sha256 = sha256
        self.failures: list[dict[str, str]] = []
        self.counts: dict[str, Any] = {}
        self._rows: dict[str, tuple[str, int]] = {}
        self._db_records: list[dict[str, Any]] = []

    # -- failure accounting -------------------------------------------------
    def fail(self, check: str, detail: str) -> None:
        self.failures.append({"check": check, "detail": str(detail)[:400]})

    def fail_count(self) -> int:
        return len(self.failures)

    # -- checks -------------------------------------------------------------
    def _check_root(self) -> None:
        root = self.backup_root
        if not root.is_dir():
            self.fail("root", f"backup root missing or not a directory: {root}")
            return
        try:
            root_stat = os.stat(root, follow_symlinks=False)
        except OSError as exc:
            self.fail("root", f"cannot stat backup root: {type(exc).__name__}")
            return
        if getattr(root_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            self.fail("root", "backup root must be a physical directory, not a reparse point")
        if not (root / "payload").is_dir():
            self.fail("root", "backup root has no payload/ directory")
        if not (root / "backup_meta").is_dir():
            self.fail("root", "backup root has no backup_meta/ directory")

    def _load_manifest(self) -> bool:
        manifest = self.backup_root / MANIFEST_NAME
        if not manifest.is_file():
            self.fail("manifest", f"manifest missing: {manifest}")
            return False
        try:
            text = manifest.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            self.fail("manifest", f"manifest unreadable: {type(exc).__name__}")
            return False
        lines = text.splitlines()
        if not lines:
            self.fail("manifest", "empty manifest")
            return False
        header = lines[0].split("\t")
        if header[:3] != ["path", "sha256", "bytes"]:
            self.fail("manifest", f"unexpected manifest header: {header[:4]}")
            return False
        rows: dict[str, tuple[str, int]] = {}
        malformed = 0
        duplicates = 0
        for lineno, line in enumerate(lines[1:], start=2):
            if not line.strip():
                malformed += 1
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                malformed += 1
                continue
            rel, digest, size_text = parts[0], parts[1], parts[2]
            if not _safe_relative(rel):
                self.fail("manifest", f"unsafe manifest path at line {lineno}: {rel!r}")
                continue
            try:
                size = int(size_text)
            except ValueError:
                malformed += 1
                continue
            if rel in rows:
                duplicates += 1
                continue
            rows[rel] = (digest, size)
        if malformed:
            self.fail("manifest", f"{malformed} malformed/blank manifest row(s)")
        if duplicates:
            self.fail("manifest", f"{duplicates} duplicate manifest path row(s)")
        if not rows:
            self.fail("manifest", "manifest contains zero data rows")
            return False
        self._rows = rows
        self.counts["manifest_rows"] = len(rows)
        self.counts["manifest_bytes"] = sum(size for _digest, size in rows.values())
        return True

    def _check_manifest_binding(self) -> None:
        meta = self.backup_root / "backup_meta"
        summary_path = meta / "manifest_summary.json"
        if not summary_path.is_file():
            self.fail("manifest-binding", "backup_meta/manifest_summary.json missing")
            return
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.fail("manifest-binding", f"manifest_summary.json unreadable: {type(exc).__name__}")
            return
        expected_files = int(summary.get("files") or -1)
        expected_bytes = int(summary.get("bytes") or -1)
        if expected_files != self.counts.get("manifest_rows"):
            self.fail(
                "manifest-binding",
                f"manifest rows {self.counts.get('manifest_rows')} != manifest_summary.files {expected_files}",
            )
        if expected_bytes != self.counts.get("manifest_bytes"):
            self.fail(
                "manifest-binding",
                f"manifest bytes {self.counts.get('manifest_bytes')} != manifest_summary.bytes {expected_bytes}",
            )
        recorded = str(summary.get("manifest_sha256") or "")
        actual = self._sha256(self.backup_root / MANIFEST_NAME)
        if recorded and recorded != actual:
            self.fail(
                "manifest-binding",
                f"manifest_sha256 mismatch: manifest_summary={recorded[:16]} actual={actual[:16]}",
            )
        self.counts["manifest_sha256"] = actual

    def _check_payload(self) -> None:
        payload = self.backup_root / "payload"
        if not payload.is_dir():
            return  # already reported by _check_root
        items = sorted(self._rows.items())

        def check_one(item: tuple[str, tuple[str, int]]):
            rel, (digest, size) = item
            path = payload / rel
            if not path.is_file():
                return ("missing", rel, None)
            try:
                actual_size = path.stat().st_size
                if actual_size != size:
                    return ("size", rel, f"{actual_size} != {size}")
                actual = self._sha256(path)
            except OSError as exc:
                return ("unreadable", rel, type(exc).__name__)
            if actual != digest:
                return ("hash", rel, f"{actual[:16]} != {digest[:16]}")
            return ("ok", rel, None)

        ok = 0
        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            futures = [executor.submit(check_one, item) for item in items]
            for future in as_completed(futures):
                kind, rel, detail = future.result()
                if kind == "ok":
                    ok += 1
                elif kind == "missing":
                    self.fail("payload", f"missing file: {rel}")
                elif kind == "unreadable":
                    self.fail("payload", f"unreadable file ({detail}): {rel}")
                elif kind == "hash":
                    self.fail("payload", f"sha256 mismatch ({detail}): {rel}")
                elif kind == "size":
                    self.fail("payload", f"size mismatch ({detail}): {rel}")
        self.counts["payload_ok"] = ok
        self.counts["payload_checked"] = len(items)

        on_disk, scan_errors = _walk_files(payload)
        for error in scan_errors:
            self.fail("payload-scan", error)
        disk_rel = {
            str(path.relative_to(payload)).replace("\\", "/") for path in on_disk
        }
        extra = sorted(disk_rel - set(self._rows))
        for rel in extra[:MAX_FAILURES_IN_REPORT]:
            self.fail("payload-extra", f"file present on disk but absent from manifest: {rel}")
        self.counts["payload_extra_count"] = len(extra)

    def _load_db_records(self) -> None:
        meta = self.backup_root / "backup_meta"
        summary_path = meta / "db_backup_summary.json"
        manifest_path = meta / "db_backup_manifest.jsonl"
        if not summary_path.is_file():
            self.fail("db", "backup_meta/db_backup_summary.json missing")
            return
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.fail("db", f"db_backup_summary.json unreadable: {type(exc).__name__}")
            return
        ok_count = int(summary.get("ok") or 0)
        failed_count = int(summary.get("failed") or 0)
        non_sqlite = int(summary.get("non_sqlite") or 0)
        candidates = int(summary.get("candidate_non_test_db_files") or 0)
        if failed_count:
            self.fail("db", f"db_backup_summary reports failed={failed_count}")
        if candidates != ok_count + failed_count + non_sqlite:
            self.fail(
                "db",
                f"db summary candidate count mismatch: {candidates} != "
                f"ok({ok_count})+failed({failed_count})+non_sqlite({non_sqlite})",
            )
        if not manifest_path.is_file():
            self.fail("db", "backup_meta/db_backup_manifest.jsonl missing")
            return
        records: list[dict[str, Any]] = []
        try:
            for line in manifest_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
        except (OSError, ValueError) as exc:
            self.fail("db", f"db_backup_manifest.jsonl unreadable: {type(exc).__name__}")
            return
        if len(records) != candidates:
            self.fail(
                "db",
                f"db manifest records {len(records)} != candidate count {candidates}",
            )
        self._db_records = records
        self.counts["db_candidates"] = candidates
        self.counts["db_ok"] = ok_count
        self.counts["db_failed"] = failed_count
        self.counts["db_records"] = len(records)

    def _check_db_records(self) -> None:
        checked = 0
        for record in self._db_records:
            rel = str(record.get("rel") or "")
            if not record.get("ok"):
                # A record explicitly marked not-ok is a failure, never skipped.
                self.fail("db-record", f"record ok=false: {rel} ({record.get('error') or record.get('skipped')})")
                continue
            if not _safe_relative(rel):
                self.fail("db-record", f"unsafe db record path: {rel!r}")
                continue
            path = self.backup_root / "payload" / rel
            if not path.is_file():
                self.fail("db-record", f"online-backup DB missing from payload: {rel}")
                continue
            try:
                if path.stat().st_size != int(record.get("backup_bytes") or -1):
                    self.fail("db-record", f"backup_bytes mismatch: {rel}")
                recorded_sha = str(record.get("backup_sha256") or "")
                if recorded_sha and self._sha256(path) != recorded_sha:
                    self.fail("db-record", f"backup_sha256 mismatch: {rel}")
                connection = sqlite3.connect(ro_immutable_uri(path), uri=True)
                try:
                    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                    schema = schema_fingerprint(connection)
                finally:
                    connection.close()
            except (OSError, sqlite3.Error) as exc:
                self.fail("db-record", f"cannot verify {rel}: {type(exc).__name__}")
                continue
            if integrity != "ok":
                self.fail("db-record", f"integrity_check={integrity!r}: {rel}")
            if record.get("backup_integrity") not in (None, "ok"):
                self.fail("db-record", f"recorded backup_integrity not ok: {rel}")
            if record.get("backup_schema_sha256") and schema != record.get("backup_schema_sha256"):
                self.fail("db-record", f"schema fingerprint mismatch: {rel}")
            if record.get("backup_table_count") is not None:
                expected_tables = int(record["backup_table_count"])
                connection = sqlite3.connect(ro_immutable_uri(path), uri=True)
                try:
                    tables = connection.execute(
                        "SELECT count(*) FROM sqlite_master WHERE type='table'"
                    ).fetchone()[0]
                finally:
                    connection.close()
                if tables != expected_tables:
                    self.fail("db-record", f"table_count mismatch {tables}!={expected_tables}: {rel}")
            checked += 1
        self.counts["db_checked"] = checked

    def _check_backup_info(self) -> None:
        info_path = self.backup_root / "backup_meta" / "BACKUP_INFO.json"
        if not info_path.is_file():
            self.fail("backup-info", "backup_meta/BACKUP_INFO.json missing (no stamp binding)")
            return
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.fail("backup-info", f"BACKUP_INFO.json unreadable: {type(exc).__name__}")
            return
        stamp = str(info.get("stamp") or "")
        if stamp != self.backup_root.name:
            self.fail(
                "backup-info",
                f"stamp binding mismatch: BACKUP_INFO.stamp={stamp!r} dir={self.backup_root.name!r}",
            )
        counts = info.get("counts") or {}
        if int(counts.get("payload_files") or -1) != self.counts.get("manifest_rows"):
            self.fail("backup-info", "BACKUP_INFO.counts.payload_files != manifest rows")
        if int(counts.get("payload_bytes") or -1) != self.counts.get("manifest_bytes"):
            self.fail("backup-info", "BACKUP_INFO.counts.payload_bytes != manifest bytes")
        db = (info.get("consistency") or {}).get("db_files") or {}
        online_backed_up = db.get("online_backed_up")
        if online_backed_up is None or int(online_backed_up) != self.counts.get("db_ok"):
            self.fail("backup-info", "BACKUP_INFO online_backed_up != db summary ok")
        db_failed = db.get("failed")
        if db_failed is None or int(db_failed) != 0:
            self.fail("backup-info", "BACKUP_INFO db failed != 0")
        if str((info.get("consistency") or {}).get("cross_file_atomicity") or "") == "":
            self.fail("backup-info", "consistency declaration missing")

    def _check_sha256sums(self) -> None:
        meta = self.backup_root / "backup_meta"
        sums = meta / "SHA256SUMS.txt"
        if not sums.is_file():
            self.fail("meta-sums", "backup_meta/SHA256SUMS.txt missing")
            return
        verified = 0
        try:
            lines = sums.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            self.fail("meta-sums", f"SHA256SUMS.txt unreadable: {type(exc).__name__}")
            return
        for line in lines:
            if not line.strip():
                continue
            digest, _, rel = line.partition("  ")
            rel = rel.strip()
            if not digest or not rel:
                self.fail("meta-sums", f"malformed SHA256SUMS line: {line[:80]!r}")
                continue
            target = (meta / rel).resolve()
            try:
                if not target.is_file():
                    self.fail("meta-sums", f"listed file missing: {rel}")
                    continue
                if self._sha256(target) != digest:
                    self.fail("meta-sums", f"sha256 mismatch: {rel}")
                    continue
            except OSError as exc:
                self.fail("meta-sums", f"unreadable {rel}: {type(exc).__name__}")
                continue
            verified += 1
        self.counts["meta_sums_verified"] = verified

    def _check_evidence(self) -> None:
        if self.evidence_dir is None:
            if self.require_evidence:
                self.fail("evidence", "--require-evidence given but no --evidence-dir")
            return
        if not self.evidence_dir.is_dir():
            self.fail("evidence", f"evidence dir missing: {self.evidence_dir}")
            return
        run_records = sorted(self.evidence_dir.glob("*_run_*.json"))
        if not run_records:
            self.fail("evidence", "no orchestrator run record (*_run_*.json) captured")
        passed_runs = 0
        for record_path in run_records:
            try:
                # Windows PowerShell 5.1 `Set-Content -Encoding utf8` writes a
                # UTF-8 BOM; utf-8-sig reads both BOM and BOM-less records.
                record = json.loads(
                    record_path.read_text(encoding="utf-8-sig")
                )
            except (OSError, ValueError) as exc:
                self.fail("evidence", f"run record unreadable {record_path.name}: {type(exc).__name__}")
                continue
            exits = record.get("exits") or {}
            bad_exits: dict[str, int] = {}
            for key, value in exits.items():
                try:
                    code = int(value or 0)
                except (TypeError, ValueError):
                    bad_exits[str(key)] = -1
                    continue
                if "robocopy" in str(key):
                    # robocopy: 0-7 = success (copied/extra/mismatch), >=8 failure.
                    if code >= 8:
                        bad_exits[str(key)] = code
                elif code != 0:
                    bad_exits[str(key)] = code
            if bad_exits:
                self.fail(
                    "evidence",
                    f"run record {record_path.name} has failing exits: {bad_exits} "
                    "(the end-to-end orchestrator run failed; a hand-assembled PASS is not acceptable)",
                )
                continue
            passed_runs += 1
        # Console logs must not end in a FAIL status either.
        for log_path in sorted(self.evidence_dir.glob("*backup*console.log")):
            try:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                self.fail("evidence", f"console log unreadable {log_path.name}: {type(exc).__name__}")
                continue
            if "STATUS=FAIL" in log_text:
                self.fail("evidence", f"console log {log_path.name} reports STATUS=FAIL")
        self.counts["evidence_run_records"] = len(run_records)
        self.counts["evidence_passed_runs"] = passed_runs

    def _check_restore(self) -> None:
        if self.restore_root is None:
            return
        root = self.restore_root
        if not root.is_dir():
            self.fail("restore", f"restore root missing: {root}")
            return
        items = sorted(self._rows.items())

        def check_one(item):
            rel, (digest, size) = item
            path = root / rel
            if not path.is_file():
                return ("missing", rel)
            try:
                if path.stat().st_size != size or self._sha256(path) != digest:
                    return ("mismatch", rel)
            except OSError as exc:
                return ("unreadable", f"{rel} ({type(exc).__name__})")
            return ("ok", rel)

        ok = 0
        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            futures = [executor.submit(check_one, item) for item in items]
            for future in as_completed(futures):
                kind, rel = future.result()
                if kind == "ok":
                    ok += 1
                elif kind == "missing":
                    self.fail("restore", f"missing in restored copy: {rel}")
                elif kind == "mismatch":
                    self.fail("restore", f"mismatch in restored copy: {rel}")
                else:
                    self.fail("restore", f"unreadable in restored copy: {rel}")
        self.counts["restore_ok"] = ok
        self.counts["restore_checked"] = len(items)
        restored_files, scan_errors = _walk_files(root)
        for error in scan_errors:
            self.fail("restore-scan", error)
        disk_rel = {
            str(path.relative_to(root)).replace("\\", "/") for path in restored_files
        }
        extra = sorted(disk_rel - set(self._rows))
        for rel in extra[:MAX_FAILURES_IN_REPORT]:
            self.fail("restore-extra", f"extra file in restored copy: {rel}")
        self.counts["restore_extra_count"] = len(extra)

    # -- orchestration ------------------------------------------------------
    def run(self) -> dict[str, Any]:
        started = time.time()
        self._check_root()
        if self.backup_root.is_dir() and self._load_manifest():
            self._check_manifest_binding()
            self._check_payload()
            self._load_db_records()
            self._check_db_records()
            self._check_backup_info()
            self._check_sha256sums()
        self._check_evidence()
        self._check_restore()
        verdict = "PASS" if not self.failures else "FAIL"
        report = {
            "tool": "backup_verify",
            "tool_version": TOOL_VERSION,
            "generated_at_utc": utc_now(),
            "backup_root": str(self.backup_root),
            "restore_root": str(self.restore_root) if self.restore_root else None,
            "evidence_dir": str(self.evidence_dir) if self.evidence_dir else None,
            "verdict": verdict,
            "failures_count": len(self.failures),
            "failures": self.failures[:MAX_FAILURES_IN_REPORT],
            "counts": self.counts,
            "elapsed_s": round(time.time() - started, 2),
            "verdict_semantics": (
                "monotonic fail-closed: any failed check => FAIL; no override, no "
                "print-only degradation, no known-failure allow-list"
            ),
        }
        return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-root", required=True)
    parser.add_argument("--restore-root", default=None)
    parser.add_argument("--evidence-dir", default=None)
    parser.add_argument("--require-evidence", action="store_true")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--report", default=None)
    parser.add_argument("--emit-run-record", default=None)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    backup_root = Path(args.backup_root)
    verifier = Verifier(
        backup_root,
        restore_root=Path(args.restore_root) if args.restore_root else None,
        evidence_dir=Path(args.evidence_dir) if args.evidence_dir else None,
        require_evidence=args.require_evidence,
        workers=args.workers,
    )
    report = verifier.run()
    report["backup_root_name"] = backup_root.name
    if args.report:
        target = Path(args.report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if args.emit_run_record:
        record = {
            "stamp": backup_root.name,
            "finished_at": utc_now(),
            "backup_root": str(backup_root),
            "restore_root": report["restore_root"],
            "evidence_dir": report["evidence_dir"],
            "exits": {"backup_verify": 0 if report["verdict"] == "PASS" else 1},
            "verdict": report["verdict"],
            "failures_count": report["failures_count"],
        }
        target = Path(args.emit_run_record)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(
        "[backup_verify] verdict=%s failures=%d rows=%s db_checked=%s elapsed=%ss"
        % (
            report["verdict"],
            report["failures_count"],
            report["counts"].get("manifest_rows"),
            report["counts"].get("db_checked"),
            report["elapsed_s"],
        )
    )
    for failure in report["failures"][:20]:
        print("  FAIL %s: %s" % (failure["check"], failure["detail"]))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
