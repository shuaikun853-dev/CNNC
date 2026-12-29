# -*- coding: utf-8 -*-
"""AUD-01 回归：并发恢复成功后，旧验证失败不得覆盖新 Token 的成功状态。

第三轮独立审计确认：进程 A 正在验证旧 Token 时，进程 B 通过
``publish_manual_token()`` 成功发布并验证了新 Token；A 的旧验证随后失败，
旧实现直接把失败状态写入 state，覆盖 B 的成功状态并重新启动 900 秒冷却。

本文件只通过公开接口（``preflight_check`` / ``ensure_valid`` /
``publish_manual_token``）验证真实 state 文件与真实刷新锁下的并发行为：

* A 验证旧 Token → B 发布新 Token（含同 Token 重发的新凭证代际）→ A 失败；
* 两个独立进程共享真实 state 文件与真实文件锁；
* 并发成功后 last_status 保持成功、新 Token 不变、last_failure_at 不被刷新、
  冷却不重新起算、login_required 保持 False。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from scripts.cnnc_auth_core import (
    HEALTHY_AUTH_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
)

OLD_TOKEN = "AT-20261216-oldtoken0123456789"
NEW_TOKEN = "AT-20261216-newtoken0123456789"


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


def _initial_state() -> dict[str, Any]:
    return {
        "schema": 1,
        "access_token": OLD_TOKEN,
        "obtained_at": "2026-12-15T00:00:00+00:00",
        "source": "manual-portal",
        "last_status": CnncAuthStatus.OK,
        "last_verify_at": "2020-01-01T00:00:00+00:00",
        "last_failure_at": "",
        "failure_type": "",
        "last_error": "",
    }


def _provider(
    root: Path,
    *,
    verify: Any,
    curl_files: tuple[Path, ...] = (),
    opener: Any | None = None,
) -> CnncAuthProvider:
    root.mkdir(parents=True, exist_ok=True)
    return CnncAuthProvider(
        state_path=root / "state.json",
        ledger_path=root / "ledger.jsonl",
        curl_files=tuple(curl_files),
        harvest_func=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected harvest")
        ),
        exchange_func=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected exchange")
        ),
        verify_func=verify,
        opener=opener or _NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )


def _write_state(root: Path, **overrides: Any) -> Path:
    path = root / "state.json"
    root.mkdir(parents=True, exist_ok=True)
    payload = _initial_state()
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _read_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_new_token_state_intact(provider: CnncAuthProvider, state_path: Path) -> None:
    state = _read_state(state_path)
    assert state["access_token"] == NEW_TOKEN
    assert state["last_status"] in HEALTHY_AUTH_STATUSES
    assert state["last_failure_at"] == ""
    view = provider.get_status()
    assert view["status"] in HEALTHY_AUTH_STATUSES
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0


def _run_concurrent_race(
    tmp_path: Path,
    mode: str,
    *,
    publish_token: str,
    verify_error: bool = False,
) -> dict[str, Any]:
    state_path = _write_state(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    verified: list[str] = []

    def old_verify(at: str, timeout: float = 30.0) -> bool:
        verified.append(at)
        entered.set()
        assert release.wait(timeout=10), "test deadlocked waiting for release"
        if verify_error:
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED, "old token verify unavailable"
            )
        return False

    provider_a = _provider(tmp_path, verify=old_verify)
    provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            if mode == "preflight":
                outcome["status"] = provider_a.preflight_check()
            else:
                provider_a.ensure_valid(allow_browser_refresh=False)
                outcome["status"] = CnncAuthStatus.OK
        except BaseException as exc:  # noqa: BLE001 — assertion payload
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(10), "old-token verification never started"
    assert verified == [OLD_TOKEN]

    provider_b.publish_manual_token(publish_token, source="manual-portal")
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    return {
        "outcome": outcome,
        "provider": provider_a,
        "state_path": state_path,
    }


@pytest.mark.parametrize("mode", ["preflight", "ensure"])
def test_old_verify_known_auth_error_cannot_override_concurrent_new_token(
    tmp_path, mode
):
    result = _run_concurrent_race(
        tmp_path, mode, publish_token=NEW_TOKEN, verify_error=True
    )

    assert "error" not in result["outcome"], result["outcome"].get("error")
    assert result["outcome"]["status"] in HEALTHY_AUTH_STATUSES
    _assert_new_token_state_intact(result["provider"], result["state_path"])


@pytest.mark.parametrize("mode", ["preflight", "ensure"])
def test_old_verify_failure_cannot_overwrite_concurrent_new_token(tmp_path, mode):
    result = _run_concurrent_race(tmp_path, mode, publish_token=NEW_TOKEN)

    assert "error" not in result["outcome"], result["outcome"].get("error")
    assert result["outcome"]["status"] in HEALTHY_AUTH_STATUSES
    _assert_new_token_state_intact(result["provider"], result["state_path"])


@pytest.mark.parametrize("mode", ["preflight", "ensure"])
def test_old_verify_failure_cannot_overwrite_same_token_new_credential_generation(
    tmp_path, mode
):
    """即使新发布的 Token 文本相同，新凭证代际的成功状态也不得被旧失败覆盖。"""
    result = _run_concurrent_race(tmp_path, mode, publish_token=OLD_TOKEN)

    assert "error" not in result["outcome"], result["outcome"].get("error")
    assert result["outcome"]["status"] in HEALTHY_AUTH_STATUSES
    state = _read_state(result["state_path"])
    assert state["access_token"] == OLD_TOKEN
    assert state["last_status"] in HEALTHY_AUTH_STATUSES
    assert state["obtained_at"] != "2026-12-15T00:00:00+00:00"
    assert state["last_failure_at"] == ""
    view = result["provider"].get_status()
    assert view["status"] in HEALTHY_AUTH_STATUSES
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0


def _delay_unknown_handler(
    provider: CnncAuthProvider,
) -> tuple[threading.Event, threading.Event, dict[str, Any]]:
    entered = threading.Event()
    release = threading.Event()
    seen: dict[str, Any] = {}
    real_handler = provider._handle_unknown_auth_exception

    def delayed(exc: Exception, operation: str, **kwargs: Any):
        seen.update(kwargs)
        entered.set()
        assert release.wait(10), "test deadlocked waiting for publish"
        return real_handler(exc, operation, **kwargs)

    provider._handle_unknown_auth_exception = delayed  # type: ignore[method-assign]
    return entered, release, seen


def _assert_new_token_after_race(
    root: Path, provider: CnncAuthProvider, outcome: dict[str, Any]
) -> None:
    assert "error" not in outcome, outcome["error"]
    state = _read_state(root / "state.json")
    assert state["access_token"] == NEW_TOKEN
    assert state["last_status"] in HEALTHY_AUTH_STATUSES
    assert state["last_failure_at"] == ""
    view = provider.get_status()
    assert view["status"] in HEALTHY_AUTH_STATUSES
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0


def test_get_access_token_unknown_exception_race_preserves_new_token(
    tmp_path, monkeypatch
):
    _write_state(
        tmp_path,
        access_token="",
        obtained_at="",
        last_status=CnncAuthStatus.OK,
    )
    curl = tmp_path / "detail_request.curl"
    curl.write_text(
        "curl 'https://example.invalid' -H 'access-token: %s'" % OLD_TOKEN,
        encoding="utf-8",
    )
    provider_a = _provider(
        tmp_path, verify=lambda _at, timeout=30.0: True, curl_files=(curl,)
    )
    entered, release, _seen = _delay_unknown_handler(provider_a)
    real_read_text = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == curl:
            raise RuntimeError("unexpected read failure with SECRET-race")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["token"] = provider_a.get_access_token()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(10), "unknown-exception handler never entered"
    provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_b.publish_manual_token(NEW_TOKEN, source="manual-portal")
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    assert outcome.get("token") == NEW_TOKEN
    _assert_new_token_after_race(tmp_path, provider_a, outcome)


def test_refresh_unknown_exception_race_preserves_new_token(tmp_path):
    _write_state(tmp_path)
    provider_a = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_a._harvest = lambda **_kwargs: (_ for _ in ()).throw(
        RuntimeError("unexpected harvest failure with SECRET-race")
    )
    entered, release, _seen = _delay_unknown_handler(provider_a)
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["token"] = provider_a.refresh(force=True)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(10), "unknown-exception handler never entered"
    provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_b.publish_manual_token(NEW_TOKEN, source="manual-portal")
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    assert outcome.get("token") == NEW_TOKEN
    _assert_new_token_after_race(tmp_path, provider_a, outcome)


def test_ensure_valid_unknown_exception_race_preserves_new_token(tmp_path):
    _write_state(tmp_path)
    provider_a = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_a._mark_verify_ok = lambda **_kwargs: (_ for _ in ()).throw(
        RuntimeError("unexpected metadata write failure with SECRET-race")
    )
    entered, release, _seen = _delay_unknown_handler(provider_a)
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            provider_a.ensure_valid(allow_browser_refresh=False)
            outcome["ok"] = True
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(10), "unknown-exception handler never entered"
    provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_b.publish_manual_token(NEW_TOKEN, source="manual-portal")
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    assert outcome.get("ok") is True
    _assert_new_token_after_race(tmp_path, provider_a, outcome)


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def test_request_json_401_race_retries_with_new_token_and_preserves_state(tmp_path):
    _write_state(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    class _RacingOpener:
        def __init__(self) -> None:
            self.calls = 0

        def open(self, request: Any, timeout: float = 60) -> _FakeResponse:
            self.calls += 1
            if self.calls == 1:
                entered.set()
                assert release.wait(10), "test deadlocked waiting for publish"
                raise urllib.error.HTTPError(
                    request.full_url, 401, "Unauthorized", {}, None
                )
            return _FakeResponse({"rspCode": "0000", "rows": []})

    opener = _RacingOpener()
    provider_a = _provider(
        tmp_path,
        verify=lambda _at, timeout=30.0: True,
        opener=opener,
    )
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["payload"] = provider_a.request_json_cnnc(
                lambda: urllib.request.Request("https://example.invalid/query"),
                read_only=True,
            )
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(10), "request opener never entered"
    provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_b.publish_manual_token(NEW_TOKEN, source="manual-portal")
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    assert outcome.get("payload") == {"rspCode": "0000", "rows": []}
    assert opener.calls == 2
    _assert_new_token_after_race(tmp_path, provider_a, outcome)


def test_request_json_binds_failure_to_token_returned_before_publish(tmp_path):
    """get_access_token 返回旧 Token 后、请求前状态已发布新 Token 时旧 401 不得覆盖。"""
    _write_state(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    provider_a = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)

    def stale_get_access_token(**_kwargs: Any) -> str:
        entered.set()
        assert release.wait(10), "test deadlocked waiting for publish"
        return OLD_TOKEN

    class _Opener401:
        def open(self, request: Any, timeout: float = 60) -> Any:
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {}, None
            )

    provider_a.get_access_token = stale_get_access_token  # type: ignore[method-assign]
    provider_a.opener = _Opener401()
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["payload"] = provider_a.request_json_cnnc(
                lambda: urllib.request.Request("https://example.invalid/query"),
                read_only=True,
            )
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(10), "stale token getter never entered"
    provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    provider_b.publish_manual_token(NEW_TOKEN, source="manual-portal")
    release.set()
    thread.join(10)
    assert not thread.is_alive()
    state = _read_state(tmp_path / "state.json")
    assert state["access_token"] == NEW_TOKEN
    assert state["last_status"] in HEALTHY_AUTH_STATUSES
    assert state["last_failure_at"] == ""
    assert provider_a.get_status()["login_required"] is False


_MP_SCRIPT = r"""
import os
import sys
import time
from pathlib import Path

repo = Path(sys.argv[1])
root = Path(sys.argv[2])
ready = Path(sys.argv[3])
release = Path(sys.argv[4])
mode = sys.argv[5]
sys.path.insert(0, str(repo))

from scripts.cnnc_auth_core import CnncAuthError, CnncAuthProvider, CnncAuthStatus


class NoNetworkOpener:
    def open(self, *_args, **_kwargs):
        raise AssertionError("child must not perform network I/O")


def verify(_at, timeout=30.0):
    ready.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 30.0
    while not release.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("release barrier timeout")
        time.sleep(0.01)
    return False


provider = CnncAuthProvider(
    state_path=root / "state.json",
    ledger_path=root / "ledger.jsonl",
    curl_files=(),
    harvest_func=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("harvest")),
    exchange_func=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("exchange")),
    verify_func=verify,
    opener=NoNetworkOpener(),
    lock_wait_seconds=5.0,
)
try:
    if mode == "preflight":
        print("RESULT:" + str(provider.preflight_check()))
    else:
        provider.ensure_valid(allow_browser_refresh=False)
        print("RESULT:OK")
except CnncAuthError as exc:
    print("RESULT:ERROR:" + str(exc.status))
"""


def _wait_for_ready(ready: Path, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 30.0
    while not ready.exists():
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                "child exited before reaching the verify barrier: "
                f"rc={process.returncode} stdout={stdout!r} stderr={stderr!r}"
            )
        if time.monotonic() > deadline:
            process.kill()
            raise AssertionError("child never reached the verify barrier")
        time.sleep(0.01)


@pytest.mark.parametrize("mode", ["preflight", "ensure"])
def test_cross_process_old_verify_failure_preserves_new_token(tmp_path, mode):
    """两个独立进程共享真实 state 文件与真实刷新锁。"""
    state_path = _write_state(tmp_path)
    ready = tmp_path / "verify.ready"
    release = tmp_path / "verify.release"
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
    )
    env.setdefault("TEMP", r"E:\_zcode_tmp")
    env.setdefault("TMP", r"E:\_zcode_tmp")
    repo = Path(__file__).resolve().parents[1]
    process = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            _MP_SCRIPT,
            str(repo),
            str(tmp_path),
            str(ready),
            str(release),
            mode,
        ],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        _wait_for_ready(ready, process)
        provider_b = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
        provider_b.publish_manual_token(NEW_TOKEN, source="manual-portal")
        release.write_text("go", encoding="utf-8")
        stdout, stderr = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, f"stdout={stdout!r} stderr={stderr!r}"
    if mode == "preflight":
        assert f"RESULT:{CnncAuthStatus.REFRESHED}" in stdout
    else:
        assert "RESULT:OK" in stdout
    state = _read_state(state_path)
    assert state["access_token"] == NEW_TOKEN
    assert state["last_status"] == CnncAuthStatus.REFRESHED
    assert state["last_failure_at"] == ""
    provider_check = _provider(tmp_path, verify=lambda _at, timeout=30.0: True)
    view = provider_check.get_status()
    assert view["status"] == CnncAuthStatus.REFRESHED
    assert view["login_required"] is False
    assert view["cooldown_remaining_seconds"] == 0.0
