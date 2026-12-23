"""Spawn the standalone Windows WPF reminder dialog; no browser dependency."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import subprocess
from typing import Any, Mapping

import psutil


ROOT = Path(__file__).resolve().parents[2]
DIALOG_SCRIPT = ROOT / "scripts" / "cnnc_login_reminder_dialog.ps1"
TITLE = "中核登录提醒"
MESSAGE = "中核登录态已失效，需要重新登录"
LOGIN_TEXT = "去重新登录"
LATER_TEXT = "稍后处理"


def _b64(text: str) -> str:
    return base64.b64encode(str(text).encode("utf-8")).decode("ascii")


class NativeLoginReminderNotifier:
    """Only spawns a UI helper.  Receipt/dedupe decisions stay in the coordinator."""

    def __init__(
        self,
        *,
        script_path: Path | None = None,
        powershell_exe: Path | None = None,
    ) -> None:
        self.script_path = Path(script_path or DIALOG_SCRIPT)
        if powershell_exe is not None:
            self.powershell_exe = Path(powershell_exe)
        else:
            configured = os.environ.get("CNNC_REMINDER_POWERSHELL", "").strip()
            self.powershell_exe = (
                Path(configured)
                if configured
                else Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32"
                / "WindowsPowerShell"
                / "v1.0"
                / "powershell.exe"
            )

    def spawn(self, claim: Mapping[str, Any]) -> dict[str, Any]:
        receipt = Path(str(claim["receipt_path"]))
        dismiss = Path(str(claim["dismiss_path"]))
        receipt.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(
            PYTHONDONTWRITEBYTECODE="1",
            TEMP="E:\\CodexData\\temp",
            TMP="E:\\CodexData\\temp",
            PSModuleAnalysisCachePath="E:\\CodexData\\temp\\ps-module-analysis-cache",
        )
        args = [
            str(self.powershell_exe),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self.script_path),
            "-ReceiptPath",
            str(receipt),
            "-DismissPath",
            str(dismiss),
            "-TitleBase64",
            _b64(TITLE),
            "-MessageBase64",
            _b64(MESSAGE),
            "-LoginTextBase64",
            _b64(LOGIN_TEXT),
            "-LaterTextBase64",
            _b64(LATER_TEXT),
        ]
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = subprocess.Popen(
            args,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
        try:
            create_time = float(psutil.Process(process.pid).create_time())
        except Exception as exc:  # noqa: BLE001
            try:
                process.terminate()
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError("REMINDER_CHILD_IDENTITY_UNKNOWN") from exc
        return {"pid": int(process.pid), "create_time": create_time}


__all__ = [
    "LATER_TEXT",
    "LOGIN_TEXT",
    "MESSAGE",
    "NativeLoginReminderNotifier",
    "TITLE",
]
