"""Pure customer actual-observation growth watch for 17:00-18:00 Shanghai.

This is intentionally separate from ``saas_flow_diagnostic.evaluate_growth``:
the old customer-vs-SaaS LAG indicator remains unchanged.  This rule compares
trusted customer observations only and never claims that "no new high" proves
zero new customer IDs between samples.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
TRUSTED_SOURCE_LABELS = frozenset({"incremental-runtime"})
OBSERVATION_MAX_AGE_SECONDS = 600
STALL_SECONDS = 900
WINDOW_START = time(17, 0)
WINDOW_END = time(18, 0)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_aware(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _hm(value: datetime) -> str:
    return value.astimezone(SHANGHAI).strftime("%H:%M")


def _trusted(raw: Any, *, business_date: str, now: datetime):
    """Return ``(candidate, status)`` where status is trusted/future/invalid."""

    if not isinstance(raw, Mapping):
        return None, "invalid"
    evidence = raw.get("evidence")
    if not isinstance(evidence, Mapping):
        encoded = raw.get("evidence_json")
        if isinstance(encoded, str):
            try:
                evidence = json.loads(encoded)
            except (ValueError, TypeError):
                return None, "invalid"
        else:
            evidence = raw
    if not isinstance(evidence, Mapping):
        return None, "invalid"
    count = evidence.get("customer_count")
    if not _is_int(count) or count < 0:
        return None, "invalid"
    observed = _parse_aware(evidence.get("customer_observed_at"))
    if observed is None:
        return None, "invalid"
    local_day = observed.astimezone(SHANGHAI).date().isoformat()
    if local_day != business_date:
        return None, "invalid"
    if observed > now:
        return None, "future"
    if str(evidence.get("source_label") or "").strip() not in TRUSTED_SOURCE_LABELS:
        return None, "invalid"
    if evidence.get("snapshot_observation_provable") is not True:
        return None, "invalid"
    # Explicit partial/drift/failed collection evidence is never usable.
    for flag in (
        "partial", "failed", "read_failed", "drift", "snapshot_drift",
        "consistency_failed", "incomplete",
    ):
        if evidence.get(flag) is True:
            return None, "invalid"
    if evidence.get("complete") is False:
        return None, "invalid"
    digest = evidence.get("customer_content_digest")
    if not isinstance(digest, str) or not digest.strip():
        return None, "invalid"
    pages = evidence.get("pages")
    if not isinstance(pages, list):
        return None, "invalid"
    customer_pages = [
        page for page in pages
        if isinstance(page, Mapping) and page.get("side") == "customer"
    ]
    if not customer_pages:
        return None, "invalid"
    row_total = 0
    for expected_page, page in enumerate(customer_pages, 1):
        page_number = page.get("page")
        row_count = page.get("row_count")
        page_total = page.get("count")
        payload_digest = page.get("payload_digest")
        if (
            not _is_int(page_number) or page_number != expected_page
            or not _is_int(row_count) or row_count < 0
            or not _is_int(page_total) or page_total < 0
            or page_total != count
            or not isinstance(payload_digest, str) or not payload_digest.strip()
        ):
            return None, "invalid"
        row_total += row_count
        if row_total > count:
            return None, "invalid"
    if row_total != count:
        return None, "invalid"
    basis = str(evidence.get("consistency_basis") or "")
    if "count" not in basis or "payload_digest" not in basis:
        return None, "invalid"
    return {
        "customer_count": count,
        "observed_at": observed,
        "evidence_version": "cust-" + digest[:20],
        "content_digest": digest,
    }, "trusted"


def _result_template(business_date: str, now: datetime, window: str) -> dict[str, Any]:
    day = datetime.fromisoformat(business_date).date()
    start = datetime.combine(day, WINDOW_START, SHANGHAI)
    end = datetime.combine(day, WINDOW_END, SHANGHAI)
    return {
        "business_date": business_date,
        "state": "UNKNOWN",
        "window": window,
        "reason_code": "",
        "customer_count": None,
        "baseline_count": None,
        "baseline_at": None,
        "high_water_count": None,
        "last_new_high_at": None,
        "last_increase_at": None,
        "latest_observed_at": None,
        "confirmed_seconds": None,
        "age_seconds": None,
        "stale": False,
        "window_start_at": start.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "window_end_at": end.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "next_stall_at": None,
        "next_observation_expiry_at": None,
        "trusted_observation_count": 0,
        "excluded_future": 0,
        "invalid_evidence_count": 0,
        "text": "",
    }


def evaluate_customer_growth_watch(
    observations: Sequence[Mapping[str, Any]],
    *,
    business_date: str,
    now: datetime,
    read_error: str | None = None,
    collection_failed: bool = False,
) -> dict[str, Any]:
    """Evaluate trusted, timezone-aware same-day observations.

    The caller passes ``now`` explicitly (tests use a controlled clock).  The
    function performs no I/O and returns only JSON-safe values.
    """

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    try:
        day = datetime.fromisoformat(str(business_date)).date()
        if day.isoformat() != str(business_date):
            raise ValueError("not ISO date")
    except ValueError as exc:
        raise ValueError("business_date must be a valid YYYY-MM-DD date") from exc
    start = datetime.combine(day, WINDOW_START, SHANGHAI).astimezone(timezone.utc)
    end = datetime.combine(day, WINDOW_END, SHANGHAI).astimezone(timezone.utc)
    inside = start <= now < end
    result = _result_template(str(business_date), now, "IN_WINDOW" if inside else "OUTSIDE")
    if not inside:
        # Only the warning is time-limited. Counts remain visible all day.
        valid = [entry for raw in observations or []
                 if (entry := _trusted(raw, business_date=business_date, now=now)[0])]
        if valid and not read_error:
            last = max(valid, key=lambda item: item["observed_at"])
            at = last["observed_at"]
            if len({(item["customer_count"], item["content_digest"]) for item in valid
                    if item["observed_at"] == at}) == 1:
                result.update(customer_count=last["customer_count"], latest_observed_at=_iso(at),
                              age_seconds=(now-at).total_seconds())
        result.update(
            state="OUTSIDE", reason_code="OUTSIDE_1700_1800_WINDOW",
            text="当前不在 17:00–18:00 客户增长观察窗口",
        )
        return result
    if read_error:
        result.update(
            state="UNKNOWN", reason_code="OBSERVATION_READ_FAILED",
            text="客户观察证据读取失败，无法判断",
        )
        return result

    invalid_times = []
    candidates: list[dict[str, Any]] = []
    for raw in observations or []:
        candidate, status = _trusted(raw, business_date=str(business_date), now=now)
        if status == "future":
            result["excluded_future"] += 1
        elif status == "invalid":
            result["invalid_evidence_count"] += 1
            evidence = raw.get("evidence", raw) if isinstance(raw, Mapping) else {}
            observed = _parse_aware(evidence.get("customer_observed_at")) if isinstance(evidence, Mapping) else None
            if observed is None or (observed <= now and observed.astimezone(SHANGHAI).date() == day):
                invalid_times.append(observed)
        elif candidate is not None:
            candidates.append(candidate)

    if candidates and invalid_times:
        latest_valid = max(item["observed_at"] for item in candidates)
        collection_failed = collection_failed or any(at is None or at >= latest_valid for at in invalid_times)
    if collection_failed:
        # Preserve the latest trusted observation only as historical context.
        if candidates:
            latest = max(candidates, key=lambda item: item["observed_at"])
            result.update(
                customer_count=latest["customer_count"],
                latest_observed_at=_iso(latest["observed_at"]),
            )
        result.update(
            state="UNKNOWN", reason_code="LATEST_COLLECTION_FAILED",
            text="最新一次客户采集明确失败，无法判断是否创新高",
        )
        return result
    if not candidates:
        result.update(
            state="UNKNOWN", reason_code="NO_TRUSTED_OBSERVATION",
            text="17:00–18:00 窗口内暂无可用客户观察证据",
        )
        return result

    by_time: dict[datetime, dict[tuple[int, str], dict[str, Any]]] = {}
    for candidate in candidates:
        variants = by_time.setdefault(candidate["observed_at"], {})
        variants[(candidate["customer_count"], candidate["content_digest"])] = candidate
    for variants in by_time.values():
        if len(variants) > 1:
            result.update(
                state="UNKNOWN", reason_code="SAME_TIME_EVIDENCE_CONFLICT",
                text="同一观察时刻存在冲突的客户数证据，无法判断",
            )
            return result
    series = sorted(
        (next(iter(variants.values())) for variants in by_time.values()),
        key=lambda item: item["observed_at"],
    )
    result["trusted_observation_count"] = len(series)
    first = series[0]
    baseline_count = first["customer_count"]
    high_water = baseline_count
    high_water_at = first["observed_at"]
    last_increase: datetime | None = None
    for item in series[1:]:
        if item["customer_count"] > high_water:
            high_water = item["customer_count"]
            high_water_at = item["observed_at"]
            last_increase = item["observed_at"]
    latest = series[-1]
    age = (now - latest["observed_at"]).total_seconds()
    result.update(
        customer_count=latest["customer_count"],
        baseline_count=baseline_count,
        baseline_at=_iso(first["observed_at"]),
        high_water_count=high_water,
        last_new_high_at=_iso(high_water_at),
        last_increase_at=_iso(last_increase) if last_increase else None,
        latest_observed_at=_iso(latest["observed_at"]),
        age_seconds=int(age) if age.is_integer() else round(age, 3),
    )
    if age > OBSERVATION_MAX_AGE_SECONDS:
        result.update(
            state="UNKNOWN", reason_code="LATEST_OBSERVATION_STALE",
            stale=True, confirmed_seconds=None, next_stall_at=None,
            next_observation_expiry_at=_iso(
                latest["observed_at"] + timedelta(seconds=OBSERVATION_MAX_AGE_SECONDS)
            ),
            text=f"截至 {_hm(latest['observed_at'])}，最新可信观察已超过 10 分钟，无法判断",
        )
        return result
    confirmed = (latest["observed_at"] - high_water_at).total_seconds()
    confirmed_int = int(confirmed) if confirmed.is_integer() else round(confirmed, 3)
    stall_at = high_water_at + timedelta(seconds=STALL_SECONDS)
    expiry_at = latest["observed_at"] + timedelta(seconds=OBSERVATION_MAX_AGE_SECONDS)
    minutes = int(confirmed // 60)
    stalled = confirmed >= STALL_SECONDS
    result.update(
        state="STALLED" if stalled else "NORMAL",
        reason_code="NO_NEW_HIGH_900_SECONDS" if stalled else "WATCHING",
        confirmed_seconds=confirmed_int,
        next_stall_at=_iso(stall_at),
        next_observation_expiry_at=_iso(expiry_at),
        text=(
            f"截至 {_hm(latest['observed_at'])}，已 {minutes} 分钟未观察到客户数新高"
        ),
    )
    return result


def read_snapshot_observations(
    state_path: Path | str, business_date: str
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read raw snapshot evidence with a read-only URI; corrupt evidence is fatal."""

    path = Path(state_path)
    if not path.is_file():
        return [], None
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        try:
            rows = connection.execute(
                """SELECT s.observed_at AS observed_at, s.evidence_json AS evidence_json
                   FROM snapshots s JOIN daily_runs r ON r.id=s.run_id
                   WHERE r.business_date=? ORDER BY s.observed_at, s.id""",
                (business_date,),
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return None, type(exc).__name__
    observations: list[dict[str, Any]] = []
    for observed_at, evidence_json in rows:
        try:
            evidence = json.loads(str(evidence_json or ""))
        except (ValueError, TypeError):
            return None, "ObservationEvidenceCorrupt"
        if not isinstance(evidence, dict):
            return None, "ObservationEvidenceCorrupt"
        observations.append({"observed_at": str(observed_at), "evidence": evidence})
    return observations, None


def read_customer_growth_watch(
    state_path: Path | str,
    business_date: str,
    *,
    now: datetime,
    collection_failed: bool = False,
) -> dict[str, Any]:
    """Read persisted snapshots with a read-only URI and apply the pure rule."""

    observations, read_error = read_snapshot_observations(state_path, business_date)
    return evaluate_customer_growth_watch(
        observations or [], business_date=business_date, now=now,
        read_error=read_error,
        collection_failed=collection_failed,
    )


__all__ = [
    "OBSERVATION_MAX_AGE_SECONDS",
    "STALL_SECONDS",
    "TRUSTED_SOURCE_LABELS",
    "evaluate_customer_growth_watch",
    "read_customer_growth_watch",
    "read_snapshot_observations",
]
