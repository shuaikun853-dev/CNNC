# -*- coding: utf-8 -*-
"""CNNC 认证刷新运维/诊断与法定工作日定时维护入口。

注意：日常生产中的认证刷新由 ``scripts/cnnc_auth_core.CnncAuthProvider``
在业务请求路径上自动完成（AT 失效 → harvest OC → 换 AT → 验证 → 发布 →
同步 cURL）。本脚本不再承担每日业务主流程，用于：

    - 诊断：查看认证状态（--status，零网络零浏览器）
    - 人工兜底：SSO 会话存活但 AT 失效时强制刷新（--harvest，force 绕过
      SSO 冷却断路器）
    - 运维预检：发现/任务前确认凭证可用（--ensure）
    - 法定工作日 18:00 维护（--scheduled-refresh-curl，不强制刷新或自动登录）
    - 登录后自动恢复（--login-and-recover，Dashboard 重登按钮的后台载荷）：
      阻塞等待浏览器 login 完成 → 自动 harvest → 换 AT → verify → publish
    - 离线自测：不触碰网络/浏览器验证 provider 刷新链（--selftest）

用法:
    python scripts/cnnc_auth_refresh.py --harvest
    python scripts/cnnc_auth_refresh.py --refresh-curl
    python scripts/cnnc_auth_refresh.py --scheduled-refresh-curl --preview
    python scripts/cnnc_auth_refresh.py --status
    python scripts/cnnc_auth_refresh.py --ensure
    python scripts/cnnc_auth_refresh.py --login-and-recover
    python scripts/cnnc_auth_refresh.py --selftest

退出码（--harvest/--refresh-curl/--login-and-recover 共用一套操作语义）:
    0     成功（--harvest 兼容输出旧格式 REFRESH_OK 行）
    1     其他 CnncAuthError（stderr 打印状态码）
    2     SSO 会话失效（SSO_LOGIN_REQUIRED，需先
          python scripts/cnnc_auth_browser.py login）；无参数用法错误同为 2
    4     认证刷新成功但期望 cURL 同步不完整
          （AUTH_REFRESH_OK_CURL_SYNC_FAILED；stdout/结果工件只报文件名，
          绝不冒充登录失败 rc=1）
    5     已有 CNNC 认证维护流程（重新登录恢复/cURL 刷新）在运行
          （跨进程认证维护锁被持有；零副作用退出）
    6     定时维护日历/时钟/认证物理路径不安全；不触碰认证
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Mapping
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

try:
    from scripts import cnnc_auth_core as core
    from scripts.curl_utils import load_curl_command
except ImportError:  # Direct invocation from scripts/（含命名空间 scripts 冲突）.
    import cnnc_auth_core as core
    from curl_utils import load_curl_command


ROOT = Path(__file__).resolve().parents[1]
WORKDAY_CALENDAR_PATH = ROOT / "scripts" / "cnnc_workday_calendar.json"
SCHEDULED_REFRESH_BUDGET_SECONDS = 240
# 手动恢复结果工件（--login-and-recover 各 outcome 都写；status 路由只读合并）
LOGIN_RECOVERY_RESULT_PATH = core.AUTH_DATA_DIR / "cnnc_login_recovery_result.json"
# cURL 独立刷新操作结果工件（run_curl_refresh 各 outcome 都写；2026-09-10）
CURL_REFRESH_RESULT_PATH = core.AUTH_DATA_DIR / "cnnc_curl_refresh_result.json"
# 跨进程 single-flight 认证维护锁路径（GPT Review Round 2 Blocker 3 +
# 2026-09-10 统一维护锁语义）：--login-and-recover 与 --refresh-curl/
# --harvest 互斥共用同一把锁，禁止并发第二个认证维护进程。复用
# daily_audit_store.ProcessLock（msvcrt/fcntl 单字节 OS 锁：进程退出自动
# 释放、inspect 探活区分"文件存在"vs"锁被持有"），不自造文件锁。
AUTH_MAINTENANCE_LOCK_PATH = core.AUTH_DATA_DIR / ".cnnc_login_recovery.lock"
# 兼容别名（dashboard_api/既有测试按旧名引用；与维护锁同一路径同值）：
LOGIN_RECOVERY_LOCK_PATH = AUTH_MAINTENANCE_LOCK_PATH
try:
    from app.services.daily_audit_store import LeaseUnavailable, ProcessLock
    from app.services.customer_prewarm_auth_pause import DEFAULT_PAUSE_PATH, PrewarmAuthPause
except ImportError:  # 直接运行时 sys.path[0]=scripts，补 ROOT 后重导
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.services.daily_audit_store import LeaseUnavailable, ProcessLock
    from app.services.customer_prewarm_auth_pause import DEFAULT_PAUSE_PATH, PrewarmAuthPause


def _resume_prewarm_after_manual_success(path: Path | str | None) -> None:
    if path is None:
        return
    try:
        PrewarmAuthPause(path).resume()
    except OSError as exc:
        print(f"WARNING prewarm auth pause resume failed: {type(exc).__name__}", file=sys.stderr)


def _force_utf8_stdio():
    """避免中文输出在 Windows 管道场景下因本地代码页触发 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - non-console streams keep their encoding
            logger.debug("cnnc auth refresh stdio reconfigure failed")


def _handle_auth_error(exc: core.CnncAuthError) -> int:
    """统一错误出口：SSO 失效 → 提示浏览器登录 exit 2；其他状态码 exit 1。"""
    if exc.status == core.CnncAuthStatus.SSO_LOGIN_REQUIRED:
        print(
            "SSO_LOGIN_REQUIRED：请运行 python scripts/cnnc_auth_browser.py login",
            file=sys.stderr,
        )
        return 2
    print("%s: %s" % (exc.status, exc), file=sys.stderr)
    return 1


def _default_provider() -> core.CnncAuthProvider:
    """默认路径的 provider（state/ledger/cURL 文件均在 data/ 下）。"""
    return core.CnncAuthProvider()


def cmd_harvest() -> int:
    """人工强制刷新（--harvest）：委托 run_curl_refresh(trigger="manual")。

    与 --refresh-curl 共享同一操作实现（认证维护锁 + force 刷新 + 严格 cURL
    后置核验 + 结果工件），禁止两份刷新链。兼容：成功时在 CURL_REFRESH_OK
    行后追加旧格式 REFRESH_OK 行（AT 脱敏、last_refresh_at 取自刷新后状态，
    既有运维 grep 不破）。
    """
    provider = _default_provider()
    rc = run_curl_refresh(provider=provider, trigger="manual")
    if rc == 0:
        status = provider.get_status()
        print(
            "REFRESH_OK at=%s last_refresh_at=%s"
            % (status.get("access_token_redacted") or "",
               status.get("last_refresh_at") or "")
        )
    return rc


def cmd_status() -> int:
    """只读打印认证状态 JSON（读 state/cURL 文件，不发网络请求、不弹浏览器）。"""
    try:
        payload = _default_provider().get_status()
    except Exception as exc:  # noqa: BLE001 — status 子命令绝不 crash
        payload = {
            "status": core.CnncAuthStatus.SSO_LOGIN_REQUIRED,
            "access_token_redacted": "",
            "last_refresh_at": "",
            "last_verify_at": "",
            "last_error": type(exc).__name__,
            "login_required": True,
            "cooldown_remaining_seconds": 0.0,
        }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_ensure() -> int:
    """运维预检：确保凭证可用（必要时刷新），成功打印状态 JSON。"""
    provider = _default_provider()
    try:
        provider.ensure_valid(allow_browser_refresh=False)
    except core.CnncAuthError as exc:
        return _handle_auth_error(exc)
    print(json.dumps(provider.get_status(), ensure_ascii=False))
    return 0


# login 子进程预算与 cnnc_auth_browser.LOGIN_TIMEOUT_SEC(15 分钟)一致，另加
# 60 秒余量给浏览器启动/会话导出；超时视为登录失败（对应 browser 退出码 3）。
LOGIN_TIMEOUT_SECONDS = 15 * 60
_BROWSER_SCRIPT = Path(__file__).resolve().parent / "cnnc_auth_browser.py"


def _default_login_runner(persistent: bool = False):
    """阻塞运行浏览器 login 子进程，返回 ``(exit_code, token)``。

    ``cmd_login`` 成功时 stdout 打印 ``AT=<token>`` 单行；父进程 capture
    stdout 后只把 token 放内存，绝不写日志/文件。超时映射为退出码 3。
    ``persistent=True`` 时浏览器使用门户专用 Profile，捕获后保持打开。
    """
    command = [sys.executable, str(_BROWSER_SCRIPT), "login"]
    if persistent:
        command.append("--persistent")
    try:
        completed = subprocess.run(
            command,
            timeout=LOGIN_TIMEOUT_SECONDS + 60.0,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return 3, ""
    token = ""
    for line in (completed.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("AT="):
            token = line[3:].strip()
            break
    return int(completed.returncode), token


def _login_failed_mutator(
    rc: int, *, observed_signature: core.CredentialSignature | None = None
):
    """构造 login 失败落盘 mutator：只写失败元数据，绝不触碰 access_token。

    若登录期间其他线程/进程已成功发布新凭证，旧登录失败不得覆盖新成功状态。
    """

    def mutator(state: dict) -> None:
        if observed_signature is not None and core._credential_superseded(
            observed_signature, state
        ):
            return
        state["last_status"] = core.CnncAuthStatus.LOGIN_RECOVERY_FAILED
        state["last_error"] = "login exit=%d" % rc
        state["last_failure_at"] = datetime.now(timezone.utc).isoformat()

    return mutator


def _verify_curl_sync(
    at: str, curl_files, *, expected_digests: Mapping[str, str] | None = None
) -> tuple[list[str], list[str]]:
    """手动恢复严格后置条件：逐个核验期望 cURL 文件（2026-09-10）。

    对每个期望文件检查：存在、load_curl_command 可解析、内容含新 AT（与
    cnnc_auth_core.sync_curl_files 的注入/自检同语义：AT 明文出现）。任何
    一项不满足即该文件未同步。只读核验，绝不改写文件、绝不动 refresh 内部
    的宽松语义。

    返回 (synced_names, failed_names)；名字只含文件名，绝不含路径或 AT。

    提供 ``expected_digests`` 时必须覆盖精确的期望目标集合；内容比对以调用方
    在写入前冻结的完整摘要为准，同时保留“必须出现新 AT”的后置语义。
    """
    targets = tuple(Path(path) for path in (curl_files or ()))
    expected_paths = [str(target) for target in targets]
    if expected_digests is not None:
        if not isinstance(expected_digests, Mapping):
            return [], [target.name for target in targets]
        if (
            len(expected_digests) != len(expected_paths)
            or set(expected_digests) != set(expected_paths)
        ):
            return [], [target.name for target in targets]
    synced: list[str] = []
    failed: list[str] = []
    for target in targets:
        name = target.name
        try:
            raw = target.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            load_curl_command(target)
            if not at or at not in text:
                raise ValueError("new AT not injected")
            if expected_digests is not None:
                expected = expected_digests.get(str(target))
                if (
                    not isinstance(expected, str)
                    or len(expected) != 64
                    or not hmac.compare_digest(
                        hashlib.sha256(raw).hexdigest(), expected
                    )
                ):
                    raise ValueError("cURL content differs from the completed sync")
        except Exception:  # noqa: BLE001 — 读取/解析/缺失一律按未同步
            failed.append(name)
        else:
            synced.append(name)
    return synced, failed


def _shanghai_today() -> str:
    """业务日期权威值：Asia/Shanghai 时区今日（YYYY-MM-DD；禁用 utcnow）。"""
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def _atomic_write_json(path, payload) -> None:
    """结果工件共用的唯一原子写实现：tmp + os.replace 原子替换。

    OSError 尽力而为（含残留 tmp 清理），绝不影响调用方的退出码语义。
    """
    tmp = None
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{uuid4().hex}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _write_recovery_result(path, outcome, *, at="", curl_expected=0,
                           curl_synced=0, curl_failed_files=()) -> None:
    """写手动恢复结果工件（观测用，绝不含完整凭证）。"""
    payload = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "outcome": outcome,
        "curl_expected": int(curl_expected),
        "curl_synced": int(curl_synced),
        "curl_failed_files": list(curl_failed_files),
        "at_redacted": core.redact_secret(at),
    }
    _atomic_write_json(path, payload)


def _write_curl_refresh_result(path, outcome, *, at="", curl_expected=0,
                               curl_synced=0, curl_failed_files=(),
                               trigger="manual", business_date="") -> None:
    """写 cURL 刷新操作结果工件（观测用，绝不含完整凭证）。"""
    payload = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "business_date": business_date,
        "trigger": trigger,
        "outcome": outcome,
        "curl_expected": int(curl_expected),
        "curl_synced": int(curl_synced),
        "curl_failed_files": list(curl_failed_files),
        "at_redacted": core.redact_secret(at),
    }
    if trigger != "manual":
        try:
            previous = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(previous, dict) and all(
                previous.get(key) == value for key, value in payload.items()
                if key != "completed_at"
            ):
                return
        except (OSError, ValueError):
            pass
    _atomic_write_json(path, payload)


def run_login_and_recover(login_runner=None, provider=None, result_path=None,
                          lock_path=None, prewarm_pause_path=None,
                          persistent: bool = False) -> int:
    """登录后自动恢复（review Finding 3）：login 成功 → force 刷新 → 发布
    → 期望 cURL 同步严格后置核验（2026-09-10）。

    函数最外层先获取跨进程 single-flight OS 锁（GPT Review Round 2
    Blocker 3，2026-09-10）：复用 daily_audit_store.ProcessLock，锁被他人
    持有（LeaseUnavailable）→ stderr 打 LOGIN_RECOVERY_ALREADY_RUNNING 并
    返回 5，绝不调用 login_runner/不写状态/不写工件；成功获取后
    try/finally 保证 login 失败/SSO 失效/cURL 部分失败/任何异常路径最终
    lock.release()（进程退出亦由 OS 自动释放）。

    login_runner/provider/result_path/lock_path 可注入（测试 seam，锁路径
    全部 tmp 注入）；默认 login_runner 阻塞等待人工完成滑块/短信，默认工件
    路径 data/cnnc_login_recovery_result.json，默认锁路径
    data/.cnnc_login_recovery.lock。
    返回码：
        0  login 成功、refresh(force=True) 发布成功且期望 cURL 全部同步
           （stdout 打 RECOVERY_OK，AT 已脱敏）
        1  login 失败（状态落 LOGIN_RECOVERY_FAILED）或其他刷新失败
        2  refresh 抛 SSO_LOGIN_REQUIRED（失败状态已由 provider 落盘）
        4  认证刷新成功但期望 cURL 同步不完整（stdout 只报文件名；绝不把
           cURL 失败冒充登录失败 rc=1）
        5  已有恢复流程在运行（LOGIN_RECOVERY_ALREADY_RUNNING，零副作用）

    refresh 内部保持宽松语义（cURL 同步失败只记 CURL_SYNC_FAILED 台账不
    阻断自动续签）；核验只发生在手动恢复入口并如实上报。五种 outcome 都写
    结果工件（RECOVERY_OK / AUTH_REFRESH_OK_CURL_SYNC_FAILED /
    LOGIN_RECOVERY_FAILED / REFRESH_FAILED，尽力而为不影响返回码；rc=5 不
    写）。全程不打印完整凭证。
    """
    lock = ProcessLock(lock_path or AUTH_MAINTENANCE_LOCK_PATH)
    try:
        lock.acquire(owner={
            "pid": os.getpid(),
            "command": "login-and-recover",
            "started_at": datetime.now(timezone.utc).isoformat(),
        })
    except LeaseUnavailable:
        print(
            "LOGIN_RECOVERY_ALREADY_RUNNING：上一个重新登录恢复流程仍在进行，"
            "请完成当前登录窗口",
            file=sys.stderr,
        )
        return 5
    try:
        if provider is None and prewarm_pause_path is None:
            prewarm_pause_path = DEFAULT_PAUSE_PATH
        provider = provider if provider is not None else _default_provider()
        login_runner = (login_runner if login_runner is not None
                        else (lambda: _default_login_runner(persistent=persistent)))
        result_path = (Path(result_path) if result_path is not None
                       else LOGIN_RECOVERY_RESULT_PATH)
        observed_signature = None
        state_reader = getattr(provider, "_state_read", None)
        if callable(state_reader):
            try:
                loaded = state_reader()
                observed_signature = core._credential_signature(
                    loaded.state if loaded.condition == core.STATE_OK else None
                )
            except Exception:  # noqa: BLE001 — duck-type/legacy provider seam
                observed_signature = core._credential_signature(None)
        login_result = login_runner()
        legacy_runner = not isinstance(login_result, tuple)
        if not legacy_runner:
            rc, token = int(login_result[0]), str(login_result[1] or "").strip()
        else:  # 兼容既有注入实现：只返回退出码，走旧 refresh 路径
            rc, token = int(login_result), ""
        if rc == 0 and not token and not legacy_runner:
            # 新登录 runner 成功退出但未交接 token：按失败处理，绝不写状态。
            rc = 3
        if rc != 0:
            try:
                provider.mutate_state(
                    _login_failed_mutator(
                        rc, observed_signature=observed_signature
                    )
                )
            except (OSError, core.CnncAuthError):
                pass  # 状态落盘尽力而为，不改变返回码语义
            _write_recovery_result(result_path, "LOGIN_RECOVERY_FAILED")
            print(
                "LOGIN_RECOVERY_FAILED：登录未完成/失败（exit=%d），请重试或手工运行 "
                "python scripts/cnnc_auth_browser.py login" % rc,
                file=sys.stderr,
            )
            return 1
        try:
            if token:
                # New portal: login captured a token; verify, publish and sync.
                # A cURL sync failure is a PARTIAL SUCCESS (token live) and must
                # not be reported as a login/verification failure.
                try:
                    at = provider.publish_manual_token(token, source="manual-portal")
                except core.CnncAuthError as exc:
                    if exc.status != core.CnncAuthStatus.CURL_SYNC_FAILED:
                        raise
                    at = token
            else:
                # 兼容注入的旧 login_runner（测试/历史 seam）。
                at = provider.refresh(force=True)
        except core.CnncAuthError as exc:
            # 失败状态/审计已由 provider 落盘，这里只提示并按状态码定退出码
            _write_recovery_result(result_path, "REFRESH_FAILED")
            print("REFRESH_FAILED %s: %s" % (exc.status, exc), file=sys.stderr)
            return 2 if exc.status == core.CnncAuthStatus.SSO_LOGIN_REQUIRED else 1
        # 严格后置核验（2026-09-10）：真 provider 有 curl_files 属性；无该属性的
        # duck-type provider 期望清单为空 = 全同步（既有调用方语义不破）。
        curl_files = getattr(provider, "curl_files", ()) or ()
        synced, failed = _verify_curl_sync(at, curl_files)
        expected = len(synced) + len(failed)
        outcome = ("AUTH_REFRESH_OK_CURL_SYNC_FAILED" if failed
                   else "RECOVERY_OK")
        _write_recovery_result(result_path, outcome, at=at,
                               curl_expected=expected, curl_synced=len(synced),
                               curl_failed_files=failed)
        if failed:
            # Token recovered and published; cURL is stale.  rc=4 is a partial
            # success: the latch must be cleared (resume-capable outcome).
            _resume_prewarm_after_manual_success(prewarm_pause_path)
            print(
                "AUTH_REFRESH_OK_CURL_SYNC_FAILED curl_synced=%d/%d failed=%s"
                % (len(synced), expected, ",".join(failed))
            )
            return 4
        _resume_prewarm_after_manual_success(prewarm_pause_path)
        print("RECOVERY_OK at=%s curl_synced=%d"
              % (core.redact_secret(at), len(synced)))
        return 0
    finally:
        lock.release()


def run_curl_refresh(provider=None, result_path=None, lock_path=None,
                     trigger="manual", business_date=None, deadline_monotonic=None,
                     prewarm_pause_path=None) -> int:
    """独立 cURL 刷新操作（--refresh-curl / --harvest 共享的唯一实现）。

    与 login-and-recover 互斥共用同一把跨进程认证维护锁
    （AUTH_MAINTENANCE_LOCK_PATH；旧名 LOGIN_RECOVERY_LOCK_PATH 为同值别名）：
    锁被持有（LeaseUnavailable）→ stderr 打 AUTH_MAINTENANCE_BUSY 并返回 5，
    绝不调用 refresh/不写工件（零副作用）；成功获取后 try/finally 保证
    SSO 失效/cURL 部分失败/任何异常路径最终 lock.release()（进程退出亦由
    OS 自动释放）。

    provider/result_path/lock_path/trigger/business_date 可注入（测试 seam，
    锁与工件路径全部 tmp 注入）；默认 provider 为 _default_provider()，默认
    工件 data/cnnc_curl_refresh_result.json。人工 force；自动先只读验证已有 AT，
    明确认证拒绝才走受冷却约束的刷新。已有有效 AT 只在模板不同步时同步，
    不启动浏览器。两条路径执行严格后置核验
    （复用 _verify_curl_sync 同一核验器，绝不复制第二套核验器；refresh 内部
    宽松语义不动）。

    business_date 权威值：参数优先；缺省用 Asia/Shanghai 今日
    （_shanghai_today，禁用 utcnow）。trigger：manual | daily-preflight | scheduled-1800。
    自动路径将可选 deadline_monotonic 原样传到 provider 的验证/刷新共享预算；
    未指定时 provider 使用既有各阶段上限之和作为有限总预算。人工 force 不受影响。
    返回码：
        0  认证有效且期望 cURL 全部同步（CURL_REFRESH_OK）
        1  其他 CnncAuthError（AUTH_REFRESH_FAILED；状态已由 provider 落盘）
        2  refresh 抛 SSO_LOGIN_REQUIRED（提示先重新登录；工件
           at_redacted=""、cURL 计数 0）
        4  刷新成功但期望 cURL 同步不完整（AUTH_REFRESH_OK_CURL_SYNC_FAILED，
           stdout/工件只报文件名）
        5  维护锁被持（零副作用）

    各 outcome 写结果工件；自动运行相同结果不重复写（completed_at 为该状态首次记录）。
    工件包含 completed_at/business_date/trigger/outcome/
    cURL 计数/at_redacted，原子写尽力而为不影响返回码；rc=5 不写）。
    全程不打印完整凭证。
    """
    lock = ProcessLock(lock_path or AUTH_MAINTENANCE_LOCK_PATH)
    try:
        lock.acquire(owner={
            "pid": os.getpid(),
            "command": "curl-refresh",
            "started_at": datetime.now(timezone.utc).isoformat(),
        })
    except LeaseUnavailable:
        print(
            "AUTH_MAINTENANCE_BUSY：CNNC 认证维护（重新登录/cURL 刷新）"
            "正在进行，请先完成当前操作",
            file=sys.stderr,
        )
        return 5
    try:
        if provider is None and prewarm_pause_path is None:
            prewarm_pause_path = DEFAULT_PAUSE_PATH
        provider = provider if provider is not None else _default_provider()
        result_path = (Path(result_path) if result_path is not None
                       else CURL_REFRESH_RESULT_PATH)
        effective_business_date = business_date or _shanghai_today()
        try:
            if trigger == "manual" and not hasattr(provider, "sync_curl_files"):
                # 旧 duck-type provider（测试/历史 seam）：保留 force refresh。
                at = provider.refresh(force=True)
            else:
                if trigger == "manual":
                    # 新门户无 refresh API：人工“刷新 cURL”= 验证当前登录态并
                    # 同步模板；失效则提示重新登录，绝不自动弹浏览器。
                    provider.ensure_valid(allow_browser_refresh=False)
                else:
                    no_browser = hasattr(provider, "sync_curl_files")
                    if deadline_monotonic is None:
                        if no_browser:
                            provider.ensure_valid(allow_browser_refresh=False)
                        else:
                            provider.ensure_valid()  # 旧 duck-type fake/历史 seam
                    else:
                        if no_browser:
                            provider.ensure_valid(
                                deadline_monotonic=deadline_monotonic,
                                allow_browser_refresh=False,
                            )
                        else:
                            provider.ensure_valid(
                                deadline_monotonic=deadline_monotonic)
                at = provider.get_access_token()
                _, stale_files = _verify_curl_sync(at, getattr(provider, "curl_files", ()))
                if stale_files:
                    try:
                        # Guarded provider paths re-read the persisted generation
                        # under their state lock before touching any cURL file.
                        try:
                            provider._sync_require_current_state = True
                            provider.sync_curl_files(at)
                        finally:
                            provider._sync_require_current_state = False
                    except core.CnncAuthError as exc:
                        if exc.status != core.CnncAuthStatus.CURL_SYNC_FAILED:
                            raise
                        # The token is valid; the common post-check reports rc=4.
        except core.CnncAuthError as exc:
            # 失败状态/审计已由 provider 落盘，这里只提示并按状态码定退出码
            if exc.status == core.CnncAuthStatus.SSO_LOGIN_REQUIRED:
                _write_curl_refresh_result(
                    result_path, "SSO_LOGIN_REQUIRED",
                    trigger=trigger, business_date=effective_business_date)
                print(
                    "SSO_LOGIN_REQUIRED：SSO 登录态已失效，请点击重新登录",
                    file=sys.stderr,
                )
                return 2
            _write_curl_refresh_result(
                result_path, "AUTH_REFRESH_FAILED",
                trigger=trigger, business_date=effective_business_date)
            print("%s: %s" % (exc.status, exc), file=sys.stderr)
            return 1
        # 严格后置核验：与 login-and-recover 复用同一核验器；无 curl_files
        # 属性的 duck-type provider 期望清单为空 = 全同步（既有语义不破）。
        curl_files = getattr(provider, "curl_files", ()) or ()
        synced, failed = _verify_curl_sync(at, curl_files)
        expected = len(synced) + len(failed)
        if failed:
            _write_curl_refresh_result(
                result_path, "AUTH_REFRESH_OK_CURL_SYNC_FAILED", at=at,
                curl_expected=expected, curl_synced=len(synced),
                curl_failed_files=failed, trigger=trigger,
                business_date=effective_business_date)
            # Token is live: clear the prewarm latch on every trigger, not only
            # trigger="manual" (a scheduled/daily recovery must resume too).
            _resume_prewarm_after_manual_success(prewarm_pause_path)
            print(
                "AUTH_REFRESH_OK_CURL_SYNC_FAILED curl_synced=%d/%d failed=%s"
                % (len(synced), expected, ",".join(failed))
            )
            return 4
        _resume_prewarm_after_manual_success(prewarm_pause_path)
        _write_curl_refresh_result(
            result_path, "CURL_REFRESH_OK", at=at, curl_expected=expected,
            curl_synced=len(synced), trigger=trigger,
            business_date=effective_business_date)
        print("CURL_REFRESH_OK curl_synced=%d/%d" % (len(synced), expected))
        return 0
    finally:
        lock.release()


def is_china_workday(day: date, calendar_path: Path = WORKDAY_CALENDAR_PATH) -> bool:
    """Use the reviewed annual calendar, never guess an unconfigured year."""
    calendar = json.loads(Path(calendar_path).read_text(encoding="utf-8"))
    if not isinstance(calendar, dict) or calendar.get("schema_version") != 1:
        raise ValueError("Unsupported workday calendar schema")
    if calendar.get("timezone") != "Asia/Shanghai":
        raise ValueError("Workday calendar timezone must be Asia/Shanghai")
    years = calendar.get("years")
    year = years.get(str(day.year)) if isinstance(years, dict) else None
    if not isinstance(year, dict):
        raise ValueError(f"Workday calendar year {day.year} is not configured")
    source = urlparse(str(year.get("source") or ""))
    if source.scheme != "https" or not (source.hostname or "").endswith(".gov.cn"):
        raise ValueError("Workday calendar requires an official source")
    dates = {}
    for field in ("holidays", "makeup_workdays"):
        values = year.get(field)
        if not isinstance(values, list):
            raise ValueError(f"Workday calendar {field} must be a list")
        parsed = set()
        for value in values:
            if not isinstance(value, str):
                raise ValueError("Workday calendar dates must be ISO strings")
            item = date.fromisoformat(value)
            if item.isoformat() != value or item.year != day.year or item in parsed:
                raise ValueError("Invalid or duplicate workday calendar date")
            parsed.add(item)
        dates[field] = parsed
    if dates["holidays"] & dates["makeup_workdays"]:
        raise ValueError("Conflicting workday calendar dates")
    return day in dates["makeup_workdays"] or (day.weekday() < 5 and day not in dates["holidays"])


def run_scheduled_curl_refresh(*, now: datetime | None = None,
                               calendar_path: Path = WORKDAY_CALENDAR_PATH,
                               preview: bool = False, provider=None,
                               result_path=None, lock_path=None) -> int:
    """Daily 18:00 wakeups filter statutory workdays before any auth side effect."""
    now = now if now is not None else datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.utcoffset() is None:
        print("SCHEDULE_CLOCK_INVALID: timezone-aware clock required", file=sys.stderr)
        return 6
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    business_date = local.date().isoformat()
    try:
        workday = is_china_workday(local.date(), calendar_path)
    except (OSError, ValueError, TypeError) as exc:
        print(f"WORKDAY_CALENDAR_UNAVAILABLE year={local.year} error={type(exc).__name__}",
              file=sys.stderr)
        return 6
    due = workday and local.hour == 18
    if preview:
        print(json.dumps({
            "preview": True, "business_date": business_date, "timezone": "Asia/Shanghai",
            "is_workday": workday, "due": due,
            "expected_curl_files": [path.name for path in core.CURL_SYNC_FILES],
        }))
        return 0
    if not due:
        reason = "NON_WORKDAY" if not workday else "OUTSIDE_1800"
        print(f"SCHEDULED_CURL_REFRESH_SKIP business_date={business_date} reason={reason}")
        return 0
    state_path = Path(getattr(provider, "state_path", core.DEFAULT_STATE_PATH))
    state_lock = state_path.with_name(f".{state_path.name}.refresh.lock")
    paths = [
        result_path if result_path is not None else CURL_REFRESH_RESULT_PATH,
        lock_path or AUTH_MAINTENANCE_LOCK_PATH, state_path, state_lock,
        state_lock.with_name(state_lock.name + ".meta.json"),
        getattr(provider, "ledger_path", core.DEFAULT_LEDGER_PATH),
        *getattr(provider, "curl_files", core.CURL_SYNC_FILES),
    ]
    pause = getattr(provider, "prewarm_pause_path", DEFAULT_PAUSE_PATH)
    if pause is not None:
        paths.append(pause)
    try:
        for target in paths:
            resolved = Path(target).resolve()
            if os.name == "nt" and resolved.drive.upper() != "E:":
                raise ValueError("Scheduled auth paths must physically resolve to E drive")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"SCHEDULE_PATH_UNSAFE error={type(exc).__name__}", file=sys.stderr)
        return 6
    return run_curl_refresh(
        provider=provider, result_path=result_path, lock_path=lock_path,
        trigger="scheduled-1800", business_date=business_date,
        deadline_monotonic=time.monotonic() + SCHEDULED_REFRESH_BUDGET_SECONDS,
    )


# ensure_daily_curl_fresh 的 runner 返回码 → guard 状态映射（与 run_curl_refresh
# 退出码同一套操作语义；未知返回码按通用认证刷新失败上报）。
_DAILY_CURL_GUARD_RC_MAP = {
    0: "DAILY_CURL_REFRESH_OK",
    1: "AUTH_REFRESH_FAILED",
    2: "SSO_LOGIN_REQUIRED",
    4: "CURL_SYNC_PARTIAL",
    5: "AUTH_MAINTENANCE_BUSY",
}


def _artifact_is_daily_curl_fresh(path, business_date: str) -> bool:
    """只凭持久工件判定"今日 cURL 已全量同步"（幂等、与进程内存无关）。

    新鲜当且仅当：工件 business_date==参数 AND outcome==CURL_REFRESH_OK
    AND curl_synced==curl_expected AND curl_expected>0。工件缺失/坏 JSON/
    字段缺失一律视为不新鲜（容错，绝不抛）。curl_expected>0 防 0/0 空期望
    误判；部分失败 outcome 天然不满足。
    """
    try:
        artifact = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        artifact.get("business_date") == business_date
        and artifact.get("outcome") == "CURL_REFRESH_OK"
        and artifact.get("curl_synced") == artifact.get("curl_expected")
        and int(artifact.get("curl_expected") or 0) > 0
    )


def ensure_daily_curl_fresh(business_date: str, provider=None, result_path=None,
                            lock_path=None, runner=None, now=None,
                            deadline_monotonic=None) -> str:
    """每日 cURL freshness guard（tick/finalize 前预检；2026-09-10）。

    只读结果工件判定当日 cURL 是否已全量同步（business_date 相等 +
    CURL_REFRESH_OK + 全同步 + 期望>0），不新鲜才调 runner 刷新一次。
    fresh/失败/busy 都只返回状态字符串，绝不向调用方（incremental tick）
    上抛异常——tick 的既有 lazy refresh 401 兜底语义保持不变。

    判定是持久幂等的（只认工件，与进程内存无关），进程重启后第一次调用
    与常驻进程行为一致。``now`` 参数为预留 seam：当前新鲜判定是纯"工件
    business_date == 参数"相等比较，不消费墙上时钟。

    部分失败语义：runner rc=4（AUTH_REFRESH_OK_CURL_SYNC_FAILED）落盘的
    工件不满足新鲜判定 → 不算新鲜，下一次 tick 再调 guard 会再次尝试
    检查，直到一次全量同步成功为止；有效 AT 不因此 harvest，失败刷新受冷却保护。

    business_date/provider/result_path/lock_path/runner 可注入（测试 seam，
    工件与锁路径全部 tmp 注入，绝不触碰真实 data/）；runner 缺省
    run_curl_refresh（provider/result_path/lock_path 原样透传）。
    返回状态：
        DAILY_CURL_ALREADY_FRESH  工件已证明当日全量同步（runner 零调用）
        DAILY_CURL_REFRESH_OK     本次刷新成功且全量同步（rc=0）
        SSO_LOGIN_REQUIRED        SSO 会话失效（rc=2；只上报，不自动弹登录）
        AUTH_REFRESH_FAILED       其他认证刷新失败（rc=1，含未知返回码）
        CURL_SYNC_PARTIAL         刷新成功但 cURL 部分失败（rc=4；不算新鲜）
        AUTH_MAINTENANCE_BUSY     认证维护锁被持（rc=5；零副作用放行）
        DAILY_CURL_REFRESH_ERROR  runner 抛异常（被本函数捕获，绝不上抛）
    """
    runner = runner if runner is not None else run_curl_refresh
    result_path = (Path(result_path) if result_path is not None
                   else CURL_REFRESH_RESULT_PATH)
    lock_path = lock_path if lock_path is not None else AUTH_MAINTENANCE_LOCK_PATH
    if _artifact_is_daily_curl_fresh(result_path, business_date):
        return "DAILY_CURL_ALREADY_FRESH"
    try:
        budget = {} if deadline_monotonic is None else {"deadline_monotonic": deadline_monotonic}
        rc = int(runner(trigger="daily-preflight", business_date=business_date,
                        provider=provider, result_path=result_path,
                        lock_path=lock_path, **budget))
    except Exception:  # noqa: BLE001 — guard 绝不向 tick 上抛
        return "DAILY_CURL_REFRESH_ERROR"
    return _DAILY_CURL_GUARD_RC_MAP.get(rc, "AUTH_REFRESH_FAILED")


def run_selftest() -> int:
    """离线自测（不走网络/浏览器）：tmp 目录 + 注入 fake 依赖验证刷新链。

    覆盖：refresh 成功路径（state 发布 + ledger 脱敏审计）、SSO 失效路径
    （上抛 + 落失败状态/审计）、SSO 冷却断路器 + force 绕过、stale 双检。
    """
    oc = "OC-selftest-abcdef123456"
    new_at = "AT-20260902-selftestxyz"
    old_at = "AT-990101-oldtoken99"

    calls = {"harvest": 0, "exchange": 0, "verify": 0}

    def fake_harvest(timeout_seconds: float = 180) -> str:
        calls["harvest"] += 1
        return oc

    def fake_exchange(code: str, timeout: float = 0.0) -> str:
        calls["exchange"] += 1
        assert code == oc, "exchange 收到的 OC 不符"
        return new_at

    def fake_verify(at: str, timeout: float = 0.0) -> bool:
        calls["verify"] += 1
        return at == new_at

    def sso_harvest(timeout_seconds: float = 180) -> str:
        raise core.CnncAuthError(
            core.CnncAuthStatus.SSO_LOGIN_REQUIRED, "SSO 会话已失效（selftest）"
        )

    def make_provider(harvest=fake_harvest, name="main") -> core.CnncAuthProvider:
        return core.CnncAuthProvider(
            state_path=tmp_path / f"{name}_state.json",
            ledger_path=tmp_path / f"{name}_ledger.jsonl",
            curl_files=(),
            harvest_func=harvest,
            exchange_func=fake_exchange,
            verify_func=fake_verify,
        )

    def read_json(path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def read_ledger(path: Path) -> list[dict]:
        text = path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    with TemporaryDirectory(prefix="cnnc_auth_selftest_") as tmp:
        tmp_path = Path(tmp)

        # ---- 场景 1：refresh 成功路径（force 不受冷却影响 + state/ledger 断言）
        ok_provider = make_provider(name="ok")
        at = ok_provider.refresh(force=True)
        assert at == new_at, "refresh 应返回新 AT"
        state = read_json(tmp_path / "ok_state.json")
        assert state["access_token"] == new_at, "state 未发布新 AT"
        assert state["last_status"] == core.CnncAuthStatus.REFRESHED
        assert state["source"] == "harvest"
        assert state["last_refresh_at"], "缺少 last_refresh_at"
        assert calls == {"harvest": 1, "exchange": 1, "verify": 1}, (
            "刷新链调用次数不符: %r" % calls
        )
        entries = read_ledger(tmp_path / "ok_ledger.jsonl")
        refreshed = [e for e in entries if e["event"] == "CNNC_AUTH_REFRESHED"]
        assert len(refreshed) == 1, "ledger 缺少 REFRESHED 审计事件"
        assert refreshed[0]["oc"] == core.redact_secret(oc) == oc[:7] + "***", (
            "ledger OC 未按前 7 字符脱敏"
        )
        assert refreshed[0]["at"] == core.redact_secret(new_at) == new_at[:7] + "***", (
            "ledger AT 未按前 7 字符脱敏"
        )
        ledger_text = (tmp_path / "ok_ledger.jsonl").read_text(encoding="utf-8")
        assert oc not in ledger_text and new_at not in ledger_text, (
            "ledger 泄漏完整密钥"
        )

        # ---- 场景 2：SSO 失效路径（上抛 CnncAuthError + 落失败状态/审计）
        sso_provider = make_provider(harvest=sso_harvest, name="sso")
        try:
            sso_provider.refresh()
        except core.CnncAuthError as exc:
            assert exc.status == core.CnncAuthStatus.SSO_LOGIN_REQUIRED, (
                "SSO 路径状态码不符: %s" % exc.status
            )
        else:
            raise AssertionError("SSO 失效未抛 CnncAuthError")
        sso_state = read_json(tmp_path / "sso_state.json")
        assert sso_state["last_status"] == core.CnncAuthStatus.SSO_LOGIN_REQUIRED, (
            "失败状态未落 state"
        )
        assert sso_state.get("last_error"), "失败原因未落 state.last_error"
        sso_entries = read_ledger(tmp_path / "sso_ledger.jsonl")
        assert any(
            e["event"] == core.CnncAuthStatus.SSO_LOGIN_REQUIRED for e in sso_entries
        ), "SSO 失败未记审计"

        # ---- 场景 3：SSO 冷却断路器（非 force 拦截）+ force 绕过 + stale 双检
        now_iso = datetime.now(timezone.utc).isoformat()
        (tmp_path / "cooldown_state.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "access_token": old_at,
                    "obtained_at": now_iso,
                    "source": "harvest",
                    "last_status": core.CnncAuthStatus.SSO_LOGIN_REQUIRED,
                    "last_refresh_at": now_iso,
                    "last_failure_at": now_iso,  # 冷却断路器按该字段起算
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
        except core.CnncAuthError as exc:
            assert exc.status == core.CnncAuthStatus.SSO_LOGIN_REQUIRED, (
                "断路器拦截状态码不符: %s" % exc.status
            )
        else:
            raise AssertionError("冷却窗口内的非 force 刷新未被断路器拦截")
        assert calls["harvest"] == 1, "断路器拦截时不应调用 harvest"

        at2 = cd_provider.refresh(force=True)
        assert at2 == new_at, "force 刷新应绕过冷却并成功"
        assert calls["harvest"] == 2, "force 刷新应实际调用 harvest"

        at3 = cd_provider.refresh(stale_access_token=old_at)
        assert at3 == new_at, "stale 双检应返回 state 中的新 AT"
        assert calls["harvest"] == 2, "stale 双检命中时不应再次 harvest"

    print("SELFTEST OK")
    return 0


def run_coordinated_login_cli(persistent: bool = False) -> int:
    """Compatibility CLI entry routed through the single login coordinator.

    It never opens/attaches a browser itself and never enters the old blocking
    ``run_login_and_recover`` primitive.  The detached worker owns the fresh
    isolated profile and reports through coordinator metadata; this CLI only
    prints a non-secret task receipt (and is not a completion certificate).
    """

    from app.services.cnnc_login_coordinator import LoginCoordinatorError
    from app.services.cnnc_login_launcher import default_login_coordinator

    try:
        version = core.CnncAuthProvider().current_credential_version()
    except Exception:  # noqa: BLE001
        version = "unreadable"
    coordinator = default_login_coordinator()
    try:
        result = coordinator.start_or_attach(
            origin="legacy-cli",
            idempotency_key="cli-" + uuid4().hex,
            credential_version_at_start=version,
        )
    except (OSError, LoginCoordinatorError) as exc:
        print("LOGIN_COORDINATOR_UNAVAILABLE code=%s" % getattr(exc, "code", type(exc).__name__),
              file=sys.stderr)
        return 2
    task = result.get("task") or {}
    print(
        "LOGIN_TASK_ACCEPTED state=%s created=%s attempt_id=%s generation=%s"
        % (
            task.get("state") or "NONE",
            str(bool(result.get("created"))).lower(),
            task.get("attempt_id") or "",
            task.get("generation") or 0,
        )
    )
    if result.get("needs_reconcile"):
        return 2
    return 0 if result.get("available") else 2


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="cnnc_auth_refresh.py",
        description=(
            "CNNC 认证刷新运维/诊断入口。日常生产由 CnncAuthProvider 自动刷新，"
            "本脚本提供诊断、人工兜底与法定工作日 18:00 定时维护。"
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--harvest",
        action="store_true",
        help="人工强制刷新（force 绕过 SSO 冷却断路器；委托 --refresh-curl "
             "同一操作层，兼容输出旧格式 REFRESH_OK 行）",
    )
    group.add_argument(
        "--refresh-curl",
        action="store_true",
        help="独立 cURL 刷新操作（严格 cURL 后置核验+认证维护锁+结果工件）",
    )
    group.add_argument(
        "--scheduled-refresh-curl", action="store_true",
        help="法定工作日 18:00 自动核验并按需刷新/同步全部中核 cURL",
    )
    parser.add_argument("--preview", action="store_true", help="定时维护只读计划，不触碰认证")
    group.add_argument(
        "--status",
        action="store_true",
        help="只读打印认证状态 JSON（零网络、零浏览器）",
    )
    group.add_argument(
        "--ensure",
        action="store_true",
        help="运维预检：确保凭证可用（必要时自动刷新）",
    )
    group.add_argument(
        "--login-and-recover",
        action="store_true",
        help="转交登录协调者（异步回执，不完成/不阻塞；GUI 请用 Dashboard 入口）",
    )
    parser.add_argument(
        "--persistent",
        action="store_true",
        help="配合 --login-and-recover：使用门户专用持久 Profile，"
             "已有窗口则接管；捕获后保持打开，用户可继续使用门户",
    )
    group.add_argument(
        "--selftest",
        action="store_true",
        help="离线自测（不走网络/浏览器）",
    )
    args = parser.parse_args(argv)
    if args.preview and not args.scheduled_refresh_curl:
        parser.error("--preview requires --scheduled-refresh-curl")

    if args.selftest:
        return run_selftest()
    if args.harvest:
        return cmd_harvest()
    if args.refresh_curl:
        return run_curl_refresh(trigger="manual")
    if args.scheduled_refresh_curl:
        return run_scheduled_curl_refresh(preview=args.preview)
    if args.ensure:
        return cmd_ensure()
    if args.login_and_recover:
        return run_coordinated_login_cli(persistent=args.persistent)
    return cmd_status()


if __name__ == "__main__":
    sys.exit(main())
