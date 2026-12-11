# -*- coding: utf-8 -*-
"""WP7: a CNNC auth outage must not burn the durable terminal detail budget.

One global auth outage (401/3333 surviving a bounded re-verify) is a
*tick-level* condition: it must be classified as retryable/auth-paused, never
as a deterministic per-row failure that converts every touched DETAIL row into
TERMINAL_FAILED.
"""
from __future__ import annotations

import pytest

from app.services import incremental_audit_runtime as runtime_module
from app.workflows import incremental_price_audit as workflow


def test_cnnc_auth_unavailable_is_a_runtime_error():
    assert issubclass(runtime_module.CnncAuthUnavailable, RuntimeError)


def test_auth_outage_is_classified_retryable_not_deterministic():
    auth_exc = runtime_module.CnncAuthUnavailable("CNNC auth unavailable")
    assert workflow._is_retryable_detail_failure(auth_exc) is True
    # Deterministic misconfiguration still goes terminal.
    assert (
        workflow._is_retryable_detail_failure(
            runtime_module.RuntimeConfigurationError("bad config")
        )
        is False
    )


def test_detail_worker_raises_auth_unavailable_when_token_fetch_fails():
    from scripts.cnnc_auth_core import CnncAuthError, CnncAuthStatus

    class DeadProvider:
        def get_access_token(self, **_kwargs):
            raise CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, "dead token")

    detail = runtime_module._detail_worker({}, cnnc_provider=DeadProvider())

    with pytest.raises(runtime_module.CnncAuthUnavailable) as caught:
        detail({"documentId": "DOC-1", "fourCategoryId": "CAT-1"}, 30)

    # The auth status is preserved for operator/evidence classification.
    assert "SSO_LOGIN_REQUIRED" in str(caught.value)


def test_auth_outage_is_not_closeout_unknown_give_up():
    """Closeout classifies the auth outage as ``auth``: one pass -> WAITING_USER.

    The generic ``unknown`` class gives up after two passes and would terminate
    the run; the auth class stops immediately in MANUAL_REVIEW_REQUIRED and
    leaves the durable checkpoint for the next closeout after a manual login.
    """
    from app.services.incremental_audit_closeout import _closeout_failure_class
    from app.workflows.incremental_price_audit import TickSummary

    summary = TickSummary(
        "FAILED", (), {}, {}, None, "CnncAuthUnavailable: SSO_LOGIN_REQUIRED"
    )
    assert _closeout_failure_class(summary) == "auth"
    # `_safe_error` persists the bare type name; a status-suffixed form from a
    # provider error is classified the same way.
    assert (
        _closeout_failure_class(
            TickSummary("FAILED", (), {}, {}, None, "CnncAuthError(status=401)")
        )
        == "auth"
    )
