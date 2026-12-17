# -*- coding: utf-8 -*-
"""AUTH-02/03 回归：认证状态文件读取/写入故障的数据完整性不变量。

第二轮审计确认：``_read_state()`` 把"文件不存在 / PermissionError / OSError /
UTF-8 解码失败 / JSON 损坏"统一折叠成 ``None``，调用方再以 ``{}`` 作为空 state
写回失败元数据，导致**有效 access_token 被空状态覆盖**。本文件用真实临时文件
与真实 OS 级独占句柄（Windows share=0）制造 PermissionError，验证：

* STATE_MISSING（文件确实不存在）仍可按首次初始化创建空状态；
* STATE_READ_ERROR（文件存在但读失败）：不得创建/覆盖 state、不得删除 Token、
  不得显示人工登录、返回可重试错误、原文件 SHA-256 前后完全一致；
* STATE_INVALID（JSON 损坏 / UTF-8 失败 / 结构非对象）：保留原文件供排查，
  不得静默覆盖，不得误判人工登录，返回可恢复错误；
* 写失败（写入 PermissionError / 原子替换失败）：不产生半成品、不覆盖旧 state，
  Token 写入失败不得被当作认证成功；恢复后认证能正常继续。
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest

from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES as TRANSIENT_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
)

TOKEN = "AT-20261214-validtoken0123456789"
QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


# --------------------------------------------------------------- OS file locks


@contextlib.contextmanager
def _exclusive_handle(path: Path) -> Iterator[None]:
    """Hold a Windows share=0 handle: real OS PermissionError on read/replace.

    The target file stays on disk untouched; while the handle is open, other
    opens (including the provider's ``read_text``/``os.replace``) fail with
    ``PermissionError`` exactly like a sharing violation in production.
    """
    if os.name != "nt":
        pytest.skip("Windows sharing-violation probe")
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    invalid = ctypes.c_void_p(-1).value
    handle = create_file(
        str(path),
        0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
        0,  # share mode = 0 (exclusive)
        None,
        3,  # OPEN_EXISTING
        0x80,  # FILE_ATTRIBUTE_NORMAL
        None,
    )
    if handle in (None, invalid):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        close_handle(handle)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_state(provider: CnncAuthProvider, **fields: Any) -> Path:
    payload: dict[str, Any] = {
        "schema": 1,
        "access_token": TOKEN,
        "obtained_at": "2026-12-14T00:00:00+00:00",
        "source": "manual-portal",
        "last_status": CnncAuthStatus.OK,
        "last_verify_at": "2026-12-14T00:00:00+00:00",
        "last_failure_at": "",
        "last_error": "",
    }
    payload.update(fields)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return provider.state_path


def _make_provider(
    tmp_path: Path,
    *,
    curl_files: tuple[Path, ...] = (),
    verify_result: bool = True,
) -> tuple[CnncAuthProvider, dict[str, int]]:
    calls = {"verify": 0, "harvest": 0, "exchange": 0}

    def verify(_at: str, timeout: float = 30.0) -> bool:
        calls["verify"] += 1
        return verify_result

    def harvest(**_kwargs: Any) -> str:
        calls["harvest"] += 1
        raise CnncAuthError(CnncAuthStatus.AUTH_RETRY_FAILED, "must not harvest")

    def exchange(_oc: str, timeout: float = 30.0) -> str:
        calls["exchange"] += 1
        raise AssertionError("test must not exchange OC")

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=tuple(curl_files),
        harvest_func=harvest,
        exchange_func=exchange,
        verify_func=verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    return provider, calls


def _write_curl(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "curl '%s' -b 'a=1; token=%s; b=2' -H 'access-token: %s'"
        % (QUERY_URL, token, token),
        encoding="utf-8",
    )
    return path


def _state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


def _state_tmp_files(provider: CnncAuthProvider) -> list[Path]:
    parent = provider.state_path.parent
    if not parent.exists():
        return []
    return [p for p in parent.iterdir() if p.name.startswith(provider.state_path.name + ".") and p.name.endswith(".tmp")]


# --------------------------------------------- STATE_READ_ERROR: PermissionError


def test_state_read_permission_error_preserves_token_and_sha256(tmp_path):
    provider, calls = _make_provider(tmp_path)
    state_path = _seed_state(provider)
    before = _sha256(state_path)
    raw_before = state_path.read_bytes()
    _seed_verify_old = provider.state_path  # no-op alias for readability

    with _exclusive_handle(state_path):
        status = provider.preflight_check()
        view = provider.get_status()

    assert status in TRANSIENT_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert status != CnncAuthStatus.OK
    assert view["status"] in TRANSIENT_STATUSES
    assert view["login_required"] is False
    assert view["status"] != CnncAuthStatus.OK
    assert calls["verify"] == 0  # 读不到 state 时不得向服务端发起验证
    # 核心不变量：读取失败绝不导致原文件被空状态覆盖，Token 原值仍存在。
    assert _sha256(state_path) == before
    assert state_path.read_bytes() == raw_before
    assert _state(provider)["access_token"] == TOKEN
    assert provider.state_path.exists()

    # 恢复文件访问后，认证能正常恢复（原 Token 仍可用）。
    status = provider.preflight_check()
    view = provider.get_status()
    assert status == CnncAuthStatus.OK
    assert view["status"] == CnncAuthStatus.OK
    assert view["login_required"] is False
    assert view["access_token_redacted"].startswith(TOKEN[:7])
    assert _state(provider)["access_token"] == TOKEN
    assert calls["verify"] == 1


def test_state_read_permission_error_blocks_mutate_state_without_overwrite(tmp_path):
    provider, _calls = _make_provider(tmp_path)
    state_path = _seed_state(provider)
    before = _sha256(state_path)

    with _exclusive_handle(state_path):
        with pytest.raises(CnncAuthError) as caught:
            provider.mutate_state(lambda state: state.update(last_status="BROKEN"))
        with pytest.raises(CnncAuthError) as get_caught:
            provider.get_access_token()

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert get_caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert _sha256(state_path) == before
    assert _state(provider)["access_token"] == TOKEN
    assert _state(provider)["last_status"] == CnncAuthStatus.OK


def test_state_read_permission_error_refresh_does_not_harvest_or_overwrite(tmp_path):
    provider, calls = _make_provider(tmp_path)
    state_path = _seed_state(provider)
    before = _sha256(state_path)

    with _exclusive_handle(state_path):
        with pytest.raises(CnncAuthError) as caught:
            provider.refresh()

    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["harvest"] == 0
    assert _sha256(state_path) == before
    assert _state(provider)["access_token"] == TOKEN


def test_state_read_permission_error_with_writable_fs_preserves_token(tmp_path, monkeypatch):
    """真实审计场景：读 state 被拒绝但文件系统仍可写——绝不能把空 state 写回。

    用真实临时文件 + 仅对 state 路径的 ``Path.read_text`` 注入 PermissionError
    （模拟只读失败/共享冲突），写路径保持可用；旧实现会把 433B 有效 state
    重写成无 token 的失败 state。本测试验证 Token 与 SHA-256 完全保留，且读
    故障不被误判为人工登录。
    """
    provider, calls = _make_provider(tmp_path)
    state_path = _seed_state(provider)
    raw_before = state_path.read_bytes()
    before = _sha256(state_path)
    real_read_text = Path.read_text

    def guarded_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == state_path:
            raise PermissionError("state read denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    status = provider.preflight_check()
    view = provider.get_status()

    assert status in TRANSIENT_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["status"] != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["status"] != CnncAuthStatus.OK
    assert view["login_required"] is False
    assert calls["verify"] == 0
    assert state_path.read_bytes() == raw_before
    assert _sha256(state_path) == before
    assert json.loads(state_path.read_bytes().decode("utf-8"))["access_token"] == TOKEN

    with pytest.raises(CnncAuthError) as refresh_caught:
        provider.refresh()
    assert refresh_caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert state_path.read_bytes() == raw_before
    assert _sha256(state_path) == before

    monkeypatch.setattr(Path, "read_text", real_read_text)
    assert provider.preflight_check() == CnncAuthStatus.OK
    assert _state(provider)["access_token"] == TOKEN


# --------------------------------------------------- STATE_INVALID: corrupt data


def test_state_corrupt_json_is_preserved_and_not_treated_as_missing(tmp_path):
    provider, calls = _make_provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    raw = b'{"schema": 1, "access_token": "AT-20261214-truncated'
    provider.state_path.write_bytes(raw)
    before = _sha256(provider.state_path)

    status = provider.preflight_check()
    view = provider.get_status()

    assert status in TRANSIENT_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert status != CnncAuthStatus.OK
    assert view["status"] in TRANSIENT_STATUSES
    assert view["login_required"] is False
    assert "STATE_INVALID" in view["last_error"]
    assert calls["verify"] == 0
    assert provider.state_path.read_bytes() == raw
    assert _sha256(provider.state_path) == before

    with pytest.raises(CnncAuthError) as get_caught:
        provider.get_access_token()
    assert get_caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert provider.state_path.read_bytes() == raw

    with pytest.raises(CnncAuthError) as refresh_caught:
        provider.refresh()
    assert refresh_caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert calls["harvest"] == 0
    assert provider.state_path.read_bytes() == raw
    assert _sha256(provider.state_path) == before


def test_state_invalid_utf8_is_preserved_and_reported_recoverable(tmp_path):
    provider, _calls = _make_provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    raw = b"\xff\xfe\x00{not utf-8 access_token AT-SECRET-utf8"
    provider.state_path.write_bytes(raw)
    before = _sha256(provider.state_path)

    status = provider.preflight_check()
    view = provider.get_status()

    assert status in TRANSIENT_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is False
    assert "STATE_INVALID" in view["last_error"]
    assert "AT-SECRET-utf8" not in view["last_error"]
    assert provider.state_path.read_bytes() == raw
    assert _sha256(provider.state_path) == before


def test_state_invalid_structure_is_preserved_and_reported_recoverable(tmp_path):
    provider, _calls = _make_provider(tmp_path)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    raw = b'[{"access_token": "AT-20261214-not-an-object"}]'
    provider.state_path.write_bytes(raw)
    before = _sha256(provider.state_path)

    status = provider.preflight_check()
    view = provider.get_status()

    assert status in TRANSIENT_STATUSES
    assert view["login_required"] is False
    assert "STATE_INVALID" in view["last_error"]
    assert provider.state_path.read_bytes() == raw
    assert _sha256(provider.state_path) == before


def test_corrupt_state_with_valid_curl_is_not_silently_healed_or_overwritten(tmp_path):
    """即使 cURL 里存在可用 Token，损坏的 state 也必须保留并报可恢复错误。"""
    curl = _write_curl(tmp_path / "detail_request.curl", TOKEN)
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    raw = b'{"schema": 1, "access_token": "AT-20261214-truncated'
    provider.state_path.write_bytes(raw)
    before = _sha256(provider.state_path)

    assert provider.get_status()["status"] in TRANSIENT_STATUSES
    assert provider.get_status()["login_required"] is False
    assert provider.preflight_check() in TRANSIENT_STATUSES
    with pytest.raises(CnncAuthError) as caught:
        provider.get_access_token()
    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED

    assert provider.state_path.read_bytes() == raw
    assert _sha256(provider.state_path) == before


# ----------------------------------------------------- STATE_MISSING: unchanged


def test_state_missing_still_bootstraps_from_valid_curl_and_initializes(tmp_path):
    curl = _write_curl(tmp_path / "detail_request.curl", TOKEN)
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    assert not provider.state_path.exists()

    token = provider.get_access_token()

    assert token == TOKEN
    state = _state(provider)
    assert state["access_token"] == TOKEN
    assert state["last_status"] == CnncAuthStatus.OK
    assert state["source"] == "bootstrap_from_curl"


def test_state_missing_without_credentials_still_requires_manual_login(tmp_path):
    provider, _calls = _make_provider(tmp_path)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.SSO_LOGIN_REQUIRED
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert view["login_required"] is True


# ------------------------------------------------------- write / atomic replace


def _fail_state_replace(monkeypatch: Any, target: Path, exc: BaseException) -> None:
    real_replace = os.replace

    def flaky_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(os.fspath(dst)) == target:
            raise exc
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(cnnc_auth_core.os, "replace", flaky_replace)


def _fail_state_tmp_open(monkeypatch: Any, state_path: Path, exc: BaseException) -> None:
    real_open = Path.open

    def guarded(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if (
            "x" in mode
            and self.parent == state_path.parent
            and self.name.startswith(state_path.name + ".")
            and self.name.endswith(".tmp")
        ):
            raise exc
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)


def test_state_write_open_permission_error_does_not_publish_or_leave_partial(
    tmp_path, monkeypatch
):
    curl = _write_curl(tmp_path / "detail_request.curl", TOKEN)
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))
    _fail_state_tmp_open(monkeypatch, provider.state_path, PermissionError("denied"))

    with pytest.raises(CnncAuthError) as caught:
        provider.get_access_token()

    assert caught.value.status == CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED
    assert isinstance(caught.value.__cause__, OSError)
    assert not provider.state_path.exists()
    assert _state_tmp_files(provider) == []
    assert provider.get_status()["login_required"] is False


def test_state_replace_permission_error_keeps_old_state_and_leaves_no_tmp(
    tmp_path, monkeypatch
):
    provider, _calls = _make_provider(tmp_path)
    state_path = _seed_state(provider)
    before = _sha256(state_path)
    raw_before = state_path.read_bytes()
    _fail_state_replace(monkeypatch, state_path, PermissionError("sharing violation"))

    # 写失败必须转成可重试认证异常（而非裸 OSError 绕过 DETAIL 退款）。
    with pytest.raises(CnncAuthError) as caught:
        provider.mutate_state(lambda state: state.update(last_status="X"))

    assert caught.value.status == CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED
    assert isinstance(caught.value.__cause__, OSError)
    assert _sha256(state_path) == before
    assert state_path.read_bytes() == raw_before
    assert _state_tmp_files(provider) == []


def test_verify_ok_state_write_failure_is_transient_and_recovers(tmp_path, monkeypatch):
    provider, calls = _make_provider(tmp_path)
    state_path = _seed_state(provider, last_verify_at="2020-01-01T00:00:00+00:00")
    before = _sha256(state_path)
    _fail_state_replace(monkeypatch, state_path, PermissionError("state locked"))

    status = provider.preflight_check()

    # 预检绝不抛异常；写失败按可重试错误上报，不得显示 OK 或人工登录。
    assert status in TRANSIENT_STATUSES
    assert status != CnncAuthStatus.OK
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert calls["verify"] == 1
    assert _sha256(state_path) == before  # 原 state 完整保留
    assert _state(provider)["access_token"] == TOKEN
    view = provider.get_status()
    assert view["login_required"] is False
    # ensure_valid 也必须把写失败转成 CnncAuthError（DETAIL 退款路径依赖）。
    with pytest.raises(CnncAuthError) as ensure_caught:
        provider.ensure_valid(allow_browser_refresh=False)
    assert ensure_caught.value.status in TRANSIENT_STATUSES
    assert ensure_caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert isinstance(ensure_caught.value.__cause__, OSError)
    assert _sha256(state_path) == before
    # 备注：monkeypatch 在测试结束自动恢复；这里手工恢复以验证下一轮可继续。
    monkeypatch.undo()

    status = provider.preflight_check()
    assert status == CnncAuthStatus.OK
    assert provider.get_status()["status"] == CnncAuthStatus.OK
    assert _state(provider)["access_token"] == TOKEN
    assert _state(provider)["last_verify_at"] != "2020-01-01T00:00:00+00:00"
