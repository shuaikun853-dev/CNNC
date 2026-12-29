"""Detached worker launcher shared by Dashboard and the legacy CLI entry."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from app.services.cnnc_login_coordinator import LoginCoordinator, LoginTask


ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts" / "cnnc_auth_login_worker.py"


def default_coordinator_root() -> Path:
    configured = os.environ.get("CNNC_LOGIN_COORDINATOR_ROOT", "").strip()
    if configured:
        path = Path(configured)
        if path.drive.lower() != "e:":
            raise ValueError("CNNC_LOGIN_COORDINATOR_ROOT must be on E:")
        return path
    # Co-located with the auth-maintenance lock so test/runtime path injection
    # is identical for Dashboard, CLI and worker.  The directory stores only
    # non-secret coordinator metadata.
    from scripts import cnnc_auth_refresh as refresh

    return Path(refresh.LOGIN_RECOVERY_LOCK_PATH).parent / "cnnc_login_coordinator"


def launch_login_worker(spec: LoginTask) -> dict:
    """Reserve was already durable; spawn one detached worker for this lease."""

    if Path(spec.state_root).drive.lower() != "e:":
        raise OSError("coordinator state root must be on E:")
    env = os.environ.copy()
    env.update(
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
        PYTHONUTF8="1",
        TEMP="E:\\CodexData\\temp",
        TMP="E:\\CodexData\\temp",
    )
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    process = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(WORKER),
            "--state-root",
            str(spec.state_root),
            "--scope-key",
            str(spec.scope_key),
            "--attempt-id",
            str(spec.attempt_id),
            "--generation",
            str(spec.generation),
            "--lease-id",
            str(spec.lease_id),
            # Kept as a harmless compatibility marker for local callers that
            # diagnose worker argv; it does not re-enter the old blocking flow.
            "--login-and-recover",
        ],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )
    if process is None or not hasattr(process, "pid"):
        return {}
    return {"pid": int(process.pid)}


def default_login_coordinator(state_root: str | Path | None = None) -> LoginCoordinator:
    return LoginCoordinator(
        Path(state_root) if state_root is not None else default_coordinator_root(),
        launcher=launch_login_worker,
    )


__all__ = [
    "default_coordinator_root",
    "default_login_coordinator",
    "launch_login_worker",
]
