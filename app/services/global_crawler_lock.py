"""A single cross-process crawler lock shared by STEP1 and prewarm."""
from __future__ import annotations

from pathlib import Path

from app.services.daily_audit_store import ProcessLock


def global_crawler_lock(runtime_root: Path | str) -> ProcessLock:
    root = Path(runtime_root).resolve()
    if root.drive and root.drive.upper() != "E:":
        raise ValueError("crawler runtime root must be on E drive")
    return ProcessLock(root / "_locks" / "global-crawler.lock")
