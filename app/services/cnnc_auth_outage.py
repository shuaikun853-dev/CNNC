"""Single classification of a tick-level CNNC credential outage (Issue #55 F2).

A 401/3333 that survives the bounded refresh/verify path, a dead SSO session, or
an auth-refresh/exchange failure are all the same *operator* condition: the tick
cannot proceed until a human restores credentials.  The DETAIL stage loop, the
closeout failure classifier and the runtime status projection must classify them
identically, so the provider exception names and the persisted-error-text parsing
live here exactly once.

Two shapes exist:

* an exception object reaching the stage loop -- ``CnncAuthUnavailable`` is the
  runtime wrapper, ``CnncAuthError`` is the provider-side alias that the DETAIL
  refresh/verify path can raise directly (only the first token fetch is wrapped);
* a durable error string written by ``workflow._safe_error`` as
  ``<TypeName>: <diagnostic>`` (e.g. ``CnncAuthUnavailable: ...`` or
  ``CnncAuthError(status=401)``), read by closeout/status after the fact.
"""

from __future__ import annotations

from typing import Any

#: Exception type names that mean "CNNC credentials are unavailable".
AUTH_OUTAGE_TYPE_NAMES = frozenset({"CnncAuthUnavailable", "CnncAuthError"})


def is_auth_outage_exception(exc: BaseException) -> bool:
    """True when ``exc`` is a tick-level CNNC auth outage (not a row failure)."""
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
    """
    text = str(error or "").strip()
    type_name = text.split("(", 1)[0].strip()
    auth_key = type_name.split(":", 1)[0].strip()
    return auth_key if auth_key in AUTH_OUTAGE_TYPE_NAMES else None
