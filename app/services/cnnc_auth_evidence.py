"""Read-only, non-secret evidence classification for human login reminders.

This never calls a probe, refresh, browser or network service.  It consumes only
the already persisted auth state and fails closed to ``indeterminate`` whenever
the state cannot prove a terminal authentication rejection or a verified
healthy credential.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping

from scripts.cnnc_auth_core import (
    CnncAuthStatus,
    HEALTHY_AUTH_STATUSES,
    STATE_OK,
    credential_version,
    is_access_token,
)


CONFIRMED_INVALID = "confirmed_invalid"
VERIFIED_HEALTHY = "verified_healthy"
INDETERMINATE = "indeterminate"

# Deliberately narrower than MANUAL_LOGIN_AUTH_STATUSES: missing credentials,
# bootstrap-only, WAF/transport, exchange/OC capture, transient refresh/sync
# failures and unknown statuses are not proof that an existing credential was
# rejected by authentication.
_CONFIRMED_TERMINAL_STATUSES = frozenset(
    {CnncAuthStatus.SSO_LOGIN_REQUIRED}
)


@dataclass(frozen=True)
class AuthEvidence:
    classification: str
    evidence_version: str
    reason_code: str
    source: str = "persisted_auth_state_v1"
    status: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "classification": self.classification,
            "evidence_version": self.evidence_version,
            "reason_code": self.reason_code,
            "source": self.source,
            "status": self.status,
        }


def _evidence_version(state: Mapping[str, Any], classification: str, reason: str) -> str:
    material = {
        "credential": credential_version(dict(state)),
        "classification": classification,
        "status": str(state.get("last_status") or ""),
        "last_failure_at": str(state.get("last_failure_at") or ""),
        "failure_type": str(state.get("failure_type") or ""),
        "failure_count": state.get("failure_count") if isinstance(state.get("failure_count"), int) else 0,
        "last_verify_at": str(state.get("last_verify_at") or ""),
        "last_refresh_at": str(state.get("last_refresh_at") or ""),
        "obtained_at": str(state.get("obtained_at") or ""),
        "reason": reason,
    }
    digest = hashlib.sha256(
        json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]
    return "aev-" + digest


def classify_persisted_auth_evidence(
    state: Mapping[str, Any] | None,
    *,
    condition: str = STATE_OK,
) -> AuthEvidence:
    current: Mapping[str, Any] = state if isinstance(state, Mapping) else {}
    status = str(current.get("last_status") or "").strip()
    raw = current.get("access_token")
    token_present = isinstance(raw, str) and is_access_token(raw.strip())
    if condition != STATE_OK or not current:
        return AuthEvidence(
            INDETERMINATE,
            _evidence_version(current, INDETERMINATE, "STATE_NOT_PROVEN"),
            "STATE_NOT_PROVEN",
            status=status,
        )
    if token_present and status in _CONFIRMED_TERMINAL_STATUSES:
        reason = "PERSISTED_TERMINAL_AUTH_REJECTION"
        return AuthEvidence(
            CONFIRMED_INVALID,
            _evidence_version(current, CONFIRMED_INVALID, reason),
            reason,
            status=status,
        )
    if token_present and status in HEALTHY_AUTH_STATUSES and (
        status == CnncAuthStatus.REFRESHED or bool(str(current.get("last_verify_at") or "").strip())
    ):
        reason = "PERSISTED_VERIFIED_HEALTHY"
        return AuthEvidence(
            VERIFIED_HEALTHY,
            _evidence_version(current, VERIFIED_HEALTHY, reason),
            reason,
            status=status,
        )
    reason = (
        "NO_PERSISTED_CREDENTIAL"
        if not token_present
        else "NON_TERMINAL_OR_UNKNOWN_STATUS"
    )
    return AuthEvidence(
        INDETERMINATE,
        _evidence_version(current, INDETERMINATE, reason),
        reason,
        status=status,
    )


__all__ = [
    "AuthEvidence",
    "CONFIRMED_INVALID",
    "INDETERMINATE",
    "VERIFIED_HEALTHY",
    "classify_persisted_auth_evidence",
]
