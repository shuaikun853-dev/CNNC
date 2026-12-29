"""Read-only end-to-end performance projection for the Step-1 dashboard.

This is deliberately *derived* observability, not a second monitoring system:
it reads the already durable ``model_call_audit.jsonl``, the daily SQLite audit
store, the auth ledger/state and the optional SQLite runtime sidecar (written
once per tick by ``DailyAuditStore.update_daily_metrics``).  Building the view
never writes business state and never runs on the hot path of a model request.

Every metric carries the scope it was actually measured on:

* ``day``       — derived from the whole business day's durable evidence;
* ``latest_tick`` — values recorded by the most recent tick/closeout pass only;
* ``configured`` — configured product ceiling (never presented as actual);
* ``None``      — 暂无数据 / 未验证 (never rendered as a fabricated 0).

Production data and offline capacity-lab numbers are separate inputs.  This
module is only given the production runtime paths; it does not read lab JSON.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from app.services.closeout_timings import (
    closeout_history_totals,
    closeout_stored_totals_are_trusted,
    closeout_timings_path,
    load_timings,
    materialization_timings_path,
)
from app.services.incremental_audit_runtime import runtime_paths

PERFORMANCE_SCHEMA_VERSION = 1

_SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

_TERMINAL_REMOTE_STATES = frozenset({"COMPLETED", "MANUAL_REQUIRED", "SUPERSEDED"})
_REMOTE_ERROR_STATES = frozenset(
    {"SUBMIT_UNKNOWN", "MANUAL_REQUIRED", "RECOVERY_EXHAUSTED", "RECOVERY_MANUAL"}
)
# Provenance already written by the existing auth ledger
# (scripts/cnnc_auth_core.py: refresh() -> exchange browser/http;
#  publish_manual_token() -> exchange manual-portal/browser-import).
_AUTO_AUTH_EXCHANGES = frozenset({"browser", "http"})
_MANUAL_AUTH_EXCHANGES = frozenset({"manual-portal", "browser-import"})


# ---------------------------------------------------------------------------
# small numeric / time helpers
# ---------------------------------------------------------------------------


def _num(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int(value: object) -> int | None:
    number = _num(value)
    return int(number) if number is not None else None


def _round(value: float | None, digits: int = 3) -> float | None:
    return round(value, digits) if value is not None else None


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[rank]


def _latency_ms_summary(values: Sequence[float]) -> dict[str, Any]:
    """Millisecond latency summary with honest ``None`` for no samples."""
    clean = [float(value) for value in values if _num(value) is not None and float(value) >= 0]
    if not clean:
        return {
            "available": False,
            "count": 0,
            "avg_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
        }
    return {
        "available": True,
        "count": len(clean),
        "avg_ms": _round(sum(clean) / len(clean)),
        "p50_ms": _round(_percentile(clean, 0.50)),
        "p95_ms": _round(_percentile(clean, 0.95)),
        "p99_ms": _round(_percentile(clean, 0.99)),
        "max_ms": _round(max(clean)),
    }


def _parse_ts(value: object) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        return None
    return moment.astimezone(UTC)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    uri = "file:" + path.resolve().as_posix() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    connection.row_factory = sqlite3.Row
    return connection


# ---------------------------------------------------------------------------
# MODEL
# ---------------------------------------------------------------------------


def _read_model_audit(path: Path) -> tuple[list[dict[str, Any]], int, bool]:
    """Return (records, malformed_lines, file_available)."""
    if not path.is_file():
        return [], 0, False
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return [], malformed, False
    return records, malformed, True


def _effective_model_config(status_metrics: Mapping[str, Any]) -> dict[str, Any]:
    config = status_metrics.get("model_effective_config")
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            config = None
    return dict(config) if isinstance(config, Mapping) else {}


def _model_section(
    *,
    business_date: str,
    run_dir: Path,
    status_metrics: Mapping[str, Any],
) -> dict[str, Any]:
    audit_path = run_dir / "model_call_audit.jsonl"
    records, malformed, available = _read_model_audit(audit_path)
    calls = [r for r in records if str(r.get("kind") or "") == "model_call"]
    batches = [r for r in records if str(r.get("kind") or "") == "model_batch"]
    config = _effective_model_config(status_metrics)

    requests = len(calls) if available else None
    ok_count = sum(1 for r in calls if r.get("outcome") == "ok") if available else None
    failed = (
        sum(1 for r in calls if r.get("outcome") != "ok") if available else None
    )
    success_rate = (
        _round(ok_count / requests, 6) if available and requests else None
    )
    outcome_counts = Counter(str(r.get("outcome") or "unknown") for r in calls)
    rate_limited = sum(
        1
        for r in calls
        if r.get("outcome") == "rate_limited" or _int(r.get("http_status")) == 429
    ) if available else None

    latencies = [
        float(value)
        for r in calls
        if (value := _num(r.get("duration_ms"))) is not None and value >= 0
    ]
    slot_waits = [
        float(value)
        for r in calls
        if (value := _num(r.get("slot_wait_ms"))) is not None and value >= 0
    ]

    intervals: list[tuple[datetime, datetime, float]] = []
    for record in calls:
        ended = _parse_ts(record.get("ts"))
        duration_ms = _num(record.get("duration_ms"))
        if ended is None or duration_ms is None or duration_ms < 0:
            continue
        intervals.append((ended - timedelta(milliseconds=duration_ms), ended, duration_ms / 1000.0))

    avg_concurrency: float | None = None
    avg_concurrency_window: float | None = None
    peak_inflight: int | None = None
    qps: float | None = None
    qps_window: float | None = None
    window_seconds: float | None = None
    active_seconds: float | None = None
    if intervals:
        window_start = min(item[0] for item in intervals)
        window_end = max(item[1] for item in intervals)
        window_seconds = (window_end - window_start).total_seconds()
        busy = sum(item[2] for item in intervals)
        if window_seconds > 0:
            avg_concurrency_window = round(busy / window_seconds, 4)
            qps_window = round(requests / window_seconds, 4) if requests is not None else None
        # Union of intervals where at least one request is actually in flight.
        # This avoids diluting "average concurrency/QPS" with long idle gaps
        # between ticks (the whole-day window is reported separately).
        merged: list[list[datetime]] = []
        for started, ended, _duration in sorted(intervals):
            if merged and started <= merged[-1][1]:
                if ended > merged[-1][1]:
                    merged[-1][1] = ended
            else:
                merged.append([started, ended])
        active_seconds = sum(
            (item[1] - item[0]).total_seconds() for item in merged
        )
        if active_seconds > 0:
            avg_concurrency = round(busy / active_seconds, 4)
            qps = round(requests / active_seconds, 4) if requests is not None else None
        events: list[tuple[datetime, int]] = []
        for started, ended, _duration in intervals:
            events.append((started, 1))
            events.append((ended, -1))
        # Ends sort before starts at the same timestamp so touching calls are
        # never over-counted as simultaneous.
        events.sort(key=lambda item: (item[0], item[1]))
        current = 0
        peak = 0
        for _moment, delta in events:
            current += delta
            peak = max(peak, current)
        peak_inflight = peak

    batch_counts = Counter(
        str(r.get("batch_key")) for r in calls if r.get("batch_key")
    )
    retried_calls = (
        sum(count - 1 for count in batch_counts.values()) if batch_counts else None
    )
    failed_records = [r for r in calls if r.get("outcome") != "ok"]
    if not failed_records:
        timeout_count: int | None = 0 if available else None
    elif all(r.get("error_type") is not None for r in failed_records):
        timeout_count = sum(
            1
            for r in failed_records
            if "timeout" in str(r.get("error_type") or "").lower()
            or _int(r.get("http_status")) == 408
        )
    else:
        timeout_count = None

    latest_peak = _int(status_metrics.get("model_max_inflight"))
    configured = _int(config.get("effective_concurrency")) if config else None
    configured_cap = configured
    if configured_cap is None:
        configured_cap = _int(config.get("hard_ceiling")) if config else None
    provider_quota = config.get("provider_quota") if isinstance(config, Mapping) else None
    if "provider_quota" not in config:
        provider_quota = None
    concurrency = {
        "configured_cap": configured_cap,
        "configured_cap_source": "model_effective_config.effective_concurrency（产品/策略硬上限，不是服务商实际配额，也不是实际在途）",
        "local_dispatched_unsettled_peak_latest_tick": latest_peak,
        "local_dispatched_unsettled_definition": (
            "最近一次 tick 内已派发到 worker、尚未结算的批次最大数量（len(inflight) 峰值）；"
            "包含等待 gate 槽位/worker 调度的批次，是本地调度计数，不是服务商服务端并发。"
        ),
        "client_observed_http_overlap_peak_business_day": peak_inflight,
        "client_observed_http_overlap_definition": (
            "当日 model_call_audit.jsonl 每条 model_call 的 [ts-duration_ms, ts] 区间重叠最大值；"
            "这是从客户端审计日志回推的近似 HTTP 区间重叠峰值：ts 在释放槽位后写入且通常只有秒精度，"
            "并非独立起止计时器实测（不含 gate 槽位等待，也不含未完成/跨目录调用），"
            "可能低于本地派发峰值，也可能因多进程/探针记录高于单个 tick。"
        ),
        "client_observed_http_overlap_estimation": {
            "method": "interval_sweep_of_completed_log_ts_minus_duration_ms",
            "true_request_start_end_timer": False,
            "log_timestamp_resolution_note": "秒精度，位于释放槽位之后",
        },
        "client_observed_avg_inflight_active_window": avg_concurrency,
        "client_observed_avg_inflight_whole_window": avg_concurrency_window,
        "active_window_qps": qps,
        "whole_window_qps": qps_window,
        "provider_side_concurrency": None,
        "provider_side_status": "unobservable_from_client",
        "provider_side_note": "服务商真实并发/授权配额无法由本地计数证明，保持未知（None），不得展示为并发事实。",
        "note": (
            "三个不同口径：配置上限（策略/产品上限）≠ 本 tick 本地已派发未结算峰值 ≠ "
            "客户端日志估算的 HTTP 区间重叠峰值（非严格起止计时实测）；服务商侧并发不可观测。"
        ),
    }

    return {
        "available": available,
        "scope": "business_day",
        "source": str(audit_path),
        "malformed_lines": malformed,
        "requests": requests,
        "success": ok_count,
        "failed": failed,
        "success_rate": success_rate,
        "outcome_counts": dict(outcome_counts) if available else None,
        "rate_limited": rate_limited,
        "timeouts": timeout_count,
        "retried_calls": retried_calls,
        "latency_ms": _latency_ms_summary(latencies) if available else _latency_ms_summary([]),
        "slot_wait_ms": _latency_ms_summary(slot_waits) if available else _latency_ms_summary([]),
        "avg_concurrency": avg_concurrency,
        "avg_concurrency_window": avg_concurrency_window,
        "peak_inflight": peak_inflight,
        "client_observed_http_overlap_peak": peak_inflight,
        "client_observed_avg_inflight_active_window": avg_concurrency,
        "client_observed_avg_inflight_whole_window": avg_concurrency_window,
        "active_window_qps": qps,
        "whole_window_qps": qps_window,
        "qps": qps,
        "qps_window": qps_window,
        "active_seconds": _round(active_seconds),
        "active_window_seconds": _round(window_seconds),
        "batch_records": len(batches) if available else None,
        "latest_tick": {
            "scope": "latest_tick",
            "model_max_inflight": latest_peak,
            "model_batches": _int(status_metrics.get("model_batches")),
            "model_success_batches": _int(status_metrics.get("model_success_batches")),
            "model_attempts": _int(status_metrics.get("model_attempts")),
            "model_rate_limited": _int(status_metrics.get("model_rate_limited")),
            "model_settle_timeouts": _int(status_metrics.get("model_settle_timeouts")),
            "model_abandoned": _int(status_metrics.get("model_abandoned")),
            "model_late_results": _int(status_metrics.get("model_late_results")),
            "model_persist_ms": _int(status_metrics.get("model_persist_ms")),
            "model_persist_batches": _int(status_metrics.get("model_persist_batches")),
            "model_claim_ms": _int(status_metrics.get("model_claim_ms")),
            "model_complete_ms": _int(status_metrics.get("model_complete_ms")),
            "local_dispatched_unsettled_peak": latest_peak,
        },
        "concurrency": concurrency,
        "configured": {
            "scope": "configured",
            "effective_concurrency": configured,
            "hard_ceiling": _int(config.get("hard_ceiling")),
            "batch_size": _int(config.get("batch_size")),
            "provider_quota": provider_quota,
            "provider_quota_status": "declared" if provider_quota is not None else "unverified",
        },
        "quota_io": {
            "scope": "latest_process_snapshot",
            "read_failures": _int(status_metrics.get("provider_quota_read_failures")),
            "read_retries": _int(status_metrics.get("provider_quota_read_retries")),
            "write_failures": _int(status_metrics.get("provider_quota_write_failures")),
            "write_retries": _int(status_metrics.get("provider_quota_write_retries")),
            "note": "来自最近一次 tick 进程的 provider_quota_io_stats() 快照（进程累计，不能当日累计相加）；无记录时显示暂无数据。",
        },
        "note": (
            "requests/latency/concurrency/QPS 来自当日 model_call_audit.jsonl；"
            "latest_tick 是最近一次 tick/closeout 的本地计数，不能当日累计使用；"
            "configured 是产品/策略上限，不是服务商授权配额，也不是实际在途；"
            "peak_inflight/平均在途是客户端日志回推的 HTTP 区间重叠估算（ts 后置且秒精度，非独立起止计时实测），"
            "local_dispatched_unsettled_peak 是本地已派发未结算批次峰值（含 gate 等待），"
            "服务商真实并发不可观测（None）。"
        ),
    }


# ---------------------------------------------------------------------------
# DETAIL + auth
# ---------------------------------------------------------------------------


def _detail_section(
    connection: sqlite3.Connection | None, run_id: int | None
) -> dict[str, Any]:
    if connection is None or run_id is None:
        rows: list[sqlite3.Row] = []
    else:
        rows = connection.execute(
            """SELECT s.state, s.attempts, s.elapsed_seconds, s.claimed_at,
                      s.updated_at, s.error_text
                 FROM stage_work s JOIN audit_items a ON a.id = s.audit_item_id
                WHERE a.run_id=? AND s.stage='DETAIL'""",
            (run_id,),
        ).fetchall()
    states = Counter(str(row["state"]) for row in rows)
    success = states.get("SUCCESS", 0)
    terminal = states.get("TERMINAL_FAILED", 0)
    pending = sum(
        states.get(name, 0)
        for name in ("PENDING", "CLAIMED", "RETRYABLE_FAILED", "RECOVERED_PENDING_REVIEW")
    )
    attempts = sum(int(row["attempts"] or 0) for row in rows)
    finished = success + terminal
    latencies: list[float] = []
    for row in rows:
        if str(row["state"]) != "SUCCESS":
            continue
        claimed = _parse_ts(row["claimed_at"])
        updated = _parse_ts(row["updated_at"])
        if claimed is not None and updated is not None and updated >= claimed:
            latencies.append((updated - claimed).total_seconds() * 1000.0)
    return {
        "available": connection is not None,
        "scope": "business_day",
        "rows_total": len(rows),
        "requests_attempts": attempts,
        "processed": success,
        "success": success,
        "terminal_failed": terminal,
        "pending": pending,
        "success_rate": _round(success / finished, 6) if finished else None,
        "response_ms": _latency_ms_summary(latencies),
        "states": dict(states),
        "note": "请求数按持久化 attempts 求和；响应耗时用成功行 claimed_at→updated_at（含本地开销）。",
    }


def _auth_section(
    *,
    business_date: str,
    ledger_path: Path,
    state_path: Path,
) -> dict[str, Any]:
    events: Counter[str] = Counter()
    exchange_counts: Counter[str] = Counter()
    auto_recovery = 0
    manual_recovery = 0
    unknown_recovery = 0
    ledger_available = ledger_path.is_file()
    malformed = 0
    if ledger_available:
        try:
            with ledger_path.open("r", encoding="utf-8", errors="replace") as stream:
                for raw in stream:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        malformed += 1
                        continue
                    if not isinstance(record, dict):
                        continue
                    moment = _parse_ts(record.get("ts"))
                    if moment is None or moment.astimezone(_SHANGHAI).date().isoformat() != business_date:
                        continue
                    event_name = str(record.get("event") or "UNKNOWN")
                    events[event_name] += 1
                    if event_name == "CNNC_AUTH_REFRESHED":
                        # Provenance is written by the existing auth ledger:
                        # auto refresh   -> exchange in {"browser", "http"}
                        # manual relogin -> exchange in {"manual-portal", "browser-import"}
                        # historic rows without exchange stay unknown; never guessed.
                        raw_exchange = record.get("exchange")
                        exchange = str(raw_exchange).strip().lower() if raw_exchange else ""
                        if exchange:
                            exchange_counts[exchange] += 1
                        if exchange in _AUTO_AUTH_EXCHANGES:
                            auto_recovery += 1
                        elif exchange in _MANUAL_AUTH_EXCHANGES:
                            manual_recovery += 1
                        else:
                            unknown_recovery += 1
        except OSError:
            ledger_available = False
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            raw_state = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw_state, dict):
                state = {
                    key: raw_state.get(key)
                    for key in (
                        "last_status",
                        "source",
                        "obtained_at",
                        "last_refresh_at",
                        "last_failure_at",
                        "last_verify_at",
                        "failure_type",
                        "failure_count",
                    )
                    if key in raw_state
                }
        except (OSError, ValueError):
            state = {}
    refreshed = events.get("CNNC_AUTH_REFRESHED", 0)
    manual_required = events.get("SSO_LOGIN_REQUIRED", 0)
    abnormal = sum(count for name, count in events.items() if name != "CNNC_AUTH_REFRESHED")
    recovery_counts = {
        "auto": auto_recovery if ledger_available else None,
        "manual": manual_recovery if ledger_available else None,
        "unknown": unknown_recovery if ledger_available else None,
        "total": refreshed if ledger_available else None,
        "scope": "business_day",
        "classification_basis": "ledger CNNC_AUTH_REFRESHED.exchange",
    }
    return {
        "available": ledger_available or bool(state),
        "scope": "business_day",
        "ledger_events": dict(events),
        "malformed_lines": malformed,
        # Legacy field name kept for consumers; after provenance
        # classification it counts only auto-refresh publications.
        "auto_refresh_success": auto_recovery if ledger_available else None,
        "refresh_success_total": refreshed if ledger_available else None,
        "recovery_counts": recovery_counts,
        "recovery_by_exchange": dict(exchange_counts) if ledger_available else None,
        "recovery_source_map": {
            "auto": sorted(_AUTO_AUTH_EXCHANGES),
            "manual": sorted(_MANUAL_AUTH_EXCHANGES),
            "unknown": "历史事件缺少 exchange 或 exchange 不在已知集合（不猜测来源）",
        },
        "manual_login_required_events": manual_required if ledger_available else None,
        "auth_exception_events": abnormal if ledger_available else None,
        "current": state or None,
        "note": (
            "认证事件按上海业务日从脱敏 ledger 统计。恢复按 CNNC_AUTH_REFRESHED.exchange 分类："
            "browser/http=自动刷新恢复，manual-portal/browser-import=人工登录/人工导入后恢复；"
            "缺少 exchange 的历史事件计入‘来源未知’，绝不猜测；"
            "SSO_LOGIN_REQUIRED 只是需要人工登录的事件，不等于已恢复。"
            "状态来自 cnnc_auth_state.json（不含 token）。"
        ),
    }


# ---------------------------------------------------------------------------
# 招商局
# ---------------------------------------------------------------------------


def _zhaoshang_section(
    connection: sqlite3.Connection | None,
    run_id: int | None,
    status_metrics: Mapping[str, Any],
    *,
    jobs: Sequence[sqlite3.Row] | None = None,
    crawls: Sequence[sqlite3.Row] | None = None,
) -> dict[str, Any]:
    if jobs is None or crawls is None:
        loaded_jobs: list[sqlite3.Row] = []
        loaded_crawls: list[sqlite3.Row] = []
        if connection is not None and run_id is not None:
            loaded_jobs = connection.execute(
                "SELECT * FROM remote_jobs WHERE run_id=?", (run_id,)
            ).fetchall()
            loaded_crawls = connection.execute(
                "SELECT * FROM crawl_work WHERE run_id=?", (run_id,)
            ).fetchall()
        jobs = loaded_jobs if jobs is None else jobs
        crawls = loaded_crawls if crawls is None else crawls
    jobs = list(jobs)
    crawls = list(crawls)
    states = Counter(str(job["state"]) for job in jobs)
    linked = [row for row in crawls if row["remote_job_id"] is not None]
    linked_by_job: dict[int, int] = defaultdict(int)
    for row in linked:
        linked_by_job[int(row["remote_job_id"])] += 1
    task_count = len(jobs)
    avg_task_size = round(len(linked) / task_count, 3) if task_count else None
    unfinished = sum(
        1 for job in jobs if str(job["state"]) not in _TERMINAL_REMOTE_STATES
    )
    remote_errors = sum(
        1
        for job in jobs
        if str(job["state"]) in _REMOTE_ERROR_STATES
        or (job["error_text"] and str(job["state"]) != "COMPLETED")
    )
    jobs_by_id = {int(job["id"]): job for job in jobs}
    waits: list[float] = []
    unknown_submit_wait_rows = 0
    for row in linked:
        raw_pending = row["pending_since"] if "pending_since" in row.keys() else None
        pending = _parse_ts(raw_pending)
        job = jobs_by_id.get(int(row["remote_job_id"]))
        created = _parse_ts(job["created_at"]) if job is not None else None
        if pending is None or created is None or created < pending:
            # Historical rows without the pending_since anchor, or a clock
            # inversion, are unknown -- never treated as a zero-second wait.
            unknown_submit_wait_rows += 1
            continue
        waits.append((created - pending).total_seconds())
    now = datetime.now(UTC)
    pending_crawl_rows = [
        row
        for row in crawls
        if str(row["state"]) in {"PENDING", "RETRYABLE_FAILED"}
    ]
    pending_ages: list[float] = []
    pending_anchor_missing = 0
    for row in pending_crawl_rows:
        raw_pending = row["pending_since"] if "pending_since" in row.keys() else None
        pending = _parse_ts(raw_pending)
        if pending is None or pending > now:
            pending_anchor_missing += 1
            continue
        pending_ages.append((now - pending).total_seconds())
    if pending_ages:
        oldest_pending_wait = _round(max(pending_ages))
    elif not pending_crawl_rows:
        oldest_pending_wait = 0.0
    else:
        oldest_pending_wait = None
    harvest_elapsed = [
        float(job["harvest_elapsed_seconds"])
        for job in jobs
        if _num(job["harvest_elapsed_seconds"]) is not None
    ]
    harvested_jobs = sum(1 for job in jobs if int(job["harvest_attempts"] or 0) > 0)
    completed_jobs = states.get("COMPLETED", 0)
    return {
        "available": connection is not None,
        "scope": "business_day",
        "created_tasks": task_count,
        "avg_task_size": avg_task_size,
        "task_states": dict(states),
        "linked_crawl_rows": len(linked),
        "completed_tasks": completed_jobs,
        "unfinished_tasks": unfinished,
        "remote_errors": remote_errors,
        "harvest_success_rate": (
            _round(completed_jobs / harvested_jobs, 6) if harvested_jobs else None
        ),
        "harvest_elapsed_seconds": {
            "available": bool(harvest_elapsed),
            "count": len(harvest_elapsed),
            "sum": _round(sum(harvest_elapsed)) if harvest_elapsed else None,
            "avg": _round(sum(harvest_elapsed) / len(harvest_elapsed)) if harvest_elapsed else None,
            "max": _round(max(harvest_elapsed)) if harvest_elapsed else None,
        },
        "queue_wait_seconds": {
            "available": bool(waits),
            "count": len(waits),
            "avg": _round(sum(waits) / len(waits)) if waits else None,
            "p95": _round(_percentile(waits, 0.95)) if waits else None,
            "max": _round(max(waits)) if waits else None,
        },
        "eligible_to_submit_wait_seconds": {
            "scope": "business_day",
            "available": bool(waits),
            "count": len(waits),
            "avg": _round(sum(waits) / len(waits)) if waits else None,
            "p95": _round(_percentile(waits, 0.95)) if waits else None,
            "max": _round(max(waits)) if waits else None,
            # Submitted rows whose pending_since anchor or task created_at is
            # missing/unparseable (historical pending_since migration).
            "unknown_anchor_rows": unknown_submit_wait_rows,
            "note": "已提交 crawl 行：pending_since（最早可提交）→ remote_jobs.created_at（任务落盘）；含规划与显式预算延迟，旧行缺锚点时不计入且单列 unknown_anchor_rows。",
        },
        "pending_wait": {
            "scope": "live_read",
            "available": connection is not None,
            "as_of": now.isoformat(timespec="seconds"),
            "pending_rows": len(pending_crawl_rows),
            "rows_with_anchor": len(pending_ages),
            "rows_missing_anchor": pending_anchor_missing,
            "oldest_pending_wait_seconds": oldest_pending_wait,
            "note": (
                "实时只读：当前 state 为 PENDING/RETRYABLE_FAILED 的 crawl_work 行距 pending_since 的最长等待；"
                "没有 pending 行=0（真实零）；有 pending 行但全部缺锚点=None（未知）。"
            ),
        },
        "latest_tick": {
            "scope": "latest_tick",
            "peak_read_inflight": _int(status_metrics.get("harvest_read_peak_inflight")),
            "read_lanes": _int(status_metrics.get("harvest_read_lanes")),
            "read_jobs": _int(status_metrics.get("harvest_read_jobs")),
            "read_errors": _int(status_metrics.get("harvest_read_errors")),
            "read_wall_ms": _int(status_metrics.get("harvest_read_wall_ms")),
            "harvest_swept": _int(status_metrics.get("harvest_swept")),
            "harvest_batches": _int(status_metrics.get("harvest_batches")),
        },
        "note": "任务数/任务大小/状态来自当日 SQLite；排队等待=最早可提交时间到任务落盘；并发和回收耗时为最近一次 tick 的计数器；缺 pending_since 的历史行按未知处理。",
    }


# ---------------------------------------------------------------------------
# SQLite + final business view
# ---------------------------------------------------------------------------


def _read_sqlite_sidecar(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "sqlite_metrics.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stage_span_seconds(
    connection: sqlite3.Connection | None, run_id: int | None, stage: str
) -> float | None:
    if connection is None or run_id is None:
        return None
    rows = connection.execute(
        """SELECT MIN(s.updated_at) AS first_at, MAX(s.updated_at) AS last_at
             FROM stage_work s JOIN audit_items a ON a.id = s.audit_item_id
            WHERE a.run_id=? AND s.stage=? AND s.state='SUCCESS'""",
        (run_id, stage),
    ).fetchone()
    if rows is None:
        return None
    first_at = _parse_ts(rows["first_at"])
    last_at = _parse_ts(rows["last_at"])
    if first_at is None or last_at is None or last_at < first_at:
        return None
    return round((last_at - first_at).total_seconds(), 3)


def _sqlite_section(
    connection: sqlite3.Connection | None,
    run_id: int | None,
    run_dir: Path,
    status_metrics: Mapping[str, Any],
) -> dict[str, Any]:
    sidecar = _read_sqlite_sidecar(run_dir)
    model_success = None
    model_span = _stage_span_seconds(connection, run_id, "MODEL")
    if connection is not None and run_id is not None:
        row = connection.execute(
            """SELECT COUNT(*) AS n FROM stage_work s
                 JOIN audit_items a ON a.id=s.audit_item_id
                WHERE a.run_id=? AND s.stage='MODEL' AND s.state='SUCCESS'""",
            (run_id,),
        ).fetchone()
        model_success = int(row["n"]) if row is not None else None
    journal_mode = None
    if connection is not None:
        try:
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        except sqlite3.DatabaseError:
            journal_mode = None
    return {
        "available": sidecar is not None,
        "scope": "latest_command_process",
        "source": str(run_dir / "sqlite_metrics.json"),
        "journal_mode": journal_mode,
        "latest_command": sidecar,
        "note": "事务次数/提交耗时/锁等待/繁忙次数来自 DailyAuditStore 在最近一次命令内累计并写入的 sqlite_metrics.json。",
        "persistence_throughput": {
            "scope": "business_day_proxy",
            "model_success_rows": model_success,
            "model_completion_span_seconds": model_span,
            "model_rows_per_second": (
                round(model_success / model_span, 3)
                if model_success is not None and model_span and model_span > 0
                else None
            ),
            "note": "按当天 MODEL 成功行数与 updated_at 跨度推算（含模型等待时间，不是纯 SQLite 磁盘吞吐）。",
        },
        "latest_tick": {
            "scope": "latest_tick",
            "model_persist_ms": _int(status_metrics.get("model_persist_ms")),
            "model_persist_batches": _int(status_metrics.get("model_persist_batches")),
        },
    }


def _business_section(
    connection: sqlite3.Connection | None,
    run: sqlite3.Row | dict[str, Any] | None,
    status: Mapping[str, Any],
) -> dict[str, Any]:
    counts = status.get("counts") or {}
    final = status.get("final") or {}
    blockers = final.get("blocker_summary") or {}
    run_level_blockers = final.get("run_level_blocker_summary") or {}
    readiness = final.get("readiness") if isinstance(final.get("readiness"), Mapping) else {}
    scope = final.get("scope") if isinstance(final.get("scope"), Mapping) else {}
    run_span = None
    if run is not None:
        created = _parse_ts(run["created_at"])
        updated = _parse_ts(run["updated_at"])
        if created is not None and updated is not None and updated >= created:
            run_span = round((updated - created).total_seconds(), 3)
    return {
        "scope": "business_day",
        "total_products": _int(counts.get("discovered")),
        "processed": _int(counts.get("processed")),
        "detail_completed": _int((status.get("detail") or {}).get("completed")),
        "model_completed": _int((status.get("model") or {}).get("completed")),
        "backlog": _int(final.get("computed_pending")),
        "backlog_scope": dict(scope) if scope else {
            "basis": "run_level_fallback",
            "deduplicated": False,
        },
        "run_level_backlog": _int(final.get("run_level_pending")),
        "run_level_blockers": {
            key: value
            for key, value in run_level_blockers.items()
            if isinstance(value, (int, float)) and value
        }
        if run_level_blockers
        else None,
        "readiness_ready": (
            bool(readiness.get("ready")) if "ready" in readiness else None
        ),
        "blockers": {key: value for key, value in blockers.items() if isinstance(value, (int, float)) and value},
        "failed_customer_link_rows": _int(final.get("failed_customer_link_rows")),
        "missing_page_price_rows": _int(final.get("missing_page_price_rows")),
        "finalized": bool(final.get("finalized")),
        "output_exists": bool(final.get("output_exists")),
        "run_state": status.get("state"),
        "run_span_seconds": run_span,
        "stage_completion_spans_seconds": {
            "detail": _stage_span_seconds(connection, int(run["id"]) if run is not None else None, "DETAIL"),
            "model": _stage_span_seconds(connection, int(run["id"]) if run is not None else None, "MODEL"),
        },
        "unavailable": [
            "完整处理耗时（run_span_seconds 含空闲等待，仅作跨度参考）",
        ],
    }


# ---------------------------------------------------------------------------
# closeout / Excel / manifest timings (durable sidecars)
# ---------------------------------------------------------------------------


def _closeout_section(run_dir: Path) -> dict[str, Any]:
    path = closeout_timings_path(run_dir)
    document = load_timings(path)
    available = isinstance(document, Mapping)
    aggregate = document.get("aggregate") if available else None
    latest = document.get("latest") if available else None
    runs = document.get("runs") if available else None
    latest_map = latest if isinstance(latest, Mapping) else None
    aggregate_map = aggregate if isinstance(aggregate, Mapping) else None
    history = [dict(item) for item in runs if isinstance(item, Mapping)] if isinstance(runs, list) else []

    single = {
        "scope": "latest_closeout_command",
        "available": latest_map is not None,
        "started_at": latest_map.get("started_at") if latest_map else None,
        "ended_at": latest_map.get("ended_at") if latest_map else None,
        "elapsed_seconds": _num(latest_map.get("elapsed_seconds")) if latest_map else None,
        "outcome": latest_map.get("outcome") if latest_map else None,
        "passes": _int(latest_map.get("passes")) if latest_map else None,
        "materialized": bool(latest_map.get("materialized")) if latest_map else None,
        "blocked_type": latest_map.get("blocked_type") if latest_map else None,
        "wall_budget_seconds": _num(latest_map.get("wall_budget_seconds")) if latest_map else None,
        "materialization_total_ms": _num(latest_map.get("materialization_total_ms")) if latest_map else None,
    }
    history_totals = closeout_history_totals(history)
    if closeout_stored_totals_are_trusted(aggregate_map, history=history):
        stored_count = _int(aggregate_map.get("count"))
        stored_min = _num(aggregate_map.get("elapsed_seconds_min"))
        daily = {
            "scope": "business_day",
            "available": True,
            "count": stored_count,
            "elapsed_seconds": _num(aggregate_map.get("elapsed_seconds_total")),
            "avg_seconds": _num(aggregate_map.get("elapsed_seconds_avg")),
            "max_seconds": _num(aggregate_map.get("elapsed_seconds_max")),
            "min_seconds": stored_min if stored_min is not None else history_totals["min"],
            "passes": _int(aggregate_map.get("passes_total")),
            "materialized_count": _int(aggregate_map.get("materialized_count")),
            "first_started_at": aggregate_map.get("first_started_at"),
            "last_ended_at": aggregate_map.get("last_ended_at"),
            "count_source": "stored_totals",
            "retained_history_count": history_totals["count"],
            # Retained runs are capped at 24; any count above that comes from
            # the stored cumulative aggregate, not from the retained list.
            "trimmed_history_count": max(0, int(stored_count or 0) - history_totals["count"]),
        }
    elif history_totals["count"]:
        # Stored aggregate missing/zero/corrupt but runs survived: rebuild the
        # daily cumulative from every retained command rather than displaying
        # only the latest one or a zero aggregate.
        count = history_totals["count"]
        total = float(history_totals["total"])
        daily = {
            "scope": "business_day",
            "available": True,
            "count": count,
            "elapsed_seconds": _round(total, 3),
            "avg_seconds": _round(total / count, 3) if count else None,
            "max_seconds": history_totals["max"],
            "min_seconds": history_totals["min"],
            "passes": history_totals["passes"],
            "materialized_count": history_totals["materialized"],
            "first_started_at": history_totals["first_started"],
            "last_ended_at": history_totals["last_ended"],
            "count_source": "retained_history",
            "retained_history_count": count,
            "trimmed_history_count": 0,
        }
    else:
        daily = {
            "scope": "business_day",
            "available": False,
            "count": None,
            "elapsed_seconds": None,
            "avg_seconds": None,
            "max_seconds": None,
            "min_seconds": None,
            "passes": None,
            "materialized_count": None,
            "first_started_at": None,
            "last_ended_at": None,
            "count_source": None,
            "retained_history_count": None,
            "trimmed_history_count": None,
        }
    return {
        "available": available,
        "present": path.is_file(),
        "scope": "latest_closeout_command + business_day",
        "source": str(path),
        "single": single,
        "daily": daily,
        "history": history[-5:],
        "note": (
            "单次收口=最近一次 closeout 命令的完整墙钟（所有 pass、等待与最终物化）；"
            "当日累计=当日全部已落盘 closeout 命令耗时之和（closeout_timings.json 的持久累计，不是最近一次）。"
            "daily.count_source 说明累计次数来自持久 totals（可含已被 24 条历史上限截断的更早命令，"
            "trimmed_history_count）还是由保留历史重建（retained_history）；"
            "文件缺失或损坏=未知（None），不是 0；每个命令只写一次 sidecar，不逐行写库。"
        ),
    }


def _materialization_latest_view(record: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        return {
            "scope": "latest_materialization_attempt",
            "available": False,
            "outcome": None,
            "reused": None,
            "started_at": None,
            "ended_at": None,
            "total_ms": None,
            "input_prepare_ms": None,
            "excel_generate_ms": None,
            "excel_save_publish_ms": None,
            "manifest_generate_validate_ms": None,
            "unaccounted_ms": None,
            "breakdown": {},
            "row_count": None,
            "output_name": None,
            "error_type": None,
        }
    breakdown = record.get("breakdown")
    return {
        "scope": "latest_materialization_attempt",
        "available": True,
        "outcome": record.get("outcome"),
        "reused": bool(record.get("reused")) if "reused" in record else None,
        "recovered_sidecar": bool(record.get("recovered_sidecar")),
        "started_at": record.get("started_at"),
        "ended_at": record.get("ended_at"),
        "total_ms": _num(record.get("total_ms")),
        "input_prepare_ms": _num(record.get("input_prepare_ms")),
        "excel_generate_ms": _num(record.get("excel_generate_ms")),
        "excel_save_publish_ms": _num(record.get("excel_save_publish_ms")),
        "manifest_generate_validate_ms": _num(record.get("manifest_generate_validate_ms")),
        "unaccounted_ms": _num(record.get("unaccounted_ms")),
        "breakdown": {
            str(key): value
            for key, value in (breakdown.items() if isinstance(breakdown, Mapping) else [])
            if _num(value) is not None
        },
        "row_count": _int(record.get("row_count")),
        "output_name": record.get("output_name"),
        "error_type": record.get("error_type"),
    }


def _materialization_section(run_dir: Path) -> dict[str, Any]:
    path = materialization_timings_path(run_dir)
    document = load_timings(path)
    available = isinstance(document, Mapping)
    latest = document.get("latest") if available else None
    aggregate = document.get("aggregate") if available else None
    aggregate_map = aggregate if isinstance(aggregate, Mapping) else None
    stage_names = (
        ("total_ms", "total_ms"),
        ("input_prepare_ms", "input_prepare_ms"),
        ("excel_generate_ms", "excel_generate_ms"),
        ("excel_save_publish_ms", "excel_save_publish_ms"),
        ("manifest_generate_validate_ms", "manifest_generate_validate_ms"),
    )
    stages: dict[str, dict[str, Any]] = {}
    raw_stages = aggregate_map.get("stages") if aggregate_map else None
    for key, _label in stage_names:
        item = raw_stages.get(key) if isinstance(raw_stages, Mapping) else None
        item = item if isinstance(item, Mapping) else {}
        stages[key] = {
            "count": _int(item.get("count")),
            "sum_ms": _num(item.get("sum_ms")),
            "avg_ms": _num(item.get("avg_ms")),
            "max_ms": _num(item.get("max_ms")),
        }
    day = {
        "scope": "business_day",
        "available": aggregate_map is not None,
        "count": _int(aggregate_map.get("count")) if aggregate_map else None,
        "published_count": _int(aggregate_map.get("published_count")) if aggregate_map else None,
        "reused_count": _int(aggregate_map.get("reused_count")) if aggregate_map else None,
        "failed_count": _int(aggregate_map.get("failed_count")) if aggregate_map else None,
        "stages": stages,
        "first_started_at": aggregate_map.get("first_started_at") if aggregate_map else None,
        "last_ended_at": aggregate_map.get("last_ended_at") if aggregate_map else None,
    }
    return {
        "available": available,
        "present": path.is_file(),
        "scope": "latest_materialization_attempt + business_day",
        "source": str(path),
        "latest": _materialization_latest_view(latest if isinstance(latest, Mapping) else None),
        "day": day,
        "note": (
            "Excel 生成=writer 生成并写入临时工作簿；Excel 保存/发布=嵌入 input manifest 哈希 + 原子替换到最终路径 + 工作簿 SHA-256；"
            "清单生成+校验=回读工作簿校验 + 生成清单 payload + 原子写 manifest。"
            "复用时不会重新生成/保存 Excel，对应阶段为 None（未知/未执行），不是 0；最近一次失败也会计入当日尝试，但只有发布成功才有 Excel。"
            "一个物化尝试只写一次 materialization_timings.json，不增加逐行写库。"
        ),
    }


# ---------------------------------------------------------------------------
# submit / aggregation waits (P1 durable tick counters + read-only DB fallback)
# ---------------------------------------------------------------------------


def _tick_metric_int(metrics: Mapping[str, Any], key: str) -> int | None:
    if key not in metrics:
        return None
    value = metrics.get(key)
    if isinstance(value, bool):
        return None
    return _int(value)


def _tick_metric_num(metrics: Mapping[str, Any], key: str) -> float | None:
    if key not in metrics:
        return None
    value = metrics.get(key)
    if isinstance(value, bool):
        return None
    return _num(value)


def _wait_metric(
    metrics: Mapping[str, Any], rows_key: str, sum_key: str, max_key: str
) -> dict[str, Any]:
    keys_present = any(key in metrics for key in (rows_key, sum_key, max_key))
    if not keys_present:
        return {
            "available": False,
            "rows": None,
            "sum_ms": None,
            "avg_ms": None,
            "max_ms": None,
            "scope": "latest_tick",
        }
    rows = _tick_metric_int(metrics, rows_key)
    total = _tick_metric_num(metrics, sum_key)
    maximum = _tick_metric_num(metrics, max_key)
    return {
        "available": True,
        "rows": rows,
        "sum_ms": _round(total, 3) if total is not None else None,
        "avg_ms": _round(total / rows, 3) if total is not None and rows else None,
        "max_ms": _round(maximum, 3) if maximum is not None else None,
        "scope": "latest_tick",
    }


_SUBMIT_FLUSH_REASON_LABELS = {
    "same_tick": "同 tick 立即提交（新策略）",
    "historical_pending": "历史 pending 首次冲刷",
    "age_unknown": "缺 pending_since 锚点，立即提交",
    "batch_target": "旧聚合策略：达到批量目标",
    "low_flow": "旧聚合策略：低流量立即提交",
    "near_cutoff": "旧聚合策略：临近截止",
    "max_wait": "旧聚合策略：达到最大等待",
    "disabled": "未启用聚合（立即提交）",
}


def _delayed_submit_view(metrics: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "crawl_submit_deferred_members",
        "crawl_submit_deferred_passes",
        "crawl_submit_deferred_budget_members",
        "crawl_submit_deferred_budget_passes",
        "crawl_submit_deferred_budget_intents",
        "crawl_submit_flush_events",
        "crawl_submit_flush_reason_same_tick",
    )
    if not any(key in metrics for key in keys):
        return {
            "available": False,
            "scope": "latest_tick",
            "code": None,
            "reasons": [],
            "text": "暂无数据：旧数据没有提交延迟/聚合等待计数（不能把缺失当作 0）。",
        }
    deferred_members = _tick_metric_int(metrics, "crawl_submit_deferred_members")
    deferred_passes = _tick_metric_int(metrics, "crawl_submit_deferred_passes")
    pending_peak = _tick_metric_int(metrics, "crawl_submit_pending_peak")
    deferred_oldest = _tick_metric_num(metrics, "crawl_submit_deferred_oldest_age_seconds")
    budget_members = _tick_metric_int(metrics, "crawl_submit_deferred_budget_members")
    budget_passes = _tick_metric_int(metrics, "crawl_submit_deferred_budget_passes")
    budget_intents = _tick_metric_int(metrics, "crawl_submit_deferred_budget_intents")
    budget_events = _tick_metric_int(metrics, "crawl_submit_defer_reason_budget_insufficient")
    wait_rows = _tick_metric_int(metrics, "crawl_submit_wait_rows")
    reasons: list[dict[str, Any]] = []
    if budget_members and budget_members > 0:
        reasons.append(
            {
                "code": "budget_insufficient",
                "count": budget_members,
                "text": f"运行预算不足：{budget_members} 条待提交未派发"
                + (f"（{budget_passes} 次预算停止，{budget_intents} 个 SUBMIT_INTENT 残留）" if budget_passes else ""),
            }
        )
    elif (budget_passes or 0) > 0 or (budget_intents or 0) > 0 or (budget_events or 0) > 0:
        reasons.append(
            {
                "code": "budget_insufficient",
                "count": budget_members if budget_members is not None else 0,
                "text": f"运行预算不足停止提交（{budget_passes or 0} 次；{budget_intents or 0} 个 SUBMIT_INTENT 残留）",
            }
        )
    if deferred_members and deferred_members > 0:
        detail = f"{deferred_members} 条待提交因聚合策略跨 tick 保持（{deferred_passes or 0} 轮"
        if pending_peak is not None:
            detail += f"，峰值 {pending_peak} 条"
        if deferred_oldest is not None:
            detail += f"，最老 {deferred_oldest} 秒"
        detail += "）"
        reasons.append({"code": "aggregation_policy_hold", "count": deferred_members, "text": detail})
    if reasons:
        return {
            "available": True,
            "scope": "latest_tick",
            "code": reasons[0]["code"],
            "reasons": reasons,
            "text": "最近一次 tick 延迟提交原因：" + "；".join(item["text"] for item in reasons) + "。",
        }
    flush_events = _tick_metric_int(metrics, "crawl_submit_flush_events")
    if wait_rows and wait_rows > 0:
        return {
            "available": True,
            "scope": "latest_tick",
            "code": "none",
            "reasons": [],
            "text": (
                f"最近一次 tick 未因聚合策略或预算不足延迟提交；{wait_rows} 条已提交项仍等待来自规划/正常调度的耗时"
                "（见资格→提交等待），不是跨 tick 聚合保持。"
            ),
        }
    if (deferred_members is not None and deferred_members == 0) or (flush_events or 0) > 0:
        return {
            "available": True,
            "scope": "latest_tick",
            "code": "none",
            "reasons": [],
            "text": "最近一次 tick 的计数显示未因聚合策略或预算不足延迟提交（延迟成员=0，为真实零）。",
        }
    return {
        "available": True,
        "scope": "latest_tick",
        "code": "none_or_idle",
        "reasons": [],
        "text": "最近一次 tick 的提交计数为 0（可能该 tick 未进入提交阶段）；没有观察到延迟提交。",
    }


def _wait_section(
    status_metrics: Mapping[str, Any],
    zhaoshang: Mapping[str, Any],
) -> dict[str, Any]:
    active_aggregation = _wait_metric(
        status_metrics,
        "crawl_submit_active_aggregation_wait_rows",
        "crawl_submit_active_aggregation_wait_sum_ms",
        "crawl_submit_active_aggregation_wait_max_ms",
    )
    eligible_to_submit = _wait_metric(
        status_metrics,
        "crawl_submit_wait_rows",
        "crawl_submit_wait_sum_ms",
        "crawl_submit_wait_max_ms",
    )
    oldest_tick = _tick_metric_num(status_metrics, "crawl_submit_oldest_pending_age_seconds")
    deferred_oldest = _tick_metric_num(status_metrics, "crawl_submit_deferred_oldest_age_seconds")
    deferred = {
        "members": _tick_metric_int(status_metrics, "crawl_submit_deferred_members"),
        "passes": _tick_metric_int(status_metrics, "crawl_submit_deferred_passes"),
        "pending_peak": _tick_metric_int(status_metrics, "crawl_submit_pending_peak"),
        "oldest_age_seconds": deferred_oldest,
        "budget_members": _tick_metric_int(status_metrics, "crawl_submit_deferred_budget_members"),
        "budget_passes": _tick_metric_int(status_metrics, "crawl_submit_deferred_budget_passes"),
        "budget_intents": _tick_metric_int(status_metrics, "crawl_submit_deferred_budget_intents"),
        "budget_events": _tick_metric_int(
            status_metrics, "crawl_submit_defer_reason_budget_insufficient"
        ),
    }
    flush_reasons = {
        key[len("crawl_submit_flush_reason_"):]: value
        for key, value in status_metrics.items()
        if key.startswith("crawl_submit_flush_reason_")
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    }
    flush_reasons = {key: int(value) for key, value in flush_reasons.items() if value}
    budget_stop_stages = {
        key[len("crawl_submit_budget_stop_"):]: int(value)
        for key, value in status_metrics.items()
        if key.startswith("crawl_submit_budget_stop_")
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value
    }
    tick_available = any(
        value is not None
        for value in (
            active_aggregation["rows"],
            eligible_to_submit["rows"],
            oldest_tick,
            deferred["members"],
            deferred["pending_peak"],
            _tick_metric_int(status_metrics, "crawl_submit_flush_events"),
        )
    )
    delayed = _delayed_submit_view(status_metrics)
    day_wait = dict(zhaoshang.get("eligible_to_submit_wait_seconds") or {})
    pending_wait = dict(zhaoshang.get("pending_wait") or {})
    flush_reason_detail = [
        {
            "code": code,
            "count": count,
            "label": _SUBMIT_FLUSH_REASON_LABELS.get(code, code),
        }
        for code, count in sorted(flush_reasons.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {
        "available": tick_available or bool(day_wait.get("available")) or bool(pending_wait.get("pending_rows")),
        "scope": "latest_tick + business_day + live_read",
        "source": "status.metrics 的 crawl_submit_* 计数（最近一次 tick）与只读 SQLite 的 pending_since/create_at",
        "latest_tick": {
            "scope": "latest_tick",
            "available": tick_available,
            "active_aggregation_wait": {
                **active_aggregation,
                "note": "活跃聚合等待=由跨 tick 聚合保持策略额外造成的等待；生产同 tick 策略真实为 0（计数存在时）；旧数据缺字段=未知（None）。",
            },
            "eligible_to_submit_wait": {
                **eligible_to_submit,
                "note": "最近一次 tick 实际提交项的 pending_since→flush 决策等待（毫秒）；含规划与显式预算延迟，不是跨 tick 聚合等待。",
            },
            "oldest_pending_age_seconds": oldest_tick,
            "deferred": deferred,
            "flush_events": _tick_metric_int(status_metrics, "crawl_submit_flush_events"),
            "flushed_members": _tick_metric_int(status_metrics, "crawl_submit_flushed_members"),
            "historical_members": _tick_metric_int(status_metrics, "crawl_submit_historical_members"),
            "orphan_pending": _tick_metric_int(status_metrics, "crawl_submit_orphan_pending"),
            "flush_reasons": flush_reasons if flush_reasons else None,
            "flush_reason_detail": flush_reason_detail or None,
            "budget_stop_stages": budget_stop_stages or None,
        },
        "delayed_submit": delayed,
        "day_from_db": {
            "scope": "business_day_submitted + live_pending",
            "eligible_to_submit_wait_seconds": day_wait or {
                "available": False,
                "count": None,
                "avg": None,
                "p95": None,
                "max": None,
                "unknown_anchor_rows": None,
            },
            "oldest_pending_wait_seconds": pending_wait.get("oldest_pending_wait_seconds"),
            "pending_rows": pending_wait.get("pending_rows"),
            "pending_rows_with_anchor": pending_wait.get("rows_with_anchor"),
            "pending_rows_missing_anchor": pending_wait.get("rows_missing_anchor"),
            "pending_scope": "live_read",
            "pending_note": pending_wait.get("note"),
        },
        "note": (
            "等待口径分离：活跃聚合等待（跨 tick 策略保持，同 tick 策略为 0）≠ 资格→提交等待（pending_since→flush，含规划/预算）"
            "≠ 最老 pending 等待（最近 tick 结束值或实时库）。最近 tick 字段来自 status.metrics 且每次 tick 覆盖，不是当日累计；"
            "旧记录缺少这些键=未知（None），新记录初始化为 0 才是真实零。"
        ),
    }


# ---------------------------------------------------------------------------
# manual blockers grouped by type/reason + direct no-Excel cause
# ---------------------------------------------------------------------------


def _clean_text(value: object) -> str:
    return " ".join(str(value or "").split())


def _classify_crawl_blocker_reason(row: Mapping[str, Any]) -> tuple[str, str]:
    state = str(row.get("state") or "")
    text = _clean_text(row.get("error_text")).lower()
    if "crawler task failed before an exact sql result was found" in text:
        return "REMOTE_TASK_NO_SQL_RESULT", "远端任务已结束但未找到精确 SQL 结果（无价格行）"
    if "页面缺少商品编号节点" in text or (
        "local fallback" in text and "unknown" in text
    ):
        return "LOCAL_FALLBACK_UNKNOWN", "本地兜底 UNKNOWN（页面缺商品编号节点，无法确认状态/缺价）"
    if "page price" in text or "price" in text and "missing" in text:
        return "PAGE_PRICE_MISSING", "采集已完成但页面价格缺失/无效"
    if not text:
        if state == "TERMINAL_FAILED":
            return "CRAWL_TERMINAL_NO_ERROR", "采集终态失败（无错误文本）"
        return "CRAWL_MANUAL_NO_ERROR", "采集需人工（无错误文本）"
    return "CRAWL_MANUAL_OTHER", "其他采集终态失败/需人工（详见任务诊断）"


def _classify_remote_manual_reason(row: Mapping[str, Any]) -> tuple[str, str]:
    text = _clean_text(row.get("error_text")).lower()
    if "not highest priority" in text:
        return "REMOTE_PRIORITY_NOT_HIGHEST", "远端任务曾标记非最高优先级"
    if not text:
        return "REMOTE_MANUAL_NO_ERROR", "远端任务需人工（无错误文本）"
    return "REMOTE_MANUAL_OTHER", "其他远端任务需人工（详见任务诊断）"


_MANUAL_SCOPE_LABELS = {
    "frozen_snapshot": "冻结快照内（计入权威收口阻塞）",
    "deduplicated_overlap": "与采集阻塞重叠（同一任务只计一次）",
    "excluded_stale_closed": "已按全成功采集关闭（新口径不再阻断，不计入收口）",
    "excluded_out_of_scope": "仅运行级/预爬残留（不在冻结快照范围，不计入收口）",
    "run_level_only": "仅运行级（旧状态无快照范围）",
    "run_level_unattributed": "仅运行级（无法逐项归属权威计数）",
}


def _manual_blockers_section(
    status: Mapping[str, Any],
    *,
    jobs: Sequence[Mapping[str, Any]],
    crawls: Sequence[Mapping[str, Any]],
    db_available: bool,
) -> dict[str, Any]:
    from app.services.page_price_semantics import remote_job_is_closed_by_local_fallback

    final = status.get("final") if isinstance(status.get("final"), Mapping) else {}
    blocker_summary = final.get("blocker_summary") if isinstance(final.get("blocker_summary"), Mapping) else {}
    run_level_summary = (
        final.get("run_level_blocker_summary")
        if isinstance(final.get("run_level_blocker_summary"), Mapping)
        else {}
    )
    readiness = final.get("readiness") if isinstance(final.get("readiness"), Mapping) else {}
    scope = final.get("scope") if isinstance(final.get("scope"), Mapping) else {}
    direct_reasons = [
        item for item in (final.get("direct_reasons") or []) if isinstance(item, Mapping)
    ]
    overlap = final.get("overlap") if isinstance(final.get("overlap"), Mapping) else {}
    scope_basis = str(scope.get("basis") or "")
    scoped_known = bool(scope) and scope_basis != "run_level_fallback"
    # sqlite3.Row is index-only; the shared classification helpers use mapping
    # access.  Convert once (already-loaded rows, no extra query).
    job_items: list[dict[str, Any]] = [dict(row) for row in jobs]
    crawl_items: list[dict[str, Any]] = [dict(row) for row in crawls]
    raw_attribution = final.get("blocker_attribution")
    attribution = raw_attribution if isinstance(raw_attribution, Mapping) else None
    attribution_jobs: dict[int, Mapping[str, Any]] = {}
    if attribution is not None:
        for entry in attribution.get("jobs") or []:
            if not isinstance(entry, Mapping):
                continue
            try:
                attribution_jobs[int(entry["job_id"])] = entry
            except (KeyError, TypeError, ValueError):
                continue
    authoritative_manual = (
        attribution.get("manual") if isinstance(attribution, Mapping) else None
    )
    if not isinstance(authoritative_manual, Mapping):
        authoritative_manual = {}

    scoped_crawl: int | None = None
    scoped_remote: int | None = None
    # blocker_summary is the de-duplicated attribution that sums to
    # final.pending (overlap remote job is attributed once, under crawl).
    # readiness is the raw component view (it still counts the overlapping
    # remote job), so use it only as a fallback and expose it separately.
    if scoped_known and "crawl_manual" in blocker_summary:
        scoped_crawl = _int(blocker_summary.get("crawl_manual"))
    elif "crawl_terminal" in readiness:
        scoped_crawl = _int(readiness.get("crawl_terminal"))
    if scoped_known and "remote_manual" in blocker_summary:
        scoped_remote = _int(blocker_summary.get("remote_manual"))
    elif "remote_manual" in readiness:
        scoped_remote = _int(readiness.get("remote_manual"))
    readiness_remote_manual = _int(readiness.get("remote_manual"))
    readiness_crawl_terminal = _int(readiness.get("crawl_terminal"))
    scoped_manual_total: int | None = None
    if attribution is not None:
        scoped_manual_total = _int(authoritative_manual.get("blocker_units"))
    elif scoped_crawl is not None or scoped_remote is not None:
        scoped_manual_total = int(scoped_crawl or 0) + int(scoped_remote or 0)

    run_crawl: int | None = None
    run_remote: int | None = None
    if run_level_summary:
        run_crawl = _int(run_level_summary.get("crawl_manual"))
        run_remote = _int(run_level_summary.get("remote_manual"))
    elif not scoped_known and blocker_summary:
        run_crawl = _int(blocker_summary.get("crawl_manual"))
        run_remote = _int(blocker_summary.get("remote_manual"))
    run_level_manual_total: int | None = None
    if run_crawl is not None or run_remote is not None:
        run_level_manual_total = int(run_crawl or 0) + int(run_remote or 0)

    groups: list[dict[str, Any]] = []
    crawl_blockers = [
        row
        for row in crawl_items
        if str(row.get("state") or "") in {"TERMINAL_FAILED", "MANUAL_REQUIRED"}
    ]
    if db_available and crawl_blockers:
        by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        if attribution is not None:
            # Only the crawl rows actually selected by the authoritative frozen
            # row attribution are scoped manual terminal blockers.  Counting
            # all terminal crawls in the run and comparing cardinalities was
            # the same identity/count confusion as B1.
            crawls_by_id = {int(row["id"]): row for row in crawl_items if row.get("id") is not None}
            for contribution in attribution.get("terminal_crawl_contributions") or []:
                if not isinstance(contribution, Mapping):
                    continue
                try:
                    crawl_id = int(contribution["crawl_id"])
                    business_rows = int(contribution.get("business_rows") or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                if business_rows <= 0:
                    continue
                row = crawls_by_id.get(crawl_id)
                if row is None:
                    row = {"id": crawl_id, "state": "UNKNOWN", "mall_key": ""}
                    reason_code, label = "CRAWL_ATTRIBUTION_MISSING", "冻结采集归因缺少 crawl 行"
                else:
                    reason_code, label = _classify_crawl_blocker_reason(row)
                state = str(row.get("state") or "UNKNOWN")
                key = (state, reason_code, "frozen_snapshot")
                group = by_key.setdefault(
                    key,
                    {
                        "type": "crawl",
                        "state": state,
                        "reason_code": reason_code,
                        "label": label,
                        "count": 0,
                        "crawl_ids": [],
                        "malls": Counter(),
                        "scope": "frozen_snapshot",
                        "scope_label": _MANUAL_SCOPE_LABELS["frozen_snapshot"],
                        "counted_in_scoped_total": True,
                        "source": "status.final.blocker_attribution",
                    },
                )
                group["count"] += business_rows
                group["crawl_ids"].append(crawl_id)
                group["malls"][str(row.get("mall_key") or "未知")] += business_rows
        else:
            # Old persisted status has no identity attribution.  Keep the
            # human-visible crawl rows as evidence, but never upgrade a count
            # coincidence into a frozen-scope claim.
            legacy_scope = "run_level_only" if not scoped_known else "run_level_unattributed"
            for row in crawl_blockers:
                reason_code, label = _classify_crawl_blocker_reason(row)
                state = str(row.get("state") or "UNKNOWN")
                key = (state, reason_code, legacy_scope)
                group = by_key.setdefault(
                    key,
                    {
                        "type": "crawl",
                        "state": state,
                        "reason_code": reason_code,
                        "label": label,
                        "count": 0,
                        "crawl_ids": [],
                        "malls": Counter(),
                        "scope": legacy_scope,
                        "scope_label": _MANUAL_SCOPE_LABELS.get(legacy_scope, legacy_scope),
                        "counted_in_scoped_total": False,
                        "source": "sqlite:crawl_work (legacy unattributed)",
                    },
                )
                group["count"] += 1
                group["crawl_ids"].append(int(row["id"]))
                group["malls"][str(row.get("mall_key") or "未知")] += 1
        for group in by_key.values():
            group["malls"] = dict(group["malls"])
            group["crawl_ids"] = sorted(set(group["crawl_ids"]))
            groups.append(group)

    remote_manual_jobs = [
        job for job in job_items if str(job.get("state") or "") == "MANUAL_REQUIRED"
    ]
    if db_available and remote_manual_jobs:
        crawls_by_job: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
        for row in crawl_items:
            if row.get("remote_job_id") is not None:
                crawls_by_job[int(row["remote_job_id"])].append(row)
        by_remote_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        for job in remote_manual_jobs:
            job_id = int(job["id"])
            linked = crawls_by_job.get(job_id, [])
            deduplicated_into: str | None = None
            deduplicated_buckets: list[str] = []
            affected_rows: int | None = None
            blocked_rows: int | None = None
            if attribution is not None:
                entry = attribution_jobs.get(job_id)
                if entry is None:
                    scope_name = "run_level_unattributed"
                elif not bool(entry.get("in_scope")):
                    scope_name = (
                        "excluded_out_of_scope"
                        if entry.get("role") == "proven_out_of_scope"
                        else "run_level_unattributed"
                    )
                elif entry.get("role") == "closed_by_success" or entry.get(
                    "closed_by_success"
                ) is True:
                    scope_name = "excluded_stale_closed"
                elif entry.get("role") == "overlap_row":
                    scope_name = "deduplicated_overlap"
                    deduplicated_buckets = [
                        str(value) for value in entry.get("blocking_buckets") or []
                    ]
                    # Preserve the historical API value ("crawl"); the exact
                    # row-level destination is additive below.
                    deduplicated_into = "crawl"
                elif entry.get("role") == "counted_remote":
                    scope_name = "frozen_snapshot"
                else:
                    scope_name = "run_level_unattributed"
                try:
                    affected_rows = int(entry.get("affected_rows"))
                    blocked_rows = int(entry.get("blocked_rows"))
                except (TypeError, ValueError):
                    affected_rows = None
                    blocked_rows = None
            else:
                # Backward-compatible presentation for old persisted statuses:
                # evidence-based stale/overlap labels are safe, but a remaining
                # task is never upgraded to frozen scope by count coincidence.
                if linked and any(
                    str(row.get("state") or "") in {"TERMINAL_FAILED", "MANUAL_REQUIRED"}
                    for row in linked
                ):
                    scope_name = "deduplicated_overlap"
                    deduplicated_into = "crawl"
                elif linked and remote_job_is_closed_by_local_fallback(
                    linked, remote_job=job
                ):
                    scope_name = "excluded_stale_closed"
                else:
                    scope_name = (
                        "run_level_only" if not scoped_known else "run_level_unattributed"
                    )
            reason_code, label = _classify_remote_manual_reason(job)
            key = (reason_code, scope_name, deduplicated_into or "")
            group = by_remote_key.setdefault(
                key,
                {
                    "type": "remote",
                    "state": "MANUAL_REQUIRED",
                    "reason_code": reason_code,
                    "label": label,
                    "count": 0,
                    "job_ids": [],
                    "malls": Counter(),
                    "scope": scope_name,
                    "scope_label": _MANUAL_SCOPE_LABELS.get(scope_name, scope_name),
                    "counted_in_scoped_total": scope_name == "frozen_snapshot",
                    "deduplicated_into": deduplicated_into,
                    "deduplicated_buckets": deduplicated_buckets or None,
                    "deduplicated_row_buckets": deduplicated_buckets or None,
                    "affected_business_rows": affected_rows,
                    "blocking_business_rows": blocked_rows,
                    "source": (
                        "status.final.blocker_attribution"
                        if attribution is not None
                        else "sqlite:remote_jobs (legacy unattributed)"
                    ),
                },
            )
            group["count"] += 1
            group["job_ids"].append(job_id)
            group["malls"][str(job.get("mall_key") or "未知")] += 1
        for group in by_remote_key.values():
            group["malls"] = dict(group["malls"])
            group["job_ids"] = sorted(set(group["job_ids"]))
            groups.append(group)

    if not groups and direct_reasons:
        # DB unreadable: fall back to status' authoritative grouped reasons for
        # the manual-like codes.  This preserves scoped labels without inventing
        # per-row evidence we cannot read.
        for reason in direct_reasons:
            code = str(reason.get("code") or "")
            if not code.startswith(("CRAWL_", "REMOTE_", "DETAIL_", "MODEL_")):
                continue
            category = str(reason.get("category") or "")
            if category == "out_of_scope":
                continue
            count = _int(reason.get("count")) or 0
            if count <= 0:
                continue
            scope_name = (
                "frozen_snapshot"
                if str(reason.get("scope") or "frozen_snapshot") == "frozen_snapshot"
                else "run_level_only"
            )
            groups.append(
                {
                    "type": code.split("_", 1)[0].lower(),
                    "state": "AUTHORITATIVE_REASON",
                    "reason_code": code,
                    "label": str(reason.get("message") or code),
                    "count": count,
                    "malls": {},
                    "scope": scope_name,
                    "scope_label": _MANUAL_SCOPE_LABELS.get(scope_name, scope_name),
                    "counted_in_scoped_total": scope_name == "frozen_snapshot",
                    "source": "status.final.direct_reasons",
                }
            )

    order = {
        "frozen_snapshot": 0,
        "deduplicated_overlap": 1,
        "run_level_only": 2,
        "run_level_unattributed": 3,
        "excluded_stale_closed": 4,
        "excluded_out_of_scope": 5,
    }
    groups.sort(key=lambda item: (order.get(str(item.get("scope")), 9), -int(item.get("count") or 0), str(item.get("reason_code"))))
    excluded = {
        "stale_closed": sum(
            int(group["count"]) for group in groups if group["scope"] == "excluded_stale_closed"
        ),
        "out_of_scope": sum(
            int(group["count"]) for group in groups if group["scope"] == "excluded_out_of_scope"
        ),
        "overlap_deduplicated": sum(
            int(group["count"]) for group in groups if group["scope"] == "deduplicated_overlap"
        ),
        "run_level_unattributed": sum(
            int(group["count"]) for group in groups if group["scope"] == "run_level_unattributed"
        ),
    }
    excluded_any = any(count for count in excluded.values())
    if scoped_manual_total is None and groups and not scoped_known:
        scoped_manual_total = None
    if scoped_manual_total is not None and attribution is not None:
        overlap_extra = max(
            0,
            int(scoped_manual_total or 0)
            - int(scoped_crawl or 0)
            - int(scoped_remote or 0),
        )
        summary = (
            f"冻结快照内人工阻塞 {scoped_manual_total} 条"
            f"（采集终态/需人工 {scoped_crawl or 0} 条，仅远端需人工 {scoped_remote or 0} 个，"
            f"人工远端任务与行阻塞重叠补计 {overlap_extra} 项）；"
            f"范围内 MANUAL_REQUIRED 任务 {int(authoritative_manual.get('remote_job_count') or 0)} 个，"
            f"影响业务行 {int(authoritative_manual.get('affected_rows') or 0)} 条，"
            f"其中待采集行被其阻塞 {int(authoritative_manual.get('pending_rows_blocked') or 0)} 条；"
            f"权威 final.pending={_int(final.get('pending')) or 0}，同一任务只计一次。"
        )
    elif scoped_manual_total is not None:
        summary = (
            f"冻结快照内人工阻塞 {scoped_manual_total} 条（采集终态/需人工 {scoped_crawl or 0}，"
            f"仅远端需人工 {scoped_remote or 0}）；旧状态未提供逐任务归因，未据此推断范围。"
        )
    elif run_level_manual_total is not None:
        summary = f"旧状态仅提供运行级人工阻塞 {run_level_manual_total} 条（未区分冻结快照范围）。"
    else:
        summary = "暂无数据：状态未提供人工阻塞计数。"
    if excluded_any:
        extra_parts = []
        if excluded["overlap_deduplicated"]:
            overlap_extra = max(
                0,
                int(scoped_manual_total or 0)
                - int(scoped_crawl or 0)
                - int(scoped_remote or 0),
            )
            extra_parts.append(
                f"与采集行阻塞重叠 {excluded['overlap_deduplicated']} 个"
                f"（final.pending 按业务行只计一次；其中 {overlap_extra} 个另列为人工任务，不重复计业务行）"
            )
        if excluded["stale_closed"]:
            extra_parts.append(f"已按全成功采集关闭 {excluded['stale_closed']} 个")
        if excluded["out_of_scope"]:
            extra_parts.append(f"范围外/预爬残留 {excluded['out_of_scope']} 个")
        if excluded["run_level_unattributed"]:
            extra_parts.append(f"仅运行级未能归属 {excluded['run_level_unattributed']} 个")
        if extra_parts:
            summary += " 其他范围/去重项：" + "、".join(extra_parts) + "；范围外/已关闭项不构成冻结收口阻塞，重叠项不重复计入 final.pending。"
    return {
        "available": db_available or bool(groups) or bool(blocker_summary) or bool(readiness),
        "scope": dict(scope) if scope else {"basis": "run_level_fallback", "deduplicated": False},
        "scoped_manual_total": scoped_manual_total,
        "run_level_manual_total": run_level_manual_total,
        "scoped_crawl_manual": scoped_crawl,
        "scoped_remote_manual": scoped_remote,
        "scoped_manual_job_count": (
            _int(authoritative_manual.get("remote_job_count"))
            if attribution is not None
            else None
        ),
        "scoped_manual_affected_rows": (
            _int(authoritative_manual.get("affected_rows"))
            if attribution is not None
            else None
        ),
        "scoped_manual_pending_rows_blocked": (
            _int(authoritative_manual.get("pending_rows_blocked"))
            if attribution is not None
            else None
        ),
        "attribution_source": (
            "status.final.blocker_attribution"
            if attribution is not None
            else "legacy_unattributed"
        ),
        "readiness_raw": {
            "crawl_terminal": readiness_crawl_terminal,
            "remote_manual": readiness_remote_manual,
            "note": "readiness 为未去重的分量视图；remote_manual 仍包含与采集阻塞行重叠的远端任务，权威去重计数以 blocker_summary/scoped_* 为准。",
        },
        "overlap": dict(overlap),
        "excluded": excluded,
        "groups": groups,
        "summary": summary,
        "note": (
            "分组来自 status.final.blocker_attribution 的逐行/逐任务冻结身份；只读 SQLite 仅补充状态与错误文本。"
            "'已按全成功采集关闭' 使用共享收口判据（所有关联 crawl SUCCESS 且有有效精确价格）；"
            "MANUAL_REQUIRED 被行阻塞重叠时仍显示任务身份、影响业务行数和去重去向，不以数量相等推断范围；"
            "旧状态缺少逐任务归因时标记仅运行级/未归属，不推断为范围外。"
        ),
    }


_DIRECT_REASON_LABELS = {
    "CRAWL_TERMINAL": "采集终态失败/需人工",
    "CRAWL_INVALID_PRICE": "采集结果无有效精确价格",
    "CRAWL_PENDING": "采集/远端任务未结束",
    "CRAWL_UNKNOWN": "采集提交待确认",
    "CRAWL_UNPLANNED": "必爬行未规划采集",
    "CRAWL_PLANNING_PENDING": "必爬行待规划",
    "DETAIL_TERMINAL": "DETAIL 终态失败",
    "DETAIL_PENDING": "DETAIL 未完成",
    "MODEL_TERMINAL": "MODEL 终态失败",
    "MODEL_PENDING": "MODEL 未完成",
    "CUSTOMER_PRICE_BLOCKER": "客户价证据阻塞",
    "REMOTE_MANUAL": "远端任务需人工",
    "REMOTE_PENDING": "远端任务未结束",
    "REMOTE_UNKNOWN": "远端提交待确认",
    "REMOTE_INTENT": "远端任务待提交",
    "REMOTE_INVALID": "远端任务证据无效",
    "MISSING_PAGE_PRICE_ROWS": "最终表仍缺价",
    "APPENDED_FAILED_CUSTOMER_LINK_ROWS": "快照外追加历史失败客户链接",
}


def _excel_output_section(status: Mapping[str, Any]) -> dict[str, Any]:
    final = status.get("final") if isinstance(status.get("final"), Mapping) else None
    if not isinstance(final, Mapping):
        return {
            "available": False,
            "has_excel": None,
            "finalized": None,
            "ready": None,
            "pending": None,
            "code": None,
            "summary_text": "暂无数据：状态未提供收口信息。",
            "direct_reasons": [],
            "blocking_reasons": [],
            "context_reasons": [],
            "source": None,
            "note": "无状态，不推断。",
        }
    finalized = bool(final.get("finalized"))
    output_exists = bool(final.get("output_exists"))
    readiness = final.get("readiness") if isinstance(final.get("readiness"), Mapping) else {}
    raw_reasons = final.get("direct_reasons")
    source = "status.final.direct_reasons"
    reasons: list[dict[str, Any]] = []
    if isinstance(raw_reasons, list):
        for item in raw_reasons:
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("code") or "UNKNOWN")
            count = _int(item.get("count")) or 0
            if count <= 0:
                continue
            category = str(item.get("category") or "readiness_blocker")
            reasons.append(
                {
                    "code": code,
                    "label": _DIRECT_REASON_LABELS.get(code, code),
                    "count": count,
                    "message": str(item.get("message") or "").strip(),
                    "blocking": bool(item.get("blocking", True)),
                    "category": category,
                    "scope": str(item.get("scope") or "frozen_snapshot"),
                    "details": dict(item.get("details") or {})
                    if isinstance(item.get("details"), Mapping)
                    else {},
                }
            )
    if not reasons and not finalized:
        # Historical/legacy status (no direct_reasons): derive a truthful
        # run-level explanation from blocker_summary without claiming scope.
        source = "derived_from_blocker_summary"
        blockers = (
            final.get("blocker_summary")
            if isinstance(final.get("blocker_summary"), Mapping)
            else {}
        )
        for key, code, label in (
            ("crawl_manual", "CRAWL_TERMINAL", "采集终态失败/需人工"),
            ("remote_manual", "REMOTE_MANUAL", "远端任务需人工"),
            ("detail_terminal", "DETAIL_TERMINAL", "DETAIL 终态失败"),
            ("detail_pending", "DETAIL_PENDING", "DETAIL 未完成"),
            ("model_terminal", "MODEL_TERMINAL", "MODEL 终态失败"),
            ("model_pending", "MODEL_PENDING", "MODEL 未完成"),
            ("crawl_pending", "CRAWL_PENDING", "采集/远端任务未结束"),
            ("crawl_unplanned", "CRAWL_UNPLANNED", "必爬行未规划采集"),
            ("crawl_unknown", "CRAWL_UNKNOWN", "采集提交待确认"),
            ("remote_pending", "REMOTE_PENDING", "远端任务未结束"),
            ("remote_unknown", "REMOTE_UNKNOWN", "远端提交待确认"),
            ("remote_intent", "REMOTE_INTENT", "远端任务待提交"),
        ):
            count = _int(blockers.get(key)) or 0
            if count > 0:
                reasons.append(
                    {
                        "code": code,
                        "label": label,
                        "count": count,
                        "message": f"{label} {count} 条（旧状态仅运行级摘要，未分冻结范围）",
                        "blocking": True,
                        "category": "readiness_blocker",
                        "scope": "run_level_fallback",
                        "details": {},
                    }
                )
        missing = _int(final.get("missing_page_price_rows")) or 0
        if missing > 0:
            reasons.append(
                {
                    "code": "MISSING_PAGE_PRICE_ROWS",
                    "label": "最终表仍缺价",
                    "count": missing,
                    "message": f"最终表仍缺价 {missing} 条（旧状态摘要）",
                    "blocking": True,
                    "category": "missing_price",
                    "scope": "run_level_fallback",
                    "details": {},
                }
            )

    blocking_reasons = [
        reason
        for reason in reasons
        if reason["blocking"] and reason["category"] != "out_of_scope"
    ]
    context_reasons = [reason for reason in reasons if reason["category"] == "out_of_scope"]
    if finalized and output_exists and not blocking_reasons:
        code = "excel_ready"
        summary_text = "已生成并发布最终 Excel，权威口径无收口阻塞。"
        blocks_excel = False
    elif blocking_reasons:
        code = blocking_reasons[0]["code"]
        summary_text = "；".join(
            reason["message"] for reason in blocking_reasons if reason["message"]
        )
        blocks_excel = True
    elif finalized and not output_exists:
        code = "OUTPUT_MISSING"
        summary_text = "运行标记为已收口，但未找到最终 Excel 文件；不能视为已生成，请核查产物与清单。"
        blocks_excel = True
    elif reasons and context_reasons:
        code = "CONTEXT_ONLY"
        summary_text = "；".join(
            reason["message"] for reason in context_reasons if reason["message"]
        )
        blocks_excel = False
    else:
        code = "AWAITING_CLOSEOUT"
        summary_text = "未发现权威收口阻塞，但尚未生成最终 Excel；等待收口命令执行/落盘。"
        blocks_excel = False
    pending = _int(final.get("pending"))
    if pending is None:
        pending = _int(final.get("computed_pending"))
    ready = bool(readiness.get("ready")) if "ready" in readiness else (
        pending == 0 if pending is not None else None
    )
    return {
        "available": True,
        "has_excel": output_exists,
        "finalized": finalized,
        "ready": ready,
        "pending": pending,
        "code": code,
        "blocks_excel": blocks_excel,
        "summary_text": summary_text,
        "direct_reasons": reasons,
        "blocking_reasons": blocking_reasons,
        "context_reasons": context_reasons,
        "scope": dict(final.get("scope") or {}) if isinstance(final.get("scope"), Mapping) else None,
        "force_closeout_limit": _int(final.get("force_closeout_limit")),
        "source": source,
        "note": (
            "优先使用 status.final.direct_reasons 的权威中文直接原因（已按冻结快照范围/去重口径生成）；"
            "旧状态无该字段时回退到 blocker_summary 的运行级摘要并明确标注；"
            "仅 readiness_blocker + missing_price 被视为阻塞 Excel，out_of_scope 单独展示为背景。"
        ),
    }


# ---------------------------------------------------------------------------
# plain-Chinese bottleneck explanation
# ---------------------------------------------------------------------------


def _bottleneck_text(
    status: Mapping[str, Any],
    model: Mapping[str, Any],
    detail: Mapping[str, Any],
    zhaoshang: Mapping[str, Any],
    business: Mapping[str, Any],
) -> dict[str, str]:
    final = status.get("final") or {}
    blockers = final.get("blocker_summary") or {}
    manual = int(blockers.get("crawl_manual") or 0) + int(blockers.get("remote_manual") or 0)
    attribution_manual = (
        (final.get("blocker_attribution") or {}).get("manual")
        if isinstance(final.get("blocker_attribution"), Mapping)
        else None
    )
    if isinstance(attribution_manual, Mapping):
        manual = max(manual, int(attribution_manual.get("blocker_units") or 0))
    detail_pending = int(blockers.get("detail_pending") or 0)
    model_pending = int(blockers.get("model_pending") or 0)
    terminal_failed = int(blockers.get("detail_terminal") or 0) + int(
        blockers.get("model_terminal") or 0
    )
    crawl_pending = int(blockers.get("crawl_pending") or 0) + int(blockers.get("crawl_unknown") or 0)
    remote_pending = int(blockers.get("remote_pending") or 0) + int(blockers.get("remote_unknown") or 0)
    finalized = bool(final.get("finalized"))
    output_exists = bool(final.get("output_exists"))

    # P0 authoritative direct reasons: prefer their ready-to-render Chinese
    # messages and do not re-derive counts from overlapping run-level buckets.
    direct_messages: list[str] = []
    raw_reasons = final.get("direct_reasons")
    if isinstance(raw_reasons, list):
        for reason in raw_reasons:
            if not isinstance(reason, Mapping):
                continue
            if not bool(reason.get("blocking", True)):
                continue
            if str(reason.get("category") or "") == "out_of_scope":
                continue
            message = _clean_text(reason.get("message"))
            if message:
                direct_messages.append(message)
    if finalized and output_exists:
        p95 = (model.get("latency_ms") or {}).get("p95_ms")
        extra = f"；当日模型耗时 P95 约 {p95} 毫秒" if p95 is not None else ""
        return {
            "code": "finalized",
            "text": f"今日已完成收口并生成最终 Excel，当前没有正在等待的处理阶段{extra}。",
        }
    if direct_messages:
        return {
            "code": "manual_review" if manual > 0 else "blocked",
            "text": (
                "当前不能生成最终 Excel："
                + "；".join(direct_messages)
                + "。这是收口阻塞，不是模型/并发变慢；处理前系统不会生成或假装完成 Excel。"
            ),
        }

    if manual > 0:
        extra = []
        missing = _int(business.get("missing_page_price_rows"))
        links = _int(business.get("failed_customer_link_rows"))
        if missing:
            extra.append(f"缺价 {missing} 条")
        if links:
            extra.append(f"客户链接失败 {links} 条")
        if terminal_failed:
            extra.append(f"DETAIL/MODEL 终态失败 {terminal_failed} 条需人工核查")
        suffix = "；".join(extra)
        return {
            "code": "manual_review",
            "text": (
                f"当前主要不是模型算得慢：有 {manual} 项招商局/远端任务需人工处理"
                + (f"（另 {suffix}）" if suffix else "")
                + "。请先看任务列表与收口阻塞项；在处理前系统不会假装完成。"
            ),
        }
    if detail_pending > 0:
        return {
            "code": "detail",
            "text": (
                f"当前积压在 DETAIL：仍有 {detail_pending} 条未完成；"
                "DETAIL 受中核页面请求频率与登录态影响，是这一阶段的主要慢点。"
            ),
        }
    if terminal_failed > 0:
        return {
            "code": "terminal_failure",
            "text": (
                f"当前有 {terminal_failed} 条 DETAIL/MODEL 终态失败，需要人工查看失败原因；"
                "这些不是仍在排队的记录，也不应被当作“还在跑”的慢点。"
            ),
        }
    if model_pending > 0:
        configured = (model.get("configured") or {}).get("effective_concurrency")
        avg = model.get("avg_concurrency")
        qps = model.get("qps")
        latest_tick = model.get("latest_tick") or {}
        local_peak = latest_tick.get("model_max_inflight")
        overlap_peak = model.get("peak_inflight")
        return {
            "code": "model",
            "text": (
                f"当前积压在 MODEL：仍有 {model_pending} 条未完成；"
                f"配置并发上限 {configured if configured is not None else '暂无数据'}（产品/策略硬上限，不是服务商配额或实际在途）；"
                f"最近一次 tick 本地已派发未结算峰值 {local_peak if local_peak is not None else '暂无数据'} 个（本地调度计数）；"
                f"客户端日志估算 HTTP 区间重叠峰值 {overlap_peak if overlap_peak is not None else '暂无数据'}、"
                f"活跃时段平均在途 {avg if avg is not None else '暂无数据'}、"
                f"完成吞吐 {qps if qps is not None else '暂无数据'} 次/秒。"
                "若客户端在途低于配置上限，瓶颈通常在请求耗时、gate 槽位等待或上游限流；本地计数不能证明服务商实际并发。"
            ),
        }
    if crawl_pending > 0 or remote_pending > 0:
        return {
            "code": "zhaoshang",
            "text": (
                f"当前等待招商局/远端异步结果：未提交或待回收商品 {crawl_pending} 条、"
                f"未完成远端任务 {remote_pending} 个。系统会按既有回收频率继续查询，不会重复建任务。"
            ),
        }
    if finalized and not output_exists:
        return {
            "code": "output_missing",
            "text": "运行已标记收口，但未找到最终 Excel 文件；不能视为已生成，请核查产物与清单。",
        }
    if not finalized and not any(
        value for value in blockers.values() if isinstance(value, (int, float)) and value
    ):
        return {
            "code": "awaiting_closeout",
            "text": "当前没有待处理积压；如果还没显示已收口，请等待下一轮 safe closeout 或检查收口阻塞原因。",
        }
    return {"code": "unknown", "text": "暂无足够数据判断当前主要瓶颈。"}


# ---------------------------------------------------------------------------
# entry
# ---------------------------------------------------------------------------


def build_performance_snapshot(
    *,
    business_date: str,
    runtime_root: Path | str | None = None,
    status: Mapping[str, Any] | None = None,
    auth_data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the derived day-level performance view (read-only, never raises for data gaps)."""
    paths = runtime_paths(business_date, runtime_root)
    run_dir = Path(paths.run_dir)
    if status is None:
        from app.services.incremental_audit_status import collect_runtime_status

        status = collect_runtime_status(business_date=business_date, runtime_root=runtime_root or paths.runtime_root)
    status_metrics = dict(status.get("metrics") or {})
    project_data = (
        Path(auth_data_dir)
        if auth_data_dir is not None
        else Path(__file__).resolve().parents[2] / "data"
    )
    auth = _auth_section(
        business_date=business_date,
        ledger_path=project_data / "cnnc_auth_ledger.jsonl",
        state_path=project_data / "cnnc_auth_state.json",
    )
    model = _model_section(
        business_date=business_date,
        run_dir=run_dir,
        status_metrics=status_metrics,
    )
    connection: sqlite3.Connection | None = None
    run_id: int | None = None
    run: sqlite3.Row | None = None
    job_rows: list[sqlite3.Row] = []
    crawl_rows: list[sqlite3.Row] = []
    db_available = False
    try:
        state_path = Path(paths.state_path)
        if state_path.is_file():
            connection = _connect_read_only(state_path)
            found = connection.execute(
                "SELECT * FROM daily_runs WHERE business_date=? ORDER BY id DESC LIMIT 1",
                (business_date,),
            ).fetchone()
            run = found
            run_id = int(found["id"]) if found is not None else None
        if connection is not None and run_id is not None:
            # Read once and reuse for zhaoshang, wait and manual-blocker
            # grouping.  No additional per-row query or write is introduced.
            job_rows = connection.execute(
                "SELECT * FROM remote_jobs WHERE run_id=?", (run_id,)
            ).fetchall()
            crawl_rows = connection.execute(
                "SELECT * FROM crawl_work WHERE run_id=?", (run_id,)
            ).fetchall()
            db_available = True
        detail = _detail_section(connection, run_id)
        zhaoshang = _zhaoshang_section(
            connection,
            run_id,
            status_metrics,
            jobs=job_rows,
            crawls=crawl_rows,
        )
        sqlite_snapshot = _sqlite_section(connection, run_id, run_dir, status_metrics)
        business = _business_section(connection, run, status)
    except sqlite3.DatabaseError:
        db_available = False
        detail = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
        zhaoshang = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
        sqlite_snapshot = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
        business = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
    finally:
        if connection is not None:
            connection.close()

    # Read-only derived sections.  Each builder is tolerant of missing sidecars
    # and legacy status shapes: absence is reported as unknown (None), never 0.
    closeout_section = _closeout_section(run_dir)
    excel_section = _materialization_section(run_dir)
    waits_section = _wait_section(status_metrics, zhaoshang if isinstance(zhaoshang, Mapping) else {})
    manual_blockers = _manual_blockers_section(
        status,
        jobs=job_rows,
        crawls=crawl_rows,
        db_available=db_available,
    )
    excel_output = _excel_output_section(status)
    bottleneck = _bottleneck_text(status, model, detail, zhaoshang, business)
    return {
        "schema_version": PERFORMANCE_SCHEMA_VERSION,
        "business_date": business_date,
        "scopes": {
            "day": "当日累计：来自当日持久化审计/状态库（非模拟）",
            "latest_tick": "最近一次 tick/closeout 的计数器（不是当天累计）",
            "configured": "产品/策略配置上限，不代表实际在途或服务商授权",
            "latest_closeout": "最近一次 closeout 命令的完整墙钟（closeout_timings.json）",
            "business_day_closeout": "当日全部 closeout 命令耗时累计（持久 sidecar 聚合，不是最近一次）",
            "latest_materialization": "最近一次 Excel 物化尝试的实测阶段耗时（materialization_timings.json）",
            "live_read": "Dashboard 读取时对只读 SQLite 的实时观测（pending 等待）",
            "provider_side": "服务商服务端真实并发/配额不可从本地观测，保持未知（None）",
            "simulation": "离线容量实验数字不进入本区块",
        },
        "bottleneck": bottleneck,
        "excel_output": excel_output,
        "model": model,
        "detail": detail,
        "auth": auth,
        "zhaoshang": zhaoshang,
        "waits": waits_section,
        "manual_blockers": manual_blockers,
        "closeout": closeout_section,
        "excel": excel_section,
        "sqlite": sqlite_snapshot,
        "business": business,
    }
