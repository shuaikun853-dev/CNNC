"""Shared threshold for conclusive unknown-submit reconciliation."""
from __future__ import annotations

from typing import Any, Mapping

from app.services.page_price_semantics import remote_post_evidence_confirmed


RECONCILE_DEAD_THRESHOLD = 4


def submit_absence_ready(job: Mapping[str, Any]) -> bool:
    return (
        str(job.get("state") or job.get("remote_state") or "") == "SUBMIT_UNKNOWN"
        and remote_post_evidence_confirmed(job)
        and not str(job.get("remote_identity") or "").strip()
        and not str(job.get("reconcile_diagnostic") or "").strip()
        and not str(job.get("manual_error") or "").strip()
        and not str(job.get("retryable_error") or "").strip()
        and int(job.get("recovery_attempts") or 0) >= RECONCILE_DEAD_THRESHOLD
    )
