"""One-transaction read-only source for early closeout projection."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence

from app.services.incremental_audit_runtime import runtime_paths
from app.services.snapshot_membership import membership_source_id


TENANT_ID = "188605"
POOL_ID = "222"


class ReadOnlyAuditSourceError(RuntimeError):
    def __init__(self, code: str, message: str = "", *, status: int = 409) -> None:
        self.code = str(code)
        self.status = int(status)
        super().__init__(message or self.code)


class ReadOnlyAuditSource:
    """In-memory view captured from one ``mode=ro`` main-state transaction.

    No DailyAuditStore, LeaseToken, writable connection, staging call or
    ``tolerate_pending`` path is used.  The connection is closed before any
    supplemental (failed-link/prewarm) source is read.
    """

    def __init__(
        self,
        *,
        business_date: str,
        runtime_root: Path,
        state_path: Path,
        run: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        headers: list[str],
        evidence: dict[str, Any],
        selection: str,
        items: Sequence[Mapping[str, Any]],
        stages: Sequence[Mapping[str, Any]],
        crawls: Sequence[Mapping[str, Any]],
        remote_jobs: Sequence[Mapping[str, Any]],
        remote_replacements: Sequence[Mapping[str, Any]],
        membership_source_id_value: int,
    ) -> None:
        self.business_date = business_date
        self.runtime_root = Path(runtime_root)
        self.state_path = Path(state_path)
        self.run = dict(run)
        self.snapshot = dict(snapshot)
        self.headers = list(headers)
        self.evidence = dict(evidence)
        self.selection = selection
        self._items = [dict(item) for item in items]
        self._stages = [dict(stage) for stage in stages]
        self._crawls = [dict(crawl) for crawl in crawls]
        self._remote_jobs = [dict(job) for job in remote_jobs]
        self._remote_replacements = [dict(row) for row in remote_replacements]
        self.membership_source_id = int(membership_source_id_value)

    def ordered_snapshot_items(self, snapshot_id: int) -> list[dict[str, Any]]:
        if int(snapshot_id) != int(self.snapshot["id"]):
            raise ReadOnlyAuditSourceError("SNAPSHOT_SCOPE_MISMATCH")
        return [dict(item) for item in self._items]

    def list_stage_work(self, *, stage: str | None = None) -> list[dict[str, Any]]:
        if stage is None:
            return [dict(row) for row in self._stages]
        wanted = str(stage).upper()
        return [
            dict(row)
            for row in self._stages
            if str(row.get("stage") or "").upper() == wanted
        ]

    def list_crawl_work(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._crawls]

    def list_remote_jobs(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._remote_jobs]

    def list_remote_replacements(self, run_id: int) -> list[dict[str, Any]]:
        if int(run_id) != int(self.run["id"]):
            return []
        return [dict(row) for row in self._remote_replacements]

    @classmethod
    def capture(
        cls,
        business_date: str,
        runtime_root: Path | str,
    ) -> "ReadOnlyAuditSource":
        root = Path(runtime_root)
        paths = runtime_paths(business_date, root)
        state_path = Path(paths.state_path)
        if not state_path.is_file():
            raise ReadOnlyAuditSourceError(
                "NO_TRUSTED_SNAPSHOT", "当日尚无可信快照，无法生成临时提前出表"
            )
        uri = f"file:{state_path.resolve().as_posix()}?mode=ro"
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(uri, uri=True, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            run_row = connection.execute(
                """SELECT * FROM daily_runs
                   WHERE business_date=? AND tenant_id=? AND pool_id=?""",
                (business_date, TENANT_ID, POOL_ID),
            ).fetchone()
            if run_row is None:
                raise ReadOnlyAuditSourceError("NO_TRUSTED_SNAPSHOT")
            run = dict(run_row)
            frozen = run.get("frozen_snapshot_id")
            snapshot_row = None
            selection = "frozen"
            if frozen is not None:
                snapshot_row = connection.execute(
                    "SELECT * FROM snapshots WHERE id=?", (int(frozen),)
                ).fetchone()
                if snapshot_row is None or int(snapshot_row["run_id"]) != int(run["id"]):
                    raise ReadOnlyAuditSourceError("FROZEN_SNAPSHOT_MISSING")
                evidence = _parse_json_object(snapshot_row["evidence_json"]) or {}
                from app.services.instant_audit_export import _snapshot_is_trusted

                trusted, reason = _snapshot_is_trusted(evidence)
                if (
                    not trusted
                    or int(snapshot_row["row_count"])
                    != int(evidence.get("saas_count", -1))
                ):
                    raise ReadOnlyAuditSourceError(
                        "FROZEN_SNAPSHOT_UNTRUSTED",
                        reason or "frozen snapshot evidence invalid",
                    )
            else:
                selection = "latest_trusted"
                candidates = connection.execute(
                    """SELECT * FROM snapshots WHERE run_id=?
                       ORDER BY observed_at DESC, id DESC""",
                    (int(run["id"]),),
                ).fetchall()
                from app.services.instant_audit_export import _snapshot_is_trusted

                for candidate in candidates:
                    evidence = _parse_json_object(candidate["evidence_json"]) or {}
                    trusted, _reason = _snapshot_is_trusted(evidence)
                    if (
                        trusted
                        and int(candidate["row_count"])
                        == int(evidence.get("saas_count", -1))
                    ):
                        snapshot_row = candidate
                        break
                if snapshot_row is None:
                    raise ReadOnlyAuditSourceError(
                        "NO_TRUSTED_SNAPSHOT", "没有完整可信的业务快照"
                    )
            snapshot = dict(snapshot_row)
            snapshot_id = int(snapshot["id"])
            evidence = _parse_json_object(snapshot["evidence_json"])
            if evidence is None:
                raise ReadOnlyAuditSourceError("SNAPSHOT_EVIDENCE_INVALID")
            try:
                headers = json.loads(str(snapshot.get("headers_json") or "[]"))
            except (TypeError, ValueError) as exc:
                raise ReadOnlyAuditSourceError("SNAPSHOT_HEADERS_INVALID") from exc
            if not isinstance(headers, list) or not headers or not all(
                isinstance(item, str) and item for item in headers
            ):
                raise ReadOnlyAuditSourceError("SNAPSHOT_HEADERS_INVALID")
            source_id = membership_source_id(connection, snapshot_id)
            raw_items = connection.execute(
                """SELECT m.row_ordinal, m.duplicate_ordinal, m.change_kind, a.*,
                          COALESCE(m.row_json, a.row_json) AS observed_row_json
                   FROM snapshot_members m JOIN audit_items a ON a.id=m.audit_item_id
                   WHERE m.snapshot_id=? ORDER BY m.row_ordinal""",
                (source_id,),
            ).fetchall()
            items: list[dict[str, Any]] = []
            for raw in raw_items:
                item = dict(raw)
                if source_id != snapshot_id:
                    item["change_kind"] = "UNCHANGED"
                observed = item.pop("observed_row_json", None)
                item["row_json"] = observed
                try:
                    parsed = json.loads(str(observed or "{}"))
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    item["row"] = parsed
                else:
                    item["row"] = {}
                    item["_early_row_corrupt"] = True
                items.append(item)
            stages = [
                dict(row)
                for row in connection.execute(
                    """SELECT s.* FROM stage_work s
                       JOIN audit_items a ON a.id=s.audit_item_id
                       WHERE a.run_id=? ORDER BY s.id""",
                    (int(run["id"]),),
                ).fetchall()
            ]
            crawls = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM crawl_work WHERE run_id=? ORDER BY id",
                    (int(run["id"]),),
                ).fetchall()
            ]
            remote_jobs = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM remote_jobs WHERE run_id=? ORDER BY id",
                    (int(run["id"]),),
                ).fetchall()
            ]
            replacements = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM remote_job_replacements WHERE run_id=? ORDER BY id",
                    (int(run["id"]),),
                ).fetchall()
            ]
            connection.commit()
            return cls(
                business_date=business_date,
                runtime_root=root,
                state_path=state_path,
                run=run,
                snapshot=snapshot,
                headers=headers,
                evidence=evidence,
                selection=selection,
                items=items,
                stages=stages,
                crawls=crawls,
                remote_jobs=remote_jobs,
                remote_replacements=replacements,
                membership_source_id_value=int(source_id),
            )
        except ReadOnlyAuditSourceError:
            if connection is not None:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
            raise
        except sqlite3.Error as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
            raise ReadOnlyAuditSourceError(
                "STATE_READ_FAILED", type(exc).__name__, status=503
            ) from exc
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001
                    pass


def _parse_json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


__all__ = ["ReadOnlyAuditSource", "ReadOnlyAuditSourceError"]
