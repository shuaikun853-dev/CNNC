# -*- coding: utf-8 -*-
"""AUD-08 回归：验证用 cURL 模板读取/解析异常不得静默转换为 fallback。

第三轮独立审计确认：``_build_verify_request()`` 用宽泛 ``except Exception``
把模板读取错误、解析错误和模板不存在全部混为一谈，静默切换 fallback URL。

本文件覆盖六种模板状态（真实文件 + 真实 provider + 默认 verify 构造）：

1. 模板不存在 → fallback（既有规则）；
2. 模板存在但为空 → fallback（明确允许）；
3. 模板存在且有效 → 使用模板 URL/请求；
4. 模板存在但 PermissionError → 瞬时认证异常，不 fallback；
5. 模板存在但普通 OSError → 瞬时认证异常，不 fallback；
6. 模板存在但内容损坏/解析失败 → 瞬时认证异常，不 fallback；

并验证正确的诊断分类、不误报人工登录、不泄漏原始 cURL/Cookie/Token。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from scripts.cnnc_auth_core import (
    TRANSIENT_AUTH_STATUSES,
    VERIFY_FALLBACK_URL,
    CnncAuthError,
    CnncAuthProvider,
    CnncAuthStatus,
)

TOKEN = "AT-20261216-verifytemplate012345"
TEMPLATE_URL = "https://template.invalid/quasiStandardCommodityDocumentModel/query"
SECRET_CURL = (
    "curl 'https://template.invalid/query?secret=curl-SECRET-content' "
    "-b 'token=AT-SECRET-9f8e; other=1' "
    "-H 'access-token: AT-SECRET-9f8e'"
)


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
    def __init__(self) -> None:
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float = 60) -> _FakeResponse:
        self.requests.append(request)
        return _FakeResponse({"rspCode": "0000", "rows": []})


def _provider(tmp_path: Path, template: Path) -> tuple[CnncAuthProvider, _FakeOpener]:
    opener = _FakeOpener()
    provider = CnncAuthProvider(
        state_path=tmp_path / "auth" / "cnnc_auth_state.json",
        ledger_path=tmp_path / "auth" / "cnnc_auth_ledger.jsonl",
        curl_files=(template,),
        harvest_func=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected harvest")
        ),
        exchange_func=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unexpected exchange")
        ),
        opener=opener,
        lock_wait_seconds=5.0,
    )
    provider.state_path.parent.mkdir(parents=True, exist_ok=True)
    provider.state_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "access_token": TOKEN,
                "last_status": CnncAuthStatus.OK,
                "last_verify_at": "2020-01-01T00:00:00+00:00",
                "last_failure_at": "",
            }
        ),
        encoding="utf-8",
    )
    return provider, opener


def _header(request: Any, name: str) -> str:
    return str(
        request.headers.get(name) or request.headers.get(name.title()) or ""
    )


def _write_template(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_template_uses_fallback(tmp_path):
    template = tmp_path / "detail_request.curl"
    provider, opener = _provider(tmp_path, template)

    assert provider.preflight_check() == CnncAuthStatus.OK

    assert len(opener.requests) == 1
    assert opener.requests[0].full_url == VERIFY_FALLBACK_URL
    assert _header(opener.requests[0], "access-token") == TOKEN


@pytest.mark.parametrize("content", ["", "   \n\t  "])
def test_empty_template_uses_fallback(tmp_path, content):
    template = _write_template(tmp_path / "detail_request.curl", content)
    provider, opener = _provider(tmp_path, template)

    assert provider.preflight_check() == CnncAuthStatus.OK

    assert len(opener.requests) == 1
    assert opener.requests[0].full_url == VERIFY_FALLBACK_URL
    assert _header(opener.requests[0], "access-token") == TOKEN


def test_valid_template_uses_template_request(tmp_path):
    template = _write_template(
        tmp_path / "detail_request.curl",
        "curl '%s' -b 'a=1; token=AT-OLD-000000000000000000000000; b=2' "
        "-H 'access-token: AT-OLD-000000000000000000000000' --data-raw '{}'"
        % TEMPLATE_URL,
    )
    provider, opener = _provider(tmp_path, template)

    assert provider.preflight_check() == CnncAuthStatus.OK

    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.full_url == TEMPLATE_URL
    assert _header(request, "access-token") == TOKEN
    cookie = _header(request, "cookie")
    assert "token=" + TOKEN in cookie
    assert "AT-OLD-000000000000000000000000" not in cookie
    assert "AT-OLD-000000000000000000000000" not in _header(
        request, "access-token"
    )


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: PermissionError("sharing violation"),
        lambda: OSError("transient device failure"),
    ],
    ids=["permission-error", "oserror"],
)
def test_template_read_error_is_transient_and_never_falls_back(
    tmp_path, monkeypatch, caplog, error_factory
):
    template = _write_template(tmp_path / "detail_request.curl", SECRET_CURL)
    provider, opener = _provider(tmp_path, template)
    real_read_text = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == template:
            raise error_factory()
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        status = provider.preflight_check()

    assert status in TRANSIENT_AUTH_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert status != CnncAuthStatus.OK
    assert opener.requests == []  # 读取失败绝不能切换 fallback 并发请求
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == status
    assert "template-read-error" in state["last_error"]
    assert provider.get_status()["login_required"] is False
    for text, where in (
        (state["last_error"], "state"),
        (caplog.text, "logs"),
    ):
        for secret in ("AT-SECRET-9f8e", "curl-SECRET-content"):
            assert secret not in text, f"{secret!r} leaked into {where}"


def test_corrupt_template_parse_error_is_transient_and_never_falls_back(
    tmp_path, caplog
):
    template = _write_template(
        tmp_path / "detail_request.curl",
        "curl '" + TEMPLATE_URL + "' -H 'access-token: " + "AT-SECRET-9f8e",
    )
    provider, opener = _provider(tmp_path, template)

    with caplog.at_level(logging.WARNING, logger="scripts.cnnc_auth_core"):
        status = provider.preflight_check()

    assert status in TRANSIENT_AUTH_STATUSES
    assert status != CnncAuthStatus.SSO_LOGIN_REQUIRED
    assert status != CnncAuthStatus.OK
    assert opener.requests == []  # 解析失败不能悄悄切换请求路径
    state = json.loads(provider.state_path.read_text(encoding="utf-8"))
    assert state["last_status"] == status
    assert "template-invalid" in state["last_error"]
    assert provider.get_status()["login_required"] is False
    for text, where in (
        (state["last_error"], "state"),
        (caplog.text, "logs"),
    ):
        assert "AT-SECRET-9f8e" not in text
        assert "curl-SECRET-content" not in text


def test_default_verify_read_error_preserves_current_transient_classification(
    tmp_path, monkeypatch
):
    template = _write_template(tmp_path / "detail_request.curl", SECRET_CURL)
    provider, opener = _provider(tmp_path, template)
    real_read_text = Path.read_text

    def guarded(self: Path, *args: Any, **kwargs: Any) -> str:
        if Path(self) == template:
            raise PermissionError("locked")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    with pytest.raises(CnncAuthError) as caught:
        provider._verify(TOKEN)

    assert caught.value.status == CnncAuthStatus.AUTH_RETRY_FAILED
    assert caught.value.status in TRANSIENT_AUTH_STATUSES
    assert isinstance(caught.value.__cause__, PermissionError)
    assert caught.value.safe_code == "template-read-error"
    assert opener.requests == []
