# -*- coding: utf-8 -*-
"""CNNC 生产认证 provider 核心模块。

CNNC 无 refresh-token API，刷新链为：
    1. subprocess 运行 ``python scripts/cnnc_auth_browser.py harvest`` 收割一次性
       OC 授权码（stdout 单行 ``OC=<code>``；浏览器内同源交换成功时在 OC= 行后
       追加单行 ``AT=<token>``；SSO 会话失效时 exit 2）。
    2. harvest 未带回 AT 时：urllib POST
       ``/cnnc-gateway/pm/n/anon/account/login``（body ``{"code": OC}``，
       带 Content-Type/mk-request/Accept/Origin/Referer，无 cookie、无 WAF）
       换取新 AT（响应 ``data.token``，兼容顶层 ``token``）。2026-09-02 实测：
       午后 WAF 对裸 Python 请求返回 502，浏览器内同源 fetch 返回
       200/success:true，故浏览器带回的 AT 优先、跳过本步裸交换。
    3. 用只读业务查询验证新 AT 有效后，原子写入 state 并同步三个业务 cURL 文件。

所有依赖（harvest/exchange/verify/opener/路径/时钟）均可注入，测试完全 hermetic。
"""

from __future__ import annotations

import errno
import json
import hashlib
import hmac
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NamedTuple
from uuid import uuid4

logger = logging.getLogger(__name__)

try:
    from scripts.cnnc_auth_paths import get_auth_data_dir
    from scripts.auth_manager import _payload_is_auth_failure
    from scripts.curl_utils import (
        apply_curl_headers,
        internal_direct_opener,
        load_curl_command,
        parse_curl_command,
    )
except ModuleNotFoundError:  # Direct invocation from scripts/.
    from cnnc_auth_paths import get_auth_data_dir
    from auth_manager import _payload_is_auth_failure
    from curl_utils import (
        apply_curl_headers,
        internal_direct_opener,
        load_curl_command,
        parse_curl_command,
    )


ROOT = Path(__file__).resolve().parents[1]
AUTH_DATA_DIR = get_auth_data_dir(ROOT)
DEFAULT_STATE_PATH = AUTH_DATA_DIR / "cnnc_auth_state.json"
DEFAULT_LEDGER_PATH = AUTH_DATA_DIR / "cnnc_auth_ledger.jsonl"
CURL_SYNC_FILES = (
    AUTH_DATA_DIR / "latest_cnnc_query.curl",
    AUTH_DATA_DIR / "detail_request.curl",
    AUTH_DATA_DIR / "cnnc_biaozhun.curl",
)

ANON_LOGIN_URL = "https://one.cnncecp.com/cnnc-gateway/pm/n/anon/account/login"
VERIFY_FALLBACK_URL = (
    "https://one.cnncecp.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)
VERIFY_FALLBACK_HEADERS: list[tuple[str, str]] = [
    ("Content-Type", "application/json"),
    ("Accept", "application/json, text/plain, */*"),
    ("mk-request", "41"),
    ("Origin", "https://one.cnncecp.com"),
    ("Referer", "https://one.cnncecp.com/cnnc-web/"),
]

HARVEST_TIMEOUT_SECONDS = 180.0
EXCHANGE_TIMEOUT_SECONDS = 30.0
VERIFY_TIMEOUT_SECONDS = 30.0
CURL_BACKUP_KEEP = 5
CURL_SYNC_EVIDENCE_SCHEMA = 1

# SSO 断路器：harvest 失败（SSO 会话失效）后的冷却窗口，避免每个 tick 都弹浏览器。
SSO_RETRY_COOLDOWN_SECONDS = 900.0
# AUTH-05：失败时间戳相对当前时钟的微小未来偏差容忍（时钟精度/轻微漂移）。
# 超过该偏差视为时钟回拨/时间戳异常：记录安全诊断并把冷却视为已过期，
# 避免未来时间戳把 900 秒冷却无限延长。
COOLDOWN_CLOCK_SKEW_TOLERANCE_SECONDS = 30.0
# preflight 缓存窗口：verify 通过后 6 小时内不再发网络验证请求。
PREFLIGHT_MAX_VERIFY_AGE_SECONDS = 6 * 3600.0

AT_PATTERN = r"AT-[^\s'\";]+"
AT_RE = re.compile(AT_PATTERN)
AT_COOKIE_RE = re.compile(r"token=" + AT_PATTERN)

# state 文件读取条件（AUTH-02）：不能把"读失败/内容损坏"折叠成"文件不存在"。
STATE_OK = "STATE_OK"
STATE_MISSING = "STATE_MISSING"
STATE_READ_ERROR = "STATE_READ_ERROR"
STATE_INVALID = "STATE_INVALID"


def is_access_token(value: object) -> bool:
    """新/旧中核 AT 的宽松形态判定（不解析语义，只防注入/空白）。"""
    if not isinstance(value, str):
        return False
    token = value.strip()
    return (
        token.startswith("AT-")
        and 20 <= len(token) <= 200
        and not re.search(r"[\s'\";]", token)
    )


def _valid_persisted_token(state: dict[str, Any] | None) -> str:
    """返回通过统一 ``is_access_token`` 校验的持久化 Token，否则空串。

    AUD-04：所有读取持久化 Token 的入口都必须经过这里；非法/损坏/非字符串值
    绝不能被当作可用凭证，也不能仅凭 ``last_status=CNNC_AUTH_OK`` 判健康。
    """
    raw = (state or {}).get("access_token")
    if not isinstance(raw, str):
        return ""
    token = raw.strip()
    return token if is_access_token(token) else ""


def _persisted_token_present(state: dict[str, Any] | None) -> bool:
    """state 是否显式保存了 access_token 字段（空/None/非字符串也算存在）。

    字段缺失（旧 state/从未 bootstrap）与字段存在但损坏必须区分：后者是
    AUD-04 的“持久化损坏 Token”，不能按“无凭证”升级为人工登录。
    """
    return "access_token" in (state or {})


def _extract_valid_access_token(text: str) -> tuple[str, bool]:
    """从 cURL 的合法认证字段提取严格合法的 AT。

    AUTH-08：``AT_RE.search()`` 可能命中不完整/被截断的 ``AT-`` 片段；
    只有通过 :func:`is_access_token` 的候选才允许发布。返回
    ``(valid_token, saw_at_like_fragment)``；发现任意 ``AT-`` 形态但都不合法时
    ``saw_at_like_fragment=True``（调用方按可恢复错误处理，不误判人工登录）。

    审计补充：Token 只允许来自 ``access-token`` 请求头或 Cookie 的 ``token=``
    字段；无关请求头、URL 或请求体里的 ``AT-…`` 文本不得被当作凭证。
    """
    raw = str(text or "")
    saw_invalid = False
    try:
        parsed = parse_curl_command(raw)
    except Exception:  # noqa: BLE001 — unparseable cURL cannot prove a credential
        return "", "AT-" in raw
    candidates: list[str] = []
    cookie_values: list[str] = []
    for name, value in parsed.get("headers") or []:
        header_name = str(name or "").strip().lower()
        if header_name == "access-token":
            candidates.append(str(value or "").strip())
        elif header_name == "cookie":
            cookie_values.append(str(value or ""))
    if parsed.get("cookie"):
        cookie_values.append(str(parsed["cookie"]))
    for cookie in cookie_values:
        for part in cookie.split(";"):
            key, sep, value = part.partition("=")
            if sep and key.strip().lower() == "token":
                candidates.append(value.strip())
    for candidate in candidates:
        if is_access_token(candidate):
            return candidate, saw_invalid
        if "AT-" in candidate:
            saw_invalid = True
    if not candidates and "AT-" in raw:
        # 没有任何合法认证字段时，原始文本里的 AT 形态只作为诊断信号。
        saw_invalid = True
    return "", saw_invalid


def replace_token_fields(text: str, token: str) -> tuple[str, int]:
    """按字段替换 token：Cookie 的 ``token=`` 与 ``access-token:`` 头。

    新门户 token 形如 ``AT-{WEB}:XXXXXX-<32hex>``，旧 ``AT_RE`` 不再匹配；
    字段替换对新旧格式都有效。返回 (new_text, replacement_count)。
    """
    new_text, n1 = re.subn(
        r"(?i)(token=)[^;'\"\s]+", lambda m: m.group(1) + token, text)
    new_text, n2 = re.subn(
        r"(?i)(access-token:\s*)[^\s'\"]+", lambda m: m.group(1) + token, new_text)
    return new_text, n1 + n2


def _curl_credential_values(parsed: Mapping[str, Any]) -> list[str]:
    """All token-bearing values understood by the cURL templates."""

    values: list[str] = []
    cookie_values: list[str] = []
    for name, raw_value in parsed.get("headers") or []:
        header = str(name or "").strip().lower()
        value = str(raw_value or "").strip()
        if header in {"access-token", "token"}:
            values.append(value)
        elif header == "cookie":
            cookie_values.append(str(raw_value or ""))
    if parsed.get("cookie"):
        cookie_values.append(str(parsed.get("cookie") or ""))
    for raw_cookie in cookie_values:
        for part in raw_cookie.split(";"):
            name, sep, value = part.partition("=")
            if sep and name.strip().lower() == "token":
                values.append(value.strip())
    return values


def _curl_text_has_target_credentials(
    parsed: Mapping[str, Any], text: str, token: str
) -> bool:
    """Credential fields must all name the planned token; token-free templates pass."""

    values = _curl_credential_values(parsed)
    if values:
        return all(value == token for value in values)
    legacy_matches = AT_RE.findall(text)
    if legacy_matches:
        return all(value == token for value in legacy_matches)
    # 没有任何可核验的目标凭据字段：不能把“无需替换”误当作同步成功。
    return False


_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


class CnncAuthStatus:
    """状态机常量（Dashboard 与日志共用）。"""

    OK = "CNNC_AUTH_OK"
    REFRESHED = "CNNC_AUTH_REFRESHED"
    REFRESH_IN_PROGRESS = "CNNC_AUTH_REFRESH_IN_PROGRESS"
    SSO_LOGIN_REQUIRED = "SSO_LOGIN_REQUIRED"
    WAF_CHALLENGE_FAILED = "WAF_CHALLENGE_FAILED"
    BROWSER_START_FAILED = "BROWSER_START_FAILED"
    BROWSER_CONNECT_FAILED = "BROWSER_CONNECT_FAILED"
    OC_NOT_CAPTURED = "OC_NOT_CAPTURED"
    OC_EXCHANGE_FAILED = "OC_EXCHANGE_FAILED"
    AT_VERIFY_FAILED = "AT_VERIFY_FAILED"
    CREDENTIAL_PUBLISH_FAILED = "CREDENTIAL_PUBLISH_FAILED"
    CURL_SYNC_FAILED = "CURL_SYNC_FAILED"
    AUTH_RETRY_FAILED = "AUTH_RETRY_FAILED"
    # §16 新增状态码
    AUTH_REFRESH_DEADLINE_EXCEEDED = "AUTH_REFRESH_DEADLINE_EXCEEDED"
    CNNC_WAF_CONTEXT_STALE = "CNNC_WAF_CONTEXT_STALE"
    LOGIN_RECOVERY_FAILED = "LOGIN_RECOVERY_FAILED"


class CnncAuthError(RuntimeError):
    """带状态码的 CNNC 认证异常。"""

    def __init__(
        self, status: str, message: str = "", *, safe_code: str = ""
    ) -> None:
        super().__init__(message or status)
        self.status = status
        #: 允许进入安全诊断的固定短代码（如 exit=5），绝不允许凭证/原始消息。
        self.safe_code = str(safe_code or "")


class _StateReadError(CnncAuthError):
    """内部异常：state 文件存在但读取/解析失败（绝不等价于空 state）。"""

    def __init__(self, condition: str, cause: BaseException | None = None) -> None:
        super().__init__(
            CnncAuthStatus.AUTH_RETRY_FAILED,
            f"{condition}: state file unavailable",
        )
        self.condition = condition
        self.cause = cause


class _StateRead(NamedTuple):
    """一次 state 读取的分类结果（STATE_OK/MISSING/READ_ERROR/INVALID）。"""

    condition: str
    state: dict[str, Any] | None
    cause: BaseException | None
    diagnostic: str


class CredentialSignature(NamedTuple):
    """观察到的凭证代际：Token + 发布/验证时间戳（AUD-01 比较依据）。"""

    token: str
    obtained_at: str
    last_refresh_at: str
    last_verify_at: str


class _StaleCredentialFailure(Exception):
    """内部信号：失败结果属于已被并发新凭证取代的旧观察，拒绝写入 state。"""


def _credential_signature(state: dict[str, Any] | None) -> CredentialSignature:
    """凭证代际签名：Token + 发布/验证时间戳（旧 state 缺字段时为空串兼容）。

    AUD-01：比较必须覆盖“Token 文本未变但已有成功验证/重新发布”的情况，
    因此把 obtained_at/last_refresh_at/last_verify_at 一并纳入代际；字段缺失
    的旧 state 仍可比较（空串），不要求迁移或新增必填字段。
    """
    current = state or {}
    raw_token = current.get("access_token")
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    return CredentialSignature(
        token,
        str(current.get("obtained_at") or ""),
        str(current.get("last_refresh_at") or ""),
        str(current.get("last_verify_at") or ""),
    )


def credential_version(state: dict[str, Any] | None) -> str:
    """Non-secret generation fingerprint used by conditional publishers.

    New state writes include a random ``state_version``.  Historical states
    without that additive field fall back to a digest of the existing
    credential signature, so concurrent publishers still have a stable CAS
    token without requiring any migration or logging credentials.
    """

    current = state or {}
    explicit = current.get("state_version")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    signature = _credential_signature(current)
    if not signature.token:
        return "no-credential"
    encoded = json.dumps(list(signature), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sig-" + hashlib.sha256(encoded).hexdigest()[:24]


def _credential_superseded(
    observed: CredentialSignature | None,
    state: dict[str, Any],
) -> bool:
    """当前 state 已持有不同于观察值且合法的凭证 → 旧失败必须丢弃。"""
    if observed is None:
        return False
    current = _credential_signature(state)
    if current == observed:
        return False
    return is_access_token(current[0])


def _remember_credential_signature(
    holder: list[CredentialSignature] | None,
    state: dict[str, Any] | None,
) -> None:
    """把最近一次观察到的凭证代际记录到调用方的 holder（若有）。"""
    if holder is not None:
        holder[:] = [_credential_signature(state)]


# ------------------------------------------------------------------ 状态分类
#
# AUTH-07：认证状态的唯一权威分类。Provider（get_status/login_required）、
# Dashboard（消费 get_status）、Closeout（app.services.cnnc_auth_outage 委托
# 本分类）、Prewarm（认证读取门禁）、认证异常传播全部复用这里，禁止各自维护
# 状态集合造成"Dashboard 说不需要登录、Closeout 说需要登录"的状态漂移。


class AuthStatusClass(NamedTuple):
    """一个 CnncAuthStatus 的四维业务语义（全调用方共用）。"""

    requires_manual_login: bool
    transient: bool
    pauses_business: bool
    auto_recover: bool


HEALTHY_AUTH_STATUSES = frozenset({
    CnncAuthStatus.OK,
    CnncAuthStatus.REFRESHED,
})

#: 需要人工重新登录/导入登录态的已确认失效状态（含旧 harvest 遗留状态）。
MANUAL_LOGIN_AUTH_STATUSES = frozenset({
    CnncAuthStatus.SSO_LOGIN_REQUIRED,
    CnncAuthStatus.LOGIN_RECOVERY_FAILED,
    CnncAuthStatus.OC_NOT_CAPTURED,
    CnncAuthStatus.OC_EXCHANGE_FAILED,
    CnncAuthStatus.WAF_CHALLENGE_FAILED,
    CnncAuthStatus.AT_VERIFY_FAILED,
})

#: 瞬时/基础设施状态：停止当前业务并退款，但不需要人工登录、允许自动恢复。
TRANSIENT_AUTH_STATUSES = frozenset({
    CnncAuthStatus.REFRESH_IN_PROGRESS,
    CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
    CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED,
    CnncAuthStatus.CURL_SYNC_FAILED,
    CnncAuthStatus.AUTH_RETRY_FAILED,
    CnncAuthStatus.BROWSER_CONNECT_FAILED,
    CnncAuthStatus.CNNC_WAF_CONTEXT_STALE,
    CnncAuthStatus.BROWSER_START_FAILED,
})

#: 浏览器刷新冷却状态集合（AUTH-04/05 的 last_failure_at 起算范围）。
#: 与"是否需要人工登录"是正交问题：冷却只约束自动浏览器刷新，不阻止从
#: cURL 读取合法的新门户 Token。
COOLDOWN_AUTH_STATUSES = frozenset({
    CnncAuthStatus.SSO_LOGIN_REQUIRED,
    CnncAuthStatus.BROWSER_START_FAILED,
    CnncAuthStatus.BROWSER_CONNECT_FAILED,
    CnncAuthStatus.OC_NOT_CAPTURED,
    CnncAuthStatus.OC_EXCHANGE_FAILED,
    CnncAuthStatus.AT_VERIFY_FAILED,
    CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
    CnncAuthStatus.AUTH_RETRY_FAILED,
    CnncAuthStatus.WAF_CHALLENGE_FAILED,
    CnncAuthStatus.LOGIN_RECOVERY_FAILED,
})


def classify_auth_status(status: str | None) -> AuthStatusClass:
    """唯一权威分类：人工登录 / 瞬时 / 暂停业务 / 允许自动恢复。

    未知/新增的非空状态按 fail-safe 归为"需要人工处理"，与既有 closeout 行为
    一致；空状态（无信号）不宣称需要人工登录。
    """
    text = str(status or "").strip()
    if not text or text in HEALTHY_AUTH_STATUSES:
        return AuthStatusClass(
            requires_manual_login=False,
            transient=False,
            pauses_business=False,
            auto_recover=True,
        )
    if text in TRANSIENT_AUTH_STATUSES:
        return AuthStatusClass(
            requires_manual_login=False,
            transient=True,
            pauses_business=True,
            auto_recover=True,
        )
    return AuthStatusClass(
        requires_manual_login=True,
        transient=False,
        pauses_business=True,
        auto_recover=False,
    )


def requires_manual_login(status: str | None) -> bool:
    return classify_auth_status(status).requires_manual_login


def redact_secret(value: str) -> str:
    """脱敏：保留前 7 字符 + ``***``（如 AT-128937-xxx → AT-128***）。"""
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= 7:
        return "***"
    return value[:7] + "***"


_PERSISTED_ERROR_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Token 本体（新/旧格式）。
    (re.compile(r"AT-[^\s'\";,]+"), "AT-***"),
    # Bearer <value>。
    (re.compile(r"(?i)\bBearer\s+[^\s'\";,]+"), "Bearer ***"),
    # Authorization: Bearer/Basic/... <value>（任意认证 scheme 都必须整体去除）。
    (
        re.compile(
            r"(?i)\b(?:authorization|proxy-authorization)\s*[:=]\s*"
            r"(?:[A-Za-z][A-Za-z0-9_-]*\s+)?[^\s'\";,]+"
        ),
        "authorization=***",
    ),
    # Cookie/Set-Cookie：覆盖 a=1; SESSION=secret; b=2 这类多对值。
    (
        re.compile(
            r"(?i)\b(?:set-)?cookie\s*[:=]\s*"
            r"(?:[^;\s,]+=[^;\s,]+(?:\s*;\s*[^;\s,]+=[^;\s,]+)*|[^\s,;]+)"
        ),
        "cookie=***",
    ),
    # Cookie-<value> 形式（历史错误文本）。
    (re.compile(r"(?i)\bcookie\b[-:=]\s*[^\s'\";,]+"), "cookie=***"),
    # token=... / access-token: ... / password=... 等凭证字段。
    (
        re.compile(
            r"(?i)\b(?:access[-_]?token|x-access-token|refresh[-_]?token|"
            r"auth[-_]?token|token|password|passwd|secret|api[-_]?key|"
            r"apikey|blade-auth)\s*[:=]\s*[^\s'\";,]+"
        ),
        "***",
    ),
    # 裸 JWT（eyJ...）。
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
            r"(?:\.[A-Za-z0-9_-]{8,})?\b"
        ),
        "[REDACTED]",
    ),
)


def _redact_persisted_error(value: object) -> str:
    """脱敏历史 state.last_error：旧版本可能曾把原始异常消息落盘。

    只用于对外展示（Provider status / CLI / Dashboard）；绝不改变 state 文件
    本身，也不影响新失败的安全诊断生成。
    """
    text = str(value or "")
    if not text:
        return ""
    for pattern, replacement in _PERSISTED_ERROR_SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _safe_exception_diagnostics(exc: BaseException, operation: str) -> str:
    """安全的异常诊断：只保留类型、cause 类型和调用栈位置。

    绝不使用 ``str(exc)``、异常参数、源码行或局部变量：原始消息可能携带
    AT/Cookie/Authorization 等凭证。诊断本身失败也不得改变异常分类。
    """
    try:
        types = [type(exc).__name__]
        tb = exc.__traceback__
        seen: set[int] = set()
        cause = exc.__cause__ or exc.__context__
        while cause is not None and len(types) < 4 and id(cause) not in seen:
            seen.add(id(cause))
            types.append(type(cause).__name__)
            if tb is None:
                tb = cause.__traceback__
            cause = cause.__cause__ or cause.__context__
        safe_code = str(getattr(exc, "safe_code", "") or "")
        code_suffix = f" [{safe_code[:40]}]" if safe_code else ""
        frames = traceback.extract_tb(tb)[-4:] if tb is not None else []
        locations = " <- ".join(
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
            for frame in frames
        )
        suffix = f" at {locations}" if locations else ""
        return f"{operation}: {' <- '.join(types)}{code_suffix}{suffix}"
    except Exception:  # noqa: BLE001 — 诊断失败不得掩盖原始异常
        return f"{operation}: {type(exc).__name__}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_to_epoch(value: str) -> float | None:
    """ISO 时间转 epoch 秒；解析失败返回 None（调用方按过期处理）。"""
    try:
        parsed = datetime.fromisoformat(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _thread_lock(lock_path: Path) -> threading.RLock:
    key = str(lock_path.resolve())
    with _LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def _process_lock(
    path: Path, *, wait_seconds: float, monotonic: Callable[[], float]
) -> Iterator[None]:
    """进程级文件锁（1 字节），限时等待。

    Windows 用 msvcrt LK_NBLCK 非阻塞尝试，POSIX 用
    flock 非阻塞轮询；两者都在循环里受 wait_seconds 截止时间约束，超时抛
    REFRESH_IN_PROGRESS。msvcrt 文件锁随进程死亡自动释放，死进程无需清理。
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError as exc:
        # AUTH-03：锁目录/锁文件 I/O 失败是本地认证基础设施瞬时故障，必须转成
        # CnncAuthError（保留 cause），否则会绕过 DETAIL 的认证中断与退款路径。
        raise CnncAuthError(
            CnncAuthStatus.AUTH_RETRY_FAILED,
            _safe_exception_diagnostics(exc, "刷新锁 I/O 失败"),
        ) from exc
    deadline = monotonic() + max(0.0, float(wait_seconds))
    with handle:
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
        except OSError as exc:
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                _safe_exception_diagnostics(exc, "刷新锁初始化失败"),
            ) from exc
        locked = False
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    remaining = deadline - monotonic()
                    if remaining <= 0.0:
                        raise CnncAuthError(
                            CnncAuthStatus.REFRESH_IN_PROGRESS, "刷新锁等待超时"
                        ) from None
                    time.sleep(min(0.2, remaining))
            yield
        finally:
            if locked:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def inject_auth(request: urllib.request.Request, at: str) -> None:
    """注入 AT：``access-token`` 头 + Cookie 中 ``token=`` 值替换。

    新门户 token 不再匹配旧 ``AT-<数字>-...`` 正则，因此 Cookie 用字段级
    替换；无 Cookie 头则不添加。
    """
    request.headers["access-token"] = at
    cookie = ""
    for key, value in request.headers.items():
        if str(key).lower() == "cookie":
            cookie = str(value or "")
            break
    if cookie:
        new_cookie, count = replace_token_fields(cookie, at)
        if count and new_cookie != cookie:
            request.headers["Cookie"] = new_cookie


class CnncAuthProvider:
    """CNNC 生产认证 provider：harvest → OC 换 AT → 验证 → 发布 → 同步 cURL。

    注入契约（双通道）：``harvest_func(timeout_seconds: float)``，provider 恒以
    关键字调用；``timeout_seconds`` 为本次收割的超时预算，已由调用方按剩余
    deadline 截断。返回值二选一：
      - ``str``：仅 OC（旧契约，注入实现两者皆可）→ provider 走外部裸交换；
      - ``tuple[str, str | None]``：``(oc, browser_at)``，``browser_at`` 为
        harvest 浏览器内同源交换得到的 AT（未带回为 None）→ ``browser_at``
        非空且形如 ``AT-…`` 时跳过外部裸交换，直接验证并发布该 AT。
    exchange_func/verify_func 契约不变（``timeout`` 关键字）。
    """

    def __init__(
        self,
        *,
        state_path: Path = DEFAULT_STATE_PATH,
        ledger_path: Path = DEFAULT_LEDGER_PATH,
        curl_files: tuple[Path, ...] = CURL_SYNC_FILES,
        harvest_func: Callable[..., object] | None = None,
        exchange_func: Callable[..., str] | None = None,
        verify_func: Callable[..., bool] | None = None,
        opener: Any | None = None,
        browser_script: Path | None = None,
        logger: Callable[[str], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        lock_wait_seconds: float = 120.0,
        prewarm_pause_path: Path | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.ledger_path = Path(ledger_path)
        self.curl_files = tuple(curl_files)
        self.opener = opener if opener is not None else internal_direct_opener()
        self.browser_script = (
            Path(browser_script)
            if browser_script is not None
            else ROOT / "scripts" / "cnnc_auth_browser.py"
        )
        self.logger = logger
        self.monotonic = monotonic
        self.lock_wait_seconds = float(lock_wait_seconds)
        self.prewarm_pause_path = (
            Path(prewarm_pause_path) if prewarm_pause_path is not None
            else ROOT / "runtime" / "incremental_price_audit" / "customer_prewarm_auth_pause.json"
            if self.state_path.resolve() == DEFAULT_STATE_PATH.resolve() else None
        )
        self._harvest = harvest_func or self._default_harvest
        self._exchange = exchange_func or self._default_exchange
        self._verify = verify_func or self._default_verify
        #: Last cURL sync outcome observed by this provider instance
        #: (``OK`` / ``CURL_SYNC_FAILED`` / ``""`` when never attempted).
        self.last_curl_sync_status = ""
        #: Non-secret SHA-256 snapshot of each expected cURL file taken at the
        #: end of this instance's successful sync.  The login worker compares
        #: the actual bytes against it before reporting full success.
        self.last_curl_sync_digests: dict[str, str] = {}
        #: Additive generation identifier written by the latest successful
        #: manual publish on this instance (never a credential).
        self.last_published_state_version = ""
        self._sync_expected_state_version: str | None = None
        self._sync_evidence_task: Mapping[str, Any] | None = None

    # ------------------------------------------------------------------ 默认依赖

    def _default_harvest(
        self, timeout_seconds: float = HARVEST_TIMEOUT_SECONDS
    ) -> tuple[str, str | None]:
        """收割 OC（及浏览器内交换的 AT，若有）；对超时/未捕获（exit=5）做一次
        有界重试。

        返回 ``(oc, browser_at)`` 双通道：stdout 带 ``AT=`` 行时 ``browser_at``
        为 harvest 浏览器内同源交换得到的 AT，缺失时为 None（provider 回退
        外部裸交换）。实测门户 302 链偶发停滞（WAF 挑战抖动），单次重试即可
        恢复；SSO_LOGIN_REQUIRED 立即上抛不重试（铁律：不反复碰失效会话）。
        ``timeout_seconds`` 是两次 attempt 共享的总预算：内部按注入时钟建立
        绝对截止 ``deadline = now + timeout_seconds``，每次 subprocess 只拿
        剩余量（``timeout=remaining``），两次合计绝不突破调用方预算；剩余
        预算耗尽（<=0）时不再启动下一次 subprocess（deadline 契约）。
        """
        deadline = self.monotonic() + timeout_seconds
        budget_exhausted = False
        last_exit: int | None = None
        for attempt in range(2):
            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                budget_exhausted = True
                break  # 无剩余时间预算，不再启动下一次 subprocess
            try:
                completed = subprocess.run(
                    [sys.executable, str(self.browser_script), "harvest"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=remaining,
                )
            except subprocess.TimeoutExpired as exc:
                if attempt == 0:
                    continue
                raise CnncAuthError(
                    CnncAuthStatus.BROWSER_START_FAILED,
                    f"harvest 子进程超过 {remaining:.0f}s 未返回",
                    safe_code="timeout",
                ) from exc
            except OSError as exc:
                raise CnncAuthError(
                    CnncAuthStatus.BROWSER_START_FAILED,
                    f"harvest process unavailable: {type(exc).__name__}",
                    safe_code="oserror",
                ) from exc
            stderr = completed.stderr or ""
            if completed.returncode == 2 or "SSO_LOGIN_REQUIRED" in stderr:
                raise CnncAuthError(
                    CnncAuthStatus.SSO_LOGIN_REQUIRED,
                    "SSO 会话已失效，请先运行 cnnc_auth_browser.py login",
                    safe_code="exit=2",
                )
            if completed.returncode == 4:
                raise CnncAuthError(
                    # storage_state 缺失 = 没有登录凭证，必须保持人工登录语义；
                    # BROWSER_START_FAILED 只留给浏览器子进程基础设施失败。
                    CnncAuthStatus.SSO_LOGIN_REQUIRED,
                    "storage_state 不存在，请先运行 cnnc_auth_browser.py login",
                    safe_code="exit=4",
                )
            stdout = completed.stdout or ""
            match = re.search(r"^OC=(.+)$", stdout, re.MULTILINE)
            if match:
                at_match = re.search(r"^AT=(.+)$", stdout, re.MULTILINE)
                browser_at = at_match.group(1).strip() if at_match else None
                return match.group(1).strip(), browser_at
            last_exit = completed.returncode
            if attempt == 0:
                continue  # 一次有界重试
        if budget_exhausted:
            raise CnncAuthError(
                CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                f"harvest 时间预算 {timeout_seconds:.0f}s 已耗尽（exit={last_exit}）",
                safe_code=f"exit={last_exit}",
            )
        # 退出码业务语义（见 cnnc_auth_browser.py 模块文档）：
        #   2 / 4 已在上方按人工登录处理（SSO 会话失效 / storage_state 缺失）；
        #   1 = Chrome/CDP 启动链路失败，5 = harvest 60 秒超时，
        #   6 = storage_state 存在但读取失败（瞬时基础设施故障），
        #   其它非零=未知脚本/进程异常。三者都是浏览器基础设施/临时故障，
        #   不是用户登录态失效——必须落可重试状态，不能要求人工重登，也不能
        #   复用仍表示人工资质的 OC_NOT_CAPTURED（遗留状态只为旧 state 兼容）。
        if last_exit == 1:
            raise CnncAuthError(
                CnncAuthStatus.BROWSER_START_FAILED,
                "harvest 浏览器启动/CDP 接管失败（exit=1）",
                safe_code="exit=1",
            )
        if last_exit == 5:
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                "harvest 在超时窗口内未捕获 OC（exit=5）",
                safe_code="exit=5",
            )
        # 未知/异常退出码：只保留固定诊断信息（退出码），绝不回显 stderr 原文。
        raise CnncAuthError(
            CnncAuthStatus.AUTH_RETRY_FAILED,
            f"harvest 未捕获 OC（exit={last_exit}）",
            safe_code=f"exit={last_exit}",
        )

    def _default_exchange(self, oc: str, timeout: float = EXCHANGE_TIMEOUT_SECONDS) -> str:
        """OC 换 AT；对网关瞬态（HTTP 502/503/504、网络抖动）做一次有界重试。

        实测 anon login 端点偶发 502（网关侧瞬时错误）；业务性失败
        （success!=true、4xx、无 token）不重试——OC 可能已被消费。

        AUTH-07：``OC_EXCHANGE_FAILED`` 历史上混合了多种根因。这里按真实原因
        区分（只复用现有状态，不新增枚举）：

        * 瞬时根因（5xx/408/429、网络/超时、非 JSON、响应结构非对象）→
          ``AUTH_RETRY_FAILED``（可自动恢复，不要求人工登录）；
        * 业务根因（非重试 4xx、``success!=true``、无有效 AT）→
          ``OC_EXCHANGE_FAILED``（OC 已消费/被拒，人工重登语义，保持旧分类）。
        """
        body = json.dumps({"code": oc}).encode("utf-8")
        request = urllib.request.Request(ANON_LOGIN_URL, data=body, method="POST")
        apply_curl_headers(
            request,
            [
                ("Content-Type", "application/json"),
                ("Accept", "application/json, text/plain, */*"),
                ("mk-request", "41"),
                ("Origin", "https://one.cnncecp.com"),
                ("Referer", "https://one.cnncecp.com/cnnc-web/"),
            ],
        )
        payload: Any = None
        for attempt in range(2):
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    payload = json.loads(response.read().decode("utf-8", errors="replace"))
                break
            except urllib.error.HTTPError as exc:
                if attempt == 0 and exc.code in {502, 503, 504}:
                    # timeout 已被调用方按剩余 deadline 截断，重试 sleep 同步受限
                    time.sleep(min(1.0, max(0.0, timeout)))
                    continue
                if exc.code in {408, 429} or 500 <= exc.code <= 599:
                    raise CnncAuthError(
                        CnncAuthStatus.AUTH_RETRY_FAILED,
                        f"OC 换 AT 网关瞬时失败: HTTP {exc.code}",
                        safe_code=f"http={exc.code}",
                    ) from None
                raise CnncAuthError(
                    CnncAuthStatus.OC_EXCHANGE_FAILED,
                    f"OC 换 AT 失败: HTTP {exc.code}",
                    safe_code=f"http={exc.code}",
                ) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt == 0:
                    time.sleep(min(1.0, max(0.0, timeout)))
                    continue
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    f"OC 换 AT 请求失败: {type(exc).__name__}",
                    safe_code=type(exc).__name__,
                ) from None
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    "OC 换 AT 响应不是有效 JSON",
                    safe_code="invalid-json",
                ) from exc
        if not isinstance(payload, dict):
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                "OC 换 AT 响应格式错误",
                safe_code="invalid-payload",
            )
        if "success" in payload and payload.get("success") is not True:
            raise CnncAuthError(
                CnncAuthStatus.OC_EXCHANGE_FAILED,
                "OC 换 AT 接口返回 success!=true",
                safe_code="success!=true",
            )
        data = payload.get("data")
        token = str(data.get("token") or "").strip() if isinstance(data, dict) else ""
        if not token:
            token = str(payload.get("token") or "").strip()
        if not token or not is_access_token(token):
            raise CnncAuthError(
                CnncAuthStatus.OC_EXCHANGE_FAILED,
                "OC 换 AT 响应未包含有效 AT",
                safe_code="invalid-at",
            )
        return token

    def _default_verify(self, at: str, timeout: float = VERIFY_TIMEOUT_SECONDS) -> bool:
        try:
            with self.opener.open(self._build_verify_request(at), timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return False
            status = (CnncAuthStatus.CNNC_WAF_CONTEXT_STALE if exc.code == 412
                      else CnncAuthStatus.AUTH_RETRY_FAILED)
            raise CnncAuthError(status, f"Read-only verification HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise CnncAuthError(CnncAuthStatus.AUTH_RETRY_FAILED,
                                f"Read-only verification unavailable: {type(exc).__name__}") from exc
        if isinstance(payload, dict) and _payload_is_auth_failure(payload):
            return False
        if (
            isinstance(payload, dict)
            and str(payload.get("rspCode") or "") == "0000"
            and isinstance(payload.get("rows"), list)
        ):
            return True
        raise CnncAuthError(CnncAuthStatus.AUTH_RETRY_FAILED, "Read-only verification inconclusive")

    def _build_verify_request(self, at: str) -> urllib.request.Request:
        """构造只读验证请求：优先用业务查询 cURL 作模板，缺失/空模板用固定 URL。

        AUD-08：文件不存在与明确空模板可以回退 fallback；文件存在但读取失败、
        Unicode 解码失败、解析失败都必须抛瞬时认证异常（保留 cause），绝不能
        静默切换请求路径或误报人工登录。诊断只含异常类型/调用位置，不含原始
        cURL/Cookie/Token。
        """
        parsed: dict[str, Any] | None = None
        if self.curl_files:
            template = Path(self.curl_files[0])
            try:
                text = template.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = ""
                parsed = None
            except (PermissionError, OSError) as exc:
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    _safe_exception_diagnostics(exc, "验证 cURL 模板读取失败"),
                    safe_code="template-read-error",
                ) from exc
            except UnicodeDecodeError as exc:
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    _safe_exception_diagnostics(exc, "验证 cURL 模板解码失败"),
                    safe_code="template-invalid",
                ) from exc
            except Exception as exc:  # noqa: BLE001 — template read must not fallback
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    _safe_exception_diagnostics(exc, "验证 cURL 模板读取失败"),
                    safe_code="template-read-error",
                ) from exc
            else:
                if text.strip():
                    try:
                        parsed = load_curl_command(template)
                    except (PermissionError, OSError) as exc:
                        raise CnncAuthError(
                            CnncAuthStatus.AUTH_RETRY_FAILED,
                            _safe_exception_diagnostics(
                                exc, "验证 cURL 模板读取失败"
                            ),
                            safe_code="template-read-error",
                        ) from exc
                    except Exception as exc:  # noqa: BLE001 — parse errors are not "missing"
                        raise CnncAuthError(
                            CnncAuthStatus.AUTH_RETRY_FAILED,
                            _safe_exception_diagnostics(
                                exc, "验证 cURL 模板解析失败"
                            ),
                            safe_code="template-invalid",
                        ) from exc
                    if not isinstance(parsed, dict) or not parsed.get("url"):
                        raise CnncAuthError(
                            CnncAuthStatus.AUTH_RETRY_FAILED,
                            "验证 cURL 模板缺少目标 URL",
                            safe_code="template-invalid",
                        )
        if parsed and parsed.get("url"):
            data = str(parsed.get("data") or "")
            request = urllib.request.Request(
                str(parsed["url"]),
                data=data.encode("utf-8") if data else None,
                method="POST" if data else "GET",
            )
            # Cookie 必须一并套用：CNNC 网关同时校验 cookie 里的 token=AT-...
            # （实测只带 access-token 头不带 cookie → rspCode 3333；WAF 的 K5
            # cookie 也在其中）。inject_auth 随后会把 token= 子串替换为新 AT。
            apply_curl_headers(
                request,
                parsed.get("headers") or [],
                str(parsed.get("cookie") or ""),
            )
        else:
            request = urllib.request.Request(VERIFY_FALLBACK_URL, method="GET")
            apply_curl_headers(request, VERIFY_FALLBACK_HEADERS)
            # 无模板时至少带上 token cookie，否则网关 3333
            apply_curl_headers(request, [], f"token={at}")
        inject_auth(request, at)
        return request

    # ------------------------------------------------------------------ 锁

    def _lock_path(self) -> Path:
        return self.state_path.with_name(f".{self.state_path.name}.refresh.lock")

    @contextmanager
    def _locked(self, *, wait_seconds: float | None = None) -> Iterator[None]:
        lock_path = self._lock_path()
        budget = max(0.0, self.lock_wait_seconds if wait_seconds is None else wait_seconds)
        deadline = self.monotonic() + budget
        thread_lock = _thread_lock(lock_path)
        if not thread_lock.acquire(timeout=budget):
            raise CnncAuthError(CnncAuthStatus.REFRESH_IN_PROGRESS, "Thread refresh lock timeout")
        try:
            with _process_lock(
                lock_path,
                wait_seconds=max(0.0, deadline - self.monotonic()),
                monotonic=self.monotonic,
            ):
                self._write_lock_meta(lock_path)
                try:
                    yield
                finally:
                    self._remove_lock_meta(lock_path)
        finally:
            thread_lock.release()

    @staticmethod
    def _write_lock_meta(lock_path: Path) -> None:
        """锁元数据（尽力而为）：死进程锁自动释放，活进程由等待超时兜底。"""
        try:
            meta = {
                "owner": platform.node(),
                "pid": os.getpid(),
                "started_at": _utc_now_iso(),
            }
            lock_path.with_name(lock_path.name + ".meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass

    @staticmethod
    def _remove_lock_meta(lock_path: Path) -> None:
        try:
            lock_path.with_name(lock_path.name + ".meta.json").unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ state IO

    def _read_state(self) -> dict[str, Any] | None:
        """低层读取：文件不存在 → None；存在但读取/解析失败 → _StateReadError。

        AUTH-02：``None`` 只表示"文件确实不存在"。PermissionError / OSError /
        UnicodeDecodeError / JSON 损坏 / 非对象结构都必须抛分类异常，调用方
        绝不能把它们当成空 state 写回覆盖原文件。
        """
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _StateReadError(STATE_READ_ERROR, exc) from exc
        except UnicodeDecodeError as exc:
            raise _StateReadError(STATE_INVALID, exc) from exc
        try:
            payload = json.loads(raw)
        except RecursionError as exc:
            # 深层损坏 JSON 是安全可分类的状态损坏，不是业务异常。
            raise _StateReadError(STATE_INVALID, exc) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise _StateReadError(STATE_INVALID, exc) from exc
        except Exception as exc:  # noqa: BLE001 — unexpected parser failure
            raise _StateReadError(STATE_INVALID, exc) from exc
        if not isinstance(payload, dict):
            raise _StateReadError(STATE_INVALID, None)
        return payload

    def _state_read(self) -> _StateRead:
        """分类读取 state；兼容测试/历史代码通过 monkeypatch 替换 _read_state。"""
        try:
            state = self._read_state()
        except _StateReadError as exc:
            return self._state_read_failure(exc.condition, exc.cause)
        except OSError as exc:
            return self._state_read_failure(STATE_READ_ERROR, exc)
        except UnicodeDecodeError as exc:
            return self._state_read_failure(STATE_INVALID, exc)
        except RecursionError as exc:
            return self._state_read_failure(STATE_INVALID, exc)
        except Exception as exc:  # noqa: BLE001 — state read must never leak raw errors
            return self._state_read_failure(STATE_READ_ERROR, exc)
        if state is None:
            return _StateRead(STATE_MISSING, None, None, "")
        if not isinstance(state, dict):
            return self._state_read_failure(STATE_INVALID, None)
        return _StateRead(STATE_OK, state, None, "")

    @staticmethod
    def _state_read_failure(
        condition: str, cause: BaseException | None
    ) -> _StateRead:
        label = (
            "认证状态文件读取失败"
            if condition == STATE_READ_ERROR
            else "认证状态文件内容损坏"
        )
        detail = (
            _safe_exception_diagnostics(cause, "认证状态读取")
            if cause is not None
            else "state content is not a JSON object"
        )
        diagnostic = f"{condition}: {label} — {detail}"[:500]
        return _StateRead(condition, None, cause, diagnostic)

    @staticmethod
    def _safe_log_warning(message: str, *args: Any) -> None:
        """日志失败不得掩盖原始异常/认证分类。"""
        try:
            logger.warning(message, *args)
        except Exception:  # noqa: BLE001 — logging must never mask the original error
            pass

    def _record_state_read_diagnostic(self, loaded: _StateRead) -> None:
        """STATE_READ_ERROR/STATE_INVALID 的安全诊断：只写日志 + ledger。

        绝不写 state 文件：原文件必须保留供排查，写回会覆盖损坏/被锁文件并
        丢失其中仍可能有效的 Token。
        """
        self._safe_log_warning("cnnc auth %s", loaded.diagnostic)
        try:
            self.ledger(loaded.condition, diagnostic=loaded.diagnostic[:400])
        except Exception as exc:  # noqa: BLE001 — diagnostic sink must not mask
            self._safe_log_warning(
                "cnnc auth state-read diagnostic ledger write failed (%s)",
                type(exc).__name__,
            )

    def _require_readable_state(self) -> dict[str, Any]:
        """读取 state；READ_ERROR/INVALID 时记录诊断并抛瞬时 CnncAuthError。

        STATE_MISSING 返回空 dict（允许首次初始化/空状态）；STATE_OK 返回原
        state。读取失败绝不返回空 state 供调用方写回覆盖原文件（AUTH-02）。
        """
        loaded = self._state_read()
        if loaded.condition in {STATE_READ_ERROR, STATE_INVALID}:
            self._record_state_read_diagnostic(loaded)
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED, loaded.diagnostic
            ) from loaded.cause
        return loaded.state or {}

    def _current_valid_token(self) -> str:
        """重新读取当前 state；仅返回通过统一校验的 Token，否则空串。"""
        loaded = self._state_read()
        if loaded.condition != STATE_OK or not loaded.state:
            return ""
        return _valid_persisted_token(loaded.state)

    def _atomic_write_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(f"{self.state_path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as output:
                json.dump(state, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.state_path)
        finally:
            try:
                if temporary.exists():
                    temporary.unlink()
            except OSError:
                # 清理失败不得掩盖原始写入/替换异常；残留 tmp 不含有半成品
                # state 目标（目标只在 os.replace 成功后改变）。
                pass

    def _write_state_checked(self, state: dict[str, Any]) -> None:
        """原子写 state；本地 I/O 失败转成瞬时 CnncAuthError 并保留 cause。

        AUTH-03：``_detail_worker``/workflow 只识别 ``CnncAuthError``；裸
        OSError 会绕过认证中断与 attempt 退款，最终把商品变成永久失败。
        """
        try:
            self._atomic_write_state(state)
        except OSError as exc:
            raise CnncAuthError(
                CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED,
                _safe_exception_diagnostics(exc, "认证状态写入失败"),
            ) from exc

    def _failure_mutator(
        self, status: str, message: str
    ) -> Callable[[dict[str, Any]], None]:
        """构造失败落盘 mutator：只写失败元数据，绝不触碰 access_token。

        AUTH-04：浏览器的 900 秒冷却一旦由某次失败起算，冷却期内的重复失败
        不得刷新 ``last_failure_at`` 或覆盖原始失败状态；只追加诊断字段
        （last_error / last_attempt_at / failure_count）。例外：

        * 原本是瞬时可重试状态、如今确认了人工登录失效 → 升级状态，但保留
          原始失败时刻，不延长冷却；
        * WAF 412 是独立状态，不得被普通瞬时失败降级（保留原失败时刻）；
        * 已确认的人工登录失效永不被一次瞬时/网络异常降级清除。

        只有在冷却已过期（或此前不是冷却状态）时，新失败才建立新的
        ``last_failure_at`` 起算点。冷却只约束浏览器自动刷新，不阻止从
        cURL 读取合法新门户 Token 的正常路径（成功发布由其他路径清空失败）。
        """

        def mutator(state: dict[str, Any]) -> None:
            state.setdefault("schema", 1)
            now_iso = _utc_now_iso()
            existing_status = str(state.get("last_status") or "").strip()
            existing_failure_at = str(state.get("last_failure_at") or "").strip()
            existing_manual = requires_manual_login(existing_status)
            new_manual = requires_manual_login(status)
            new_is_waf = status == CnncAuthStatus.CNNC_WAF_CONTEXT_STALE
            cooldown_active = self._sso_cooldown_remaining_seconds(state) > 0.0
            preserve_existing = (existing_manual and not new_manual) or (
                cooldown_active and not (new_manual and not existing_manual)
            )

            if new_is_waf and not existing_manual:
                state["last_status"] = status
                state["failure_type"] = status
                state["last_failure_at"] = existing_failure_at or now_iso
                state["last_attempt_at"] = now_iso
            elif preserve_existing:
                if existing_status:
                    state["last_status"] = existing_status
                state["failure_type"] = str(
                    state.get("failure_type") or existing_status
                )
                if existing_failure_at:
                    state["last_failure_at"] = existing_failure_at
                state["last_attempt_at"] = now_iso
            elif cooldown_active and new_manual and not existing_manual:
                # 瞬时冷却期内升级为人工登录失效：保留原冷却起算点，不延长。
                state["last_status"] = status
                state["failure_type"] = status
                state["last_failure_at"] = existing_failure_at or now_iso
                state["last_attempt_at"] = now_iso
            else:
                state["last_status"] = status
                state["failure_type"] = status
                state["last_failure_at"] = now_iso
                state["last_attempt_at"] = now_iso
            # 防御性脱敏：即使调用方未来误传了含凭证的消息，也不落盘。
            state["last_error"] = _redact_persisted_error(message)[:500]
            state["failure_count"] = int(state.get("failure_count") or 0) + 1

        return mutator

    def _effective_failure_status(self, proposed: str) -> str:
        """失败落盘后返回与持久化 state 一致的业务状态。

        冷却期内旧的人工登录/失败状态可能被保留（AUTH-04/06）；调用方
        （preflight）返回 persisted 状态，确保 Provider/Dashboard/Closeout/
        Prewarm 看到同一结论，而不是返回被保护规则丢弃的新瞬时状态。
        """
        try:
            loaded = self._state_read()
        except Exception:  # noqa: BLE001 — diagnostic read must never mask result
            return str(proposed)
        if loaded.condition == STATE_OK and loaded.state:
            persisted = str(loaded.state.get("last_status") or "").strip()
            if persisted and persisted not in HEALTHY_AUTH_STATUSES:
                return persisted
        return str(proposed)

    def _record_preflight_failure(
        self,
        status: str,
        diagnostic: str,
        *,
        observed_signature: CredentialSignature | None = None,
    ) -> str:
        """预检失败统一落盘 + 安全日志，返回与持久化 state 一致的状态。

        ``_record_failure`` 本身尽力而为；这里仍防御测试/注入 sink 抛错，保证
        ``preflight_check`` 绝不抛异常的契约。

        AUD-01：若失败落盘被“并发新凭证”检查拒绝，则不得把旧失败状态返回给
        调用方；重新读取并返回当前最新有效状态。
        """
        applied: bool | None = None
        try:
            applied = self._record_failure(
                status, diagnostic, observed_signature=observed_signature
            )
        except Exception as exc:  # noqa: BLE001 — 落盘失败不得改变返回状态
            self._safe_log_warning(
                "cnnc auth preflight failure-state sink failed (%s)",
                type(exc).__name__,
            )
        if applied is False:
            try:
                loaded = self._state_read()
            except Exception:  # noqa: BLE001 — diagnostic read must not mask result
                loaded = _StateRead(STATE_OK, None, None, "")
            if loaded.condition == STATE_OK and loaded.state:
                persisted = str(loaded.state.get("last_status") or "").strip()
                if (
                    persisted
                    and is_access_token(
                        str(loaded.state.get("access_token") or "").strip()
                    )
                ):
                    return persisted
            return self._effective_failure_status(status)
        self._append_failure_ledger(status, diagnostic)
        self._safe_log_warning("cnnc auth %s", diagnostic)
        return self._effective_failure_status(status)

    def _effective_auth_failure(
        self, exc: CnncAuthError, *, manual_only: bool = False
    ) -> CnncAuthError:
        """返回与持久化 state 一致的失败异常（AUTH-06/07）。

        若 state 中已确认的人工登录态/原失败状态被保护规则保留（AUTH-04/06），
        调用方应上抛该 effective 状态，确保 Closeout/认证异常传播与
        Provider/Dashboard 看到同一分类，而不是一边显示人工登录、一边按瞬时
        错误处理。状态未被保留时原异常原样返回（不改变既有消息/行为）。
        """
        effective = self._effective_failure_status(exc.status)
        if effective == exc.status:
            return exc
        if manual_only and not requires_manual_login(effective):
            # 无失败落盘的读取类入口只在持久化状态已确认人工登录时覆盖异常
            # 状态；持久化瞬时状态不得吞掉一次真实失败（AUD-03/AUD-04）。
            return exc
        safe_code = str(getattr(exc, "safe_code", "") or "")
        return CnncAuthError(
            effective,
            _safe_exception_diagnostics(exc, f"认证失败({effective})"),
            safe_code=safe_code,
        )

    def _handle_unknown_auth_exception(
        self,
        exc: Exception,
        operation: str,
        *,
        observed_signature: CredentialSignature | None = None,
    ) -> CnncAuthError | None:
        """统一未知异常边界：安全诊断 + 瞬时分类 + 保留异常链（AUD-06）。

        返回应与持久化状态一致的瞬时/effective CnncAuthError；若并发新凭证已
        取代观察值（``observed_signature`` 不匹配），返回 None（旧异常不得覆盖
        新成功状态）。绝不使用 ``str(exc)`` 或异常参数，诊断 sink 失败不掩盖
        原始认证异常。
        """
        diagnostic = _safe_exception_diagnostics(exc, operation)
        failure = CnncAuthError(
            CnncAuthStatus.AUTH_RETRY_FAILED,
            diagnostic,
            safe_code=type(exc).__name__,
        )
        applied = self._record_failure(
            failure.status,
            diagnostic,
            observed_signature=observed_signature,
        )
        self._append_failure_ledger(failure.status, diagnostic)
        self._safe_log_warning("cnnc auth %s", diagnostic)
        if applied is False:
            return None
        return self._effective_auth_failure(failure)

    def _mutate_state_locked(self, mutator: Callable[[dict[str, Any]], None]) -> None:
        """持锁版 state 读-改-写：锁内重读最新 state → mutator(state) → 原子写。

        调用者必须已持有 self._locked()。绝不可在持锁时经由 mutate_state 再次
        进锁——Windows msvcrt 文件锁跨句柄不可重入，重入会超时/死锁。
        """
        # STATE_MISSING 允许按首次初始化创建；STATE_OK 是正常读-改-写。
        state = self._require_readable_state()
        mutator(state)
        self._write_state_checked(state)

    def mutate_state(
        self, mutator: Callable[[dict[str, Any]], None], *,
        deadline_monotonic: float | None = None,
    ) -> None:
        """锁外 state 元数据修改统一入口：取 self._locked() 后走 locked 版。

        锁内重读最新 state 再改写，消除锁外 read-modify-write 的并发 lost
        update（旧 AT 覆盖新 AT）。mutator 只应修改元数据字段。
        """
        with self._locked(wait_seconds=self._deadline_lock_wait(deadline_monotonic)):
            self._mutate_state_locked(mutator)

    def _record_failure(
        self,
        status: str,
        message: str,
        *,
        observed_signature: CredentialSignature | None = None,
    ) -> bool | None:
        """锁外失败落盘入口（不覆盖 access_token），尽力而为。

        返回 True=已写入，False=观察到的凭证已被并发更新/验证成功取代（拒绝
        写入旧失败），None=写入或读 state 失败。
        """

        def mutator(state: dict[str, Any]) -> None:
            if _credential_superseded(observed_signature, state):
                raise _StaleCredentialFailure
            self._failure_mutator(status, message)(state)

        try:
            self.mutate_state(mutator)
            return True
        except _StaleCredentialFailure:
            return False
        except CnncAuthError as exc:
            self._safe_log_warning(
                "cnnc auth failure-state write failed (%s)", exc.status
            )
        except Exception as exc:  # noqa: BLE001 — best-effort failure sink
            self._safe_log_warning(
                "cnnc auth failure-state write failed (%s)", type(exc).__name__
            )
        return None

    def _append_failure_ledger(self, status: str, diagnostic: str) -> None:
        """失败 ledger 安全落盘（尽力而为）：绝不写入原始异常消息/凭证。"""
        try:
            self.ledger(status, error=diagnostic, failure_type=status)
        except Exception as ledger_exc:  # noqa: BLE001 — ledger must not mask original
            self._safe_log_warning(
                "cnnc auth failure-ledger write failed (%s)", type(ledger_exc).__name__
            )

    def _record_failure_event(
        self,
        exc: CnncAuthError,
        *,
        diagnostic: str | None = None,
        observed_signature: CredentialSignature | None = None,
    ) -> bool | None:
        """refresh 持锁路径专用失败落盘（_mutate_state_locked，不再重入锁）。

        ``diagnostic`` 可传入调用方按原始异常预计算的安全诊断（保留调用栈/
        cause 类型，同时绝不使用 ``str(exc)``）。未传时按异常链安全生成。
        """
        diagnostic = diagnostic or _safe_exception_diagnostics(
            exc, f"refresh 失败({getattr(exc, 'status', '') or 'UNKNOWN'})"
        )

        def mutator(state: dict[str, Any]) -> None:
            if _credential_superseded(observed_signature, state):
                raise _StaleCredentialFailure
            self._failure_mutator(exc.status, diagnostic)(state)

        try:
            self._mutate_state_locked(mutator)
            applied: bool | None = True
        except _StaleCredentialFailure:
            return False
        except CnncAuthError as write_exc:
            self._safe_log_warning(
                "cnnc auth failure-state write failed (%s)", write_exc.status
            )
            applied = None
        except Exception as write_exc:  # noqa: BLE001 — sink must not mask original
            self._safe_log_warning(
                "cnnc auth failure-state write failed (%s)",
                type(write_exc).__name__,
            )
            applied = None
        self._append_failure_ledger(exc.status, diagnostic)
        # AUTH-09：瞬时认证失败（含 harvest deadline）不得武装 durable
        # PrewarmAuthPause；人工登录失效由 Prewarm 读取门禁/401 证据武装。
        return applied


    # ------------------------------------------------------------------ 对外 API

    def _remaining_seconds(self, deadline_monotonic: float | None) -> float:
        """距绝对 deadline（monotonic 基准）的剩余秒数；未设 deadline 返回 +inf。"""
        if deadline_monotonic is None:
            return float("inf")
        return float(deadline_monotonic) - self.monotonic()

    def _deadline_lock_wait(self, deadline_monotonic: float | None) -> float:
        remaining = self._remaining_seconds(deadline_monotonic)
        if remaining <= 0.0:
            raise CnncAuthError(CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                                "Authentication deadline exhausted before lock")
        return min(self.lock_wait_seconds, remaining)

    def refresh(
        self,
        stale_access_token: str | None = None,
        *,
        force: bool = False,
        deadline_monotonic: float | None = None,
    ) -> str:
        """刷新入口：认证链路的统一安全诊断边界（AUTH-10）。

        已知 ``CnncAuthError`` 原样上抛（失败状态/账本已由实现落盘）；
        任何未知程序异常（TypeError/AttributeError/RuntimeError 等）都必须：
        1. 保留异常链（``__cause__``）供定位；
        2. 以安全诊断（类型 + 调用位置，不含原始消息/凭证）落 state + ledger + 日志；
        3. 归类为瞬时 ``AUTH_RETRY_FAILED``（绝不误判人工登录），让 DETAIL 走
           认证中断/退款而不是把商品变成永久失败；
        4. 诊断通道自身失败（ledger/logger 抛错）不得掩盖原始异常。
        """
        observed_signature: list[CredentialSignature] = []
        try:
            return self._refresh_impl(
                stale_access_token,
                force=force,
                deadline_monotonic=deadline_monotonic,
                _observed_signature=observed_signature,
            )
        except CnncAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 — auth boundary must diagnose unknown bugs
            # 未知异常可能来自 _locked() 内外任意位置；此处锁已释放（或从未
            # 持有），必须走取锁的 _record_failure，绝不能直接调用要求持锁的
            # _record_failure_event（否则 state RMW 无锁，可能覆盖并发新 Token）。
            failure = self._handle_unknown_auth_exception(
                exc,
                "refresh 遇到未知异常",
                observed_signature=(
                    observed_signature[0] if observed_signature else None
                ),
            )
            if failure is not None:
                raise failure from exc
            current = self._current_valid_token()
            if current:
                return current
            raise

    def _refresh_impl(
        self,
        stale_access_token: str | None = None,
        *,
        force: bool = False,
        deadline_monotonic: float | None = None,
        _observed_signature: list[CredentialSignature] | None = None,
    ) -> str:
        """刷新链全程：harvest → OC 换 AT → 验证 → 发布 → 同步 cURL。返回新 AT。

        双通道：harvest 浏览器内同源交换成功时直接带回 AT（返回 tuple 且
        ``browser_at`` 形如 AT-…），跳过外部裸 HTTP 交换（2026-09-02 实测：
        午后 WAF 对裸 Python 请求返回 502）；否则回退 exchange_func。

        自动刷新冷却断路器：上次刷新失败于 SSO/浏览器/OC/超时且 ``last_failure_at``
        距今仍在冷却窗口内时，直接抛带原失败状态的 CnncAuthError，不
        harvest（避免每 tick 弹浏览器）。``force=True`` 跳过冷却（人工显式重试）。

        deadline 契约（absolute deadline）：``deadline_monotonic`` 为
        ``time.monotonic()`` 基准的绝对截止时刻。入口已过期立即抛
        AUTH_REFRESH_DEADLINE_EXCEEDED（不做任何动作）；进程锁等待与
        harvest/exchange/verify 超时均按剩余时间截断；每步之间复查，耗尽即抛。
        """
        remaining = self._remaining_seconds(deadline_monotonic)
        if remaining <= 0.0:
            raise CnncAuthError(
                CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                "刷新 deadline 已过，未执行任何刷新动作",
            )
        # Capture the observed generation before waiting, including callers that
        # do not pass a rejected token (such as first-use ensure).
        observed_token = stale_access_token
        observed_state = self._require_readable_state()
        _remember_credential_signature(_observed_signature, observed_state)
        if observed_token is None and not force:
            observed_token = str(
                observed_state.get("access_token") or ""
            ).strip()
        with self._locked(wait_seconds=min(self.lock_wait_seconds, remaining)):
            state = self._require_readable_state()
            _remember_credential_signature(_observed_signature, state)
            current = _valid_persisted_token(state or {})
            if (
                observed_token is not None
                and current
                and current != observed_token
            ):
                return current  # 其他线程/进程已完成刷新（双检）
            if (
                not force
                and self._sso_cooldown_remaining_seconds(state) > 0.0
            ):
                raise CnncAuthError(
                    str((state or {}).get("last_status")),
                    "Authentication refresh cooling down after recent failure",
                )
            try:
                remaining = self._remaining_seconds(deadline_monotonic)
                if remaining <= 0.0:
                    raise CnncAuthError(
                        CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                        "刷新 deadline 在锁等待后已耗尽",
                    )
                harvest_result = self._harvest(
                    timeout_seconds=min(HARVEST_TIMEOUT_SECONDS, remaining)
                )
                if isinstance(harvest_result, tuple):
                    oc, browser_at = harvest_result
                else:
                    oc, browser_at = harvest_result, None  # 兼容仅返回 OC 的注入实现
                remaining = self._remaining_seconds(deadline_monotonic)
                if remaining <= 0.0:
                    raise CnncAuthError(
                        CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                        "刷新 deadline 在 harvest 后已耗尽",
                    )
                if browser_at and is_access_token(str(browser_at)):
                    # 浏览器内同源交换已成功：跳过外部裸交换（午后 WAF 会对裸
                    # Python 请求返回 502），直接验证并发布浏览器带回的 AT
                    at = str(browser_at)
                    exchange_channel = "browser"
                else:
                    at = self._exchange(
                        oc, timeout=min(EXCHANGE_TIMEOUT_SECONDS, remaining)
                    )
                    exchange_channel = "http"
                remaining = self._remaining_seconds(deadline_monotonic)
                if remaining <= 0.0:
                    raise CnncAuthError(
                        CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                        "刷新 deadline 在 OC 换 AT 后已耗尽",
                    )
                if not self._verify(
                    at, timeout=min(VERIFY_TIMEOUT_SECONDS, remaining)
                ):
                    raise CnncAuthError(
                        CnncAuthStatus.AT_VERIFY_FAILED, "新 AT 业务只读验证未通过，放弃发布"
                    )
            except CnncAuthError as exc:
                self._record_failure_event(exc)
                effective_exc = self._effective_auth_failure(exc)
                if effective_exc is exc:
                    raise
                raise effective_exc from exc
            now = _utc_now_iso()
            published_state_version = uuid4().hex
            try:
                self._write_state_checked(
                    {
                        "schema": 1,
                        "state_version": published_state_version,
                        "access_token": at,
                        "obtained_at": now,
                        "source": "harvest",
                        "last_status": CnncAuthStatus.REFRESHED,
                        "last_refresh_at": now,
                        "last_failure_at": "",  # 成功发布清空失败时刻，解除冷却
                        "last_attempt_at": now,
                        "failure_type": "",
                        "last_verify_at": "",
                        "last_error": "",
                    }
                )
            except CnncAuthError as failure:
                self._record_failure_event(failure)
                effective_exc = self._effective_auth_failure(failure)
                if effective_exc is failure:
                    raise
                raise effective_exc from failure
            # 新 Token 已成功发布：解除旧的 durable Prewarm 暂停（若存在）。
            self._resume_prewarm_pause_if_present(
                credential_version=now,
                expected_state_version=published_state_version,
            )
            synced: list[str] = []
            try:
                self._sync_expected_state_version = published_state_version
                try:
                    synced = self.sync_curl_files(at)
                finally:
                    self._sync_expected_state_version = None
                self.last_curl_sync_status = CnncAuthStatus.OK
            except CnncAuthError as exc:
                self.last_curl_sync_status = CnncAuthStatus.CURL_SYNC_FAILED
                # state 已发布、运行时已可用：cURL 同步失败不视为整体失败
                safe = _safe_exception_diagnostics(exc, "cURL 同步失败")
                try:
                    self.ledger(
                        CnncAuthStatus.CURL_SYNC_FAILED,
                        at=redact_secret(at),
                        error=safe,
                    )
                except Exception as ledger_exc:  # noqa: BLE001
                    self._safe_log_warning(
                        "cnnc auth cURL-sync ledger write failed (%s)",
                        type(ledger_exc).__name__,
                    )
                self._log(f"cURL 文件同步失败（不影响运行时）: {safe}")
            try:
                self.ledger(
                    "CNNC_AUTH_REFRESHED",
                    oc=redact_secret(oc),
                    at=redact_secret(at),
                    files=len(synced),
                    exchange=exchange_channel,
                )
            except Exception as ledger_exc:  # noqa: BLE001
                self._safe_log_warning(
                    "cnnc auth refresh ledger write failed (%s)",
                    type(ledger_exc).__name__,
                )
            self._log(f"refresh success, files={len(synced)}")
            return at

    def _sso_cooldown_remaining_seconds(self, state: dict[str, Any] | None = None) -> float:
        """自动刷新冷却剩余秒数（保留旧方法名兼容调用方）；无冷却为 0。

        旧 state 无 last_failure_at 或解析失败 → 视为冷却已过期，不拦截（一次
        过渡兼容；旧版误用 last_refresh_at，昨成功今失败时冷却恒判过期）。

        AUTH-05：900 秒是冷却硬上限。失败时刻位于未来时：
        - 未来偏差 <= COOLDOWN_CLOCK_SKEW_TOLERANCE_SECONDS：按 elapsed=0 处理，
          剩余最多 900 秒（不放大）；
        - 更大偏差视为时钟回拨/时间戳异常：记录诊断并视为冷却已过期（0），
          保证冷却在 900 秒内可靠结束、不被未来时间戳无限延长。
        """
        if state is None:
            loaded = self._state_read()
            state = loaded.state or {}
        if (
            str((state or {}).get("last_status") or "").strip()
            not in COOLDOWN_AUTH_STATUSES
        ):
            return 0.0
        epoch = _iso_to_epoch(str((state or {}).get("last_failure_at") or ""))
        if epoch is None:
            return 0.0  # 解析失败/旧 state 无该字段：视为已过期，不拦截
        now = time.time()
        future_skew = epoch - now
        if future_skew > COOLDOWN_CLOCK_SKEW_TOLERANCE_SECONDS:
            self._safe_log_warning(
                "cnnc auth cooldown clock anomaly: last_failure_at is %.0fs in the "
                "future; treating cooldown as expired",
                future_skew,
            )
            return 0.0
        elapsed = max(0.0, now - epoch)
        remaining = SSO_RETRY_COOLDOWN_SECONDS - elapsed
        if remaining <= 0.0:
            return 0.0
        return min(remaining, SSO_RETRY_COOLDOWN_SECONDS)

    def preflight_check(self) -> str:
        """发现/任务前的轻量预检：返回状态字符串，绝不抛异常，默认不弹浏览器。

        - 无 access_token → 仅 bootstrap（get_access_token，非 refresh）；
        - bootstrap 失败 → 保留 provider 明确状态；未包装的瞬时异常
          （超时/网络/磁盘等）落 AUTH_RETRY_FAILED，绝不改写成人工登录条件；
        - state 读取失败/内容损坏 → 返回可重试错误、保留原文件（AUTH-02）；
        - verify 成功但 state 写入失败 → 返回瞬时错误，绝不谎报 OK（AUTH-03）；
        - SSO 冷却未过 → 直接返回 SSO_LOGIN_REQUIRED，不做任何动作；
        - verify 距今 < 6 小时且 last_status==OK → 零网络调用返回 OK；
        - 否则 verify 一次，失败返回 AT_VERIFY_FAILED，不主动刷新——真正
          刷新统一交给业务请求 lazy path（401/3333 →
          refresh(deadline_monotonic=...)，受 snapshot max_elapsed_seconds
          约束），预检不得突破 tick 预算。
        """
        observed_signature = _credential_signature({})
        try:
            loaded = self._state_read()
            if loaded.condition in {STATE_READ_ERROR, STATE_INVALID}:
                self._record_state_read_diagnostic(loaded)
                return CnncAuthStatus.AUTH_RETRY_FAILED
            state = loaded.state or {}
            observed_signature = _credential_signature(state)
            if not _valid_persisted_token(state):
                try:
                    self.get_access_token()  # 仅 bootstrap，不触发 refresh
                except Exception as exc:  # noqa: BLE001 — 预检绝不抛异常
                    # 明确的 provider 状态原样保留：SSO_LOGIN_REQUIRED 才是人工
                    # 登录，AUTH_REFRESH_DEADLINE_EXCEEDED/CREDENTIAL_PUBLISH_FAILED
                    # 等是瞬时异常。TimeoutError/URLError/ConnectionError/OSError
                    # 等未包装异常只说明本次 bootstrap 没成功，按可重试处理；旧
                    # 实现统一改写成 BROWSER_START_FAILED，会把瞬时故障持久化成
                    # 永久人工登录条件。
                    status = (
                        str(exc.status)
                        if isinstance(exc, CnncAuthError) and exc.status
                        else CnncAuthStatus.AUTH_RETRY_FAILED
                    )
                    diagnostic = _safe_exception_diagnostics(
                        exc, "preflight bootstrap 失败"
                    )
                    return self._record_preflight_failure(
                        status, diagnostic, observed_signature=observed_signature
                    )
                loaded = self._state_read()
                if loaded.condition in {STATE_READ_ERROR, STATE_INVALID}:
                    self._record_state_read_diagnostic(loaded)
                    return CnncAuthStatus.AUTH_RETRY_FAILED
                state = loaded.state or {}
                observed_signature = _credential_signature(state)
            current = _valid_persisted_token(state)
            if not current:
                # 非法/缺失 Token 无法通过 bootstrap 恢复：可重试，不判健康，
                # 也不能误判为必须人工登录（AUD-04）。
                return self._record_preflight_failure(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    "preflight token unavailable（持久化 Token 缺失或形态不合法）",
                    observed_signature=observed_signature,
                )
            if self._sso_cooldown_remaining_seconds(state) > 0.0:
                return str((state or {}).get("last_status"))
            last_status = str((state or {}).get("last_status") or "").strip()
            now = time.time()
            verify_epoch = _iso_to_epoch(str((state or {}).get("last_verify_at") or ""))
            verify_in_future = (
                verify_epoch is not None
                and verify_epoch > now + COOLDOWN_CLOCK_SKEW_TOLERANCE_SECONDS
            )
            if verify_in_future:
                self._safe_log_warning(
                    "cnnc auth verify-cache clock anomaly: last_verify_at is in "
                    "the future; treating the verification cache as expired"
                )
            if (
                last_status == CnncAuthStatus.OK
                and verify_epoch is not None
                and not verify_in_future
                and (now - verify_epoch) < PREFLIGHT_MAX_VERIFY_AGE_SECONDS
                and current
            ):
                return CnncAuthStatus.OK
            if current:
                observed_signature = _credential_signature(state)
                try:
                    verified = bool(self._verify(current))
                except CnncAuthError as exc:
                    status = (
                        str(exc.status) or CnncAuthStatus.AUTH_RETRY_FAILED
                    )
                    diagnostic = _safe_exception_diagnostics(
                        exc, "preflight verify 失败"
                    )
                    return self._record_preflight_failure(
                        status, diagnostic, observed_signature=observed_signature
                    )
                if verified:
                    try:
                        self._mark_verify_ok()
                    except (CnncAuthError, OSError) as exc:
                        status = (
                            str(exc.status)
                            if isinstance(exc, CnncAuthError) and exc.status
                            else CnncAuthStatus.CREDENTIAL_PUBLISH_FAILED
                        )
                        diagnostic = _safe_exception_diagnostics(
                            exc, "preflight verify 状态落盘失败"
                        )
                        return self._record_preflight_failure(
                            status, diagnostic, observed_signature=observed_signature
                        )
                    return CnncAuthStatus.OK
            # AUTH-08：verify 明确未通过时不得继续把旧的 CNNC_AUTH_OK 留在
            # state（否则 Dashboard 仍显示健康登录）。预检仍不主动 refresh
            # （lazy 契约不变）；只落 AT_VERIFY_FAILED 并返回持久化后的状态。
            verify_diagnostic = "preflight verify 未通过（AT_VERIFY_FAILED）"
            return self._record_preflight_failure(
                CnncAuthStatus.AT_VERIFY_FAILED,
                verify_diagnostic,
                observed_signature=observed_signature,
            )
        except Exception as exc:  # noqa: BLE001 — 预检绝不抛异常
            diagnostic = _safe_exception_diagnostics(exc, "preflight_check 失败")
            return self._record_preflight_failure(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                diagnostic,
                observed_signature=observed_signature,
            )

    def get_access_token(
        self,
        *,
        deadline_monotonic: float | None = None,
        allow_bootstrap: bool = True,
    ) -> str:
        """Token 读取统一安全边界（AUD-06）：未知异常 → 瞬时认证异常。

        已知 ``CnncAuthError`` 保留原状态；未知程序异常保留 ``__cause__``、
        只写入安全诊断（类型/调用位置/异常链类型），并确保 DETAIL 等调用方
        识别为认证中断而不是普通商品失败。
        """
        observed_signature: list[CredentialSignature] = []
        try:
            return self._get_access_token_impl(
                deadline_monotonic=deadline_monotonic,
                allow_bootstrap=allow_bootstrap,
                _observed_signature=observed_signature,
            )
        except CnncAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 — auth boundary must diagnose unknown bugs
            failure = self._handle_unknown_auth_exception(
                exc,
                "get_access_token 遇到未知异常",
                observed_signature=(
                    observed_signature[0] if observed_signature else None
                ),
            )
            if failure is not None:
                raise failure from exc
            current = self._current_valid_token()
            if current:
                return current
            raise

    def _get_access_token_impl(
        self,
        *,
        deadline_monotonic: float | None = None,
        allow_bootstrap: bool = True,
        _observed_signature: list[CredentialSignature] | None = None,
    ) -> str:
        state = self._require_readable_state()
        _remember_credential_signature(_observed_signature, state)
        token = _valid_persisted_token(state)
        if token:
            return token
        if not allow_bootstrap:
            status = self._unavailable_token_status(state, bootstrap_disabled=True)
            raise CnncAuthError(
                status,
                "No CNNC access token in auth state; unattended bootstrap disabled",
            )
        with self._locked(wait_seconds=self._deadline_lock_wait(deadline_monotonic)):
            state = self._require_readable_state()
            _remember_credential_signature(_observed_signature, state)
            token = _valid_persisted_token(state)
            if token:
                return token
            read_error: OSError | None = None
            saw_invalid_token = False
            for path in self.curl_files:
                candidate = Path(path)
                try:
                    text = candidate.read_text(encoding="utf-8", errors="replace")
                except FileNotFoundError:
                    # 文件不存在（含枚举后被删除/替换）：继续检查其他候选。
                    continue
                except OSError as exc:
                    # 文件存在但读不到（Windows 共享冲突、PermissionError、
                    # 临时 I/O 故障）不是"没有凭证"。先继续尝试其他文件；
                    # 全部失败后按可重试异常处理，绝不要求人工重登。
                    read_error = exc
                    continue
                at, invalid_fragment = _extract_valid_access_token(text)
                if invalid_fragment:
                    saw_invalid_token = True
                if not at:
                    continue
                now = _utc_now_iso()
                bootstrap_state_version = uuid4().hex
                self._write_state_checked(
                    {
                        "schema": 1,
                        "state_version": bootstrap_state_version,
                        "access_token": at,
                        "obtained_at": now,
                        "source": "bootstrap_from_curl",
                        "last_status": CnncAuthStatus.OK,
                        "last_refresh_at": "",
                        "last_failure_at": "",
                        "last_verify_at": "",
                        "last_error": "",
                    }
                )
                self._log(f"bootstrap access_token from {candidate.name}")
                self._resume_prewarm_pause_if_present(
                    credential_version=now,
                    expected_state_version=bootstrap_state_version,
                )
                return at
        if read_error is not None:
            failure = CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                f"cURL 凭证文件读取失败: {type(read_error).__name__}",
                safe_code="read-error",
            )
            effective = self._effective_auth_failure(failure, manual_only=True)
            if effective is failure:
                raise failure from read_error
            raise effective from read_error
        if saw_invalid_token:
            failure = CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                "cURL 凭证 Token 形态不合法（AT_INVALID），拒绝发布",
                safe_code="invalid-at",
            )
            effective = self._effective_auth_failure(failure, manual_only=True)
            if effective is failure:
                raise failure
            raise effective
        failure = CnncAuthError(
            # 持久化状态明确要求人工登录时才是 SSO_LOGIN_REQUIRED；瞬时/健康
            # 状态与无凭证不一致时保持可重试，绝不能借一次缺失就升级人工登录。
            self._unavailable_token_status(state), "无任何 CNNC 凭证，请先 login"
        )
        effective = self._effective_auth_failure(failure, manual_only=True)
        if effective is failure:
            raise failure
        raise effective

    @staticmethod
    def _unavailable_token_status(
        state: dict[str, Any] | None, *, bootstrap_disabled: bool = False
    ) -> str:
        """缺少可用 Token 时，按持久化状态给出不降级/不误报的状态。

        AUD-02/AUD-03：``allow_bootstrap=False`` 只表示本次调用不允许自动
        bootstrap，不表示持久化认证状态需要人工登录。已确认的人工状态保持原
        状态；瞬时状态继续保持可重试；健康状态与缺失 Token 不一致时按瞬时
        错误处理；完全没有持久化状态的无凭证场景维持原 SSO_LOGIN_REQUIRED。
        """
        persisted = str((state or {}).get("last_status") or "").strip()
        if not persisted:
            return (
                CnncAuthStatus.AUTH_RETRY_FAILED
                if _persisted_token_present(state)
                else CnncAuthStatus.SSO_LOGIN_REQUIRED
            )
        if requires_manual_login(persisted):
            return persisted
        if persisted in HEALTHY_AUTH_STATUSES:
            return CnncAuthStatus.AUTH_RETRY_FAILED
        if _persisted_token_present(state):
            # 持久化 Token 非空但损坏：瞬时/可重试，绝不升级人工登录。
            return persisted
        if bootstrap_disabled:
            # 本次调用只是不允许 bootstrap，不代表持久化状态已确认人工登录。
            return persisted
        # bootstrap 已实际尝试且确实没有任何凭证：保持既有人工登录升级语义。
        return CnncAuthStatus.SSO_LOGIN_REQUIRED

    def request_json_cnnc(
        self,
        request_factory: Callable[[], urllib.request.Request],
        *,
        read_only: bool,
        opener: Any | None = None,
        timeout: float = 60,
        deadline_monotonic: float | None = None,
        allow_refresh: bool = True,
    ) -> dict[str, Any]:
        """带认证的业务 JSON 请求；认证失败立即要求人工重登。

        新门户没有 refresh token，旧 SSO/OC harvest 链路已停用：遇到 401 或
        payload 认证失败时只落 ``SSO_LOGIN_REQUIRED`` 状态并上抛，绝不启动
        浏览器。若失败落盘时发现凭证已被其他线程/进程并发成功更新，则拒绝
        写入旧失败；只读请求会用新凭证重试一次，写请求不重试。WAF 语义
        （§14）：HTTP 412 = WAF 上下文失效拦截，≠ AT 失效——立即抛
        CNNC_WAF_CONTEXT_STALE，不刷新不重试。
        """
        direct = opener if opener is not None else self.opener
        attempts = 2 if read_only else 1
        for attempt in range(attempts):
            remaining = self._remaining_seconds(deadline_monotonic)
            if remaining <= 0.0:
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                    "业务请求 deadline 已耗尽",
                )
            loaded_before = self._state_read()
            observed_before = _credential_signature(
                loaded_before.state if loaded_before.condition == STATE_OK else None
            )
            at = self.get_access_token(allow_bootstrap=allow_refresh)
            if observed_before.token == at:
                observed_signature = observed_before
            else:
                # get_access_token 可能 bootstrap 了新 Token，或并发发布了新凭证；
                # 只有状态中的凭证与请求实际使用的 `at` 同代时才能绑定签名。
                loaded_after = self._state_read()
                observed_after = _credential_signature(
                    loaded_after.state
                    if loaded_after.condition == STATE_OK
                    else None
                )
                observed_signature = (
                    observed_after
                    if observed_after.token == at
                    else _credential_signature(None)
                )
            request = request_factory()
            inject_auth(request, at)
            try:
                with direct.open(request, timeout=min(timeout, remaining)) as response:
                    payload = json.loads(
                        response.read().decode("utf-8", errors="replace")
                    )
            except urllib.error.HTTPError as exc:
                if exc.code == 412:
                    # WAF 拦截 ≠ AT 失效：续签解决不了 412，立即上抛。
                    # R2 Case 23：状态必须先落盘（否则 Dashboard 仍恒显
                    # "正常"）；_failure_mutator 只写 last_status/last_error/
                    # last_failure_at 失败元数据、绝不触碰 access_token，且
                    # last_status != SSO_LOGIN_REQUIRED 不会触发 SSO 冷却。
                    if allow_refresh:
                        try:
                            self._record_failure(
                                CnncAuthStatus.CNNC_WAF_CONTEXT_STALE,
                                "WAF 上下文失效（HTTP 412），需重新建立 WAF 会话",
                                observed_signature=observed_signature,
                            )
                        except Exception:  # noqa: BLE001 — 落盘尽力而为，不影响上抛
                            pass
                    raise CnncAuthError(
                        CnncAuthStatus.CNNC_WAF_CONTEXT_STALE,
                        "WAF 上下文失效（HTTP 412），需重新建立 WAF 会话",
                    ) from exc
                if exc.code == 401:
                    applied = self._record_failure(
                        CnncAuthStatus.SSO_LOGIN_REQUIRED,
                        "登录态已失效，请重新登录",
                        observed_signature=observed_signature,
                    )
                    if applied is False:
                        if read_only and attempt + 1 < attempts:
                            continue
                        raise CnncAuthError(
                            CnncAuthStatus.AUTH_RETRY_FAILED,
                            "登录态已并发更新，请重试",
                        ) from exc
                    raise CnncAuthError(
                        CnncAuthStatus.SSO_LOGIN_REQUIRED,
                        "登录态已失效，请重新登录",
                    ) from exc
                raise
            if not isinstance(payload, dict):
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED, "业务接口响应必须是 JSON 对象"
                )
            if _payload_is_auth_failure(payload):
                applied = self._record_failure(
                    CnncAuthStatus.SSO_LOGIN_REQUIRED,
                    "登录态已失效，请重新登录",
                    observed_signature=observed_signature,
                )
                if applied is False:
                    if read_only and attempt + 1 < attempts:
                        continue
                    raise CnncAuthError(
                        CnncAuthStatus.AUTH_RETRY_FAILED,
                        "登录态已并发更新，请重试",
                    )
                raise CnncAuthError(
                    CnncAuthStatus.SSO_LOGIN_REQUIRED,
                    "登录态已失效，请重新登录",
                )
            return payload
        raise CnncAuthError(
            CnncAuthStatus.SSO_LOGIN_REQUIRED, "登录态已失效，请重新登录"
        )

    def ensure_valid(
        self, *, timeout: float = VERIFY_TIMEOUT_SECONDS,
        deadline_monotonic: float | None = None,
        allow_browser_refresh: bool = True,
    ) -> None:
        """认证验证统一安全边界（AUD-06）：未知异常 → 瞬时认证异常。"""
        observed_holder: list[CredentialSignature] = []
        try:
            return self._ensure_valid_impl(
                timeout=timeout,
                deadline_monotonic=deadline_monotonic,
                allow_browser_refresh=allow_browser_refresh,
                _observed_signature=observed_holder,
            )
        except CnncAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 — auth boundary must diagnose unknown bugs
            failure = self._handle_unknown_auth_exception(
                exc,
                "ensure_valid 遇到未知异常",
                observed_signature=(
                    observed_holder[0] if observed_holder else None
                ),
            )
            if failure is not None:
                raise failure from exc
            if self._current_valid_token():
                return None
            raise

    def _ensure_valid_impl(
        self, *, timeout: float = VERIFY_TIMEOUT_SECONDS,
        deadline_monotonic: float | None = None,
        allow_browser_refresh: bool = True,
        _observed_signature: list[CredentialSignature] | None = None,
    ) -> None:
        """Verify current token; optionally refresh within one absolute budget.

        ``allow_browser_refresh=False``（Dashboard“刷新 cURL”/定时 cURL 维护）
        在验证失败时只落失败状态并抛 ``SSO_LOGIN_REQUIRED``，绝不启动浏览器
        harvest——新门户已无旧 SSO/OC 链路，自动弹浏览器只会白等并骚扰用户。
        默认 True 保留内部/历史调用语义。
        """
        if deadline_monotonic is None:
            deadline_monotonic = self.monotonic() + (
                max(0.0, timeout) + max(0.0, self.lock_wait_seconds)
                + HARVEST_TIMEOUT_SECONDS + EXCHANGE_TIMEOUT_SECONDS
                + VERIFY_TIMEOUT_SECONDS
            )
        remaining = self._remaining_seconds(deadline_monotonic)
        if remaining <= 0.0:
            raise CnncAuthError(CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                                "Automatic authentication deadline exhausted")
        state = self._require_readable_state()
        observed_signature = _credential_signature(state)
        _remember_credential_signature(_observed_signature, state)
        current = _valid_persisted_token(state)
        if not current:
            # Bootstrap only; absence is not proof of rejection.
            current = self.get_access_token(deadline_monotonic=deadline_monotonic)
            state = self._require_readable_state()
            observed_signature = _credential_signature(state)
            _remember_credential_signature(_observed_signature, state)
        remaining = self._remaining_seconds(deadline_monotonic)
        if remaining <= 0.0:
            raise CnncAuthError(CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                                "Automatic authentication deadline exhausted")
        try:
            verified = self._verify(current, timeout=min(timeout, remaining))
        except CnncAuthError as exc:
            loaded = self._state_read()
            if (
                loaded.condition == STATE_OK
                and loaded.state
                and _credential_superseded(observed_signature, loaded.state)
            ):
                # AUD-01：并发新凭证/新验证成功已取代本次旧验证异常，不得把
                # 旧失败上抛给 DETAIL。
                return
            effective_exc = self._effective_auth_failure(exc, manual_only=True)
            if effective_exc is exc:
                raise
            raise effective_exc from exc
        except Exception as exc:  # noqa: BLE001 — auth verify boundary
            failure = self._handle_unknown_auth_exception(
                exc,
                "ensure_valid 验证遇到未知异常",
                observed_signature=observed_signature,
            )
            if failure is None:
                # 并发新 Token 的成功状态已取代本次旧验证：不得写旧失败。
                return
            raise failure from exc
        if self._remaining_seconds(deadline_monotonic) <= 0.0:
            raise CnncAuthError(CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED,
                                "Automatic authentication verification exhausted deadline")
        if verified:
            self._mark_verify_ok(deadline_monotonic=deadline_monotonic)
            return
        if not allow_browser_refresh:
            # 新门户：没有 refresh token / 旧 harvest 链路已失效；只落状态，
            # 不启动浏览器，明确要求人工重新登录。
            failure = CnncAuthError(
                CnncAuthStatus.SSO_LOGIN_REQUIRED,
                "登录态已失效，请重新登录",
            )
            applied = self._record_failure(
                failure.status,
                str(failure),
                observed_signature=observed_signature,
            )
            if applied is False:
                # AUD-01：并发新凭证/新成功验证已取代本次旧验证结论，不得用
                # 旧失败覆盖新 Token 的成功状态。
                return
            effective_exc = self._effective_auth_failure(failure)
            if effective_exc is not failure:
                raise effective_exc
            raise failure
        self.refresh(stale_access_token=current, deadline_monotonic=deadline_monotonic)

    def get_status(self) -> dict[str, Any]:
        """只读状态查询：未知异常也返回安全的瞬时状态（AUD-06）。"""
        try:
            return self._get_status_impl()
        except Exception as exc:  # noqa: BLE001 — status command must never crash
            diagnostic = _safe_exception_diagnostics(exc, "get_status 遇到未知异常")
            self._safe_log_warning("cnnc auth %s", diagnostic)
            return {
                "status": CnncAuthStatus.AUTH_RETRY_FAILED,
                "access_token_redacted": "",
                "last_refresh_at": "",
                "last_verify_at": "",
                "last_error": diagnostic,
                "login_required": False,
                "cooldown_remaining_seconds": 0.0,
            }

    def get_auth_evidence(self) -> dict[str, str]:
        """Local-only evidence for reminder/outage decisions; never probes.

        Unknown/corrupt state is explicitly ``indeterminate``.  No token,
        cookie, response body or filesystem path is returned.
        """

        try:
            from app.services.cnnc_auth_evidence import classify_persisted_auth_evidence

            loaded = self._state_read()
            evidence = classify_persisted_auth_evidence(
                loaded.state, condition=loaded.condition
            )
            return evidence.as_dict()
        except Exception as exc:  # noqa: BLE001
            return {
                "classification": "indeterminate",
                "evidence_version": "aev-unavailable",
                "reason_code": "EVIDENCE_READ_" + type(exc).__name__,
                "source": "persisted_auth_state_v1",
                "status": "",
            }

    def _get_status_impl(self) -> dict[str, Any]:
        loaded = self._state_read()
        if loaded.condition in {STATE_READ_ERROR, STATE_INVALID}:
            # 读不到/读坏了不是"没有凭证"，更不能显示为人工登录或正常登录。
            # 不写 state 文件：保留原文件供排查并保护其中可能仍有效的 Token。
            return {
                "status": CnncAuthStatus.AUTH_RETRY_FAILED,
                "access_token_redacted": "",
                "last_refresh_at": "",
                "last_verify_at": "",
                "last_error": loaded.diagnostic,
                "login_required": False,
                "cooldown_remaining_seconds": 0.0,
            }
        state = loaded.state or {}
        token = _valid_persisted_token(state)
        raw_token_present = _persisted_token_present(state)
        last_status = str(state.get("last_status") or "").strip()
        if token:
            status = last_status or CnncAuthStatus.OK
        elif last_status:
            # 持久化 Token 非法/缺失时绝不能仅凭 last_status 显示健康；已确认
            # 的人工登录/瞬时状态保持原分类（AUD-03/AUD-04）。
            status = (
                CnncAuthStatus.AUTH_RETRY_FAILED
                if last_status in HEALTHY_AUTH_STATUSES
                else last_status
            )
        elif raw_token_present:
            status = CnncAuthStatus.AUTH_RETRY_FAILED
        else:
            bootstrap = self._bootstrap_available()
            if bootstrap is True:
                status = CnncAuthStatus.OK
            elif bootstrap is None:
                # 读取故障不是"没有凭证"：保持可重试，不弹人工登录。
                status = CnncAuthStatus.AUTH_RETRY_FAILED
            else:
                status = CnncAuthStatus.SSO_LOGIN_REQUIRED
        return {
            "status": status,
            "access_token_redacted": redact_secret(token),
            "last_refresh_at": str(state.get("last_refresh_at") or ""),
            "last_verify_at": str(state.get("last_verify_at") or ""),
            # 历史 state 可能由旧版本写入原始异常消息；展示前统一脱敏。
            "last_error": _redact_persisted_error(state.get("last_error")),
            # AUTH-07：唯一权威分类（Dashboard/Closeout/Prewarm 同一结论）。
            # 旧实现此处漏掉 OC_EXCHANGE_FAILED / WAF_CHALLENGE_FAILED，导致
            # Dashboard 说无需登录、Closeout 却判 auth → WAITING_USER。
            "login_required": requires_manual_login(status),
            "cooldown_remaining_seconds": round(
                self._sso_cooldown_remaining_seconds(state), 3
            ),
        }

    def current_credential_version(self) -> str:
        """Read-only generation fingerprint for a coordinator/commit fence."""

        return credential_version(self._require_readable_state())

    def publish_manual_token(
        self,
        token: str,
        *,
        source: str = "manual-portal",
        expected_credential_version: str | None = None,
        commit_guard: Callable[[], bool] | None = None,
        after_state_written: Callable[[str], None] | None = None,
        evidence_task: Mapping[str, Any] | None = None,
    ) -> str:
        """人工登录/导入凭证：验证→条件写入 state→同步 cURL→ledger。

        Optimistic concurrency is checked again under the provider state lock
        immediately before writing.  ``commit_guard`` is evaluated in that same
        critical section (for the login worker it acquires only the short
        coordinator task lock).  A stale generation never writes state.
        """

        token = str(token or "").strip()
        if not is_access_token(token):
            raise CnncAuthError(
                CnncAuthStatus.AT_VERIFY_FAILED, "新门户 token 形态不合法"
            )
        observed_version = self.current_credential_version()
        if (
            expected_credential_version is not None
            and str(expected_credential_version) != observed_version
        ):
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED,
                "凭证版本在提交前已变化，拒绝旧代际发布",
            )
        if not self._verify(token):
            raise CnncAuthError(
                CnncAuthStatus.AT_VERIFY_FAILED, "新门户 token 只读业务验证未通过"
            )
        now = _utc_now_iso()
        new_state_version = uuid4().hex
        state = {
            "schema": 1,
            "state_version": new_state_version,
            "access_token": token,
            "obtained_at": now,
            "source": source,
            "last_status": CnncAuthStatus.REFRESHED,
            "last_refresh_at": now,
            "last_failure_at": "",
            "last_attempt_at": now,
            "failure_type": "",
            "last_verify_at": now,
            "last_error": "",
        }
        sync_failure: CnncAuthError | None = None
        synced: list[str] = []
        with self._locked(wait_seconds=15):
            current_state = self._require_readable_state()
            if credential_version(current_state) != observed_version:
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    "凭证版本在验证后被并发写入更新，拒绝发布旧凭证",
                )
            if commit_guard is not None and not bool(commit_guard()):
                raise CnncAuthError(
                    CnncAuthStatus.AUTH_RETRY_FAILED,
                    "登录任务代际已失效，拒绝发布凭证",
                )
            self._write_state_checked(state)
            self.last_published_state_version = new_state_version
            self._resume_prewarm_pause_if_present(
                credential_version=now,
                expected_state_version=new_state_version,
            )
            if after_state_written is not None:
                after_state_written(new_state_version)
            try:
                previous_evidence_task = self._sync_evidence_task
                self._sync_evidence_task = evidence_task
                try:
                    self._sync_expected_state_version = new_state_version
                    try:
                        synced = self.sync_curl_files(token)
                    finally:
                        self._sync_expected_state_version = None
                finally:
                    self._sync_evidence_task = previous_evidence_task
                self.last_curl_sync_status = CnncAuthStatus.OK
            except CnncAuthError as exc:
                # Token was verified and the state published: classify cURL
                # sync as an explicit partial outcome, never as verify failure.
                self.last_curl_sync_status = CnncAuthStatus.CURL_SYNC_FAILED
                sync_failure = exc
                self._safe_log_warning(
                    "cnnc auth publish_manual_token cURL sync failed (%s)",
                    exc.status,
                )
        if sync_failure is not None:
            raise sync_failure
        try:
            self.ledger(CnncAuthStatus.REFRESHED, at=redact_secret(token),
                        files=len(synced), exchange=source)
        except Exception as ledger_exc:  # noqa: BLE001 — ledger must not mask publish
            self._safe_log_warning(
                "cnnc auth token-publish ledger write failed (%s)",
                type(ledger_exc).__name__,
            )
        return token

    # ------------------------------------------------------------------ cURL 同步

    def sync_curl_files(self, new_at: str, *, require_current_state: bool = False) -> list[str]:
        """把新 AT 同步进业务 cURL 文件，可选地在 provider 锁内再做代际核对。

        Production call sites set ``_sync_expected_state_version`` while already
        holding the provider lock, or ``_sync_require_current_state`` before a
        standalone guarded call.  Direct low-level callers retain the historical
        unguarded primitive for compatibility; every production call path is
        guarded and refuses to write a token that is no longer persisted.
        """

        self.last_curl_sync_digests = {}
        expected = getattr(self, "_sync_expected_state_version", None)
        if expected is not None:
            state = self._require_readable_state()
            if (
                credential_version(state) != expected
                or _valid_persisted_token(state) != new_at
            ):
                raise CnncAuthError(
                    CnncAuthStatus.CURL_SYNC_FAILED,
                    "cURL 同步被拒：新凭证已被更新代际取代",
                )
            return self._sync_curl_files_unlocked(
                new_at, evidence_state_version=expected
            )
        if require_current_state or getattr(self, "_sync_require_current_state", False):
            with self._locked(wait_seconds=self.lock_wait_seconds):
                state = self._require_readable_state()
                if _valid_persisted_token(state) != new_at:
                    raise CnncAuthError(
                        CnncAuthStatus.CURL_SYNC_FAILED,
                        "cURL 同步被拒：待同步凭证不是当前已发布版本",
                    )
                return self._sync_curl_files_unlocked(
                    new_at, evidence_state_version=credential_version(state)
                )
        return self._sync_curl_files_unlocked(new_at)

    def _sync_curl_files_unlocked(
        self, new_at: str, *, evidence_state_version: str | None = None
    ) -> list[str]:
        """把新 AT 同步进业务 cURL 文件：先冻结完整计划与期望摘要，再替换。"""
        plan: list[dict[str, Any]] = []
        tmp_paths: list[Path] = []
        try:
            seen_targets: set[str] = set()
            for path in self.curl_files:
                target = Path(path)
                key = str(target)
                if key in seen_targets:
                    raise CnncAuthError(
                        CnncAuthStatus.CURL_SYNC_FAILED,
                        f"cURL 同步目标重复: {target.name}",
                    )
                seen_targets.add(key)
                if not target.exists():
                    raise CnncAuthError(
                        CnncAuthStatus.CURL_SYNC_FAILED,
                        f"cURL 同步目标缺失: {target.name}",
                    )
                original = target.read_bytes()
                text = original.decode("utf-8", errors="replace")
                field_text, field_count = replace_token_fields(text, new_at)
                if field_count:
                    new_text = field_text
                    count = field_count
                else:
                    # 兼容旧模板：字段名不在时回退旧 AT 形态替换。
                    new_text, count = AT_RE.subn(new_at, text)
                changed = new_text != text
                prepared = new_text.encode("utf-8") if changed else original
                candidate_text = new_text if changed else text
                parsed = parse_curl_command(candidate_text)
                if not _curl_text_has_target_credentials(
                    parsed, candidate_text, new_at
                ):
                    raise CnncAuthError(
                        CnncAuthStatus.CURL_SYNC_FAILED,
                        f"cURL 同步目标凭证字段未通过核验: {target.name}",
                    )
                digest = hashlib.sha256(prepared).hexdigest()
                item: dict[str, Any] = {
                    "target": target,
                    "tmp": None,
                    "original": original,
                    "prepared": prepared,
                    "digest": digest,
                    "changed": changed,
                }
                if changed:
                    tmp = target.with_name(f"{target.name}.{uuid4().hex}.tmp")
                    tmp.write_bytes(prepared)
                    tmp_paths.append(tmp)
                    tmp_parsed = load_curl_command(tmp)  # 校验实际落地字节可解析
                    if not _curl_text_has_target_credentials(
                        tmp_parsed, candidate_text, new_at
                    ):
                        raise CnncAuthError(
                            CnncAuthStatus.CURL_SYNC_FAILED,
                            f"cURL 同步 tmp 凭证字段未通过核验: {target.name}",
                        )
                    item["tmp"] = tmp
                plan.append(item)
        except CnncAuthError:
            self._cleanup_tmps(tmp_paths)
            raise
        except (OSError, ValueError) as exc:
            self._cleanup_tmps(tmp_paths)
            raise CnncAuthError(
                CnncAuthStatus.CURL_SYNC_FAILED,
                f"cURL 同步准备失败: {type(exc).__name__}",
            ) from exc
        if not plan:
            self.last_curl_sync_digests = {}
            return []

        expected_digests = {
            str(item["target"]): str(item["digest"]) for item in plan
        }
        if evidence_state_version:
            try:
                self._write_curl_sync_evidence(
                    state_version=evidence_state_version,
                    token=new_at,
                    expected_digests=expected_digests,
                    task=self._sync_evidence_task,
                )
            except CnncAuthError:
                self._cleanup_tmps(tmp_paths)
                raise

        changed_plan = [item for item in plan if item["changed"]]
        if not changed_plan:
            if not self._curl_targets_match_digests(expected_digests):
                raise CnncAuthError(
                    CnncAuthStatus.CURL_SYNC_FAILED,
                    "cURL 同步内容在计划确认后发生变化",
                )
            self.last_curl_sync_digests = expected_digests
            return []

        replaced: list[tuple[Path, bytes, bytes]] = []
        stamp = time.strftime("%Y%m%d%H%M%S")
        try:
            for item in changed_plan:
                self._publish_one_curl_item(item, stamp)
                target = item["target"]
                replaced.append((target, item["original"], item["prepared"]))
        except CnncAuthError:
            self._rollback_replaced(replaced)
            self._cleanup_tmps(
                [item["tmp"] for item in changed_plan if item["tmp"].exists()]
            )
            raise
        except OSError as exc:
            self._rollback_replaced(replaced)
            self._cleanup_tmps(
                [item["tmp"] for item in changed_plan if item["tmp"].exists()]
            )
            raise CnncAuthError(
                CnncAuthStatus.CURL_SYNC_FAILED,
                f"cURL 替换失败，已回滚: {type(exc).__name__}",
            ) from exc
        if not self._curl_targets_match_digests(expected_digests):
            # 替换完成后若又被外部改动，不回滚覆盖其更新内容；让调用方进入
            # 已发布/PARTIAL 路径并等待显式核对。
            raise CnncAuthError(
                CnncAuthStatus.CURL_SYNC_FAILED,
                "cURL 同步后内容摘要核验失败",
            )
        self.last_curl_sync_digests = expected_digests
        return [str(item["target"]) for item in changed_plan]

    @staticmethod
    def _link_without_overwrite(source: Path, target: Path) -> bool:
        try:
            os.link(source, target)
        except OSError as exc:
            if (
                isinstance(exc, FileExistsError)
                or getattr(exc, "errno", None) == errno.EEXIST
                or getattr(exc, "winerror", None) in {80, 183}
            ):
                return False
            raise
        return True

    @staticmethod
    def _discard_curl_displacement(displaced: Path, directory: Path) -> None:
        try:
            displaced.unlink(missing_ok=True)
        except OSError:
            return
        try:
            directory.rmdir()
        except OSError:
            pass

    def _restore_external_curl_displacement(
        self, target: Path, displaced: Path, directory: Path
    ) -> None:
        """Put moved bytes back only when target is absent; never overwrite a newer file."""
        try:
            restored = self._link_without_overwrite(displaced, target)
        except OSError:
            return
        if restored:
            self._discard_curl_displacement(displaced, directory)
        # target already contains still-newer bytes: keep displaced external bytes intact.

    def _restore_original_curl_displacement(
        self,
        target: Path,
        original: bytes,
        displaced: Path,
        directory: Path,
    ) -> None:
        try:
            current = displaced.read_bytes()
        except OSError:
            return
        if current != original:
            self._restore_external_curl_displacement(target, displaced, directory)
            return
        try:
            restored = self._link_without_overwrite(displaced, target)
        except OSError:
            return
        # If target was recreated during the rollback, keep that newer file and
        # discard only our verified original quarantine copy (backup also exists).
        if restored or target.exists():
            self._discard_curl_displacement(displaced, directory)

    def _restore_original_bytes_without_overwrite(
        self, target: Path, original: bytes
    ) -> bool:
        restore_tmp = target.with_name(f"{target.name}.{uuid4().hex}.restore.tmp")
        try:
            with restore_tmp.open("xb") as output:
                output.write(original)
                output.flush()
                os.fsync(output.fileno())
            return self._link_without_overwrite(restore_tmp, target)
        finally:
            try:
                restore_tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _publish_one_curl_item(self, item: Mapping[str, Any], stamp: str) -> None:
        target = Path(item["target"])
        tmp = Path(item["tmp"])
        original = bytes(item["original"])
        directory = target.parent / f".cnnc-curl-sync-{uuid4().hex}"
        displaced = directory / target.name
        try:
            directory.mkdir()
            try:
                # Atomically displace the pathname.  A concurrent writer either
                # wins before this rename (we see its bytes in displaced) or can
                # only create a fresh target that our no-clobber link will keep.
                os.replace(target, displaced)
            except OSError:
                try:
                    directory.rmdir()
                except OSError:
                    pass
                raise
            try:
                moved = displaced.read_bytes()
            except OSError:
                self._restore_external_curl_displacement(
                    target, displaced, directory
                )
                raise
            if moved != original:
                self._restore_external_curl_displacement(
                    target, displaced, directory
                )
                raise CnncAuthError(
                    CnncAuthStatus.CURL_SYNC_FAILED,
                    f"cURL 同步替换前目标被其他写者修改: {target.name}",
                )
            try:
                target.with_name(f"{target.name}.bak_{stamp}").write_bytes(moved)
            except OSError:
                self._restore_original_curl_displacement(
                    target, original, displaced, directory
                )
                raise
            try:
                published = self._link_without_overwrite(tmp, target)
            except OSError:
                self._restore_original_curl_displacement(
                    target, original, displaced, directory
                )
                raise
            if not published:
                # A newer writer recreated target while it was absent.  Keep
                # that file, discard only our displaced old original.
                self._discard_curl_displacement(displaced, directory)
                raise CnncAuthError(
                    CnncAuthStatus.CURL_SYNC_FAILED,
                    f"cURL 同步发布时目标已被其他写者新建: {target.name}",
                )
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            # published target is our prepared inode; displaced is only the old
            # planned original and has already been preserved as the backup.
            self._discard_curl_displacement(displaced, directory)
        finally:
            self._prune_backups(target)

    def _rollback_one_replaced(
        self, target: Path, original: bytes, prepared: bytes
    ) -> None:
        directory = target.parent / f".cnnc-curl-sync-{uuid4().hex}"
        displaced = directory / target.name
        try:
            directory.mkdir()
        except OSError:
            return
        try:
            os.replace(target, displaced)
        except FileNotFoundError:
            try:
                directory.rmdir()
            except OSError:
                pass
            try:
                self._restore_original_bytes_without_overwrite(target, original)
            except OSError:
                pass
            return
        except OSError:
            try:
                directory.rmdir()
            except OSError:
                pass
            return
        try:
            current = displaced.read_bytes()
        except OSError:
            self._restore_external_curl_displacement(target, displaced, directory)
            return
        if current != prepared:
            # Somebody replaced our published inode before rollback.  Put
            # those newer bytes back without overwriting an even newer file.
            self._restore_external_curl_displacement(target, displaced, directory)
            return
        try:
            self._restore_original_bytes_without_overwrite(target, original)
        except OSError:
            pass
        # target either is restored to original or now holds newer external
        # bytes; our displaced prepared inode can never overwrite either.
        self._discard_curl_displacement(displaced, directory)

    def _rollback_replaced(self, replaced: list[tuple[Path, bytes, bytes]]) -> None:
        for target, original, prepared in reversed(replaced):
            try:
                self._rollback_one_replaced(target, original, prepared)
            except Exception:  # noqa: BLE001 — rollback must never hide the primary failure
                pass

    def _curl_targets_match_digests(
        self, expected_digests: Mapping[str, str]
    ) -> bool:
        try:
            for path in self.curl_files:
                target = Path(path)
                expected = expected_digests.get(str(target))
                if not expected:
                    return False
                if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                    return False
        except OSError:
            return False
        return True

    def _curl_sync_evidence_path(self) -> Path:
        return self.state_path.with_name(
            f"{self.state_path.name}.curl_sync_evidence.json"
        )

    @staticmethod
    def _normalized_sync_task(
        task: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if task is None:
            return None
        if not isinstance(task, Mapping):
            raise CnncAuthError(
                CnncAuthStatus.CURL_SYNC_FAILED,
                "cURL 同步期望证据任务标识无效",
            )
        attempt_id = task.get("attempt_id")
        generation = task.get("generation")
        scope_key = task.get("scope_key")
        if (
            not isinstance(attempt_id, str)
            or not attempt_id.strip()
            or not isinstance(scope_key, str)
            or not scope_key.strip()
            or isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise CnncAuthError(
                CnncAuthStatus.CURL_SYNC_FAILED,
                "cURL 同步期望证据任务标识无效",
            )
        return {
            "attempt_id": attempt_id,
            "generation": generation,
            "scope_key": scope_key,
        }

    def _write_curl_sync_evidence(
        self,
        *,
        state_version: str,
        token: str,
        expected_digests: Mapping[str, str],
        task: Mapping[str, Any] | None,
    ) -> None:
        normalized_task = self._normalized_sync_task(task)
        targets = [
            {
                "path": str(Path(path)),
                "sha256": str(expected_digests[str(Path(path))]),
            }
            for path in self.curl_files
        ]
        payload = {
            "schema": CURL_SYNC_EVIDENCE_SCHEMA,
            "kind": "cnnc_curl_sync_expected_digests",
            "state_version": str(state_version),
            "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "task": normalized_task,
            "targets": targets,
        }
        evidence_path = self._curl_sync_evidence_path()
        temporary = evidence_path.with_name(
            f"{evidence_path.name}.{uuid4().hex}.tmp"
        )
        try:
            evidence_path.parent.mkdir(parents=True, exist_ok=True)
            with temporary.open("x", encoding="utf-8", newline="\n") as output:
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, evidence_path)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise CnncAuthError(
                CnncAuthStatus.CURL_SYNC_FAILED,
                f"cURL 同步期望证据落盘失败: {type(exc).__name__}",
            ) from exc

    def _load_curl_sync_evidence(
        self,
        token: str,
        *,
        expected_state_version: str | None = None,
        expected_task: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        if not token:
            return {}
        try:
            state = self._require_readable_state()
            if _valid_persisted_token(state) != token:
                return {}
            state_version = credential_version(state)
            if (
                expected_state_version is not None
                and (
                    not isinstance(expected_state_version, str)
                    or not expected_state_version
                    or expected_state_version != state_version
                )
            ):
                return {}
            payload = json.loads(
                self._curl_sync_evidence_path().read_text(encoding="utf-8")
            )
        except (OSError, ValueError, UnicodeError, CnncAuthError):
            return {}
        if (
            not isinstance(payload, dict)
            or payload.get("schema") != CURL_SYNC_EVIDENCE_SCHEMA
            or payload.get("kind") != "cnnc_curl_sync_expected_digests"
            or str(payload.get("state_version") or "") != state_version
        ):
            return {}
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        stored_digest = str(payload.get("token_sha256") or "")
        if len(stored_digest) != 64 or not hmac.compare_digest(
            stored_digest, token_digest
        ):
            return {}
        try:
            evidence_task = self._normalized_sync_task(payload.get("task"))
            if expected_task is not None and evidence_task != self._normalized_sync_task(
                expected_task
            ):
                return {}
        except CnncAuthError:
            return {}
        configured = [str(Path(path)) for path in self.curl_files]
        targets = payload.get("targets")
        if (
            not configured
            or not isinstance(targets, list)
            or len(targets) != len(configured)
        ):
            return {}
        expected: dict[str, str] = {}
        for item, configured_path in zip(targets, configured):
            if not isinstance(item, dict) or item.get("path") != configured_path:
                return {}
            digest = item.get("sha256")
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(ch not in "0123456789abcdef" for ch in digest)
            ):
                return {}
            expected[configured_path] = digest
        return expected

    def curl_sync_digests_for_publish(
        self,
        token: str,
        *,
        expected_state_version: str,
        task: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        if (
            not isinstance(expected_state_version, str)
            or not expected_state_version.strip()
        ):
            return {}
        return self._load_curl_sync_evidence(
            token,
            expected_state_version=expected_state_version,
            expected_task=task,
        )

    def curl_sync_digests_from_backups(self, token: str) -> dict[str, str]:
        """兼容入口名：只读取当前发布版本、目标集合绑定的期望证据。

        旧的 ``.bak_*`` 文件及时间戳不参与推导，缺证据一律返回空。
        """

        return self._load_curl_sync_evidence(token)

    @staticmethod
    def _cleanup_tmps(tmp_paths: list[Path]) -> None:
        for tmp in tmp_paths:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _prune_backups(target: Path) -> None:
        try:
            backups = sorted(target.parent.glob(f"{target.name}.bak_*"))
            for stale in backups[:-CURL_BACKUP_KEEP]:
                stale.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ 其他

    def ledger(self, event: str, **fields: Any) -> None:
        """追加 jsonl 审计事件（字段值必须已脱敏）。"""
        entry: dict[str, Any] = {"ts": _utc_now_iso(), "event": event}
        entry.update(fields)
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()

    def _bootstrap_available(self) -> bool | None:
        """True=有严格合法 AT；False=确实没有；None=读取故障/仅损坏片段无法判定。

        AUTH-08：与 :meth:`get_access_token` 使用同一 ``is_access_token`` 规则，
        避免 cURL 损坏时 Dashboard 一面显示 OK、实际却无法发布 Token。
        """
        read_error = False
        saw_invalid = False
        for path in self.curl_files:
            candidate = Path(path)
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            except OSError:
                read_error = True
                continue
            at, invalid_fragment = _extract_valid_access_token(text)
            if at:
                return True
            if invalid_fragment:
                saw_invalid = True
        return None if (read_error or saw_invalid) else False

    def _mark_verify_ok(self, *, deadline_monotonic: float | None = None) -> None:
        """verify 通过后更新元数据（mutate_state 锁内重读，防并发 lost update）。

        mutator 只改 last_verify_at/last_status 元数据字段、绝不写 access_token：
        即使持锁重读时发现 AT 已被其他线程/进程刷新，也不会用旧值覆盖新 AT
        （Finding 2 修复的关键约束）。
        """

        verified_version: list[str] = []
        verified_state_version: list[str] = []

        def mutator(state: dict[str, Any]) -> None:
            state["last_verify_at"] = _utc_now_iso()
            state["last_status"] = CnncAuthStatus.OK
            # AUTH-04：verify 成功 = 登录态已恢复；清理旧失败证据，避免
            # Dashboard 仍显示陈旧的 last_error/last_failure_at/failure_type。
            state["last_failure_at"] = ""
            state["failure_type"] = ""
            state["last_error"] = ""
            state["failure_count"] = 0
            verified_version[:] = [
                str(state.get("obtained_at") or state.get("last_refresh_at") or "")
            ]
            verified_state_version[:] = [credential_version(state)]

        loaded = self._state_read()
        if loaded.condition == STATE_MISSING:
            return  # 无可读 state：保持原行为，不凭空创建 state
        if loaded.condition in {STATE_READ_ERROR, STATE_INVALID}:
            self._record_state_read_diagnostic(loaded)
            raise CnncAuthError(
                CnncAuthStatus.AUTH_RETRY_FAILED, loaded.diagnostic
            ) from loaded.cause
        self.mutate_state(mutator, deadline_monotonic=deadline_monotonic)
        # 成功验证是可靠的恢复证据：立即解除已存在的 durable Prewarm 暂停，
        # 不再依赖下一次 gate 的时间戳比较（时钟回拨/未来时间戳也能恢复）。
        self._resume_prewarm_pause_if_present(
            credential_version=verified_version[0] if verified_version else "",
            expected_state_version=(
                verified_state_version[0] if verified_state_version else ""
            ),
        )

    def _resume_prewarm_pause_if_present(
        self,
        *,
        credential_version: str = "",
        expected_state_version: str | None = None,
    ) -> None:
        """Token 发布/验证成功时解除已存在的 durable Prewarm 暂停。

        AUD-02 要求 6：``preflight_check()`` 等入口成功发布新 Token 后，旧的
        过期认证暂停不能被永久保留。只有暂停文件/墓碑确实存在且仍处于
        durable active 时才写入 resume，避免正常成功路径凭空创建暂停文件。
        本方法只做尽力而为的跨模块通知，失败不得掩盖 Token 已发布的事实。
        """
        pause_path = getattr(self, "prewarm_pause_path", None)
        if pause_path is None:
            return
        if expected_state_version:
            try:
                current_state = self._read_state()
                if self.current_credential_version_from_state(current_state) != expected_state_version:
                    return
            except Exception:  # noqa: BLE001 — stale/unknown generation must not resume
                return
        path = Path(pause_path)
        try:
            from app.services.customer_prewarm_auth_pause import PrewarmAuthPause

            pause = PrewarmAuthPause(path)
            if not pause.path.exists() and not pause.armed_path.exists():
                return
            if not pause.durable_active():
                return
            pause.resume(credential_version=credential_version)
        except Exception as exc:  # noqa: BLE001 — pause recovery is best-effort
            self._safe_log_warning(
                "cnnc auth prewarm pause resume failed (%s)", type(exc).__name__
            )

    @staticmethod
    def current_credential_version_from_state(state: dict[str, Any] | None) -> str:
        """Public-safe pure wrapper used by the prewarm recovery generation fence."""

        return credential_version(state)

    def _log(self, message: str) -> None:
        if self.logger:
            try:
                self.logger(f"[CNNC-Auth] {message}")
            except Exception:  # noqa: BLE001 — logger failure must not mask outcome
                pass


def _force_utf8_stdio() -> None:
    """避免中文输出在 Windows 管道场景下因本地代码页触发 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - non-console streams simply keep encoding
            logger.debug("cnnc auth stdio reconfigure failed")


def run_selftest() -> int:
    """离线自测（不走网络/浏览器）：tmp 目录 + 注入 fake 依赖验证核心链路。

    覆盖：refresh 成功发布（last_failure_at 清空）、SSO 失败落 last_failure_at、
    冷却断路器按 last_failure_at 起算（Finding 1 回归）+ force 绕过、旧 state
    无 last_failure_at 的一次过渡兼容、deadline 已过立即抛且不 harvest、
    harvest 双通道 tuple 返回跳过外部交换（exchange=browser）与 str 返回旧
    路径仍走外部交换（exchange=http）。
    """
    oc = "OC-selftest-abcdef123456"
    new_at = "AT-20260902-selftestxyz"
    old_at = "AT-990101-oldtoken99"

    calls = {"harvest": 0}

    def fake_harvest(timeout_seconds: float = 0.0) -> str:
        calls["harvest"] += 1
        assert timeout_seconds > 0.0, "harvest 超时预算必须为正"
        return oc

    def fake_exchange(code: str, timeout: float = 0.0) -> str:
        assert code == oc, "exchange 收到的 OC 不符"
        return new_at

    def fake_verify(at: str, timeout: float = 0.0) -> bool:
        return at == new_at

    def sso_harvest(timeout_seconds: float = 0.0) -> str:
        raise CnncAuthError(
            CnncAuthStatus.SSO_LOGIN_REQUIRED, "SSO 会话已失效（selftest）"
        )

    def make_provider(
        harvest=fake_harvest,
        exchange=fake_exchange,
        verify=fake_verify,
        name="main",
    ) -> CnncAuthProvider:
        return CnncAuthProvider(
            state_path=tmp_path / f"{name}_state.json",
            ledger_path=tmp_path / f"{name}_ledger.jsonl",
            curl_files=(),
            harvest_func=harvest,
            exchange_func=exchange,
            verify_func=verify,
        )

    def read_json(path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def refreshed_events(name: str) -> list[dict]:
        path = tmp_path / f"{name}_ledger.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        return [
            json.loads(line)
            for line in lines
            if line.strip() and json.loads(line).get("event") == "CNNC_AUTH_REFRESHED"
        ]

    with tempfile.TemporaryDirectory(prefix="cnnc_auth_core_selftest_") as tmp:
        tmp_path = Path(tmp)

        # ---- 场景 1：refresh 成功发布，last_failure_at 清空
        ok_provider = make_provider(name="ok")
        at = ok_provider.refresh(force=True)
        assert at == new_at, "refresh 应返回新 AT"
        state = read_json(tmp_path / "ok_state.json")
        assert state["access_token"] == new_at, "state 未发布新 AT"
        assert state["last_status"] == CnncAuthStatus.REFRESHED
        assert state["last_failure_at"] == "", "成功发布必须清空 last_failure_at"
        assert state["last_refresh_at"], "缺少 last_refresh_at"
        assert calls["harvest"] == 1, "harvest 调用次数不符"
        ok_refreshed = refreshed_events("ok")
        assert ok_refreshed and ok_refreshed[-1].get("exchange") == "http", (
            "str 返回（仅 OC）旧路径的 ledger 应记 exchange=http"
        )

        # ---- 场景 2：SSO 失败路径，失败时刻写入 last_failure_at
        sso_provider = make_provider(harvest=sso_harvest, name="sso")
        try:
            sso_provider.refresh()
        except CnncAuthError as exc:
            assert exc.status == CnncAuthStatus.SSO_LOGIN_REQUIRED, (
                "SSO 路径状态码不符: %s" % exc.status
            )
        else:
            raise AssertionError("SSO 失效未抛 CnncAuthError")
        sso_state = read_json(tmp_path / "sso_state.json")
        assert sso_state["last_status"] == CnncAuthStatus.SSO_LOGIN_REQUIRED, (
            "失败状态未落 state"
        )
        failure_epoch = _iso_to_epoch(str(sso_state.get("last_failure_at") or ""))
        assert failure_epoch is not None and abs(time.time() - failure_epoch) < 60, (
            "失败未写 last_failure_at 或时刻异常: %r" % sso_state.get("last_failure_at")
        )

        # ---- 场景 3：冷却断路器按 last_failure_at 起算（Finding 1 回归）
        now_iso = datetime.now(timezone.utc).isoformat()
        (tmp_path / "cooldown_state.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "access_token": old_at,
                    "obtained_at": now_iso,
                    "source": "harvest",
                    "last_status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
                    "last_refresh_at": now_iso,
                    "last_failure_at": now_iso,
                    "last_verify_at": "",
                    "last_error": "SSO（selftest 预置冷却窗口）",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cd_provider = make_provider(name="cooldown")
        try:
            cd_provider.refresh()  # 非 force：冷却窗口内必须直接拒绝
        except CnncAuthError as exc:
            assert exc.status == CnncAuthStatus.SSO_LOGIN_REQUIRED, (
                "断路器拦截状态码不符: %s" % exc.status
            )
        else:
            raise AssertionError("冷却窗口内的非 force 刷新未被断路器拦截")
        assert calls["harvest"] == 1, "断路器拦截时不应调用 harvest"
        assert cd_provider.get_status()["cooldown_remaining_seconds"] > 0.0, (
            "cooldown_remaining_seconds 应以 last_failure_at 起算"
        )

        # ---- 场景 4：旧 state 无 last_failure_at → 冷却视为过期（过渡兼容）
        legacy = read_json(tmp_path / "cooldown_state.json")
        legacy.pop("last_failure_at")
        (tmp_path / "legacy_state.json").write_text(
            json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
        )
        legacy_provider = make_provider(name="legacy")
        at2 = legacy_provider.refresh()  # 不拦截，正常走完刷新
        assert at2 == new_at, "旧 state（无 last_failure_at）不应被拦截"
        assert calls["harvest"] == 2, "过渡兼容路径应实际调用 harvest"

        # ---- 场景 5：deadline 已过 → 入口立即抛，harvest 未被调用
        deadline_provider = make_provider(name="deadline")
        try:
            deadline_provider.refresh(deadline_monotonic=time.monotonic() - 0.001)
        except CnncAuthError as exc:
            assert exc.status == CnncAuthStatus.AUTH_REFRESH_DEADLINE_EXCEEDED, (
                "deadline 场景状态码不符: %s" % exc.status
            )
        else:
            raise AssertionError("过期 deadline 未抛 AUTH_REFRESH_DEADLINE_EXCEEDED")
        assert calls["harvest"] == 2, "deadline 已过时不应调用 harvest"
        assert not (tmp_path / "deadline_state.json").exists(), (
            "deadline 已过时不应写任何 state"
        )

        # ---- 场景 6：harvest 返回 (OC, AT) 双通道 → 跳过外部交换，发布浏览器 AT
        browser_at = "AT-20260902-browser01"
        assert AT_RE.fullmatch(browser_at), "用例前提：browser_at 须符合 AT 正则"
        exchange_calls: list[str] = []

        def tuple_harvest(timeout_seconds: float = 0.0):
            calls["harvest"] += 1
            assert timeout_seconds > 0.0, "harvest 超时预算必须为正"
            return oc, browser_at

        def counting_exchange(code: str, timeout: float = 0.0) -> str:
            exchange_calls.append(code)
            return new_at

        def verify_browser_or_http(at: str, timeout: float = 0.0) -> bool:
            return at in (new_at, browser_at)

        browser_provider = make_provider(
            harvest=tuple_harvest,
            exchange=counting_exchange,
            verify=verify_browser_or_http,
            name="browser",
        )
        at3 = browser_provider.refresh(force=True)
        assert at3 == browser_at, "双通道应直接发布浏览器内交换的 AT"
        assert exchange_calls == [], "浏览器内交换成功时不得再走外部裸交换"
        state = read_json(tmp_path / "browser_state.json")
        assert state["access_token"] == browser_at, "state 未发布浏览器 AT"
        assert state["last_status"] == CnncAuthStatus.REFRESHED
        br_refreshed = refreshed_events("browser")
        assert br_refreshed and br_refreshed[-1].get("exchange") == "browser", (
            "双通道路径的 ledger 应记 exchange=browser"
        )

    print("SELFTEST OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    args = list(sys.argv if argv is None else argv)
    command = args[1] if len(args) > 1 else "status"
    if command == "--selftest":
        return run_selftest()
    if command != "status":
        print(f"未知命令: {command}（仅支持 status / --selftest）", file=sys.stderr)
        return 2
    try:
        payload = CnncAuthProvider().get_status()
    except Exception as exc:  # noqa: BLE001 — status 子命令绝不 crash
        payload = {
            "status": CnncAuthStatus.SSO_LOGIN_REQUIRED,
            "access_token_redacted": "",
            "last_refresh_at": "",
            "last_verify_at": "",
            "last_error": type(exc).__name__,
            "login_required": True,
        }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
