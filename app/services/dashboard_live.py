"""Lightweight local-only Dashboard live projection (v1.3 F1/D).

No external probes, SQL write, browser or full-file high-frequency hashing.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from app.services.audit_deliveries import (
    latest_early_closeout_delivery,
    verify_final_delivery,
)
from app.services.customer_growth_watch import (
    evaluate_customer_growth_watch,
    read_snapshot_observations,
)
from app.services.incremental_audit_runtime import runtime_paths
from app.services.incremental_audit_status import collect_production_writer_status


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _read_run_row(state_path: Path, business_date: str) -> dict[str, Any] | None:
    if not state_path.is_file():
        return None
    try:
        uri = f"file:{state_path.resolve().as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                """SELECT state, frozen_snapshot_id, final_output_path, final_manifest_hash,
                          metrics_json, lease_owner, lease_expires_at, updated_at
                   FROM daily_runs WHERE business_date=?""",
                (business_date,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return {"read_error": "STATE_READ_FAILED"}
    return dict(row) if row is not None else None


def _closeout_and_writer(
    business_date: str, runtime_root: Path | str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    try:
        writer = collect_production_writer_status(
            business_date=business_date,
            **({"runtime_root": runtime_root} if runtime_root is not None else {}),
        )
    except Exception as exc:  # noqa: BLE001
        writer = {"active": False, "available": False, "reason_code": "WRITER_UNKNOWN", "type": type(exc).__name__}
    else:
        writer = {k: v for k, v in writer.items() if k not in {"lock_identity", "owner"}}
        writer["available"] = True
    row = _read_run_row(paths.state_path, business_date)
    if row is None:
        return (
            {"state": "NO_RUN", "finalized": False, "frozen": False, "frozen_snapshot_id": None,
             "updated_at": None, "available": True},
            writer,
        )
    if row.get("read_error"):
        return (
            {"state": "UNKNOWN", "reason_code": "STATE_READ_FAILED", "finalized": False,
             "frozen": False, "frozen_snapshot_id": None},
            writer,
        )
    frozen = row.get("frozen_snapshot_id")
    return (
        {
            "state": str(row.get("state") or "UNKNOWN"),
            "finalized": str(row.get("state") or "") == "FINALIZED",
            "frozen": frozen is not None,
            "frozen_snapshot_id": int(frozen) if isinstance(frozen, int) else frozen,
            "updated_at": row.get("updated_at"),
            "available": True,
        },
        writer,
    )


def _customer_and_saas(
    state_path: Path,
    business_date: str,
    now: datetime,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    raw, read_error = read_snapshot_observations(state_path, business_date)
    growth = evaluate_customer_growth_watch(
        raw or [], business_date=business_date, now=now, read_error=read_error
    )
    observations = raw or []
    saas_count = None
    saas_at = None
    for item in reversed(observations):
        evidence = item.get("evidence") if isinstance(item, dict) else None
        if not isinstance(evidence, dict):
            continue
        count = evidence.get("saas_count")
        observed_at = evidence.get("saas_observed_at") or item.get("observed_at")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0 and observed_at:
            saas_count = count
            saas_at = str(observed_at)
            break
    customer = {
        "available": growth.get("customer_count") is not None,
        "count": growth.get("customer_count"),
        "observed_at": growth.get("latest_observed_at"),
        "age_seconds": growth.get("age_seconds"),
        "stale": bool(growth.get("stale")),
        "reason_code": growth.get("reason_code") if growth.get("customer_count") is None else "",
    }
    saas = {
        "available": saas_count is not None,
        "count": saas_count,
        "observed_at": saas_at,
        "reason_code": "" if saas_count is not None else (read_error or "NO_SAAS_OBSERVATION"),
    }
    return customer, saas, growth


def _handoff_view(
    business_date: str,
    runtime_root: Path | str | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    try:
        from app.services.closeout_handoff import read_handoff_view

        return read_handoff_view(business_date, runtime_root, now=now)
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "state": "UNKNOWN",
            "reason_code": "HANDOFF_READ_FAILED",
            "type": type(exc).__name__,
        }


def _revision_material(
    *,
    business_date: str,
    customer: dict[str, Any],
    saas: dict[str, Any],
    growth: dict[str, Any],
    writer: dict[str, Any],
    closeout: dict[str, Any],
    handoff: dict[str, Any],
    final_delivery: dict[str, Any],
    snapshot_delivery: dict[str, Any],
) -> dict[str, Any]:
    # Deliberately excludes server/request time and continuously ticking
    # durations.  State changes at 17:00/18:00, the 600s expiry boundary, a new
    # observation, stage/writer/handoff or file verification change are covered.
    return {
        "business_date": business_date,
        "customer": {
            "count": customer.get("count"),
            "observed_at": customer.get("observed_at"),
            "available": customer.get("available"),
        },
        "saas": {
            "count": saas.get("count"),
            "observed_at": saas.get("observed_at"),
            "available": saas.get("available"),
        },
        "growth": {
            key: growth.get(key)
            for key in (
                "state", "window", "reason_code", "customer_count", "baseline_count",
                "baseline_at", "high_water_count", "last_new_high_at", "last_increase_at",
                "latest_observed_at", "stale", "trusted_observation_count",
                "excluded_future", "invalid_evidence_count",
            )
        },
        "writer": {
            "active": writer.get("active"),
            "available": writer.get("available"),
            "pid": writer.get("pid"),
            "command": writer.get("command"),
        },
        "closeout": closeout,
        "handoff": handoff,
        "delivery": {
            "final": {
                key: final_delivery.get(key)
                for key in ("available", "state", "reason_code", "delivery_id", "workbook_sha256", "manifest_sha256", "frozen_snapshot_id", "mode", "attention", "attention_text")
            },
            "snapshot": {
                key: snapshot_delivery.get(key)
                for key in (
                    "available",
                    "kind",
                    "state",
                    "reason_code",
                    "delivery_id",
                    "workbook_sha256",
                    "row_count",
                    "role_counts",
                    "completed_at",
                )
            },
        },
    }


def build_live_payload(
    business_date: str,
    *,
    now: datetime | None = None,
    runtime_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build the additive GET /dashboard/api/live payload entirely from local files."""

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    paths = runtime_paths(business_date) if runtime_root is None else runtime_paths(business_date, runtime_root)
    # Default DELIVERY verifiers import runtime default; pass explicit root only
    # when caller supplied one.  Tests use tmp runtimes through this path.
    if runtime_root is None:
        customer, saas, growth = _customer_and_saas(paths.state_path, business_date, current)
        closeout, writer = _closeout_and_writer(business_date, None)
        handoff = _handoff_view(business_date, None, current)
        final_delivery = verify_final_delivery(business_date)
        snapshot_delivery = latest_early_closeout_delivery(business_date)
    else:
        customer, saas, growth = _customer_and_saas(paths.state_path, business_date, current)
        closeout, writer = _closeout_and_writer(business_date, runtime_root)
        handoff = _handoff_view(business_date, runtime_root, current)
        final_delivery = verify_final_delivery(business_date, runtime_root)
        snapshot_delivery = latest_early_closeout_delivery(business_date, runtime_root)
    material = _revision_material(
        business_date=business_date,
        customer=customer,
        saas=saas,
        growth=growth,
        writer=writer,
        closeout=closeout,
        handoff=handoff,
        final_delivery=final_delivery,
        snapshot_delivery=snapshot_delivery,
    )
    revision = hashlib.sha256(
        json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    return {
        "business_date": business_date,
        "server_time": _iso(current),
        "revision": revision,
        "next_poll_ms": 3000,
        "customer": customer,
        "saas": saas,
        "growth_watch": growth,
        "writer": writer,
        "closeout": closeout,
        "handoff": handoff,
        "delivery": {
            "final": final_delivery,
            "snapshot": snapshot_delivery,
            "early": snapshot_delivery,
        },
    }


__all__ = ["build_live_payload"]
