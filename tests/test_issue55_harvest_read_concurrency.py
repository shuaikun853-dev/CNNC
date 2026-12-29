"""Issue #55 P1: batch-bridge harvest read-only concurrency (≤3 lanes).

These tests are written FIRST (RED on the serial HEAD implementation):

* the current ``batch_zhaoshang_bridge.harvest`` closure iterates every job in
  one thread, so a fake adapter can never observe two overlapping reads;
* the concurrency knob (``ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY``) and the
  durable per-pass read stats do not exist yet.

Safety scope of the change under test: only the read-only part of a batch
harvest may overlap.  ``SUBMIT_UNKNOWN`` reconciliation and
``PRIORITY_PENDING`` priority writes stay strictly serial and keep their
original order; creation/submit are untouched.  Every fake HTTP/adapter below
is local - no real network, SQL or store write is performed by a worker.
"""

from __future__ import annotations

import json
import threading
import time

import pytest

import app.services.incremental_audit_runtime as runtime_module
from app.services.batch_sql_result_adapter import (
    ALLOWED_MALLS,
    BatchResultStatus,
    BatchSqlResult,
)
from app.services.batch_zhaoshang_adapter import (
    BatchProgressStatus,
    BatchReconcileOutcome,
    BatchReconcileStatus,
    CnncBatchZhaoshangAdapter,
    PreparedBatchJob,
)
from app.services.batch_zhaoshang_priority import (
    BatchMaterializationProbe,
    BatchMaterializationStatus,
    BatchPriorityAttempt,
    BatchPriorityAttemptStatus,
    BatchPriorityOutcome,
    BatchPriorityStatus,
)
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import (
    RuntimeConfigurationError,
    batch_zhaoshang_bridge,
    runtime_paths,
)
from app.services.legacy_zhaoshang_adapter import CrawlRequest
from app.workflows.incremental_price_audit import (
    TickBudget,
    TickConfig,
    TickDependencies,
    _harvest_batch,
)

HARVEST_READ_CONCURRENCY_ENV = "ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY"
# Read-only result conversion only accepts the production mall allowlist, so the
# fixtures must use real mall keys (the fake HTTP adapter never leaves the box).
ALLOWED_TEST_MALLS = tuple(sorted(ALLOWED_MALLS))
assert len(ALLOWED_TEST_MALLS) >= 12


# ---------------------------------------------------------------------------
# Fake adapters / fixtures
# ---------------------------------------------------------------------------


class _LegacyStub:
    """The batch harvest must never need the legacy create adapter."""

    def request_from_saas_row(self, _row, *, backend_version):
        return None


def _prepare_jobs(malls: list[str]) -> list[PreparedBatchJob]:
    requests: list[CrawlRequest] = []
    source_ids: list[str] = []
    for index, mall in enumerate(malls):
        requests.append(
            CrawlRequest(
                mall,
                f"{mall}-source",
                f"{mall}-name",
                f"{mall}-sku-{index}",
                f"https://{mall}.example/item-{index}",
                "batch-url-v1",
            )
        )
        source_ids.append(f"{mall}-doc-{index}")
    plan = CnncBatchZhaoshangAdapter.prepare_jobs(
        "2026-08-11", requests, source_ids=source_ids
    )
    return list(plan.jobs)


def _durable(
    prepared: PreparedBatchJob,
    *,
    job_id: int,
    crawl_id: int,
    state: str = "RUNNING",
    remote_identity: str | None = None,
) -> dict:
    return {
        "id": job_id,
        "logical_key": prepared.logical_job_key,
        "mall_key": prepared.mall_key,
        "task_name": prepared.task_name,
        "payload_hash": prepared.payload_sha256,
        "payload_json": json.dumps(prepared.durable_payload()),
        "state": state,
        "remote_identity": (
            remote_identity
            if remote_identity is not None
            else prepared.remote_identity.durable_value()
        ),
        "crawl_work": [
            {
                "id": crawl_id,
                "mall_key": prepared.mall_key,
                "source_id": prepared.source_ids[0],
                "sku_id": prepared.requests[0].sku_id,
                "exact_url": prepared.requests[0].url,
                "backend_version": "batch-url-v1",
            }
        ],
    }


def _progress_payload(*, completed: bool = True) -> dict:
    return {
        "rspCode": "0000",
        "success": True,
        "totalCount": 1,
        "completedCount": 1 if completed else 0,
        "pendingCount": 0 if completed else 1,
        "runningCount": 0,
        "failedCount": 0,
        "pendingStoreCount": 0,
    }


def _default_probe(prepared: PreparedBatchJob, _timeout: float) -> BatchMaterializationProbe:
    return BatchMaterializationProbe(
        BatchMaterializationStatus.MATERIALIZED,
        "central_control_sub",
        tuple(
            {
                "exec_num": execute_number,
                "mall": prepared.mall_key,
                "is_valid": 1,
                "task_status": "02",
            }
            for execute_number in prepared.execute_numbers
        ),
        prepared.expected_count,
        prepared.expected_count,
    )


class _ScriptedResults:
    """Deterministic read-only result adapter: one distinct price per mall."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...], float | None]] = []

    def fetch_batch_results(self, mall, targets, *, timeout_seconds=None):
        self.calls.append((mall, tuple(t.execute_number for t in targets), timeout_seconds))
        price = f"{len(mall) % 9 + 1}.{sum(ord(ch) for ch in mall) % 100:02d}"
        return tuple(
            BatchSqlResult(
                execute_number=target.execute_number,
                status=BatchResultStatus.FOUND,
                price=price,
                title=f"exact title {mall}",
                comment="9",
            )
            for target in targets
        )


def _make_harvest(
    tmp_path,
    prepared_jobs: list[PreparedBatchJob],
    *,
    read_concurrency: int | None = None,
    get_json=None,
    priority_runner=None,
    result_adapter=None,
    probe=_default_probe,
    monotonic=None,
    read_stats=None,
    reconcile_unknown=None,
):
    paths = runtime_paths("2026-08-11", tmp_path / "runtime")
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    batch = CnncBatchZhaoshangAdapter(
        write_enabled=False,
        get_json=get_json or (lambda _url, _params, _timeout: (200, _progress_payload())),
    )
    if reconcile_unknown is not None:
        batch.reconcile_unknown = reconcile_unknown
    kwargs = {}
    if read_concurrency is not None:
        kwargs["read_concurrency"] = read_concurrency
    if read_stats is not None:
        kwargs["read_stats"] = read_stats
    if monotonic is not None:
        kwargs["monotonic"] = monotonic
    _propose, _finalize, _submit, harvest = batch_zhaoshang_bridge(
        batch,
        _LegacyStub(),
        paths=paths,
        business_date="2026-08-11",
        priority_runner=priority_runner,
        result_adapter=result_adapter or _ScriptedResults(),
        materialization_probe_runner=probe,
        **kwargs,
    )
    return harvest


class _FakeClock:
    def __init__(self) -> None:
        self._value = 0.0
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self._value

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._value += seconds


class _InFlightGate:
    """Records the true number of simultaneously active read lanes."""

    def __init__(self, expected_lanes: int, *, barrier_timeout: float = 2.0) -> None:
        self._lock = threading.Lock()
        self._expected_lanes = expected_lanes
        self._barrier = threading.Barrier(expected_lanes)
        self._barrier_timeout = barrier_timeout
        self.in_flight = 0
        self.peak = 0
        self.starts: list[float] = []
        self.ends: list[float] = []

    def enter(self) -> None:
        with self._lock:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            self.starts.append(time.monotonic())

    def leave(self) -> None:
        with self._lock:
            self.in_flight -= 1
            self.ends.append(time.monotonic())

    def rendezvous(self) -> None:
        self._barrier.wait(timeout=self._barrier_timeout)


# ---------------------------------------------------------------------------
# 1. Three independent malls really overlap (peak lanes == 3)
# ---------------------------------------------------------------------------


def test_three_independent_malls_overlap_reads_at_most_three_way(tmp_path) -> None:
    jobs = _prepare_jobs(["jd", "mymro", "ofs"])
    gate = _InFlightGate(3)
    timeouts: dict[str, float] = {}
    lock = threading.Lock()

    def get_json(_url, params, timeout_seconds):
        batch = params["batchNumber"]
        with lock:
            timeouts[batch] = timeout_seconds
        gate.enter()
        try:
            gate.rendezvous()
            return 200, _progress_payload()
        finally:
            gate.leave()

    harvest = _make_harvest(tmp_path, jobs, get_json=get_json)
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]

    evidence = harvest(durables, 10.0)

    assert gate.peak == 3, f"expected 3 overlapping read lanes, observed {gate.peak}"
    assert set(evidence) == {1, 2, 3}
    for index, job in enumerate(jobs):
        result = evidence[index + 1]
        assert result["state"] == "COMPLETED"
        assert result["remote_identity"] == job.remote_identity.durable_value()
        assert set(result["crawl_results"]) == {index + 101}
    # Every lane received only residual time from the one shared deadline.
    assert all(0.0 < value <= 10.0 for value in timeouts.values())


# ---------------------------------------------------------------------------
# 2. Serial (1 lane) and concurrent (3 lanes) evidence maps are identical
# ---------------------------------------------------------------------------


def test_serial_and_three_lane_evidence_maps_are_identical(tmp_path) -> None:
    malls = ["jd", "mymro", "ofs", "nbdeli"]
    jobs = _prepare_jobs(malls)
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]

    serial = _make_harvest(
        tmp_path / "serial", jobs, read_concurrency=1
    )(durables, 10.0)
    concurrent = _make_harvest(
        tmp_path / "concurrent", jobs, read_concurrency=3
    )(durables, 10.0)

    assert serial == concurrent
    assert set(serial) == set(concurrent) == {1, 2, 3, 4}
    for index, job in enumerate(jobs):
        assert serial[index + 1]["state"] == "COMPLETED"
        assert set(serial[index + 1]["crawl_results"]) == {index + 101}


# ---------------------------------------------------------------------------
# 3. One mall failing/timing out must not block or corrupt the others
# ---------------------------------------------------------------------------


def test_one_failing_mall_is_isolated_to_its_own_evidence(tmp_path) -> None:
    jobs = _prepare_jobs(["jd", "mymro", "ofs"])
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]
    failing_batch = jobs[1].batch_number
    survivors = _InFlightGate(2)
    stats: dict[str, int] = {}

    def get_json(_url, params, _timeout):
        if params["batchNumber"] == failing_batch:
            raise RuntimeError("mall query exploded")
        survivors.enter()
        try:
            survivors.rendezvous()
            return 200, _progress_payload()
        finally:
            survivors.leave()

    harvest = _make_harvest(
        tmp_path, jobs, get_json=get_json, read_stats=stats
    )
    evidence = harvest(durables, 10.0)

    assert survivors.peak == 2, "the two surviving malls must overlap"
    assert evidence[1]["state"] == "COMPLETED"
    assert evidence[3]["state"] == "COMPLETED"
    assert evidence[1]["crawl_results"].keys() == {101}
    assert evidence[3]["crawl_results"].keys() == {103}
    failing = evidence[2]
    assert failing["state"] == "RUNNING"
    assert failing["retryable_error"] == "batch harvest read failed: RuntimeError"
    assert failing["remote_identity"] == jobs[1].remote_identity.durable_value()
    assert "crawl_results" not in failing
    assert stats["read_jobs"] == 3
    assert stats["errors"] == 1
    assert stats["peak_inflight"] == 2


# ---------------------------------------------------------------------------
# 4. One absolute deadline; residual-only sub-timeouts; deferred unstarted jobs
# ---------------------------------------------------------------------------


def test_later_lanes_only_see_the_residual_of_one_absolute_deadline(tmp_path) -> None:
    jobs = _prepare_jobs(list(ALLOWED_TEST_MALLS[:6]))
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]
    wave1 = {job.batch_number for job in jobs[:3]}
    barrier = threading.Barrier(3)
    clock = _FakeClock()
    advance_lock = threading.Lock()
    advanced = {"done": False}
    timeouts: dict[str, float] = {}
    timeout_lock = threading.Lock()
    gate = _InFlightGate(3)

    def get_json(_url, params, timeout_seconds):
        batch = params["batchNumber"]
        with timeout_lock:
            timeouts[batch] = timeout_seconds
        if batch in wave1:
            gate.enter()
            try:
                barrier.wait(timeout=2.0)
                with advance_lock:
                    if not advanced["done"]:
                        advanced["done"] = True
                        clock.advance(6.0)
            finally:
                gate.leave()
        return 200, _progress_payload()

    harvest = _make_harvest(tmp_path, jobs, get_json=get_json, monotonic=clock.monotonic)
    evidence = harvest(durables, 10.0)

    assert set(evidence) == {1, 2, 3, 4, 5, 6}
    assert all(evidence[job_id]["state"] == "COMPLETED" for job_id in evidence)
    wave1_timeouts = [timeouts[job.batch_number] for job in jobs[:3]]
    wave2_timeouts = [timeouts[job.batch_number] for job in jobs[3:]]
    assert wave1_timeouts == pytest.approx([10.0, 10.0, 10.0], abs=0.05)
    # The second wave started after 6s were already consumed: it can only see
    # the 4s residual, never a fresh 10s timeout.
    assert wave2_timeouts == pytest.approx([4.0, 4.0, 4.0], abs=0.05)
    assert clock.monotonic() <= 10.0


def test_exhausted_deadline_marks_unstarted_jobs_exactly_deferred(tmp_path) -> None:
    jobs = _prepare_jobs(list(ALLOWED_TEST_MALLS[:9]))
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]
    wave1 = {job.batch_number for job in jobs[:3]}
    barrier = threading.Barrier(3)
    clock = _FakeClock()
    advance_lock = threading.Lock()
    advanced = {"done": False}

    def get_json(_url, params, _timeout):
        if params["batchNumber"] in wave1:
            barrier.wait(timeout=2.0)
            with advance_lock:
                if not advanced["done"]:
                    advanced["done"] = True
                    clock.advance(11.0)  # jump past the single 10s deadline
        return 200, _progress_payload()

    harvest = _make_harvest(tmp_path, jobs, get_json=get_json, monotonic=clock.monotonic)
    evidence = harvest(durables, 10.0)

    assert set(evidence) == set(range(1, 10))
    deferred = sorted(job_id for job_id, value in evidence.items() if value == {"deferred": True})
    assert deferred == list(range(4, 10))
    for job_id in range(1, 4):
        assert evidence[job_id]["retryable_error"] == "batch harvest read failed: TimeoutError"


def test_join_is_bounded_by_the_absolute_deadline_not_by_hung_lanes(tmp_path) -> None:
    jobs = _prepare_jobs(list(ALLOWED_TEST_MALLS[:6]))
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]

    def get_json(_url, _params, _timeout):
        time.sleep(0.4)  # ignores its own bounded timeout on purpose
        return 200, _progress_payload()

    harvest = _make_harvest(tmp_path, jobs, get_json=get_json)
    started = time.monotonic()
    evidence = harvest(durables, 0.25)
    elapsed = time.monotonic() - started

    assert set(evidence) == set(range(1, 7))
    # An unbounded join of two 0.4s waves would take >= 0.8s.
    assert elapsed < 0.6, f"harvest join exceeded its deadline: {elapsed:.3f}s"
    assert sum(1 for value in evidence.values() if value == {"deferred": True}) >= 1


# ---------------------------------------------------------------------------
# 5. Identity mismatch stays per-job and is never keyed to another job
# ---------------------------------------------------------------------------


def test_identity_conflict_is_per_job_and_never_cross_keyed(tmp_path) -> None:
    jobs = _prepare_jobs(["jd", "mymro", "ofs"])
    gate = _InFlightGate(2)
    query_calls: list[str] = []
    query_lock = threading.Lock()
    bad_identity = json.loads(jobs[1].remote_identity.durable_value())
    bad_identity["mallLogo"] = jobs[2].mall_key  # wrong mall bound to job 2
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]
    durables[1]["remote_identity"] = json.dumps(bad_identity, sort_keys=True)

    def get_json(_url, params, _timeout):
        with query_lock:
            query_calls.append(params["batchNumber"])
        gate.enter()
        try:
            gate.rendezvous()
            return 200, _progress_payload()
        finally:
            gate.leave()

    harvest = _make_harvest(tmp_path, jobs, get_json=get_json)
    evidence = harvest(durables, 10.0)

    assert gate.peak == 2
    assert evidence[1]["state"] == "COMPLETED"
    assert evidence[3]["state"] == "COMPLETED"
    assert evidence[1]["crawl_results"].keys() == {101}
    assert evidence[3]["crawl_results"].keys() == {103}
    assert evidence[2] == {"manual_error": "batch result identity conflict"}
    assert jobs[1].batch_number not in query_calls
    assert sorted(query_calls) == sorted([jobs[0].batch_number, jobs[2].batch_number])


# ---------------------------------------------------------------------------
# 6. PRIORITY_PENDING writes stay strictly serial and in original order
# ---------------------------------------------------------------------------


def test_priority_writes_stay_serial_and_ordered_while_reads_overlap(tmp_path) -> None:
    priority_malls = ["pm1", "pm2", "pm3"]
    read_malls = list(ALLOWED_TEST_MALLS[:3])
    priority_jobs = _prepare_jobs(priority_malls)
    read_jobs = _prepare_jobs(read_malls)
    priority_durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101, state="PRIORITY_PENDING")
        for index, job in enumerate(priority_jobs)
    ]
    read_durables = [
        _durable(job, job_id=index + 11, crawl_id=index + 111)
        for index, job in enumerate(read_jobs)
    ]
    jobs = priority_durables + read_durables
    gate = _InFlightGate(3)
    priority_calls: list[dict] = []
    priority_lock = threading.Lock()

    def priority_runner(prepared_job, _timeout):
        started = time.monotonic()
        time.sleep(0.01)
        with priority_lock:
            priority_calls.append(
                {
                    "mall": prepared_job.mall_key,
                    "start": started,
                    "end": time.monotonic(),
                }
            )
        return BatchPriorityAttempt(
            BatchPriorityAttemptStatus.CONFIRMED,
            BatchMaterializationStatus.MATERIALIZED,
            BatchPriorityOutcome(
                BatchPriorityStatus.CONFIRMED,
                "central_control_sub",
                1,
                1,
                1,
                0,
                0,
                (1,),
            ),
        )

    def get_json(_url, _params, _timeout):
        gate.enter()
        try:
            gate.rendezvous()
            return 200, _progress_payload()
        finally:
            gate.leave()

    harvest = _make_harvest(tmp_path, priority_jobs + read_jobs, get_json=get_json, priority_runner=priority_runner)
    evidence = harvest(jobs, 15.0)

    assert [call["mall"] for call in priority_calls] == priority_malls
    for previous, current in zip(priority_calls, priority_calls[1:]):
        assert current["start"] >= previous["end"], "priority writes overlapped"
    assert gate.peak == 3, "read-only jobs must still overlap 3-way"
    for index in range(3):
        assert evidence[index + 1]["state"] == "SUBMITTED"
        assert evidence[index + 11]["state"] == "COMPLETED"
    assert set(evidence) == set(range(1, 4)) | set(range(11, 14))


# ---------------------------------------------------------------------------
# 7. SUBMIT_UNKNOWN reconcile stays serial and precedes the read fan-out
# ---------------------------------------------------------------------------


def test_submit_unknown_reconcile_is_serial_before_read_fan_out(tmp_path) -> None:
    unknown_malls = ["um1", "um2"]
    read_malls = list(ALLOWED_TEST_MALLS[:3])
    unknown_jobs = _prepare_jobs(unknown_malls)
    read_jobs = _prepare_jobs(read_malls)
    unknown_durables = [
        _durable(
            job,
            job_id=index + 1,
            crawl_id=index + 101,
            state="SUBMIT_UNKNOWN",
            remote_identity="",
        )
        for index, job in enumerate(unknown_jobs)
    ]
    read_durables = [
        _durable(job, job_id=index + 11, crawl_id=index + 111)
        for index, job in enumerate(read_jobs)
    ]
    events: list[tuple[str, float, float]] = []
    events_lock = threading.Lock()
    reconcile_order: list[str] = []
    gate = _InFlightGate(3)

    def reconcile_unknown(prepared_job, *, timeout_seconds):
        started = time.monotonic()
        time.sleep(0.02)
        with events_lock:
            reconcile_order.append(prepared_job.mall_key)
            events.append(("reconcile", started, time.monotonic()))
        return BatchReconcileOutcome(
            BatchReconcileStatus.FOUND,
            remote_identity=prepared_job.remote_identity,
        )

    def get_json(_url, params, _timeout):
        started = time.monotonic()
        with events_lock:
            events.append(("read", started, time.monotonic()))
        gate.enter()
        try:
            gate.rendezvous()
            return 200, _progress_payload()
        finally:
            gate.leave()

    harvest = _make_harvest(
        tmp_path,
        unknown_jobs + read_jobs,
        get_json=get_json,
        reconcile_unknown=reconcile_unknown,
    )
    evidence = harvest(unknown_durables + read_durables, 15.0)

    assert reconcile_order == unknown_malls
    assert gate.peak == 3
    for index in range(2):
        assert evidence[index + 1]["state"] == "PRIORITY_PENDING"
    for index in range(3):
        assert evidence[index + 11]["state"] == "COMPLETED"


# ---------------------------------------------------------------------------
# 8. Config validation: default 3, allowed 1..3, invalid values fail closed
# ---------------------------------------------------------------------------


def test_read_concurrency_config_is_validated_and_fails_closed() -> None:
    resolver = runtime_module._runtime_batch_harvest_read_concurrency_from

    assert resolver({}) == 3
    assert resolver({HARVEST_READ_CONCURRENCY_ENV: ""}) == 3
    assert resolver({HARVEST_READ_CONCURRENCY_ENV: "1"}) == 1
    assert resolver({HARVEST_READ_CONCURRENCY_ENV: "2"}) == 2
    assert resolver({HARVEST_READ_CONCURRENCY_ENV: "3"}) == 3
    assert resolver({HARVEST_READ_CONCURRENCY_ENV: " 2 "}) == 2
    for invalid in ("0", "4", "-1", "abc", "1.5", "2.0"):
        with pytest.raises(RuntimeConfigurationError):
            resolver({HARVEST_READ_CONCURRENCY_ENV: invalid})


def test_bridge_rejects_out_of_range_concurrency(tmp_path) -> None:
    jobs = _prepare_jobs(["jd"])
    with pytest.raises(RuntimeConfigurationError):
        _make_harvest(tmp_path / "bad-high", jobs, read_concurrency=4)
    with pytest.raises(RuntimeConfigurationError):
        _make_harvest(tmp_path / "bad-low", jobs, read_concurrency=0)
    for allowed in (1, 2, 3):
        _make_harvest(tmp_path / f"ok-{allowed}", jobs, read_concurrency=allowed)


@pytest.fixture
def offline_resource_root(tmp_path, monkeypatch):
    """Build-time dependency composition must stay completely offline."""
    import socket

    root = tmp_path / "offline-project-data"
    root.mkdir()
    for name in (
        "latest_saas_sameAudit_queryAll.curl",
        "latest_cnnc_query.curl",
        "detail_request.curl",
    ):
        (root / name).write_text(
            "curl https://fixture.invalid/query --data-raw '{}'", encoding="utf-8"
        )
    (root / "model.env").write_text(
        "TITLE_MATCH_MODEL_API_KEY=offline-placeholder\n"
        "TITLE_MATCH_MODEL_BASE_URL=https://fixture.invalid/v1\n"
        "TITLE_MATCH_MODEL_NAME=offline-model\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_module, "PROJECT_DATA_ROOT", root)
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *args, **kwargs: pytest.fail("offline test attempted network"),
    )
    return root


def test_builders_wire_the_validated_env_setting(tmp_path, monkeypatch, offline_resource_root) -> None:
    captured: dict[str, object] = {}
    real_bridge = runtime_module.batch_zhaoshang_bridge

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return real_bridge(*args, **kwargs)

    monkeypatch.setattr(runtime_module, "batch_zhaoshang_bridge", spy)
    monkeypatch.setenv(HARVEST_READ_CONCURRENCY_ENV, "2")
    paths = runtime_paths("2026-08-11", tmp_path / "runtime")
    paths.run_dir.mkdir(parents=True)
    dependencies = runtime_module.build_default_dependencies(
        enable_zhaoshang=False,
        zhaoshang_backend="batch",
        paths=paths,
        business_date="2026-08-11",
    )
    assert captured["read_concurrency"] == 2
    assert dependencies.harvest_read_stats is captured["read_stats"]

    captured.clear()
    drain = runtime_module.build_drain_dependencies(
        zhaoshang_backend="batch",
        paths=paths,
        business_date="2026-08-11",
    )
    assert captured["read_concurrency"] == 2
    assert drain.harvest_read_stats is captured["read_stats"]


@pytest.mark.parametrize("invalid", ["0", "4", "-1", "abc"])
def test_builders_reject_invalid_env_setting(tmp_path, monkeypatch, offline_resource_root, invalid) -> None:
    monkeypatch.setenv(HARVEST_READ_CONCURRENCY_ENV, invalid)
    paths = runtime_paths("2026-08-11", tmp_path / "runtime")
    paths.run_dir.mkdir(parents=True)
    with pytest.raises(RuntimeConfigurationError):
        runtime_module.build_default_dependencies(
            enable_zhaoshang=False,
            zhaoshang_backend="batch",
            paths=paths,
            business_date="2026-08-11",
        )
    with pytest.raises(RuntimeConfigurationError):
        runtime_module.build_drain_dependencies(
            zhaoshang_backend="batch",
            paths=paths,
            business_date="2026-08-11",
        )


# ---------------------------------------------------------------------------
# 9. High job count merges every job id exactly once under 3 lanes
# ---------------------------------------------------------------------------


def test_twelve_jobs_three_lanes_merge_every_id_exactly_once(tmp_path) -> None:
    malls = list(ALLOWED_TEST_MALLS[:12])
    jobs = _prepare_jobs(malls)
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]
    gate = _InFlightGate(3)

    def get_json(_url, _params, _timeout):
        gate.enter()
        try:
            gate.rendezvous()
            return 200, _progress_payload()
        finally:
            gate.leave()

    harvest = _make_harvest(tmp_path, jobs, get_json=get_json)
    evidence = harvest(durables, 20.0)

    assert set(evidence) == set(range(1, 13))
    assert len(evidence) == 12
    assert gate.peak == 3
    assert all(isinstance(key, int) for key in evidence)
    for index, job in enumerate(jobs):
        result = evidence[index + 1]
        assert result["state"] == "COMPLETED"
        assert set(result["crawl_results"]) == {index + 101}
        assert result["remote_identity"] == job.remote_identity.durable_value()


# ---------------------------------------------------------------------------
# 10. Integration through _harvest_batch: counters + deferred claim release
# ---------------------------------------------------------------------------


def _seed_remote_job(store, token, index: int, *, state: str = "SUBMITTED") -> dict:
    intent = store.prepare_remote_intent(
        token,
        f"job-{index}",
        f"task-{index}",
        f"payload-{index}",
        mall_key=f"mall-{index}",
    )
    store.claim_remote_submission(token, int(intent["id"]))
    return store.reconcile_remote_job(
        token,
        int(intent["id"]),
        remote_identity=f"remote-{index}",
        state=state,
    )


def _tick_config() -> TickConfig:
    return TickConfig(
        business_date="2026-08-11",
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=5,
        lease_ttl_seconds=60,
        harvest_batch_size=6,
    )


def test_harvest_batch_records_read_stats_and_releases_deferred_claims(tmp_path) -> None:
    store = DailyAuditStore(tmp_path / "state.sqlite")
    store.ensure_run("2026-08-11")
    clock = _FakeClock()
    token = store.acquire_lease("2026-08-11", "seed", 60)
    try:
        seeded = [_seed_remote_job(store, token, index) for index in range(1, 4)]
        jobs = store.list_remote_jobs(token)
    finally:
        store.release_lease(token)
    assert len(seeded) == 3

    stats: dict[str, int] = {}
    results_by_id = {
        1: {"state": "COMPLETED", "remote_identity": "remote-1", "crawl_results": {}},
        2: {"state": "RUNNING", "remote_identity": "remote-2"},
        3: {"deferred": True},
    }

    def harvest(batch_jobs, _timeout):
        stats.update(
            {
                "read_jobs": 2,
                "lanes": 2,
                "peak_inflight": 2,
                "deferred": 1,
                "errors": 1,
                "wall_ms": 123,
            }
        )
        return {int(job["id"]): dict(results_by_id[int(job["id"])]) for job in batch_jobs}

    deps = TickDependencies(discover=lambda _timeout: pytest.fail("discover must not run"), harvest=harvest)
    deps.harvest_read_stats = stats
    budget = TickBudget(
        started_at=clock.monotonic(),
        total_seconds=60.0,
        reserve_seconds=5.0,
        monotonic=clock.monotonic,
    )
    counters: dict[str, int] = {}
    token = store.acquire_lease("2026-08-11", "harvest", 60)
    try:
        swept = _harvest_batch(
            store, token, deps, budget, counters, _tick_config(), jobs
        )
    finally:
        store.release_lease(token)

    assert swept == {1, 2, 3}
    assert counters["harvest_read_jobs"] == 2
    assert counters["harvest_read_lanes"] == 2
    assert counters["harvest_read_peak_inflight"] == 2
    assert counters["harvest_read_deferred"] == 1
    assert counters["harvest_read_errors"] == 1
    assert counters["harvest_read_wall_ms"] == 123
    assert counters["harvest_batches"] == 1
    assert counters["harvest_swept"] == 3

    verify = DailyAuditStore(tmp_path / "state.sqlite")
    token = verify.acquire_lease("2026-08-11", "verify", 60)
    try:
        deferred_job = verify.get_remote_job(3)
        assert deferred_job is not None
        assert deferred_job["state"] == "SUBMITTED"
        assert deferred_job["harvest_attempts"] == 0, "deferred claim must be refunded"
        assert verify.get_remote_job(1)["state"] == "COMPLETED"
        assert verify.get_remote_job(2)["state"] == "RUNNING"
    finally:
        verify.release_lease(token)

    # The refunded claim is immediately reusable: a second pass can claim it.
    second_stats: dict[str, int] = {}
    second_pass = {3: {"state": "RUNNING", "remote_identity": "remote-3"}}

    def harvest_second(batch_jobs, _timeout):
        second_stats.update({"read_jobs": 1, "lanes": 1, "peak_inflight": 1, "deferred": 0, "errors": 0, "wall_ms": 5})
        return {int(job["id"]): dict(second_pass[int(job["id"])]) for job in batch_jobs}

    deps.harvest = harvest_second
    deps.harvest_read_stats = second_stats
    counters_second: dict[str, int] = {}
    token = store.acquire_lease("2026-08-11", "harvest-2", 60)
    try:
        second_jobs = [job for job in store.list_remote_jobs(token) if int(job["id"]) == 3]
        assert second_jobs
        _harvest_batch(store, token, deps, budget, counters_second, _tick_config(), second_jobs)
    finally:
        store.release_lease(token)
    assert counters_second["harvest_read_jobs"] == 1
    assert counters_second["harvest_read_deferred"] == 0
    token = verify.acquire_lease("2026-08-11", "verify-2", 60)
    try:
        assert verify.get_remote_job(3)["harvest_attempts"] == 1
    finally:
        verify.release_lease(token)


# ---------------------------------------------------------------------------
# Measurement helper (evidence for the audit doc)
# ---------------------------------------------------------------------------


def test_measure_serial_vs_three_lane_wall_time(tmp_path, capsys) -> None:
    malls = list(ALLOWED_TEST_MALLS[:6])
    jobs = _prepare_jobs(malls)
    durables = [
        _durable(job, job_id=index + 1, crawl_id=index + 101)
        for index, job in enumerate(jobs)
    ]

    def make_sleeping_get_json(delay):
        def get_json(_url, _params, _timeout):
            time.sleep(delay)
            return 200, _progress_payload()

        return get_json

    starts = time.monotonic()
    serial = _make_harvest(
        tmp_path / "measure-serial",
        jobs,
        read_concurrency=1,
        get_json=make_sleeping_get_json(0.08),
    )(durables, 20.0)
    serial_wall = time.monotonic() - starts
    starts = time.monotonic()
    concurrent = _make_harvest(
        tmp_path / "measure-concurrent",
        jobs,
        read_concurrency=3,
        get_json=make_sleeping_get_json(0.08),
    )(durables, 20.0)
    concurrent_wall = time.monotonic() - starts

    assert serial == concurrent
    assert all(value["state"] == "COMPLETED" for value in serial.values())
    with capsys.disabled():
        print(
            f"\nMEASURE harvest_read: serial_1_lane={serial_wall:.3f}s "
            f"concurrent_3_lanes={concurrent_wall:.3f}s speedup={serial_wall / concurrent_wall:.2f}x"
        )
    assert concurrent_wall < serial_wall * 0.75, (
        f"3-lane harvest did not speed up reads: serial={serial_wall:.3f}s "
        f"concurrent={concurrent_wall:.3f}s"
    )
