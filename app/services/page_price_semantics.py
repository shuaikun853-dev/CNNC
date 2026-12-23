"""Shared business-row page-price semantics for finalize and read-only status."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Sequence

FORCE_CLOSEOUT_MISSING_PRICE_LIMIT = 30


def confirmed_crawler_unavailable(status: str, reason: str) -> bool:
    """Only authoritative crawler unavailability is a business zero price."""
    if str(status or "").strip().upper() != "NOT_FOUND":
        return False
    diagnostic = str(reason or "").upper()
    failures = (
        "RISK", "CAPTCHA", "LOGIN", "AUTH", "NETWORK", "TIMEOUT", "TEMPORARY",
        "DENIED", "FORBIDDEN", "WAF", "CHALLENGE", "ERR_", "CONNECTION",
        "验证码", "登录", "认证", "风控", "网络", "超时", "访问受限", "权限", "连接失败",
    )
    return not (
        any(marker in diagnostic for marker in failures)
        or re.search(r"(?<!\d)(?:401|403|405)(?!\d)", diagnostic)
        or re.search(
            r"(?:^|\bHTTP(?:/\d(?:\.\d)?)?(?:\s+(?:ERROR|STATUS))?\s*[:=]?\s*)"
            r"(?:407|408|429|5\d{2})(?!\d)",
            diagnostic,
        )
    )


def crawl_identity(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("vCommodityId") or row.get("documentId") or "").strip(),
        str(row.get("skuId") or "").strip(),
        str(row.get("extLink") or "").strip(),
    )


def crawl_identity_complete(row: Mapping[str, Any]) -> bool:
    """All three exact-identity components must be present to match crawl work."""
    return all(crawl_identity(row))


def valid_page_price_result(result: Mapping[str, Any]) -> bool:
    status = str(result.get("page_price_status") or "").strip()
    try:
        value = Decimal(str(result.get("page_price_value")))
    except (InvalidOperation, TypeError, ValueError):
        return False
    if not value.is_finite():
        return False
    return (status == "OK" and value > 0) or (status == "PRICE_IS_ZERO" and value == 0)


# Crawl rows in these states are still in flight / waiting for a remote task;
# mirrors the finalize readiness classification (PRIORITY_PENDING is a crawl
# state in this state machine even though the top-level status dict only
# aggregates PENDING/RETRYABLE_FAILED as "pending").
CRAWL_PENDING_STATES = frozenset({
    "PENDING",
    "PRIORITY_PENDING",
    "SUBMITTED",
    "RUNNING",
    "EXPORTED",
    "RETRYABLE_FAILED",
    "SUBMIT_UNKNOWN",
})
# Remote jobs already submitted to Zhaoshang and still awaiting execution or
# harvest.  These are the only blockers force-finalize may give up waiting on.
INFLIGHT_REMOTE_STATES = frozenset({"SUBMITTED", "RUNNING", "EXPORTED"})
UNSUBMITTED_REMOTE_STATES = frozenset({"SUBMIT_INTENT", "SUBMIT_UNKNOWN", "PRIORITY_PENDING"})
PENDING_REMOTE_STATES = frozenset({
    "SUBMIT_INTENT",
    "SUBMIT_UNKNOWN",
    "PRIORITY_PENDING",
    "SUBMITTED",
    "RUNNING",
    "EXPORTED",
})
EXPORT_NO_PRICE_TERMINAL_EVIDENCE_TYPE = "EXPORT_NO_PRICE_TERMINAL"
EXPORT_NO_PRICE_RSP_DESC = "未检索到商品价格信息"
RECOVERY_EXHAUSTED_EVIDENCE_TYPE = "REMOTE_STALL_RECOVERY_EXHAUSTED"
RECOVERY_EXHAUSTED_REMOTE_STATE = "RECOVERY_EXHAUSTED"


def _raw_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def decode_crawl_result(crawl: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Decode one crawl row's persisted result mapping, or ``None``."""
    raw_result = crawl.get("result_json")
    if isinstance(raw_result, Mapping):
        return raw_result
    try:
        result = json.loads(str(raw_result or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return result if isinstance(result, Mapping) else None


def crawl_success_has_valid_exact_price(crawl: Mapping[str, Any]) -> bool:
    """True only for a terminal SUCCESS row with a valid exact page price."""
    if _raw_text(crawl.get("state")) != "SUCCESS":
        return False
    result = decode_crawl_result(crawl)
    return result is not None and valid_page_price_result(result)


def is_local_fallback_success(crawl: Mapping[str, Any]) -> bool:
    """Return whether a crawl row has a valid, terminal local-fallback price."""
    result = decode_crawl_result(crawl) if crawl_success_has_valid_exact_price(crawl) else None
    return bool(
        result is not None
        and str(result.get("page_price_source") or "").startswith("本地兜底:")
    )


# Pre-2026-12-21 local-fallback closure was a narrow explicit business
# exception: every linked crawl had to be a valid exact SUCCESS and at least
# one had to come from the authorized local crawler.  Preserve only the
# states whose original regression contracts exercised that exception;
# never let it bypass COMPLETED/SUPERSEDED/RECOVERY_EXHAUSTED proof.
LEGACY_LOCAL_FALLBACK_CLOSURE_STATES = frozenset({
    "SUBMITTED",
    "SUBMIT_UNKNOWN",
    "MANUAL_REQUIRED",
})

# The only state whose *remote-price* all-success closure was explicitly
# authorized by the 2026-12-17 job-88 remediation.  It is not a generic
# status exclusion list: every other state, including unknown/empty states
# and missing job rows, remains blocking unless the legacy local-fallback
# evidence below applies.
GENERALIZED_CLOSURE_REMOTE_STATES = frozenset({"MANUAL_REQUIRED"})


POST_ATTEMPTED_UNSET = "unset"
POST_ATTEMPTED_BURNED = "burned"
POST_ATTEMPTED_INVALID = "invalid"


def classify_post_attempted(value: Any) -> str:
    """Classify one raw-SQLite or mapped ``post_attempted`` value exactly.

    SQLite stores canonical values as INTEGER 0/1.  ``DailyAuditStore._row``
    historically maps those to bool False/True; both canonical representations
    are accepted here.  The mapping's corrupt-value sentinel (2), truthy or
    negative integers, floats, numeric strings, arbitrary text, None and
    containers are all ``invalid``: they are never coerced with int(), bool(),
    ``or 0`` or loose equality.  Claim acquisition has an additional raw-DB
    boundary check (only ``type(raw) is int and raw == 0`` may be transitioned
    to the burned marker) because accepting a mapped False there would blur
    the two layers.
    """
    if type(value) is bool:
        return POST_ATTEMPTED_BURNED if value else POST_ATTEMPTED_UNSET
    if type(value) is int:
        if value == 0:
            return POST_ATTEMPTED_UNSET
        if value == 1:
            return POST_ATTEMPTED_BURNED
    return POST_ATTEMPTED_INVALID


def remote_post_evidence_confirmed(remote_job: Mapping[str, Any] | None) -> bool:
    """Only canonical durable POST evidence is accepted.

    SQLite stores the INTEGER NOT NULL 0/1 contract.  Raw rows expose ``1``;
    the DailyAuditStore mapping API historically exposes canonical 0/1 as
    bool False/True (pinned by existing store tests).  Both canonical forms
    are accepted here.  Truthy integers (2, -1), floats, strings and arbitrary
    booleans from corrupt/foreign mappings are not proof; malformed evidence
    simply fails closed for every caller (price gate, COMPLETED, recovery).
    """
    if not isinstance(remote_job, Mapping):
        return False
    return (
        classify_post_attempted(remote_job.get("post_attempted"))
        == POST_ATTEMPTED_BURNED
    )


def remote_job_is_closed_by_linked_success(
    crawls: Sequence[Mapping[str, Any]],
    *,
    remote_job: Mapping[str, Any] | None = None,
    remote_state: str | None = None,
) -> bool:
    """Whether one concrete remote job may stop blocking the price gate.

    This is a positive allow contract, not a status blacklist:

    * every linked crawl must exist and belong to the exact job id, be
      terminal ``SUCCESS`` and carry a valid exact page price;
    * the newly authorized remote-price closure applies only to
      ``MANUAL_REQUIRED`` with durable POST and non-empty remote identity
      evidence (the job-88 shape).  Its historical state is never rewritten;
    * the older explicit local-fallback exception remains valid only for the
      states covered by its original contracts and only when at least one
      crawl is a valid ``本地兜底:*`` success.  It does not assert that the
      remote task was reconciled or completed.

    Missing job rows, missing/empty/unknown states, orphan/cross-job links,
    empty link sets and every other state fail closed.  ``remote_state`` is
    retained only for pure legacy callers that do not have a job mapping;
    production callers pass the actual persisted ``remote_job`` mapping.
    """
    if not crawls:
        return False
    if not all(crawl_success_has_valid_exact_price(crawl) for crawl in crawls):
        return False
    if remote_job is not None:
        state = _raw_text(remote_job.get("state"))
        raw_job_id = remote_job.get("id")
        try:
            job_id = int(raw_job_id)
        except (TypeError, ValueError):
            return False
        if job_id <= 0:
            return False
        for crawl in crawls:
            raw_linked_id = crawl.get("remote_job_id")
            if raw_linked_id is None:
                return False
            try:
                linked_id = int(raw_linked_id)
            except (TypeError, ValueError):
                return False
            if linked_id != job_id:
                # Orphan/cross-job linkage is not evidence for this task.
                return False
    else:
        state = _raw_text(remote_state)
    if not state:
        return False
    if (
        state in LEGACY_LOCAL_FALLBACK_CLOSURE_STATES
        and any(is_local_fallback_success(crawl) for crawl in crawls)
    ):
        return True
    if state not in GENERALIZED_CLOSURE_REMOTE_STATES or remote_job is None:
        return False
    return bool(
        remote_post_evidence_confirmed(remote_job)
        and _raw_text(remote_job.get("remote_identity"))
    )


def remote_job_is_closed_by_local_fallback(
    crawls: Sequence[Mapping[str, Any]],
    *,
    remote_job: Mapping[str, Any] | None = None,
    remote_state: str | None = None,
) -> bool:
    """Backward-compatible name for the generalized closure predicate.

    Historically only ``本地兜底:`` successes could close a stale job.  Job 88
    (comix, 2026-12-17) proved the gap: all 16 linked crawl rows were SUCCESS
    with valid batch_sql prices after the local-fallback final remote check,
    yet the job stayed MANUAL_REQUIRED.  Existing callers (tick backlog,
    finalize, status, dashboard projection) import this name, so it delegates
    to :func:`remote_job_is_closed_by_linked_success`.
    """
    return remote_job_is_closed_by_linked_success(
        crawls, remote_job=remote_job, remote_state=remote_state
    )


def crawl_awaiting_remote(
    crawl: Mapping[str, Any],
    remote_jobs: Mapping[int, Mapping[str, Any]],
) -> bool:
    """True when this crawl row is bound to an in-flight Zhaoshang task."""
    state = _raw_text(crawl.get("state"))
    if state in INFLIGHT_REMOTE_STATES:
        return True
    if state in {"PENDING", "PRIORITY_PENDING", "RETRYABLE_FAILED"}:
        job = remote_jobs.get(int(crawl.get("remote_job_id") or 0))
        return bool(
            job is not None and _raw_text(job.get("state")) in INFLIGHT_REMOTE_STATES
        )
    return False


def valid_no_result_result(result: Mapping[str, Any]) -> bool:
    """Whether persisted NO_RESULT evidence is one of the exact terminal forms."""
    evidence_type = _raw_text(result.get("evidence_type"))
    if evidence_type == EXPORT_NO_PRICE_TERMINAL_EVIDENCE_TYPE:
        try:
            export_count = int(result.get("export_count"))
        except (TypeError, ValueError):
            return False
        export_valid = (
            _raw_text(result.get("export_rspDesc")) == EXPORT_NO_PRICE_RSP_DESC
            and export_count == 0
        )
    elif evidence_type == RECOVERY_EXHAUSTED_EVIDENCE_TYPE:
        try:
            export_count = int(result.get("export_count"))
        except (TypeError, ValueError):
            return False
        export_valid = (
            _raw_text(result.get("remote_state")) == RECOVERY_EXHAUSTED_REMOTE_STATE
            and int(result.get("recovery_attempt") or 0) == 1
            and bool(result.get("disable_confirmed"))
            and bool(result.get("enable_confirmed"))
            and bool(result.get("post_recovery_harvest_checked"))
            and export_count == 0
        )
    else:
        export_valid = evidence_type == "EXPORTED_NO_MATCHING_ROW"
    return (
        _raw_text(result.get("page_price_status")) == "NO_RESULT"
        and result.get("page_price_value") is None
        and export_valid
        and bool(_raw_text(result.get("no_result_reason")))
    )


def valid_recovery_exhausted_evidence(remote_job: Mapping[str, Any]) -> bool:
    """Accept the local give-up terminal only with its complete proof."""
    if not remote_post_evidence_confirmed(remote_job):
        return False
    if not _raw_text(remote_job.get("remote_identity")):
        return False
    if int(remote_job.get("recovery_attempts") or 0) != 1:
        return False
    try:
        evidence = json.loads(str(remote_job.get("recovery_evidence_json") or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    if not isinstance(evidence, dict):
        return False
    restart = evidence.get("restart")
    if not isinstance(restart, dict) or _raw_text(restart.get("phase")) != "ENABLE_CONFIRMED":
        return False
    disable_evidence = restart.get("disable_evidence")
    enable_evidence = restart.get("enable_evidence")
    if not (
        isinstance(disable_evidence, dict)
        and disable_evidence.get("confirmed_disabled") is True
        and isinstance(enable_evidence, dict)
        and enable_evidence.get("confirmed_enabled") is True
    ):
        return False
    from datetime import datetime

    try:
        datetime.fromisoformat(str(restart.get("recovery_at") or ""))
    except (TypeError, ValueError):
        return False
    return True


@dataclass(frozen=True)
class FinalizeCrawlClassification:
    """One required-row crawl decision shared by finalize and read-only status.

    ``counters`` lists the finalize readiness bucket names incremented by this
    decision (``crawl_pending`` plus exactly one pending sub-bucket, etc.).
    ``review_status`` is the finalize row outcome: NOT_REQUIRED / SUCCESS /
    NO_RESULT / MANUAL_REVIEW.
    """

    kind: str
    review_status: str
    selected: Mapping[str, Any] | None
    result: Mapping[str, Any] | None
    price_value: Any
    price_status: Any
    price_source: Any
    counters: tuple[str, ...]
    reason: str


def classify_finalize_crawl(
    crawl_candidates: Sequence[Mapping[str, Any]],
    *,
    required: bool,
    remote_jobs: Mapping[int, Mapping[str, Any]],
    planner_had_chance: bool = True,
) -> FinalizeCrawlClassification:
    """Classify one frozen row's crawl candidates exactly like finalize does.

    ``planner_had_chance`` only affects read-only status: before the planner
    has had a full opportunity for the target snapshot (and before freeze), a
    required row without crawl work is the transient ``crawl_planning_pending``
    bucket rather than the manual ``crawl_unplanned`` blocker.  Finalize always
    evaluates a frozen snapshot, where the planner did have its chance.
    """
    successful = [
        crawl for crawl in crawl_candidates if _raw_text(crawl.get("state")) == "SUCCESS"
    ]
    no_results = [
        crawl for crawl in crawl_candidates if _raw_text(crawl.get("state")) == "NO_RESULT"
    ]

    def _empty(kind: str, review_status: str, reason: str = "") -> FinalizeCrawlClassification:
        return FinalizeCrawlClassification(
            kind=kind,
            review_status=review_status,
            selected=None,
            result=None,
            price_value=None,
            price_status=None,
            price_source=None,
            counters=(),
            reason=reason,
        )

    if successful:
        selected = max(successful, key=lambda value: int(value["id"]))
        crawl_result = decode_crawl_result(selected)
        if crawl_result is not None and valid_page_price_result(crawl_result):
            return FinalizeCrawlClassification(
                kind="SUCCESS",
                review_status="SUCCESS",
                selected=selected,
                result=crawl_result,
                price_value=crawl_result.get("page_price_value"),
                price_status=crawl_result.get("page_price_status"),
                price_source=crawl_result.get("page_price_source"),
                counters=(),
                reason="",
            )
        if required:
            return FinalizeCrawlClassification(
                kind="INVALID_PRICE",
                review_status="MANUAL_REVIEW",
                selected=selected,
                result=crawl_result,
                price_value=None,
                price_status=None,
                price_source=None,
                counters=("crawl_invalid_price",),
                reason="crawl result has no valid exact price",
            )
        return FinalizeCrawlClassification(
            kind="NOT_REQUIRED",
            review_status="NOT_REQUIRED",
            selected=selected,
            result=crawl_result,
            price_value=None,
            price_status=None,
            price_source=None,
            counters=(),
            reason="",
        )

    if no_results:
        selected = max(no_results, key=lambda value: int(value["id"]))
        crawl_result = decode_crawl_result(selected)
        if crawl_result is not None and valid_no_result_result(crawl_result):
            return FinalizeCrawlClassification(
                kind="NO_RESULT",
                review_status="NO_RESULT",
                selected=selected,
                result=crawl_result,
                price_value=None,
                price_status="NO_RESULT",
                price_source=crawl_result.get("page_price_source") or "招商局（无采集结果）",
                counters=("crawl_no_result",),
                reason="",
            )
        if required:
            return FinalizeCrawlClassification(
                kind="INVALID_PRICE",
                review_status="MANUAL_REVIEW",
                selected=selected,
                result=crawl_result,
                price_value=None,
                price_status=None,
                price_source=None,
                counters=("crawl_invalid_price",),
                reason="crawl NO_RESULT evidence is invalid",
            )
        return FinalizeCrawlClassification(
            kind="NOT_REQUIRED",
            review_status="NOT_REQUIRED",
            selected=selected,
            result=crawl_result,
            price_value=None,
            price_status=None,
            price_source=None,
            counters=(),
            reason="",
        )

    if not required:
        return _empty("NOT_REQUIRED", "NOT_REQUIRED")

    if not crawl_candidates:
        if not planner_had_chance:
            return FinalizeCrawlClassification(
                kind="PLANNING_PENDING",
                review_status="MANUAL_REVIEW",
                selected=None,
                result=None,
                price_value=None,
                price_status=None,
                price_source=None,
                counters=("crawl_planning_pending",),
                reason="required crawl identity has no durable crawl work",
            )
        return FinalizeCrawlClassification(
            kind="UNPLANNED",
            review_status="MANUAL_REVIEW",
            selected=None,
            result=None,
            price_value=None,
            price_status=None,
            price_source=None,
            counters=("crawl_unplanned",),
            reason="required crawl identity has no durable crawl work",
        )

    selected = max(crawl_candidates, key=lambda value: int(value["id"]))
    pending_candidates = [
        crawl
        for crawl in crawl_candidates
        if _raw_text(crawl.get("state")) in CRAWL_PENDING_STATES
    ]
    if pending_candidates:
        if any(_raw_text(crawl.get("state")) == "SUBMIT_UNKNOWN" for crawl in pending_candidates):
            pending_counter = "crawl_submit_unknown"
        elif all(crawl_awaiting_remote(crawl, remote_jobs) for crawl in pending_candidates):
            pending_counter = "crawl_awaiting_remote"
        elif all(crawl.get("remote_job_id") is None for crawl in pending_candidates):
            pending_counter = "crawl_pending_waiting_submit"
        elif all(
            _raw_text(
                (remote_jobs.get(int(crawl.get("remote_job_id") or 0)) or {}).get("state")
            )
            in UNSUBMITTED_REMOTE_STATES
            for crawl in pending_candidates
        ):
            pending_counter = "crawl_pending_awaiting_priority"
        else:
            pending_counter = "crawl_pending_blocked"
        return FinalizeCrawlClassification(
            kind="PENDING",
            review_status="MANUAL_REVIEW",
            selected=selected,
            result=None,
            price_value=None,
            price_status=None,
            price_source=None,
            counters=("crawl_pending", pending_counter),
            reason=_raw_text(selected.get("error_text")),
        )

    return FinalizeCrawlClassification(
        kind="TERMINAL",
        review_status="MANUAL_REVIEW",
        selected=selected,
        result=None,
        price_value=None,
        price_status=None,
        price_source=None,
        counters=("crawl_terminal",),
        reason=_raw_text(selected.get("error_text")),
    )


@dataclass(frozen=True)
class FinalizeRemoteCounts:
    """Remote-job blocker counters for the required frozen scope."""

    remote_pending: int = 0
    remote_manual: int = 0
    remote_invalid: int = 0
    remote_awaiting_remote: int = 0
    remote_intent: int = 0
    remote_submit_unknown: int = 0
    remote_priority_pending: int = 0
    remote_incomplete_jobs: int = 0
    remote_unresolved_tasks: int = 0

    def as_counts(self) -> dict[str, int]:
        return {
            "remote_pending": self.remote_pending,
            "remote_manual": self.remote_manual,
            "remote_invalid": self.remote_invalid,
            "remote_awaiting_remote": self.remote_awaiting_remote,
            "remote_intent": self.remote_intent,
            "remote_submit_unknown": self.remote_submit_unknown,
            "remote_priority_pending": self.remote_priority_pending,
            "remote_incomplete_jobs": self.remote_incomplete_jobs,
            "remote_unresolved_tasks": self.remote_unresolved_tasks,
        }


REMOTE_JOB_OUTCOME_ACCEPTED = "accepted"


def finalize_remote_job_outcome(
    remote_job: Mapping[str, Any] | None,
    *,
    replacement_new_job_id: int | None = None,
    replacement_exists_in_run: bool | None = None,
) -> str:
    """Return the blocker bucket for one in-scope remote job (or accepted).

    Shared by finalize and read-only status so the frozen-scope remote rules
    cannot diverge.  ``replacement_exists_in_run`` lets read-only callers pass
    the result of checking the replacement id against all remote jobs without
    materialising an id->job map.
    """
    state = _raw_text((remote_job or {}).get("state"))
    if state == "COMPLETED":
        if (
            remote_job is not None
            and remote_post_evidence_confirmed(remote_job)
            and bool(_raw_text(remote_job.get("remote_identity")))
        ):
            return REMOTE_JOB_OUTCOME_ACCEPTED
        return "remote_invalid"
    if state == "RECOVERY_EXHAUSTED":
        if remote_job is not None and valid_recovery_exhausted_evidence(remote_job):
            return REMOTE_JOB_OUTCOME_ACCEPTED
        return "remote_invalid"
    if state == "SUPERSEDED":
        trusted = (
            replacement_exists_in_run
            if replacement_exists_in_run is not None
            else replacement_new_job_id is not None
        )
        return REMOTE_JOB_OUTCOME_ACCEPTED if trusted else "remote_invalid"
    if state == "SUBMIT_INTENT":
        return "remote_intent"
    if state == "SUBMIT_UNKNOWN":
        return "remote_submit_unknown"
    if state == "PRIORITY_PENDING":
        return "remote_priority_pending"
    if state in INFLIGHT_REMOTE_STATES:
        return "remote_awaiting_remote"
    if state == "MANUAL_REQUIRED":
        return "remote_manual"
    return "remote_invalid"


def classify_finalize_remote_jobs(
    relevant_job_ids: Iterable[int],
    remote_jobs: Mapping[int, Mapping[str, Any]],
    replacement_new_job_ids: Mapping[int, int],
) -> FinalizeRemoteCounts:
    """Classify remote jobs that are in scope for the frozen snapshot.

    ``relevant_job_ids`` must already be limited to jobs linked (directly or
    through a shared crawl row) to a required frozen row and not locally
    closed by :func:`remote_job_is_closed_by_linked_success`.  The acceptance
    rules mirror ``build_frozen_audit_artifact`` exactly (COMPLETED proof,
    RECOVERY_EXHAUSTED proof, SUPERSEDED lineage).
    """
    counts = {
        "remote_pending": 0,
        "remote_manual": 0,
        "remote_invalid": 0,
        "remote_awaiting_remote": 0,
        "remote_intent": 0,
        "remote_submit_unknown": 0,
        "remote_priority_pending": 0,
    }
    for job_id in relevant_job_ids:
        remote_job = remote_jobs.get(int(job_id))
        new_job_id = replacement_new_job_ids.get(int(job_id))
        outcome = finalize_remote_job_outcome(
            remote_job,
            replacement_new_job_id=new_job_id,
            replacement_exists_in_run=(
                new_job_id is not None and int(new_job_id) in remote_jobs
            ),
        )
        if outcome == REMOTE_JOB_OUTCOME_ACCEPTED:
            continue
        counts[outcome] += 1
        if outcome in {
            "remote_intent",
            "remote_submit_unknown",
            "remote_priority_pending",
            "remote_awaiting_remote",
        }:
            counts["remote_pending"] += 1
    return FinalizeRemoteCounts(
        **counts,
        remote_incomplete_jobs=counts["remote_awaiting_remote"],
        remote_unresolved_tasks=(
            counts["remote_intent"]
            + counts["remote_submit_unknown"]
            + counts["remote_priority_pending"]
            + counts["remote_manual"]
            + counts["remote_invalid"]
        ),
    )


def business_row_identity(row: Mapping[str, Any]) -> tuple[str, str]:
    """Strict final-workbook identity for one document/link business row."""
    document_id = str(
        row.get("document_id")
        or row.get("documentId")
        or row.get("vCommodityId")
        or ""
    ).strip()
    return document_id, str(row.get("original_url") or row.get("extLink") or "").strip()


def valid_projected_page_price(row: Mapping[str, Any]) -> bool:
    return valid_page_price_result(
        {
            "page_price_status": row.get("__page_price_status"),
            "page_price_value": row.get("__page_price_value"),
        }
    )


@dataclass(frozen=True)
class FinalPagePriceProjection:
    """One authoritative view of the rows a final workbook will contain."""

    frozen_missing_page_price_rows: int
    failed_customer_link_rows: int
    appended_failed_customer_link_rows: int
    overlaid_failed_customer_link_rows: int
    page_price_required_rows: int
    missing_page_price_rows: int
    failed_by_frozen_index: tuple[tuple[int, Mapping[str, Any]], ...]
    appended_failures: tuple[Mapping[str, Any], ...]


def build_final_page_price_projection(
    frozen_rows: Sequence[Mapping[str, Any]],
    failed_rows: Sequence[Mapping[str, Any]],
) -> FinalPagePriceProjection:
    """Deduplicate day-scoped failures against frozen business identities.

    A failed document/link overlays every already-existing frozen row with the
    same strict identity.  Only identities absent from the frozen artifact are
    appended.  The count is then derived from that exact projected row set,
    never by adding two independently calculated counters.
    """
    frozen_by_identity: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(frozen_rows):
        identity = business_row_identity(row)
        if all(identity):
            frozen_by_identity.setdefault(identity, []).append(index)

    unique_failures: list[Mapping[str, Any]] = []
    seen_failures: set[tuple[str, str]] = set()
    for failure in failed_rows:
        identity = business_row_identity(failure)
        if not all(identity) or identity in seen_failures:
            continue
        seen_failures.add(identity)
        unique_failures.append(failure)

    failed_by_frozen_index: list[tuple[int, Mapping[str, Any]]] = []
    appended_failures: list[Mapping[str, Any]] = []
    overlaid_identities = 0
    for failure in unique_failures:
        indices = frozen_by_identity.get(business_row_identity(failure), [])
        if indices:
            overlaid_identities += 1
            failed_by_frozen_index.extend((index, failure) for index in indices)
        else:
            appended_failures.append(failure)

    overlaid_indices = {index for index, _failure in failed_by_frozen_index}
    frozen_required = [
        index
        for index, row in enumerate(frozen_rows)
        if bool(row.get("__crawl_required", bool(str(row.get("extLink") or "").strip())))
    ]
    frozen_missing = sum(
        not valid_projected_page_price(frozen_rows[index])
        for index in frozen_required
    )
    projected_frozen_missing = sum(
        index in overlaid_indices or not valid_projected_page_price(frozen_rows[index])
        for index in frozen_required
    )
    appended_count = len(appended_failures)
    return FinalPagePriceProjection(
        frozen_missing_page_price_rows=frozen_missing,
        failed_customer_link_rows=len(unique_failures),
        appended_failed_customer_link_rows=appended_count,
        overlaid_failed_customer_link_rows=overlaid_identities,
        page_price_required_rows=len(frozen_required) + appended_count,
        missing_page_price_rows=projected_frozen_missing + appended_count,
        failed_by_frozen_index=tuple(failed_by_frozen_index),
        appended_failures=tuple(appended_failures),
    )
