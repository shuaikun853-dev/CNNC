"""Independent, read-only customer cohort to SaaS monitor coverage.

This is NOT the MySQL commodity_pool status tree. Correlation is strictly
customer.documentId == monitor.commodityId, per STEP_2_MONITOR_STATUS.md.
No business SQL writes, crawling, task submission, or credential rotation.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse
from urllib.request import Request

from app.services.cnnc_saas_snapshot_adapter import (
    CnncSaasSnapshotAdapter, SnapshotFetchPolicy,
)
from scripts.auth_manager import AuthManager
from scripts.cnnc_auth_core import CnncAuthProvider
from scripts.curl_utils import (
    apply_curl_headers, internal_direct_opener, load_curl_command,
)

_ROOT = Path(__file__).resolve().parents[2]
_MAX_CUSTOMERS = 2000
_BATCH_SIZE = 100
_TTL_SECONDS = 300
_LOCK = threading.Lock()
_LAST: tuple[float, dict[str, Any]] | None = None


def classify_customer_coverage(
    customer_rows: Sequence[Mapping[str, Any]],
    monitor_rows: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    """Exactly partition the current customer cohort. Invalid identities fail shut."""
    customer: dict[str, Mapping[str, Any]] = {}
    for row in customer_rows:
        doc_id = str(row.get("documentId") or "").strip()
        if not doc_id or doc_id in customer:
            raise ValueError("duplicate or missing customer documentId")
        customer[doc_id] = row

    matched: dict[str, Mapping[str, Any]] = {}
    for row in monitor_rows:
        doc_id = str(row.get("commodityId") or "").strip()
        if not doc_id or doc_id not in customer or doc_id in matched:
            raise ValueError("unexpected, duplicate, or missing monitor commodityId")
        matched[doc_id] = row

    collecting = collected = other = 0
    for row in matched.values():
        status = str(row.get("isSync") if row.get("isSync") is not None else "").strip()
        if status == "1":
            collected += 1
        elif status == "2":
            collecting += 1
        else:
            other += 1
    result = {
        "cohort_customer_count": len(customer),
        "customer_with_reference_link": sum(bool(str(row.get("referenceLink") or "").strip())
                                           for row in customer.values()),
        "monitor_matched": len(matched),
        "monitor_missing": len(customer) - len(matched),
        "monitor_collecting": collecting,
        "monitor_collected": collected,
        "monitor_other": other,
    }
    assert result["monitor_missing"] + collecting + collected + other == len(customer)
    return result


def _load_monitor_config(auth_manager: AuthManager) -> tuple[dict[str, Any], dict[str, Any]]:
    config = auth_manager.prepare_curl(
        "saas", load_curl_command(_ROOT / "data/saas_zhuangtai.curl"), refresh=False)
    parsed = urlparse(str(config.get("url") or ""))
    if (parsed.hostname or "").lower() != "saasportal.iio.com" or (
        parsed.path != "/improxy/saas/iio2/commodityMonitorResult/query"
    ) or parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("unexpected SaaS monitor endpoint")
    if str(config.get("method") or "POST").upper() != "POST":
        raise ValueError("SaaS monitor must use POST")
    body = json.loads(config["data"])
    if (str(body.get("tenantId")), str(body.get("commodityPoolId"))) != ("188605", "222"):
        raise ValueError("unexpected SaaS monitor scope")
    return config, body


def _read_monitor_batch(
    config: Mapping[str, Any], base_body: Mapping[str, Any], ids: list[str],
) -> list[dict[str, Any]]:
    payload = {**base_body, "page": 1, "limit": 200, "commodityId": " ".join(ids)}
    request = Request(
        str(config["url"]),
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        method="POST",
    )
    apply_curl_headers(request, config["headers"], config["cookie"])
    with internal_direct_opener().open(request, timeout=20) as response:
        decoded = json.loads(response.read(2_000_000).decode("utf-8"))
    if not isinstance(decoded, dict) or str(decoded.get("rspCode")) != "0000":
        raise ValueError("SaaS monitor query failed")
    raw_rows = decoded.get("rows", decoded.get("data", []))
    if isinstance(raw_rows, dict):
        raw_rows = raw_rows.get("rows", raw_rows.get("records"))
    if not isinstance(raw_rows, list) or any(not isinstance(x, dict) for x in raw_rows):
        raise ValueError("malformed SaaS monitor rows")
    if (isinstance(decoded.get("count"), bool) or
            len(raw_rows) != int(decoded["count"])):
        raise ValueError("incomplete SaaS monitor batch")
    return raw_rows


def _read_live() -> dict[str, Any]:
    auth = AuthManager()
    adapter = CnncSaasSnapshotAdapter(
        _ROOT / "data/latest_saas_sameAudit_queryAll.curl",
        _ROOT / "data/latest_cnnc_query.curl",
        auth_manager=auth,
        cnnc_provider=CnncAuthProvider(logger=None),
        cnnc_allow_refresh=False,
        policy=SnapshotFetchPolicy(
            max_attempts_per_page=1, request_timeout_seconds=20,
            max_elapsed_seconds=35,
        ),
    )
    source = adapter.fetch_customer_documents(max_elapsed_seconds=35)
    customers = list(source.customer_rows)
    if source.customer_count != len(customers) or len(customers) > _MAX_CUSTOMERS:
        raise ValueError("incomplete or oversized customer cohort")
    # Check unique IDs before making any SaaS query.
    classify_customer_coverage(customers, [])
    ids = [str(row["documentId"]).strip() for row in customers]
    config, body = _load_monitor_config(auth)
    matches: list[dict[str, Any]] = []
    for i in range(0, len(ids), _BATCH_SIZE):
        matches.extend(_read_monitor_batch(config, body, ids[i:i + _BATCH_SIZE]))
    result = classify_customer_coverage(customers, matches)
    return {
        "status": "ok",
        **result,
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "customer_query_and_saas_monitor_exact_document_ids",
    }


def get_customer_saas_coverage(business_date: str, today: str) -> dict[str, Any]:
    """Bounded 5-minute cache; never project today's live customer list onto a prior date."""
    global _LAST
    if business_date != today:
        return {"status": "historical_unavailable", "cohort_customer_count": None}
    now = time.monotonic()
    if _LAST is not None and now - _LAST[0] < _TTL_SECONDS:
        return dict(_LAST[1])
    with _LOCK:
        now = time.monotonic()
        if _LAST is not None and now - _LAST[0] < _TTL_SECONDS:
            return dict(_LAST[1])
        try:
            result = _read_live()
            ttl_at = now
        except Exception as exc:
            # The panel must never turn an upstream error into business zero.
            result = {"status": "unavailable", "cohort_customer_count": None,
                      "error_type": type(exc).__name__}
            ttl_at = now - _TTL_SECONDS + 60
        _LAST = (ttl_at, result)
        return dict(result)
