# -*- coding: utf-8 -*-
"""AUTH-01 回归：浏览器 harvest 退出码 → 业务语义映射（真实子进程返回码）。

第二轮审计确认：``_default_harvest`` 只特殊处理 exit 2 与 exit 4，其余退出码
（包括 exit 1 = Chrome/CDP 启动链路失败、exit 5 = 本脚本 harvest 超时、以及
未知非零退出码）全部落入 ``OC_NOT_CAPTURED``；而 ``get_status()`` 把
``OC_NOT_CAPTURED`` 显示为 ``login_required=True``。结果是一次浏览器基础设施
故障或超时被持久化成"需要人工登录"，在冷却窗口内不会自动恢复。

本文件只通过公开接口（``refresh`` / ``get_status`` / 状态文件）锁定真实契约：

* exit 2（SSO 会话失效）与 exit 4（storage_state 不存在）→ 人工登录；
* exit 1（Chrome/CDP 启动链路失败）→ 瞬时故障，不要求人工登录；
* exit 5（harvest 超时）→ 瞬时故障，不要求人工登录；
* 未知非零退出码 → 瞬时可恢复错误 + 安全诊断（exit 码，不含原始 stderr）；
* 超时后进入 900 秒冷却；冷却结束后的下一次 refresh 能重新启动浏览器并恢复。
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES as TRANSIENT_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
)

QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)
NEW_AT = "AT-20261214-cooldownrecovered012345"


class _NoNetworkOpener:
    """provider 默认依赖不得触网。"""

    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _no_exchange(*_args: Any, **_kwargs: Any) -> str:
    raise AssertionError("test must not perform a bare OC exchange")


def _make_provider(tmp_path: Path, *, verify_result: bool = True) -> CnncAuthProvider:
    """不注入 harvest：走真实 ``_default_harvest`` 的返回码/异常映射。"""
    return CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=(),
        exchange_func=_no_exchange,
        verify_func=lambda _at, timeout=30.0: verify_result,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["python", "cnnc_auth_browser.py", "harvest"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


def _install_runs(monkeypatch: Any, *results: int | subprocess.CompletedProcess) -> dict[str, int]:
    calls = {"n": 0}
    queue = list(results)

    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess:
        calls["n"] += 1
        item = queue.pop(0) if queue else results[-1]
        if isinstance(item, subprocess.CompletedProcess):
            return item
        return _completed(int(item))

    monkeypatch.setattr(cnnc_auth_core.subprocess, "run", fake_run)
    return calls


# --------------------------------------------------------------- exit 5 timeout


def test_harvest_exit_5_timeout_is_transient_not_manual_login(tmp_path, monkeypatch):
    provider = _make_provider(tmp_path)
    calls = _install_runs(monkeypatch, 5)

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["n"] == 2  # 既有一次有界重试保留

    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert view["login_required"] is False
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AUTH_RETRY_FAILED
    assert state["last_failure_at"]
    assert "exit=5" in state["last_error"]


def test_harvest_exit_5_cooldown_then_restart_recovers(tmp_path, monkeypatch):
    provider = _make_provider(tmp_path)
    calls = _install_runs(
        monkeypatch,
        5,
        5,
        _completed(0, stdout="OC=OC-20261214-recovered\nAT=%s\n" % NEW_AT),
    )

    with pytest.raises(CnncAuthError) as first:
        provider.refresh()
    assert first.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    state = _state(provider)
    failure_epoch = datetime.fromisoformat(state["last_failure_at"]).timestamp()
    assert abs(datetime.now(timezone.utc).timestamp() - failure_epoch) < 60
    remaining = provider._sso_cooldown_remaining_seconds(state)
    assert 0.0 < remaining <= cnnc_auth_core.SSO_RETRY_COOLDOWN_SECONDS
    assert calls["n"] == 2

    # 冷却期内：不得再次启动浏览器，直接返回原瞬时失败状态。
    with pytest.raises(CnncAuthError) as cooling:
        provider.refresh()
    assert cooling.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert calls["n"] == 2

    # 冷却结束后：浏览器重新启动并成功发布 Token。
    state["last_failure_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=901)
    ).isoformat()
    provider.state_path.write_text(json.dumps(state), encoding="utf-8")
    assert provider._sso_cooldown_remaining_seconds() == 0.0

    token = provider.refresh()

    assert token == NEW_AT
    assert calls["n"] == 3
    state = _state(provider)
    assert state["access_token"] == NEW_AT
    assert state["last_status"] == CnncAuthStatus.REFRESHED
    assert state["last_failure_at"] == ""
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.REFRESHED
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0


# -------------------------------------------------------- exit 1 startup failure


def test_harvest_exit_1_startup_failure_is_transient(tmp_path, monkeypatch):
    provider = _make_provider(tmp_path)
    calls = _install_runs(monkeypatch, 1)

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status == CnncAuthStatus.BROWSER_START_FAILED
    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "exit=1" in str(caught.value)
    assert calls["n"] == 2

    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.BROWSER_START_FAILED
    assert view["login_required"] is False
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.BROWSER_START_FAILED
    assert state["last_failure_at"]
    assert "exit=1" in state["last_error"]


# ------------------------------------------------------- unknown nonzero exit


def test_harvest_unknown_nonzero_exit_is_recoverable_with_safe_diagnostic(
    tmp_path, monkeypatch
):
    provider = _make_provider(tmp_path)
    calls = _install_runs(
        monkeypatch,
        _completed(7, stderr="AT-SECRET Cookie-SECRET Authorization: Bearer SECRET"),
    )

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "exit=7" in str(caught.value)
    assert calls["n"] == 2

    view = provider.get_status()
    assert view["status"] in TRANSIENT_STATUSES
    assert view["login_required"] is False
    state = _state(provider)
    assert state["last_status"] in TRANSIENT_STATUSES
    assert "exit=7" in state["last_error"]
    # 未知退出码的安全诊断不得回显 stderr 中的原始凭证内容。
    assert "AT-SECRET" not in state["last_error"]
    assert "Cookie-SECRET" not in state["last_error"]
    assert "Bearer SECRET" not in state["last_error"]


def test_harvest_exit_0_without_oc_is_recoverable_not_manual_login(
    tmp_path, monkeypatch
):
    """exit 0 但 stdout 没有 OC：脚本异常/协议漂移，不是用户登录失效。"""
    provider = _make_provider(tmp_path)
    calls = _install_runs(monkeypatch, _completed(0, stdout="no oc here\n"))

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert "exit=0" in str(caught.value)
    assert calls["n"] == 2
    assert provider.get_status()["login_required"] is False


@pytest.mark.parametrize("returncode", [6, 7], ids=["storage-read-6", "unknown-7"])
def test_harvest_storage_read_and_unknown_exit_are_transient(
    tmp_path, monkeypatch, returncode
):
    provider = _make_provider(tmp_path)
    _install_runs(monkeypatch, returncode)

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert provider.get_status()["login_required"] is False
    assert provider.get_status()["cooldown_remaining_seconds"] > 0.0


# ---------------------------------------------- exit 4 / exit 2 stay manual login


@pytest.mark.parametrize(
    "returncode", [4, 2], ids=["storage-state-missing-4", "sso-expired-2"]
)
def test_harvest_manual_login_exit_codes_preserved(tmp_path, monkeypatch, returncode):
    provider = _make_provider(tmp_path)
    calls = _install_runs(monkeypatch, returncode)

    with pytest.raises(CnncAuthError) as caught:
        provider.refresh()

    assert caught.value.status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["n"] == 1  # 人工登录语义不重试
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is True
    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["last_failure_at"]
