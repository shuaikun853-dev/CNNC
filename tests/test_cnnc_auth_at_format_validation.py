# -*- coding: utf-8 -*-
"""AUTH-08 回归：损坏/不完整 Token 不得被发布或标记为正常登录。

第二轮审计确认：cURL 引导使用 ``AT_RE.search()`` 提取 Token，没有统一走严格
的 ``is_access_token()``；不完整的 ``AT-`` 片段会被写入 state 并标记
``CNNC_AUTH_OK``，随后 verify 失败但 Dashboard 仍显示正常。另外 preflight
verify 失败后只返回状态、不落盘，state 仍保留 ``CNNC_AUTH_OK``。

本文件锁定：

* 提取 Token 后必须严格校验（前缀/长度/空白/引号/分号）；
* 不合法 Token 不写 state、不显示 OK；
* ``_bootstrap_available`` 与 ``get_access_token`` 使用同一校验规则；
* 已有有效 Token 不被损坏 cURL 覆盖；
* Token 格式合法但服务端验证失败时，不得继续显示健康状态；
* 正常新门户 Token 获取流程不变。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts import cnnc_auth_core as cnnc_auth_core
from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES as TRANSIENT_STATUSES,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
    is_access_token,
)

QUERY_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)
VALID_AT = "AT-20261214-validtoken0123456789"
NEW_PORTAL_AT = "AT-{WEB}:TEST-0123456789ABCDEF0123456789ABCDEF"
OTHER_VALID_AT = "AT-20261214-otherexistingtoken0123"


class _NoNetworkOpener:
    def open(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("tests must not perform real network I/O")


class _FakeHeaders:
    pass


class _FakeResponse:
    headers = _FakeHeaders()

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _FakeOpener:
    def __init__(self, events: list[Any]) -> None:
        self.events = list(events)
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float = 60) -> _FakeResponse:
        self.requests.append(request)
        event = self.events.pop(0)
        if isinstance(event, BaseException):
            raise event
        return _FakeResponse(event)


def _write_curl(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _curl_header(token_text: str) -> str:
    return (
        "curl '%s' -b 'a=1; token=%s; b=2' -H 'access-token: %s'"
        % (QUERY_URL, token_text, token_text)
    )


def _make_provider(
    tmp_path: Path,
    *,
    curl_files: tuple[Path, ...] = (),
    verify_result: bool = True,
    harvest: Any | None = None,
    exchange: Any | None = None,
) -> tuple[CnncAuthProvider, dict[str, int]]:
    calls = {"verify": 0, "harvest": 0, "exchange": 0}

    def verify(_at: str, timeout: float = 30.0) -> bool:
        calls["verify"] += 1
        return verify_result

    def default_harvest(**_kwargs: Any) -> Any:
        calls["harvest"] += 1
        raise AssertionError("test did not inject harvest")

    def default_exchange(_oc: str, timeout: float = 30.0) -> str:
        calls["exchange"] += 1
        raise AssertionError("test did not inject exchange")

    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=tuple(curl_files),
        harvest_func=harvest or default_harvest,
        exchange_func=exchange or default_exchange,
        verify_func=verify,
        opener=_NoNetworkOpener(),
        lock_wait_seconds=5.0,
    )
    return provider, calls


def _seed_state(provider: CnncAuthProvider, **fields: Any) -> None:
    payload: dict[str, Any] = {
        "schema": 1,
        "access_token": OTHER_VALID_AT,
        "last_status": CnncAuthStatus.OK,
        "last_verify_at": "2020-01-01T00:00:00+00:00",
    }
    payload.update(fields)
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(json.dumps(payload), encoding="utf-8")


def _state(provider: CnncAuthProvider) -> dict[str, Any]:
    return json.loads(provider.state_path.read_text(encoding="utf-8"))


# ------------------------------------------------------- malformed extraction


@pytest.mark.parametrize(
    "token_text",
    [
        "AT-",  # 只有前缀
        "AT-abc",  # 太短
        "AT-1234567890",  # 长度不足 20
        "AT-{WEB}:trunc",  # 截断的新门户 token
        "AT-20261214-has space",  # 含空白
        "AT-20261214-has;token",  # 含分号
    ],
)
def test_malformed_curl_token_never_published_or_marked_ok(tmp_path, token_text):
    curl = _write_curl(tmp_path / "detail_request.curl", _curl_header(token_text))
    provider, calls = _make_provider(tmp_path, curl_files=(curl,))
    assert is_access_token(token_text) is False

    with pytest.raises(CnncAuthError) as caught:
        provider.get_access_token()

    assert caught.value.status in TRANSIENT_STATUSES
    assert caught.value.status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert not provider.state_path.exists()
    view = provider.get_status()
    assert view["status"] != CnncAuthStatus.OK
    assert view["status"] in TRANSIENT_STATUSES
    assert view["login_required"] is False
    assert calls["verify"] == 0

    status = provider.preflight_check()
    assert status != CnncAuthStatus.OK
    assert status in TRANSIENT_STATUSES
    # 预检可以落"失败元数据"（无 access_token），但绝不能把损坏 Token 发布进 state。
    if provider.state_path.exists():
        state = _state(provider)
        assert not state.get("access_token")
        assert state.get("last_status") != CnncAuthStatus.OK
        assert state.get("last_status") in TRANSIENT_STATUSES


def test_empty_curl_token_never_marked_ok(tmp_path):
    curl = _write_curl(
        tmp_path / "detail_request.curl",
        "curl '%s' -H 'access-token: ' -b 'token=' " % QUERY_URL,
    )
    provider, calls = _make_provider(tmp_path, curl_files=(curl,))

    with pytest.raises(CnncAuthError):
        provider.get_access_token()

    assert not provider.state_path.exists()
    view = provider.get_status()
    assert view["status"] != CnncAuthStatus.OK
    assert calls["verify"] == 0


def test_truncated_curl_ending_at_prefix_is_recoverable_not_ok(tmp_path):
    """cURL 在 AT- 前缀处被截断：不得把不完整片段当有效凭证。"""
    curl = _write_curl(
        tmp_path / "detail_request.curl",
        "curl '%s' -H 'access-token: AT-" % QUERY_URL,
    )
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))

    with pytest.raises(CnncAuthError) as caught:
        provider.get_access_token()

    assert caught.value.status in TRANSIENT_STATUSES
    assert not provider.state_path.exists()
    assert provider.get_status()["status"] != CnncAuthStatus.OK


# ------------------------------------------------------------ valid token flow


def test_valid_new_portal_token_is_published_normally(tmp_path):
    curl = _write_curl(tmp_path / "detail_request.curl", _curl_header(NEW_PORTAL_AT))
    provider, calls = _make_provider(tmp_path, curl_files=(curl,))
    assert is_access_token(NEW_PORTAL_AT)

    token = provider.get_access_token()

    assert token == NEW_PORTAL_AT
    state = _state(provider)
    assert state["access_token"] == NEW_PORTAL_AT
    assert state["last_status"] == CnncAuthStatus.OK
    assert state["source"] == "bootstrap_from_curl"
    assert provider.preflight_check() == CnncAuthStatus.OK
    assert calls["verify"] == 1
    assert provider.get_status()["login_required"] is False


def test_existing_valid_token_not_overwritten_by_damaged_curl(tmp_path):
    provider, _calls = _make_provider(tmp_path)
    _seed_state(provider)
    # cURL 内容损坏/截断，但 state 中已有有效 Token。
    curl = _write_curl(
        tmp_path / "detail_request.curl",
        "curl '%s' -H 'access-token: AT-{WEB}:tru" % QUERY_URL,
    )
    provider.curl_files = (curl,)

    token = provider.get_access_token()

    assert token == OTHER_VALID_AT
    state = _state(provider)
    assert state["access_token"] == OTHER_VALID_AT
    assert state["last_status"] == CnncAuthStatus.OK
    assert provider.get_status()["status"] == CnncAuthStatus.OK
    assert provider.get_status()["login_required"] is False


def test_unrelated_header_token_is_not_treated_as_credential(tmp_path):
    """只有合法认证字段才算 cURL 凭证；无关请求头里的 AT 形态文本不得发布。"""
    unrelated = "AT-20261217-unrelatedheader012345"
    curl = _write_curl(
        tmp_path / "detail_request.curl",
        "curl '%s' -H 'X-Trace: %s' -H 'accept: application/json'"
        % (QUERY_URL, unrelated),
    )
    provider, calls = _make_provider(tmp_path, curl_files=(curl,))

    assert provider._bootstrap_available() in (False, None)
    with pytest.raises(CnncAuthError):
        provider.get_access_token()
    assert not provider.state_path.exists()
    assert calls["verify"] == 0


def test_unrelated_header_token_before_legit_auth_field_is_ignored(tmp_path):
    unrelated = "AT-20261217-unrelatedheader012345"
    curl = _write_curl(
        tmp_path / "detail_request.curl",
        "curl '%s' -H 'X-Trace: %s' -H 'access-token: %s' -b 'token=%s'"
        % (QUERY_URL, unrelated, NEW_PORTAL_AT, NEW_PORTAL_AT),
    )
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))

    assert provider.get_access_token() == NEW_PORTAL_AT
    assert _state(provider)["access_token"] == NEW_PORTAL_AT


# ------------------------------------- bootstrap_available same validation rule


@pytest.mark.parametrize(
    "content,expected_valid",
    [
        (_curl_header(VALID_AT), True),
        (_curl_header("AT-abc"), False),
        (_curl_header("AT-{WEB}:trunc"), False),
        ("curl 'https://example.invalid' -H 'accept: json'", False),
        ("curl 'https://example.invalid' -H 'access-token: AT-", False),
    ],
)
def test_bootstrap_available_and_get_access_token_agree(tmp_path, content, expected_valid):
    curl = _write_curl(tmp_path / "detail_request.curl", content)
    provider, _calls = _make_provider(tmp_path, curl_files=(curl,))

    available = provider._bootstrap_available()
    if expected_valid:
        assert available is True
        assert provider.get_access_token() == VALID_AT
    else:
        # 无有效 Token（含损坏/截断片段）时不能报 OK；与 get_access_token 一致。
        assert available in (False, None)
        with pytest.raises(CnncAuthError):
            provider.get_access_token()
        view = provider.get_status()
        assert view["status"] != CnncAuthStatus.OK


# ------------------------------------------- verify failure must not show healthy


def test_valid_format_token_with_server_verify_failure_not_marked_healthy(tmp_path):
    curl = _write_curl(tmp_path / "detail_request.curl", _curl_header(VALID_AT))
    provider, calls = _make_provider(tmp_path, curl_files=(curl,), verify_result=False)

    status = provider.preflight_check()

    assert status == CnncAuthStatus.AT_VERIFY_FAILED
    assert status != CnncAuthStatus.OK
    assert calls["verify"] == 1
    state = _state(provider)
    assert state["access_token"] == VALID_AT  # 凭证保留，供人工恢复/排查
    assert state["last_status"] == CnncAuthStatus.AT_VERIFY_FAILED
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.AT_VERIFY_FAILED
    assert view["status"] != CnncAuthStatus.OK
    assert view["login_required"] is True


def test_verify_failure_after_existing_ok_overwrites_healthy_status(tmp_path):
    provider, _calls = _make_provider(tmp_path, verify_result=False)
    _seed_state(provider, last_status=CnncAuthStatus.OK)

    assert provider.preflight_check() == CnncAuthStatus.AT_VERIFY_FAILED

    state = _state(provider)
    assert state["last_status"] == CnncAuthStatus.AT_VERIFY_FAILED
    assert state["access_token"] == OTHER_VALID_AT
    view = provider.get_status()
    assert view["status"] == CnncAuthStatus.AT_VERIFY_FAILED
    assert view["login_required"] is True


# -------------------------------------------- browser_at strict validation


def test_invalid_browser_at_falls_back_to_external_exchange(tmp_path):
    invalid_browser_at = "AT-short"
    new_at = "AT-20261214-fallbackexchange012345"
    assert is_access_token(invalid_browser_at) is False
    assert is_access_token(new_at) is True

    seen = {"harvest": 0, "exchange": 0}

    def harvest(**_kwargs: Any) -> tuple[str, str]:
        seen["harvest"] += 1
        return "OC-1-x", invalid_browser_at

    def exchange(_oc: str, timeout: float = 30.0) -> str:
        seen["exchange"] += 1
        return new_at

    provider, calls = _make_provider(
        tmp_path, harvest=harvest, exchange=exchange, verify_result=True
    )

    token = provider.refresh(force=True)

    assert token == new_at
    assert seen == {"harvest": 1, "exchange": 1}
    assert _state(provider)["access_token"] == new_at
