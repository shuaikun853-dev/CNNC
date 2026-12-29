# -*- coding: utf-8 -*-
"""AUD-05 回归：人工登录状态遇到损坏时间戳/暂停文件异常必须 fail-closed。

第三轮独立审计确认：state 已持久化 ``SSO_LOGIN_REQUIRED`` 但
``last_failure_at="not-a-timestamp"`` 时，Prewarm 识别出人工登录状态并尝试
创建 durable pause；时间戳解析失败使 ``pause()`` 返回 False，gate 把 False
当成“无需暂停”，业务请求被放行。

本文件验证：

* 人工登录状态在时间戳缺失/为空/格式损坏/未来时间/暂停文件损坏/暂停创建失败
  时都必须阻断当前 pass（绝不因文件或时间戳异常放行）；
* 损坏时间戳不得原样进入日志或暂停文件，使用安全的 UTC 回退时间；
* 暂停创建失败后下一 Tick 重新尝试建立暂停；
* 暂停结果必须区分 ARMED / ALREADY_ACTIVE / FAILED / REFUSED，而不是一个布尔值。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.services import customer_prewarm_auth_pause as pause_module
from app.services.customer_prewarm_auth_pause import PrewarmAuthPause
from scripts import customer_prewarm_scan as cli
from scripts.cnnc_auth_core import CnncAuthStatus

BUSINESS_DATE = "2026-12-16"
TOKEN = "AT-20261216-failclosed0123456789"


def _make_provider(state_path: Path):
    return type("Provider", (), {"state_path": state_path})()


def _write_state(path: Path, **fields: Any) -> None:
    payload: dict[str, Any] = {
        "schema": 1,
        "access_token": TOKEN,
        "obtained_at": "2026-12-16T00:00:00+00:00",
        "last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
        "failure_type": CnncAuthStatus.SSO_LOGIN_REQUIRED,
        "last_failure_at": datetime.now(timezone.utc).isoformat(),
    }
    payload.update(fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _gate(tmp_path: Path, monkeypatch, *, state_fields: dict[str, Any], event_at):
    state_path = tmp_path / "auth" / "state.json"
    provider = _make_provider(state_path)
    _write_state(state_path, **state_fields)
    pause = PrewarmAuthPause(
        tmp_path / "pause" / "auth_pause.json", business_date=BUSINESS_DATE
    )
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: provider)
    blocked, selected = cli._cnnc_auth_read_gate(pause, BUSINESS_DATE)
    return blocked, selected, provider, pause, state_path


@pytest.mark.parametrize(
    "last_failure_at",
    [None, "", "not-a-timestamp", "2026-12-16T25:99:99+00:00"],
    ids=["missing", "empty", "corrupt", "invalid-clock"],
)
def test_manual_login_with_invalid_timestamp_fails_closed(
    tmp_path, monkeypatch, caplog, last_failure_at
):
    fields: dict[str, Any] = {}
    if last_failure_at is not None:
        fields["last_failure_at"] = last_failure_at
    else:
        fields["last_failure_at"] = None
        fields["failure_type"] = CnncAuthStatus.SSO_LOGIN_REQUIRED

    with caplog.at_level(logging.WARNING, logger="app.services.customer_prewarm_auth_pause"):
        blocked, selected, _provider, pause, _state = _gate(
            tmp_path, monkeypatch, state_fields=fields, event_at=last_failure_at
        )

    assert blocked is True, "manual login state must never fail open"
    assert selected is None
    assert pause.durable_active(BUSINESS_DATE) is True
    assert pause.path.is_file()
    payload = json.loads(pause.path.read_text(encoding="utf-8"))
    assert payload["paused"] is True
    # 损坏时间戳不得原样写入暂停文件或日志。
    if last_failure_at and last_failure_at not in {"", "not-a-timestamp", "2026-12-16T25:99:99+00:00"}:
        assert payload["source_event_at"] == last_failure_at
    else:
        assert payload["source_event_at"] != last_failure_at
    # 回退时间必须是可解析的 ISO 时间。
    parsed = datetime.fromisoformat(payload["source_event_at"])
    assert parsed.tzinfo is not None
    if last_failure_at in {"not-a-timestamp", "2026-12-16T25:99:99+00:00"}:
        assert last_failure_at not in caplog.text
        assert last_failure_at not in pause.path.read_text(encoding="utf-8")


def test_manual_login_with_future_timestamp_still_fails_closed(
    tmp_path, monkeypatch
):
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    blocked, selected, _provider, pause, _state = _gate(
        tmp_path,
        monkeypatch,
        state_fields={"last_failure_at": future},
        event_at=future,
    )
    assert blocked is True
    assert selected is None
    assert pause.durable_active(BUSINESS_DATE) is True
    payload = json.loads(pause.path.read_text(encoding="utf-8"))
    assert payload["source_event_at"] == future


def test_manual_login_with_normal_timestamp_keeps_exact_event_time(
    tmp_path, monkeypatch
):
    failure_at = "2026-12-16T01:00:00+00:00"
    blocked, selected, _provider, pause, _state = _gate(
        tmp_path,
        monkeypatch,
        state_fields={"last_failure_at": failure_at},
        event_at=failure_at,
    )
    assert blocked is True
    assert selected is None
    payload = json.loads(pause.path.read_text(encoding="utf-8"))
    assert payload["source_event_at"] == failure_at


def test_manual_login_with_corrupt_pause_file_fails_closed(tmp_path, monkeypatch):
    state_path = tmp_path / "auth" / "state.json"
    _write_state(state_path, last_failure_at=datetime.now(timezone.utc).isoformat())
    pause = PrewarmAuthPause(tmp_path / "pause" / "auth_pause.json", business_date=BUSINESS_DATE)
    pause.path.parent.mkdir(parents=True, exist_ok=True)
    pause.path.write_text("{bad json", encoding="utf-8")
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: _make_provider(state_path))

    blocked, selected = cli._cnnc_auth_read_gate(pause, BUSINESS_DATE)

    assert blocked is True
    assert selected is None
    assert pause.durable_active(BUSINESS_DATE) is True


def test_manual_login_pause_write_failure_blocks_pass_and_retries_next_tick(
    tmp_path, monkeypatch
):
    state_path = tmp_path / "auth" / "state.json"
    _write_state(state_path, last_failure_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: _make_provider(state_path))
    pause_path = tmp_path / "pause" / "auth_pause.json"

    with monkeypatch.context() as patch:
        def broken_write(self, payload):
            raise PermissionError("pause file is read-only")

        patch.setattr(pause_module.PrewarmAuthPause, "_write", broken_write)
        first = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
        blocked, selected = cli._cnnc_auth_read_gate(first, BUSINESS_DATE)

    # 当前 pass 必须阻断（defer），不能因为暂停创建失败而放行。
    assert blocked is True
    assert selected is None
    assert first.active(BUSINESS_DATE) is True
    assert not pause_path.exists()

    # 下一 Tick 必须重新尝试建立 durable 暂停，而不是默认恢复。
    second = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
    blocked2, selected2 = cli._cnnc_auth_read_gate(second, BUSINESS_DATE)
    assert blocked2 is True
    assert selected2 is None
    assert second.durable_active(BUSINESS_DATE) is True
    assert pause_path.is_file()

    # 人工确认恢复后（resume）下一 Tick 才正常放行。
    assert second.resume() is True
    _write_state(
        state_path,
        last_status=CnncAuthStatus.OK,
        failure_type="",
        last_failure_at="",
        obtained_at=datetime.now(timezone.utc).isoformat(),
        last_verify_at=datetime.now(timezone.utc).isoformat(),
    )
    third = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
    blocked3, selected3 = cli._cnnc_auth_read_gate(third, BUSINESS_DATE)
    assert blocked3 is False
    assert selected3 is not None


def test_manual_login_real_lock_path_failure_blocks_pass_and_recovers(
    tmp_path, monkeypatch
):
    """真实文件系统故障：暂停锁路径不可用（目录）→ 当前 pass fail-closed。"""
    state_path = tmp_path / "auth" / "state.json"
    _write_state(state_path, last_failure_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: _make_provider(state_path))
    pause_path = tmp_path / "pause" / "auth_pause.json"
    lock_path = pause_path.with_name(pause_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.mkdir()  # 锁定路径是目录 → ProcessLock.open 真实失败

    first = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
    blocked, selected = cli._cnnc_auth_read_gate(first, BUSINESS_DATE)

    assert blocked is True
    assert selected is None
    assert first.active(BUSINESS_DATE) is True
    assert not pause_path.exists()

    # 目录移除后下一 Tick 重新尝试并成功建立 durable 暂停（仍为人工登录）。
    lock_path.rmdir()
    second = PrewarmAuthPause(pause_path, business_date=BUSINESS_DATE)
    blocked2, selected2 = cli._cnnc_auth_read_gate(second, BUSINESS_DATE)
    assert blocked2 is True
    assert selected2 is None
    assert second.durable_active(BUSINESS_DATE) is True
    assert pause_path.is_file()


def test_pause_arm_reports_distinct_outcomes(tmp_path, monkeypatch):
    from app.services.customer_prewarm_auth_pause import PauseOutcome

    pause = PrewarmAuthPause(
        tmp_path / "pause" / "auth_pause.json", business_date=BUSINESS_DATE
    )
    now = datetime.now(timezone.utc)
    first = pause.arm(
        "auth_rejected",
        event_at=now.isoformat(),
        business_date=BUSINESS_DATE,
    )
    assert first is PauseOutcome.ARMED
    before = pause.path.read_bytes()

    second = pause.arm(
        "auth_rejected",
        event_at=now.isoformat(),
        business_date=BUSINESS_DATE,
    )
    assert second is PauseOutcome.ALREADY_ACTIVE
    assert pause.path.read_bytes() == before

    # 人工恢复后，同一事件的迟到触发必须被识别为“已恢复/过旧”而不是再次暂停。
    assert pause.resume(credential_version=now.isoformat()) is True
    stale = (now - timedelta(hours=1)).isoformat()
    third = pause.arm(
        "auth_rejected",
        event_at=stale,
        business_date=BUSINESS_DATE,
    )
    assert third is PauseOutcome.REFUSED
    assert PrewarmAuthPause(pause.path).durable_active() is False

    later = (now + timedelta(hours=1)).isoformat()
    with monkeypatch.context() as patch:
        def broken_write(self, payload):
            raise OSError("disk unavailable")

        patch.setattr(pause_module.PrewarmAuthPause, "_write", broken_write)
        failed = pause.arm(
            "auth_rejected",
            event_at=later,
            business_date=BUSINESS_DATE,
        )
    assert failed is PauseOutcome.FAILED
    assert PrewarmAuthPause(pause.path).durable_active() is False


def test_prewarm_gate_deep_nested_state_and_pause_json_fail_closed(
    tmp_path, monkeypatch
):
    """深层嵌套 JSON 在 Prewarm 读取门禁/暂停读取中也不能抛 RecursionError。"""
    deep = '{"x": ' + "[" * 20000 + "]" * 20000 + "}"
    state_path = tmp_path / "auth" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(deep, encoding="utf-8")
    provider = _make_provider(state_path)
    monkeypatch.setattr(cli, "shared_cnnc_provider", lambda: provider)
    pause = PrewarmAuthPause(
        tmp_path / "pause" / "auth_pause.json", business_date=BUSINESS_DATE
    )

    blocked, selected = cli._cnnc_auth_read_gate(pause, BUSINESS_DATE)

    assert blocked is True
    assert selected is None
    assert not pause.path.exists()
    assert not pause.armed_path.exists()

    # 深层损坏的暂停文件同样必须 fail-closed，不能崩溃或放行。
    _write_state(state_path, last_failure_at=datetime.now(timezone.utc).isoformat())
    pause.path.parent.mkdir(parents=True, exist_ok=True)
    pause.path.write_text(deep, encoding="utf-8")
    broken = PrewarmAuthPause(pause.path, business_date=BUSINESS_DATE)
    assert broken.active(BUSINESS_DATE) is True
    blocked2, selected2 = cli._cnnc_auth_read_gate(broken, BUSINESS_DATE)
    assert blocked2 is True
    assert selected2 is None
