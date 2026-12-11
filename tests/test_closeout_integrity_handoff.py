"""Issue #55 / F1: the scheduled closeout must forward the exception handoff.

Before this fix ``run_closeout`` called ``materialize(store, lock, day, path)``
with no keyword arguments, while the one-shot runtime path forwarded
``_integrity_materialize_kwargs()``.  On the scheduled evening closeout the
operator's ``CNNC_MISSING_PRICE_EXCEPTION_FILE`` / ``CNNC_EXPECTED_*`` /
``CNNC_MAX_*`` handoff was therefore silently dropped, so an approved
missing-price exception could never produce COMPLETE_WITH_EXCEPTIONS and the day
always stopped at ``MISSING_PRICE_THRESHOLD_EXCEEDED``.

These tests pin the seam: the closeout must pass exactly the mapping the caller
supplies, and the runtime must supply the real one.
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _summary():
    from app.workflows.incremental_price_audit import TickSummary

    return TickSummary("COMPLETED", ("tick",), {}, {}, 7, None)


class _Store:
    def get_run(self, _day):
        return {"state": "ACTIVE", "frozen_snapshot_id": 7}


class _Lock:
    pass


def _drive(*, materialize, materialize_kwargs):
    from app.services import incremental_audit_closeout as closeout_module
    from app.workflows.incremental_price_audit import TickConfig

    closeout_module_run = closeout_module.run_incremental_tick

    def _fake_tick(*_args, **_kwargs):
        return _summary()

    closeout_module.run_incremental_tick = _fake_tick
    try:
        return closeout_module.run_closeout(
            _Store(),
            _Lock(),
            TickConfig(business_date="2026-12-10", runtime_budget_seconds=0),
            None,  # deps: the stubbed tick never reaches it
            closeout_module.CloseoutConfig(wall_budget_seconds=600.0),
            output_path=Path("final.xlsx"),
            materialize=materialize,
            materialize_kwargs=materialize_kwargs,
            monotonic=lambda: 1000.0,
            sleep=lambda _seconds: None,
        )
    finally:
        closeout_module.run_incremental_tick = closeout_module_run


def test_closeout_forwards_the_exception_handoff_to_the_materializer():
    captured = {}

    def _materialize(_store, _lock, _day, _path, **kwargs):
        captured["kwargs"] = kwargs
        return object()

    handoff = {
        "missing_price_exception": object(),
        "thresholds": object(),
    }
    summary, publication, blocked, blocked_type = _drive(
        materialize=_materialize, materialize_kwargs=handoff
    )

    assert captured["kwargs"] == handoff
    assert summary.outcome == "COMPLETED"
    assert publication is not None
    assert blocked is None and blocked_type is None


def test_closeout_without_a_handoff_still_calls_a_bare_materializer():
    captured = {}

    def _materialize(_store, _lock, _day, _path, **kwargs):
        captured["kwargs"] = kwargs
        return object()

    _drive(materialize=_materialize, materialize_kwargs=None)

    assert captured["kwargs"] == {}


def test_runtime_closeout_command_supplies_the_integrity_handoff():
    """The wiring, not just the seam: the runtime must pass the real mapping."""
    import inspect

    from app.services import incremental_audit_runtime

    source = inspect.getsource(incremental_audit_runtime)
    call = source.split("run_closeout(", 1)[1]
    assert "materialize_kwargs=_integrity_materialize_kwargs()" in call
