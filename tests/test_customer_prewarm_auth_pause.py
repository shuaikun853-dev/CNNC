import json
from datetime import datetime, timedelta, timezone

from app.services.customer_prewarm_auth_pause import PrewarmAuthPause


def test_pause_is_durable_idempotent_and_manual_resume_clears_it(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    assert pause.active() is False
    assert pause.pause("harvest_deadline") is True
    first = path.read_bytes()
    assert PrewarmAuthPause(path).active() is True
    assert pause.pause("harvest_deadline") is False
    assert path.read_bytes() == first
    assert pause.resume() is True
    assert PrewarmAuthPause(path).active() is False
    assert pause.resume() is False


def test_corrupt_pause_fails_closed_until_manual_resume(tmp_path):
    path = tmp_path / "auth_pause.json"
    path.write_text("{bad json", encoding="utf-8")
    pause = PrewarmAuthPause(path)
    assert pause.active() is True
    assert pause.resume() is True
    assert json.loads(path.read_text(encoding="utf-8"))["paused"] is False


def test_manual_resume_fences_an_older_deadline_event(tmp_path):
    pause = PrewarmAuthPause(tmp_path / "auth_pause.json")
    pause.resume()
    assert pause.pause("harvest_deadline", event_at="2026-01-01T00:00:00+00:00") is False
    assert PrewarmAuthPause(pause.path).active() is False


def test_transient_defer_is_not_durable(tmp_path):
    pause = PrewarmAuthPause(tmp_path / "auth_pause.json")
    pause.defer()
    assert pause.active() is True
    assert PrewarmAuthPause(pause.path).active() is False


def test_durable_active_ignores_in_process_defer(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path, business_date="2026-12-14")
    pause.defer()
    assert pause.active("2026-12-14") is True
    assert pause.durable_active("2026-12-14") is False
    assert not path.exists()

    assert pause.pause("auth_rejected", business_date="2026-12-14") is True
    assert pause.durable_active("2026-12-14") is True
    assert pause.active("2026-12-14") is True

    assert pause.resume() is True
    assert pause.durable_active("2026-12-14") is False


def test_durable_active_respects_stale_business_date(tmp_path):
    path = tmp_path / "auth_pause.json"
    assert PrewarmAuthPause(path).pause(
        "auth_rejected",
        event_at="2026-12-01T10:00:00+00:00",
        business_date="2026-12-01",
    ) is True
    assert PrewarmAuthPause(path).durable_active() is True
    assert PrewarmAuthPause(path, business_date="2026-12-02").durable_active() is False


# ---- WP7: stale-event fences (parsed datetimes + credential version) ---------


def test_z_suffix_same_instant_does_not_repause(tmp_path):
    """Same instant written as ``Z`` and as ``+00:00`` must compare equal."""
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    assert pause.pause("harvest_deadline", event_at="2026-12-01T10:23:04.318811+00:00") is True
    assert pause.resume() is True

    # A late event for the *same instant* as the resume, written with a Z
    # suffix, must not re-arm (lexical comparison would mis-order '+' < 'Z').
    resumed_at = json.loads(path.read_text(encoding="utf-8"))["resumed_at"]
    assert resumed_at.endswith("+00:00")
    same_instant_z = resumed_at[: -len("+00:00")] + "Z"
    assert pause.pause("harvest_deadline", event_at=same_instant_z) is False
    assert PrewarmAuthPause(path).active() is False


def test_old_credential_event_cannot_repause(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    old_credential = "2026-12-01T10:00:00+00:00"
    new_credential = "2026-12-01T11:00:00+00:00"
    assert pause.pause("harvest_deadline", event_at=old_credential,
                       credential_version=old_credential) is True
    # Manual recovery with the newer credential clears the latch.
    assert pause.resume(credential_version=new_credential) is True

    # A delayed event from the *previous* credential must not re-pause.  The
    # event instant is newer than the resume (so the timestamp fence passes),
    # which leaves the credential-version fence as the deciding guard.
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert pause.pause("harvest_deadline", event_at=later.isoformat(),
                       credential_version=old_credential) is False
    assert PrewarmAuthPause(path).active() is False


def test_newer_credential_event_can_repause_again(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    pause.resume(credential_version="2026-12-01T10:00:00+00:00")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert pause.pause("harvest_deadline",
                       event_at=later.isoformat(),
                       credential_version=later.isoformat()) is True
    assert PrewarmAuthPause(path).active() is True


def test_unparseable_event_at_is_refused(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    pause.resume()
    assert pause.pause("harvest_deadline", event_at="not-a-timestamp") is False
    assert PrewarmAuthPause(path).active() is False


def test_deleted_pause_file_fails_closed_until_resume(tmp_path):
    """Deleting the latch must not silently unpause the scanner."""
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    assert pause.pause("harvest_deadline", event_at="2026-12-01T10:00:00+00:00") is True
    path.unlink()

    fresh = PrewarmAuthPause(path)
    assert fresh.active() is True  # armed tombstone fail-closed
    assert fresh.resume() is True
    assert PrewarmAuthPause(path).active() is False


def test_stale_business_date_latch_is_inactive_for_new_day(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path)
    assert pause.pause("harvest_deadline", event_at="2026-12-01T10:00:00+00:00",
                       business_date="2026-12-01") is True
    assert PrewarmAuthPause(path).active() is True  # no day context: conservative
    observed = PrewarmAuthPause(path, business_date="2026-12-02")
    assert observed.active() is False  # stale-day latch ignored for prewarm only


def test_stale_day_latch_is_rearmed_by_a_new_day_auth_failure(tmp_path):
    """A stale latch must be overwritable, or the scanner fails open forever.

    The day-scoped staleness rule keeps prewarm usable on a new day, but the
    old latch used to refuse every new ``pause()`` call ("already paused"), so
    after one cross-day expiry the scanner kept hitting CNNC with the dead token
    every cycle.  A genuine current-day auth failure must be able to overwrite
    the stale latch.
    """
    path = tmp_path / "auth_pause.json"
    assert PrewarmAuthPause(path).pause(
        "auth_rejected",
        event_at="2026-12-11T11:20:31+00:00",
        credential_version="2026-12-11T01:20:30+00:00",
        business_date="2026-12-11",
    ) is True

    current = PrewarmAuthPause(path, business_date="2026-12-12")
    assert current.active() is False  # stale day is not authoritative by itself

    assert current.pause(
        "auth_rejected",
        event_at="2026-12-12T00:05:00+00:00",
        credential_version="2026-12-11T01:20:30+00:00",
        business_date="2026-12-12",
    ) is True
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["paused"] is True
    assert payload["business_date"] == "2026-12-12"
    assert PrewarmAuthPause(path, business_date="2026-12-12").active() is True


def test_current_day_latch_still_refuses_a_second_pause(tmp_path):
    path = tmp_path / "auth_pause.json"
    pause = PrewarmAuthPause(path, business_date="2026-12-12")
    assert pause.pause("auth_rejected", business_date="2026-12-12") is True
    first = path.read_bytes()
    assert pause.pause("auth_rejected", business_date="2026-12-12") is False
    assert path.read_bytes() == first
