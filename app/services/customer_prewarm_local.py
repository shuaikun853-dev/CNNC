"""Bounded local handoff for customer-prewarm links, separate from STEP1 state."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import subprocess
import re
import time
from typing import Any, Callable, Mapping, Sequence

from app.services.customer_prewarm_dispatch import (
    _read_linked_remote_work_readonly, _reconstruct_prepared_job,
    find_remote_work_for_url,
)
from app.services.customer_prewarm_cache_policy import (
    is_usable_prewarm_cache_entry,
    is_usable_prewarm_cache_hit,
)
from app.services.customer_prewarm_store import CACHE_STATUS_CACHE_HIT, CustomerPrewarmStore
from app.services.crawl_url_identity import SKU_STATUS_CONFIRMED
from app.services.incremental_audit_runtime import business_date_in_shanghai, runtime_paths
from app.services.incremental_local_fallback import execute_pinned_crawler
from app.services.incremental_local_fallback import (
    DEFAULT_CRAWLER_PYTHON, DEFAULT_CRAWLER_ROOT, MIN_EXECUTION_WINDOW_SECONDS, _child_env,
    read_crawler_output, verify_crawler_revision,
)
from app.services.daily_audit_store import LeaseUnavailable
from app.services.global_crawler_lock import global_crawler_lock
from app.services.local_crawler_capability import LocalCrawlerCapability, capability_for_url
from app.services.shared_crawl_cache import AliasConflictError, PRODUCER_CUSTOMER_PREWARM_LOCAL
from app.services.submit_reconcile_policy import submit_absence_ready
from openpyxl import Workbook


def _positive_price(value: Any) -> Decimal | None:
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return price if price.is_finite() and price > 0 else None


def _usable_hit(cache: Any, mall: str, url: str) -> Mapping[str, Any] | None:
    hit = cache.lookup_current(mall, url)
    return hit if is_usable_prewarm_cache_hit(hit) else None


def _fresh_reconcile_unknown(job: Mapping[str, Any], owning_day: str) -> str:
    """One exact read-only task query with immutable job reconstruction."""
    from app.services.customer_prewarm_batch import is_customer_prewarm_batch_job

    try:
        if is_customer_prewarm_batch_job(job):
            from app.services.batch_zhaoshang_adapter import CnncBatchZhaoshangAdapter

            adapter = CnncBatchZhaoshangAdapter(write_enabled=False)
            raw = job.get("payload_json") or "{}"
            payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
            prepared = adapter.restore_job(
                payload,
                expected_logical_job_key=str(job["logical_key"]),
                expected_payload_sha256=str(job["payload_hash"]),
            )
        else:
            from app.services.legacy_zhaoshang_adapter import CnncLegacyZhaoshangAdapter
            adapter = CnncLegacyZhaoshangAdapter()
            prepared = _reconstruct_prepared_job(adapter, owning_day, job)
        outcome = adapter.reconcile_unknown(prepared, timeout_seconds=20.0)
    except Exception:
        return "INCONCLUSIVE"
    status = str(getattr(outcome.status, "value", outcome.status))
    return "NOT_FOUND" if status == "NOT_FOUND" and not str(getattr(outcome, "diagnostic", "") or "").strip() else "FOUND" if status == "FOUND" else "INCONCLUSIVE"


def _remote_proof(
    candidate: Mapping[str, Any], prewarm_store: CustomerPrewarmStore,
    runtime_root: Path, fresh_reconcile: Callable[[Mapping[str, Any], str], str],
) -> str:
    raw_job_id = candidate.get("remote_job_id")
    if raw_job_id is None:
        return "REMOTE_CHECK_FAILED"
    link = prewarm_store.remote_job_link_for_candidate(int(candidate["id"]))
    owning_day = str((link or {}).get("business_date") or candidate.get("business_date") or "")
    if not owning_day:
        return "REMOTE_CHECK_FAILED"
    path = runtime_paths(owning_day, runtime_root).state_path
    probe = find_remote_work_for_url(
        path, str(candidate["mall"]), str(candidate["lookup_url"]),
        remote_job_id=int(raw_job_id),
    )
    if probe is None:
        return "REMOTE_CHECK_FAILED"
    if probe.get("terminal_success"):
        return "REMOTE_RESULT_WON"
    if probe.get("terminal_failed") or probe.get("terminal_no_result"):
        return "SAFE_FOR_LOCAL"
    if (probe.get("unfinished_bound") or {}).get("job", {}).get("state") == "SUBMIT_UNKNOWN":
        job = _read_linked_remote_work_readonly(
            path, job_id=int(raw_job_id), mall_key=str(candidate["mall"]), exact_url=str(candidate["lookup_url"]),
        )
        if job is None or not submit_absence_ready(job):
            return "SUBMIT_IDENTITY_UNCERTAIN"
        return "SAFE_FOR_LOCAL" if fresh_reconcile(job, owning_day) == "NOT_FOUND" else "SUBMIT_IDENTITY_UNCERTAIN"
    return "REMOTE_STILL_ACTIVE"


def _ready(capability: LocalCrawlerCapability) -> bool:
    if capability.executor_kind == "zdet":
        return DEFAULT_CRAWLER_PYTHON.is_file()
    return True


def execute_pinned_zdet_crawler(
    claims: Sequence[Mapping[str, Any]], *, runtime_root: Path,
    crawler_root: Path = DEFAULT_CRAWLER_ROOT,
    python_path: Path = DEFAULT_CRAWLER_PYTHON,
    timeout_seconds: float = 105,
) -> Mapping[int, Mapping[str, Any]]:
    """Run zdet from the same pinned release and Python as STEP1."""
    if not claims:
        return {}
    if len(claims) > 200 or any(
        capability_for_url("zdet", str(claim["exact_url"]), "prewarm") is None
        for claim in claims
    ):
        return {int(claim["id"]): {"error": "INVALID_SCOPE"} for claim in claims}
    if not Path(python_path).is_file():
        return {int(claim["id"]): {"error": "SCRIPT_MISSING"} for claim in claims}
    root = Path(runtime_root).resolve()
    try:
        with global_crawler_lock(root.parent):
            revision = verify_crawler_revision(crawler_root)
            tick = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            folder = root / "customer_prewarm_local" / "local_fallback" / re.sub(r"[^A-Za-z0-9_.-]+", "_", tick)
            folder.mkdir(parents=True, exist_ok=False)
            source = folder / "zdet_input.xlsx"
            target = folder / "zdet_output.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["URL"])
            for claim in claims:
                sheet.append([str(claim["exact_url"])])
            book.save(source)
            command = [
                str(python_path), "-m", "mall_crawler.cli", "--site", "zdet",
                "--input", str(source), "--output", str(target),
                "--run-root", str(folder / "_run"),
            ]
            try:
                completed = subprocess.run(
                    command, cwd=str(Path(crawler_root).resolve()), env=_child_env(folder),
                    check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                return {int(claim["id"]): {"error": "TEMPORARY_TIMEOUT", "retryable": True} for claim in claims}
            if not target.is_file():
                error = "RISK_STOP" if completed.returncode == 3 else f"PROCESS_FAILED: exit={completed.returncode}"
                return {int(claim["id"]): {"error": error, "retryable": False} for claim in claims}
            parsed = read_crawler_output(
                target, "zdet", [str(claim["exact_url"]) for claim in claims],
                allowed_hosts=frozenset({"b.zdet.net"}),
            )
            outcomes: dict[int, Mapping[str, Any]] = {}
            for claim in claims:
                value = dict(parsed[str(claim["exact_url"])])
                if "result" in value:
                    value["result"] = {
                        **value["result"],
                        "page_price_value": str(value["result"]["page_price_value"]),
                    }
                    value["crawler_revision"] = revision
                outcomes[int(claim["id"])] = value
            return outcomes
    except LeaseUnavailable:
        return {int(claim["id"]): {"deferred": True, "reason": "LOCK_BUSY"} for claim in claims}


def _default_execute(
    claims: Sequence[Mapping[str, Any]], runtime_root: Path, *, timeout_seconds: float = 95,
) -> Mapping[int, Mapping[str, Any]]:
    if all(str(claim["mall_key"]) == "zdet" for claim in claims):
        return execute_pinned_zdet_crawler(claims, runtime_root=runtime_root, timeout_seconds=timeout_seconds)
    return execute_pinned_crawler(
        claims,
        run_dir=runtime_root / "customer_prewarm_local",
        tick_id=datetime.now(UTC).isoformat(timespec="seconds"),
        runtime_root=runtime_root.parent,
        timeout_seconds=timeout_seconds,
    )


LOCAL_CLAIM_LEASE_SECONDS = 150
LOCAL_MAX_ATTEMPTS = 3
LOCAL_PASS_BUDGET_SECONDS = 110
LOCAL_CHILD_MAX_SECONDS = 95
LOCAL_SETTLEMENT_RESERVE_SECONDS = 10
LOCAL_REMOTE_PROOF_MAX_SECONDS = 20


@dataclass(frozen=True)
class LocalPrewarmCanaryScope:
    candidate_id: int
    mall: str
    lookup_url: str
    current_result_id: int


def _risk_error(error: str) -> bool:
    upper = error.upper()
    return any(marker in upper for marker in ("RISK", "CAPTCHA", "LOGIN", "WAF", "403", "429"))


def _retryable_error(outcome: Mapping[str, Any], error: str) -> bool:
    if _risk_error(error):
        return False
    if any(marker in error.upper() for marker in ("NETWORK", "TIMEOUT", "TEMPORARY")):
        return True
    if "retryable" in outcome:
        return outcome["retryable"] is True
    return False


def _absorb(
    prewarm_store: CustomerPrewarmStore, cache: Any, candidate: Mapping[str, Any], hit: Mapping[str, Any],
    *, maintenance_deadline: float | None = None,
) -> bool:
    if maintenance_deadline is not None and maintenance_deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
        return False
    prewarm_store.record_candidate_result(
        int(candidate["id"]), cache_status="CACHE_HIT",
        match_level=hit.get("match_level"), resolved_identity_id=hit.get("identity_id"),
    )
    if maintenance_deadline is not None and maintenance_deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
        return True
    for link in prewarm_store.links_for_candidate(int(candidate["id"])):
        if maintenance_deadline is not None and maintenance_deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
            break
        if maintenance_deadline is not None:
            references = cache.document_references(str(link["document_id"]))
            if maintenance_deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
                break
            # The public attach API preserves the first source for this exact identity.
            if any(
                reference["document_id"] == str(link["document_id"])
                and reference["mall"] == str(candidate["mall"])
                and reference["original_url"] == str(candidate["lookup_url"])
                and reference["identity_id"] == hit.get("identity_id")
                for reference in references
            ):
                continue
        cache.attach_document_reference(
            str(link["document_id"]), mall=str(candidate["mall"]),
            url=str(candidate["lookup_url"]), source=str(link.get("source") or "detail"),
        )
    return True


def _drain_unclaimed_maintenance(
    prewarm_store: CustomerPrewarmStore, shared_cache: Any,
    queued: Sequence[tuple[int, str, str, str]], deadline: float, summary: dict[str, int],
    capability_ready: Callable[[LocalCrawlerCapability], bool],
) -> None:
    for candidate_id, expected_mall, url, kind in queued:
        if deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
            break
        candidate = prewarm_store.candidate_by_id(candidate_id)
        if deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
            break
        if (candidate is None or str(candidate["mall"]) != expected_mall
                or str(candidate["lookup_url"]) != url
                or str(candidate["cache_status"]) not in {
                    "ROUTING_BLOCKED", "REMOTE_DISPATCHED", "REMOTE_REUSED", CACHE_STATUS_CACHE_HIT,
                }):
            continue
        cap = capability_for_url(expected_mall, url, "prewarm") or capability_for_url("", url, "prewarm")
        if cap is not None and cap.executor_kind == "staples":
            continue
        mall = cap.mall_key if cap is not None else expected_mall
        hit = _usable_hit(shared_cache, mall, url)
        if deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
            break
        if hit is not None:
            if _absorb(prewarm_store, shared_cache, candidate, hit, maintenance_deadline=deadline):
                summary["cache_hits"] += 1
        elif kind == "script_missing" and (cap is None or not capability_ready(cap)):
            if deadline - time.monotonic() < LOCAL_SETTLEMENT_RESERVE_SECONDS:
                break
            job = prewarm_store.mark_local_script_missing(
                mall or "unmapped", url, "production-ready local crawler unavailable",
            )
            if job["state"] == "SCRIPT_MISSING":
                summary["script_missing"] += 1


def run_local_prewarm_pass(
    prewarm_store: CustomerPrewarmStore,
    shared_cache: Any,
    *,
    runtime_root: Path,
    execute: Callable[[Sequence[Mapping[str, Any]]], Mapping[int, Mapping[str, Any]]] | None = None,
    remote_proof: Callable[[Mapping[str, Any]], str] | None = None,
    fresh_reconcile: Callable[[Mapping[str, Any], str], str] = _fresh_reconcile_unknown,
    capability_ready: Callable[[LocalCrawlerCapability], bool] = _ready,
    max_jobs: int = 10,
    canary_scope: LocalPrewarmCanaryScope | None = None,
    now: datetime | None = None,
    pass_budget_seconds: float = LOCAL_PASS_BUDGET_SECONDS,
) -> dict[str, int]:
    """Collect one bounded executor batch after two exact read-only preflights."""
    if max_jobs <= 0 or pass_budget_seconds <= 0:
        raise ValueError("max_jobs and pass_budget_seconds must be positive")
    if canary_scope is not None and max_jobs != 1:
        raise ValueError("CANARY_MAX_JOBS: exact candidate canary requires max_jobs=1")
    deadline = time.monotonic() + pass_budget_seconds
    root = Path(runtime_root).resolve()
    tick_time = (now or datetime.now(UTC)).astimezone(UTC)
    tick = tick_time.isoformat(timespec="microseconds")
    proof = remote_proof or (lambda candidate: _remote_proof(candidate, prewarm_store, root, fresh_reconcile))
    summary = {"cache_hits": 0, "claimed": 0, "success": 0, "failed": 0, "script_missing": 0, "deferred": 0}
    if canary_scope is not None:
        target = prewarm_store.candidate_by_id(canary_scope.candidate_id)
        if (target is None or int(target["id"]) != canary_scope.candidate_id
                or str(target["mall"]) != canary_scope.mall
                or str(target["lookup_url"]) != canary_scope.lookup_url
                or str(target["cache_status"]) != CACHE_STATUS_CACHE_HIT):
            raise ValueError("CANARY_SCOPE_DRIFT: candidate identity or state changed")
        current = shared_cache.lookup_current(canary_scope.mall, canary_scope.lookup_url)
        if is_usable_prewarm_cache_hit(current):
            summary["cache_hits"] = 1
            return summary
        if current is None or int(current["entry"]["id"]) != canary_scope.current_result_id:
            raise ValueError("CANARY_PLAN_DRIFT: current cache result changed")
        candidates = [target]
    else:
        prewarm_store.recover_stale_local_claims(
            tick, lease_seconds=LOCAL_CLAIM_LEASE_SECONDS, max_attempts=LOCAL_MAX_ATTEMPTS,
        )
        today_ids = prewarm_store.candidate_ids_for_business_date(business_date_in_shanghai(tick_time))
        candidates = sorted(
            prewarm_store.candidates(),
            key=lambda candidate: (int(candidate["id"]) not in today_ids, int(candidate["id"])),
        )
    seen: set[tuple[str, str]] = set()
    ready: list[tuple[dict[str, Any], Mapping[str, Any], LocalCrawlerCapability, int]] = []
    maintenance: list[tuple[int, str, str, str]] = []
    selected_kind: str | None = None
    for candidate in candidates:
        if summary["claimed"] >= max_jobs:
            break
        selection_budget = MIN_EXECUTION_WINDOW_SECONDS + LOCAL_SETTLEMENT_RESERVE_SECONDS
        if ready:
            selection_budget += LOCAL_REMOTE_PROOF_MAX_SECONDS
        if (ready or canary_scope is None) and deadline - time.monotonic() < selection_budget:
            break
        status = str(candidate["cache_status"])
        if status not in {"ROUTING_BLOCKED", "REMOTE_DISPATCHED", "REMOTE_REUSED", CACHE_STATUS_CACHE_HIT}:
            continue
        enrichment = status == CACHE_STATUS_CACHE_HIT
        url = str(candidate["lookup_url"])
        cap = capability_for_url(str(candidate["mall"]), url, "prewarm") or capability_for_url("", url, "prewarm")
        if cap is not None and cap.executor_kind == "staples":
            continue
        if ready:
            if cap is None or cap.executor_kind != selected_kind:
                continue
            if not capability_ready(cap):
                if canary_scope is None:
                    maintenance.append((int(candidate["id"]), str(candidate["mall"]), url, "script_missing"))
                break
        mall = cap.mall_key if cap is not None else str(candidate["mall"])
        hit = _usable_hit(shared_cache, mall, url)
        if hit is not None:
            if canary_scope is None:
                maintenance.append((int(candidate["id"]), str(candidate["mall"]), url, "cache"))
            else:
                summary["cache_hits"] += 1
            if ready:
                break
            if canary_scope is None and deadline - time.monotonic() < selection_budget:
                break
            continue
        if (ready or canary_scope is None) and deadline - time.monotonic() < selection_budget:
            break
        if deadline - time.monotonic() < LOCAL_REMOTE_PROOF_MAX_SECONDS + LOCAL_SETTLEMENT_RESERVE_SECONDS:
            break
        if cap is None or not capability_ready(cap):
            if canary_scope is None:
                maintenance.append((int(candidate["id"]), str(candidate["mall"]), url, "script_missing"))
            else:
                prewarm_store.mark_local_script_missing(mall or "unmapped", url, "production-ready local crawler unavailable")
                summary["script_missing"] += 1
            if ready:
                break
            continue
        key = (mall, url)
        if key in seen:
            continue
        # Later probes must not consume an already-ready batch's execution window.
        proof_budget = LOCAL_REMOTE_PROOF_MAX_SECONDS + LOCAL_SETTLEMENT_RESERVE_SECONDS
        if ready:
            proof_budget += MIN_EXECUTION_WINDOW_SECONDS
        if status not in {"ROUTING_BLOCKED", CACHE_STATUS_CACHE_HIT}:
            if deadline - time.monotonic() < proof_budget:
                break
            try:
                if proof(candidate) != "SAFE_FOR_LOCAL":
                    continue
            except Exception:
                continue
        elif enrichment and candidate.get("remote_job_id") is not None:
            if deadline - time.monotonic() < proof_budget:
                break
            try:
                if proof(candidate) not in {"SAFE_FOR_LOCAL", "REMOTE_RESULT_WON"}:
                    continue
            except Exception:
                continue
        seen.add(key)
        if deadline - time.monotonic() < selection_budget:
            break
        if canary_scope is not None:
            current_candidate = prewarm_store.candidate_by_id(canary_scope.candidate_id)
            if (current_candidate is None or str(current_candidate["mall"]) != canary_scope.mall
                    or str(current_candidate["lookup_url"]) != canary_scope.lookup_url
                    or str(current_candidate["cache_status"]) != CACHE_STATUS_CACHE_HIT):
                raise ValueError("CANARY_SCOPE_DRIFT: candidate changed before claim")
            current_hit = shared_cache.lookup_current(mall, url)
            if is_usable_prewarm_cache_hit(current_hit):
                summary["cache_hits"] += 1
                return summary
            if current_hit is None or int(current_hit["entry"]["id"]) != canary_scope.current_result_id:
                raise ValueError("CANARY_PLAN_DRIFT: current cache result changed before claim")
        reason = (
            "CACHE_ENRICHMENT"
            if enrichment
            else "ROUTING_BLOCKED"
            if status == "ROUTING_BLOCKED"
            else "REMOTE_TERMINAL"
        )
        job = prewarm_store.ensure_local_job(mall, url, reason)
        if job["state"] == "SCRIPT_MISSING":
            prewarm_store.make_local_job_available(int(job["id"]))
        claim = prewarm_store.claim_local_job(int(job["id"]), tick, max_attempts=LOCAL_MAX_ATTEMPTS)
        if claim is None:
            continue
        summary["claimed"] += 1
        hit = _usable_hit(shared_cache, mall, url)
        if hit is not None:
            prewarm_store.settle_local_job(int(job["id"]), tick, state="CACHE_HIT", result_id=int(hit["entry"]["id"]))
            _absorb(prewarm_store, shared_cache, candidate, hit)
            summary["cache_hits"] += 1
            continue
        current = prewarm_store.candidate_by_id(int(candidate["id"]))
        current_status = str((current or {}).get("cache_status") or "")
        if current_status in {"REMOTE_DISPATCHED", "REMOTE_REUSED"}:
            if deadline - time.monotonic() < proof_budget:
                safe = False
            else:
                try:
                    safe = proof(current) == "SAFE_FOR_LOCAL"
                except Exception:
                    safe = False
        elif current_status == CACHE_STATUS_CACHE_HIT:
            if current.get("remote_job_id") is None:
                safe = True
            elif deadline - time.monotonic() < proof_budget:
                safe = False
            else:
                try:
                    safe = proof(current) in {"SAFE_FOR_LOCAL", "REMOTE_RESULT_WON"}
                except Exception:
                    safe = False
        else:
            safe = current_status == "ROUTING_BLOCKED"
        if not safe or deadline - time.monotonic() < MIN_EXECUTION_WINDOW_SECONDS + LOCAL_SETTLEMENT_RESERVE_SECONDS:
            prewarm_store.defer_local_job(int(job["id"]), tick)
            summary["deferred"] += 1
            continue
        selected_kind = cap.executor_kind
        ready.append((
            {"id": int(job["id"]), "mall_key": mall, "exact_url": url},
            candidate, cap, int(claim["attempt_count"]),
        ))

    if not ready:
        _drain_unclaimed_maintenance(prewarm_store, shared_cache, maintenance, deadline, summary, capability_ready)
        return summary
    remaining = deadline - time.monotonic() - LOCAL_SETTLEMENT_RESERVE_SECONDS
    if remaining < MIN_EXECUTION_WINDOW_SECONDS:
        for claim, _candidate, _cap, _attempts in ready:
            prewarm_store.defer_local_job(int(claim["id"]), tick)
            summary["deferred"] += 1
        _drain_unclaimed_maintenance(prewarm_store, shared_cache, maintenance, deadline, summary, capability_ready)
        return summary
    claims = tuple(item[0] for item in ready)
    try:
        outcomes = (execute or (lambda batch: _default_execute(
            batch, root, timeout_seconds=min(LOCAL_CHILD_MAX_SECONDS, remaining),
        )))(claims)
    except Exception as exc:
        error = f"CRAWLER_CONFIGURATION_OR_PROCESS_ERROR:{type(exc).__name__}"
        outcomes = {int(claim["id"]): {"error": error, "retryable": isinstance(
            exc, (TimeoutError, ConnectionError, subprocess.TimeoutExpired),
        )} for claim in claims}
    batch_risk = any(
        _risk_error(str((outcomes.get(int(claim["id"])) or {}).get("error") or ""))
        for claim in claims
    )
    for claim, candidate, cap, attempts in ready:
        job_id = int(claim["id"])
        mall = str(claim["mall_key"])
        url = str(claim["exact_url"])
        outcome = outcomes.get(job_id) or {}
        if outcome.get("deferred") and not batch_risk:
            prewarm_store.defer_local_job(job_id, tick)
            summary["deferred"] += 1
            continue
        result = outcome.get("result")
        price = _positive_price(result.get("page_price_value")) if isinstance(result, Mapping) else None
        if price is not None:
            if str(result.get("page_price_status") or "") != "OK":
                prewarm_store.settle_local_job(job_id, tick, state="FAILED", error="INVALID_CRAWLER_STATUS")
                summary["failed"] += 1
                continue
            sku = str(result.get("page_sku_id") or "").strip()
            title = str(result.get("page_title") or "").strip()
            if not sku or not title:
                prewarm_store.settle_local_job(job_id, tick, state="FAILED", error="INCOMPLETE_CRAWLER_EVIDENCE")
                summary["failed"] += 1
                continue
            hit = _usable_hit(shared_cache, mall, url)
            if hit is None:
                try:
                    entry = shared_cache.record_success(
                        mall, url, original_url=str(candidate["original_url"]),
                        real_sku_id=sku, sku_status=SKU_STATUS_CONFIRMED, title=title,
                        price=price, source=f"本地兜底:{cap.site_code}",
                        producer=PRODUCER_CUSTOMER_PREWARM_LOCAL,
                        payload={"crawler_revision": str(outcome.get("crawler_revision") or ""),
                                 "site": cap.site_code},
                        preserve_current_if=is_usable_prewarm_cache_entry,
                    )
                except (ValueError, AliasConflictError):
                    prewarm_store.settle_local_job(job_id, tick, state="FAILED", error="INVALID_CRAWLER_EVIDENCE")
                    summary["failed"] += 1
                    continue
                hit = _usable_hit(shared_cache, mall, url)
            else:
                entry = hit["entry"]
            if hit is None:
                prewarm_store.settle_local_job(job_id, tick, state="FAILED", error="INCOMPLETE_CURRENT_CACHE")
                summary["failed"] += 1
                continue
            remote_won = str(entry.get("producer") or "") != PRODUCER_CUSTOMER_PREWARM_LOCAL
            prewarm_store.settle_local_job(
                job_id, tick, state="CACHE_HIT" if remote_won else "SUCCESS",
                result_id=int(entry["id"]),
                revision=None if remote_won else str(outcome.get("crawler_revision") or ""),
            )
            if hit is not None:
                _absorb(prewarm_store, shared_cache, candidate, hit)
            summary["cache_hits" if remote_won else "success"] += 1
            continue
        error = str(outcome.get("error") or ("RISK_STOP: batch stopped" if batch_risk else "PROCESS_FAILED: missing child outcome"))
        if _risk_error(error):
            state = "RISK_STOP"
        elif _retryable_error(outcome, error) or (not outcome and not batch_risk):
            state = "RETRY_WAIT" if attempts < LOCAL_MAX_ATTEMPTS else "FAILED"
        else:
            state = "FAILED"
        next_retry = None
        if state == "RETRY_WAIT":
            next_retry = (tick_time + timedelta(seconds=60 * 2 ** (attempts - 1))).isoformat(timespec="microseconds")
        prewarm_store.settle_local_job(job_id, tick, state=state, error=error, next_retry_at=next_retry)
        summary["failed"] += 1
    _drain_unclaimed_maintenance(prewarm_store, shared_cache, maintenance, deadline, summary, capability_ready)
    return summary
