"""Durable, prewarm-owned pause for unattended CNNC network reads."""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from uuid import uuid4

from app.services.daily_audit_store import LeaseUnavailable, ProcessLock

logger = logging.getLogger(__name__)

_ARMED_SUFFIX = ".armed"


class PauseOutcome(str, Enum):
    """durable pause 创建结果（互斥结果不得由一个布尔值同时表示）。"""

    ARMED = "armed"
    ALREADY_ACTIVE = "already_active"
    REFUSED = "refused"
    FAILED = "failed"


def parse_pause_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime (None if unusable).

    Timestamps must be compared as instants, never as strings: the same instant
    can be written as ``…T10:23:04+00:00`` or ``…T10:23:04Z`` and a lexical
    comparison of those two forms mis-orders them ('+' < 'Z').
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def safe_pause_event_at(value: object) -> str:
    """返回可解析的绝对 ISO 事件时间；缺失/损坏时回退当前 UTC。

    AUD-05：人工登录状态必须 fail-closed，不能因时间戳损坏而拒绝建立暂停并
    放行请求。原始损坏值不得进入日志、暂停文件或比较逻辑。
    """
    text = str(value or "").strip()
    if text and parse_pause_timestamp(text) is not None:
        return text
    return datetime.now(timezone.utc).isoformat()


DEFAULT_PAUSE_PATH = (
    Path(__file__).resolve().parents[2]
    / "runtime"
    / "incremental_price_audit"
    / "customer_prewarm_auth_pause.json"
)


def _is_stale_business_date_latch(
    payload: dict[str, object] | None, current_day: str
) -> bool:
    """True when an armed latch belongs to an earlier business day.

    ``active()`` ignores such a latch so prewarm is usable again next day; the
    pause writer must treat it as overwritable for the same reason (otherwise
    the old latch refuses every new pause call and the scanner fails open).
    """
    if not payload or payload.get("paused") is False:
        return False
    payload_day = str(payload.get("business_date") or "")
    return bool(payload_day and current_day and payload_day < current_day)


class PrewarmAuthPause:
    def __init__(self, path: Path | str = DEFAULT_PAUSE_PATH, *, business_date: str = ""):
        self.path = Path(path).absolute()
        if os.name == "nt" and self.path.drive.casefold() != "e:":
            raise ValueError("prewarm auth pause must stay on E drive")
        self._deferred = False
        self._business_date = str(business_date or "")

    @property
    def armed_path(self) -> Path:
        """Tombstone proving this latch was armed at least once.

        Deleting the pause JSON must never silently unpause: the marker is only
        removed by an explicit :meth:`resume` (or by a fresh pause overwrite).
        """
        return self.path.with_name(self.path.name + _ARMED_SUFFIX)

    def source_event_at(self) -> str:
        """The auth failure event that armed the durable latch ('' if unknown)."""
        payload = self._read()
        if not isinstance(payload, dict):
            return ""
        return str(payload.get("source_event_at") or "")

    def _armed(self) -> bool:
        try:
            return self.armed_path.is_file()
        except OSError:
            return False

    def _read(self) -> dict[str, object] | None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception:  # noqa: BLE001 — corrupt/unreadable pause must fail closed
            return {"paused": True}
        return payload if isinstance(payload, dict) else {"paused": True}

    def active(self, business_date: str = "") -> bool:
        if self._deferred:
            return True
        return self._latch_active(business_date)

    @property
    def deferred(self) -> bool:
        """True when this pass is already stopped by an in-process transient failure."""
        return self._deferred

    def durable_active(self, business_date: str = "") -> bool:
        """True only when the on-disk durable latch is armed.

        Unlike :meth:`active`, this ignores the in-process ``defer`` flag, so
        callers can distinguish "this pass is deferred" from "a durable pause
        latch will block later processes".  The cross-day stale-latch rule and
        the ``.armed`` tombstone fail-closed semantics are identical to
        :meth:`active`.
        """
        return self._latch_active(business_date)

    def _latch_active(self, business_date: str = "") -> bool:
        payload = self._read()
        if payload is None:
            if self._armed():
                logger.warning(
                    "prewarm auth pause file %s was deleted while armed; "
                    "failing closed until an explicit resume()",
                    self.path,
                )
                return True
            return False
        if payload.get("paused") is False:
            return False
        current_day = str(business_date or self._business_date or "")
        if _is_stale_business_date_latch(payload, current_day):
            # A latch armed for an earlier business day must not keep pausing
            # prewarm forever; STEP_1 state is unaffected.
            logger.warning(
                "prewarm auth pause from business_date=%s is stale for %s; "
                "latch ignored for this business day",
                payload.get("business_date"),
                current_day,
            )
            return False
        return True

    def defer(self) -> None:
        self._deferred = True

    def pause(
        self,
        reason: str,
        *,
        event_at: str = "",
        credential_version: str = "",
        business_date: str = "",
        force: bool = False,
    ) -> bool:
        outcome = self.arm(
            reason,
            event_at=event_at,
            credential_version=credential_version,
            business_date=business_date,
            force=force,
        )
        if outcome is PauseOutcome.FAILED:
            raise OSError("prewarm auth pause write failed")
        return outcome is PauseOutcome.ARMED

    def arm(
        self,
        reason: str,
        *,
        event_at: str = "",
        credential_version: str = "",
        business_date: str = "",
        force: bool = False,
    ) -> PauseOutcome:
        """创建 durable pause，并返回互斥结果（AUD-05）。

        ARMED=本次成功创建；ALREADY_ACTIVE=已存在有效暂停；REFUSED=事件已被
        恢复/凭证代际围栏判定为过旧；FAILED=锁或写入失败。内部 I/O 失败不抛异常，
        由调用方 fail-closed 阻断当前 pass 并在下一 Tick 重试。
        """
        try:
            with self._locked():
                payload = self._read()
                current_day = str(business_date or self._business_date or "")
                if (
                    payload is not None
                    and payload.get("paused") is not False
                    and not _is_stale_business_date_latch(payload, current_day)
                ):
                    return PauseOutcome.ALREADY_ACTIVE
                if not force:
                    event_dt = None
                    if event_at:
                        event_dt = parse_pause_timestamp(event_at)
                        if event_dt is None:
                            logger.warning(
                                "prewarm auth pause refused: unparseable event_at"
                            )
                            return PauseOutcome.REFUSED
                        resumed_dt = (
                            parse_pause_timestamp(payload.get("resumed_at"))
                            if payload
                            else None
                        )
                        if resumed_dt is not None and resumed_dt >= event_dt:
                            return PauseOutcome.REFUSED
                    event_version_dt = (
                        parse_pause_timestamp(credential_version)
                        if credential_version
                        else None
                    )
                    resume_version_dt = (
                        parse_pause_timestamp(payload.get("resume_credential_version"))
                        if payload
                        else None
                    )
                    if (
                        event_version_dt is not None
                        and resume_version_dt is not None
                        and event_version_dt <= resume_version_dt
                    ):
                        # The event belongs to the credential that was already
                        # recovered: a late event must not re-pause.
                        logger.warning(
                            "prewarm auth pause refused: stale credential_version"
                        )
                        return PauseOutcome.REFUSED
                self._write({
                    "schema": 2,
                    "paused": True,
                    "reason": reason,
                    "paused_at": datetime.now(timezone.utc).isoformat(),
                    "source_event_at": event_at,
                    "credential_version": str(credential_version or ""),
                    "business_date": str(business_date or self._business_date or ""),
                })
                try:
                    self.armed_path.write_text("armed\n", encoding="utf-8")
                except OSError as exc:  # pragma: no cover - best-effort tombstone
                    logger.warning(
                        "prewarm auth pause armed marker write failed (%s)",
                        type(exc).__name__,
                    )
                return PauseOutcome.ARMED
        except OSError as exc:
            logger.warning(
                "prewarm auth pause write failed (%s)", type(exc).__name__
            )
            return PauseOutcome.FAILED

    def resume(self, *, credential_version: str = "") -> bool:
        with self._locked():
            was_active = self.active()
            self._deferred = False
            self._write({
                "schema": 2,
                "paused": False,
                "resumed_at": datetime.now(timezone.utc).isoformat(),
                "resume_credential_version": str(credential_version or ""),
                "business_date": self._business_date,
            })
            try:
                self.armed_path.unlink(missing_ok=True)
            except OSError as exc:  # pragma: no cover - best-effort tombstone
                logger.warning(
                    "prewarm auth pause armed marker unlink failed (%s)",
                    type(exc).__name__,
                )
            return was_active

    @contextmanager
    def _locked(self):
        lock = ProcessLock(self.path.with_name(f"{self.path.name}.lock"))
        for attempt in range(50):
            try:
                lock.acquire()
                break
            except LeaseUnavailable:
                if attempt == 49:
                    raise OSError("prewarm auth pause lock unavailable")
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.release()

    def _write(self, payload: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=True) + "\n", encoding="utf-8")
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
