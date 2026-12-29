# -*- coding: utf-8 -*-
"""AUD-02 回归：Prewarm 不得把“当前调用禁止 bootstrap”误判为人工登录并永久暂停。

第三轮独立审计确认：state 无 Token 且 last_status=AUTH_RETRY_FAILED、cURL 中
已有合法 Token 时，``get_access_token(allow_bootstrap=False)`` 抛出
``SSO_LOGIN_REQUIRED``，Prewarm 仅凭该异常创建 durable pause；随后
``preflight_check()`` 明明能从 cURL 成功发布 Token，下一次 Prewarm 仍被暂停。

本文件通过真实 ``CnncAuthProvider`` + 真实 ``PrewarmAuthPause`` + 真实
``cli.main`` / ``run_prewarm_scan`` 验证完整业务链路：

* 第一次 Prewarm：不创建 durable pause；当前 pass 正确 defer；
* preflight 从 cURL 成功发布 Token 后；
* 下一次 Prewarm：自动恢复并正常执行 detail 请求；
* 旧的过期 durable pause 在 preflight 成功发布新 Token 后被解除。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services.customer_prewarm_auth_pause import PrewarmAuthPause
from app.services.customer_prewarm_discovery import intake_documents
from app.services.customer_prewarm_store import CustomerPrewarmStore
from scripts import customer_prewarm_scan as cli
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

BUSINESS_DATE = "2026-12-16"
TOKEN = "AT-20261216-prewarmtoken01234567"
PAUSE_NAME = "customer_prewarm_auth_pause.json"
DETAIL_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/detail"
)


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _write_curl(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "curl '%s' -b 'a=1; token=%s; b=2' -H 'access-token: %s' --data-raw '{}'"
        % (DETAIL_URL, token, token),
        encoding="utf-8",
    )
    return path


def _write_state(path: Path, **fields: Any) -> None:
    payload: dict[str, Any] = {
        "schema": 1,
        "last_status": CnncAuthStatus.AUTH_RETRY_FAILED,
        "failure_type": CnncAuthStatus.AUTH_RETRY_FAILED,
        "last_failure_at": datetime.now(timezone.utc).isoformat(),
        "last_error": "cURL token read failed",
    }
    payload.update(fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class _Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.data_root = tmp_path / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.curl = _write_curl(self.data_root / "detail_request.curl", TOKEN)
        self.runtime_root = tmp_path / "runtime"
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        self.state_path = tmp_path / "auth" / "cnnc_auth_state.json"
        self.pause_path = self.runtime_root / PAUSE_NAME
        self.provider = CnncAuthProvider(
            state_path=self.state_path,
            ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
            curl_files=(self.curl,),
            harvest_func=lambda **_kwargs: (_ for _ in ()).throw(
                AssertionError("prewarm must not harvest")
            ),
            exchange_func=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("prewarm must not exchange")
            ),
            verify_func=lambda _at, timeout=30.0: True,
            opener=_NoNetworkOpener(),
            lock_wait_seconds=5.0,
            prewarm_pause_path=self.pause_path,
        )
        self.detail_calls: list[tuple[str, str]] = []

        def fake_call_detail_api(
            _config: dict[str, Any],
            document_id: str,
            four_category_id: str,
            timeout: float = 30.0,
        ) -> dict[str, Any]:
            self.detail_calls.append((document_id, four_category_id))
            return {
                "ok": True,
                "http_status": 200,
                "payload": {"data": {"referenceInfos": []}},
                "error": None,
            }

        monkeypatch.setattr(cli, "PROJECT_DATA_ROOT", self.data_root)
        monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: self.provider)
        monkeypatch.setattr(cli, "load_zhaoshang_mall_mappings", lambda _path: [])
        monkeypatch.setattr(cli, "call_detail_api", fake_call_detail_api)
        self.monkeypatch = monkeypatch

    def seed_pending(self, *document_ids: str) -> None:
        store = CustomerPrewarmStore(
            self.runtime_root / "customer_prewarm.sqlite3"
        )
        intake_documents(
            store,
            BUSINESS_DATE,
            [
                {"documentId": document_id, "fourCategoryId": f"CAT-{document_id}"}
                for document_id in document_ids
            ],
            source="scanner",
        )

    def fresh_pause(self) -> PrewarmAuthPause:
        return PrewarmAuthPause(self.pause_path, business_date=BUSINESS_DATE)

    def run_cli(self, *, json_output: Path) -> int:
        return cli.main(
            [
                "--business-date",
                BUSINESS_DATE,
                "--runtime-root",
                str(self.runtime_root),
                "--max-documents",
                "10",
                "--customer-recovery-interval-seconds",
                "0",
                "--json-output",
                str(json_output),
            ]
        )


def test_prewarm_transient_no_token_state_defers_pass_without_durable_pause_then_recovers(
    tmp_path, monkeypatch
):
    env = _Env(tmp_path, monkeypatch)
    _write_state(env.state_path)  # 无 access_token，last_status=AUTH_RETRY_FAILED
    env.seed_pending("DOC-1")

    # 第一次 Prewarm：当前调用禁止 bootstrap 不得被当成人工登录。
    first_summary_path = tmp_path / "first.json"
    assert env.run_cli(json_output=first_summary_path) == 0
    first = json.loads(first_summary_path.read_text(encoding="utf-8"))
    assert env.detail_calls == []
    assert first["documents_processed"] >= 1
    assert first["detail_failures"] >= 1
    assert first["cnnc_auth_blocked"] is True  # 当前 pass deferred
    assert first["cnnc_auth_pause_armed"] is False
    assert not env.pause_path.exists()
    assert not env.fresh_pause().armed_path.exists()
    assert env.fresh_pause().durable_active(BUSINESS_DATE) is False

    # 随后 preflight 从合法 cURL 成功 bootstrap 并发布 Token。
    assert env.provider.preflight_check() == CnncAuthStatus.OK
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN
    assert state["last_status"] == CnncAuthStatus.OK
    assert state["last_failure_at"] == ""

    # 下一次 Prewarm：无需人工 resume() 自动恢复，detail 正常执行。
    env.seed_pending("DOC-2")
    second_summary_path = tmp_path / "second.json"
    assert env.run_cli(json_output=second_summary_path) == 0
    second = json.loads(second_summary_path.read_text(encoding="utf-8"))
    assert second["cnnc_auth_blocked"] is False
    assert second["cnnc_auth_pause_armed"] is False
    assert env.detail_calls, "Prewarm should resume detail processing"
    assert all(doc in {"DOC-1", "DOC-2"} for doc, _cat in env.detail_calls)
    assert not env.pause_path.exists()


def test_preflight_successful_token_publish_clears_stale_durable_pause(
    tmp_path, monkeypatch
):
    env = _Env(tmp_path, monkeypatch)
    failure_at = datetime.now(timezone.utc).isoformat()
    _write_state(
        env.state_path,
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at=failure_at,
    )
    # 旧的人工登录暂停（时间戳来自同一持久化失败事件）。
    pause = env.fresh_pause()
    assert pause.pause(
        "auth_rejected",
        event_at=failure_at,
        credential_version="",
        business_date=BUSINESS_DATE,
    ) is True
    assert pause.durable_active(BUSINESS_DATE) is True
    env.seed_pending("DOC-1")

    # preflight 成功从 cURL 发布新 Token 后，过期暂停必须被解除。
    assert env.provider.preflight_check() == CnncAuthStatus.OK
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    assert state["access_token"] == TOKEN
    assert state["last_status"] == CnncAuthStatus.OK
    assert env.fresh_pause().durable_active(BUSINESS_DATE) is False

    # 下一次 Prewarm 正常执行（不是永久暂停，也不需要人工 resume）。
    summary_path = tmp_path / "after-recovery.json"
    assert env.run_cli(json_output=summary_path) == 0
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["cnnc_auth_blocked"] is False
    assert summary["cnnc_auth_pause_armed"] is False
    assert env.detail_calls


def test_gate_auto_resumes_stale_manual_pause_after_newer_successful_verify(
    tmp_path, monkeypatch
):
    """即使 provider 实例不知道 pause 路径，持久化验证证据也能阻止永久暂停。"""
    state_path = tmp_path / "auth" / "state.json"
    provider = type("Provider", (), {"state_path": state_path})()
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: provider)
    failure_at = "2026-12-16T01:00:00+00:00"
    _write_state(
        state_path,
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at=failure_at,
    )
    pause_path = tmp_path / "runtime" / PAUSE_NAME
    pause = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
    assert pause.arm(
        "auth_rejected",
        event_at=failure_at,
        credential_version="",
        business_date=BUSINESS_DATE,
    ).value == "armed"
    assert pause.durable_active(BUSINESS_DATE) is True

    # 持久化状态已由新的 Token + 更晚的成功验证确认恢复。
    _write_state(
        state_path,
        access_token=TOKEN,
        obtained_at="2026-12-16T02:00:00+00:00",
        last_status=CnncAuthStatus.OK,
        last_failure_at="",
        last_verify_at="2026-12-16T02:00:01+00:00",
    )
    fresh = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
    blocked, selected = cli._cnnc_auth_read_gate(fresh, BUSINESS_DATE)

    assert blocked is False
    assert selected is provider
    assert fresh.durable_active(BUSINESS_DATE) is False


def test_detail_fetcher_never_arms_pause_without_persisted_manual_status(
    tmp_path, monkeypatch
):
    """AUD-02：持久化状态缺失时，仅凭 get_access_token 异常不得建 durable 暂停。"""
    class _Provider:
        state_path = tmp_path / "missing-state.json"

        def get_access_token(self, **_kwargs: Any) -> str:
            raise CnncAuthError(
                CnncAuthStatus.SSO_LOGIN_REQUIRED, "unattended bootstrap disabled"
            )

    pause = PrewarmAuthPause(
        tmp_path / "runtime" / PAUSE_NAME, business_date=BUSINESS_DATE
    )
    detail_fetch = cli._build_detail_fetcher(
        {"url": "https://detail.invalid", "headers": [], "cookie": "", "data": "{}"},
        detail_lock_path=tmp_path / "detail.lock",
        detail_timeout=2.0,
        provider=_Provider(),
        auth_pause=pause,
        business_date=BUSINESS_DATE,
    )

    with pytest.raises(CnncAuthError):
        detail_fetch("DOC-1", "CAT-1")

    assert pause.active(BUSINESS_DATE) is True  # current pass deferred
    assert pause.durable_active(BUSINESS_DATE) is False
    assert not pause.path.exists()
    assert not pause.armed_path.exists()
