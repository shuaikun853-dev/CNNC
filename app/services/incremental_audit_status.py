"""Read-only operational status for one incremental audit business day."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.services.customer_price_semantics import (
    CUSTOMER_ABSENT_SKIPPED,
    customer_price_business_state,
    effective_page_price_required,
)
from app.services.completion_integrity import (
    STATE_BLOCKED,
    STATE_COMPLETE,
    STATE_COMPLETE_LEGACY_UNVERIFIED,
    STATE_COMPLETE_WITH_EXCEPTIONS,
    assess_already_finalized,
)
from app.services.daily_audit_store import ProcessLock
from app.services.incremental_audit_runtime import DEFAULT_RUNTIME_ROOT, runtime_paths
from app.services.legacy_zhaoshang_adapter import EXTERNAL_TOOL_PATH
from app.services.page_price_semantics import (
    FORCE_CLOSEOUT_MISSING_PRICE_LIMIT,
    REMOTE_JOB_OUTCOME_ACCEPTED,
    build_final_page_price_projection,
    classify_finalize_crawl,
    classify_finalize_remote_jobs,
    crawl_identity_complete,
    crawl_identity,
    finalize_remote_job_outcome,
    remote_job_is_closed_by_local_fallback,
    valid_page_price_result,
)
from app.services.remote_stall_breaker import evaluate_remote_stall
from app.services.same_product_match_policy import BINARY_POLICY_VERSION, pinned_contract
from app.services.snapshot_membership import membership_source_id, snapshot_row_expression


REQUIRED_TABLES = frozenset(
    {
        "daily_runs",
        "snapshots",
        "audit_items",
        "snapshot_members",
        "stage_work",
        "remote_jobs",
        "crawl_work",
    }
)


def _empty_stage() -> dict[str, int]:
    return {"pending": 0, "running": 0, "completed": 0, "terminal": 0, "attempts": 0}


def _empty_customer_price() -> dict[str, int]:
    """Business view of the customer-price evidence behind ``detail``.

    Additive-only keys (never remove or repurpose); ``ratio`` is
    ``ready / required`` rounded to two decimals, ``0`` when nothing is
    required yet.
    """
    return {
        "customer_price_required": 0,
        "customer_price_ready": 0,
        "customer_price_pending": 0,
        "customer_price_retrying": 0,
        "customer_price_missing": 0,
        "customer_price_failed": 0,
        "customer_price_invalid": 0,
        # Dual-track absence view (2026-09-11): customer_absent_skipped counts
        # CUSTOMER_ABSENT_SKIPPED rows (authoritative customer query succeeded,
        # documentId absent — a non-blocking skip); customer_price_absent_proven
        # counts only MISSING_PROVEN rows (no detail identity / price not
        # provided, still blocking).
        "customer_price_absent_proven": 0,
        "customer_absent_skipped": 0,
        "customer_price_success_blockers": 0,
        "customer_price_ratio": 0,
    }


def _empty_crawl_pending_breakdown() -> dict[str, int]:
    """Fine-grained view of crawl.pending; the buckets sum to ``pending``.

    A crawl row may be PENDING while already bound to a remote job whose
    submission or priority step is still outstanding, so the raw aggregate
    alone cannot say whether anything still needs to be submitted.  Anything
    the durable state cannot prove lands in ``unclassified`` instead of being
    guessed into a nicer bucket.
    """
    return {
        "waiting_submit": 0,
        "awaiting_priority": 0,
        "awaiting_remote": 0,
        "blocked_manual": 0,
        "retryable": 0,
        "unclassified": 0,
    }


def _empty_blocker_summary() -> dict[str, int]:
    """Component decomposition of ``final.computed_pending`` plus cross-views.

    The first twelve keys reproduce the computed sum one-to-one and stay
    additive-only to keep existing consumers stable.  ``detail_terminal`` is
    part of that sum (a terminal detail now blocks as manual review); the
    ``customer_price_*`` keys are an additional business cross-cut over the
    same detail rows and deliberately overlap the detail keys.
    """
    return {
        "detail_pending": 0,
        "detail_terminal": 0,
        "model_pending": 0,
        "model_terminal": 0,
        "crawl_pending": 0,
        "crawl_unplanned": 0,
        "crawl_planning_pending": 0,
        "crawl_unknown": 0,
        "crawl_manual": 0,
        "remote_intent": 0,
        "remote_pending": 0,
        "remote_unknown": 0,
        "remote_manual": 0,
        "customer_price_pending": 0,
        "customer_price_missing": 0,
        "customer_price_failed": 0,
        "customer_price_invalid": 0,
        # MISSING_PROVEN only (no detail identity / price not provided): still
        # a blocker.  CUSTOMER_ABSENT_SKIPPED rows are a non-blocking skip and
        # are reported through customer_absent_skipped instead.
        "customer_price_absent_proven": 0,
        "customer_absent_skipped": 0,
    }


def collect_production_writer_status(
    *, business_date: str, runtime_root: Path | str = DEFAULT_RUNTIME_ROOT
) -> dict[str, Any]:
    """Read the per-day production writer lock without creating runtime files."""
    paths = runtime_paths(business_date, runtime_root)
    writer = ProcessLock.inspect(paths.lock_path)
    writer["business_date"] = business_date
    writer["message"] = (
        "production run currently active" if writer["active"] else "no production writer active"
    )
    return writer


def _scheduler_overlap(
    *, business_date: str, runtime_root: Path | str
) -> dict[str, Any]:
    """WP2: durable SKIPPED_ALREADY_RUNNING follow-up state (read-only).

    The OS lock remains the safety authority; this bucket only makes skipped
    ticks observable (streak, last owner/reason, next action) so an operator can
    tell "mutual exclusion worked" apart from "the scheduler silently idled".
    """
    from app.services.incremental_audit_runtime import (
        SCHEDULER_SKIP_STREAK_ALERT_THRESHOLD,
        read_scheduler_skip_state,
    )

    state = read_scheduler_skip_state(
        business_date=business_date, runtime_root=runtime_root
    )
    if not state:
        return {
            "consecutive_skips": 0,
            "last_skip_at": None,
            "last_skip_reason": None,
            "last_owner": {},
            "next_action": None,
            "alert_threshold": SCHEDULER_SKIP_STREAK_ALERT_THRESHOLD,
        }
    return {
        "consecutive_skips": int(state.get("consecutive_skips") or 0),
        "first_skip_at": state.get("first_skip_at"),
        "last_skip_at": state.get("last_skip_at"),
        "last_skip_reason": state.get("last_skip_reason"),
        "last_owner": dict(state.get("last_owner") or {}),
        "last_requested_command": state.get("requested_command"),
        "next_action": state.get("next_action"),
        "alert_threshold": SCHEDULER_SKIP_STREAK_ALERT_THRESHOLD,
    }


def _empty_status(
    business_date: str,
    state_path: Path,
    production_writer: dict[str, Any],
    scheduler_overlap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "business_date": business_date,
        "run_id": None,
        "state": "MISSING",
        "state_path": str(state_path),
        "latest_snapshot": None,
        "frozen_snapshot_id": None,
        "counts": {"discovered": 0, "unique_items": 0, "new": 0, "changed": 0, "processed": 0},
        "detail": {**_empty_stage(), **_empty_customer_price()},
        "model": {**_empty_stage(), "skipped": 0},
        "crawl": {
            "pending": 0, "running": 0, "completed": 0, "no_result": 0,
            "unplanned": 0, "planning_pending": 0, "unknown": 0, "manual": 0,
            **_empty_crawl_pending_breakdown(),
        },
        "remote": {
            "intent": 0, "pending": 0, "running": 0, "exported": 0,
            "completed": 0, "unknown": 0, "manual": 0,
            "awaiting_priority": 0, "awaiting_harvest": 0,
            "recovery_exhausted": 0,
            "superseded": 0,
        },
        "final": {
            "pending": 0, "computed_pending": 0, "frozen": False, "finalized": False,
            "forced": False,
            "output_path": None, "output_exists": False, "manifest_recorded": False,
            "page_price_required_rows": 0, "missing_page_price_rows": 0,
            "frozen_missing_page_price_rows": 0,
            "failed_customer_link_rows": 0,
            "appended_failed_customer_link_rows": 0,
            "force_closeout_limit": FORCE_CLOSEOUT_MISSING_PRICE_LIMIT,
            "blocker_summary": _empty_blocker_summary(),
            "scope": {
                "basis": "run_level_fallback",
                "snapshot_id": None,
                "deduplicated": False,
                "run_level_basis": "run_level",
            },
            "run_level_pending": 0,
            "run_level_blocker_summary": _empty_blocker_summary(),
            "readiness": None,
            "overlap": {"remote_blocking_jobs_overlapping_row_blockers": 0},
            "direct_reasons": [],
            "blocker_attribution": None,
        },
        "lease": {"active": False, "stale": False, "expires_at": None},
        "remote_health": evaluate_remote_stall([]),
        "production_writer": production_writer,
        "scheduler_overlap": scheduler_overlap or {
            "consecutive_skips": 0,
            "last_skip_at": None,
            "last_skip_reason": None,
            "last_owner": {},
            "next_action": None,
        },
        "next_actions": ["run a shadow tick to create today's durable state"],
    }


def _group_counts(rows: Iterable[sqlite3.Row]) -> dict[str, int]:
    return {str(row["state"]): int(row["count"]) for row in rows}


def _page_price_rows(
    frozen_rows: Iterable[sqlite3.Row],
    crawl_rows: Iterable[sqlite3.Row],
    stage_rows: Mapping[tuple[int, str], Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Project persisted crawl evidence onto frozen business rows."""
    crawls_by_key: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
    for crawl in crawl_rows:
        key = (
            str(crawl["source_id"] or "").strip(),
            str(crawl["sku_id"] or "").strip(),
            str(crawl["exact_url"] or "").strip(),
        )
        crawls_by_key.setdefault(key, []).append(crawl)
    projected: list[dict[str, Any]] = []
    for frozen_row in frozen_rows:
        try:
            row = json.loads(str(frozen_row["row_json"] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        # The raw frozen row must keep its original flag; only this read-side
        # projection applies the same CUSTOMER_ABSENT_SKIPPED exemption that
        # finalize uses.  Otherwise an authorized business skip is reported as
        # a missing page price by status/force-closeout while finalize has
        # already excluded it.
        detail = (stage_rows or {}).get(
            (int(frozen_row["audit_item_id"]), "DETAIL")
        )
        price_state = customer_price_business_state(
            str(detail.get("state") or "") if detail is not None else None,
            _decode_stage_result(detail.get("result_json")) if detail is not None else None,
            str(detail.get("error_text") or "") if detail is not None else "",
        )
        required = effective_page_price_required(row, price_state)
        row["__crawl_required"] = required
        if not required:
            projected.append(row)
            continue
        successful = [
            crawl for crawl in crawls_by_key.get(crawl_identity(row), [])
            if str(crawl["state"] or "") == "SUCCESS"
        ] if crawl_identity_complete(row) else []
        if not successful:
            projected.append(row)
            continue
        selected = max(successful, key=lambda value: int(value["id"]))
        try:
            result = json.loads(str(selected["result_json"] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            result = {}
        if isinstance(result, dict) and valid_page_price_result(result):
            row["__page_price_value"] = result.get("page_price_value")
            row["__page_price_status"] = result.get("page_price_status")
            row["__page_price_source"] = result.get("page_price_source")
        projected.append(row)
    return projected


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _final_workbook_missing_rows(
    output_path: str | None,
    final_manifest_hash: object,
) -> tuple[int | None, bool]:
    """Read final evidence only when workbook and manifest agree."""
    if not output_path:
        return None, False
    workbook_path = Path(output_path)
    manifest_path = workbook_path.with_name(workbook_path.name + ".manifest.json")
    if not workbook_path.is_file() or not manifest_path.is_file():
        return None, False
    try:
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        if not isinstance(manifest, dict):
            return None, False
        if final_manifest_hash and hashlib.sha256(manifest_bytes).hexdigest() != str(
            final_manifest_hash
        ):
            return None, False
        if _sha256(workbook_path) != str(manifest.get("workbook_sha256") or ""):
            return None, False
        from openpyxl import load_workbook

        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
        try:
            rows = list(workbook["record_results"].iter_rows(values_only=True))
        finally:
            workbook.close()
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return None, False
    if not rows:
        return 0, True
    headers = [str(value or "").strip() for value in rows[0]]
    try:
        url_index = headers.index("互联网链接")
        status_index = headers.index("页面价格状态")
    except ValueError:
        return None, False
    successful = {"成功", "价格为0", "OK", "PRICE_IS_ZERO"}
    missing = sum(
        bool(str(row[url_index] or "").strip())
        and str(row[status_index] or "").strip() not in successful
        for row in rows[1:]
    )
    return missing, True


def _lease_active(owner: object, expires_at: object) -> bool:
    if not owner or not expires_at:
        return False
    try:
        expiry = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return False
    if expiry.tzinfo is None or expiry.utcoffset() is None:
        return False
    return expiry.astimezone(UTC) > datetime.now(UTC)


def _lease_stale(owner: object, expires_at: object) -> bool:
    if not owner or not expires_at:
        return False
    try:
        expiry = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return True
    if expiry.tzinfo is None or expiry.utcoffset() is None:
        return True
    return expiry.astimezone(UTC) <= datetime.now(UTC)


def _stage_status(connection: sqlite3.Connection, snapshot_id: int, stage: str, expected: int) -> dict[str, int]:
    rows = connection.execute(
        """SELECT w.state, COUNT(*) AS count, COALESCE(SUM(w.attempts), 0) AS attempts
           FROM stage_work w
           JOIN (SELECT DISTINCT audit_item_id FROM snapshot_members WHERE snapshot_id=?) m
             ON m.audit_item_id=w.audit_item_id
           WHERE w.stage=? GROUP BY w.state""",
        (membership_source_id(connection, snapshot_id), stage),
    ).fetchall()
    states = {str(row["state"]): int(row["count"]) for row in rows}
    represented = sum(states.values())
    return {
        "pending": max(0, expected - represented)
        + states.get("PENDING", 0)
        + states.get("RETRYABLE_FAILED", 0)
        + states.get("RECOVERED_PENDING_REVIEW", 0),
        "running": states.get("CLAIMED", 0),
        "completed": states.get("SUCCESS", 0),
        "terminal": states.get("TERMINAL_FAILED", 0),
        "attempts": sum(int(row["attempts"]) for row in rows),
    }


def _customer_price_summary(
    connection: sqlite3.Connection, snapshot_id: int, expected: int, *, binary_policy: bool
) -> tuple[dict[str, int], int]:
    """Classify each DETAIL row's evidence with the shared semantics module.

    Read-only: joins the same snapshot membership the technical
    ``_stage_status`` view uses but additionally reads ``result_json`` /
    ``error_text``; the technical keys' numbers never come from here.

    Invariant: ready+pending+retrying+missing+failed+invalid+absent_proven
    +absent_skipped equals ``customer_price_required`` — a snapshot member with
    no DETAIL stage row yet (snapshot landed, the tick has not claimed its
    detail work) is pending exactly like ``_stage_status`` counts it, never
    invisible.

    ``customer_price_success_blockers`` counts business-blocking rows whose
    stage state is SUCCESS (INVALID / MISSING_PROVEN, plus legacy FAILED and
    defensively MISSING) — CUSTOMER_ABSENT_SKIPPED is deliberately excluded
    (2026-09-11: a proven documentId absence is a non-blocking skip).  Together
    with ``detail.terminal`` it is the exact set finalize treats as actionable
    blockers, and the two sets are disjoint by stage state, so adding both
    never double-counts.

    The second return value counts binary-policy rows skipped before a MODEL
    stage was created. An existing MODEL stage always retains its own status.
    """
    summary = {
        "ready": 0,
        "pending": 0,
        "retrying": 0,
        "missing": 0,
        "failed": 0,
        "invalid": 0,
        "absent_proven": 0,
        "absent_skipped": 0,
        "success_blockers": 0,
    }
    model_skipped = 0
    rows = connection.execute(
        """SELECT w.state, w.result_json, w.error_text,
                  EXISTS(SELECT 1 FROM stage_work model
                         WHERE model.audit_item_id=w.audit_item_id AND model.stage='MODEL') AS has_model
           FROM stage_work w
           JOIN (SELECT DISTINCT audit_item_id FROM snapshot_members WHERE snapshot_id=?) m
             ON m.audit_item_id=w.audit_item_id
           WHERE w.stage=?""",
        (membership_source_id(connection, snapshot_id), "DETAIL"),
    ).fetchall()
    represented = len(rows)
    for row in rows:
        try:
            decoded = json.loads(str(row["result_json"] or ""))
        except (TypeError, ValueError, json.JSONDecodeError):
            decoded = None
        result = decoded if isinstance(decoded, dict) else None
        stage_state = str(row["state"])
        state = customer_price_business_state(stage_state, result, row["error_text"])
        if state.key == "READY":
            summary["ready"] += 1
        elif state.key == "PENDING":
            summary["pending"] += 1
        elif state.key == "RETRYING":
            summary["retrying"] += 1
        elif state.key == "MISSING":
            summary["missing"] += 1
        elif state.key == "MISSING_PROVEN":
            summary["absent_proven"] += 1
        elif state.key == CUSTOMER_ABSENT_SKIPPED:
            summary["absent_skipped"] += 1
            model_skipped += int(binary_policy and not row["has_model"])
        elif state.key == "FAILED":
            summary["failed"] += 1
        elif state.key == "INVALID":
            summary["invalid"] += 1
        if (
            stage_state == "SUCCESS"
            and state.key in {"MISSING", "MISSING_PROVEN", "FAILED", "INVALID"}
        ):
            summary["success_blockers"] += 1
    required = max(0, int(expected))
    # Snapshot members without a stage row classify as PENDING (semantics rule
    # "(no stage row)"), mirroring the max(0, expected - represented) term the
    # technical ``_stage_status`` pending uses.
    summary["pending"] += max(0, required - represented)
    return {
        "customer_price_required": required,
        "customer_price_ready": summary["ready"],
        "customer_price_pending": summary["pending"],
        "customer_price_retrying": summary["retrying"],
        "customer_price_missing": summary["missing"],
        "customer_price_failed": summary["failed"],
        "customer_price_invalid": summary["invalid"],
        "customer_price_absent_proven": summary["absent_proven"],
        "customer_absent_skipped": summary["absent_skipped"],
        "customer_price_success_blockers": summary["success_blockers"],
        "customer_price_ratio": round(summary["ready"] / required, 2) if required else 0,
    }, model_skipped


_SCOPED_READINESS_KEYS = (
    "detail_pending",
    "detail_terminal",
    "model_pending",
    "model_terminal",
    "crawl_pending",
    "crawl_terminal",
    "crawl_unplanned",
    "crawl_invalid_price",
    "crawl_no_result",
    "crawl_awaiting_remote",
    "crawl_submit_unknown",
    "crawl_pending_waiting_submit",
    "crawl_pending_awaiting_priority",
    "crawl_pending_blocked",
    "crawl_planning_pending",
    "remote_pending",
    "remote_manual",
    "remote_invalid",
    "remote_awaiting_remote",
    "remote_intent",
    "remote_submit_unknown",
    "remote_priority_pending",
    "remote_incomplete_jobs",
    "remote_unresolved_tasks",
    "customer_price_missing",
    "customer_price_failed",
    "customer_price_invalid",
    "customer_price_absent_proven",
    "customer_price_success_blockers",
    "page_price_required_rows",
    "missing_page_price_rows",
)

# Technical attribution keys of the scoped blocker_summary: their sum is
# ``final.pending`` exactly.  customer_price_* cross-cut keys below are
# observability only and deliberately overlap the detail buckets.
_SCOPED_BLOCKER_SUMMARY_KEYS = (
    "detail_pending",
    "detail_terminal",
    "model_pending",
    "model_terminal",
    "crawl_pending",
    "crawl_unplanned",
    "crawl_planning_pending",
    "crawl_unknown",
    "crawl_manual",
    "crawl_invalid_price",
    "remote_intent",
    "remote_pending",
    "remote_unknown",
    "remote_manual",
    "remote_invalid",
    "customer_price_success_blockers",
)

_SCOPED_FINALIZE_READINESS_BLOCKERS = (
    "detail_pending",
    "detail_terminal",
    "model_pending",
    "model_terminal",
    "crawl_pending",
    "crawl_terminal",
    "crawl_unplanned",
    "crawl_invalid_price",
    "remote_pending",
    "remote_manual",
    "remote_invalid",
    "customer_price_missing",
    "customer_price_failed",
    "customer_price_invalid",
)


def _decode_stage_result(raw: object) -> dict[str, Any] | None:
    try:
        decoded = json.loads(str(raw or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _frozen_final_scope(
    *,
    frozen_rows: Iterable[sqlite3.Row],
    stage_rows: Mapping[tuple[int, str], Mapping[str, Any]],
    crawl_rows: Iterable[Mapping[str, Any]],
    remote_jobs: Mapping[int, Mapping[str, Any]],
    replacement_new_job_ids: Mapping[int, int],
    planner_had_chance: bool,
    binary_policy: bool,
    detail_summary: Mapping[str, int],
    model_summary: Mapping[str, int],
) -> dict[str, Any]:
    """Finalize-scope blockers for exactly the target/frozen snapshot.

    Only required business rows of the target snapshot contribute crawl and
    remote blockers; customer-prewarm-only jobs/crawls and any other run-level
    residue are out of scope.  Each blocked row is attributed to one primary
    bucket and each in-scope remote job is counted once: a job already attached
    to a blocked row (e.g. guangbo crawl 44 + remote job 4) overlaps that row
    blocker and is reported through ``overlap`` instead of being counted twice.
    Crawl/remote decisions and remote job acceptance come from the same shared
    helpers finalize uses (app.services.page_price_semantics).
    """
    crawl_items = [dict(row) for row in crawl_rows]
    crawls_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    crawls_by_job: dict[int, list[dict[str, Any]]] = {}
    for crawl in crawl_items:
        key = (
            str(crawl.get("source_id") or "").strip(),
            str(crawl.get("sku_id") or "").strip(),
            str(crawl.get("exact_url") or "").strip(),
        )
        crawls_by_key.setdefault(key, []).append(crawl)
        if crawl.get("remote_job_id") is not None:
            crawls_by_job.setdefault(int(crawl["remote_job_id"]), []).append(crawl)
    local_closed_job_ids = {
        job_id
        for job_id, job_crawls in crawls_by_job.items()
        if remote_job_is_closed_by_local_fallback(
            job_crawls,
            remote_job=remote_jobs.get(job_id),
        )
    }
    # Authoritative, per-identity attribution for downstream read-only
    # projections.  Counts alone can never tell whether a remote task belongs
    # to the frozen scope: job 86 (MANUAL_REQUIRED attached to PENDING crawl
    # rows) was wrongly excluded by comparing unrelated cardinalities.
    job_scope_rows: dict[int, set[tuple[int, int]]] = {}
    job_blocked_rows: dict[int, set[tuple[int, int]]] = {}
    job_blocking_buckets: dict[int, set[str]] = {}
    blocked_row_buckets: dict[tuple[int, int], str] = {}
    terminal_crawl_contributions: dict[int, int] = {}
    frozen_identity_complete = True

    readiness = {key: 0 for key in _SCOPED_READINESS_KEYS}
    attributed = {key: 0 for key in _SCOPED_BLOCKER_SUMMARY_KEYS}
    relevant_job_ids: set[int] = set()
    jobs_attached_to_blocked_rows: set[int] = set()
    blocked_rows = 0
    crawl_terminal_by_mall: dict[str, int] = {}
    crawl_terminal_by_state: dict[str, int] = {}

    for frozen_row in frozen_rows:
        try:
            raw_frozen_row = frozen_row["row_json"]
            if raw_frozen_row is None or not str(raw_frozen_row).strip():
                raise ValueError("empty frozen row_json")
            row = json.loads(str(raw_frozen_row))
        except (TypeError, ValueError, json.JSONDecodeError):
            frozen_identity_complete = False
            continue
        if not isinstance(row, dict):
            frozen_identity_complete = False
            continue
        if "__crawl_required" not in row:
            # Legacy/corrupt evidence: legacy effective-required fallback may
            # still classify blockers, but a remote task outside that partial
            # view can no longer be claimed "proven out of scope".
            frozen_identity_complete = False
        item_id = int(frozen_row["audit_item_id"])
        # One audit_item is reused by legitimate duplicate business rows.  Row
        # level attribution therefore uses the frozen snapshot member identity,
        # never the reusable Detail/Model item id.  membership_snapshot_id
        # covers historical snapshots that share an earlier membership source.
        row_key = (
            int(frozen_row["membership_snapshot_id"]),
            int(frozen_row["row_ordinal"]),
        )
        detail = stage_rows.get((item_id, "DETAIL"))
        detail_state = str(detail.get("state") or "") if detail else None
        detail_bucket: str | None = None
        customer_blocker = False
        if detail is None or detail_state in {"PENDING", "CLAIMED", "RETRYABLE_FAILED"}:
            detail_bucket = "detail_pending"
            price_state = customer_price_business_state(detail_state, None, "")
        elif detail_state == "TERMINAL_FAILED":
            detail_bucket = "detail_terminal"
            price_state = customer_price_business_state(
                detail_state, None, str(detail.get("error_text") or "")
            )
        elif detail_state == "SUCCESS":
            price_state = customer_price_business_state(
                detail_state,
                _decode_stage_result(detail.get("result_json")),
                str(detail.get("error_text") or ""),
            )
            customer_blocker = price_state.key in {
                "MISSING", "MISSING_PROVEN", "FAILED", "INVALID"
            }
        else:
            detail_bucket = "detail_pending"
            price_state = customer_price_business_state(detail_state, None, "")

        model = stage_rows.get((item_id, "MODEL"))
        model_state = str(model.get("state") or "") if model else None
        model_bucket: str | None = None
        if (
            model is None
            and binary_policy
            and price_state.key == CUSTOMER_ABSENT_SKIPPED
        ):
            pass  # binary policy skips MODEL for a proven customer-absent row
        elif model is None or model_state in {"PENDING", "CLAIMED", "RETRYABLE_FAILED"}:
            model_bucket = "model_pending"
        elif model_state == "TERMINAL_FAILED":
            model_bucket = "model_terminal"
        elif model_state == "SUCCESS":
            pass
        else:
            model_bucket = "model_pending"

        required = effective_page_price_required(row, price_state)
        row_identity = crawl_identity(row)
        row_identity_complete = crawl_identity_complete(row)
        if required and not row_identity_complete:
            frozen_identity_complete = False
        # An incomplete tuple is not a key: matching on empty source/SKU/URL
        # components would let unrelated rows/jobs be placed in frozen scope.
        candidates = crawls_by_key.get(row_identity, []) if row_identity_complete else []
        decision = classify_finalize_crawl(
            candidates,
            required=required,
            remote_jobs=remote_jobs,
            planner_had_chance=planner_had_chance,
        )
        for counter in decision.counters:
            readiness[counter] = readiness.get(counter, 0) + 1
        row_candidate_job_ids = {
            int(crawl["remote_job_id"])
            for crawl in candidates
            if crawl.get("remote_job_id") is not None
        }
        if required:
            for candidate_job_id in row_candidate_job_ids:
                job_scope_rows.setdefault(candidate_job_id, set()).add(row_key)
        candidate_job_ids = row_candidate_job_ids - local_closed_job_ids
        if required:
            readiness["page_price_required_rows"] += 1
            if decision.review_status != "SUCCESS":
                readiness["missing_page_price_rows"] += 1
            relevant_job_ids.update(candidate_job_ids)

        bucket: str | None = None
        if detail_bucket:
            bucket = detail_bucket
        elif model_bucket:
            bucket = model_bucket
        elif customer_blocker:
            bucket = "customer_price_success_blockers"
        elif decision.kind == "INVALID_PRICE":
            bucket = "crawl_invalid_price"
        elif decision.kind == "UNPLANNED":
            bucket = "crawl_unplanned"
        elif decision.kind == "PLANNING_PENDING":
            bucket = "crawl_planning_pending"
        elif decision.kind == "PENDING":
            bucket = (
                "crawl_unknown"
                if "crawl_submit_unknown" in decision.counters
                else "crawl_pending"
            )
        elif decision.kind == "TERMINAL":
            bucket = "crawl_manual"
        if bucket:
            attributed[bucket] = attributed.get(bucket, 0) + 1
            blocked_rows += 1
            blocked_row_buckets[row_key] = bucket
            jobs_attached_to_blocked_rows.update(candidate_job_ids)
            for candidate_job_id in candidate_job_ids:
                job_blocked_rows.setdefault(candidate_job_id, set()).add(row_key)
                job_blocking_buckets.setdefault(candidate_job_id, set()).add(bucket)
            if bucket == "crawl_manual":
                selected = decision.selected or {}
                if selected.get("id") is not None:
                    selected_crawl_id = int(selected["id"])
                    terminal_crawl_contributions[selected_crawl_id] = (
                        terminal_crawl_contributions.get(selected_crawl_id, 0) + 1
                    )
                mall = str(selected.get("mall_key") or "")
                crawl_terminal_by_mall[mall] = crawl_terminal_by_mall.get(mall, 0) + 1
                selected_state = str(selected.get("state") or "")
                crawl_terminal_by_state[selected_state] = (
                    crawl_terminal_by_state.get(selected_state, 0) + 1
                )

    remote_counts = classify_finalize_remote_jobs(
        relevant_job_ids, remote_jobs, replacement_new_job_ids
    )
    for key, value in remote_counts.as_counts().items():
        readiness[key] = int(value)
    remote_attribution = {
        "remote_intent": "remote_intent",
        "remote_submit_unknown": "remote_unknown",
        "remote_priority_pending": "remote_pending",
        "remote_awaiting_remote": "remote_pending",
        "remote_manual": "remote_manual",
        "remote_invalid": "remote_invalid",
    }
    overlap = 0
    remote_only_jobs = 0
    for job_id in sorted(relevant_job_ids):
        job = remote_jobs.get(job_id)
        new_job_id = replacement_new_job_ids.get(job_id)
        outcome = finalize_remote_job_outcome(
            job,
            replacement_new_job_id=new_job_id,
            replacement_exists_in_run=(
                new_job_id is not None and int(new_job_id) in remote_jobs
            ),
        )
        if outcome == REMOTE_JOB_OUTCOME_ACCEPTED:
            continue
        if job_id in jobs_attached_to_blocked_rows:
            overlap += 1
        else:
            remote_only_jobs += 1
            key = remote_attribution[outcome]
            attributed[key] = attributed.get(key, 0) + 1

    readiness["detail_pending"] = int(detail_summary.get("pending", 0)) + int(
        detail_summary.get("running", 0)
    )
    readiness["detail_terminal"] = int(detail_summary.get("terminal", 0))
    readiness["model_pending"] = int(model_summary.get("pending", 0)) + int(
        model_summary.get("running", 0)
    )
    readiness["model_terminal"] = int(model_summary.get("terminal", 0))
    for key in (
        "customer_price_missing",
        "customer_price_failed",
        "customer_price_invalid",
        "customer_price_absent_proven",
        "customer_price_success_blockers",
    ):
        readiness[key] = int(detail_summary.get(key, 0))

    unique_pending = blocked_rows + remote_only_jobs
    raw_blockers_zero = not any(
        int(readiness.get(key, 0)) for key in _SCOPED_FINALIZE_READINESS_BLOCKERS
    )
    ready = bool(raw_blockers_zero and unique_pending == 0)
    blocker_summary = {
        "detail_pending": attributed["detail_pending"],
        "detail_terminal": attributed["detail_terminal"],
        "model_pending": attributed["model_pending"],
        "model_terminal": attributed["model_terminal"],
        "crawl_pending": attributed["crawl_pending"],
        "crawl_unplanned": attributed["crawl_unplanned"],
        "crawl_planning_pending": attributed["crawl_planning_pending"],
        "crawl_unknown": attributed["crawl_unknown"],
        "crawl_manual": attributed["crawl_manual"],
        "crawl_invalid_price": attributed["crawl_invalid_price"],
        "remote_intent": attributed["remote_intent"],
        "remote_pending": attributed["remote_pending"],
        "remote_unknown": attributed["remote_unknown"],
        "remote_manual": attributed["remote_manual"],
        "remote_invalid": attributed["remote_invalid"],
        "customer_price_success_blockers": attributed[
            "customer_price_success_blockers"
        ],
        # Business cross-cuts over the same detail rows: observability only,
        # deliberately overlapping the detail buckets above.
        "customer_price_pending": int(detail_summary.get("customer_price_pending", 0)),
        "customer_price_missing": int(detail_summary.get("customer_price_missing", 0)),
        "customer_price_failed": int(detail_summary.get("customer_price_failed", 0)),
        "customer_price_invalid": int(detail_summary.get("customer_price_invalid", 0)),
        "customer_price_absent_proven": int(
            detail_summary.get("customer_price_absent_proven", 0)
        ),
        "customer_absent_skipped": int(detail_summary.get("customer_absent_skipped", 0)),
    }

    attribution_jobs: list[dict[str, Any]] = []
    all_attribution_job_ids = sorted(set(remote_jobs) | set(job_scope_rows))
    for job_id in all_attribution_job_ids:
        job = remote_jobs.get(job_id)
        job_present = job is not None
        new_job_id = replacement_new_job_ids.get(job_id)
        outcome = finalize_remote_job_outcome(
            job,
            replacement_new_job_id=new_job_id,
            replacement_exists_in_run=(
                new_job_id is not None and int(new_job_id) in remote_jobs
            ),
        )
        in_scope = job_id in job_scope_rows
        linked = crawls_by_job.get(job_id, [])
        linked_identity_complete = bool(linked) and all(
            str(crawl.get("source_id") or "").strip()
            and str(crawl.get("sku_id") or "").strip()
            and str(crawl.get("exact_url") or "").strip()
            and crawl.get("remote_job_id") is not None
            and int(crawl.get("remote_job_id")) == job_id
            for crawl in linked
        )
        if in_scope:
            if job_id in local_closed_job_ids:
                role = "closed_by_success"
            elif outcome == REMOTE_JOB_OUTCOME_ACCEPTED:
                role = "accepted"
            elif job_id in job_blocked_rows:
                role = "overlap_row"
            else:
                role = "counted_remote"
        elif not job_present:
            role = "orphan_job"
        elif (
            outcome == REMOTE_JOB_OUTCOME_ACCEPTED
            and str((job or {}).get("state") or "") == "SUPERSEDED"
        ):
            role = "superseded_by_replacement"
        elif outcome == REMOTE_JOB_OUTCOME_ACCEPTED:
            role = "accepted_outside_scope"
        elif (
            linked
            and frozen_identity_complete
            and linked_identity_complete
        ):
            role = "proven_out_of_scope"
        else:
            role = "unattributed"
        attribution_jobs.append(
            {
                "job_id": job_id,
                "state": str((job or {}).get("state") or ""),
                "job_present": job_present,
                "in_scope": in_scope,
                "closed_by_success": job_id in local_closed_job_ids,
                "outcome": outcome,
                "role": role,
                "affected_rows": len(job_scope_rows.get(job_id, set())),
                "blocked_rows": len(job_blocked_rows.get(job_id, set())),
                "blocking_buckets": sorted(job_blocking_buckets.get(job_id, set())),
                "replacement_new_job_id": new_job_id,
            }
        )

    in_scope_manual_entries = [
        entry
        for entry in attribution_jobs
        if entry["in_scope"]
        and entry["state"] == "MANUAL_REQUIRED"
        and entry["role"] in {"overlap_row", "counted_remote"}
    ]
    manual_affected_row_ids = {
        row_key for row_key, bucket in blocked_row_buckets.items() if bucket == "crawl_manual"
    }
    manual_blocked_row_ids: set[tuple[int, int]] = set()
    manual_pending_row_ids: set[tuple[int, int]] = set()
    for entry in in_scope_manual_entries:
        job_id = int(entry["job_id"])
        manual_affected_row_ids.update(job_scope_rows.get(job_id, set()))
        job_rows = job_blocked_rows.get(job_id, set())
        manual_blocked_row_ids.update(job_rows)
        manual_pending_row_ids.update(
            row_key for row_key in job_rows if blocked_row_buckets.get(row_key) == "crawl_pending"
        )
    # A remote manual task overlapping a non-manual primary row bucket is a
    # distinct manual cause not yet represented by crawl_manual/remote_manual.
    # Tasks overlapping crawl_manual are already counted by that row bucket.
    extra_overlap_manual_jobs = sum(
        1
        for entry in in_scope_manual_entries
        if entry["role"] == "overlap_row"
        and "crawl_manual" not in entry["blocking_buckets"]
    )
    manual_summary = {
        "blocker_units": (
            int(blocker_summary.get("crawl_manual", 0))
            + int(blocker_summary.get("remote_manual", 0))
            + extra_overlap_manual_jobs
        ),
        "remote_job_count": len(in_scope_manual_entries),
        "remote_job_ids": [int(entry["job_id"]) for entry in in_scope_manual_entries],
        "pending_blocking_job_count": sum(
            1
            for entry in in_scope_manual_entries
            if "crawl_pending" in entry["blocking_buckets"]
        ),
        "pending_blocking_job_ids": [
            int(entry["job_id"])
            for entry in in_scope_manual_entries
            if "crawl_pending" in entry["blocking_buckets"]
        ],
        "affected_rows": len(manual_affected_row_ids),
        "blocked_rows": len(manual_blocked_row_ids),
        "pending_rows_blocked": len(manual_pending_row_ids),
    }
    blocker_attribution = {
        "schema_version": 1,
        "evidence_complete": bool(frozen_identity_complete),
        "jobs": attribution_jobs,
        "orphan_job_ids": [
            int(entry["job_id"]) for entry in attribution_jobs if entry["role"] == "orphan_job"
        ],
        "terminal_crawl_contributions": [
            {"crawl_id": crawl_id, "business_rows": count}
            for crawl_id, count in sorted(terminal_crawl_contributions.items())
        ],
        "manual": manual_summary,
    }
    return {
        "pending": unique_pending,
        "blocked_rows": blocked_rows,
        "remote_only_jobs": remote_only_jobs,
        "overlap": {"remote_blocking_jobs_overlapping_row_blockers": overlap},
        "blocker_summary": blocker_summary,
        "readiness": {
            **readiness,
            "ready": ready,
            "blockers_zero": ready,
            "frozen_missing_page_price_rows": readiness["missing_page_price_rows"],
        },
        "crawl_terminal_by_mall": crawl_terminal_by_mall,
        "crawl_terminal_by_state": crawl_terminal_by_state,
        "blocker_attribution": blocker_attribution,
    }


def _legacy_run_level_readiness(
    *,
    detail: Mapping[str, int],
    model: Mapping[str, int],
    crawl: Mapping[str, int],
    remote: Mapping[str, int],
    missing_page_price_rows: int,
    run_level_pending: int,
) -> dict[str, Any]:
    """Stable readiness-shaped block for the no-snapshot legacy fallback."""
    readiness = {key: 0 for key in _SCOPED_READINESS_KEYS}
    readiness.update({
        "detail_pending": int(detail.get("pending", 0)) + int(detail.get("running", 0)),
        "detail_terminal": int(detail.get("terminal", 0)),
        "model_pending": int(model.get("pending", 0)) + int(model.get("running", 0)),
        "model_terminal": int(model.get("terminal", 0)),
        "crawl_pending": int(crawl.get("pending", 0)) + int(crawl.get("running", 0)),
        "crawl_terminal": int(crawl.get("manual", 0)),
        "crawl_unplanned": int(crawl.get("unplanned", 0)),
        "crawl_planning_pending": int(crawl.get("planning_pending", 0)),
        "crawl_submit_unknown": int(crawl.get("unknown", 0)),
        "remote_pending": int(remote.get("pending", 0)) + int(remote.get("running", 0))
        + int(remote.get("exported", 0)),
        "remote_manual": int(remote.get("manual", 0)),
        "remote_intent": int(remote.get("intent", 0)),
        "remote_submit_unknown": int(remote.get("unknown", 0)),
        "remote_unresolved_tasks": int(remote.get("intent", 0))
        + int(remote.get("unknown", 0)) + int(remote.get("manual", 0)),
        "customer_price_missing": int(detail.get("customer_price_missing", 0)),
        "customer_price_failed": int(detail.get("customer_price_failed", 0)),
        "customer_price_invalid": int(detail.get("customer_price_invalid", 0)),
        "customer_price_absent_proven": int(detail.get("customer_price_absent_proven", 0)),
        "customer_price_success_blockers": int(
            detail.get("customer_price_success_blockers", 0)
        ),
        "missing_page_price_rows": int(missing_page_price_rows),
        "frozen_missing_page_price_rows": int(missing_page_price_rows),
    })
    readiness["ready"] = bool(run_level_pending == 0)
    readiness["blockers_zero"] = readiness["ready"]
    return readiness


def _direct_reasons(
    *,
    blocker_summary: Mapping[str, int],
    readiness: Mapping[str, Any],
    scope_basis: str,
    missing_page_price_rows: int,
    frozen_missing_page_price_rows: int,
    appended_failed_customer_link_rows: int,
    force_closeout_limit: int,
    overlap: Mapping[str, int],
    crawl_terminal_by_mall: Mapping[str, int] | None = None,
    crawl_terminal_by_state: Mapping[str, int] | None = None,
    manual_summary: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Plain-language direct reasons why the final workbook cannot be produced.

    Counts come from the de-duplicated scoped blocker_summary so the listed
    readiness reasons sum to ``final.pending``; missing-price and out-of-scope
    rows are listed separately (they overlap the same frozen identities).
    """
    reasons: list[dict[str, Any]] = []

    def _add(code: str, count: int, message: str, *, category: str = "readiness_blocker",
             scope: str = "frozen_snapshot", details: Mapping[str, Any] | None = None) -> None:
        if count <= 0:
            return
        reason: dict[str, Any] = {
            "code": code,
            "count": int(count),
            "message": message,
            "blocking": True,
            "category": category,
            "scope": scope,
        }
        if details:
            reason["details"] = dict(details)
        reasons.append(reason)

    crawl_terminal = int(blocker_summary.get("crawl_manual", 0))
    if crawl_terminal:
        by_mall = dict(crawl_terminal_by_mall or {})
        by_state = dict(crawl_terminal_by_state or {})
        parts: list[str] = []
        if by_mall:
            parts.append("、".join(f"{mall or '未知商城'} {count} 条" for mall, count in sorted(by_mall.items())))
        if by_state:
            parts.append("、".join(f"{state or '未知状态'} {count} 条" for state, count in sorted(by_state.items())))
        suffix = f"（{'；'.join(parts)}）" if parts else ""
        overlap_count = int(overlap.get("remote_blocking_jobs_overlapping_row_blockers", 0))
        overlap_note = (
            f"；其中 {overlap_count} 个招商局任务与上述采集行是同一阻塞身份（不重复计数）"
            if overlap_count
            else ""
        )
        threshold_note = ""
        if (
            crawl_terminal > 0
            and 0 <= missing_page_price_rows <= force_closeout_limit
        ):
            threshold_note = (
                f"；即使缺价 {missing_page_price_rows} 条未超过强制收口上限 "
                f"{force_closeout_limit} 条，force-closeout 仍会拒绝"
                "（crawl_terminal 属于不可豁免阻塞 NON_TOLERABLE_BLOCKERS）"
            )
        _add(
            "CRAWL_TERMINAL",
            crawl_terminal,
            f"{crawl_terminal} 条必爬行采集终态失败/需人工{suffix}{overlap_note}{threshold_note}",
            details={"by_mall": by_mall, "by_state": by_state},
        )
    _add(
        "CRAWL_INVALID_PRICE",
        int(blocker_summary.get("crawl_invalid_price", 0)),
        f"{int(blocker_summary.get('crawl_invalid_price', 0))} 条必爬行的采集结果没有有效精确价格",
    )
    crawl_pending_count = int(blocker_summary.get("crawl_pending", 0))
    manual_pending = int((manual_summary or {}).get("pending_rows_blocked", 0) or 0)
    manual_job_count = int(
        (manual_summary or {}).get(
            "pending_blocking_job_count",
            (manual_summary or {}).get("remote_job_count", 0),
        )
        or 0
    )
    crawl_pending_message = (
        f"{crawl_pending_count} 条必爬行仍在采集或等待招商局任务"
    )
    crawl_pending_details: dict[str, Any] = {}
    if manual_pending:
        crawl_pending_message += (
            f"；其中 {manual_pending} 条受 {manual_job_count} 个 "
            "MANUAL_REQUIRED 远端任务阻塞，需要人工处理，不是正常等待；不得自动重发"
        )
        crawl_pending_details = {
            "manual_remote_job_count": manual_job_count,
            "manual_remote_job_ids": list(
                (manual_summary or {}).get(
                    "pending_blocking_job_ids",
                    (manual_summary or {}).get("remote_job_ids", []),
                )
            ),
            "pending_rows_blocked_by_manual_remote": manual_pending,
        }
    _add(
        "CRAWL_PENDING",
        crawl_pending_count,
        crawl_pending_message,
        details=crawl_pending_details or None,
    )
    _add(
        "CRAWL_UNKNOWN",
        int(blocker_summary.get("crawl_unknown", 0)),
        f"{int(blocker_summary.get('crawl_unknown', 0))} 条采集提交结果待确认",
    )
    _add(
        "CRAWL_UNPLANNED",
        int(blocker_summary.get("crawl_unplanned", 0)),
        f"{int(blocker_summary.get('crawl_unplanned', 0))} 条必爬行尚未规划采集",
    )
    _add(
        "CRAWL_PLANNING_PENDING",
        int(blocker_summary.get("crawl_planning_pending", 0)),
        f"{int(blocker_summary.get('crawl_planning_pending', 0))} 条必爬行待规划（尚未到最终冻结口径）",
    )
    _add(
        "DETAIL_TERMINAL",
        int(blocker_summary.get("detail_terminal", 0)),
        f"{int(blocker_summary.get('detail_terminal', 0))} 条客户价获取重试耗尽",
    )
    _add(
        "DETAIL_PENDING",
        int(blocker_summary.get("detail_pending", 0)),
        f"{int(blocker_summary.get('detail_pending', 0))} 条 Detail 客户价未完成",
    )
    _add(
        "MODEL_TERMINAL",
        int(blocker_summary.get("model_terminal", 0)),
        f"{int(blocker_summary.get('model_terminal', 0))} 条模型匹配终态失败",
    )
    _add(
        "MODEL_PENDING",
        int(blocker_summary.get("model_pending", 0)),
        f"{int(blocker_summary.get('model_pending', 0))} 条模型匹配未完成",
    )
    customer_success = int(blocker_summary.get("customer_price_success_blockers", 0))
    if customer_success:
        details = {
            key: int(readiness.get(key, 0))
            for key in (
                "customer_price_missing",
                "customer_price_failed",
                "customer_price_invalid",
                "customer_price_absent_proven",
            )
            if int(readiness.get(key, 0))
        }
        detail_text = "、".join(f"{key}={value}" for key, value in details.items())
        _add(
            "CUSTOMER_PRICE_BLOCKER",
            customer_success,
            f"{customer_success} 条客户价证据阻塞（{detail_text or '证据无效或缺失'}）",
            details=details,
        )
    _add(
        "REMOTE_MANUAL",
        int(blocker_summary.get("remote_manual", 0)),
        f"{int(blocker_summary.get('remote_manual', 0))} 个冻结范围内的招商局任务需人工",
    )
    _add(
        "REMOTE_PENDING",
        int(blocker_summary.get("remote_pending", 0)),
        f"{int(blocker_summary.get('remote_pending', 0))} 个冻结范围内的招商局任务仍在执行或待回收",
    )
    _add(
        "REMOTE_UNKNOWN",
        int(blocker_summary.get("remote_unknown", 0)),
        f"{int(blocker_summary.get('remote_unknown', 0))} 个招商局任务提交结果待确认",
    )
    _add(
        "REMOTE_INTENT",
        int(blocker_summary.get("remote_intent", 0)),
        f"{int(blocker_summary.get('remote_intent', 0))} 个招商局任务已排队待提交",
    )
    _add(
        "REMOTE_INVALID",
        int(blocker_summary.get("remote_invalid", 0)),
        f"{int(blocker_summary.get('remote_invalid', 0))} 个冻结范围内的招商局任务状态证据无效",
    )
    if missing_page_price_rows:
        appended_note = (
            f"；另 {appended_failed_customer_link_rows} 条为快照外追加的历史失败客户链接"
            if appended_failed_customer_link_rows
            else ""
        )
        _add(
            "MISSING_PAGE_PRICE_ROWS",
            int(missing_page_price_rows),
            f"最终表仍缺价 {int(missing_page_price_rows)} 条"
            f"（冻结快照内 {int(frozen_missing_page_price_rows)} 条{appended_note}；"
            f"强制收口缺价上限 {int(force_closeout_limit)} 条）",
            category="missing_price",
            scope="frozen_snapshot" if missing_page_price_rows == frozen_missing_page_price_rows else "snapshot_plus_external",
        )
    if appended_failed_customer_link_rows:
        _add(
            "APPENDED_FAILED_CUSTOMER_LINK_ROWS",
            int(appended_failed_customer_link_rows),
            f"快照外追加 {int(appended_failed_customer_link_rows)} 条历史失败客户链接"
            "（不属于冻结快照，不计入 final.pending，但计入最终缺价投影）",
            category="out_of_scope",
            scope="snapshot_external",
        )
    if scope_basis not in {"frozen_snapshot", "latest_snapshot"}:
        # Legacy run-level fallback exposes customer-price blockers through the
        # overlapping cross-cut keys instead of customer_price_success_blockers.
        for key, label in (
            ("customer_price_invalid", "客户价证据无效"),
            ("customer_price_absent_proven", "客户价确定性缺失"),
            ("customer_price_failed", "客户价获取失败"),
            ("customer_price_missing", "客户价缺失"),
        ):
            count = int(blocker_summary.get(key, 0))
            _add(
                "CUSTOMER_PRICE_BLOCKER",
                count,
                f"{count} 条{label}",
                category="readiness_blocker",
                scope="run_level",
            )
    return reasons


def _next_actions(status: dict[str, Any]) -> list[str]:
    if status["state"] == "FINALIZED":
        final = status.get("final") or {}
        state = str(final.get("state") or "")
        if state == STATE_COMPLETE:
            return ["none; the frozen daily workbook is finalized"]
        if state == STATE_COMPLETE_WITH_EXCEPTIONS:
            return ["none; published with approved missing-price exceptions"]
        if state == STATE_COMPLETE_LEGACY_UNVERIFIED:
            return [
                "legacy final without completeness evidence; counts are not proven; "
                "inspect the durable metrics before treating this day as complete"
            ]
        if state == STATE_BLOCKED:
            return [
                "finalized under observe mode with an integrity block; inspect the "
                "completeness counts and obtain a corrected publication"
            ]
        return ["none; the frozen daily workbook is finalized"]
    if status.get("remote_health", {}).get("stall_detected"):
        return [
            "remote stall detected; do not create additional remote tasks; "
            "wait for existing-task probe/recovery"
        ]
    final = status.get("final") or {}
    summary = final.get("blocker_summary") or {}
    if int(summary.get("remote_unknown", 0)):
        return ["run doctor, then let a later tick reconcile the exact remote identity; do not resubmit"]
    # detail terminal = 客户价重试预算耗尽(MISSING/FAILED/INVALID),与 model terminal
    # 同为"重试已耗尽、需先看失败证据"的人工检查条件;不得建议继续跑 tick 掩盖它。
    # R2-B:absent_proven(缺详情身份/未提供价,MISSING_PROVEN)同样阻塞正式出表,
    # 这些行是 SUCCESS 态(detail.terminal==0),必须并入同一人工检查分支。
    # 2026-09-11:customer_absent_skipped(权威查询成功且单据缺席)是非阻塞跳过态,
    # 不进入本分支。
    manual_blockers = any(
        int(summary.get(key, 0))
        for key in (
            "remote_manual",
            "remote_invalid",
            "model_terminal",
            "crawl_manual",
            "crawl_invalid_price",
            "detail_terminal",
            "customer_price_success_blockers",
            "customer_price_absent_proven",
            "customer_price_invalid",
            "customer_price_failed",
            "customer_price_missing",
        )
    )
    attribution_manual = (
        (final.get("blocker_attribution") or {}).get("manual")
        if isinstance(final.get("blocker_attribution"), Mapping)
        else None
    )
    if isinstance(attribution_manual, Mapping) and int(
        attribution_manual.get("blocker_units") or 0
    ):
        manual_blockers = True
    if manual_blockers:
        return ["inspect terminal/manual evidence before rerunning; do not delete durable state"]
    if int(summary.get("crawl_unplanned", 0)):
        return ["inspect required snapshot rows without crawl work; do not finalize or submit without explicit authorization"]
    if status["final"]["frozen"]:
        return ["rerun finite finalize to drain frozen-snapshot work and materialize once ready"]
    if (
        int(summary.get("crawl_pending", 0))
        or int(summary.get("crawl_planning_pending", 0))
        or int(summary.get("crawl_unknown", 0))
    ):
        return [
            "run the next tick so crawl planning and pending crawl work can advance; "
            "required rows without crawl work are not yet a manual blocker"
        ]
    return ["run the next finite shadow tick; run finalize at or after the 18:00 cutoff"]


def collect_runtime_status(
    *, business_date: str, runtime_root: Path | str = DEFAULT_RUNTIME_ROOT
) -> dict[str, Any]:
    """Read a stable status shape without creating files or making network calls."""
    paths = runtime_paths(business_date, runtime_root)
    production_writer = collect_production_writer_status(
        business_date=business_date,
        runtime_root=runtime_root,
    )
    scheduler_overlap = _scheduler_overlap(
        business_date=business_date, runtime_root=runtime_root
    )
    if not paths.state_path.is_file():
        return _empty_status(
            business_date, paths.state_path, production_writer, scheduler_overlap
        )
    overlap_pending = int(scheduler_overlap.get("consecutive_skips") or 0) >= int(
        scheduler_overlap.get("alert_threshold") or 3
    )
    if overlap_pending:
        # A locked-out scheduler did not do any work this slot; durable state is
        # unchanged, but the operator must know the day is idling behind another
        # writer instead of mistaking it for a normal no-op.
        scheduler_overlap["next_action"] = (
            "another writer held the production lock for "
            f"{scheduler_overlap['consecutive_skips']} consecutive triggers; durable work "
            "is unchanged; stop parallel manual commands or wait for the next slot"
        )

    uri = f"file:{paths.state_path.resolve().as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        run = connection.execute(
            """SELECT id, business_date, state, frozen_snapshot_id, final_output_path,
                      final_manifest_hash, metrics_json, lease_owner, lease_expires_at,
                      updated_at
               FROM daily_runs WHERE business_date=?""",
            (business_date,),
        ).fetchone()
        if run is None:
            return _empty_status(
                business_date, paths.state_path, production_writer, scheduler_overlap
            )
        run_id = int(run["id"])
        latest = connection.execute(
            """SELECT id, observed_at, row_count, ordered_hash
               FROM snapshots WHERE run_id=? ORDER BY observed_at DESC, id DESC LIMIT 1""",
            (run_id,),
        ).fetchone()
        latest_id = int(latest["id"]) if latest else None
        # Frozen-authoritative scope: once the run is frozen, the
        # detail/model/customer-price statistics must describe exactly the
        # frozen snapshot (the one finalize will materialize), never a later
        # observation; without a freeze this is simply the latest snapshot.
        target_snapshot_id = (
            int(run["frozen_snapshot_id"]) if run["frozen_snapshot_id"] is not None else latest_id
        )
        membership: dict[str, int] = {}
        unique_items = 0
        detail = _empty_stage()
        model = {**_empty_stage(), "skipped": 0}
        contract = pinned_contract(dict(run)) or {}
        binary_policy = contract.get("policy_version") == BINARY_POLICY_VERSION
        if latest_id is not None:
            membership = _group_counts(
                connection.execute(
                    "SELECT change_kind AS state, COUNT(*) AS count FROM snapshot_members WHERE snapshot_id=? GROUP BY change_kind",
                    (membership_source_id(connection, latest_id),),
                ).fetchall()
            )
            if membership_source_id(connection, latest_id) != latest_id:
                membership = {"UNCHANGED": sum(membership.values())} if membership else {}
            unique_items = int(
                connection.execute(
                    "SELECT COUNT(DISTINCT audit_item_id) FROM snapshot_members WHERE snapshot_id=?",
                    (membership_source_id(connection, target_snapshot_id),),
                ).fetchone()[0]
            )
            detail = _stage_status(connection, target_snapshot_id, "DETAIL", unique_items)
            customer_prices, model_skipped = _customer_price_summary(
                connection, target_snapshot_id, unique_items,
                binary_policy=binary_policy,
            )
            detail.update(customer_prices)
            model = _stage_status(connection, target_snapshot_id, "MODEL", unique_items)
            model["pending"] -= model_skipped
            model["skipped"] = model_skipped

        crawl_rows = connection.execute(
            """SELECT id, mall_key, source_id, sku_id, exact_url, state, result_json,
                      error_text, remote_job_id
               FROM crawl_work WHERE run_id=? ORDER BY id""",
            (run_id,),
        ).fetchall()
        crawl_states = _group_counts(
            connection.execute(
                "SELECT state, COUNT(*) AS count FROM crawl_work WHERE run_id=? GROUP BY state",
                (run_id,),
            ).fetchall()
        )
        crawl_pending_breakdown = _empty_crawl_pending_breakdown()
        for row in connection.execute(
            """SELECT cw.state AS crawl_state, COALESCE(rj.state, '') AS remote_state,
                      COUNT(*) AS count
               FROM crawl_work cw LEFT JOIN remote_jobs rj ON rj.id = cw.remote_job_id
               WHERE cw.run_id=? AND cw.state IN ('PENDING', 'RETRYABLE_FAILED')
               GROUP BY cw.state, remote_state""",
            (run_id,),
        ).fetchall():
            count = int(row["count"])
            crawl_state = str(row["crawl_state"])
            remote_state = str(row["remote_state"])
            if crawl_state == "RETRYABLE_FAILED":
                crawl_pending_breakdown["retryable"] += count
            elif remote_state == "":
                crawl_pending_breakdown["waiting_submit"] += count
            elif remote_state in {"SUBMIT_INTENT", "SUBMIT_UNKNOWN", "PRIORITY_PENDING"}:
                crawl_pending_breakdown["awaiting_priority"] += count
            elif remote_state in {"SUBMITTED", "RUNNING", "EXPORTED"}:
                crawl_pending_breakdown["awaiting_remote"] += count
            elif remote_state == "MANUAL_REQUIRED":
                crawl_pending_breakdown["blocked_manual"] += count
            else:
                crawl_pending_breakdown["unclassified"] += count
        crawl_unplanned = 0
        projected_frozen_rows: list[dict[str, Any]] = []
        frozen_rows: list[sqlite3.Row] = []
        stage_rows: dict[tuple[int, str], dict[str, Any]] = {}
        scoped_final: dict[str, Any] | None = None
        if target_snapshot_id is not None:
            crawl_keys = {
                (str(row["source_id"]).strip(), str(row["sku_id"]).strip(), str(row["exact_url"]).strip())
                for row in crawl_rows
            }
            frozen_rows = connection.execute(
                f"""SELECT i.id AS audit_item_id,
                           m.snapshot_id AS membership_snapshot_id,
                           m.row_ordinal AS row_ordinal,
                           {snapshot_row_expression(connection)} AS row_json
                   FROM snapshot_members m
                   JOIN audit_items i ON i.id=m.audit_item_id
                   WHERE m.snapshot_id=? ORDER BY m.row_ordinal""",
                (membership_source_id(connection, target_snapshot_id),),
            ).fetchall()
            for stage_row in connection.execute(
                """SELECT w.audit_item_id, w.stage, w.state, w.result_json, w.error_text
                   FROM stage_work w JOIN audit_items i ON i.id=w.audit_item_id
                   WHERE i.run_id=? AND w.stage IN ('DETAIL', 'MODEL')""",
                (run_id,),
            ).fetchall():
                stage_rows[(int(stage_row["audit_item_id"]), str(stage_row["stage"]))] = dict(stage_row)
            for frozen_row in frozen_rows:
                try:
                    row = json.loads(str(frozen_row["row_json"] or "{}"))
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                detail_work = stage_rows.get((int(frozen_row["audit_item_id"]), "DETAIL"))
                price_state = customer_price_business_state(
                    str(detail_work.get("state") or "") if detail_work is not None else None,
                    _decode_stage_result(detail_work.get("result_json")) if detail_work is not None else None,
                    str(detail_work.get("error_text") or "") if detail_work is not None else "",
                )
                required = effective_page_price_required(row, price_state)
                key = crawl_identity(row)
                if required and (not crawl_identity_complete(row) or key not in crawl_keys):
                    crawl_unplanned += 1
            projected_frozen_rows = _page_price_rows(
                frozen_rows, crawl_rows, stage_rows
            )
        remote_states = _group_counts(
            connection.execute(
                "SELECT state, COUNT(*) AS count FROM remote_jobs WHERE run_id=? GROUP BY state",
                (run_id,),
            ).fetchall()
        )
        remote_rows = connection.execute(
            "SELECT * FROM remote_jobs WHERE run_id=?",
            (run_id,),
        ).fetchall()
        remote_jobs_by_id = {int(row["id"]): dict(row) for row in remote_rows}
        linked_job_ids = {
            int(row["remote_job_id"])
            for row in crawl_rows
            if row["remote_job_id"] is not None
        }
        crawls_by_remote_job: dict[int, list[dict[str, Any]]] = {}
        for row in crawl_rows:
            if row["remote_job_id"] is not None:
                crawls_by_remote_job.setdefault(int(row["remote_job_id"]), []).append(dict(row))
        local_closed_job_ids = {
            job_id
            for job_id, job_crawls in crawls_by_remote_job.items()
            if remote_job_is_closed_by_local_fallback(
                job_crawls,
                remote_job=remote_jobs_by_id.get(job_id),
            )
        }
        try:
            replacement_new_job_ids = {
                int(row["old_remote_job_id"]): int(row["new_remote_job_id"])
                for row in connection.execute(
                    "SELECT old_remote_job_id, new_remote_job_id FROM remote_job_replacements WHERE run_id=?",
                    (run_id,),
                ).fetchall()
            }
        except sqlite3.Error:
            # Older state databases may predate the replacement lineage table;
            # absent lineage is treated exactly like an unproven SUPERSEDED row.
            replacement_new_job_ids = {}
        remote_blocking_states: dict[str, int] = {}
        for row in remote_rows:
            job_id = int(row["id"])
            if job_id not in linked_job_ids or job_id not in local_closed_job_ids:
                state = str(row["state"])
                remote_blocking_states[state] = remote_blocking_states.get(state, 0) + 1
        remote_health = evaluate_remote_stall(
            [
                dict(row)
                for row in connection.execute(
                    """SELECT id, state, error_text, updated_at FROM remote_jobs
                       WHERE run_id=? AND state IN ('PRIORITY_PENDING', 'MANUAL_REQUIRED')
                         AND error_text IS NOT NULL""",
                    (run_id,),
                ).fetchall()
            ]
        )
        try:
            metrics = json.loads(str(run["metrics_json"] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            metrics = {}
        # A required row without crawl work is only a real blocker once the
        # planner provably had a full execution opportunity for exactly this
        # target snapshot (a completed submit pass, recorded durably as the
        # submit_pass_snapshot_id metric) — or once the run is frozen, where
        # the finalize gate must never tolerate unresolved required crawls.
        # Before that it is the normal transient window in which crawl
        # planning simply has not run yet, not a manual condition.
        planner_had_chance = bool(
            run["frozen_snapshot_id"] is not None
            or (
                target_snapshot_id is not None
                and int(metrics.get("submit_pass_snapshot_id") or 0) == int(target_snapshot_id)
            )
        )
        crawl_planning_pending = crawl_unplanned if not planner_had_chance else 0
        if not planner_had_chance:
            crawl_unplanned = 0
        if target_snapshot_id is not None:
            scoped_final = _frozen_final_scope(
                frozen_rows=frozen_rows,
                stage_rows=stage_rows,
                crawl_rows=crawl_rows,
                remote_jobs=remote_jobs_by_id,
                replacement_new_job_ids=replacement_new_job_ids,
                planner_had_chance=planner_had_chance,
                binary_policy=binary_policy,
                detail_summary=detail,
                model_summary=model,
            )
    finally:
        connection.close()

    finalized = str(run["state"]) == "FINALIZED"
    # WP6: a FINALIZED run is described by its durable completeness evidence;
    # legacy metrics (no completeness) resolve to COMPLETE_LEGACY_UNVERIFIED and
    # are never presented as COMPLETE.
    completeness_state = assess_already_finalized(metrics) if finalized else None
    failed_links: list[dict[str, Any]] = []
    if not finalized and target_snapshot_id is not None:
        from app.services.customer_prewarm_lifecycle import failed_customer_link_rows
        from scripts import zhaoshang_mall_mapping as mapping_module

        failed_links = failed_customer_link_rows(
            business_date,
            runtime_root,
            mapping_module.load_zhaoshang_mall_mappings(),
        )
    projection = build_final_page_price_projection(projected_frozen_rows, failed_links)
    page_price_required_rows = projection.page_price_required_rows
    missing_page_price_rows = projection.missing_page_price_rows
    frozen_missing_page_price_rows = projection.frozen_missing_page_price_rows
    failed_customer_link_count = projection.failed_customer_link_rows
    appended_failed_customer_link_rows = projection.appended_failed_customer_link_rows
    final_artifact_consistent: bool | None = None
    if finalized:
        output_path = str(run["final_output_path"] or "") or None
        artifact_missing, final_artifact_consistent = _final_workbook_missing_rows(
            output_path, run["final_manifest_hash"]
        )
        if "final_missing_page_price_rows" in metrics:
            missing_page_price_rows = int(metrics["final_missing_page_price_rows"])
            frozen_missing_page_price_rows = int(
                metrics.get("final_frozen_missing_page_price_rows", frozen_missing_page_price_rows)
            )
            failed_customer_link_count = int(metrics.get("final_failed_customer_link_rows", 0))
            appended_failed_customer_link_rows = int(
                metrics.get("final_appended_failed_customer_link_rows", 0)
            )
            page_price_required_rows = int(
                metrics.get("final_page_price_required_rows", page_price_required_rows)
            )
        elif artifact_missing is not None:
            missing_page_price_rows = artifact_missing
        else:
            # A legacy final with no trustworthy artifact cannot be rebuilt
            # from mutable prewarm observations.  Retain only durable metrics.
            missing_page_price_rows = int(metrics.get("missing_page_price_rows", 0) or 0)
            page_price_required_rows = int(metrics.get("page_price_required_rows", 0) or 0)
        if artifact_missing is not None and artifact_missing != missing_page_price_rows:
            final_artifact_consistent = False
    # WP6/T23: the workbook URL scan is a DIAGNOSTIC only.  It must never be
    # mixed into the missing_price_rows count (the projection's __crawl_required
    # basis is authoritative); keep the divergence visible for operators.
    workbook_url_rows_not_priced = (
        max(0, int(artifact_missing) - int(missing_page_price_rows))
        if finalized and artifact_missing is not None
        else None
    )

    discovered = int(latest["row_count"]) if latest else 0
    crawl = {
        "pending": crawl_states.get("PENDING", 0) + crawl_states.get("RETRYABLE_FAILED", 0),
        "running": crawl_states.get("SUBMITTED", 0) + crawl_states.get("RUNNING", 0) + crawl_states.get("EXPORTED", 0),
        "completed": crawl_states.get("SUCCESS", 0),
        "no_result": crawl_states.get("NO_RESULT", 0),
        "unplanned": crawl_unplanned,
        "planning_pending": crawl_planning_pending,
        "unknown": crawl_states.get("SUBMIT_UNKNOWN", 0),
        "manual": crawl_states.get("TERMINAL_FAILED", 0)
        + crawl_states.get("MANUAL_REQUIRED", 0),
        # Additive fine-grained view; the six buckets sum to "pending".
        **crawl_pending_breakdown,
    }
    remote = {
        "intent": remote_blocking_states.get("SUBMIT_INTENT", 0),
        "pending": remote_blocking_states.get("PRIORITY_PENDING", 0) + remote_blocking_states.get("SUBMITTED", 0),
        "running": remote_blocking_states.get("RUNNING", 0),
        "exported": remote_blocking_states.get("EXPORTED", 0),
        "completed": remote_states.get("COMPLETED", 0),
        "unknown": remote_blocking_states.get("SUBMIT_UNKNOWN", 0),
        "manual": remote_blocking_states.get("MANUAL_REQUIRED", 0),
        # Additive sub-views of pending/exported by next required action.
        "awaiting_priority": remote_blocking_states.get("PRIORITY_PENDING", 0),
        "awaiting_harvest": remote_blocking_states.get("SUBMITTED", 0) + remote_blocking_states.get("EXPORTED", 0),
        # Local give-up terminal: the remote task was never completed; the
        # business decided to stop waiting after one confirmed restart.
        "recovery_exhausted": remote_states.get("RECOVERY_EXHAUSTED", 0),
        # Historical task durably replaced by a manual rebuild; the
        # replacement job carries the remaining work, so this never blocks.
        "superseded": remote_states.get("SUPERSEDED", 0),
    }
    computed_final_pending = (
        detail["pending"] + detail["running"] + detail["terminal"]
        + model["pending"] + model["running"] + model["terminal"]
        + crawl["pending"] + crawl["running"] + crawl["unplanned"]
        + crawl["planning_pending"] + crawl["unknown"] + crawl["manual"]
        + remote["intent"] + remote["pending"] + remote["running"]
        + remote["exported"] + remote["unknown"] + remote["manual"]
        # SUCCESS-stage customer-price blockers (INVALID/MISSING_PROVEN/legacy
        # FAILED) sit on rows with detail.terminal==0, so the terminal term
        # does not carry them; this additive key completes the finalize
        # blocker view.  No double-count: TERMINAL-stage blockers are covered
        # by detail["terminal"], SUCCESS-stage ones by this key — the two sets
        # are disjoint by stage state.
        + detail.get("customer_price_success_blockers", 0)
    )
    # Operational, run-level view kept for transparency.  Top-level
    # crawl/remote counts and this block describe all run-level work (including
    # customer-prewarm residue); final.pending/blocker_summary below describe
    # ONLY the frozen-snapshot finalizer blocker scope.
    run_level_pending = computed_final_pending
    run_level_blocker_summary = {
        "detail_pending": detail["pending"] + detail["running"],
        "detail_terminal": detail["terminal"],
        "model_pending": model["pending"] + model["running"],
        "model_terminal": model["terminal"],
        "crawl_pending": crawl["pending"] + crawl["running"],
        "crawl_unplanned": crawl["unplanned"],
        "crawl_planning_pending": crawl["planning_pending"],
        "crawl_unknown": crawl["unknown"],
        "crawl_manual": crawl["manual"],
        "remote_intent": remote["intent"],
        "remote_pending": remote["pending"] + remote["running"] + remote["exported"],
        "remote_unknown": remote["unknown"],
        "remote_manual": remote["manual"],
        "customer_price_pending": detail.get("customer_price_pending", 0),
        "customer_price_missing": detail.get("customer_price_missing", 0),
        "customer_price_failed": detail.get("customer_price_failed", 0),
        "customer_price_invalid": detail.get("customer_price_invalid", 0),
        "customer_price_absent_proven": detail.get("customer_price_absent_proven", 0),
        "customer_absent_skipped": detail.get("customer_absent_skipped", 0),
    }
    if scoped_final is not None:
        scope_basis = (
            "frozen_snapshot"
            if run["frozen_snapshot_id"] is not None
            else "latest_snapshot"
        )
        final_pending = int(scoped_final["pending"])
        blocker_summary = dict(scoped_final["blocker_summary"])
        readiness = dict(scoped_final["readiness"])
        readiness["frozen_missing_page_price_rows"] = frozen_missing_page_price_rows
        readiness["missing_page_price_rows"] = missing_page_price_rows
        readiness["failed_customer_link_rows"] = failed_customer_link_count
        readiness["appended_failed_customer_link_rows"] = appended_failed_customer_link_rows
        readiness["page_price_required_rows"] = page_price_required_rows
        overlap = dict(scoped_final["overlap"])
        blocker_attribution = dict(scoped_final["blocker_attribution"])
        blocker_attribution["scope_basis"] = scope_basis
        scope_payload = {
            "basis": scope_basis,
            "snapshot_id": target_snapshot_id,
            "deduplicated": True,
            "run_level_basis": "run_level",
        }
    else:
        scope_basis = "run_level_fallback"
        final_pending = computed_final_pending
        blocker_summary = dict(run_level_blocker_summary)
        readiness = _legacy_run_level_readiness(
            detail=detail,
            model=model,
            crawl=crawl,
            remote=remote,
            missing_page_price_rows=missing_page_price_rows,
            run_level_pending=computed_final_pending,
        )
        overlap = {"remote_blocking_jobs_overlapping_row_blockers": 0}
        blocker_attribution = None
        scope_payload = {
            "basis": "run_level_fallback",
            "snapshot_id": target_snapshot_id,
            "deduplicated": False,
            "run_level_basis": "run_level",
        }
    direct_reasons: list[dict[str, Any]] = []
    if not finalized:
        direct_reasons = _direct_reasons(
            blocker_summary=blocker_summary,
            readiness=readiness,
            scope_basis=scope_basis,
            missing_page_price_rows=missing_page_price_rows,
            frozen_missing_page_price_rows=frozen_missing_page_price_rows,
            appended_failed_customer_link_rows=appended_failed_customer_link_rows,
            force_closeout_limit=FORCE_CLOSEOUT_MISSING_PRICE_LIMIT,
            overlap=overlap,
            crawl_terminal_by_mall=(
                scoped_final["crawl_terminal_by_mall"] if scoped_final is not None else {}
            ),
            crawl_terminal_by_state=(
                scoped_final["crawl_terminal_by_state"] if scoped_final is not None else {}
            ),
            manual_summary=(
                blocker_attribution.get("manual")
                if isinstance(blocker_attribution, Mapping)
                else None
            ),
        )
    # This is a live operational value.  A normal tick used to persist zero in
    # metrics, which could hide unfinished work from status until finalize.
    output_path = str(run["final_output_path"] or "") or None
    status = {
        "business_date": business_date,
        "run_id": run_id,
        "state": str(run["state"]),
        "state_path": str(paths.state_path),
        "updated_at": run["updated_at"],
        "latest_snapshot": (
            {
                "id": latest_id,
                "observed_at": latest["observed_at"],
                "row_count": discovered,
                "ordered_hash": latest["ordered_hash"],
            }
            if latest
            else None
        ),
        "frozen_snapshot_id": run["frozen_snapshot_id"],
        "counts": {
            "discovered": discovered,
            "unique_items": unique_items,
            "new": membership.get("NEW", 0),
            "changed": membership.get("CHANGED", 0),
            "processed": model["completed"],
        },
        "detail": detail,
        "model": model,
        "crawl": crawl,
        "remote": remote,
        "remote_health": remote_health,
        "final": {
            # Frozen-snapshot finalizer blocker scope (de-duplicated).  Top-level
            # crawl/remote counts remain the truthful run-level operational view;
            # the old run-level sum is kept in run_level_pending for comparison.
            "pending": final_pending,
            "computed_pending": final_pending,
            "scope": scope_payload,
            "blocker_attribution": blocker_attribution,
            "run_level_pending": run_level_pending,
            "run_level_blocker_summary": run_level_blocker_summary,
            "readiness": readiness,
            "overlap": overlap,
            "direct_reasons": direct_reasons,
            "frozen": run["frozen_snapshot_id"] is not None,
            "finalized": finalized,
            # True only when the FINALIZED outcome came from an explicit
            # guarded force-finalize; metrics carry the durable audit flag.
            "forced": bool(metrics.get("force_finalize", False)),
            "output_path": output_path,
            "output_exists": bool(output_path and Path(output_path).is_file()),
            "manifest_recorded": bool(run["final_manifest_hash"]),
            "page_price_required_rows": page_price_required_rows,
            "missing_page_price_rows": missing_page_price_rows,
            "frozen_missing_page_price_rows": frozen_missing_page_price_rows,
            "failed_customer_link_rows": failed_customer_link_count,
            "appended_failed_customer_link_rows": appended_failed_customer_link_rows,
            "artifact_consistent": final_artifact_consistent,
            "workbook_url_rows_not_priced": workbook_url_rows_not_priced,
            "missing_price_basis": "projected_crawl_required",
            "force_closeout_limit": FORCE_CLOSEOUT_MISSING_PRICE_LIMIT,
            # WP6 additive completeness projection.  FINALIZED reads the durable
            # frozen-publication block; live values stay for non-finalized days
            # and are explicitly marked basis="live".
            "state": (
                completeness_state.state if completeness_state is not None else "ACTIVE"
            ),
            "legacy": (
                completeness_state is not None
                and completeness_state.state == STATE_COMPLETE_LEGACY_UNVERIFIED
            ),
            "basis": "frozen" if finalized else "live",
            "completeness": (
                completeness_state.as_completeness_block()
                if completeness_state is not None
                else None
            ),
            "thresholds": (
                dict(completeness_state.thresholds)
                if completeness_state is not None
                else {}
            ),
            "exception": (
                dict(completeness_state.exception_digest)
                if completeness_state is not None
                and completeness_state.exception_digest is not None
                else None
            ),
            "remote_incomplete_jobs": (
                int(completeness_state.counts.get("remote_incomplete", 0))
                if completeness_state is not None
                else 0
            ),
            "unresolved_remote_tasks": (
                int(completeness_state.counts.get("unresolved_remote_tasks", 0))
                if completeness_state is not None
                else 0
            ),
            "unaccounted_input_rows": (
                int(completeness_state.counts.get("unaccounted_input_rows", 0))
                if completeness_state is not None
                else 0
            ),
            "input_scope_proven": (
                bool(completeness_state.input_scope.get("proven", True))
                if completeness_state is not None
                else None
            ),
            # Scoped, de-duplicated attribution: the technical keys (everything
            # except the customer_price_* / customer_absent_* cross-cuts) sum
            # to final.pending one-to-one.  A blocking remote job already
            # attached to a blocked required row (guangbo job 4 + crawl 44) is
            # NOT counted again; it is reported in final.overlap instead.
            "blocker_summary": blocker_summary,
        },
        "lease": {
            "active": _lease_active(run["lease_owner"], run["lease_expires_at"]),
            "stale": _lease_stale(run["lease_owner"], run["lease_expires_at"]),
            "expires_at": run["lease_expires_at"],
        },
        "production_writer": production_writer,
        "scheduler_overlap": scheduler_overlap,
        "metrics": metrics,
    }
    if overlap_pending:
        status["next_actions"] = [
            scheduler_overlap["next_action"],
            *[
                action
                for action in _next_actions(status)
                if not action.startswith("none;")
            ],
        ]
    else:
        status["next_actions"] = _next_actions(status)
    return status


_DAILY_STATUS_REPLACE_RETRY_DELAYS_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.0)


def write_daily_status(
    status: dict[str, Any], *, business_date: str, runtime_root: Path | str = DEFAULT_RUNTIME_ROOT
) -> Path:
    """Atomically publish a non-authoritative JSON status after a finite command."""
    paths = runtime_paths(business_date, runtime_root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    output = paths.run_dir / "daily_status.json"
    temporary = output.with_name(f".{output.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(status, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(len(_DAILY_STATUS_REPLACE_RETRY_DELAYS_SECONDS) + 1):
            try:
                os.replace(temporary, output)
                break
            except PermissionError:
                if attempt >= len(_DAILY_STATUS_REPLACE_RETRY_DELAYS_SECONDS):
                    raise
                time.sleep(_DAILY_STATUS_REPLACE_RETRY_DELAYS_SECONDS[attempt])
    finally:
        temporary.unlink(missing_ok=True)
    return output


def runtime_doctor(
    *,
    business_date: str,
    runtime_root: Path | str = DEFAULT_RUNTIME_ROOT,
    repo_root: Path | str,
    enable_remote_writes: bool = False,
) -> dict[str, Any]:
    """Inspect local prerequisites without network, credential, or scheduler writes."""
    root = Path(repo_root).resolve()
    paths = runtime_paths(business_date, runtime_root)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, *, required: bool = True, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

    required_files = {
        "saas_discovery_template": root / "data/latest_saas_sameAudit_queryAll.curl",
        "cnnc_discovery_template": root / "data/latest_cnnc_query.curl",
        "detail_template": root / "data/detail_request.curl",
        "model_configuration": root / "data/model.env",
    }
    for name, path in required_files.items():
        add(name, path.is_file() and path.stat().st_size > 0, detail=str(path))

    model_keys: set[str] = set()
    model_path = required_files["model_configuration"]
    if model_path.is_file():
        for raw_line in model_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                model_keys.add(line.split("=", 1)[0].strip())
    required_model_keys = {"TITLE_MATCH_MODEL_API_KEY", "TITLE_MATCH_MODEL_BASE_URL", "TITLE_MATCH_MODEL_NAME"}
    add("model_configuration_keys", required_model_keys <= model_keys, detail="required key names present; values not displayed")

    mapping = root / "商城sourceId映射表/商城sourceId映射表.xlsx"
    add("zhaoshang_mall_mapping", mapping.is_file(), required=enable_remote_writes, detail=str(mapping))
    for label, name in (
        ("zhaoshang_add_template", "latest_zhaoshang_add.curl"),
        ("zhaoshang_export_template", "latest_zhaoshang_exportTask.curl"),
    ):
        path = root / "data" / name
        add(label, path.is_file() and path.stat().st_size > 0, required=enable_remote_writes, detail=str(path))
    add(
        "legacy_zhaoshang_tool",
        EXTERNAL_TOOL_PATH.is_file(),
        required=enable_remote_writes,
        detail=str(EXTERNAL_TOOL_PATH),
    )
    auth_state = root / "data/auth_state.json"
    add(
        "auth_state",
        auth_state.is_file(),
        required=False,
        detail="present; subsystem values not read" if auth_state.is_file() else "absent; each subsystem may initialize only from its own cURL",
    )
    for name in (
        "register_incremental_price_audit_tasks.ps1",
        "unregister_incremental_price_audit_tasks.ps1",
        "status_incremental_price_audit_tasks.ps1",
    ):
        script = root / "scripts" / name
        add(f"scheduler_script_{name}", script.is_file(), required=False, detail=str(script))

    if paths.state_path.is_file():
        try:
            uri = f"file:{paths.state_path.resolve().as_posix()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True)
            try:
                quick_check = str(connection.execute("PRAGMA quick_check").fetchone()[0])
                tables = {
                    str(row[0])
                    for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            finally:
                connection.close()
            add("sqlite_quick_check", quick_check == "ok", detail=quick_check)
            add("sqlite_schema", REQUIRED_TABLES <= tables, detail="required checkpoint tables present")
        except sqlite3.Error as exc:
            add("sqlite_read", False, detail=type(exc).__name__)
    else:
        add("sqlite_state", True, required=False, detail="not created yet; first tick will initialize it")

    lock_path = paths.lock_path
    lock_age = max(0.0, time.time() - lock_path.stat().st_mtime) if lock_path.exists() else None
    add(
        "process_lock_marker",
        True,
        required=False,
        detail="absent" if lock_age is None else f"present; age_seconds={lock_age:.0f} (presence alone does not prove ownership)",
    )
    status = collect_runtime_status(business_date=business_date, runtime_root=runtime_root)
    add(
        "stale_sqlite_lease",
        not status["lease"]["stale"],
        required=False,
        detail=(
            "none"
            if not status["lease"]["stale"]
            else "expired owner marker found; the next process-locked tick may fence and recover it"
        ),
    )
    add(
        "final_output_artifact",
        not status["final"]["finalized"] or status["final"]["output_exists"],
        detail=(
            "not finalized"
            if not status["final"]["finalized"]
            else str(status["final"]["output_path"] or "finalized row has no output path")
        ),
    )
    healthy = all(check["ok"] for check in checks if check["required"])
    return {
        "business_date": business_date,
        "mode": "remote-write-enabled" if enable_remote_writes else "shadow",
        "healthy": healthy,
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "network_calls": 0,
        "scheduler_changes": 0,
        "checks": checks,
        "status": status,
        "next_actions": (
            ["run a finite shadow tick"]
            if healthy and not enable_remote_writes
            else ["obtain explicit batch authorization before using --enable-remote-writes"]
            if healthy
            else ["resolve failed required checks, then rerun doctor"]
        ),
    }
