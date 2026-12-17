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

from app.services.incremental_audit_runtime import runtime_paths

PERFORMANCE_SCHEMA_VERSION = 1

_SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

_TERMINAL_REMOTE_STATES = frozenset({"COMPLETED", "MANUAL_REQUIRED", "SUPERSEDED"})
_REMOTE_ERROR_STATES = frozenset(
    {"SUBMIT_UNKNOWN", "MANUAL_REQUIRED", "RECOVERY_EXHAUSTED", "RECOVERY_MANUAL"}
)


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
    provider_quota = config.get("provider_quota") if isinstance(config, Mapping) else None
    if "provider_quota" not in config:
        provider_quota = None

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
        },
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
            "latest_tick 是最近一次 tick/closeout 的计数，不能当日累计使用；"
            "configured 是产品/策略上限，不是服务商授权配额，也不是实际在途。"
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
                    events[str(record.get("event") or "UNKNOWN")] += 1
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
    return {
        "available": ledger_available or bool(state),
        "scope": "business_day",
        "ledger_events": dict(events),
        "malformed_lines": malformed,
        "auto_refresh_success": refreshed if ledger_available else None,
        "manual_login_required_events": manual_required if ledger_available else None,
        "auth_exception_events": abnormal if ledger_available else None,
        "current": state or None,
        "note": "认证事件按上海业务日从脱敏 ledger 统计（CNNC_AUTH_REFRESHED 含自动刷新与人工登录后的发布，ledger 不能单独区分）；状态来自 cnnc_auth_state.json（不含 token）。",
    }


# ---------------------------------------------------------------------------
# 招商局
# ---------------------------------------------------------------------------


def _zhaoshang_section(
    connection: sqlite3.Connection | None,
    run_id: int | None,
    status_metrics: Mapping[str, Any],
) -> dict[str, Any]:
    jobs: list[sqlite3.Row] = []
    crawls: list[sqlite3.Row] = []
    if connection is not None and run_id is not None:
        jobs = connection.execute(
            "SELECT * FROM remote_jobs WHERE run_id=?", (run_id,)
        ).fetchall()
        crawls = connection.execute(
            "SELECT * FROM crawl_work WHERE run_id=?", (run_id,)
        ).fetchall()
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
    waits: list[float] = []
    for row in linked:
        pending = _parse_ts(row["pending_since"] if "pending_since" in row.keys() else None)
        job = next((j for j in jobs if int(j["id"]) == int(row["remote_job_id"])), None)
        if pending is None or job is None:
            continue
        created = _parse_ts(job["created_at"])
        if created is None or created < pending:
            continue
        waits.append((created - pending).total_seconds())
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
        "note": "任务数/任务大小/状态来自当日 SQLite；排队等待=最早可提交时间到任务落盘；并发和回收耗时为最近一次 tick 的计数器。",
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
            "收口耗时",
            "Excel生成耗时",
            "完整处理耗时（run_span_seconds 含空闲等待，仅作跨度参考）",
        ],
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
    detail_pending = int(blockers.get("detail_pending") or 0)
    model_pending = int(blockers.get("model_pending") or 0)
    terminal_failed = int(blockers.get("detail_terminal") or 0) + int(
        blockers.get("model_terminal") or 0
    )
    crawl_pending = int(blockers.get("crawl_pending") or 0) + int(blockers.get("crawl_unknown") or 0)
    remote_pending = int(blockers.get("remote_pending") or 0) + int(blockers.get("remote_unknown") or 0)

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
        return {
            "code": "model",
            "text": (
                f"当前积压在 MODEL：仍有 {model_pending} 条未完成；"
                f"实际平均并发 {avg if avg is not None else '暂无数据'}（配置上限 {configured if configured is not None else '暂无数据'}），"
                f"已完成请求吞吐 {qps if qps is not None else '暂无数据'} 次/秒。"
                "并发上限不等于服务商实际配额；若实际在途远低于配置上限，瓶颈常在请求耗时或上游限流。"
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
    if final.get("finalized") and final.get("output_exists"):
        p95 = (model.get("latency_ms") or {}).get("p95_ms")
        extra = f"；当日模型耗时 P95 约 {p95} 毫秒" if p95 is not None else ""
        return {
            "code": "finalized",
            "text": f"今日已完成收口并生成 Excel，当前没有正在等待的处理阶段{extra}。",
        }
    if not final.get("finalized") and not any(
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
        detail = _detail_section(connection, run_id)
        zhaoshang = _zhaoshang_section(connection, run_id, status_metrics)
        sqlite_snapshot = _sqlite_section(connection, run_id, run_dir, status_metrics)
        business = _business_section(connection, run, status)
    except sqlite3.DatabaseError:
        detail = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
        zhaoshang = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
        sqlite_snapshot = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
        business = {"available": False, "note": "暂无数据：状态库无法读取或结构不兼容"}
    finally:
        if connection is not None:
            connection.close()

    bottleneck = _bottleneck_text(status, model, detail, zhaoshang, business)
    return {
        "schema_version": PERFORMANCE_SCHEMA_VERSION,
        "business_date": business_date,
        "scopes": {
            "day": "当日累计：来自当日持久化审计/状态库（非模拟）",
            "latest_tick": "最近一次 tick/closeout 的计数器（不是当天累计）",
            "configured": "产品/策略配置上限，不代表实际在途或服务商授权",
            "simulation": "离线容量实验数字不进入本区块",
        },
        "bottleneck": bottleneck,
        "model": model,
        "detail": detail,
        "auth": auth,
        "zhaoshang": zhaoshang,
        "sqlite": sqlite_snapshot,
        "business": business,
    }
