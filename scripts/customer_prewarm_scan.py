"""CLI for the Issue #9 customer prewarm scan: one bounded, read-only pass.

The scanner is a sidecar of STEP_1: it never discovers new business work,
never creates a remote task, and never writes the STEP_1 state database.
Every minute it runs phases A-D (daily sync, catch-up intake, detail scan,
candidate refresh) against the shared crawl cache under a wall-clock budget.
Overlap is prevented by a non-blocking process lock; a second instance prints
``SKIPPED_ALREADY_RUNNING`` and exits 0.

``--dry-run`` models the real deployment inside a sandbox: the production
shared cache is snapshotted read-only (SQLite URI ``mode=ro`` + backup API)
into ``<sandbox_root>/shared_crawl_cache.sqlite3``, and the scan then really
records into that sandbox copy — the production cache is never written.
``--cache-path`` in dry-run therefore selects the read-only SOURCE cache to
snapshot, not the write target.

``--backfill-history N`` runs ONLY the historical backfill: past N calendar
days (ending at ``--business-date`` inclusive) per-day state DBs are mirrored
into the shared cache idempotently; scan phases A-D do not run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.customer_prewarm_discovery import (
    backfill_daily_history,
    run_prewarm_scan,
    snapshot_cache_readonly,
)
from app.services.customer_prewarm_auth_pause import (
    PauseOutcome,
    PrewarmAuthPause,
    parse_pause_timestamp,
    safe_pause_event_at,
)
from app.services.customer_prewarm_store import CustomerPrewarmStore
from app.services.cnnc_saas_snapshot_adapter import CnncSaasSnapshotAdapter
from app.services.daily_audit_store import LeaseUnavailable, ProcessLock
from app.services.incremental_audit_runtime import (
    DEFAULT_RUNTIME_ROOT,
    PROJECT_DATA_ROOT,
    _apply_cnnc_at,
    business_date_in_shanghai,
    runtime_paths,
    shared_cnnc_provider,
)
from app.services.shared_crawl_cache import SharedCrawlCache
from scripts.audit_saas_excel_file import call_detail_api
from scripts.auth_manager import AuthManager, _payload_is_auth_failure
from scripts.cnnc_auth_core import (
    HEALTHY_AUTH_STATUSES,
    CnncAuthError,
    classify_auth_status,
    is_access_token,
    requires_manual_login,
)
from scripts.curl_utils import load_curl_command
from scripts.zhaoshang_mall_mapping import load_zhaoshang_mall_mappings


DETAIL_LOCK_NAME = "detail.lock"
PREWARM_STORE_NAME = "customer_prewarm.sqlite3"
PREWARM_LOCK_NAME = "customer_prewarm.lock"
SHARED_CACHE_NAME = "shared_crawl_cache.sqlite3"
RECOVERY_SAAS_CURL_NAME = "latest_saas_sameAudit_queryAll.curl"
RECOVERY_CUSTOMER_CURL_NAME = "latest_cnnc_query.curl"
DEFAULT_BUDGET_SECONDS = 50.0
DEFAULT_MAX_DOCUMENTS = 10
DEFAULT_DETAIL_TIMEOUT_SECONDS = 30.0
DEFAULT_RECOVERY_INTERVAL_SECONDS = 300.0


def _disabled_detail_fetch(_document_id: str, _four_category_id: str) -> dict[str, object]:
    """Stand-in fetcher used when detail scanning is disabled.

    Phase C is skipped by passing ``max_documents=0`` so no pending document
    consumes an attempt; this fetcher exists only as a never-called fallback.
    """
    return {"ok": False, "payload": None, "error": "detail disabled"}


def _build_detail_fetcher(
    template: dict,
    *,
    detail_lock_path: Path,
    detail_timeout: float,
    provider: object,
    auth_pause: PrewarmAuthPause,
    business_date: str = "",
):
    """Read-only detail fetcher mirroring the runtime ``_detail_worker`` auth.

    Per call it takes the global detail lock with a short bounded wait (the
    runtime detail worker owns it while ticking). Unattended prewarm never
    refreshes CNNC authentication or starts a browser.

    A genuine authentication rejection (HTTP 401 / rspCode 3333 or a manual-login
    provider status) arms the **durable** prewarm latch (with the auth-state
    failure time + credential version), not just the in-process ``defer`` flag:
    a plain 401 must survive process exit.  Transient provider failures
    (``AUTH_RETRY_FAILED`` / deadline / browser infrastructure) stop only the
    current pass via ``defer`` and never write the durable latch.
    """
    template_config = dict(template)

    def detail_fetch(document_id: str, four_category_id: str) -> dict[str, object]:
        if auth_pause.active(business_date):
            raise RuntimeError("CNNC auth paused; detail scan deferred")
        deadline = time.monotonic() + detail_timeout
        lock = ProcessLock(detail_lock_path)
        while True:
            try:
                lock.acquire()
                break
            except LeaseUnavailable:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": False, "payload": None, "error": "detail lock busy"}
                time.sleep(min(0.05, remaining))
        try:
            config = dict(template_config)
            if auth_pause.active(business_date):
                raise RuntimeError("CNNC auth paused; detail scan deferred")
            current_at = None
            if provider is not None:
                try:
                    current_at = provider.get_access_token(allow_bootstrap=False)
                except CnncAuthError as exc:
                    auth_pause.defer()
                    if _should_arm_durable_pause(provider, str(exc.status)):
                        _arm_pause_from_auth_state(
                            auth_pause, "auth_rejected", business_date
                        )
                    raise
                _apply_cnnc_at(config, current_at)
            response = call_detail_api(
                config,
                document_id,
                four_category_id,
                timeout=detail_timeout,
            )
            payload = response.get("payload")
            auth_rejected = response.get("http_status") == 401 or (
                isinstance(payload, dict) and _payload_is_auth_failure(payload)
            )
            if auth_rejected:
                auth_pause.defer()
                # A real 401 / rspCode=3333 is direct manual-login evidence.  It
                # is not persisted to state, so fence the pause with this
                # rejection time rather than a stale state failure timestamp.
                _arm_pause_from_auth_state(
                    auth_pause,
                    "auth_rejected",
                    business_date,
                    event_at=datetime.now(UTC).isoformat(),
                )
        finally:
            lock.release()
        return {
            "ok": bool(response.get("ok")) and not auth_rejected,
            "payload": response.get("payload"),
            "error": "CNNC authentication rejected" if auth_rejected else response.get("error"),
        }

    return detail_fetch


def _build_customer_recovery_fetch(
    detail_timeout: float, auth_pause: PrewarmAuthPause, business_date: str = ""
):
    """Phase B2 customer-side-only recovery fetch, or None when not wired.

    Both snapshot curl templates must exist under the project data root; a
    missing template set degrades to running WITHOUT recovery (one WARNING,
    same pattern as the unreadable detail template), so the scan itself never
    fails on it.  The adapter is constructed lazily on the first fetch so a
    pass that never reaches Phase B2 pays no auth/provider setup cost, and the
    heavy SaaS query side of ``fetch`` is never repeated per minute
    (``fetch_customer_documents`` reads the customer side only).
    """
    saas_curl = PROJECT_DATA_ROOT / RECOVERY_SAAS_CURL_NAME
    customer_curl = PROJECT_DATA_ROOT / RECOVERY_CUSTOMER_CURL_NAME
    if not (saas_curl.is_file() and customer_curl.is_file()):
        print(
            "WARNING customer recovery curl templates missing "
            f"({saas_curl.name}, {customer_curl.name}); "
            "running without customer-side recovery"
        )
        return None
    adapter: list[CnncSaasSnapshotAdapter] = []

    def customer_recovery_fetch():
        if auth_pause.active(business_date):
            raise RuntimeError("CNNC auth paused; customer recovery deferred")
        if not adapter:
            adapter.append(
                CnncSaasSnapshotAdapter(
                    saas_curl,
                    customer_curl,
                    auth_manager=AuthManager(),
                    cnnc_provider=shared_cnnc_provider(),
                    cnnc_allow_refresh=False,
                )
            )
        try:
            return adapter[0].fetch_customer_documents(
                max_elapsed_seconds=detail_timeout
            ).customer_rows
        except CnncAuthError as exc:
            auth_pause.defer()
            if _should_arm_durable_pause(
                shared_cnnc_provider(), str(exc.status)
            ):
                _arm_pause_from_auth_state(
                    auth_pause, "auth_rejected", business_date
                )
            raise

    return customer_recovery_fetch


def _auth_state_context(
    state: Mapping[str, object] | None = None,
) -> tuple[str, str]:
    """Best-effort (failure_event_at, credential_version) from the auth state.

    Only timestamps are read; no token/credential value is returned or logged.
    Callers that already parsed the state snapshot pass it in so the pause is
    fenced against the exact status they classified.
    """
    if state is None:
        try:
            provider = shared_cnnc_provider()
            state = _read_auth_state(provider)
            if not isinstance(state, dict):
                return "", ""
        except Exception:  # noqa: BLE001 — unreadable state is not manual evidence
            return "", ""
    event_at = str(state.get("last_failure_at") or state.get("last_attempt_at") or "")
    credential_version = str(
        state.get("obtained_at") or state.get("last_refresh_at") or ""
    )
    return event_at, credential_version


def _read_auth_state(provider: object) -> object:
    """Read the persisted auth state snapshot without returning any credential."""
    state_path = getattr(provider, "state_path", None)
    if state_path is None:
        raise AttributeError("provider has no state_path")
    return json.loads(Path(state_path).read_text(encoding="utf-8"))


def _persisted_auth_status(provider: object) -> str | None:
    """读取持久化认证状态（只用于 durable pause 分类，不返回任何凭证）。"""
    try:
        state = _read_auth_state(provider)
    except Exception:  # noqa: BLE001 — unreadable state is not manual evidence
        return None
    if not isinstance(state, dict):
        return None
    return _state_auth_status(state)


def _should_arm_durable_pause(provider: object, exception_status: str) -> bool:
    """只有持久化状态未反驳的人工登录证据才允许创建 durable pause。

    AUD-02：``get_access_token(allow_bootstrap=False)`` 的异常状态单独出现
    时不足以证明持久化认证已经需要人工登录。只有持久化状态可读且确认人工
    登录时才创建 durable 暂停；状态缺失/不可读或为瞬时/健康时只 defer 当前
    pass（不因文件异常放行业务，也不创建永久暂停）。
    """
    if not requires_manual_login(exception_status):
        return False
    persisted = _persisted_auth_status(provider)
    if persisted is None:
        return False
    return requires_manual_login(persisted)


def _arm_pause_from_auth_state(
    auth_pause: PrewarmAuthPause,
    reason: str,
    business_date: str = "",
    *,
    state: Mapping[str, object] | None = None,
    event_at: str | None = None,
) -> PauseOutcome:
    """Arm the durable latch for genuine manual-login evidence.

    返回 ``PauseOutcome``（ARMED / ALREADY_ACTIVE / REFUSED / FAILED）；缺失或
    损坏的时间戳使用安全 UTC 回退时间，绝不原样进入日志或暂停文件（AUD-05）。
    """
    context_event_at, credential_version = _auth_state_context(state)
    chosen_event_at = event_at if event_at is not None else context_event_at
    return auth_pause.arm(
        reason,
        event_at=safe_pause_event_at(chosen_event_at),
        credential_version=credential_version,
        business_date=business_date or auth_pause._business_date,
    )


def _state_auth_status(state: Mapping[str, object]) -> str:
    """Current auth status: ``last_status`` primary, ``failure_type`` fallback.

    ``_mark_verify_ok`` may set ``last_status=OK`` without clearing a stale
    ``failure_type``; a stale failure type must never override a non-empty
    current ``last_status``.
    """
    last_status = str(state.get("last_status") or "").strip()
    if last_status:
        return last_status
    return str(state.get("failure_type") or "").strip()


def _state_recovered_after_pause(
    state: Mapping[str, object], auth_pause: PrewarmAuthPause
) -> bool:
    """持久化状态是否已由晚于暂停事件的验证成功确认恢复（AUD-02 要求 6）。"""
    if _state_auth_status(state) not in HEALTHY_AUTH_STATUSES:
        return False
    if not is_access_token(state.get("access_token")):
        return False
    verified_at = parse_pause_timestamp(state.get("last_verify_at"))
    source_at = parse_pause_timestamp(auth_pause.source_event_at())
    return (
        verified_at is not None
        and source_at is not None
        and verified_at > source_at
    )


def _cnnc_auth_read_gate(auth_pause: PrewarmAuthPause, business_date: str = ""):
    """Gate CNNC remote prewarm reads by durable latch + shared status class.

    - Armed durable latch (or in-process defer): block.
    - Auth state missing / unreadable / invalid: defer this pass only and never
      write the durable latch; the next tick re-reads state and can auto-resume.
    - Manual-login status: arm the durable latch (fenced by the state's failure
      time + credential version + business date) and block.
    - Transient status: never arm the durable latch; allow the pass to re-check
      auth (a dead credential surfaces as a real 401/SSO in the fetchers).
    - Healthy / empty status: allow.
    """
    if auth_pause.active(business_date):
        if auth_pause.deferred or not auth_pause.durable_active(business_date):
            return True, None
        # 持久暂停已存在：只有持久化状态证明了更晚的成功验证才允许自动解除；
        # 损坏 payload/状态不可读仍 fail-closed（AUD-02 要求 6）。
        try:
            provider = shared_cnnc_provider()
            state = _read_auth_state(provider)
            if not isinstance(state, dict):
                raise ValueError("CNNC auth state is not an object")
        except Exception:  # noqa: BLE001 — damaged state must stay fail-closed
            return True, None
        if not _state_recovered_after_pause(state, auth_pause):
            return True, None
        try:
            auth_pause.resume(credential_version=_auth_state_context(state)[1])
        except OSError:
            return True, None
        return False, provider
    try:
        provider = shared_cnnc_provider()
        state = _read_auth_state(provider)
        if not isinstance(state, dict):
            raise ValueError("CNNC auth state is not an object")
    except FileNotFoundError:
        print(
            "WARNING CNNC auth state missing; remote prewarm reads deferred "
            "for this pass (no durable pause armed)"
        )
        auth_pause.defer()
        return True, None
    except Exception as exc:  # noqa: BLE001 — damaged state must stay fail-closed
        print(
            f"WARNING CNNC auth status unavailable ({type(exc).__name__}); "
            "remote prewarm reads deferred for this pass (no durable pause armed)"
        )
        auth_pause.defer()
        return True, None
    status_class = classify_auth_status(_state_auth_status(state))
    if status_class.requires_manual_login:
        outcome = _arm_pause_from_auth_state(
            auth_pause, "auth_rejected", business_date, state=state
        )
        if outcome is PauseOutcome.FAILED:
            # Latch write failed: fail closed for the current pass.
            auth_pause.defer()
            return True, None
        if outcome is PauseOutcome.REFUSED:
            # Resume/stale credential fence proves auth already recovered.
            return False, provider
        # ARMED / ALREADY_ACTIVE: durable latch blocks this pass and later ticks.
        return True, None
    # Transient failures stop only the tick that encountered them; the gate
    # lets later ticks re-check auth and auto-resume once it recovers.
    return False, provider


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Issue #9 customer prewarm scan: bounded read-only sidecar pass"
    )
    parser.add_argument(
        "--business-date",
        help="business date YYYY-MM-DD; defaults to today in Asia/Shanghai",
    )
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=DEFAULT_RUNTIME_ROOT,
        help="STEP_1 runtime root (state db, detail lock, prewarm store); "
        f"default: {DEFAULT_RUNTIME_ROOT}",
    )
    parser.add_argument(
        "--budget-seconds",
        type=float,
        default=DEFAULT_BUDGET_SECONDS,
        help="wall-clock budget for one pass; must stay below the 60s schedule "
        f"interval; default {DEFAULT_BUDGET_SECONDS:g}",
    )
    parser.add_argument(
        "--max-documents",
        type=int,
        default=DEFAULT_MAX_DOCUMENTS,
        help="upper bound of documents detailed this pass; "
        f"default {DEFAULT_MAX_DOCUMENTS}",
    )
    parser.add_argument(
        "--refresh-limit",
        type=int,
        default=None,
        help="optional bound on Phase D pending-candidate refreshes",
    )
    parser.add_argument(
        "--detail-timeout",
        type=float,
        default=DEFAULT_DETAIL_TIMEOUT_SECONDS,
        help=f"per-detail bounded wait including the global detail lock; default {DEFAULT_DETAIL_TIMEOUT_SECONDS:g}",
    )
    parser.add_argument(
        "--skip-detail",
        action="store_true",
        help="skip Phase C entirely: the pass uses max_documents=0 so no "
        "pending document consumes an attempt and no detail request is made",
    )
    parser.add_argument(
        "--customer-recovery-interval-seconds",
        type=float,
        default=DEFAULT_RECOVERY_INTERVAL_SECONDS,
        help="minimum spacing between customer-side recovery reads (Phase B2); "
        f"0 runs recovery on every pass; default {DEFAULT_RECOVERY_INTERVAL_SECONDS:g}",
    )
    parser.add_argument(
        "--backfill-history",
        type=int,
        default=None,
        metavar="N",
        help="backfill-only mode: mirror historical daily-internet successes "
        "from the past N per-day state DBs (calendar days ending at "
        "--business-date inclusive, 1..90); scan phases A-D do not run",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="model the real deployment inside the sandbox: the source shared "
        "cache is snapshotted read-only into "
        "<sandbox_root>/shared_crawl_cache.sqlite3 and the scan really "
        "records into that sandbox copy (the production cache is never "
        "written; prewarm store and lock live under --sandbox-root)",
    )
    parser.add_argument(
        "--sandbox-root",
        type=Path,
        default=None,
        help="dry-run only write target; default: <runtime_root>/prewarm_dry_run "
        "(only used with --dry-run)",
    )
    parser.add_argument(
        "--cache-path",
        type=Path,
        default=None,
        help="shared crawl cache path; in normal runs this is the write target "
        "(default <runtime_root>/shared_crawl_cache.sqlite3); in dry-run it is "
        "the read-only SOURCE cache to snapshot (same default), while the "
        "write target is always <sandbox_root>/shared_crawl_cache.sqlite3",
    )
    parser.add_argument(
        "--json-output",
        type=Path,
        default=None,
        help="optional path to write the full summary dict as JSON (parents created)",
    )
    parser.add_argument(
        "--mapping-path",
        type=Path,
        default=None,
        help="optional override for the zhaoshang mall mapping workbook",
    )
    return parser


def _resolve_paths(args: argparse.Namespace, business_date: str):
    """Resolve all concrete paths; returns a dict of resolved Path values.

    Dry-run splits the cache into a read-only SOURCE (snapshot input,
    ``cache_source``) and the sandbox write target (``cache_write_path``);
    normal runs write the cache path directly (``cache_source`` is unused).
    """
    runtime_root = Path(args.runtime_root).resolve()
    paths = runtime_paths(business_date, runtime_root)
    sandbox_root = (
        Path(args.sandbox_root).resolve()
        if args.sandbox_root is not None
        else runtime_root / "prewarm_dry_run"
    )
    if args.dry_run:
        prewarm_store_path = sandbox_root / PREWARM_STORE_NAME
        lock_path = sandbox_root / PREWARM_LOCK_NAME
        cache_write_path = sandbox_root / SHARED_CACHE_NAME
        cache_source = (
            Path(args.cache_path).resolve()
            if args.cache_path is not None
            else runtime_root / SHARED_CACHE_NAME
        )
    else:
        prewarm_store_path = runtime_root / PREWARM_STORE_NAME
        lock_path = runtime_root / PREWARM_LOCK_NAME
        cache_write_path = (
            Path(args.cache_path).resolve()
            if args.cache_path is not None
            else runtime_root / SHARED_CACHE_NAME
        )
        cache_source = cache_write_path
    return {
        "runtime_root": runtime_root,
        "sandbox_root": sandbox_root,
        "state_db_path": paths.state_path,
        "prewarm_store_path": prewarm_store_path,
        "lock_path": lock_path,
        "cache_write_path": cache_write_path,
        "cache_source": cache_source,
        "detail_lock_path": runtime_root / DETAIL_LOCK_NAME,
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    business_date = args.business_date or business_date_in_shanghai()
    # Hard configuration errors fail closed with exit code 2; expected runtime
    # conditions (lock conflict, missing state db, missing template) do not.
    try:
        if datetime.fromisoformat(business_date).date().isoformat() != business_date:
            raise ValueError(business_date)
    except ValueError:
        print(f"ERROR invalid --business-date {business_date!r}; expected YYYY-MM-DD")
        return 2
    if args.budget_seconds <= 0:
        print("ERROR --budget-seconds must be positive")
        return 2
    if args.max_documents < 0:
        print("ERROR --max-documents must not be negative")
        return 2
    if args.refresh_limit is not None and args.refresh_limit < 0:
        print("ERROR --refresh-limit must not be negative")
        return 2
    if args.detail_timeout <= 0:
        print("ERROR --detail-timeout must be positive")
        return 2
    if args.customer_recovery_interval_seconds < 0:
        print("ERROR --customer-recovery-interval-seconds must not be negative")
        return 2
    if args.backfill_history is not None and not 1 <= args.backfill_history <= 90:
        print("ERROR --backfill-history must be between 1 and 90")
        return 2
    if args.sandbox_root is not None and not args.dry_run:
        print("ERROR --sandbox-root is only used with --dry-run")
        return 2

    resolved = _resolve_paths(args, business_date)
    if args.dry_run and resolved["cache_source"] == resolved["cache_write_path"]:
        print(
            f"ERROR --dry-run --cache-path {resolved['cache_source']} equals the "
            "sandbox write target; refusing to snapshot a cache onto itself"
        )
        return 2
    lock = ProcessLock(resolved["lock_path"])
    try:
        lock.acquire(
            owner={
                "pid": os.getpid(),
                "command": "customer_prewarm_scan",
                "business_date": business_date,
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "invocation": "cli",
            }
        )
    except LeaseUnavailable:
        print("SKIPPED_ALREADY_RUNNING")
        return 0
    try:
        if args.backfill_history is not None:
            return _run_backfill(args, business_date, resolved)
        return _run_scan_pass(args, business_date, resolved)
    finally:
        lock.release()


def _backfill_dates(business_date: str, days: int) -> list[str]:
    """The N calendar days ending at business_date, inclusive, ascending."""
    end = datetime.fromisoformat(business_date).date()
    return [
        (end - timedelta(days=offset)).isoformat() for offset in range(days - 1, -1, -1)
    ]


def _write_json_output(path: Path, summary: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2),
        encoding="utf-8",
    )


def _run_backfill(args: argparse.Namespace, business_date: str, resolved: dict) -> int:
    """--backfill-history mode: only mirror past per-day state DBs, no scan."""
    dates = _backfill_dates(business_date, args.backfill_history)
    cache_snapshot: dict[str, object] | None = None
    try:
        if args.dry_run:
            cache_snapshot = snapshot_cache_readonly(
                resolved["cache_source"],
                resolved["cache_write_path"],
                sandbox_root=resolved["sandbox_root"],
            )
        summary = backfill_daily_history(
            CustomerPrewarmStore(resolved["prewarm_store_path"]),
            SharedCrawlCache(resolved["cache_write_path"]),
            runtime_root=resolved["runtime_root"],
            business_dates=dates,
        )
    except Exception as exc:  # noqa: BLE001 - scheduler-facing failure
        print(
            json.dumps(
                {
                    "business_date": business_date,
                    "outcome": "BACKFILL_FAILED",
                    "error_type": type(exc).__name__,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2
    summary["business_date"] = business_date
    summary["mode"] = "backfill-history"
    summary["backfill"] = True
    summary["backfill_dates"] = dates
    summary["dry_run"] = bool(args.dry_run)
    if cache_snapshot is not None:
        summary["cache_source"] = str(resolved["cache_source"])
        summary["cache_snapshot"] = cache_snapshot
    print(
        f"customer_prewarm_scan backfill-history business_date={business_date} "
        f"dry_run={bool(args.dry_run)} dates={len(dates)}"
    )
    print(
        f"dates_scanned={summary['dates_scanned']} "
        f"dates_missing={len(summary['dates_missing'])} "
        f"ok_synced={summary['ok_synced']} "
        f"already_synced={summary['already_synced']} "
        f"transient_failures={summary['transient_failures']} "
        f"deterministic_failures={summary['deterministic_failures']} "
        f"errors={len(summary['errors'])}"
    )
    if args.json_output is not None:
        _write_json_output(args.json_output, summary)
    return 0


def _run_scan_pass(args: argparse.Namespace, business_date: str, resolved: dict) -> int:
    auth_pause = PrewarmAuthPause(
        resolved["prewarm_store_path"].parent / "customer_prewarm_auth_pause.json",
        business_date=business_date,
    )
    auth_blocked, cnnc_provider = _cnnc_auth_read_gate(auth_pause, business_date)
    # Detail phase C is skipped by max_documents=0 (no attempts consumed);
    # a missing detail template degrades to the same behaviour.
    detail_fetch = _disabled_detail_fetch
    max_documents = 0
    if not args.skip_detail and not auth_blocked:
        template_path = PROJECT_DATA_ROOT / "detail_request.curl"
        try:
            template = (
                load_curl_command(template_path) if template_path.is_file() else None
            )
        except Exception as exc:  # noqa: BLE001 - degraded template is expected
            print(f"WARNING detail template unreadable ({type(exc).__name__}); behaving like --skip-detail")
            template = None
        if template is None:
            if template_path.is_file():
                print("WARNING detail template empty; behaving like --skip-detail")
            else:
                print(f"WARNING detail template missing: {template_path}; behaving like --skip-detail")
        else:
            detail_fetch = _build_detail_fetcher(
                template,
                detail_lock_path=resolved["detail_lock_path"],
                detail_timeout=args.detail_timeout,
                provider=cnnc_provider,
                auth_pause=auth_pause,
                business_date=business_date,
            )
            max_documents = args.max_documents

    mappings = load_zhaoshang_mall_mappings(args.mapping_path)
    # Phase B2 recovery is independent of detail scanning: it is wired even
    # with --skip-detail, and degrades to no-recovery when the snapshot curl
    # templates are missing.
    recovery_candidate = _build_customer_recovery_fetch(
        args.detail_timeout, auth_pause, business_date=business_date
    )
    customer_recovery_fetch = None if auth_blocked else recovery_candidate
    try:
        # Dry-run models the real deployment: the source cache is snapshotted
        # read-only into the sandbox target BEFORE the scan; the scan then
        # really records into that sandbox copy (see snapshot_cache_readonly).
        # The sandbox guard keeps that copy FRESH: a stale leftover from a
        # previous dry-run is removed first, even when the source is gone.
        cache_snapshot = None
        if args.dry_run:
            cache_snapshot = snapshot_cache_readonly(
                resolved["cache_source"],
                resolved["cache_write_path"],
                sandbox_root=resolved["sandbox_root"],
            )
        summary = run_prewarm_scan(
            prewarm_store=CustomerPrewarmStore(resolved["prewarm_store_path"]),
            shared_cache=SharedCrawlCache(resolved["cache_write_path"]),
            business_date=business_date,
            state_db_path=resolved["state_db_path"],
            mappings=mappings,
            detail_fetch=detail_fetch,
            max_documents=max_documents,
            refresh_limit=args.refresh_limit,
            budget_seconds=args.budget_seconds,
            customer_recovery_fetch=customer_recovery_fetch,
            customer_recovery_interval_seconds=args.customer_recovery_interval_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - scheduler-facing failure
        print(
            json.dumps(
                {
                    "business_date": business_date,
                    "outcome": "SCAN_FAILED",
                    "error_type": type(exc).__name__,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2
    summary["business_date"] = business_date
    summary["dry_run"] = bool(args.dry_run)
    if args.dry_run:
        summary["cache_source"] = str(resolved["cache_source"])
        summary["cache_snapshot"] = cache_snapshot
    summary["detail_enabled"] = detail_fetch is not _disabled_detail_fetch
    summary["cnnc_auth_blocked"] = auth_pause.active(business_date)
    summary["cnnc_auth_pause_armed"] = auth_pause.durable_active(business_date)
    summary["mappings"] = len(mappings)
    print(
        f"customer_prewarm_scan business_date={business_date} "
        f"dry_run={bool(args.dry_run)} detail_enabled={summary['detail_enabled']} "
        f"cnnc_auth_blocked={summary['cnnc_auth_blocked']} "
        f"cnnc_auth_pause_armed={summary['cnnc_auth_pause_armed']}"
    )
    print(
        f"intake={summary.get('intake_count', 0)} "
        f"customer_recovery_intaked={summary.get('customer_recovery_intaked', 0)} "
        f"customer_recovery_throttled={summary.get('customer_recovery_throttled', 0)} "
        f"documents_processed={summary.get('documents_processed', 0)} "
        f"detail_failures={summary.get('detail_failures', 0)} "
        f"candidate_hits={summary.get('candidate_hits', 0)} "
        f"candidate_misses={summary.get('candidate_misses', 0)} "
        f"refresh_checked={summary.get('refresh_checked', 0)} "
        f"refresh_hits={summary.get('refresh_hits', 0)} "
        f"ok_synced={summary.get('ok_synced', 0)} "
        f"already_synced={summary.get('already_synced', 0)} "
        f"phase_errors={len(summary.get('phase_errors', []))}"
    )
    if args.json_output is not None:
        _write_json_output(args.json_output, summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
