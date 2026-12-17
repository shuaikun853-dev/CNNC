# -*- coding: utf-8 -*-
"""AUTH-05 回归：系统时钟回拨/未来时间戳不得让 900 秒冷却超过上限或无限延长。

第二轮审计确认：``_sso_cooldown_remaining_seconds`` 使用
``max(0, 900 - (time.time() - epoch))``；当失败时刻位于未来（系统时钟回拨或
时间戳损坏）时，`time.time() - epoch` 为负，剩余冷却会超过 900 秒（实测未来
1 小时 ≈ 4500 秒），且只要时钟未追回未来时间就会一直保持在 900 秒，冷却无法
可靠结束。

本文件锁定：

* 任何时间戳下剩余冷却都在 [0, 900]；
* 正常/刚失败/即将结束/已结束/损坏时间戳的明确行为；
* 未来时间戳：小偏差按 0 已过处理并封顶 900；大偏差（时钟回拨）视为时钟异常，
  冷却直接视为过期，保证 900 秒内可可靠结束，同时记录安全诊断；
* 900 秒常量保持不变。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

NOW = 2_000_000_000.0


def _provider(tmp_path) -> CnncAuthProvider:
    return CnncAuthProvider(
        state_path=tmp_path / "state.json",
        ledger_path=tmp_path / "ledger.jsonl",
        curl_files=(),
    )


def _state(seconds_ago: float) -> dict[str, Any]:
    epoch = NOW - seconds_ago
    return {
        "last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
        "last_failure_at": datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
    }


@pytest.fixture
def fixed_time(monkeypatch):
    def _set(value: float) -> None:
        monkeypatch.setattr(cnnc_auth_core.time, "time", lambda: value)

    _set(NOW)
    return _set


def test_cooldown_constant_is_unchanged():
    assert cnnc_auth_core.SSO_RETRY_COOLDOWN_SECONDS == 900.0


def test_cooldown_normal_midway(tmp_path, fixed_time):
    remaining = _provider(tmp_path)._sso_cooldown_remaining_seconds(_state(450.0))
    assert 440.0 <= remaining <= 460.0


def test_cooldown_just_failed_is_full_window(tmp_path, fixed_time):
    remaining = _provider(tmp_path)._sso_cooldown_remaining_seconds(_state(0.0))
    assert remaining == pytest.approx(900.0, abs=0.001)
    assert remaining <= cnnc_auth_core.SSO_RETRY_COOLDOWN_SECONDS


def test_cooldown_about_to_end(tmp_path, fixed_time):
    remaining = _provider(tmp_path)._sso_cooldown_remaining_seconds(_state(880.0))
    assert 0.0 < remaining <= 20.0


def test_cooldown_expired_returns_zero(tmp_path, fixed_time):
    assert _provider(tmp_path)._sso_cooldown_remaining_seconds(_state(901.0)) == 0.0
    assert _provider(tmp_path)._sso_cooldown_remaining_seconds(_state(3600.0)) == 0.0


@pytest.mark.parametrize(
    "offset_seconds",
    [
        -100_000.0,  # 时钟回拨约 27 小时
        -3_600.0,  # 未来 1 小时（审计复现 ≈4500 秒）
        -901.0,
        -900.0,
        -450.0,
        -30.0,
        -1.0,
        0.0,
        1.0,
        5.0,
        30.0,
        60.0,
        450.0,
        899.0,
        900.0,
        901.0,
        100_000.0,
    ],
)
def test_cooldown_never_exceeds_900_seconds(tmp_path, fixed_time, offset_seconds):
    state = _state(-offset_seconds)
    remaining = _provider(tmp_path)._sso_cooldown_remaining_seconds(state)
    assert 0.0 <= remaining <= cnnc_auth_core.SSO_RETRY_COOLDOWN_SECONDS


def test_cooldown_future_timestamp_is_bounded_and_expires_reliably(
    tmp_path, fixed_time, caplog
):
    """未来 1 小时的时间戳：冷却最多 900 秒且能可靠结束，并记录安全诊断。"""
    provider = _provider(tmp_path)
    state = _state(-3600.0)  # last_failure_at = NOW + 3600

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        remaining = provider._sso_cooldown_remaining_seconds(state)

    assert 0.0 <= remaining <= 900.0
    # 时钟异常按"冷却已过期"处理：再经过 900 秒必定不再阻塞，不会无限延长。
    assert remaining == 0.0
    assert "clock" in caplog.text.lower()
    assert "future" in caplog.text.lower()

    fixed_time(NOW + 901.0)
    assert provider._sso_cooldown_remaining_seconds(state) == 0.0


def test_cooldown_clock_rollback_does_not_extend_beyond_900(tmp_path, fixed_time):
    provider = _provider(tmp_path)
    state = _state(0.0)  # failure recorded at NOW
    assert provider._sso_cooldown_remaining_seconds(state) == pytest.approx(900.0)

    # 系统时钟回拨 1 小时：失败时间戳相对当前时钟位于未来 1 小时。
    fixed_time(NOW - 3600.0)
    remaining = provider._sso_cooldown_remaining_seconds(state)
    assert 0.0 <= remaining <= 900.0
    assert remaining == 0.0
    # 回拨后真实时间继续走 900 秒，冷却不会被未来时间戳重新拉长。
    fixed_time(NOW - 3600.0 + 901.0)
    assert provider._sso_cooldown_remaining_seconds(state) == 0.0


def test_cooldown_small_future_skew_is_clamped_not_inflated(tmp_path, fixed_time):
    """微小未来偏差（时钟精度/5 秒内）不得把冷却放大到 >900，也不应直接失效。"""
    remaining = _provider(tmp_path)._sso_cooldown_remaining_seconds(_state(-5.0))
    assert remaining == pytest.approx(900.0, abs=0.001)
    assert remaining <= cnnc_auth_core.SSO_RETRY_COOLDOWN_SECONDS


@pytest.mark.parametrize(
    "bad_value",
    ["", "not-a-timestamp", "2026-13-45T99:99:99+08:00", None, 12345],
)
def test_cooldown_corrupt_timestamp_is_expired(tmp_path, fixed_time, bad_value):
    state = {"last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED, "last_failure_at": bad_value}
    assert _provider(tmp_path)._sso_cooldown_remaining_seconds(state) == 0.0


def test_cooldown_ignores_non_cooldown_status(tmp_path, fixed_time):
    for status in (
        CnncAuthStatus.OK,
        CnncAuthStatus.REFRESHED,
        CnncAuthStatus.CNNC_WAF_CONTEXT_STALE,
        CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED,
        CnncAuthStatus.CURL_SYNC_FAILED,
        CnncAuthStatus.REFRESH_IN_PROGRESS,
    ):
        state = {
            "last_status": status,
            "last_failure_at": datetime.fromtimestamp(
                NOW - 10.0, tz=timezone.utc
            ).isoformat(),
        }
        assert _provider(tmp_path)._sso_cooldown_remaining_seconds(state) == 0.0, status


# ============================================================ AUTH-04 冷却依据


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _provider_with_state(
    tmp_path,
    *,
    curl_files: tuple[Path, ...] = (),
    verify_result: bool = True,
    **state_fields: Any,
) -> CnncAuthProvider:
    state_path = tmp_path / "auth" / "cnnc_auth_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1}
    payload.update(state_fields)
    state_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return CnncAuthProvider(
        state_path=state_path,
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=tuple(curl_files),
        harvest_func=lambda **_kw: (_ for _ in ()).throw(
            AssertionError("preflight must not harvest")
        ),
        exchange_func=lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("preflight must not exchange OC")
        ),
        verify_func=lambda _at, timeout=30.0: verify_result,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _iso_seconds_ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _read_state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


def _write_curl(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "curl 'https://one.cnncecp.com/query' -H 'access-token: %s'" % token,
        encoding="utf-8",
    )
    return path


def test_preflight_failure_within_cooldown_preserves_original_failure_time(tmp_path):
    """100 秒前失败，剩余冷却约 800 秒：重复 preflight 失败不得刷新成 900 秒。"""
    failure_at = _iso_seconds_ago(100.0)
    provider = _provider_with_state(
        tmp_path,
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at=failure_at,
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
    )
    missing_curl = tmp_path / "missing.curl"
    provider.curl_files = (missing_curl,)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    state = _read_state(provider)
    assert state["last_failure_at"] == failure_at
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    view = provider.get_status()
    assert view["login_required"] is True
    assert 760.0 <= view["cooldown_remaining_seconds"] <= 840.0
    assert view["cooldown_remaining_seconds"] < 900.0
    assert int(state.get("failure_count") or 0) >= 1

    # 再重复 3 次：冷却依据（原始失败时间/状态）保持不变，不累加延长。
    for _ in range(3):
        assert provider.preflight_check() == CnncAuthStatus.SSO_LOGIN_REQUIRED
        state = _read_state(provider)
        assert state["last_failure_at"] == failure_at
        assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
        remaining = provider.get_status()["cooldown_remaining_seconds"]
        assert 760.0 <= remaining <= 840.0
        assert remaining < 900.0


def test_preflight_transient_failure_does_not_clear_confirmed_manual_login(tmp_path, monkeypatch):
    """冷却期内已确认的 SSO_LOGIN_REQUIRED 不被一次瞬时 cURL 读取异常清除。"""
    failure_at = _iso_seconds_ago(100.0)
    curl = _write_curl(tmp_path / "detail_request.curl", "AT-20261214-validtoken0123456789")
    provider = _provider_with_state(
        tmp_path,
        curl_files=(curl,),
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at=failure_at,
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
    )
    real_read_text = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == curl:
            raise PermissionError("curl file locked")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert status != CnncAuthStatus.AUTH_RETRY_FAILED
    state = _read_state(provider)
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["last_failure_at"] == failure_at
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is True
    assert 760.0 <= view["cooldown_remaining_seconds"] <= 840.0


def test_new_failure_after_cooldown_expired_refreshes_failure_time(tmp_path):
    """冷却已结束（901 秒前）后的新失败应成为新的冷却起算点。"""
    old_failure_at = _iso_seconds_ago(901.0)
    provider = _provider_with_state(
        tmp_path,
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at=old_failure_at,
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
    )
    provider.curl_files = (tmp_path / "missing.curl",)

    assert provider.preflight_check() == CnncAuthStatus.SSO_LOGIN_REQUIRED

    state = _read_state(provider)
    assert state["last_failure_at"] != old_failure_at
    failure_epoch = datetime.fromisoformat(state["last_failure_at"]).timestamp()
    assert abs(datetime.now(timezone.utc).timestamp() - failure_epoch) < 60
    assert provider.get_status()["cooldown_remaining_seconds"] > 850.0


def test_manual_failure_during_transient_cooldown_escalates_without_extending(tmp_path):
    """瞬时冷却期内确认了人工登录失效：状态升级为人工，但冷却依据不重置。"""
    failure_at = _iso_seconds_ago(100.0)
    provider = _provider_with_state(
        tmp_path,
        last_status=CnncAuthStatus.AUTH_RETRY_FAILED,
        last_failure_at=failure_at,
        failure_type=CnncAuthStatus.AUTH_RETRY_FAILED,
    )
    provider.curl_files = (tmp_path / "missing.curl",)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    state = _read_state(provider)
    assert state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert state["last_failure_at"] == failure_at  # 不刷新成 900 秒
    view = provider.get_status()
    assert view["login_required"] is True
    assert 760.0 <= view["cooldown_remaining_seconds"] <= 840.0


def test_fresh_curl_token_bootstrap_not_blocked_by_browser_cooldown(tmp_path):
    """浏览器刷新冷却不得阻止合法的新门户 cURL Token 自动更新。"""
    token = "AT-20261214-freshcurltoken01234567"
    curl = _write_curl(tmp_path / "detail_request.curl", token)
    provider = _provider_with_state(
        tmp_path,
        curl_files=(curl,),
        last_status=CnncAuthStatus.SSO_LOGIN_REQUIRED,
        last_failure_at=_iso_seconds_ago(100.0),
        failure_type=CnncAuthStatus.SSO_LOGIN_REQUIRED,
    )

    assert provider.preflight_check() == CnncAuthStatus.OK

    state = _read_state(provider)
    assert state["access_token"] == token
    assert state["last_failure_at"] == ""
    assert state["last_status"] == CnncAuthStatus.OK
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.OK
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0


def test_successful_verify_clears_previous_failure_metadata(tmp_path):
    """冷却结束且 verify 成功后，失败状态/时间/计数必须完整清理。"""
    provider = _provider_with_state(
        tmp_path,
        access_token="AT-20261214-recoveredtoken0123456",
        last_status=CnncAuthStatus.AT_VERIFY_FAILED,
        failure_type=CnncAuthStatus.AT_VERIFY_FAILED,
        last_failure_at=_iso_seconds_ago(901.0),
        last_attempt_at=_iso_seconds_ago(901.0),
        last_error="preflight verify 未通过（AT_VERIFY_FAILED）",
        failure_count=4,
        last_verify_at="2020-01-01T00:00:00+00:00",
    )

    assert provider.preflight_check() == CnncAuthStatus.OK

    state = _read_state(provider)
    assert state["last_status"] == CnncAuthStatus.OK
    assert state["last_failure_at"] == ""
    assert state["failure_type"] == ""
    assert state["last_error"] == ""
    assert int(state.get("failure_count") or 0) == 0
    assert state["last_verify_at"]
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.OK
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0


# ----------------------------------------------------- multi-process cooldown

_MP_SCRIPT = r"""
import sys
from pathlib import Path
from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus

root = Path(sys.argv[1])
mode = sys.argv[2]
marker = root / "harvests.txt"

def harvest(**_kwargs):
    with marker.open("a", encoding="utf-8") as handle:
        handle.write("harvest\n")
    raise CnncAuthError(CnncAuthStatus.BROWSER_START_FAILED, "browser down")

provider = CnncAuthProvider(
    state_path=root / "state.json",
    ledger_path=root / "ledger.jsonl",
    curl_files=(),
    harvest_func=harvest,
    exchange_func=lambda *_a, **_k: "AT-20261214-multiproctoken012345",
    verify_func=lambda *_a, **_k: True,
    lock_wait_seconds=5.0,
)
try:
    provider.refresh()
except CnncAuthError as exc:
    print("RAISED:" + str(exc.status))
print("HARVESTS:" + str(len(marker.read_text(encoding="utf-8").splitlines()) if marker.exists() else 0))
print("COOLDOWN:" + str(provider.get_status()["cooldown_remaining_seconds"]))
"""


def test_multi_process_failure_cools_down_second_process(tmp_path):
    """进程 A 失败落盘后，进程 B 必须按同一 900s 冷却阻断而非再次启动浏览器。"""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    env.setdefault("TEMP", r"E:\_zcode_tmp")
    env.setdefault("TMP", r"E:\_zcode_tmp")
    repo = Path(__file__).resolve().parents[1]

    def run(mode: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", "-c", _MP_SCRIPT, str(tmp_path), mode],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    first = run("fail")
    assert first.returncode == 0, first.stderr
    assert "RAISED:BROWSER_START_FAILED" in first.stdout
    assert "HARVESTS:1" in first.stdout
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["last_status"] == CnncAuthStatus.BROWSER_START_FAILED
    failure_before = state["last_failure_at"]

    second = run("check")
    assert second.returncode == 0, second.stderr
    # 冷却拦截：第二个进程不启动浏览器，状态/冷却依据保持来自第一个进程。
    assert "RAISED:BROWSER_START_FAILED" in second.stdout
    assert "HARVESTS:1" in second.stdout
    cooldown_line = next(
        line for line in second.stdout.splitlines() if line.startswith("COOLDOWN:")
    )
    remaining = float(cooldown_line.split(":", 1)[1])
    assert 0.0 < remaining <= 900.0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["last_failure_at"] == failure_before
    assert state["last_status"] == CnncAuthStatus.BROWSER_START_FAILED
