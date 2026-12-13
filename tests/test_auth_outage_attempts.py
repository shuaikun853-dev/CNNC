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


# ---------------------------------------------------------------------------
# Not every CnncAuthError means "a human must re-login".
#
# The provider raises CnncAuthError for internal/transient conditions too (lock
# contention, refresh deadline, state-file publish, cURL sync, browser startup).
# Those must still STOP the DETAIL sweep after one attempt (no row-by-row page
# hammering), but reporting them as the operator auth outage turns a transient
# failure into MANUAL_REVIEW_REQUIRED and sends the next operator to a pointless
# login.  Stop/refund and "needs a human" are therefore two classifiers.
# ---------------------------------------------------------------------------

TRANSIENT_AUTH_STATUSES = (
    "CNNC_AUTH_REFRESH_IN_PROGRESS",
    "AUTH_REFRESH_DEADLINE_EXCEEDED",
    "CREDENTIAL_PUBLISH_FAILED",
    "CURL_SYNC_FAILED",
    "AUTH_RETRY_FAILED",
    "BROWSER_CONNECT_FAILED",
    "CNNC_WAF_CONTEXT_STALE",
)

DEAD_CREDENTIAL_AUTH_STATUSES = (
    "SSO_LOGIN_REQUIRED",
    "AT_VERIFY_FAILED",
    "OC_NOT_CAPTURED",
    "OC_EXCHANGE_FAILED",
    "WAF_CHALLENGE_FAILED",
    "LOGIN_RECOVERY_FAILED",
    # ``cnnc_auth_core.bootstrap`` raises this exact status with
    # "无任何 CNNC 凭证，请先 login": it is a real manual-login condition, not a
    # transient transport failure.
    "BROWSER_START_FAILED",
)


def test_excluded_status_vocabulary_is_real_provider_statuses():
    """The literal exclusion list must never drift from CnncAuthStatus."""
    from scripts.cnnc_auth_core import CnncAuthStatus

    from app.services.cnnc_auth_outage import (
        AUTH_OUTAGE_EXCLUDED_STATUSES,
        AUTH_OUTAGE_TYPE_NAMES,
    )

    known = {
        value
        for name, value in vars(CnncAuthStatus).items()
        if name.isupper() and isinstance(value, str)
    }
    assert AUTH_OUTAGE_EXCLUDED_STATUSES <= known
    assert AUTH_OUTAGE_TYPE_NAMES <= {"CnncAuthUnavailable", "CnncAuthError"}


def test_transient_auth_statuses_stop_the_sweep_without_a_relogin_demand():
    from scripts.cnnc_auth_core import CnncAuthError

    from app.services.cnnc_auth_outage import (
        auth_outage_type_name_from_error_text,
        is_auth_outage_exception,
    )
    from app.workflows.incremental_price_audit import _safe_error

    for status in TRANSIENT_AUTH_STATUSES:
        exc = CnncAuthError(status, "transient")
        # Stop/refund: the DETAIL sweep aborts after one attempt.
        assert is_auth_outage_exception(exc) is True, status
        # Operator classification: not a dead credential, so no manual re-login.
        assert auth_outage_type_name_from_error_text(_safe_error(exc)) is None, status


def test_dead_credential_auth_statuses_still_require_operator_action():
    from scripts.cnnc_auth_core import CnncAuthError

    from app.services.cnnc_auth_outage import (
        auth_outage_type_name_from_error_text,
        is_auth_outage_exception,
    )
    from app.workflows.incremental_price_audit import _safe_error

    for status in DEAD_CREDENTIAL_AUTH_STATUSES:
        exc = CnncAuthError(status, "dead")
        assert is_auth_outage_exception(exc) is True, status
        assert (
            auth_outage_type_name_from_error_text(_safe_error(exc))
            == "CnncAuthError"
        ), status
    # Unknown/new statuses stay fail-safe: operator attention rather than silent
    # retry loops.
    assert is_auth_outage_exception(CnncAuthError("SOME_NEW_STATUS", "?")) is True
    assert (
        auth_outage_type_name_from_error_text(
            _safe_error(CnncAuthError("SOME_NEW_STATUS", "?"))
        )
        == "CnncAuthError"
    )


def test_persisted_transient_status_is_not_classified_as_auth_outage():
    from app.services.cnnc_auth_outage import auth_outage_type_name_from_error_text

    assert (
        auth_outage_type_name_from_error_text(
            "CnncAuthError: AUTH_REFRESH_DEADLINE_EXCEEDED"
        )
        is None
    )
    assert (
        auth_outage_type_name_from_error_text(
            "CnncAuthError: SSO 登录态已失效，请重新登录"
        )
        == "CnncAuthError"
    )


def test_safe_error_keeps_the_auth_status_but_no_secret():
    from scripts.cnnc_auth_core import CnncAuthError, CnncAuthStatus

    from app.workflows.incremental_price_audit import _safe_error

    text = _safe_error(
        CnncAuthError(CnncAuthStatus.AT_VERIFY_FAILED, "verify failed for AT-SECRET")
    )
    assert text == "CnncAuthError(AT_VERIFY_FAILED)"
    assert "AT-SECRET" not in text
    # An unknown/foreign status token is not persisted verbatim.
    assert _safe_error(CnncAuthError("SOME_FOREIGN_STATUS", "x")) == "CnncAuthError"


def test_auth_unavailable_wrapper_status_reaches_the_durable_classifier():
    """The runtime wrapper must not hide a transient provider status.

    ``_detail_worker`` wraps a token-fetch/verify failure in
    ``CnncAuthUnavailable``.  Persisting only the bare class name would make the
    status check unreachable and every transient failure look like a dead login.
    """
    from app.services.cnnc_auth_outage import auth_outage_type_name_from_error_text
    from app.services.incremental_audit_runtime import CnncAuthUnavailable
    from app.workflows.incremental_price_audit import _safe_error

    transient = CnncAuthUnavailable(
        "CNNC auth unavailable: token fetch failed",
        status="AUTH_REFRESH_DEADLINE_EXCEEDED",
    )
    assert auth_outage_type_name_from_error_text(_safe_error(transient)) is None

    dead = CnncAuthUnavailable("CNNC 认证失败", status="SSO_LOGIN_REQUIRED")
    assert (
        auth_outage_type_name_from_error_text(_safe_error(dead))
        == "CnncAuthUnavailable"
    )


def test_deadline_pause_carries_the_current_business_date(tmp_path, monkeypatch):
    """A date-less pause call can never pass the cross-day re-arm guard."""
    import scripts.cnnc_auth_core as core
    from app.services import customer_prewarm_auth_pause as pause_module

    captured: dict[str, object] = {}

    class _FakePause:
        def __init__(self, path):
            captured["path"] = path

        def pause(self, reason, **kwargs):
            captured["reason"] = reason
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(pause_module, "PrewarmAuthPause", _FakePause)
    monkeypatch.setattr(core, "_shanghai_business_date", lambda: "2026-12-13")

    provider = object.__new__(core.CnncAuthProvider)
    provider.prewarm_pause_path = tmp_path / "pause.json"
    provider._read_state = lambda: {
        "obtained_at": "2026-12-11T01:20:30+00:00",
        "last_failure_at": "2026-12-11T11:20:31+00:00",
    }

    provider._pause_prewarm_on_deadline()

    assert captured["reason"] == "harvest_deadline"
    assert captured["kwargs"]["business_date"] == "2026-12-13"
