"""Durable, low-overhead timing sidecars for closeout and workbook publication.

Monitoring needs the *real* wall-clock cost of the evening closeout and of the
Excel publication sub-stages without turning observability into a second
database.  The existing SQLite metrics row is written once per tick by the
workflow and is overwritten on every pass, so it cannot answer "how long did a
complete closeout command take" or "how long did generation / manifest
validation take".  These two small JSON documents are the durable evidence:

* ``closeout_timings.json`` — one record per ``run_closeout`` invocation plus a
  cumulative aggregate for the business day.  Written once at the end of the
  command, under the existing production writer ownership.
* ``materialization_timings.json`` — one record per
  ``LegacyWorkbookMaterializer.materialize`` attempt plus a cumulative
  aggregate.  Written once next to the final workbook at the end of the call.

Both are best-effort additive sidecars: a read-only filesystem or a corrupt
sidecar never fails the business command, and an absent document is reported
as *unknown* (``None``), not as zero.  Nothing here reads credentials, tokens
or business rows, and no per-row database write is introduced.
"""

from __future__ import annotations

import json
import math
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

CLOSEOUT_TIMINGS_FILENAME = "closeout_timings.json"
MATERIALIZATION_TIMINGS_FILENAME = "materialization_timings.json"
TIMINGS_SCHEMA_VERSION = 1

# A day can contain many closeout attempts (each scheduler wake-up is one
# command).  The aggregate is cumulative independent of this bound; the list is
# only recent evidence for the Dashboard tooltip.
CLOSEOUT_HISTORY_LIMIT = 24
MATERIALIZATION_HISTORY_LIMIT = 24

#: Top-level stage groups shown in the Dashboard.  ``total_ms`` covers the
#: whole ``materialize`` call; the four stage groups are disjoint sums of the
#: measured sub-steps below (``unaccounted_ms`` carries the remainder).
MATERIALIZATION_STAGE_KEYS = (
    "total_ms",
    "input_prepare_ms",
    "excel_generate_ms",
    "excel_save_publish_ms",
    "manifest_generate_validate_ms",
)

#: Fine-grained measured steps.  Each is recorded only when that step ran.
MATERIALIZATION_BREAKDOWN_KEYS = (
    "validate_artifact_ms",
    "input_manifest_hash_ms",
    "writer_ms",
    "embed_hash_ms",
    "validate_workbook_ms",
    "publish_replace_ms",
    "workbook_sha256_ms",
    "manifest_read_validate_ms",
    "embedded_manifest_check_ms",
    "manifest_payload_ms",
    "manifest_write_ms",
)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _ms(value: object) -> float | None:
    number = _number(value)
    if number is None:
        return None
    return round(max(0.0, number), 3)


def _seconds(value: object) -> float | None:
    number = _number(value)
    if number is None:
        return None
    return round(max(0.0, number), 3)


def _int(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def closeout_timings_path(run_dir: Path | str) -> Path:
    return Path(run_dir) / CLOSEOUT_TIMINGS_FILENAME


def materialization_timings_path(run_dir: Path | str) -> Path:
    return Path(run_dir) / MATERIALIZATION_TIMINGS_FILENAME


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    try:
        with temp_path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def load_timings(path: Path | str) -> dict[str, Any] | None:
    """Return the parsed sidecar, or ``None`` when absent/corrupt/not a mapping."""
    candidate = Path(path)
    if not candidate.is_file():
        return None
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# closeout command timings
# ---------------------------------------------------------------------------


def _closeout_record(record: Mapping[str, Any]) -> dict[str, Any]:
    elapsed = _seconds(record.get("elapsed_seconds"))
    passes = _int(record.get("passes"))
    return {
        "command": "closeout",
        "started_at": _text(record.get("started_at")),
        "ended_at": _text(record.get("ended_at")),
        "elapsed_seconds": elapsed if elapsed is not None else 0.0,
        "outcome": _text(record.get("outcome")) or "UNKNOWN",
        "passes": passes if passes is not None and passes >= 0 else 0,
        "materialized": bool(record.get("materialized")),
        "blocked_type": _text(record.get("blocked_type")),
        "wall_budget_seconds": _seconds(record.get("wall_budget_seconds")),
        "materialization_total_ms": _ms(record.get("materialization_total_ms")),
        "recorded_at": _text(record.get("recorded_at")) or utc_now_iso(),
    }


def closeout_history_totals(history: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Totals that can be reconstructed from the *bounded* retained history.

    The sidecar keeps only the most recent 24 runs.  When the stored cumulative
    aggregate is missing/inconsistent these retained records are the only
    trustworthy prior evidence, so both count and elapsed seconds are rebuilt
    from exactly these records (never from a stale partial aggregate).  A
    malformed record without a numeric elapsed value contributes 0.0, matching
    the normalization applied to a newly recorded run.
    """
    records = [item for item in history if isinstance(item, Mapping)]
    elapsed_values: list[float] = []
    passes = 0
    materialized = 0
    starts: list[str] = []
    ends: list[str] = []
    for item in records:
        value = _seconds(item.get("elapsed_seconds"))
        elapsed_values.append(value if value is not None else 0.0)
        passes += int(_int(item.get("passes")) or 0)
        if item.get("materialized"):
            materialized += 1
        start = _text(item.get("started_at"))
        if start:
            starts.append(start)
        end = _text(item.get("ended_at"))
        if end:
            ends.append(end)
    return {
        "count": len(records),
        "total": round(sum(elapsed_values), 3),
        "max": max(elapsed_values) if elapsed_values else None,
        "min": min(elapsed_values) if elapsed_values else None,
        "passes": passes,
        "materialized": materialized,
        "first_started": starts[0] if starts else None,
        "last_ended": ends[-1] if ends else None,
    }


def closeout_stored_totals_are_trusted(
    previous: Mapping[str, Any] | None,
    *,
    history: Sequence[Mapping[str, Any]],
) -> bool:
    """Whether stored cumulative totals may be extended in place.

    Trust requires a positive integer ``count`` and a finite non-negative
    ``elapsed_seconds_total``.  Because ``runs`` is capped at 24 while the
    aggregate is cumulative for the whole day, a trusted count may legitimately
    exceed ``len(history)``; that difference is reported as
    ``trimmed_history_count``.  A stored count smaller than the retained
    history is internally inconsistent and triggers a history rebuild.
    """
    prev = previous if isinstance(previous, Mapping) else {}
    stored_count = _int(prev.get("count"))
    stored_total = _number(prev.get("elapsed_seconds_total"))
    if stored_count is None or stored_count <= 0:
        return False
    if stored_total is None or stored_total < 0:
        return False
    retained = sum(1 for item in history if isinstance(item, Mapping))
    return stored_count >= retained


def _closeout_aggregate(
    previous: Mapping[str, Any] | None,
    record: Mapping[str, Any],
    *,
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extend the durable aggregate by one closeout command.

    Two explicit sources of prior evidence:

    * ``stored_totals`` — trusted stored cumulative totals (which may include
      runs already trimmed out of the 24-record retained history);
    * ``retained_history`` — the stored totals were missing/zero/corrupt, so
      count/sum/min/max/avg are reconstructed from the retained runs plus the
      current record (``current_record`` when no prior run is retained).

    The count source and the split between retained and trimmed history are
    persisted alongside the totals, so a cumulative count larger than the
    retained list is explainable rather than silently lost.
    """
    prev = previous if isinstance(previous, Mapping) else {}
    history_prior = closeout_history_totals(history)
    trusted = closeout_stored_totals_are_trusted(prev, history=history)
    if trusted:
        base_count = int(_int(prev.get("count")) or 0)
        base_total = float(_number(prev.get("elapsed_seconds_total")) or 0.0)
        stored_max = _number(prev.get("elapsed_seconds_max"))
        base_max = stored_max if stored_max is not None else history_prior["max"]
        stored_min = _number(prev.get("elapsed_seconds_min"))
        base_min = stored_min if stored_min is not None else history_prior["min"]
        stored_passes = _int(prev.get("passes_total"))
        base_passes = stored_passes if stored_passes is not None else history_prior["passes"]
        stored_materialized = _int(prev.get("materialized_count"))
        base_materialized = (
            stored_materialized
            if stored_materialized is not None
            else history_prior["materialized"]
        )
        first_started = (
            _text(prev.get("first_started_at"))
            or history_prior["first_started"]
            or _text(record.get("started_at"))
        )
        last_ended = _text(prev.get("last_ended_at")) or history_prior["last_ended"]
        count_source = "stored_totals"
        trimmed_history_count = max(0, base_count - history_prior["count"])
    else:
        base_count = history_prior["count"]
        base_total = float(history_prior["total"])
        base_max = history_prior["max"]
        base_min = history_prior["min"]
        base_passes = int(history_prior["passes"])
        base_materialized = int(history_prior["materialized"])
        first_started = history_prior["first_started"] or _text(record.get("started_at"))
        last_ended = history_prior["last_ended"]
        count_source = "retained_history" if base_count else "current_record"
        trimmed_history_count = 0
    elapsed = float(record["elapsed_seconds"])
    count = base_count + 1
    total = base_total + elapsed
    new_max = max(base_max, elapsed) if base_max is not None else elapsed
    new_min = min(base_min, elapsed) if base_min is not None else elapsed
    return {
        "count": count,
        "elapsed_seconds_total": round(total, 3),
        "elapsed_seconds_avg": round(total / count, 3) if count else None,
        "elapsed_seconds_max": round(new_max, 3),
        "elapsed_seconds_min": round(new_min, 3),
        "passes_total": base_passes + int(record["passes"]),
        "materialized_count": base_materialized + (1 if record["materialized"] else 0),
        "first_started_at": first_started,
        "last_ended_at": _text(record.get("ended_at")) or last_ended,
        "count_source": count_source,
        "retained_history_count": history_prior["count"],
        "trimmed_history_count": trimmed_history_count,
    }


def record_closeout_timing(
    run_dir: Path | str,
    record: Mapping[str, Any],
    *,
    business_date: str | None = None,
) -> Path | None:
    """Append one closeout command record and its daily cumulative aggregate.

    Returns the sidecar path on success, or ``None`` when persistence is not
    possible/needed.  Never raises for filesystem or malformed-sidecar issues:
    monitoring must not turn a completed business command into a failure.
    """
    try:
        path = closeout_timings_path(run_dir)
        existing = load_timings(path) or {}
        runs = existing.get("runs")
        history = [item for item in runs if isinstance(item, dict)] if isinstance(runs, list) else []
        normalized = _closeout_record(record)
        aggregate = _closeout_aggregate(existing.get("aggregate"), normalized, history=history)
        history.append(normalized)
        document = {
            "schema_version": TIMINGS_SCHEMA_VERSION,
            "kind": "closeout_timings",
            "business_date": business_date or _text(existing.get("business_date")),
            "updated_at": utc_now_iso(),
            "aggregate": aggregate,
            "latest": normalized,
            "runs": history[-CLOSEOUT_HISTORY_LIMIT:],
        }
        _atomic_write_json(path, document)
        return path
    except (OSError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# workbook materialization timings
# ---------------------------------------------------------------------------


def build_materialization_record(
    *,
    timing: Mapping[str, Any],
    started_at: str,
    ended_at: str,
    total_ms: float,
    outcome: str,
    reused: bool,
    recovered_sidecar: bool,
    row_count: int | None,
    output_name: str | None,
    error_type: str | None = None,
) -> dict[str, Any]:
    """Normalize one measured materialization attempt into its durable shape.

    Missing stages stay ``None`` (unknown / not executed, e.g. a reuse never
    generates a workbook; a validation failure never publishes).  They are
    never coerced to ``0``.
    """
    breakdown: dict[str, float | None] = {}
    for key in MATERIALIZATION_BREAKDOWN_KEYS:
        value = _ms(timing.get(key))
        if value is not None:
            breakdown[key] = value
    stage_values = {key: _ms(timing.get(key)) for key in MATERIALIZATION_STAGE_KEYS}
    stage_values["total_ms"] = _ms(total_ms)
    accounted = [
        stage_values.get(name)
        for name in (
            "input_prepare_ms",
            "excel_generate_ms",
            "excel_save_publish_ms",
            "manifest_generate_validate_ms",
        )
        if stage_values.get(name) is not None
    ]
    total_value = stage_values.get("total_ms")
    unaccounted = (
        round(max(0.0, total_value - sum(accounted)), 3)
        if total_value is not None and accounted
        else None
    )
    return {
        "started_at": started_at or None,
        "ended_at": ended_at or None,
        "total_ms": total_value,
        "outcome": outcome,
        "reused": bool(reused),
        "recovered_sidecar": bool(recovered_sidecar),
        "input_prepare_ms": stage_values.get("input_prepare_ms"),
        "excel_generate_ms": stage_values.get("excel_generate_ms"),
        "excel_save_publish_ms": stage_values.get("excel_save_publish_ms"),
        "manifest_generate_validate_ms": stage_values.get("manifest_generate_validate_ms"),
        "unaccounted_ms": unaccounted,
        "breakdown": breakdown,
        "row_count": int(row_count) if _int(row_count) is not None else None,
        "output_name": output_name,
        "error_type": error_type,
    }


def _materialization_aggregate(
    previous: Mapping[str, Any] | None,
    record: Mapping[str, Any],
) -> dict[str, Any]:
    prev = previous if isinstance(previous, Mapping) else {}
    stages_prev = prev.get("stages") if isinstance(prev.get("stages"), Mapping) else {}
    stages: dict[str, dict[str, Any]] = {}
    for key in MATERIALIZATION_STAGE_KEYS:
        old = stages_prev.get(key) if isinstance(stages_prev, Mapping) else None
        old = old if isinstance(old, Mapping) else {}
        old_count = int(_number(old.get("count")) or 0)
        old_sum = float(_number(old.get("sum_ms")) or 0.0)
        old_max = float(_number(old.get("max_ms")) or 0.0)
        value = _ms(record.get(key))
        if value is not None:
            old_count += 1
            old_sum += value
            old_max = max(old_max, value)
        stages[key] = {
            "count": old_count,
            "sum_ms": round(old_sum, 3),
            "max_ms": round(old_max, 3) if old_count else None,
            "avg_ms": round(old_sum / old_count, 3) if old_count else None,
        }
    try:
        count = int(prev.get("count") or 0) + 1
    except (TypeError, ValueError):
        count = 1
    outcome = str(record.get("outcome") or "")
    return {
        "count": count,
        "published_count": int(_number(prev.get("published_count")) or 0)
        + (1 if outcome == "published" else 0),
        "reused_count": int(_number(prev.get("reused_count")) or 0)
        + (1 if outcome == "reused" else 0),
        "failed_count": int(_number(prev.get("failed_count")) or 0)
        + (1 if outcome == "failed" else 0),
        "stages": stages,
        "first_started_at": _text(prev.get("first_started_at")) or _text(record.get("started_at")),
        "last_ended_at": _text(record.get("ended_at")) or _text(prev.get("last_ended_at")),
    }


def record_materialization_timing(run_dir: Path | str, record: Mapping[str, Any]) -> Path | None:
    """Append one materialization attempt; never raises for monitoring issues."""
    try:
        path = materialization_timings_path(run_dir)
        existing = load_timings(path) or {}
        runs = existing.get("runs")
        history = [item for item in runs if isinstance(item, dict)] if isinstance(runs, list) else []
        normalized = dict(record)
        aggregate = _materialization_aggregate(existing.get("aggregate"), normalized)
        history.append(normalized)
        document = {
            "schema_version": TIMINGS_SCHEMA_VERSION,
            "kind": "materialization_timings",
            "updated_at": utc_now_iso(),
            "aggregate": aggregate,
            "latest": normalized,
            "runs": history[-MATERIALIZATION_HISTORY_LIMIT:],
        }
        _atomic_write_json(path, document)
        return path
    except (OSError, TypeError, ValueError):
        return None
