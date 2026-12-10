"""Single re-runnable driver for the offline 10K capacity lab.

Usage (one command, runnable by the root agent after code freeze):

    E:\\Python314\\python.exe -B tools/capacity_lab/run_capacity.py

    # or a subset:
    E:\\Python314\\python.exe -B tools/capacity_lab/run_capacity.py --rows 1000 6000 10000 12000

Writes JSON + markdown evidence to
``E:\\.A中核运维\\_run\\cnnc-phase1-fixes-20261210\\capacity\\<timestamp>\\``
(``capacity_results.json``, ``capacity_results.md``, ``scenarios.json``,
``scenarios.md``, ``run.log``) unless ``--out`` is given.

Environment: E:\\Python314\\python.exe -B, TEMP/TMP=E:\\_zcode_tmp,
PYTHONDONTWRITEBYTECODE=1, PYTHONIOENCODING=utf-8. No network, no production
runtime, no production DB.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_ROWS = (1000, 6000, 10000, 12000)
EVIDENCE_ROOT = Path(r"E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity")

VERDICT = "NOT_READY"


class Tee:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("w", encoding="utf-8")

    def write(self, text: str) -> None:
        self.stream.write(text)
        self.stream.flush()
        try:
            print(text, end="")
        except UnicodeEncodeError:  # pragma: no cover - console encoding
            print(text.encode("utf-8", "replace").decode("utf-8", "replace"), end="")

    def close(self) -> None:
        self.stream.close()


def _profiles() -> dict[str, object]:
    from tools.capacity_lab.doubles import LatencyProfile

    return {
        "conservative": LatencyProfile(
            label="conservative C=12 (2026-12-04 measured upper bounds, aggregate projection)",
            snapshot_seconds=6.0,
            detail_seconds=5.22,
            submit_seconds=11.35,
            harvest_per_job_seconds=2.14,
            model_seconds=4.965,
            model_concurrency=12,
            remote_round_trip_seconds=900.0,
        ),
        "optimistic": LatencyProfile(
            label="optimistic C=12 (unverified lower bounds, aggregate projection)",
            snapshot_seconds=3.0,
            detail_seconds=1.5,
            submit_seconds=3.0,
            harvest_per_job_seconds=1.0,
            model_seconds=4.965,
            model_concurrency=12,
            remote_round_trip_seconds=600.0,
        ),
        # Historical / theoretical only.  The 2026-12-04 production tick did
        # briefly run at 256 in-flight calls before the hard ceiling was
        # enforced; this profile answers "what would the arithmetic have been"
        # and must never be used as the candidate configuration or a verdict.
        "c256-sensitivity": LatencyProfile(
            label="C=256 historical sensitivity (UNVERIFIED, not a candidate configuration)",
            snapshot_seconds=6.0,
            detail_seconds=5.22,
            submit_seconds=11.35,
            harvest_per_job_seconds=2.14,
            model_seconds=4.965,
            model_concurrency=256,
            unverified_sensitivity=True,
            remote_round_trip_seconds=900.0,
        ),
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rows", nargs="+", type=int, default=list(DEFAULT_ROWS),
                        help="row counts to measure (default: 1000 6000 10000 12000)")
    parser.add_argument("--out", type=Path, default=None, help="evidence output directory")
    parser.add_argument("--profile", choices=["conservative", "optimistic", "c256-sensitivity"],
                        default="conservative")
    parser.add_argument("--no-scenarios", action="store_true", help="skip the 18 fault scenarios")
    parser.add_argument("--keep-temp", action="store_true", help="keep temporary SQLite databases")
    parser.add_argument("--day-cap-seconds", type=float, default=9.0 * 3600.0,
                        help="simulated day wall cap for full completion (default 9h; "
                             "C=12 10K/12K need ~3-3.6h)")
    parser.add_argument("--sequential", action="store_true",
                        help="run the row sizes in one process (default: one parallel process per size)")
    parser.add_argument("--_single", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_result", type=Path, default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def _out_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        out = explicit
    else:
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        out = EVIDENCE_ROOT / stamp
    out.mkdir(parents=True, exist_ok=True)
    return out


def _jsonable(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def run(argv=None) -> int:
    args = parse_args(argv)
    if args._single is not None and args._result is not None:
        return _run_single(args)
    out = _out_dir(args.out)
    tee = Tee(out / "run.log")
    try:
        tee.write(f"# CNNC offline capacity lab — {datetime.now().isoformat(timespec='seconds')}\n")
        tee.write(f"project_root={PROJECT_ROOT}\nout={out}\nrows={args.rows}\nprofile={args.profile}\n")
        from tools.capacity_lab.doubles import LatencyProfile

        profile = _profiles()[args.profile]
        capacity_results = []
        started_all = time.perf_counter()
        if args.sequential:
            for rows in args.rows:
                capacity_results.append(_capacity_one(rows, out, args, profile, tee))
        else:
            capacity_results = _capacity_parallel(args.rows, out, args, tee)
        capacity_results.sort(key=lambda item: int(item.get("rows") or 0))
        total_real = time.perf_counter() - started_all

        scenario_results = []
        if not args.no_scenarios:
            tee.write("\n== 18 fault-injection scenarios ==\n")
            from tools.capacity_lab.scenarios import run_all

            scenario_results = run_all()
            for item in scenario_results:
                tee.write(f"[{item['status']}] {item['id']}: {item['detail'][:180]}\n")

        verdict_info = _verdict(
            capacity_results,
            scenario_results,
            args.profile,
            unverified_sensitivity=bool(getattr(profile, "unverified_sensitivity", False)),
        )
        payload = {
            "kind": "cnnc_offline_capacity_lab",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "profile": args.profile,
            "configuration_class": (
                "unverified_sensitivity"
                if getattr(profile, "unverified_sensitivity", False)
                else "candidate"
            ),
            "latency_profile": profile.__dict__,
            "rows_requested": args.rows,
            "capacity": capacity_results,
            "scenarios": scenario_results,
            "verdict": verdict_info,
            "total_real_seconds": round(total_real, 3),
            "environment": {
                "python": sys.version,
                "temp": os.environ.get("TEMP") or os.environ.get("TMP"),
                "cwd": os.getcwd(),
            },
            "not_verified": _not_verified_items(),
        }
        (out / "capacity_results.json").write_text(
            json.dumps(_jsonable(payload), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        (out / "scenarios.json").write_text(
            json.dumps(_jsonable(scenario_results), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
        )
        _write_markdown(out, payload)
        tee.write(f"\nCNNC_10K_CAPACITY_VERDICT={verdict_info['verdict']}\n")
        tee.write(f"evidence={out}\n")
        return 0
    finally:
        tee.close()


def _capacity_one(rows: int, out: Path, args, profile, tee=None) -> dict:
    from tools.capacity_lab.lab import CapacityRun

    started = time.perf_counter()
    try:
        result = CapacityRun(
            rows,
            out,
            keep_temp=args.keep_temp,
            profile=profile,
            day_cap_seconds=args.day_cap_seconds,
        ).execute()
    except Exception as exc:  # noqa: BLE001 - evidence, not a crash
        result = {
            "kind": "capacity",
            "rows": rows,
            "complete": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-4000:],
            "latency_profile": profile.__dict__,
        }
    result["wall_clock_seconds"] = round(time.perf_counter() - started, 3)
    if tee is not None:
        tee.write(
            f"rows={rows} complete={result.get('complete')} "
            f"rows_in_40min={result.get('rows_published_in_first_40min')} "
            f"virtual_s={result.get('virtual_seconds')} real_s={result.get('real_seconds')} "
            f"wall_s={result['wall_clock_seconds']} error={result.get('error')}\n"
        )
    return result


def _capacity_parallel(rows_list, out: Path, args, tee) -> list[dict]:
    """One independent process per row size (wall clock = slowest size)."""
    procs = []
    result_paths: dict[int, Path] = {}
    for rows in rows_list:
        result_path = out / f"size_{rows}.json"
        result_paths[rows] = result_path
        if result_path.exists():
            result_path.unlink()
        cmd = [
            sys.executable, "-B", str(Path(__file__).resolve()),
            "--_single", str(rows), "--_result", str(result_path),
            "--profile", args.profile, "--out", str(out),
            "--day-cap-seconds", str(args.day_cap_seconds),
        ]
        if args.keep_temp:
            cmd.append("--keep-temp")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        procs.append((rows, proc))
        tee.write(f"started rows={rows} pid={proc.pid}\n")
    results: list[dict] = []
    for rows, proc in procs:
        output, _ = proc.communicate()
        tail = (output or "").strip().splitlines()[-8:]
        tee.write(f"finished rows={rows} exit={proc.returncode} output={' | '.join(tail)}\n")
        payload_path = result_paths[rows]
        if payload_path.exists():
            results.append(json.loads(payload_path.read_text(encoding="utf-8")))
        else:
            results.append({
                "kind": "capacity", "rows": rows, "complete": False,
                "error": f"subprocess exit={proc.returncode}; no result JSON",
                "output_tail": tail,
            })
    return results


def _run_single(args) -> int:
    from tools.capacity_lab.doubles import LatencyProfile

    profile = _profiles()[args.profile]
    result = _capacity_one(args._single, args.out or EVIDENCE_ROOT, args, profile)
    args._result.write_text(
        json.dumps(_jsonable(result), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    print(f"rows={args._single} complete={result.get('complete')} error={result.get('error')}")
    return 0


def _verdict(capacity_results, scenario_results, profile_name: str,
             *, unverified_sensitivity: bool = False) -> dict:
    reasons: list[str] = []
    by_rows = {int(item.get("rows", 0)): item for item in capacity_results}
    ten_k = by_rows.get(10000)
    if ten_k is None:
        reasons.append("10k run missing")
    else:
        if ten_k.get("error"):
            reasons.append(f"10k harness error: {ten_k['error']}")
        if not ten_k.get("complete_in_first_40min"):
            reasons.append(
                f"10k did not complete inside the 40-min envelope "
                f"(rows_published={ten_k.get('rows_published_in_first_40min')})"
            )
        if not ten_k.get("complete"):
            reasons.append("10k did not fully complete inside the simulated day cap")
        artifact = ten_k.get("artifact") or {}
        if not artifact.get("identity_order_match"):
            reasons.append("10k frozen artifact does not match the generated input identity order")
    failed = [item["id"] for item in scenario_results if item.get("status") == "FAIL"]
    if failed:
        reasons.append(f"fault scenarios with unmet invariants: {failed}")
    reasons.append(
        "real provider latency/QPS/429 distribution was never measured against an authorized "
        "isolated provider; offline latency profiles are planning inputs, not measurements"
    )
    if unverified_sensitivity:
        reasons.append(
            "C=256 is a historical/theoretical sensitivity only: the product hard ceiling is 12, "
            "the provider quota is NOT_VERIFIED, and this run is not a candidate configuration"
        )
        verdict = "NOT_VERIFIED_SENSITIVITY"
    else:
        verdict = "NOT_READY" if reasons else "READY"
    return {
        "verdict": verdict,
        "candidate_configuration": not unverified_sensitivity,
        "reasons": reasons,
        "profile": profile_name,
        "scenario_pass": sum(1 for item in scenario_results if item.get("status") == "PASS"),
        "scenario_fail": sum(1 for item in scenario_results if item.get("status") == "FAIL"),
        "scenario_na": sum(1 for item in scenario_results if item.get("status") == "NA"),
    }


def _not_verified_items() -> list[str]:
    return [
        "real model provider per-call latency distribution (p50/p95/p99)",
        "real model provider QPS quota / sustained-256 behaviour / 429 mapping",
        "real SaaS queryAll page cap, truncation semantics and 8.4 MB response generation time",
        "real customer snapshot query latency under load",
        "real DETAIL endpoint latency distribution and 429/401 rates",
        "real Zhaoshang POST + create->progress->export completion-time distribution (remote wait)",
        "end-to-end 1k/6k/10k/12k wall clock, CPU and RSS peaks against live boundaries",
        "production-shaped 10k data volume validation against the live upstream",
    ]


def _write_markdown(out: Path, payload: dict) -> None:
    lines: list[str] = []
    add = lines.append
    add("# CNNC offline capacity lab — results")
    add("")
    add(f"- generated: {payload['generated_at']}")
    add(f"- profile: **{payload['profile']}** (`{payload['latency_profile'].get('label')}`)")
    add(f"- configuration class: **{payload.get('configuration_class', 'candidate')}**")
    model_config = next(
        (item.get("capacity_model") for item in payload["capacity"] if item.get("capacity_model")),
        None,
    )
    if model_config:
        add(
            "- model timing: **aggregate throughput projection**, "
            f"throughput C={model_config['throughput_concurrency']}, "
            f"policy max_concurrency={model_config['policy_max_concurrency']}, "
            f"engine workers={model_config['effective_engine_workers']} "
            f"(real parallel measurement: {model_config['is_real_parallel_measurement']})"
        )
    add(f"- total real runtime: {payload['total_real_seconds']} s")
    add(f"- verdict: **CNNC_10K_CAPACITY_VERDICT={payload['verdict']['verdict']}**")
    add("")
    add("## 1. Capacity runs (virtual scheduler: 720 s tick + 1,680 s closeout + 3-min grid)")
    add("")
    add("| rows | complete | rows complete in 1st 40 min | virtual active s | wall-to-complete s | real s | model calls | detail calls | submit posts | db MB | artifact order |")
    add("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for item in payload["capacity"]:
        if item.get("kind") != "capacity":
            continue
        harness = item.get("harness_state") or {}
        sqlite = item.get("sqlite") or {}
        artifact = item.get("artifact") or {}
        db_mb = round((sqlite.get("db_bytes") or 0) / 1e6, 1)
        add(
            f"| {item.get('rows')} | {item.get('complete')} | {item.get('rows_published_in_first_40min')} | "
            f"{item.get('virtual_seconds')} | {item.get('time_to_complete_seconds')} | {item.get('real_seconds')} | "
            f"{harness.get('model_calls')} | {harness.get('detail_requests')} | {harness.get('submit_posts')} | "
            f"{db_mb} | {artifact.get('identity_order_match')} |"
        )
    add("")
    add("### Stage time breakdown (virtual seconds)")
    add("")
    add("| rows | snapshot | detail | submit | model | harvest | sqlite store ops | peak RSS MB |")
    add("|---:|---:|---:|---:|---:|---:|---:|---:|")
    for item in payload["capacity"]:
        if item.get("kind") != "capacity":
            continue
        stages = item.get("virtual_by_stage") or {}
        counters = item.get("counters") or {}
        add(
            f"| {item.get('rows')} | {stages.get('snapshot', 0)} | {stages.get('detail', 0)} | "
            f"{stages.get('submit', 0)} | {stages.get('model', 0)} | {stages.get('harvest', 0)} | "
            f"{counters.get('store_ops', 0)} | {round((item.get('peak_rss_bytes') or 0) / 1e6, 1)} |"
        )
    add("")
    add("## 2. Fault-injection scenarios (18)")
    add("")
    add("| # | scenario | status | key evidence |")
    add("|---|---|---|---|")
    for item in payload["scenarios"]:
        add(f"| {item['id'].split('_')[0]} | {item['name']} | **{item['status']}** | {item['detail'][:160]} |")
    add("")
    add("## 3. Verdict")
    add("")
    add(f"**CNNC_10K_CAPACITY_VERDICT={payload['verdict']['verdict']}**")
    add("")
    for reason in payload["verdict"]["reasons"]:
        add(f"- {reason}")
    add("")
    add("## 4. NOT_VERIFIED (live authorized measurement required)")
    add("")
    for item in payload["not_verified"]:
        add(f"- {item}")
    add("")
    add("> The virtual latency profile is a planning input derived from the 2026-12-04 "
        "production evidence (R6_capacity.md). It is not a live provider measurement.")
    (out / "capacity_results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    scenario_md = ["# Fault-injection scenarios", ""]
    scenario_md.append("| # | scenario | lead names | status | invariants |")
    scenario_md.append("|---|---|---|---|---|")
    for item in payload["scenarios"]:
        inv = "<br>".join(
            f"{'PASS' if entry['ok'] else 'FAIL'} {entry['name']}: {entry['detail'][:120]}"
            for entry in item.get("invariants", [])
        )
        scenario_md.append(
            f"| {item['id'].split('_')[0]} | {item['name']} | {', '.join(item.get('lead_names', []))} | "
            f"**{item['status']}** | {inv} |"
        )
    (out / "scenarios.md").write_text("\n".join(scenario_md) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(run())
