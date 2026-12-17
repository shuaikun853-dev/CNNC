"""WP1 — STEP_1 snapshot pagination consistency & recovery hardening (RED first).

Covers the 2026-12-04 snapshot defects and the additional hardening required by
the R1 recon:

* whole-page replay (adjacent and non-adjacent) and partial page-boundary
  overlap are detected WITHOUT any unique-key dedupe, so the legitimate
  ``(vCommodityId, skuId, extLink, duplicate_ordinal)`` duplicates (34 rows in
  production) are preserved verbatim;
* duplicate customer ``documentId`` is a retryable consistency drift, and a
  *persistent* duplicate cannot burn the whole closeout budget silently — the
  retry pass cap ends in an explicit, loud ``retry_exhausted`` failure;
* every drift round cause is preserved and ``_safe_error`` persists a redacted,
  bounded diagnostic (class + side + reasons) instead of the bare type name;
* the freeze gate compares raw content identity (content_hash), not only the
  fingerprint-normalised ``(row_count, ordered_hash)``, and refuses observations
  whose two-sided read could not be proven coherent;
* per-side observation timestamps and per-page payload digests are recorded in
  the additive snapshot evidence (old evidence JSON stays readable);
* no partial publish, frozen-snapshot immutability and ``row_count == count``
  remain enforced.

Run (repo root, E-drive TEMP, no bytecode):

    E:\\Python314\\python.exe -B -m pytest tests/test_step1_snapshot_hardening.py -q \
        -p no:cacheprovider --basetemp=E:\\_zcode_tmp\\bt-wp1
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.services.cnnc_saas_snapshot_adapter import (
    CnncSaasSnapshotAdapter,
    SnapshotConsistencyDrift,
    SnapshotFetchExhausted,
    SnapshotFetchPolicy,
)
from app.services.daily_audit_store import (
    DailyAuditStore,
    FrozenSnapshotConflict,
    ProcessLock,
)
from app.services.incremental_audit_runtime import (
    RuntimeConfigurationError,
    snapshot_discoverer,
)
from app.workflows.incremental_price_audit import (
    DiscoveredState,
    TickConfig,
    TickDependencies,
    _safe_error,
    run_incremental_tick,
    source_stability_seconds,
)

SAAS_URL = "https://saasportal.iio.com/improxy/saas/iio2/sameAudit/queryAll"
CUSTOMER_URL = (
    "https://www.cnncmall.com/emp/onecode/improxy/iio2/"
    "quasiStandardCommodityDocumentModel/query"
)


# ---------------------------------------------------------------------------
# Scripted transport (same shape as production adapter tests).
# ---------------------------------------------------------------------------


class _Headers:
    def get_content_charset(self):
        return "utf-8"


class _Response:
    def __init__(self, payload):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.headers = _Headers()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Transport:
    """Side-aware scripted transport; unexpected extra requests fail loudly."""

    def __init__(self, saas_steps, customer_steps=None):
        self._scripts = {
            "saas": list(saas_steps),
            "customer": list(
                customer_steps if customer_steps is not None else [_customer_page()]
            ),
        }
        self._cursor = {"saas": 0, "customer": 0}
        self.calls = {"saas": [], "customer": []}

    def open(self, req, timeout=None):
        url = str(getattr(req, "full_url", ""))
        side = "saas" if url.startswith("https://saasportal.iio.com") else "customer"
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        self.calls[side].append(
            {"page": body.get("page"), "limit": body.get("limit")}
        )
        steps = self._scripts[side]
        index = self._cursor[side]
        self._cursor[side] = index + 1
        if index >= len(steps):
            raise AssertionError(
                f"unexpected extra {side} request #{index + 1} (page={body.get('page')})"
            )
        return _Response(steps[index])


def _saas_cfg():
    return {
        "url": SAAS_URL,
        "method": "POST",
        "headers": [("Content-Type", "application/json")],
        "cookie": "",
        "data": json.dumps({"tenantId": "188605", "commodityPoolId": "222"}),
    }


def _customer_cfg():
    return {
        "url": CUSTOMER_URL,
        "method": "POST",
        "headers": [("Content-Type", "application/json")],
        "cookie": "",
        "data": json.dumps({"sassCheckStatuss": ["0"]}),
    }


def _adapter(transport, wall_clock=None, **policy_kwargs):
    kwargs = dict(
        page_size=200,
        request_timeout_seconds=60.0,
        max_attempts_per_page=3,
        max_elapsed_seconds=180.0,
        retry_sleep_seconds=1.0,
    )
    kwargs.update(policy_kwargs)
    adapter_kwargs = {}
    if wall_clock is not None:
        adapter_kwargs["wall_clock"] = wall_clock
    return CnncSaasSnapshotAdapter(
        _saas_cfg(),
        _customer_cfg(),
        policy=SnapshotFetchPolicy(**kwargs),
        opener=transport,
        sleep=lambda _seconds: None,
        monotonic=lambda: 0.0,
        **adapter_kwargs,
    )


def _row(index: int, *, price: str | None = None, **extra):
    return {
        "vCommodityId": f"D{index}",
        "documentId": f"D{index}",
        "skuId": "s1",
        "extLink": f"https://item.invalid/{index}",
        "price": price if price is not None else str(index),
        "queryStr": f"title-{index}",
        "skuName": f"title-{index}",
        **extra,
    }


def _rows(start: int, count: int):
    return [_row(index) for index in range(start, start + count)]


def _page(rows, count, **extra):
    return {"rspCode": "0000", "count": count, "rows": rows, **extra}


def _customer_page(count: int = 1):
    return _page([{"documentId": f"C{index}"} for index in range(count)], count)


def _ids(rows):
    return [row["vCommodityId"] for row in rows]


# ---------------------------------------------------------------------------
# 1. Whole-page replay: adjacent + non-adjacent + production 100k shape.
# ---------------------------------------------------------------------------


def test_adjacent_page_replay_is_rejected():
    repeated = _rows(1, 200)
    transport = _Transport([_page(repeated, 400), _page(repeated, 400)] * 3)

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        _adapter(transport).fetch()

    assert exc.value.reason == "repeated page payload"
    assert "page 2 repeats page 1" in exc.value.diagnostic()


def test_adjacent_page_replay_is_rejected_in_production_100k_truncation_shape():
    """Production requests limit=100_000; upstream caps the page and replays it."""
    repeated = _rows(1, 200)
    transport = _Transport(
        [_page(repeated, 400), _page(repeated, 400)] * 3,
    )

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        _adapter(transport, page_size=1, saas_page_size=100_000).fetch()

    assert exc.value.reason == "repeated page payload"
    assert transport.calls["saas"][:2] == [
        {"page": 1, "limit": 100_000},
        {"page": 2, "limit": 100_000},
    ]


def test_non_adjacent_page_replay_is_rejected():
    """Server replays page 1 for page 3; consecutive-page comparison misses it."""
    first = _rows(1, 200)
    second = _rows(201, 200)
    transport = _Transport(
        [_page(first, 600), _page(second, 600), _page(first, 600)] * 3
    )

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        _adapter(transport).fetch()

    assert exc.value.reason == "repeated page payload"
    assert "page 3 repeats page 1" in exc.value.diagnostic()


def test_repeated_payload_under_tiny_page_gate_is_not_treated_as_replay():
    """Below REPLAY_CHECK_MIN_PAGE_SIZE identical pages are producible by
    legitimately duplicated rows, so the guard must stay off (not void)."""
    row = _row(1)
    page = [dict(row), dict(row)]
    transport = _Transport([_page(page, 4), _page(page, 4)])

    snapshot = _adapter(transport, page_size=2).fetch()

    assert len(snapshot.saas_rows) == 4


# ---------------------------------------------------------------------------
# 2. Partial page-boundary overlap (no unique-key dedupe).
# ---------------------------------------------------------------------------


def test_boundary_overlap_content_run_is_rejected():
    page1 = _rows(1, 200)
    page2 = _rows(199, 200)  # re-delivers rows 199+200 at the boundary
    transport = _Transport([_page(page1, 400), _page(page2, 400)] * 3)

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        _adapter(transport).fetch()

    assert exc.value.reason == "page boundary overlap"


def test_boundary_overlap_with_a_mutated_row_is_still_rejected():
    page1 = _rows(1, 200)
    page2 = _rows(199, 200)
    page2[1] = _row(200, price="999")  # same identity, changed content
    transport = _Transport([_page(page1, 400), _page(page2, 400)] * 3)

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        _adapter(transport).fetch()

    assert exc.value.reason == "page boundary overlap"


def test_single_boundary_duplicate_is_preserved_not_rejected():
    """A legitimate duplicate identity split exactly at the page boundary is
    indistinguishable from a single-row shift by an honest detector, so the
    conservative rule records it and does NOT void the snapshot."""
    page1 = _rows(1, 200)
    page2 = [_row(200)] + _rows(201, 199)
    transport = _Transport([_page(page1, 400), _page(page2, 400)])

    snapshot = _adapter(transport).fetch()

    assert len(snapshot.saas_rows) == 400
    assert snapshot.page_evidence[1].boundary_duplicate_singleton == 1


def test_legitimate_duplicate_rows_within_a_page_are_preserved():
    page1 = _rows(1, 199)
    page1.append(_row(1))  # in-page duplicate occurrence
    page2 = _rows(200, 200)
    transport = _Transport([_page(page1, 400), _page(page2, 400)])

    snapshot = _adapter(transport).fetch()

    identifiers = _ids(snapshot.saas_rows)
    assert len(identifiers) == 400
    assert identifiers.count("D1") == 2
    assert transport.calls["saas"] == [{"page": 1, "limit": 200}, {"page": 2, "limit": 200}]


def test_legitimate_duplicate_identity_split_at_boundary_is_preserved():
    """Production models duplicate occurrences with duplicate_ordinal; a pair of
    legitimately duplicated rows may straddle a page boundary with different
    content (distinct fingerprints). This must never be a drift failure."""
    page1 = _rows(1, 199) + [_row(1, price="11")]
    page2 = [_row(1)] + _rows(200, 199)
    transport = _Transport([_page(page1, 400), _page(page2, 400)])

    snapshot = _adapter(transport).fetch()

    assert len(snapshot.saas_rows) == 400
    assert _ids(snapshot.saas_rows).count("D1") == 3
    assert snapshot.page_evidence[1].boundary_duplicate_singleton == 1


def test_coherent_truncation_remains_undetectable_boundary():
    """Upstream short AND honest count: nothing independent exists to compare
    against, so the snapshot is accepted. This pins the documented boundary."""
    transport = _Transport([_page(_rows(1, 3000), 3000)])

    snapshot = _adapter(transport, page_size=200).fetch()

    assert len(snapshot.saas_rows) == 3000


def test_each_page_records_its_payload_digest():
    transport = _Transport([_page(_rows(1, 200), 400), _page(_rows(201, 200), 400)])

    snapshot = _adapter(transport).fetch()

    digests = [page.payload_digest for page in snapshot.page_evidence]
    assert all(isinstance(digest, str) and len(digest) == 64 for digest in digests)
    assert digests[0] != digests[1]


def test_non_overlapping_distinct_pages_are_accepted():
    transport = _Transport([_page(_rows(1, 200), 400), _page(_rows(201, 200), 400)])

    snapshot = _adapter(transport).fetch()

    assert _ids(snapshot.saas_rows) == [f"D{index}" for index in range(1, 401)]


# ---------------------------------------------------------------------------
# 3. Two-sided observation identity / timestamps / provability.
# ---------------------------------------------------------------------------


class _WallClock:
    def __init__(self, moments):
        self._moments = iter(moments)

    def __call__(self):
        return next(self._moments)


def test_fetch_records_per_side_observation_timestamps_and_provability():
    wall = _WallClock(
        [
            datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),  # saas start
            datetime(2026, 12, 5, 10, 0, 5, tzinfo=UTC),  # saas observed
            datetime(2026, 12, 5, 10, 0, 6, tzinfo=UTC),  # customer start
            datetime(2026, 12, 5, 10, 0, 20, tzinfo=UTC),  # customer observed
            datetime(2026, 12, 5, 10, 0, 21, tzinfo=UTC),  # snapshot observed
        ]
    )
    transport = _Transport([_page(_rows(1, 10), 10)])

    snapshot = _adapter(transport, wall_clock=wall).fetch()

    assert snapshot.saas_observed_at_utc == datetime(2026, 12, 5, 10, 0, 5, tzinfo=UTC)
    assert snapshot.customer_observed_at_utc == datetime(
        2026, 12, 5, 10, 0, 20, tzinfo=UTC
    )
    assert snapshot.cross_side_offset_seconds == pytest.approx(15.0)
    assert snapshot.observation_provable is True
    assert snapshot.saas_content_digest and snapshot.customer_content_digest


def test_excessive_cross_side_offset_marks_the_observation_unprovable():
    wall = _WallClock(
        [
            datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 5, 10, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 5, 10, 0, 2, tzinfo=UTC),
            datetime(2026, 12, 5, 10, 0, 30, tzinfo=UTC),
            datetime(2026, 12, 5, 10, 0, 31, tzinfo=UTC),
        ]
    )
    transport = _Transport([_page(_rows(1, 10), 10)])

    snapshot = _adapter(
        transport, wall_clock=wall, max_cross_side_offset_seconds=5.0
    ).fetch()

    assert snapshot.cross_side_offset_seconds == pytest.approx(29.0)
    assert snapshot.observation_provable is False


# ---------------------------------------------------------------------------
# 4. Discoverer: duplicate customer documentId + additive evidence.
# ---------------------------------------------------------------------------


def _fake_snapshot(
    *,
    customer_rows=(),
    provable=True,
    saas_observed_at=datetime(2026, 12, 5, 10, 0, 5, tzinfo=UTC),
    customer_observed_at=datetime(2026, 12, 5, 10, 0, 20, tzinfo=UTC),
):
    from app.services.cnnc_saas_snapshot_adapter import (
        AuthoritativeSnapshot,
        SnapshotPageEvidence,
    )

    return AuthoritativeSnapshot(
        observed_at_utc=datetime(2026, 12, 5, 10, 0, 21, tzinfo=UTC),
        saas_rows=(_row(1),),
        customer_rows=tuple(customer_rows),
        saas_count=1,
        customer_count=len(customer_rows),
        page_evidence=(
            SnapshotPageEvidence(
                "saas",
                1,
                1,
                1,
                payload_digest="a" * 64,
            ),
            SnapshotPageEvidence(
                "customer",
                1,
                len(customer_rows),
                len(customer_rows),
                payload_digest="b" * 64,
            ),
        ),
        source_label="fake",
        saas_started_at_utc=datetime(2026, 12, 5, 10, 0, 4, tzinfo=UTC),
        saas_observed_at_utc=saas_observed_at,
        customer_started_at_utc=datetime(2026, 12, 5, 10, 0, 6, tzinfo=UTC),
        customer_observed_at_utc=customer_observed_at,
        saas_content_digest="c" * 64,
        customer_content_digest="d" * 64,
        cross_side_offset_seconds=15.0,
        observation_provable=provable,
    )


class _FakeAdapter:
    cnnc_provider = None

    def __init__(self, snapshot):
        self._snapshot = snapshot

    def fetch(self, **_kwargs):
        return self._snapshot


def test_duplicate_customer_document_id_is_retryable_drift():
    adapter = _FakeAdapter(
        _fake_snapshot(
            customer_rows=(
                {"documentId": "D1", "fourCategoryId": "c"},
                {"documentId": "D2", "fourCategoryId": "c"},
                {"documentId": "D1", "fourCategoryId": "c"},
            )
        )
    )

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        snapshot_discoverer(adapter)(100.0)

    assert exc.value.side == "customer"
    assert "duplicate customer documentId" in exc.value.reason
    assert not isinstance(exc.value, RuntimeConfigurationError)


def test_unique_customer_documents_still_succeed():
    adapter = _FakeAdapter(
        _fake_snapshot(
            customer_rows=(
                {"documentId": "D1", "fourCategoryId": "c"},
                {"documentId": "D2", "fourCategoryId": "c"},
            )
        )
    )

    state = snapshot_discoverer(adapter)(100.0)

    assert state.complete is True


def test_discoverer_persists_additive_observation_evidence():
    adapter = _FakeAdapter(
        _fake_snapshot(
            customer_rows=({"documentId": "D1", "fourCategoryId": "c"},)
        )
    )

    state = snapshot_discoverer(adapter)(100.0)

    evidence = state.evidence
    assert evidence["saas_observed_at"] == "2026-12-05T10:00:05+00:00"
    assert evidence["customer_observed_at"] == "2026-12-05T10:00:20+00:00"
    assert evidence["cross_side_offset_seconds"] == 15.0
    assert evidence["saas_content_digest"] == "c" * 64
    assert evidence["customer_content_digest"] == "d" * 64
    assert evidence["snapshot_observation_provable"] is True
    assert evidence["unverifiable_total"] is True
    assert "count+page_payload_digest" in evidence["consistency_basis"]
    assert [page["payload_digest"] for page in evidence["pages"]] == ["a" * 64, "b" * 64]


def test_discoverer_marks_unprovable_observation():
    adapter = _FakeAdapter(
        _fake_snapshot(
            customer_rows=({"documentId": "D1", "fourCategoryId": "c"},),
            provable=False,
        )
    )

    state = snapshot_discoverer(adapter)(100.0)

    assert state.evidence["snapshot_observation_provable"] is False


# ---------------------------------------------------------------------------
# 5. Drift cause chain and redacted persisted diagnostics.
# ---------------------------------------------------------------------------


def test_drift_cause_chain_is_preserved_across_rounds():
    transport = _Transport(
        [
            _page(_rows(1, 200), 400),
            _page(_rows(201, 200), 401),  # round 1: count changed
            _page(_rows(1, 200), 400),
            _page([], 400),  # round 2: empty page before count
            _page(_rows(1, 300), 200),  # round 3: overrun
        ]
    )

    with pytest.raises(SnapshotConsistencyDrift) as exc:
        _adapter(transport).fetch()

    assert exc.value.reason == "pagination overrun"  # typed last cause preserved
    causes = list(exc.value.causes)
    assert len(causes) == 3
    assert "count changed" in causes[0]
    assert "empty page" in causes[1]
    assert "overrun" in causes[2]
    diagnostic = exc.value.diagnostic()
    assert "rounds=3" in diagnostic
    assert "count changed" in diagnostic and "empty page" in diagnostic


def test_safe_error_persists_redacted_drift_diagnostic():
    drift = SnapshotConsistencyDrift(
        "customer", "duplicate customer documentId: D1?token=do-not-store"
    )

    message = _safe_error(drift)

    assert message.startswith("SnapshotConsistencyDrift(")
    assert "customer" in message
    assert "duplicate customer documentId" in message
    assert "do-not-store" not in message


def test_safe_error_persists_exhausted_side_page_and_attempts():
    exhausted = SnapshotFetchExhausted("saas", 2, 3, 12.5, TimeoutError("late"))

    message = _safe_error(exhausted)

    assert message.startswith("SnapshotFetchExhausted(")
    assert "side=saas" in message
    assert "page=2" in message
    assert "attempts=3" in message


def test_safe_error_keeps_type_only_contract_for_unknown_errors():
    message = _safe_error(RuntimeError("https://service.invalid/path?token=do-not-store"))

    assert message == "RuntimeError"
    assert "do-not-store" not in message


# ---------------------------------------------------------------------------
# 6. Freeze gate: raw-content identity + unprovable-observation refusal.
# ---------------------------------------------------------------------------


def _seed_observation(store, date, rows, observed_at, evidence=None):
    lock = ProcessLock(store.path.with_name("seed.lock"))
    lock.acquire()
    token = store.acquire_lease(date, "seed", 60, process_lock=lock)
    try:
        store.ingest_snapshot(
            token,
            rows,
            observed_at,
            source_fingerprints=["shared-source"],
            customer_fingerprints=["shared-customer"],
            headers=["vCommodityId"],
            evidence=evidence or {"saas_count": len(rows), "customer_count": 0},
        )
    finally:
        store.release_lease(token)
        lock.release()


def test_stability_identity_requires_raw_content_hash_match(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    date = "2026-08-11"
    store.ensure_run(date)
    first = [_row(1, un_normalized_volatile="A")]
    second = [_row(1, un_normalized_volatile="B")]  # normalised fingerprint equal
    _seed_observation(store, date, first, "2026-08-11T09:50:00+00:00")
    _seed_observation(store, date, second, "2026-08-11T10:00:00+00:00")

    snapshots = store.list_snapshots(date)
    assert snapshots[0]["ordered_hash"] == snapshots[1]["ordered_hash"]
    assert snapshots[0]["content_hash"] != snapshots[1]["content_hash"]
    assert source_stability_seconds(store, date, snapshots[-1]) == 0.0


def _tick_config():
    return TickConfig(
        business_date="2026-08-11",
        runtime_budget_seconds=120,
        heavy_work_reserve_seconds=5,
        lease_ttl_seconds=90,
        cutoff_at=datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
    )


def _deps_for(rows, observed_at, evidence):
    def discover(_timeout):
        return DiscoveredState(
            observed_at=observed_at,
            headers=["vCommodityId"],
            rows=list(rows),
            source_fingerprints=["shared-source"] * len(rows),
            customer_fingerprints=["shared-customer"] * len(rows),
            evidence=evidence,
        )

    return TickDependencies(
        discover=discover,
        detail=lambda _row, _timeout: {
            "customerPrice": "10",
            "customerPriceStatus": "FOUND",
            "customerPriceSource": "DETAIL_REFERENCE_INFOS",
            "customerPriceWarning": "",
            "customerPriceEvidence": "x",
        },
        model_batch=lambda batch, _timeout: {
            index: {"match_result": "SAME"} for index, _row_value in enumerate(batch)
        },
        harvest=lambda _jobs, _timeout: {},
        wall_clock=lambda: datetime(2026, 8, 11, 10, 1, tzinfo=UTC),
    )


def _normal_evidence(count):
    return {
        "saas_count": count,
        "customer_count": 0,
        "snapshot_observation_provable": True,
    }


def test_freeze_gate_refuses_observation_marked_unprovable(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    rows = [_row(1)]
    run_incremental_tick(
        store,
        lock,
        _tick_config(),
        _deps_for(rows, datetime(2026, 8, 11, 9, 45, tzinfo=UTC), _normal_evidence(1)),
    )
    summary = run_incremental_tick(
        store,
        lock,
        _tick_config(),
        _deps_for(
            rows,
            datetime(2026, 8, 11, 10, 0, tzinfo=UTC),
            {
                "saas_count": 1,
                "customer_count": 0,
                "snapshot_observation_provable": False,
            },
        ),
        finalize=True,
    )

    assert summary.frozen_snapshot_id is None
    assert summary.outcome == "WAITING_SOURCE_COUNT"


def test_provable_stable_observation_still_freezes(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")
    rows = [_row(1)]
    run_incremental_tick(
        store,
        lock,
        _tick_config(),
        _deps_for(rows, datetime(2026, 8, 11, 9, 45, tzinfo=UTC), _normal_evidence(1)),
    )
    summary = run_incremental_tick(
        store,
        lock,
        _tick_config(),
        _deps_for(rows, datetime(2026, 8, 11, 10, 0, tzinfo=UTC), _normal_evidence(1)),
        finalize=True,
    )

    assert summary.frozen_snapshot_id is not None


# ---------------------------------------------------------------------------
# 7. Closeout retry budget: bounded passes + explicit exhausted state.
# ---------------------------------------------------------------------------


class _VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += seconds


def _run_closeout_probe(tmp_path, discover, **closeout_overrides):
    # Imported lazily: the closeout module imports the finalize workflow, which
    # other work packages may briefly leave mid-edit in this shared worktree.
    from app.services.incremental_audit_closeout import CloseoutConfig, run_closeout

    clock = _VirtualClock()
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "closeout.lock")
    deps = TickDependencies(
        discover=discover,
        detail=lambda _row, _timeout: {"customerPrice": "10"},
        model_batch=lambda batch, _timeout: {
            index: {"match_result": "SAME"} for index, _row_value in enumerate(batch)
        },
        harvest=lambda _jobs, _timeout: {},
        wall_clock=lambda: datetime(2026, 8, 11, 10, 1, tzinfo=UTC),
        monotonic=clock.monotonic,
    )
    values = {
        "wall_budget_seconds": 1680,
        "source_observation_interval_seconds": 300,
        "remote_sweep_interval_seconds": 10,
        "final_materialize_reserve_seconds": 120,
    }
    values.update(closeout_overrides)
    closeout = CloseoutConfig(**values)

    def materialize(*_args, **_kwargs):
        raise AssertionError("a persistently failing source must not materialize")

    return (
        run_closeout(
            store,
            lock,
            _tick_config(),
            deps,
            closeout,
            output_path=Path("final.xlsx"),
            materialize=materialize,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        ),
        clock,
    )


def test_persistent_snapshot_drift_retries_are_capped_and_marked_exhausted(tmp_path):
    calls = []

    def discover(_timeout):
        calls.append(len(calls))
        raise SnapshotConsistencyDrift("saas", "count changed during pagination")

    (summary, _publication, _blocked, _error), clock = _run_closeout_probe(
        tmp_path,
        discover,
        # Production pacing: sweeps are less frequent than observations, so
        # every pass while the source is failing is an observation attempt
        # (otherwise sweep-only passes would reset the failure streak).
        remote_sweep_interval_seconds=600,
    )

    assert len(calls) <= 3, "persistent drift must not consume the whole closeout window"
    assert summary.outcome == "FAILED", "exhaustion must stay loud (non-zero exit)"
    assert "retry_exhausted=true" in str(summary.error)
    assert "SnapshotConsistencyDrift" in str(summary.error)
    assert "stop:retry_exhausted" in " ".join(summary.phase_trace)
    assert clock.now < 1680


def test_retryable_transport_exhaustion_keeps_full_budget_behaviour(tmp_path):
    """Regression guard: the bounded drift rule must not shorten the historic
    transport-failure budget (existing closeout contract)."""

    calls = []

    def discover(_timeout):
        calls.append(len(calls))
        raise SnapshotFetchExhausted("saas", 1, 3, 5.0, TimeoutError("still down"))

    (summary, _publication, _blocked, _error), clock = _run_closeout_probe(
        tmp_path,
        discover,
        wall_budget_seconds=250,
        final_materialize_reserve_seconds=30,
        source_observation_interval_seconds=10,
    )

    assert len(calls) == 4
    assert summary.outcome == "CLOSEOUT_DEADLINE"
    assert "retry_exhausted" not in str(summary.error or "")


# ---------------------------------------------------------------------------
# 8. Atomicity invariants that must never regress.
# ---------------------------------------------------------------------------


def test_failed_discovery_never_publishes_a_partial_snapshot(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    lock = ProcessLock(tmp_path / "tick.lock")

    def discover(_timeout):
        raise SnapshotConsistencyDrift("saas", "count changed during pagination")

    deps = TickDependencies(
        discover=discover,
        wall_clock=lambda: datetime(2026, 8, 11, 10, 1, tzinfo=UTC),
    )
    summary = run_incremental_tick(store, lock, _tick_config(), deps)

    assert summary.outcome == "FAILED"
    assert "SnapshotConsistencyDrift" in str(summary.error)
    assert store.list_snapshots("2026-08-11") == []


def test_frozen_snapshot_refuses_new_observation_membership(tmp_path):
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    date = "2026-08-11"
    store.ensure_run(date)
    token = store.acquire_lease(date, "probe", 600)
    seeded = store.ingest_snapshot(
        token,
        [_row(1)],
        "2026-08-11T09:50:00+00:00",
        headers=["vCommodityId"],
        evidence={"saas_count": 1, "customer_count": 0},
    )
    store.freeze_snapshot(token, int(seeded["snapshot"]["id"]))
    try:
        store.ingest_snapshot(
            token,
            [_row(2)],
            "2026-08-11T10:00:00+00:00",
            headers=["vCommodityId"],
            evidence={"saas_count": 1, "customer_count": 0},
        )
        raise AssertionError("frozen run accepted new membership")
    except FrozenSnapshotConflict:
        pass
    finally:
        store.release_lease(token)
