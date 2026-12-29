# -*- coding: utf-8 -*-
"""AUTH-09: Prewarm transient auth recovery regression.

The audit found that unattended prewarm armed the durable ``PrewarmAuthPause``
latch on transient auth failures (``AUTH_RETRY_FAILED`` /
``AUTH_REFRESH_DEADLINE_EXCEEDED`` / ...), so later ticks on the same business
day were blocked by ``_cnnc_auth_read_gate()`` and never re-checked auth.

Contract locked here (real ``cli.main`` / gate / fetchers / ``run_prewarm_scan``
/ ``PrewarmAuthPause``; only external collaborators are faked):

1. A transient failure stops only the current tick (in-process ``defer``) and
   NEVER writes the durable pause latch.
2. The next tick re-checks persisted auth state and auto-resumes the scan once
   auth recovers, without any manual ``resume()``.
3. A genuine ``SSO_LOGIN_REQUIRED`` (or other manual-login status / 401 / 3333)
   still arms the durable latch, which blocks later ticks until manual resume.
4. Unreadable / invalid / missing auth state blocks the current pass only,
   never arms the durable latch, and resumes when the state becomes readable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.services.customer_prewarm_auth_pause import (
    PrewarmAuthPause,
    parse_pause_timestamp,
)
from app.services.customer_prewarm_discovery import intake_documents
from app.services.customer_prewarm_store import CustomerPrewarmStore
from scripts import customer_prewarm_scan as cli
from scripts.cnnc_auth_core import (
    HEALTHY_AUTH_STATUSES,
    MANUAL_LOGIN_AUTH_STATUSES,
    TRANSIENT_AUTH_STATUSES,
    CnncAuthError,
    CnncAuthStatus,
)

BUSINESS_DATE = "2026-12-14"
TOKEN = "AT-20261214-validtoken0123456789"
PAUSE_NAME = "customer_prewarm_auth_pause.json"


def _write_state(state_path: Path, **fields: Any) -> None:
    payload: dict[str, Any] = {
        "schema": 1,
        "access_token": TOKEN,
        "obtained_at": "2026-12-14T00:00:00+00:00",
        "last_status": CnncAuthStatus.OK,
        "last_failure_at": "",
        "failure_type": "",
        "last_verify_at": "2026-12-14T00:00:00+00:00",
    }
    payload.update(fields)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _summary(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class _FakeProvider:
    """Only the public collaborators used by scan CLI / detail fetcher."""

    def __init__(
        self,
        state_path: Path,
        *,
        token: str = TOKEN,
        token_error: BaseException | None = None,
    ) -> None:
        self.state_path = state_path
        self.token = token
        self.token_error = token_error
        self.token_calls = 0
        self.refresh_calls = 0

    def get_access_token(self, **_kwargs: Any) -> str:
        self.token_calls += 1
        if self.token_error is not None:
            raise self.token_error
        return self.token

    def refresh(self, **_kwargs: Any) -> str:
        self.refresh_calls += 1
        raise AssertionError("unattended prewarm must not refresh CNNC auth")

    def get_status(self) -> dict[str, Any]:
        return {"status": CnncAuthStatus.OK}


@dataclass
class _Env:
    runtime_root: Path
    data_root: Path
    state_path: Path
    provider: _FakeProvider
    pause_path: Path


def _make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:
    data_root = tmp_path / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    for name in (
        "detail_request.curl",
        cli.RECOVERY_SAAS_CURL_NAME,
        cli.RECOVERY_CUSTOMER_CURL_NAME,
    ):
        (data_root / name).write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(cli, "PROJECT_DATA_ROOT", data_root)
    monkeypatch.setattr(
        cli,
        "load_curl_command",
        lambda _path: {
            "url": "https://detail.invalid/quasiStandardCommodityDocumentModel/detail",
            "method": "POST",
            "headers": [("access-token", "PLACEHOLDER")],
            "cookie": "",
            "data": "{}",
        },
    )
    monkeypatch.setattr(cli, "load_zhaoshang_mall_mappings", lambda _path: [])
    monkeypatch.setattr(cli, "AuthManager", lambda: object())
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir(parents=True, exist_ok=True)
    state_path = tmp_path / "cnnc_auth_state.json"
    provider = _FakeProvider(state_path)
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: provider)
    return _Env(
        runtime_root=runtime_root,
        data_root=data_root,
        state_path=state_path,
        provider=provider,
        pause_path=runtime_root / PAUSE_NAME,
    )


def _seed_pending(runtime_root: Path, *document_ids: str) -> None:
    store = CustomerPrewarmStore(runtime_root / "customer_prewarm.sqlite3")
    rows = [
        {"documentId": document_id, "fourCategoryId": f"CAT-{document_id}"}
        for document_id in document_ids
    ]
    intake_documents(store, BUSINESS_DATE, rows, source="scanner")


def _install_adapter(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fetches: list[int],
    options: list[dict[str, Any]],
    outcome: BaseException | list[dict[str, Any]],
    before_result: Any | None = None,
):
    class _Adapter:
        def __init__(self, *_args: Any, **kwargs: Any) -> None:
            options.append(dict(kwargs))

        def fetch_customer_documents(self, **_kwargs: Any):
            fetches.append(1)
            if before_result is not None:
                before_result()
            if isinstance(outcome, BaseException):
                raise outcome
            return list(outcome)

    monkeypatch.setattr(cli, "CnncSaasSnapshotAdapter", _Adapter)


def _ok_detail_response() -> dict[str, Any]:
    return {
        "ok": True,
        "http_status": 200,
        "payload": {"data": {"referenceInfos": []}},
        "error": None,
    }


def _install_detail_api(
    monkeypatch: pytest.MonkeyPatch, responses: list[dict[str, Any]]
) -> list[str]:
    calls: list[str] = []
    pending = list(responses)

    def fake_call_detail_api(
        config: dict[str, Any],
        document_id: str,
        four_category_id: str,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        calls.append(document_id)
        if pending:
            return pending.pop(0)
        return {"ok": False, "http_status": 500, "payload": None, "error": "unexpected"}

    monkeypatch.setattr(cli, "call_detail_api", fake_call_detail_api)
    return calls


def _run_cli(
    env: _Env, *extra: str, json_output: Path | None = None
) -> int:
    argv = [
        "--business-date",
        BUSINESS_DATE,
        "--runtime-root",
        str(env.runtime_root),
        *extra,
    ]
    if json_output is not None:
        argv += ["--json-output", str(json_output)]
    return cli.main(argv)


def _fresh_pause(env: _Env) -> PrewarmAuthPause:
    return PrewarmAuthPause(env.pause_path, business_date=BUSINESS_DATE)


def _gate(env: _Env):
    return cli._cnnc_auth_read_gate(_fresh_pause(env), BUSINESS_DATE)


# ---------------------------------------------------------------- scenarios 1-3


def test_prewarm_transient_auth_failure_stops_current_tick_without_durable_pause(
    tmp_path, monkeypatch, capsys
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(env.state_path)
    _seed_pending(env.runtime_root, "DOC-1", "DOC-2")
    fetches: list[int] = []
    options: list[dict[str, Any]] = []
    _install_adapter(
        monkeypatch,
        fetches=fetches,
        options=options,
        outcome=CnncAuthError(CnncAuthStatus.AUTH_RETRY_FAILED, "token fetch timeout"),
    )
    detail_calls = _install_detail_api(monkeypatch, [])
    summary_path = tmp_path / "summary.json"

    exit_code = _run_cli(
        env,
        "--max-documents",
        "2",
        "--customer-recovery-interval-seconds",
        "0",
        json_output=summary_path,
    )

    assert exit_code == 0
    # Scenario 1: first encounter is AUTH_RETRY_FAILED.
    assert len(fetches) == 1
    # Scenario 2: current tick stops before any detail request reaches CNNC.
    assert detail_calls == []
    summary = _summary(summary_path)
    assert any(
        error.get("phase") == "customer_recovery"
        for error in summary.get("phase_errors", [])
    )
    assert summary["cnnc_auth_blocked"] is True
    # Scenario 3: durable pause latch was NOT armed (no file, no tombstone).
    assert not env.pause_path.exists()
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert not armed_path.exists()
    assert _fresh_pause(env).active() is False
    assert summary.get("cnnc_auth_pause_armed") is False


# ---------------------------------------------------------------- scenarios 4-6


def test_prewarm_next_tick_rechecks_auth_and_auto_resumes_after_recovery(
    tmp_path, monkeypatch
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(env.state_path)
    _seed_pending(env.runtime_root, "DOC-1")
    fetches: list[int] = []
    options: list[dict[str, Any]] = []
    _install_adapter(
        monkeypatch,
        fetches=fetches,
        options=options,
        outcome=CnncAuthError(CnncAuthStatus.AUTH_RETRY_FAILED, "token fetch timeout"),
    )
    detail_calls = _install_detail_api(
        monkeypatch, [_ok_detail_response() for _ in range(5)]
    )

    # Tick 1: transient failure; current tick stops; no durable latch.
    assert (
        _run_cli(
            env,
            "--max-documents",
            "2",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert len(fetches) == 1
    assert detail_calls == []
    assert not env.pause_path.exists()

    # Scenario 4: a persisted transient status must not block the next tick's
    # auth re-check (the gate re-reads state, no durable latch).
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.AUTH_RETRY_FAILED,
        failure_type=CnncAuthStatus.AUTH_RETRY_FAILED,
        last_failure_at="2026-12-14T01:00:00+00:00",
    )
    blocked, selected = _gate(env)
    assert blocked is False
    assert selected is env.provider
    assert not env.pause_path.exists()

    # Scenario 5: simulate auth recovery + a new eligible document.
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.REFRESHED,
        obtained_at="2026-12-14T02:00:00+00:00",
        last_failure_at="",
    )
    _seed_pending(env.runtime_root, "DOC-2")
    _install_adapter(monkeypatch, fetches=fetches, options=options, outcome=[])

    # Scenario 6: prewarm auto-resumes without any manual resume() call.
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert len(fetches) == 2
    assert "DOC-2" in detail_calls
    assert not env.pause_path.exists()
    assert _fresh_pause(env).active() is False


# ------------------------------------------------------------------- scenario 7


def test_prewarm_manual_sso_failure_arms_durable_pause_until_manual_resume(
    tmp_path, monkeypatch
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(env.state_path)
    _seed_pending(env.runtime_root, "DOC-1")
    fetches: list[int] = []
    options: list[dict[str, Any]] = []

    def persist_manual_login_state() -> None:
        # 真实 provider 在确认 SSO 失效时会先把状态落盘再抛异常；这里保持同一
        # 契约，供 Prewarm 的“只有持久化状态确认人工登录才 durable pause”检查。
        _write_state(
            env.state_path,
            last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
            failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
            last_failure_at="2026-12-14T01:00:00+00:00",
        )

    _install_adapter(
        monkeypatch,
        fetches=fetches,
        options=options,
        outcome=CnncAuthError(CnncAuthStatus.SSO_LOGIN_REQUIRED, "SSO expired"),
        before_result=persist_manual_login_state,
    )
    detail_calls = _install_detail_api(
        monkeypatch, [_ok_detail_response() for _ in range(5)]
    )

    # Tick 1: true manual login requirement; current tick stops, durable latch
    # is armed with the business date.
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert len(fetches) == 1
    assert detail_calls == []
    assert env.pause_path.is_file()
    payload = json.loads(env.pause_path.read_text(encoding="utf-8"))
    assert payload["paused"] is True
    assert payload["reason"] == "auth_rejected"
    assert payload["business_date"] == BUSINESS_DATE
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert armed_path.is_file()
    assert _fresh_pause(env).active() is True

    # Tick 2: state changes to healthy, but the durable latch still blocks
    # until a manual recovery acknowledgement clears it.
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.REFRESHED,
        obtained_at="2026-12-14T02:00:00+00:00",
        last_failure_at="",
    )
    _seed_pending(env.runtime_root, "DOC-2")
    _install_adapter(monkeypatch, fetches=fetches, options=options, outcome=[])
    summary_path = tmp_path / "tick2.json"
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
            json_output=summary_path,
        )
        == 0
    )
    assert len(fetches) == 1  # recovery not wired while the latch is active
    assert detail_calls == []
    tick2 = _summary(summary_path)
    assert tick2["detail_enabled"] is False
    assert tick2["cnnc_auth_blocked"] is True
    assert tick2["cnnc_auth_pause_armed"] is True

    # Manual recovery acknowledgement, then the next tick resumes the scan.
    assert _fresh_pause(env).resume() is True
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert len(fetches) == 2
    assert "DOC-2" in detail_calls
    assert _fresh_pause(env).active() is False


def test_prewarm_gate_arms_durable_pause_from_persisted_sso_status(
    tmp_path, monkeypatch
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at="2026-12-14T01:00:00+00:00",
    )

    blocked, selected = _gate(env)

    assert blocked is True
    assert selected is None
    payload = json.loads(env.pause_path.read_text(encoding="utf-8"))
    assert payload["paused"] is True
    assert payload["reason"] == "auth_rejected"
    assert payload["business_date"] == BUSINESS_DATE
    assert payload["source_event_at"] == "2026-12-14T01:00:00+00:00"
    assert payload["credential_version"] == "2026-12-14T00:00:00+00:00"
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert armed_path.is_file()

    # State later becomes healthy, but the durable latch persists until manual
    # resume (a last_status change alone must not clear a manual pause).
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.REFRESHED,
        last_failure_at="",
    )
    blocked2, selected2 = _gate(env)
    assert blocked2 is True
    assert selected2 is None

    assert _fresh_pause(env).resume() is True
    blocked3, selected3 = _gate(env)
    assert blocked3 is False
    assert selected3 is env.provider


# --------------------------------------------------------- gate classification


_MATRIX_STATUSES = [
    *[(status, False, False) for status in sorted(HEALTHY_AUTH_STATUSES)],
    ("", False, False),
    *[(status, False, False) for status in sorted(TRANSIENT_AUTH_STATUSES)],
    *[(status, True, True) for status in sorted(MANUAL_LOGIN_AUTH_STATUSES)],
    ("SOME_NEW_STATUS", True, True),
]


@pytest.mark.parametrize(
    "status,expected_blocked,expected_latch",
    _MATRIX_STATUSES,
    ids=[repr(item[0]) for item in _MATRIX_STATUSES],
)
def test_prewarm_gate_status_classification_matrix(
    tmp_path, monkeypatch, status, expected_blocked, expected_latch
):
    env = _make_env(tmp_path, monkeypatch)
    fields: dict[str, Any] = {"last_status": status}
    if status:
        fields["failure_type"] = status
        fields["last_failure_at"] = "2026-12-14T01:00:00+00:00"
    _write_state(env.state_path, **fields)

    blocked, selected = _gate(env)

    assert blocked is expected_blocked
    assert (selected is None) is expected_blocked
    if expected_blocked:
        assert selected is None
    else:
        assert selected is env.provider
    assert env.pause_path.exists() is expected_latch
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert armed_path.exists() is expected_latch
    assert _fresh_pause(env).active() is expected_latch


@pytest.mark.parametrize(
    "last_status",
    [CnncAuthStatus.OK, CnncAuthStatus.REFRESHED],
    ids=["ok", "refreshed"],
)
def test_prewarm_gate_ignores_stale_failure_type_when_last_status_healthy(
    tmp_path, monkeypatch, last_status
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(
        env.state_path,
        last_status=last_status,
        failure_type=CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
        last_failure_at="2026-12-14T01:00:00+00:00",
    )

    blocked, selected = _gate(env)

    assert blocked is False
    assert selected is env.provider
    assert not env.pause_path.exists()


@pytest.mark.parametrize(
    "failure_type,expected_blocked,expected_latch",
    [
        (CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED, False, False),
        (CnncAuthStatus.AUTH_RETRY_FAILED, False, False),
        (CnncAuthStatus.SSO_LOGIN_REQUIRED, True, True),
    ],
)
def test_prewarm_gate_falls_back_to_failure_type_when_last_status_empty(
    tmp_path, monkeypatch, failure_type, expected_blocked, expected_latch
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(
        env.state_path,
        last_status="",
        failure_type=failure_type,
        last_failure_at="2026-12-14T01:00:00+00:00",
    )

    blocked, selected = _gate(env)

    assert blocked is expected_blocked
    assert (selected is None) is expected_blocked
    assert env.pause_path.exists() is expected_latch


# ----------------------------------------------- state unreadable / invalid


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "corrupt_json",
        "invalid_utf8",
        "non_object",
        "directory",
        "state_path_missing",
    ],
)
def test_prewarm_gate_unreadable_or_missing_state_blocks_pass_without_durable_pause(
    tmp_path, monkeypatch, case
):
    env = _make_env(tmp_path, monkeypatch)
    state_path = env.state_path
    raw: bytes | None = None
    if case == "corrupt_json":
        raw = b"{broken"
        state_path.write_bytes(raw)
    elif case == "invalid_utf8":
        raw = b"\xff\xfe\x00not utf-8 access_token AT-SECRET"
        state_path.write_bytes(raw)
    elif case == "non_object":
        raw = b"[1, 2]"
        state_path.write_bytes(raw)
    elif case == "directory":
        state_path.mkdir()
    elif case == "state_path_missing":
        monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: object())

    blocked, selected = _gate(env)

    assert blocked is True
    assert selected is None
    assert not env.pause_path.exists()
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert not armed_path.exists()
    assert _fresh_pause(env).active() is False
    if raw is not None:
        assert state_path.read_bytes() == raw

    if case == "state_path_missing":
        return
    # Repairing the state must resume the next tick without manual resume().
    if case == "directory":
        state_path.rmdir()
    _write_state(state_path, last_status=CnncAuthStatus.OK)
    blocked2, selected2 = _gate(env)
    assert blocked2 is False
    assert selected2 is env.provider


def test_prewarm_scan_unreadable_state_blocks_without_durable_pause_and_recovers(
    tmp_path, monkeypatch
):
    env = _make_env(tmp_path, monkeypatch)
    env.state_path.write_text("{broken", encoding="utf-8")
    _seed_pending(env.runtime_root, "DOC-1")
    fetches: list[int] = []
    options: list[dict[str, Any]] = []
    _install_adapter(monkeypatch, fetches=fetches, options=options, outcome=[])
    detail_calls = _install_detail_api(
        monkeypatch, [_ok_detail_response() for _ in range(5)]
    )
    summary_path = tmp_path / "unreadable.json"

    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
            json_output=summary_path,
        )
        == 0
    )
    summary = _summary(summary_path)
    assert summary["cnnc_auth_blocked"] is True
    assert summary.get("cnnc_auth_pause_armed") is False
    assert detail_calls == []
    assert fetches == []
    assert not env.pause_path.exists()
    assert _fresh_pause(env).active() is False

    # State repaired: next tick auto-resumes without manual resume().
    _write_state(env.state_path)
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert "DOC-1" in detail_calls
    assert not env.pause_path.exists()


# --------------------------------- detail / recovery fetcher classification


@pytest.mark.parametrize(
    "status",
    [
        CnncAuthStatus.AUTH_RETRY_FAILED,
        CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
        CnncAuthStatus.BROWSER_START_FAILED,
        CnncAuthStatus.REFRESH_IN_PROGRESS,
    ],
)
def test_detail_fetcher_transient_token_error_defers_only_current_tick(
    tmp_path, monkeypatch, status
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(
        env.state_path,
        last_status=status,
        failure_type=status,
        last_failure_at="2026-12-14T01:00:00+00:00",
    )
    token_provider = _FakeProvider(
        env.state_path, token_error=CnncAuthError(status, "token unavailable")
    )
    detail_calls = _install_detail_api(monkeypatch, [])
    pause = _fresh_pause(env)
    detail_fetch = cli._build_detail_fetcher(
        {},
        detail_lock_path=tmp_path / "detail.lock",
        detail_timeout=30,
        provider=token_provider,
        auth_pause=pause,
        business_date=BUSINESS_DATE,
    )

    with pytest.raises(CnncAuthError):
        detail_fetch("DOC-1", "CAT-1")

    assert detail_calls == []
    assert pause.active(BUSINESS_DATE) is True
    assert not env.pause_path.exists()
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert not armed_path.exists()
    assert _fresh_pause(env).active() is False
    # Current tick stops: the next document in the same pass makes no request.
    with pytest.raises(RuntimeError, match="auth paused"):
        detail_fetch("DOC-2", "CAT-2")
    assert detail_calls == []


@pytest.mark.parametrize(
    "status,expected_durable",
    [
        (CnncAuthStatus.AUTH_RETRY_FAILED, False),
        (CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED, False),
        (CnncAuthStatus.BROWSER_START_FAILED, False),
        (CnncAuthStatus.CNNC_WAF_CONTEXT_STALE, False),
        (CnncAuthStatus.REFRESH_IN_PROGRESS, False),
        (CnncAuthStatus.SSO_LOGIN_REQUIRED, True),
        (CnncAuthStatus.AT_VERIFY_FAILED, True),
        (CnncAuthStatus.OC_NOT_CAPTURED, True),
    ],
)
def test_customer_recovery_fetch_classification(
    tmp_path, monkeypatch, status, expected_durable
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(
        env.state_path,
        last_status=status,
        failure_type=status,
        last_failure_at="2026-12-14T01:00:00+00:00",
    )
    fetches: list[int] = []
    options: list[dict[str, Any]] = []
    _install_adapter(
        monkeypatch,
        fetches=fetches,
        options=options,
        outcome=CnncAuthError(status, "request failed"),
    )
    pause = _fresh_pause(env)
    recovery_fetch = cli._build_customer_recovery_fetch(
        30, pause, business_date=BUSINESS_DATE
    )
    assert recovery_fetch is not None

    with pytest.raises(CnncAuthError):
        recovery_fetch()

    assert pause.active(BUSINESS_DATE) is True
    assert env.pause_path.exists() is expected_durable
    armed_path = env.pause_path.with_name(env.pause_path.name + ".armed")
    assert armed_path.exists() is expected_durable
    assert _fresh_pause(env).active() is expected_durable
    assert options[0]["cnnc_allow_refresh"] is False

    detail_fetch = cli._build_detail_fetcher(
        {},
        detail_lock_path=tmp_path / "detail.lock",
        detail_timeout=30,
        provider=None,
        auth_pause=pause,
        business_date=BUSINESS_DATE,
    )
    with pytest.raises(RuntimeError, match="auth paused"):
        detail_fetch("DOC-1", "CAT-1")


def test_prewarm_detail_401_arms_manual_pause_and_blocks_next_tick(
    tmp_path, monkeypatch
):
    env = _make_env(tmp_path, monkeypatch)
    _write_state(env.state_path)
    _seed_pending(env.runtime_root, "DOC-1")
    fetches: list[int] = []
    options: list[dict[str, Any]] = []
    _install_adapter(monkeypatch, fetches=fetches, options=options, outcome=[])
    detail_calls = _install_detail_api(
        monkeypatch,
        [
            {"ok": False, "http_status": 401, "payload": None, "error": "HTTP 401"},
            *[_ok_detail_response() for _ in range(5)],
        ],
    )

    # Tick 1: real 401 is direct manual evidence -> durable latch.
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert detail_calls == ["DOC-1"]
    assert env.pause_path.is_file()
    payload = json.loads(env.pause_path.read_text(encoding="utf-8"))
    assert payload["paused"] is True
    assert payload["reason"] == "auth_rejected"
    assert payload["business_date"] == BUSINESS_DATE

    # Tick 2: durable latch blocks even though the state file says OK.
    _seed_pending(env.runtime_root, "DOC-2")
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert detail_calls == ["DOC-1"]
    assert len(fetches) == 1

    # Tick 3: manual resume clears the latch and the scan resumes.
    assert _fresh_pause(env).resume() is True
    assert (
        _run_cli(
            env,
            "--max-documents",
            "10",
            "--customer-recovery-interval-seconds",
            "0",
        )
        == 0
    )
    assert "DOC-2" in detail_calls
    assert len(fetches) == 2
    assert _fresh_pause(env).active() is False


def test_direct_401_pause_fence_uses_rejection_time_not_stale_state_event(
    tmp_path, monkeypatch
):
    """401 未写 state：暂停围栏必须是 401 发生时刻，不能用旧的 state 失败时间。"""
    env = _make_env(tmp_path, monkeypatch)
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.OK,
        last_failure_at="2026-12-14T01:00:00+00:00",
        last_verify_at="2026-12-14T02:00:00+00:00",
    )
    _install_detail_api(
        monkeypatch,
        [{"ok": False, "http_status": 401, "payload": None, "error": "HTTP 401"}],
    )
    pause = _fresh_pause(env)
    detail_fetch = cli._build_detail_fetcher(
        {},
        detail_lock_path=tmp_path / "detail.lock",
        detail_timeout=30,
        provider=env.provider,
        auth_pause=pause,
        business_date=BUSINESS_DATE,
    )

    response = detail_fetch("DOC-1", "CAT-1")

    assert response["ok"] is False
    payload = json.loads(env.pause_path.read_text(encoding="utf-8"))
    source = parse_pause_timestamp(payload["source_event_at"])
    assert source is not None
    assert source > datetime.now(UTC) - timedelta(minutes=5)
    # 旧 last_verify_at（2026-12-14T02:00）早于本次 401，不得自动解除暂停。
    blocked, selected = cli._cnnc_auth_read_gate(_fresh_pause(env), BUSINESS_DATE)
    assert blocked is True
    assert selected is None
