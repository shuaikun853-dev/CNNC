"""Single classification of CNNC credential conditions (Issue #55 F2).

Two related but distinct questions live here:

* **Stop/refund** -- the DETAIL stage must abort the sweep after one attempt and
  refund the durable attempt budget whenever the CNNC auth path is unavailable
  (``CnncAuthUnavailable`` / ``CnncAuthError``).  This is
  :func:`is_auth_outage_exception`.
* **Needs a human** -- only a *dead credential* (SSO session invalid, token
  unverifiable, OC exchange dead, WAF challenge, failed login recovery) means
  the operator must re-authenticate.  Internal/transient provider conditions
  (refresh-lock timeout, refresh deadline, state-file publish, cURL sync,
  browser transport) stop the sweep too but stay ordinary retryable failures.
  This is :func:`auth_outage_type_name_from_error_text`, read by closeout/status
  from the persisted durable error.

A 401/3333 that survives the bounded refresh/verify path is the operator outage;
the DETAIL stage loop, the closeout failure classifier and the runtime status
projection must classify it identically, so the provider exception names and the
persisted-error-text parsing live here exactly once.

Two shapes exist:

* an exception object reaching the stage loop -- ``CnncAuthUnavailable`` is the
  runtime wrapper, ``CnncAuthError`` is the provider-side alias that the DETAIL
  refresh/verify path can raise directly (only the first token fetch is wrapped);
* a durable error string written by ``workflow._safe_error`` as
  ``<TypeName>`` / ``<TypeName>(<STATUS>)`` / ``<TypeName>: <diagnostic>`` (e.g.
  ``CnncAuthUnavailable``, ``CnncAuthError(SSO_LOGIN_REQUIRED)``), read by
  closeout/status after the fact.
"""

from __future__ import annotations

from typing import Any

from scripts.cnnc_auth_core import (
    HEALTHY_AUTH_STATUSES,
    MANUAL_LOGIN_AUTH_STATUSES,
    TRANSIENT_AUTH_STATUSES,
    classify_auth_status,
)

#: Exception type names that mean "the tick-level CNNC auth path is unavailable".
AUTH_OUTAGE_TYPE_NAMES = frozenset({"CnncAuthUnavailable", "CnncAuthError"})

#: ``CnncAuthError.status`` values that are internal/transient conditions.  They
#: still stop the DETAIL sweep (the credential path is unusable for this tick),
#: but they do **not** mean "a human must log in again".  Every member must be a
#: real ``CnncAuthStatus`` value (locked by a regression test).
#: AUTH-07: derived from the single authoritative classifier in
#: ``scripts.cnnc_auth_core`` — never maintain a second status list here.
AUTH_OUTAGE_EXCLUDED_STATUSES = frozenset(TRANSIENT_AUTH_STATUSES)

#: All known statuses (longest first) used to recover an explicit status token
#: embedded in a durable error string before applying the shared classifier.
_KNOWN_STATUSES = tuple(
    sorted(
        HEALTHY_AUTH_STATUSES | MANUAL_LOGIN_AUTH_STATUSES | TRANSIENT_AUTH_STATUSES,
        key=len,
        reverse=True,
    )
)


def is_auth_outage_exception(exc: BaseException) -> bool:
    """True when ``exc`` is a tick-level CNNC auth interruption (not a row failure).

    This is the *stop/refund* classifier used by the DETAIL stage: any
    ``CnncAuthUnavailable``/``CnncAuthError`` must abort the sweep after one
    attempt (no row-by-row hammering) and refund the durable attempt budget.
    Whether the operator must also re-authenticate is decided separately from
    the durable error text by :func:`auth_outage_type_name_from_error_text`.
    """
    if type(exc).__name__ in AUTH_OUTAGE_TYPE_NAMES:
        return True
    # Subclasses of the runtime wrapper stay covered even if renamed.  Imported
    # lazily to keep the workflow/runtime import graph acyclic.
    from app.services.incremental_audit_runtime import CnncAuthUnavailable

    return isinstance(exc, CnncAuthUnavailable)


def auth_outage_type_name_from_error_text(error: Any) -> str | None:
    """Return the auth-outage type name in a persisted error text, else None.

    Accepts the durable forms ``<TypeName>``, ``<TypeName>: <text>`` and
    ``<TypeName>(<args>)``; anything else (including a different failure type)
    yields ``None`` so the generic retryable/permanent classification applies.

    AUTH-07: when the text names a known provider status, the decision is made
    by the shared :func:`scripts.cnnc_auth_core.classify_auth_status` so
    Provider/Dashboard/Closeout/Prewarm always agree.  Only confirmed manual-login
    statuses produce an auth outage; transient/healthy known statuses do not.
    A type-only error with no explicit status stays fail-safe (manual auth
    outage), preserving the historical operator-attention default.
    """
    text = str(error or "").strip()
    type_name = text.split("(", 1)[0].strip()
    auth_key = type_name.split(":", 1)[0].strip()
    if auth_key not in AUTH_OUTAGE_TYPE_NAMES:
        return None
    known_status = next(
        (status for status in _KNOWN_STATUSES if status in text), None
    )
    if known_status is not None:
        return (
            auth_key
            if classify_auth_status(known_status).requires_manual_login
            else None
        )
    return auth_key
