"""Pure durable backend discrimination and exact Batch identity validation."""

from __future__ import annotations

import json
from typing import Any, Mapping

from app.services.batch_zhaoshang_adapter import (
    CONTRACT_VERSION,
    CnncBatchZhaoshangAdapter,
    PreparedBatchJob,
)


def _payload(job: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = job.get("payload_json")
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid durable Zhaoshang payload") from exc
    if not isinstance(value, Mapping):
        raise ValueError("durable Zhaoshang payload must be an object")
    return value


def classify_durable_job_backend(job: Mapping[str, Any]) -> str:
    """Route only from persisted contract and request backend evidence."""
    payload = _payload(job)
    requests = payload.get("requests")
    if not isinstance(requests, list) or not requests or any(
        not isinstance(request, Mapping) for request in requests
    ):
        raise ValueError("durable Zhaoshang requests are missing")
    # Preserve the historical API backend gate without injecting request fields.
    # Actual legacy reconstruction still requires every CrawlRequest field.
    versions = [request.get("backend_version", "legacy-v1") for request in requests]
    contract = payload.get("contract_version")
    if contract == CONTRACT_VERSION:
        return "batch"
    if contract is None and all(version == "legacy-v1" for version in versions):
        return "legacy"
    raise ValueError("durable Zhaoshang backend evidence is inconsistent")


def restore_verified_batch_job(
    job: Mapping[str, Any], *, business_date: str | None = None
) -> PreparedBatchJob:
    """Restore one exact durable Batch slice without auth, HTTP or SQL."""
    if classify_durable_job_backend(job) != "batch":
        raise ValueError("durable remote job is not Batch")
    logical_key = job.get("logical_key")
    payload_hash = job.get("payload_hash")
    if not isinstance(logical_key, str) or not logical_key or not isinstance(
        payload_hash, str
    ) or not payload_hash:
        raise ValueError("durable Batch logical key and payload hash are required")
    prepared = CnncBatchZhaoshangAdapter.restore_job(
        _payload(job), expected_logical_job_key=logical_key,
        expected_payload_sha256=payload_hash,
    )
    if (
        job.get("task_name") != prepared.task_name
        or job.get("mall_key") != prepared.mall_key
        or (business_date is not None and business_date != prepared.business_date)
        or (job.get("business_date") is not None
            and job.get("business_date") != prepared.business_date)
    ):
        raise ValueError("durable Batch row differs from its immutable envelope")
    identity = job.get("remote_identity")
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError("durable Batch remote identity is required")
    CnncBatchZhaoshangAdapter.validate_remote_identity(prepared, identity)
    return prepared


def durable_job_action_capabilities(
    job: Mapping[str, Any], *, business_date: str | None = None
) -> dict[str, bool]:
    """Separate observational capability from legacy-only business actions."""
    closed = {"refresh_progress": False, "reexport": False, "rebuild": False}
    try:
        backend = classify_durable_job_backend(job)
        if backend == "batch":
            restore_verified_batch_job(job, business_date=business_date)
            return {**closed, "refresh_progress": True}
        parts = str(job.get("remote_identity") or "").split("|")
        if len(parts) != 3 or not all(part.strip() for part in parts):
            return closed
        return {"refresh_progress": True, "reexport": True, "rebuild": True}
    except (TypeError, ValueError):
        return closed
