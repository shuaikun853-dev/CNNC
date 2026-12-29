"""B lifecycle ownership: only an explicit serve start owns one reminder loop."""

from __future__ import annotations

from pathlib import Path
import threading

import app.services.cnnc_login_reminder as reminder


ROOT = Path(__file__).resolve().parents[1]


def test_importing_reminder_module_starts_no_thread_and_guard_only_calls_in_serve():
    assert not any(t.name == "cnnc-login-reminder" for t in threading.enumerate())
    source = (ROOT / "scripts" / "dashboard_service_guard.py").read_text(encoding="utf-8")
    serve_start = source.index("def serve(")
    main_start = source.index("def main(")
    serve_body = source[serve_start:main_start]
    outside = source[:serve_start] + source[main_start:]
    assert "start_login_reminder_service" in serve_body
    assert "start_login_reminder_service" not in outside
    # Importing generic app/test modules must not start the dedicated thread.
    import app.main  # noqa: F401
    assert not any(t.name == "cnnc-login-reminder" for t in threading.enumerate())


def test_second_service_instance_in_same_interactive_session_is_disabled(tmp_path):
    def make():
        coord = reminder.LoginReminderCoordinator(tmp_path / "reminders", scope_key="session")
        return reminder.LoginReminderService(
            coord,
            evidence_provider=lambda: {
                "classification": reminder.CONFIRMED_INVALID,
                "evidence_version": "aev-x",
                "reason_code": "synthetic",
            },
            start_login=lambda _e: {},
            notifier=None,
            session_unlocked=lambda: False,
            interval_seconds=3600,
        )
    first = make()
    second = make()
    assert first.start() is True
    try:
        assert second.start() is False
        assert second.last_error_code == "REMINDER_OWNER_ALREADY_ACTIVE"
    finally:
        first.stop()
    third = make()
    try:
        assert third.start() is True
    finally:
        third.stop()
