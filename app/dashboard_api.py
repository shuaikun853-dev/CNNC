"""Read-only STEP_1 dashboard routes + strictly guarded local operator actions.

GET 层保持零业务写。新增 POST 只允许本机驾驶舱触发既有 CLI 子进程
(closeout/force-closeout/re-export/rebuild)或只读 refresh-progress;每个 POST 首行执行
_guard_operator_action(Host/Origin/X-Dashboard-Action-Token),绝无轮询触写。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.services.dashboard_actions import DashboardActionError, get_action_runner
from app.services.dashboard_manual_ops import (
    get_progress_service_for,
    read_operator_actions,
    refresh_job_progress,
)
from app.services.dashboard_projection import (
    build_dashboard_summary,
    empty_customer_price_projection,
    project_customer_price,
)
# Issue #13(2026-09-14):预爬看板只读投影 + 手动重爬 runner;模块级导入,
# 测试通过 monkeypatch app.dashboard_api 属性注入替身(与 build_dashboard_summary 同约定)。
from app.services.prewarm_dashboard_projection import (
    PAGE_SIZE_MAX,
    build_prewarm_dashboard_summary,
    get_prewarm_link_detail,
    list_prewarm_links,
)
from app.services.prewarm_manual_recrawl import (
    ManualRecrawlError,
    get_manual_recrawl_runner,
)
from app.services.incremental_audit_runtime import runtime_paths
from app.services.incremental_audit_status import collect_runtime_status
from app.services.page_price_semantics import FORCE_CLOSEOUT_MISSING_PRICE_LIMIT
from app.services.production_identity import get_production_identity_service
from app.services.saas_flow_diagnostic import get_saas_flow_diagnostic
from app.services.customer_saas_coverage import get_customer_saas_coverage
# 常量单源（2026-09-10）:认证维护锁/cURL 结果工件路径由 scripts.cnnc_auth_refresh
# 定义,dashboard 只读引用并在下方绑定为模块常量(测试可 monkeypatch 注入 tmp)。
from scripts.cnnc_auth_refresh import (
    AUTH_MAINTENANCE_LOCK_PATH,
    CURL_REFRESH_RESULT_PATH,
    LOGIN_RECOVERY_RESULT_PATH,
)

router = APIRouter(prefix="/dashboard", tags=["step1-dashboard"])
_STATIC_DIR = Path(__file__).resolve().parent / "static" / "dashboard"
_ROOT_DIR = Path(__file__).resolve().parents[1]
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# saas-flow 只接受 date(YYYY-MM-DD)与 refresh=1(缓存行为标志);
# tenant/pool/schema/table/sql 等任何 SQL 或 scope 可控参数一律 400。
_SAAS_FLOW_ALLOWED_PARAMS = frozenset({"date", "refresh"})
# customer-price 只接受 date(YYYY-MM-DD)与 filter(白名单枚举),其余一律 400。
_CUSTOMER_PRICE_ALLOWED_PARAMS = frozenset({"date", "filter"})
_CUSTOMER_PRICE_FILTERS = frozenset({"all", "unacquired", "retrying", "terminal"})

# ---- 本机受控操作台(2026-08-28):进程启动时一次性生成的操作令牌 ----
_ACTION_TOKEN = secrets.token_urlsafe(32)
# TestClient 默认 Host 是 "testserver"(历史版本 "testclient"),与回环地址
# 一起放行,仅服务于本机进程测试;浏览器只能来自 127.0.0.1/localhost。
_LOOPBACK_HOSTS = frozenset(
    {"127.0.0.1", "localhost", "::1", "testserver", "testclient"}
)


def _valid_business_date(value: str) -> bool:
    """格式 + 真实日历日期(2026-02-31/2026-13-01 等一律 400,不得落入 503)。"""
    if not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _today() -> str:
    from app.services.incremental_audit_runtime import business_date_in_shanghai
    return business_date_in_shanghai()


# 静态资源 cache busting:磁盘 index.html 不手写 ?v=(保持纯静态契约),
# 由服务端注入 shell.css/app.css/app.js 的 mtime_ns 版本——文件更新 → URL 变 →
# 浏览器必拉新。shell.css 为 Issue #13 多页外壳抽取(Issue #13 前的 index.html
# 不引用它,replace() 缺失时为 no-op,旧页面不受影响)。
_DASHBOARD_ASSETS = ("shell.css", "app.css", "app.js")


def _asset_version(path: Path) -> str:
    return str(path.stat().st_mtime_ns)


def _dashboard_index_html() -> str:
    """index.html + 静态资源 mtime 版本注入:文件更新 → URL 变 → 浏览器必拉新。"""
    html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for name in _DASHBOARD_ASSETS:
        version = _asset_version(_STATIC_DIR / name)
        html = html.replace(f"/dashboard/static/{name}", f"/dashboard/static/{name}?v={version}")
    return html


@router.get("/", include_in_schema=True)
def dashboard_index() -> HTMLResponse:
    return HTMLResponse(_dashboard_index_html(), headers={"Cache-Control": "no-cache"})


@router.get("/api/summary")
def dashboard_summary(request: Request, date: str = Query(default=None)) -> Response:
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE", "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    try:
        payload = build_dashboard_summary(
            business_date=business_date,
            progress_service=_summary_progress_service(business_date),
        )
    except Exception as exc:  # 只读投影失败统一降级,不暴露堆栈
        raise HTTPException(status_code=503, detail={
            "error_code": "STATUS_READ_FAILED", "message": "状态读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    etag = f'"{payload["fingerprint"]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return JSONResponse(payload, headers={"ETag": etag, "Cache-Control": "no-cache"})


@router.get("/api/saas-flow")
def dashboard_saas_flow(
    request: Request,
    date: str = Query(default=None),
    refresh: str = Query(default=None),
) -> Response:
    """SaaS 首次采集链路只读诊断:独立故障边界,绝不影响 /api/summary。

    DB 不可用/未配置时返回 200 + 明确降级状态,由面板降级显示;
    只有诊断服务自身意外异常才 503。永不执行/接受任何业务写。
    """
    unknown = set(request.query_params.keys()) - _SAAS_FLOW_ALLOWED_PARAMS
    if unknown:
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(sorted(unknown))
                       + ";本接口只接受 date(YYYY-MM-DD)与 refresh=1"})
    if refresh is not None and refresh != "1":
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_REFRESH_PARAM", "message": "refresh 仅接受 1"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE", "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    try:
        payload = get_saas_flow_diagnostic(business_date, force_refresh=refresh == "1")
    except Exception as exc:  # 诊断失败只降级本面板,不暴露堆栈/凭据
        raise HTTPException(status_code=503, detail={
            "error_code": "SAAS_FLOW_READ_FAILED", "message": "SaaS 链路诊断读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/api/customer-saas-coverage")
def dashboard_customer_saas_coverage(request: Request, date: str = Query(default=None)) -> Response:
    """Live customer documentId cohort versus SaaS monitor, strictly read-only.

    Separate from the SQL historical unclosed-pool tree; never combine the
    two populations or infer that a reference link implies a crawler task.
    """
    if set(request.query_params.keys()) - {"date"}:
        raise HTTPException(status_code=400, detail={"error_code": "UNKNOWN_QUERY_PARAM"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={"error_code": "BAD_BUSINESS_DATE"})
    return JSONResponse(get_customer_saas_coverage(business_date, _today()),
                        headers={"Cache-Control": "no-store"})


@router.get("/api/customer-price")
def dashboard_customer_price(
    request: Request,
    date: str = Query(default=None),
    filter: str = Query(default="all"),
) -> Response:
    """客户价行级只读投影:GET 铁律——零业务写、零远端网络、文本全部脱敏。

    state 文件不存在时返回 200 空结构(今日尚未开始不是错误);filter 非法
    400 BAD_FILTER_PARAM;未知查询参数 400(与 saas-flow 同风格)。
    """
    unknown = set(request.query_params.keys()) - _CUSTOMER_PRICE_ALLOWED_PARAMS
    if unknown:
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(sorted(unknown))
                       + ";本接口只接受 date(YYYY-MM-DD)与 filter"})
    if filter not in _CUSTOMER_PRICE_FILTERS:
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_FILTER_PARAM",
            "message": "filter 仅接受 all/unacquired/retrying/terminal"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE", "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    paths = runtime_paths(business_date)
    if not paths.state_path.is_file():
        return JSONResponse(
            empty_customer_price_projection(business_date, filter),
            headers=_NO_STORE)
    try:
        payload = project_customer_price(paths.state_path, business_date, filter=filter)
    except Exception as exc:  # 只读投影失败统一降级,不暴露堆栈
        raise HTTPException(status_code=503, detail={
            "error_code": "CUSTOMER_PRICE_READ_FAILED", "message": "客户价明细读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/api/live")
def dashboard_live(request: Request, date: str = Query(default=None)) -> JSONResponse:
    """Lightweight local-only live facts; no external probe or business write."""

    unknown = set(request.query_params.keys()) - {"date"}
    if unknown:
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "live 接口只接受 date=YYYY-MM-DD",
        })
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期",
        })
    from datetime import date as _date, timedelta
    today_day = _date.fromisoformat(_today())
    requested = _date.fromisoformat(business_date)
    if requested > today_day or (today_day - requested).days > 400:
        raise HTTPException(status_code=400, detail={
            "error_code": "DATE_OUT_OF_RANGE",
            "message": "live 日期不得晚于上海今天或超过 400 天前",
        })
    try:
        from app.services.dashboard_live import build_live_payload
        payload = build_live_payload(business_date)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail={
            "error_code": "LIVE_READ_FAILED",
            "message": "实时投影读取失败，请稍后重试",
            "type": type(exc).__name__,
        }) from exc
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/api/deliveries/{delivery_kind}/{delivery_id}")
def dashboard_delivery_download(
    request: Request,
    delivery_kind: str,
    delivery_id: str,
    date: str = Query(default=None),
) -> Response:
    """Controlled download by type + opaque ID; bytes are rehashed post-open."""

    unknown = set(request.query_params.keys()) - {"date"}
    if unknown:
        raise HTTPException(status_code=400, detail={"error_code": "UNKNOWN_QUERY_PARAM"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={"error_code": "BAD_BUSINESS_DATE"})
    if delivery_kind not in {"formal", "snapshot", "early", "early_closeout"} or len(delivery_id) > 80:
        raise HTTPException(status_code=404, detail={"error_code": "DELIVERY_NOT_FOUND"})
    from app.services.audit_deliveries import load_delivery_bytes
    try:
        data, verified = load_delivery_bytes(delivery_kind, delivery_id, business_date)
    except Exception:  # noqa: BLE001 - do not leak paths or internals
        data, verified = None, {"available": False, "state": "INVALID", "reason_code": "DELIVERY_READ_FAILED"}
    if data is None:
        raise HTTPException(status_code=404, detail={
            "error_code": "DELIVERY_UNAVAILABLE",
            "reason_code": str(verified.get("reason_code") or "UNAVAILABLE"),
        })
    if delivery_kind == "formal":
        filename = f"CNNC_formal_{business_date.replace('-', '')}.xlsx"
    elif delivery_kind in {"early", "early_closeout"}:
        filename = f"CNNC_early_{business_date.replace('-', '')}.xlsx"
    else:
        filename = f"CNNC_snapshot_{business_date.replace('-', '')}.xlsx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "ETag": '"' + str(verified.get("workbook_sha256") or "") + '"',
        },
    )


# ======================================================================
# 本机受控操作台:operator-context / guarded POST actions / action 查询
# ======================================================================

_NO_STORE = {"Cache-Control": "no-store"}


class _CloseoutBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: str | None = None


class _ForceCloseoutBody(_CloseoutBody):
    confirm: bool = False
    expected_missing_page_price_rows: int = Field(ge=0)
    # WP6: the four frozen-count limits (default 0; never used to legalise a gap)
    # and the operator missing-price exception authorisation.
    max_missing_price_rows: int = Field(default=0, ge=0)
    max_remote_incomplete: int = Field(default=0, ge=0)
    max_unresolved_remote_tasks: int = Field(default=0, ge=0)
    max_unaccounted_input_rows: int = Field(default=0, ge=0)
    exception_path: str | None = None
    exception_id: str | None = None
    expected_exception_sha256: str | None = None
    expected_exception_count: int | None = Field(default=None, ge=0)


class _ReexportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: str | None = None
    expected_updated_at: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)


class _RebuildBody(_ReexportBody):
    confirm: bool = False


class _RefreshProgressBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: str | None = None


class _ImportTokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 不设 max_length：Pydantic 422 会把超长输入回显到 detail.input，
    # token 属于敏感凭证；长度在端点内手动校验并以 400 返回。
    token: str = ""


class _InstantExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: str | None = None
    idempotency_key: str = Field(min_length=1, max_length=200)
    snapshot_requested: bool = False


class _EarlyExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: str | None = None
    idempotency_key: str = Field(min_length=1, max_length=200)
    early_export_requested: bool = False


class _LoginStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=256)


class _LoginRestartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: str = Field(min_length=8, max_length=128)
    generation: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=256)


class _LoginTargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: str = Field(min_length=8, max_length=128)
    generation: int = Field(ge=1)


def _guard_operator_action(
    request: Request, expected_action_type: str, *,
    extra_allowed_origins: frozenset[str] = frozenset(),
) -> None:
    """Local-only, token-bearing guard; must be the first line of every POST.

    1. Host header 的 host 名必须属于本机(端口任意;TestClient 的
       testserver/testclient 供本机进程测试)。
    2. Origin 若存在必须同源(scheme http/https 且 host 同上);缺失 Origin
       的非浏览器本机调用仍放行。少数本机专用入口可显式放行特定
       chrome-extension:// Origin（如 CNNC token bridge 扩展）。
    3. X-Dashboard-Action-Token 必须等于进程启动时生成的 _ACTION_TOKEN。
    """
    host = urlsplit("//" + (request.headers.get("host") or "")).hostname
    if str(host or "").lower() not in _LOOPBACK_HOSTS:
        raise HTTPException(status_code=403, detail={
            "error_code": "NON_LOCAL_HOST",
            "message": "驾驶舱操作仅允许本机(127.0.0.1/localhost)访问"})
    origin = request.headers.get("origin")
    if origin and origin not in extra_allowed_origins:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or \
                str(parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
            raise HTTPException(status_code=403, detail={
                "error_code": "FOREIGN_ORIGIN",
                "message": "拒绝跨源驾驶舱操作"})
    if request.headers.get("x-dashboard-action-token") != _ACTION_TOKEN:
        raise HTTPException(status_code=403, detail={
            "error_code": "INVALID_ACTION_TOKEN",
            "message": "操作令牌缺失或不正确;请从 /dashboard/api/operator-context 获取"})


def _summary_progress_service(business_date: str):
    """Live-progress overlay for the summary; any failure degrades to None."""
    try:
        paths = runtime_paths(business_date)
        if paths.state_path.is_file():
            return get_progress_service_for(paths.state_path)
    except Exception:
        return None
    return None


def _load_remote_job(job_id: int, business_date: str) -> dict | None:
    """Read-only durable lookup of one remote job inside its business date."""
    try:
        paths = runtime_paths(business_date)
    except Exception:
        return None
    if not paths.state_path.is_file():
        return None
    uri = f"file:{Path(paths.state_path).resolve().as_posix()}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            """SELECT j.* FROM remote_jobs j
               JOIN daily_runs r ON r.id = j.run_id
               WHERE j.id=? AND r.business_date=?""",
            (int(job_id), business_date),
        ).fetchone()
        return dict(row) if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _identity_ok(identity: object) -> bool:
    parts = str(identity or "").split("|")
    return len(parts) == 3 and all(part.strip() for part in parts)


def _resolve_action_body_date(value: str | None) -> str:
    return str(value) if value else _today()


def _start_action_or_http_error(**kwargs):
    try:
        return get_action_runner().start(**kwargs)
    except DashboardActionError as exc:
        if exc.code == "ACTION_IN_FLIGHT":
            raise HTTPException(status_code=409, detail={
                "error_code": "ACTION_IN_FLIGHT",
                "existing_action_id": exc.existing_action_id,
                "message": "同类型操作正在执行,请等待其完成"}) from exc
        raise HTTPException(status_code=500, detail={
            "error_code": exc.code, "message": str(exc)}) from exc


def _accepted_action_response(handle) -> JSONResponse:
    return JSONResponse(
        {"action_id": handle.action_id, "status": handle.status,
         "poll": f"/dashboard/api/actions/{handle.action_id}"},
        status_code=202, headers=_NO_STORE)


@router.get("/api/operator-context")
def dashboard_operator_context() -> JSONResponse:
    """One-page bootstrap for the operator console (per-process token)."""
    return JSONResponse(
        {"action_token": _ACTION_TOKEN, "business_date": _today(), "actions_enabled": True},
        headers=_NO_STORE)


@router.post("/api/actions/closeout")
def dashboard_action_closeout(request: Request, body: _CloseoutBody | None = None) -> JSONResponse:
    _guard_operator_action(request, "closeout")
    # The old ordinary closeout button must never silently start a long,
    # production-writing task after this UI has switched to instant snapshots.
    raise HTTPException(status_code=409, detail={
        "error_code": "CLOSEOUT_UI_UPDATE_REQUIRED",
        "message": "请刷新 Dashboard 后使用“临时提前出表”；强制收口与运维 CLI 保留原入口",
    })


def _run_early_export(business_date: str, idempotency_key: str) -> JSONResponse:
    if business_date != _today():
        raise HTTPException(status_code=400, detail={
            "error_code": "ONLY_TODAY_ALLOWED",
            "message": "临时提前出表只接受上海今天",
        })
    from app.services.early_audit_export import (
        EarlyExportError, create_early_closeout_export,
    )
    from app.services.read_only_audit_source import ReadOnlyAuditSourceError
    from app.services.audit_deliveries import verify_early_closeout_delivery
    from app.services.incremental_audit_runtime import DEFAULT_RUNTIME_ROOT
    try:
        result = create_early_closeout_export(
            business_date=business_date,
            runtime_root=DEFAULT_RUNTIME_ROOT,
            idempotency_key=idempotency_key,
            timeout_seconds=9.5,
        )
    except (EarlyExportError, ReadOnlyAuditSourceError) as exc:
        return JSONResponse(
            {"ok": False, "error_code": exc.code, "message": str(exc)},
            status_code=int(exc.status), headers=_NO_STORE,
        )
    record = result.get("record") or {}
    export_id = str(result.get("export_id") or "")
    download_url = str(result.get("download_url") or "")
    if (
        not export_id
        or not download_url.startswith("/dashboard/api/deliveries/early/")
        or result.get("delivery_kind") != "early_closeout"
        or not isinstance(result.get("counts"), dict)
        or not result.get("workbook_sha256")
    ):
        return JSONResponse(
            {"ok": False, "error_code": "EARLY_EXPORT_INVALID_RESULT"},
            status_code=503,
            headers=_NO_STORE,
        )
    try:
        verified = verify_early_closeout_delivery(
            export_id, business_date, DEFAULT_RUNTIME_ROOT, fresh=True
        )
    except Exception:  # noqa: BLE001
        verified = {}
    if (
        not verified.get("available")
        or str(verified.get("workbook_sha256") or "") != str(result.get("workbook_sha256"))
    ):
        return JSONResponse(
            {"ok": False, "error_code": "EARLY_EXPORT_NOT_VERIFIED"},
            status_code=503,
            headers=_NO_STORE,
        )
    return JSONResponse(
        {
            "ok": True,
            "delivery_kind": "early_closeout",
            "delivery_format": "early_closeout_v1",
            "export_id": export_id,
            "business_date": result["business_date"],
            "reused": bool(result.get("reused")),
            "download_url": download_url,
            "counts": dict(result["counts"]),
            "row_count": result.get("row_count", record.get("row_count")),
            "workbook_sha256": result["workbook_sha256"],
            "completed_at": record.get("completed_at"),
            "attention": "临时提前出表",
        },
        status_code=200, headers=_NO_STORE,
    )


@router.post("/api/early-exports")
def dashboard_early_export(
    request: Request, body: _EarlyExportBody
) -> JSONResponse:
    """Synchronous controlled early closeout export; only a verified 200 succeeds."""

    _guard_operator_action(request, "early-export")
    if not body.early_export_requested:
        raise HTTPException(status_code=400, detail={
            "error_code": "EARLY_EXPORT_INTENT_REQUIRED",
            "message": "必须显式请求临时提前出表",
        })
    business_date = body.business_date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={"error_code": "BAD_BUSINESS_DATE"})
    return _run_early_export(business_date, body.idempotency_key)


@router.post("/api/instant-exports")
def dashboard_instant_export(
    request: Request, body: _InstantExportBody
) -> JSONResponse:
    """Old-tab compatibility adapter: always invokes the new early export."""

    _guard_operator_action(request, "instant-export")
    business_date = body.business_date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={"error_code": "BAD_BUSINESS_DATE"})
    # ``snapshot_requested`` is deliberately ignored: both true and false route
    # to the new early closeout implementation and only return its new URL.
    return _run_early_export(business_date, body.idempotency_key)


@router.post("/api/actions/force-closeout")
def dashboard_action_force_closeout(
    request: Request, body: _ForceCloseoutBody
) -> JSONResponse:
    _guard_operator_action(request, "force-closeout")
    business_date = _resolve_action_body_date(body.business_date)
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    if not body.confirm:
        raise HTTPException(status_code=409, detail={
            "error_code": "CONFIRM_REQUIRED",
            "message": "强制收口必须显式确认"})
    try:
        status = collect_runtime_status(business_date=business_date)
    except Exception as exc:
        raise HTTPException(status_code=503, detail={
            "error_code": "FORCE_CLOSEOUT_STATUS_FAILED",
            "message": "无法读取最新收口状态,未执行强制收口"}) from exc
    final = status.get("final") or {}
    if not final.get("frozen"):
        raise HTTPException(status_code=409, detail={
            "error_code": "FORCE_CLOSEOUT_NOT_FROZEN",
            "message": "当前业务日尚未冻结,不能强制收口"})
    if final.get("finalized"):
        raise HTTPException(status_code=409, detail={
            "error_code": "ALREADY_FINALIZED",
            "message": "当前业务日已经生成最终表"})
    actual = int(final.get("missing_page_price_rows") or 0)
    if actual != body.expected_missing_page_price_rows:
        raise HTTPException(status_code=409, detail={
            "error_code": "STALE_MISSING_PRICE_COUNT",
            "expected": body.expected_missing_page_price_rows,
            "actual": actual,
            "message": "未爬到价格的业务行数已变化,请刷新页面后重新确认"})
    if actual > 0 and not body.exception_path:
        # WP6: any missing-price gap needs an explicit operator-authored
        # exception; the old hard-coded 30-row cap is gone (it was an arbitrary
        # business limit that silently accepted gaps).
        raise HTTPException(status_code=409, detail={
            "error_code": "EXCEPTION_REQUIRED",
            "actual": actual,
            "message": "存在缺价行:必须提供业务批准的缺价例外清单(exception_path)后才能强制收口"})
    if body.exception_path:
        # The operator must have reviewed the exact exception manifest before
        # this write action: the previewed SHA-256 (and row count) are locks, not
        # optional metadata.  Without them the exception could be swapped after
        # the operator confirmed it.  The CLI validates coverage/snapshot
        # consistency of the same file; the API refuses to start it unlocked.
        if not (body.expected_exception_sha256 or body.exception_id):
            raise HTTPException(status_code=409, detail={
                "error_code": "EXCEPTION_SHA_REQUIRED",
                "actual": actual,
                "message": "提供缺价例外清单时必须同时锁定预览的 SHA-256"})
        if body.expected_exception_count is None:
            raise HTTPException(status_code=409, detail={
                "error_code": "EXCEPTION_COUNT_REQUIRED",
                "actual": actual,
                "message": "提供缺价例外清单时必须同时锁定预览的例外条数"})
    handle = _start_action_or_http_error(
        action_type="force-closeout",
        business_date=business_date,
        expected_missing_page_price_rows=actual,
        integrity_options={
            "max_incomplete": 10,
            "max_remote_incomplete": body.max_remote_incomplete,
            "max_unresolved_remote_tasks": body.max_unresolved_remote_tasks,
            "max_unaccounted_input_rows": body.max_unaccounted_input_rows,
            "max_missing_price_rows": body.max_missing_price_rows,
            "exception_path": body.exception_path,
            "expected_exception_sha256": (
                body.expected_exception_sha256 or body.exception_id
            ),
            "expected_exception_count": body.expected_exception_count,
        },
    )
    return _accepted_action_response(handle)


def _validated_job_for_action(
    job_id: int, business_date: str, expected_updated_at: str | None
) -> dict:
    job = _load_remote_job(job_id, business_date)
    if job is None:
        raise HTTPException(status_code=404, detail={
            "error_code": "JOB_NOT_FOUND",
            "message": f"业务日期 {business_date} 下不存在远端任务 {job_id}"})
    if expected_updated_at is not None and \
            str(expected_updated_at) != str(job.get("updated_at") or ""):
        raise HTTPException(status_code=409, detail={
            "error_code": "STALE_ACTION",
            "message": "任务状态已变化(durable updated_at 不匹配),请刷新后重试"})
    from app.services.zhaoshang_job_contract import classify_durable_job_backend

    try:
        legacy = classify_durable_job_backend(job) == "legacy"
    except (TypeError, ValueError):
        legacy = False
    if not legacy or not _identity_ok(job.get("remote_identity")):
        raise HTTPException(status_code=409, detail={
            "error_code": "INVALID_REMOTE_STATE",
            "message": "该任务缺少可用的精确远端身份(未提交/数据不完整),无法执行远端操作"})
    return job


def _validated_job_for_progress(job_id: int, business_date: str) -> dict:
    """Read-only refresh has its own exact Batch/legacy capability gate."""
    from app.services.zhaoshang_job_contract import durable_job_action_capabilities

    job = _load_remote_job(job_id, business_date)
    if job is None:
        raise HTTPException(status_code=404, detail={
            "error_code": "JOB_NOT_FOUND", "message": "远端任务不存在"})
    if not durable_job_action_capabilities(job, business_date=business_date)["refresh_progress"]:
        raise HTTPException(status_code=409, detail={
            "error_code": "INVALID_REMOTE_STATE",
            "message": "该任务缺少已验证的精确远端身份,无法刷新进度"})
    return job


@router.post("/api/jobs/{job_id}/re-export")
def dashboard_job_reexport(
    request: Request, job_id: int, body: _ReexportBody | None = None
) -> JSONResponse:
    _guard_operator_action(request, "re-export")
    business_date = _resolve_action_body_date(body.business_date if body is not None else None)
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    expected = body.expected_updated_at if body is not None else None
    job = _validated_job_for_action(job_id, business_date, expected)
    timeout = body.timeout_seconds if body is not None else None
    handle = _start_action_or_http_error(
        action_type="re-export",
        business_date=business_date,
        remote_job_id=int(job["id"]),
        remote_identity=str(job.get("remote_identity") or "").strip(),
        timeout_seconds=timeout,
    )
    return _accepted_action_response(handle)


@router.post("/api/jobs/{job_id}/rebuild")
def dashboard_job_rebuild(
    request: Request, job_id: int, body: _RebuildBody | None = None
) -> JSONResponse:
    _guard_operator_action(request, "rebuild")
    if body is None or body.confirm is not True:
        raise HTTPException(status_code=400, detail={
            "error_code": "REBUILD_CONFIRM_REQUIRED",
            "message": "重建会停用旧任务并创建替代任务,必须显式 confirm=true"})
    business_date = _resolve_action_body_date(body.business_date if body is not None else None)
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    expected = body.expected_updated_at if body is not None else None
    job = _validated_job_for_action(job_id, business_date, expected)
    timeout = body.timeout_seconds if body is not None else None
    handle = _start_action_or_http_error(
        action_type="rebuild",
        business_date=business_date,
        remote_job_id=int(job["id"]),
        remote_identity=str(job.get("remote_identity") or "").strip(),
        timeout_seconds=timeout,
    )
    return _accepted_action_response(handle)


@router.post("/api/jobs/{job_id}/refresh-progress")
def dashboard_job_refresh_progress(
    request: Request, job_id: int, body: _RefreshProgressBody | None = None
) -> JSONResponse:
    _guard_operator_action(request, "refresh-progress")
    business_date = _resolve_action_body_date(body.business_date if body is not None else None)
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    job = _validated_job_for_progress(job_id, business_date)
    status = refresh_job_progress(runtime_paths(business_date).state_path, job)
    return JSONResponse(status, headers=_NO_STORE)


# ======================================================================
# CNNC 认证:只读状态 + 受控本地登录浏览器启动 + 手动 cURL 刷新
# ======================================================================

_CNNC_LOGIN_THROTTLE_SECONDS = 60.0
# 本机 CNNC token bridge 扩展（tools/cnnc_token_bridge_extension）的稳定
# unpacked ID；只对 import-token 入口放行这个 Origin，其他 POST 仍严格同源。
_TOKEN_IMPORT_EXTENSION_ORIGINS = frozenset({
    "chrome-extension://igjcjfglbjgdgcgnmcncajdnpnnjiikb",
})
# 进程内单例节流:60 秒内只允许启动一次登录浏览器(monotonic 时间戳)。
_cnnc_login_launched_at: float | None = None
# 手动 cURL 刷新的独立 60 秒节流计时(与 login 节流互不影响)。
_cnnc_curl_refresh_launched_at: float | None = None
# 手动恢复结果工件(scripts/cnnc_auth_refresh.py --login-and-recover 写入);
# status 路由只读合并进 payload.last_manual_recovery,模块常量供测试注入。
_CNNC_RECOVERY_RESULT_PATH = LOGIN_RECOVERY_RESULT_PATH
# cURL 刷新结果工件/认证维护锁路径:常量单源自 scripts.cnnc_auth_refresh,
# 绑定为模块常量供测试 monkeypatch 注入 tmp(绝不触碰真实 data/)。
_CURL_REFRESH_RESULT_PATH = CURL_REFRESH_RESULT_PATH
_AUTH_MAINTENANCE_LOCK_PATH = AUTH_MAINTENANCE_LOCK_PATH


def _load_result_artifact(path) -> dict | None:
    """只读加载结果工件 JSON;缺文件/坏 JSON/顶层非对象一律返回 None。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _load_manual_recovery_result() -> dict | None:
    """只读加载手动恢复结果工件(scripts --login-and-recover 写入)。"""
    return _load_result_artifact(_CNNC_RECOVERY_RESULT_PATH)


def _load_curl_refresh_result() -> dict | None:
    """只读加载 cURL 刷新结果工件(scripts --refresh-curl 写入)。"""
    return _load_result_artifact(_CURL_REFRESH_RESULT_PATH)


def _load_auth_curl_guard() -> dict | None:
    """Read the persisted daily-cURL-guard business status (explicit, typed).

    The runtime writes ``<run_dir>/auth_curl_guard.json`` (status, needs_attention,
    checked_at) before tick/finalize/closeout.  Read-only; absent/corrupt -> None.
    """
    try:
        artifact = runtime_paths(_today()).run_dir / "auth_curl_guard.json"
        if not artifact.is_file():
            return None
        loaded = json.loads(artifact.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _get_login_coordinator():
    from app.services.cnnc_login_launcher import default_login_coordinator

    return default_login_coordinator()


def _get_login_reminder_coordinator():
    from app.services.cnnc_login_reminder import LoginReminderCoordinator

    return LoginReminderCoordinator()


def _login_sync_evidence(binding) -> bool:
    """Strictly verify one published manual-login sync against its full task."""
    from scripts.cnnc_auth_core import CnncAuthProvider, credential_version
    from scripts.cnnc_auth_refresh import _verify_curl_sync
    from collections.abc import Mapping

    try:
        if not isinstance(binding, Mapping):
            return False
        attempt_id = binding.get("attempt_id")
        generation = binding.get("generation")
        scope_key = binding.get("scope_key")
        expected_version = binding.get("published_version")
        if (
            not isinstance(attempt_id, str)
            or not attempt_id.strip()
            or isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
            or not isinstance(scope_key, str)
            or not scope_key.strip()
            or not isinstance(expected_version, str)
            or not expected_version.strip()
        ):
            return False
        expected_task = {
            "attempt_id": attempt_id,
            "generation": generation,
            "scope_key": scope_key,
        }
        provider = CnncAuthProvider()
        with provider._locked(wait_seconds=1):
            state = provider._require_readable_state()
            if credential_version(state) != expected_version:
                return False
            token = str(state.get("access_token") or "")
            if not token:
                return False
            expected_digests = provider.curl_sync_digests_for_publish(
                token,
                expected_state_version=expected_version,
                task=expected_task,
            )
            expected_paths = {str(Path(path)) for path in provider.curl_files}
            if (
                not isinstance(expected_digests, Mapping)
                or not expected_digests
                or not expected_paths
                or set(expected_digests) != expected_paths
            ):
                return False
            synced, failed = _verify_curl_sync(
                token,
                provider.curl_files,
                expected_digests=expected_digests,
            )
            return bool(synced) and not failed
    except Exception:
        return False


def _cnnc_current_credential_version() -> str:
    try:
        from scripts.cnnc_auth_core import CnncAuthProvider

        return CnncAuthProvider().current_credential_version()
    except Exception:  # noqa: BLE001 - unknown version can only fail closed at write
        return "unreadable"


def _login_response(result: dict, *, status_code: int = 202) -> JSONResponse:
    task = result.get("task") or {}
    body = dict(result)
    body.update(
        {
            "started": bool(task) and task.get("state") in {
                "STARTING", "WAITING_USER", "VERIFYING", "COMMITTING",
            } and not result.get("needs_reconcile"),
            "attempt_id": task.get("attempt_id"),
            "generation": task.get("generation"),
            "login_state": task.get("state"),
            "job": task,
        }
    )
    return JSONResponse(body, status_code=status_code, headers=_NO_STORE)


@router.get("/api/cnnc-auth/status")
def dashboard_cnnc_auth_status() -> JSONResponse:
    """CNNC 认证只读状态;get_status 纯本地读(state/cURL 文件),无网络副作用。"""
    from scripts.cnnc_auth_core import CnncAuthProvider
    try:
        provider = CnncAuthProvider()
        payload = provider.get_status()
        evidence_reader = getattr(provider, "get_auth_evidence", None)
        if callable(evidence_reader):
            payload["auth_evidence"] = evidence_reader()
    except Exception as exc:  # 读取失败只降级本面板,不暴露堆栈
        raise HTTPException(status_code=503, detail={
            "error_code": "CNNC_AUTH_STATUS_READ_FAILED",
            "message": "CNNC 认证状态读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    recovery = _load_manual_recovery_result()
    if recovery is not None:
        payload["last_manual_recovery"] = recovery
    curl_refresh = _load_curl_refresh_result()
    if curl_refresh is not None:
        payload["last_curl_refresh"] = curl_refresh
    payload["daily_curl_guard"] = _load_auth_curl_guard()
    try:
        payload["login_task"] = _get_login_coordinator().read_view()
    except Exception:  # noqa: BLE001 - status remains read-only and fail-closed
        payload["login_task"] = {
            "available": False,
            "corrupted": True,
            "error_code": "COORDINATOR_STATE_CORRUPT",
            "task": None,
        }
    try:
        payload["login_reminder"] = _get_login_reminder_coordinator().read_view()
    except Exception:  # noqa: BLE001 - read-only UI display remains fail-closed
        payload["login_reminder"] = {
            "available": False, "corrupted": True,
            "error_code": "REMINDER_STATE_CORRUPT", "episode": None,
        }
    return JSONResponse(payload, headers=_NO_STORE)


@router.post("/api/cnnc-auth/login")
def dashboard_cnnc_auth_login(
    request: Request, body: _LoginStartBody | None = None
) -> JSONResponse:
    """Single click entry: attach/foreground the current task or reserve one.

    No process-wide 60-second throttle exists.  A fresh task is launched only
    after its random attempt/generation/lease is durably reserved.
    """

    _guard_operator_action(request, "cnnc-auth-login")
    from app.services.daily_audit_store import ProcessLock
    from scripts.cnnc_auth_refresh import LOGIN_RECOVERY_LOCK_PATH
    lock_info = ProcessLock.inspect(LOGIN_RECOVERY_LOCK_PATH)
    if lock_info["active"]:
        # 持有者语义区分文案（owner metadata command 可读回）:cURL 刷新持有
        # → 维护提示;login-and-recover/其他 → 原登录窗口提示。error_code
        # 保持 CNNC_LOGIN_ALREADY_RUNNING 兼容（既有前端/测试不破）。
        busy_text = (
            "CNNC 认证维护正在进行（cURL 刷新），请先完成当前操作"
            if str(lock_info.get("command") or "") == "curl-refresh"
            else "重新登录流程已经在进行中，请完成当前登录窗口"
        )
        return JSONResponse(
            {"error": busy_text,
             "error_code": "CNNC_LOGIN_ALREADY_RUNNING",
             "status_name": "CNNC_LOGIN_ALREADY_RUNNING",
             "started": False},
            status_code=409, headers=_NO_STORE)
    from app.services.cnnc_login_coordinator import (
        CoordinatorCorrupted, CoordinatorUnavailable, LoginCoordinatorError,
    )
    try:
        coordinator = _get_login_coordinator()
        reconciled = coordinator.reconcile_before_manual_login(_login_sync_evidence)
        if reconciled:
            return _login_response({**reconciled, "note": "已核实上次登录同步完成，无需重新打开窗口"}, status_code=200)
        result = coordinator.start_or_attach(
            origin="dashboard",
            idempotency_key=(body.idempotency_key if body is not None else None),
            credential_version_at_start=_cnnc_current_credential_version(),
        )
    except CoordinatorCorrupted as exc:
        return JSONResponse(
            {"started": False, "error_code": exc.code,
             "error": "登录任务状态不可读；未启动新任务，请先核对协调者状态"},
            status_code=503, headers=_NO_STORE)
    except (CoordinatorUnavailable, LoginCoordinatorError) as exc:
        if getattr(exc, "code", "") == "LAUNCH_FAILED":
            return JSONResponse(
                {"started": False, "error_code": "CNNC_LOGIN_LAUNCH_FAILED",
                 "error": "登录浏览器启动失败，请稍后重试"},
                status_code=500, headers=_NO_STORE)
        return JSONResponse(
            {"started": False, "error_code": getattr(exc, "code", "LOGIN_COORDINATOR_UNAVAILABLE"),
             "error": "登录协调器暂时不可用，请稍后重试"},
            status_code=503, headers=_NO_STORE)
    task = result.get("task") or {}
    if result.get("needs_reconcile"):
        return _login_response(
            {"error_code": "LOGIN_RECONCILE_REQUIRED",
             "error": result.get("message") or "上次登录结果待核对，不能自动启动新任务",
             **result},
            status_code=409,
        )
    result.setdefault(
        "note",
        "已请求前置当前登录窗口，等待窗口确认" if result.get("foreground_requested")
        else ("登录窗口会保持打开；请在独立窗口人工完成登录" if task else "当前无登录任务"),
    )
    return _login_response(result, status_code=202)


@router.post("/api/cnnc-auth/login/restart")
def dashboard_cnnc_auth_login_restart(
    request: Request, body: _LoginRestartBody
) -> JSONResponse:
    _guard_operator_action(request, "cnnc-auth-login-restart")
    from app.services.cnnc_login_coordinator import (
        CoordinatorCorrupted, CoordinatorUnavailable, IdempotencyConflict,
        LoginCoordinatorError, RestartForbidden, StaleLoginTask,
    )
    try:
        result = _get_login_coordinator().restart(
            attempt_id=body.attempt_id,
            generation=body.generation,
            idempotency_key=body.idempotency_key,
            origin="dashboard-restart",
            credential_version_at_start=_cnnc_current_credential_version(),
        )
    except RestartForbidden as exc:
        return JSONResponse(
            {"started": False, "error_code": exc.code, "error": str(exc),
             "task": _get_login_coordinator().read_view().get("task")},
            status_code=409, headers=_NO_STORE)
    except (StaleLoginTask, IdempotencyConflict) as exc:
        return JSONResponse(
            {"started": False, "error_code": exc.code, "error": str(exc)},
            status_code=409, headers=_NO_STORE)
    except CoordinatorCorrupted as exc:
        return JSONResponse(
            {"started": False, "error_code": exc.code, "error": str(exc)},
            status_code=503, headers=_NO_STORE)
    except (CoordinatorUnavailable, LoginCoordinatorError) as exc:
        return JSONResponse(
            {"started": False, "error_code": getattr(exc, "code", "LOGIN_COORDINATOR_UNAVAILABLE"),
             "error": "登录重开暂时不可用"},
            status_code=500 if getattr(exc, "code", "") == "LAUNCH_FAILED" else 503,
            headers=_NO_STORE,
        )
    if result.get("restart_pending"):
        result.setdefault(
            "note", "已请求取消旧登录窗口；收到释放确认后请用同一幂等键再次确认重开"
        )
    return _login_response(result, status_code=202)


@router.post("/api/cnnc-auth/login/foreground")
def dashboard_cnnc_auth_login_foreground(
    request: Request, body: _LoginTargetBody
) -> JSONResponse:
    _guard_operator_action(request, "cnnc-auth-login-foreground")
    try:
        result = _get_login_coordinator().request_foreground(
            body.attempt_id, body.generation
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"foreground_requested": False, "error_code": "LOGIN_COORDINATOR_UNAVAILABLE",
             "type": type(exc).__name__},
            status_code=503, headers=_NO_STORE)
    if not result.get("foreground_requested"):
        return JSONResponse(
            {"foreground_requested": False, "error_code": "STALE_LOGIN_TASK",
             "error": "该登录任务已结束或已不是当前代际"},
            status_code=409, headers=_NO_STORE)
    return _login_response(result, status_code=202)


@router.post("/api/cnnc-auth/refresh-curl")
def dashboard_cnnc_auth_refresh_curl(request: Request) -> JSONResponse:
    """手动强制刷新认证并同步 cURL（detached 拉起 --refresh-curl）。

    载荷为 scripts/cnnc_auth_refresh.py --refresh-curl:force 刷新 + 严格
    cURL 后置核验 + 结果工件（status 路由透传 last_curl_refresh）。守卫
    齐备 + 认证维护锁先检互斥（与 login 双向,零 Popen 拒绝,检查优先于
    节流）+ 60 秒独立进程内节流;结构性无任何 closeout/finalized 状态
    检查——手工刷新不受收口限制。本端点只负责 detached 拉起并立即返回。
    """
    _guard_operator_action(request, "cnnc-auth-refresh-curl")
    # 跨进程 single-flight:认证维护锁被任何持有者（login-and-recover/
    # curl-refresh）占用时直接 409,绝不叠加第二个认证维护进程。
    from app.services.daily_audit_store import ProcessLock
    if ProcessLock.inspect(_AUTH_MAINTENANCE_LOCK_PATH)["active"]:
        return JSONResponse(
            {"error": "CNNC 认证维护正在进行，请先完成当前操作",
             "error_code": "AUTH_MAINTENANCE_BUSY",
             "status_name": "AUTH_MAINTENANCE_BUSY"},
            status_code=409, headers=_NO_STORE)
    global _cnnc_curl_refresh_launched_at
    now = time.monotonic()
    if _cnnc_curl_refresh_launched_at is not None and \
            now - _cnnc_curl_refresh_launched_at < _CNNC_LOGIN_THROTTLE_SECONDS:
        return JSONResponse(
            {"error": "cURL 刷新已在启动中（60 秒内），请稍候"}, status_code=429,
            headers=_NO_STORE)
    popen_kwargs: dict = {}
    if os.name == "nt":  # Windows:脱离本服务进程,不随 dashboard 重启被杀
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        subprocess.Popen(
            [sys.executable, str(_ROOT_DIR / "scripts" / "cnnc_auth_refresh.py"),
             "--refresh-curl"],
            cwd=str(_ROOT_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **popen_kwargs)
    except OSError as exc:  # FileNotFoundError 等:简讯返回,不暴露堆栈
        raise HTTPException(status_code=500, detail={
            "error_code": "CNNC_CURL_REFRESH_LAUNCH_FAILED",
            "message": "cURL 刷新启动失败,请稍后重试"}) from exc
    _cnnc_curl_refresh_launched_at = now
    return JSONResponse(
        {"started": True,
         "note": "正在强制刷新认证并同步 cURL，完成后此处显示结果"},
        status_code=202, headers=_NO_STORE)


@router.post("/api/cnnc-auth/import-token")
def dashboard_cnnc_auth_import_token(
    request: Request, body: _ImportTokenBody
) -> JSONResponse:
    """从用户当前已登录浏览器手动导入 token（不新登录、不弹新窗口）。

    用户在中核门户页 F12 Console 复制 ``document.cookie`` 里的 ``token``，
    粘贴到 Dashboard；本端点只读验证后发布认证并同步 cURL。token 绝不回显、
    不写日志。
    """
    _guard_operator_action(
        request, "cnnc-auth-import-token",
        extra_allowed_origins=_TOKEN_IMPORT_EXTENSION_ORIGINS)
    token = str(body.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail={
            "error_code": "CNNC_TOKEN_EMPTY",
            "message": "请粘贴当前浏览器里的 token"})
    if len(token) > 512:
        raise HTTPException(status_code=400, detail={
            "error_code": "CNNC_TOKEN_INVALID",
            "message": "token 过长，请确认粘贴的是当前门户 token"})
    from app.services.daily_audit_store import ProcessLock
    if ProcessLock.inspect(_AUTH_MAINTENANCE_LOCK_PATH)["active"]:
        return JSONResponse(
            {"error": "CNNC 认证维护正在进行，请先完成当前操作",
             "error_code": "AUTH_MAINTENANCE_BUSY",
             "status_name": "AUTH_MAINTENANCE_BUSY"},
            status_code=409, headers=_NO_STORE)
    from scripts.cnnc_auth_core import (
        CnncAuthError, CnncAuthProvider, CnncAuthStatus, classify_auth_status,
        is_access_token,
    )
    if not is_access_token(token):
        raise HTTPException(status_code=400, detail={
            "error_code": "CNNC_TOKEN_INVALID",
            "message": "token 形态不合法，请确认复制的是当前门户的 token"})
    provider = CnncAuthProvider()
    try:
        provider.publish_manual_token(token, source="browser-import")
    except CnncAuthError as exc:
        if exc.status == CnncAuthStatus.CURL_SYNC_FAILED:
            # Token verified + state published; only cURL is stale.  This is a
            # partial success, NOT a "token 只读验证失败", and it resumes the
            # normal flow (the operator only needs to补齐 cURL).
            return JSONResponse(
                {"imported": True,
                 "partial": True,
                 "curl_sync_status": "CURL_SYNC_FAILED",
                 "note": "Token 已导入并生效；cURL 未全部同步，请点击“刷新 cURL”补齐，无需重新登录"},
                headers=_NO_STORE)
        if classify_auth_status(exc.status).transient:
            # AUTH-03：state 写入/刷新锁等本地基础设施瞬时故障不是 token
            # 验证失败；保持原有 503 "暂时不可用"语义（旧版裸 OSError 走
            # 通用 except → 503），不得误导操作员去重新登录。
            # AUTH-07：复用唯一权威分类（含 WAF 412/浏览器基础设施等），
            # 不在 dashboard 手写状态集合。
            raise HTTPException(status_code=503, detail={
                "error_code": "CNNC_TOKEN_IMPORT_UNAVAILABLE",
                "message": "认证状态写入/刷新暂时不可用，请稍后重试",
                "type": exc.status}) from exc
        # 只报受控文案，绝不把 token 或底层细节回显到页面/日志。
        raise HTTPException(status_code=400, detail={
            "error_code": "CNNC_TOKEN_IMPORT_FAILED",
            "message": "token 只读验证失败；请确认它仍有效且来自当前已登录门户"}) from exc
    except Exception as exc:  # noqa: BLE001 — 读取/写入异常只降级本端点
        raise HTTPException(status_code=503, detail={
            "error_code": "CNNC_TOKEN_IMPORT_UNAVAILABLE",
            "message": "认证导入暂时不可用，请稍后重试",
            "type": type(exc).__name__}) from exc
    return JSONResponse(
        {"imported": True,
         "partial": False,
         "curl_sync_status": getattr(provider, "last_curl_sync_status", "") or "OK",
         "note": "已导入当前浏览器登录态；cURL 已同步，无需新登录"},
        headers=_NO_STORE)


# ======================================================================
# 生产运行版本(Production Deployment Identity):只读部署身份投影
# ======================================================================

@router.get("/api/production-identity")
def dashboard_production_identity(request: Request) -> JSONResponse:
    """生产运行版本只读投影:进程启动身份/本地 git/GitHub 生产分支 HEAD/
    计划任务注册状态四路证据 + comparison 结论。

    纯 GET 只读;不接受任何查询参数;service.snapshot() 契约永不抛,
    此处仍兜底 503(不暴露堆栈)。绝不触发任何 git/调度器/网络写操作。
    """
    if request.query_params:
        unknown = sorted(request.query_params.keys())
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(unknown)
                       + ";本接口不接受任何查询参数"})
    try:
        payload = get_production_identity_service().snapshot()
    except Exception as exc:  # 契约兜底:snapshot 永不抛,仍防御 503
        raise HTTPException(status_code=503, detail={
            "error_code": "PRODUCTION_IDENTITY_READ_FAILED",
            "message": "生产运行版本读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    return JSONResponse(payload, headers=_NO_STORE)


# 进程启动即捕获 startup 身份:uvicorn 导入 app.main 的此刻创建单例。
# 若懒创建到首次请求才初始化,startup SHA 会捕获于首访时刻而非进程启动,
# 从而掩盖“代码已更新但进程没重启”(git pull 后未重启的真实场景)。
get_production_identity_service()


@router.get("/api/actions")
def dashboard_actions_list(date: str = Query(default=None)) -> JSONResponse:
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    runner = get_action_runner()
    running = [{"action_id": h.action_id, "action_type": h.action_type,
                "status": h.status, "target": h.target, "started_at": h.started_at,
                "business_date": h.business_date}
               for h in runner.list_recent(20) if h.status == "RUNNING"]
    try:
        recent = read_operator_actions(runtime_paths(business_date).run_dir, limit=20)
    except Exception:
        recent = []
    # 顶层 business_date:前端 closeout RUNNING 匹配的服务端权威日期
    # (bootstrap 失败时 operator-context 的 businessDate 为空,靠它兜底)。
    return JSONResponse({"running": running, "recent": recent,
                         "business_date": business_date}, headers=_NO_STORE)


@router.get("/api/actions/{action_id}")
def dashboard_action_status(action_id: str) -> JSONResponse:
    handle = get_action_runner().get(action_id)
    if handle is not None:
        return JSONResponse(
            {"action_id": handle.action_id, "action_type": handle.action_type,
             "status": handle.status, "outcome": handle.outcome,
             "started_at": handle.started_at},
            headers=_NO_STORE)
    durable = get_action_runner().durable_status(
        action_id, runtime_paths(_today()).run_dir)
    if durable is not None:
        return JSONResponse(durable, headers=_NO_STORE)
    raise HTTPException(status_code=404, detail={
        "error_code": "ACTION_NOT_FOUND", "message": "未找到该操作记录"})


# ======================================================================
# Issue #13(2026-09-14):客户链接预爬页 + 只读投影 API + 受控手动重爬。
# 薄适配层铁律:本文件无 SQL、无状态解释——只做参数白名单校验、委托
# app.services.prewarm_dashboard_projection(只读投影)/
# app.services.prewarm_manual_recrawl(受控单 URL 重爬)与错误码映射。
# ======================================================================

_PREWARM_PAGE_ASSETS = ("shell.css", "prewarm.css", "prewarm.js")
# links 列表查询参数白名单:date + 分页 + 过滤;其余一律 400。
_PREWARM_LINK_ALLOWED_PARAMS = frozenset({
    "date", "page", "page_size", "mall", "status", "source",
    "missing_title", "unverified_sku", "unresolved_sku", "failure", "cache_miss",
})
# 布尔型过滤参数只接受 "1"/"true"(大小写不敏感),其余 400 BAD_FILTER_PARAM。
_PREWARM_BOOL_FILTER_PARAMS = frozenset({
    "missing_title", "unverified_sku", "unresolved_sku", "failure", "cache_miss",
})
# page_size 上限单源:直接引用投影层的 PAGE_SIZE_MAX(不再本地复制 200)。


class _PrewarmRecrawlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: str | None = None
    expected_original_url: str | None = None
    expected_status: str | None = None


def _prewarm_page_html() -> str:
    """prewarm.html + 静态资源 mtime 版本注入(与 _dashboard_index_html 同法)。"""
    html = (_STATIC_DIR / "prewarm.html").read_text(encoding="utf-8")
    for name in _PREWARM_PAGE_ASSETS:
        version = _asset_version(_STATIC_DIR / name)
        html = html.replace(f"/dashboard/static/{name}", f"/dashboard/static/{name}?v={version}")
    return html


@router.get("/prewarm", include_in_schema=True)
def prewarm_page() -> HTMLResponse:
    return HTMLResponse(_prewarm_page_html(), headers={"Cache-Control": "no-cache"})


@router.get("/api/prewarm/summary")
def prewarm_summary(request: Request, date: str = Query(default=None)) -> Response:
    """预爬 KPI 只读摘要:降级负载是投影层的正常 200 返回,只有意外异常才 503。"""
    unknown = set(request.query_params.keys()) - {"date"}
    if unknown:
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(sorted(unknown))
                       + ";本接口只接受 date(YYYY-MM-DD)"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE", "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    try:
        payload = build_prewarm_dashboard_summary(business_date)
    except Exception as exc:  # 只读投影失败统一降级,不暴露堆栈
        raise HTTPException(status_code=503, detail={
            "error_code": "PREWARM_SUMMARY_READ_FAILED", "message": "预爬状态读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/api/prewarm/links")
def prewarm_links(
    request: Request,
    date: str = Query(default=None),
    page: str = Query(default=None),
    page_size: str = Query(default=None),
    mall: str = Query(default=None),
    status: str = Query(default=None),
    source: str = Query(default=None),
    missing_title: str = Query(default=None),
    unverified_sku: str = Query(default=None),
    unresolved_sku: str = Query(default=None),
    failure: str = Query(default=None),
    cache_miss: str = Query(default=None),
) -> Response:
    """预爬链接分页列表(服务端过滤);分页/过滤全部在投影层完成,此处只校验。"""
    unknown = set(request.query_params.keys()) - _PREWARM_LINK_ALLOWED_PARAMS
    if unknown:
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(sorted(unknown))
                       + ";本接口只接受 date/page/page_size 与过滤参数"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE", "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    page_value = 1
    if page is not None:
        try:
            page_value = int(page)
        except ValueError:
            raise HTTPException(status_code=400, detail={
                "error_code": "BAD_PAGE_PARAM", "message": "page 必须为 ≥1 的整数"})
        if page_value < 1:
            raise HTTPException(status_code=400, detail={
                "error_code": "BAD_PAGE_PARAM", "message": "page 必须为 ≥1 的整数"})
    page_size_value = 50
    if page_size is not None:
        try:
            page_size_value = int(page_size)
        except ValueError:
            raise HTTPException(status_code=400, detail={
                "error_code": "BAD_PAGE_SIZE_PARAM", "message": "page_size 必须为 1..200 的整数"})
        if not 1 <= page_size_value <= PAGE_SIZE_MAX:
            raise HTTPException(status_code=400, detail={
                "error_code": "BAD_PAGE_SIZE_PARAM", "message": "page_size 必须为 1..200 的整数"})
    filters: dict = {}
    for key, value in (("mall", mall), ("status", status), ("source", source)):
        if value is not None and value.strip():
            filters[key] = value.strip()
    for key, value in (("missing_title", missing_title),
                       ("unverified_sku", unverified_sku),
                       ("unresolved_sku", unresolved_sku),
                       ("failure", failure), ("cache_miss", cache_miss)):
        if value is None:
            continue
        lowered = value.strip().lower()
        if lowered not in ("1", "true"):
            raise HTTPException(status_code=400, detail={
                "error_code": "BAD_FILTER_PARAM",
                "message": key + " 仅接受 1 或 true"})
        filters[key] = True
    try:
        payload = list_prewarm_links(
            business_date, page=page_value, page_size=page_size_value, filters=filters)
    except Exception as exc:  # 只读投影失败统一降级,不暴露堆栈
        raise HTTPException(status_code=503, detail={
            "error_code": "PREWARM_LINKS_READ_FAILED", "message": "预爬链接读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/api/prewarm/links/{candidate_id}")
def prewarm_link_detail(
    request: Request, candidate_id: int, date: str = Query(default=None)
) -> Response:
    unknown = set(request.query_params.keys()) - {"date"}
    if unknown:
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(sorted(unknown))
                       + ";本接口只接受 date(YYYY-MM-DD)"})
    business_date = date or _today()
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE", "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    try:
        payload = get_prewarm_link_detail(business_date, int(candidate_id))
    except Exception as exc:  # 只读投影失败统一降级,不暴露堆栈
        raise HTTPException(status_code=503, detail={
            "error_code": "PREWARM_LINK_READ_FAILED", "message": "预爬链接读取失败,请稍后重试",
            "type": type(exc).__name__}) from exc
    if payload is None:
        raise HTTPException(status_code=404, detail={
            "error_code": "PREWARM_LINK_NOT_FOUND",
            "message": f"业务日期 {business_date} 下不存在候选 {candidate_id}"})
    return JSONResponse(payload, headers=_NO_STORE)


@router.post("/api/prewarm/links/{candidate_id}/recrawl")
def prewarm_link_recrawl(
    request: Request, candidate_id: int, body: _PrewarmRecrawlBody | None = None
) -> JSONResponse:
    _guard_operator_action(request, "prewarm-recrawl")
    business_date = _resolve_action_body_date(body.business_date if body is not None else None)
    if not _valid_business_date(business_date):
        raise HTTPException(status_code=400, detail={
            "error_code": "BAD_BUSINESS_DATE",
            "message": "business_date 必须为合法的 YYYY-MM-DD 日历日期"})
    try:
        handle = get_manual_recrawl_runner().start(
            business_date,
            candidate_id=int(candidate_id),
            expected_original_url=body.expected_original_url if body is not None else None,
            expected_status=body.expected_status if body is not None else None,
        )
    except ManualRecrawlError as exc:
        status_by_code = {
            "CANDIDATE_NOT_FOUND": 404,
            "STALE_PREWARM_LINK": 409,
            "ACTION_IN_FLIGHT": 409,
            "RECRAWL_NOT_SUPPORTED": 400,
            "STATE_DB_MISSING": 409,
        }
        detail: dict = {"error_code": exc.code, "message": str(exc)}
        if exc.code == "ACTION_IN_FLIGHT":
            detail["existing_action_id"] = exc.existing_action_id
        raise HTTPException(
            status_code=status_by_code.get(exc.code, 500), detail=detail) from exc
    return JSONResponse(
        {"action_id": handle["action_id"], "status": handle["status"],
         "route": handle["route"], "mall": handle["mall"],
         "poll": f"/dashboard/api/prewarm/recrawl-actions/{handle['action_id']}"},
        status_code=202, headers=_NO_STORE)


@router.get("/api/prewarm/recrawl-actions/{action_id}")
def prewarm_recrawl_action_status(request: Request, action_id: str) -> JSONResponse:
    if request.query_params:
        unknown = sorted(request.query_params.keys())
        raise HTTPException(status_code=400, detail={
            "error_code": "UNKNOWN_QUERY_PARAM",
            "message": "不支持的查询参数:" + ",".join(unknown)
                       + ";本接口不接受任何查询参数"})
    handle = get_manual_recrawl_runner().get(action_id)
    if handle is None:
        raise HTTPException(status_code=404, detail={
            "error_code": "ACTION_NOT_FOUND", "message": "未找到该操作记录"})
    return JSONResponse(handle, headers=_NO_STORE)
