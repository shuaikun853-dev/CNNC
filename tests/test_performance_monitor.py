"""Performance dashboard projection: derived, read-only and honest about gaps."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
from app.services.performance_monitor import (
    _bottleneck_text,
    _model_section,
    build_performance_snapshot,
)

DATE = "2026-08-11"


def test_model_metrics_are_derived_from_the_call_audit_without_double_counting(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    records = [
        {
            "kind": "model_call",
            "ts": "2026-12-17T10:00:00+00:00",
            "outcome": "ok",
            "http_status": 200,
            "duration_ms": 1000.0,
            "batch_key": "b1",
            "slot_wait_ms": 5.0,
        },
        {
            "kind": "model_call",
            "ts": "2026-12-17T10:00:00+00:00",
            "outcome": "ok",
            "http_status": 200,
            "duration_ms": 1000.0,
            "batch_key": "b2",
            "slot_wait_ms": 10.0,
        },
        {
            "kind": "model_call",
            "ts": "2026-12-17T10:00:01+00:00",
            "outcome": "rate_limited",
            "http_status": 429,
            "duration_ms": 500.0,
            "batch_key": "b3",
            "slot_wait_ms": 20.0,
            "error_type": "HTTPError",
        },
        {
            "kind": "model_call",
            "ts": "2026-12-17T10:00:02+00:00",
            "outcome": "error",
            "duration_ms": 300.0,
            "batch_key": "b1",
            "slot_wait_ms": 30.0,
            "error_type": "TimeoutError",
        },
        {"kind": "model_batch", "ts": "2026-12-17T10:00:02+00:00", "outcome": "error"},
        {"kind": "model_batch", "ts": "2026-12-17T10:00:02+00:00", "outcome": "ok"},
    ]
    (run_dir / "model_call_audit.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )
    status_metrics = {
        "model_max_inflight": 2,
        "model_effective_config": {
            "effective_concurrency": 256,
            "hard_ceiling": 256,
            "batch_size": 1,
            "provider_quota": None,
        },
    }
    section = _model_section(
        business_date="2026-12-17", run_dir=run_dir, status_metrics=status_metrics
    )
    assert section["available"] is True
    assert section["requests"] == 4
    assert section["success"] == 2
    assert section["failed"] == 2
    assert section["success_rate"] == 0.5
    assert section["rate_limited"] == 1
    assert section["timeouts"] == 1
    assert section["retried_calls"] == 1
    assert section["latency_ms"]["p50_ms"] == 500.0
    assert section["latency_ms"]["p95_ms"] == 1000.0
    assert section["latency_ms"]["count"] == 4
    assert section["slot_wait_ms"]["p95_ms"] == 30.0
    assert section["peak_inflight"] == 2
    # Active (union-of-busy-intervals) vs whole first-to-last window are kept
    # separate so idle gaps do not masquerade as low concurrency during work.
    assert section["avg_concurrency"] == round((1.0 + 1.0 + 0.5 + 0.3) / 1.8, 4)
    assert section["qps"] == round(4 / 1.8, 4)
    assert section["avg_concurrency_window"] == round((1.0 + 1.0 + 0.5 + 0.3) / 3.0, 4)
    assert section["qps_window"] == round(4 / 3.0, 4)
    assert section["configured"]["effective_concurrency"] == 256
    assert section["configured"]["provider_quota_status"] == "unverified"
    assert section["latest_tick"]["model_max_inflight"] == 2
    assert section["batch_records"] == 2


def test_missing_audit_file_is_unknown_not_zero(tmp_path):
    section = _model_section(
        business_date=DATE, run_dir=tmp_path, status_metrics={}
    )
    assert section["available"] is False
    assert section["requests"] is None
    assert section["success"] is None
    assert section["qps"] is None
    assert section["configured"]["effective_concurrency"] is None
    assert section["configured"]["provider_quota_status"] == "unverified"


def test_missing_database_yields_unknown_sections(tmp_path):
    status = {
        "counts": {"discovered": 3, "processed": 1},
        "detail": {"completed": 1},
        "model": {"completed": 1},
        "final": {"computed_pending": 2, "finalized": False, "output_exists": False},
        "state": "OPEN",
        "metrics": {},
    }
    snapshot = build_performance_snapshot(
        business_date=DATE,
        runtime_root=tmp_path,
        status=status,
        auth_data_dir=tmp_path / "no-auth",
    )
    assert snapshot["schema_version"] == 1
    assert snapshot["model"]["available"] is False
    assert snapshot["detail"]["available"] is False
    assert snapshot["zhaoshang"]["available"] is False
    assert snapshot["business"]["backlog"] == 2
    assert isinstance(snapshot["bottleneck"]["text"], str) and snapshot["bottleneck"]["text"]
    assert snapshot["auth"]["available"] is False


def test_sqlite_and_zhaoshang_sections_come_from_durable_state(tmp_path):
    paths = runtime_paths(DATE, tmp_path)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DATE)
    token = store.acquire_lease(DATE, "perf-monitor-test", 3600)
    ingested = store.ingest_snapshot(
        token,
        [
            {
                "vCommodityId": "doc-1",
                "skuId": "sku-1",
                "extLink": "https://example.invalid/p/1",
                "price": "1.00",
            }
        ],
        "2026-08-11T10:00:00+00:00",
        source_fingerprints=["src-1"],
        customer_fingerprints=["cust-1"],
        headers=["vCommodityId"],
    )
    item_id = int(ingested["members"][0]["audit_item_id"])
    for stage in ("DETAIL", "MODEL"):
        work = store.ensure_stage_work(token, item_id, stage, f"{stage}-fp")
        store.claim_stage_work(
            token, int(work["id"]), max_attempts=3, max_elapsed_seconds=300
        )
        store.complete_stage_work(token, int(work["id"]), {"match_result": "SAME"})
    now = datetime.now(UTC)
    crawl = store.ensure_crawl_work(
        token,
        "mall-a",
        "sku-1",
        "https://example.invalid/p/1",
        "batch-url-v1",
        "crawl-fp",
        source_id="doc-1",
        pending_since=(now - timedelta(seconds=60)).isoformat(timespec="seconds"),
    )
    job = store.prepare_remote_intent(
        token, "logical-1", "task-1", "payload-1", mall_key="mall-a", payload_json={}
    )
    store.link_crawl_work_batch_to_remote_job(token, [int(crawl["id"])], int(job["id"]))

    before = store.sqlite_metrics_snapshot()
    assert before["tx_count"] > 0
    assert before["busy_count"] == 0
    assert before["commit_ms_avg"] is not None
    store.update_daily_metrics(token, {"today_discovered": 1})
    sidecar = paths.run_dir / "sqlite_metrics.json"
    assert sidecar.is_file()
    assert json.loads(sidecar.read_text(encoding="utf-8"))["tx_count"] >= before["tx_count"]

    status = {
        "counts": {"discovered": 1, "processed": 1},
        "detail": {"completed": 1},
        "model": {"completed": 1},
        "final": {
            "computed_pending": 0,
            "finalized": False,
            "output_exists": False,
            "blocker_summary": {},
        },
        "state": "OPEN",
        "metrics": {},
    }
    snapshot = build_performance_snapshot(
        business_date=DATE,
        runtime_root=tmp_path,
        status=status,
        auth_data_dir=tmp_path / "authdata",
    )
    assert snapshot["detail"]["available"] is True
    assert snapshot["detail"]["processed"] == 1
    assert snapshot["detail"]["success_rate"] == 1.0
    assert snapshot["zhaoshang"]["created_tasks"] == 1
    assert snapshot["zhaoshang"]["avg_task_size"] == 1.0
    assert snapshot["zhaoshang"]["linked_crawl_rows"] == 1
    assert snapshot["zhaoshang"]["queue_wait_seconds"]["available"] is True
    assert snapshot["zhaoshang"]["queue_wait_seconds"]["count"] == 1
    assert snapshot["sqlite"]["available"] is True
    assert snapshot["sqlite"]["latest_command"]["tx_count"] >= before["tx_count"]
    assert snapshot["sqlite"]["persistence_throughput"]["model_success_rows"] == 1
    assert snapshot["business"]["total_products"] == 1
    assert snapshot["business"]["processed"] == 1
    store.release_lease(token)


def test_bottleneck_text_distinguishes_manual_blockers_from_slow_stages():
    status = {
        "final": {
            "finalized": False,
            "blocker_summary": {"crawl_manual": 13, "remote_manual": 9},
        }
    }
    text = _bottleneck_text(status, {}, {}, {}, {"missing_page_price_rows": 26})["text"]
    assert "22" in text and "人工" in text and "缺价 26" in text
    assert _bottleneck_text(
        {"final": {"blocker_summary": {"detail_pending": 5}}}, {}, {}, {}, {}
    )["code"] == "detail"
