"""Offline synthetic benchmark for E1 instant snapshot export.

Creates only a fresh temporary database under E:\\CodexData\\temp and never
touches production data, network, auth or scheduled tasks.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import threading
import time

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import instant_audit_export as exp
from app.services.saas_audit_core import detail_fingerprint, model_fingerprint
from app.services.incremental_audit_runtime import _configured_model_name, TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
from scripts.audit_saas_excel_file import SAAS_PENDING_HEADERS

DAY = "2026-12-21"


def _rows(count):
    return [
        {
            "vCommodityId": f"v{i:06d}", "documentId": f"d{i:06d}",
            "queryStr": f"合成客户标题{i}", "sassVCommodityName": f"合成商品名称{i}",
            "skuId": f"sku-{i:06d}", "skuName": f"合成互联网标题{i}",
            "vendorName": "合成供应商", "shopName": "合成店铺",
            "price": "123.45", "pageActualPrice": "", "extLink": f"https://example.test/product/{i}",
            "commentNum": 1, "createTime": "2026-12-20 10:00:00",
            "updateTime": "2026-12-21 10:00:00", "modelAuditResult": "1", "isMatch": "1",
            "__crawl_required": False,
        }
        for i in range(count)
    ]


def _evidence(count):
    return {
        "source_label": "incremental-runtime", "saas_count": count, "customer_count": count,
        "saas_content_digest": "a" * 64, "customer_content_digest": "b" * 64,
        "snapshot_observation_provable": True, "unverifiable_total": True,
        "consistency_basis": "count+page_payload_digest+boundary_overlap",
        "pages": [
            {"side": "saas", "page": 1, "row_count": count, "count": count, "payload_digest": "p" * 64},
            {"side": "customer", "page": 1, "row_count": count, "count": count, "payload_digest": "q" * 64},
        ],
    }


def _prepare(root: Path, count: int):
    paths = runtime_paths(DAY, root)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    store = DailyAuditStore(paths.state_path)
    store.ensure_run(DAY)
    token = store.acquire_lease(DAY, "synthetic-benchmark", 100000)
    snap = store.ingest_snapshot(
        token, _rows(count), "2026-12-21T09:50:00+00:00",
        headers=SAAS_PENDING_HEADERS, evidence=_evidence(count),
    )
    sid = int(snap["snapshot"]["id"])
    items = store.ordered_snapshot_items(sid)
    ids = [int(i["id"]) for i in items]
    detail_work = store.ensure_stage_work_batch(
        token, [(int(i["id"]), "DETAIL", detail_fingerprint(json.loads(i["row_json"]), DAY)) for i in items]
    )
    model_name = _configured_model_name()
    model_work = store.ensure_stage_work_batch(
        token, [(int(i["id"]), "MODEL", model_fingerprint(json.loads(i["row_json"]), model_name,
                 TITLE_MATCH_PROMPT_VERSION, TITLE_MATCH_SCHEMA_VERSION)) for i in items]
    )
    detail_ids = [int(detail_work[i]["id"]) for i in ids]
    model_ids = [int(model_work[i]["id"]) for i in ids]
    for stage_ids, result in (
        (detail_ids, {"customerPrice":"99.89","customerPriceStatus":"FOUND"}),
        (model_ids, {"match_result": "NOT_SAME"}),
    ):
        claimed = store.claim_stage_work_batch(
            token, stage_ids, max_attempts=2, max_elapsed_seconds=1000
        )
        store.complete_stage_work_batch(
            token, [(int(w["id"]), result) for w in claimed]
        )
    store.release_lease(token)
    return store, sid


def _summary(samples):
    ordered = sorted(samples)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return {
        "samples": len(samples),
        "min_ms": round(min(samples), 3),
        "median_ms": round(statistics.median(samples), 3),
        "p95_ms": round(ordered[min(rank - 1, len(ordered) - 1)], 3),
        "max_ms": round(max(samples), 3),
        "mean_ms": round(statistics.mean(samples), 3),
    }


def _inspect_workbook(runtime: Path, result: dict) -> dict:
    record = result["record"]
    path = runtime / DAY / record["workbook_relative_path"]
    workbook = load_workbook(path, data_only=False, read_only=False)
    try:
        sheet = workbook["当前结果"]
        headers = [str(cell.value or "") for cell in sheet[1]]
        link_col = headers.index("互联网链接") + 1
        result_col = headers.index("标题匹配结果") + 1
        valid_links = 0
        expected_not_same_rows = 0
        displayed_not_same_rows = 0
        yellow_f_rows = 0
        formula_cells = 0
        for row_index in range(2, int(sheet.max_row) + 1):
            link = sheet.cell(row_index, link_col)
            expected_link = str(link.value or "")
            if (
                expected_link.startswith(("http://", "https://"))
                and link.hyperlink is not None
                and str(link.hyperlink.target or "") == expected_link
            ):
                valid_links += 1
            if record["rows"][row_index - 2]["final_title_match_result"] == "NOT_SAME":
                expected_not_same_rows += 1
            if sheet.cell(row_index, result_col).value == "非同款":
                displayed_not_same_rows += 1
            title_fill = sheet.cell(row_index, 6).fill
            if (
                title_fill.fill_type == "solid"
                and str(title_fill.fgColor.rgb or "") == "FFFFEB9C"
            ):
                yellow_f_rows += 1
            formula_cells += sum(cell.data_type == "f" for cell in sheet[row_index])
        return {
            "data_rows": int(sheet.max_row) - 1,
            "valid_hyperlinks": valid_links,
            "registry_expected_not_same_rows": expected_not_same_rows,
            "displayed_not_same_rows": displayed_not_same_rows,
            "yellow_f_rows": yellow_f_rows,
            "formula_cells": formula_cells,
        }
    finally:
        workbook.close()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=600)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out = args.out.resolve()
    if args.out.drive.lower() != "e:":
        raise SystemExit("--out must be on E:")
    temp_root = Path(tempfile.mkdtemp(prefix="cnnc-instant-bench-", dir=r"E:\CodexData\temp"))
    runtime = temp_root / "runtime"
    store, snapshot_id = _prepare(runtime, args.rows)
    start = time.perf_counter()
    cold_result = exp.create_instant_snapshot_export(
        business_date=DAY, runtime_root=runtime, idempotency_key="cold",
        now=datetime.now(timezone.utc), timeout_seconds=9.5,
    )
    if cold_result["record"]["completed_count"] != args.rows:
        raise RuntimeError("benchmark sample is incomplete")
    cold_ms = (time.perf_counter() - start) * 1000.0
    continuous = []
    continuous_records = []
    detail_samples = []
    failures = 0
    for index in range(args.iterations):
        before = time.perf_counter()
        try:
            result = exp.create_instant_snapshot_export(
                business_date=DAY, runtime_root=runtime, idempotency_key=f"continuous-{index}",
                now=datetime.now(timezone.utc), timeout_seconds=9.5,
            )
            record = result["record"]
            continuous_records.append({
                "source_snapshot_id": record["source_snapshot_id"],
                "row_count": record["row_count"],
                "workbook_sha256": record["workbook_sha256"],
            })
            if not result["reused"]:
                detail_samples.append(record.get("timings_ms", {}))
        except Exception:
            failures += 1
        continuous.append((time.perf_counter() - before) * 1000.0)
    # Two tabs issue different idempotency keys concurrently; serialized by export lock.
    barrier = threading.Barrier(2)
    def two_tab(index):
        barrier.wait(timeout=5)
        begin = time.perf_counter()
        try:
            result = exp.create_instant_snapshot_export(
                business_date=DAY, runtime_root=runtime, idempotency_key=f"tabs-{index}",
                now=datetime.now(timezone.utc), timeout_seconds=9.5,
            )
            record = result["record"]
            return {
                "latency_ms": (time.perf_counter() - begin) * 1000.0,
                "ok": True,
                "source_snapshot_id": record["source_snapshot_id"],
                "row_count": record["row_count"],
                "workbook_sha256": record["workbook_sha256"],
            }
        except Exception:
            return {
                "latency_ms": (time.perf_counter() - begin) * 1000.0,
                "ok": False,
                "source_snapshot_id": None,
                "row_count": None,
                "workbook_sha256": None,
            }
    with ThreadPoolExecutor(max_workers=2) as pool:
        tabs = list(pool.map(two_tab, (1, 2)))
    # Simulated writer commits a new 601-row version after capture while rendering.
    original_write = exp._write_workbook
    writer_result = {}
    writer_error = []
    def delayed_write(*a, **k):
        time.sleep(0.15)
        original_write(*a, **k)
    def writer():
        try:
            time.sleep(0.05)
            token = store.acquire_lease(DAY, "benchmark-writer", 100000)
            snap = store.ingest_snapshot(
                token, _rows(args.rows + 1), "2026-12-21T09:59:59+00:00",
                headers=SAAS_PENDING_HEADERS, evidence=_evidence(args.rows + 1),
            )
            writer_result["snapshot_id"] = int(snap["snapshot"]["id"])
            store.release_lease(token)
        except Exception as exc:  # noqa: BLE001
            writer_error.append(type(exc).__name__)
    exp._write_workbook = delayed_write
    try:
        thread = threading.Thread(target=writer)
        thread.start()
        begin = time.perf_counter()
        concurrent = exp.create_instant_snapshot_export(
            business_date=DAY, runtime_root=runtime, idempotency_key="with-writer",
            now=datetime.now(timezone.utc), timeout_seconds=9.5,
        )
        concurrent_ms = (time.perf_counter() - begin) * 1000.0
        thread.join(timeout=10)
    finally:
        exp._write_workbook = original_write
    cold_workbook = _inspect_workbook(runtime, cold_result)
    if not (
        cold_workbook["data_rows"] == args.rows
        and cold_workbook["valid_hyperlinks"] == args.rows
        and cold_workbook["registry_expected_not_same_rows"] == args.rows
        and cold_workbook["displayed_not_same_rows"] == args.rows
        and cold_workbook["yellow_f_rows"] == args.rows
        and cold_workbook["formula_cells"] == 0
    ):
        raise RuntimeError("benchmark cold workbook failed row/link/result/fill verification")
    two_tab_rows = [item["row_count"] for item in tabs]
    two_tab_sources = [item["source_snapshot_id"] for item in tabs]
    continuous_sources = {item["source_snapshot_id"] for item in continuous_records}
    continuous_rows = {item["row_count"] for item in continuous_records}
    report = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": {"platform": platform.platform(), "python": sys.version.split()[0], "cpu_count": os.cpu_count()},
        "sample": {"rows": args.rows, "columns": len(SAAS_PENDING_HEADERS) + 5, "links": args.rows,
                   "all_rows_completed": True, "expected_not_same_rows": args.rows,
                   "synthetic_only": True, "backend": "sqlite+xlsx openpyxl"},
        "measurement_scope": "server-side service call only (no real browser/network end-to-end timing)",
        "cold_start_ms": round(cold_ms, 3),
        "cold_workbook": cold_workbook,
        "continuous": {**_summary(continuous), "failures": failures,
                       "failure_rate": failures / max(1, args.iterations),
                       "all_same_source_snapshot_id": continuous_sources == {snapshot_id},
                       "all_row_count_match": continuous_rows == {args.rows},
                       "distinct_source_snapshot_ids": sorted(continuous_sources),
                       "distinct_row_counts": sorted(continuous_rows)},
        "two_tabs": {"latencies_ms": [round(item["latency_ms"], 3) for item in tabs],
                     "both_succeeded": all(item["ok"] for item in tabs),
                     "max_ms": round(max(item["latency_ms"] for item in tabs), 3),
                     "row_counts": two_tab_rows,
                     "source_snapshot_ids": two_tab_sources,
                     "no_mixed_version": all(item["ok"] for item in tabs)
                         and two_tab_rows == [args.rows, args.rows]
                         and two_tab_sources == [snapshot_id, snapshot_id]},
        "simulated_writer": {
            "latency_ms": round(concurrent_ms, 3),
            "captured_source_snapshot_id": concurrent["record"]["source_snapshot_id"],
            "captured_row_count": concurrent["record"]["row_count"],
            "writer_committed_snapshot_id": writer_result.get("snapshot_id"),
            "writer_error": writer_error,
            "no_mixed_version": concurrent["record"]["row_count"] == args.rows
                and concurrent["record"]["source_snapshot_id"] == snapshot_id,
        },
        "stage_timings_ms": {
            "cold": cold_result["record"].get("timings_ms", {}),
            "mean_completed": {
                key: round(statistics.mean([d[key] for d in detail_samples if key in d]), 3)
                for key in ("capture_ms", "render_write_ms", "reopen_validate_hash_ms", "register_ms", "total_server_ms")
                if any(key in d for d in detail_samples)
            },
        },
        "temp_root": str(temp_root),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
