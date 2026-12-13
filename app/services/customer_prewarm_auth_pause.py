"""Durable, prewarm-owned pause for unattended CNNC network reads."""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.services.daily_audit_store import LeaseUnavailable, ProcessLock

logger = logging.getLogger(__name__)

_ARMED_SUFFIX = ".armed"


def _parse_ts(value: object) -> datetime | None:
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
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {"paused": True}
        return payload if isinstance(payload, dict) else {"paused": True}

    def active(self, business_date: str = "") -> bool:
        payload = self._read()
        if self._deferred:
            return True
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
        with self._locked():
            payload = self._read()
            current_day = str(business_date or self._business_date or "")
            if (
                payload is not None
                and payload.get("paused") is not False
                and not _is_stale_business_date_latch(payload, current_day)
            ):
                return False
            if not force:
                event_dt = None
                if event_at:
                    event_dt = _parse_ts(event_at)
                    if event_dt is None:
                        logger.warning(
                            "prewarm auth pause refused: unparseable event_at %r",
                            event_at,
                        )
                        return False
                    resumed_dt = _parse_ts(payload.get("resumed_at")) if payload else None
                    if resumed_dt is not None and resumed_dt >= event_dt:
                        return False
                event_version_dt = (
                    _parse_ts(credential_version) if credential_version else None
                )
                resume_version_dt = (
                    _parse_ts(payload.get("resume_credential_version"))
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
                        "prewarm auth pause refused: stale credential_version "
                        "%s <= resumed credential_version %s",
                        credential_version,
                        payload.get("resume_credential_version"),
                    )
                    return False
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
            return True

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
