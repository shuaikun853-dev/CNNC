"""Bounded, local-only customer-prewarm pass. No remote task creation."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_hit
from app.services.customer_prewarm_local import LocalPrewarmCanaryScope, run_local_prewarm_pass
from app.services.customer_prewarm_store import CustomerPrewarmStore
from app.services.incremental_audit_runtime import DEFAULT_RUNTIME_ROOT
from app.services.incremental_local_fallback import DEFAULT_CRAWLER_ROOT, verify_crawler_revision
from app.services.local_crawler_capability import capability_for_url
from app.services.shared_crawl_cache import SharedCrawlCache


def _feature_code_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(ROOT), check=False,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    sha = str(result.stdout or "").strip().lower()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("FEATURE_SHA_UNVERIFIED")
    return sha


def _canary_plan(store: CustomerPrewarmStore, cache: SharedCrawlCache, candidate_id: int) -> dict:
    candidate = store.candidate_by_id(candidate_id)
    if candidate is None:
        raise ValueError("CANARY_SCOPE_DRIFT: candidate missing")
    mall = str(candidate["mall"])
    url = str(candidate["lookup_url"])
    current = cache.lookup_current(mall, url)
    entry = (current or {}).get("entry") or {}
    cap = capability_for_url(mall, url, "prewarm")
    stable = {
        "candidate_id": int(candidate["id"]),
        "mall": mall,
        "original_url": str(candidate["original_url"]),
        "lookup_url": url,
        "current_cache_result_id": entry.get("id"),
        "current_sku_status": entry.get("sku_status"),
        "current_real_sku_id": entry.get("real_sku_id"),
        "current_title": entry.get("title"),
        "current_price": entry.get("price"),
        "local_site_code": cap.site_code if cap is not None else None,
        "crawler_release_sha": verify_crawler_revision(DEFAULT_CRAWLER_ROOT),
        "feature_code_sha": _feature_code_sha(),
    }
    digest = hashlib.sha256(
        json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    action = (
        "ALREADY_RESOLVED" if is_usable_prewarm_cache_hit(current)
        else "CACHE_ENRICHMENT" if candidate["cache_status"] == "CACHE_HIT" and cap is not None and entry
        else "NOT_ELIGIBLE"
    )
    return {
        **stable,
        "cache_status": candidate["cache_status"],
        "current_producer": entry.get("producer"),
        "current_usable": is_usable_prewarm_cache_hit(current),
        "local_capability": "production-ready" if cap is not None else "unavailable",
        "action": action,
        "canary_plan_sha256": digest,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Customer prewarm pinned local crawler pass")
    parser.add_argument("--runtime-root", type=Path, default=DEFAULT_RUNTIME_ROOT)
    parser.add_argument("--max-jobs", type=int)
    parser.add_argument("--candidate-id", type=int)
    parser.add_argument("--expected-mall")
    parser.add_argument("--expected-url")
    parser.add_argument("--expected-current-result-id", type=int)
    parser.add_argument("--expected-plan-sha256")
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args(argv)
    root = args.runtime_root.resolve()
    if root.drive and root.drive.upper() != "E:":
        print("ERROR runtime root must be on E drive")
        return 2
    max_jobs = args.max_jobs if args.max_jobs is not None else (1 if args.candidate_id is not None else 10)
    if max_jobs <= 0:
        print("ERROR --max-jobs must be positive")
        return 2
    if args.candidate_id is not None and max_jobs != 1:
        print("CANARY_MAX_JOBS")
        return 2
    prewarm_path = root / "customer_prewarm.sqlite3"
    cache_path = root / "shared_crawl_cache.sqlite3"
    if not prewarm_path.is_file() or not cache_path.is_file():
        print("PREWARM_STORE_MISSING" if not prewarm_path.is_file() else "CACHE_MISSING")
        return 2
    if args.plan_only:
        store = CustomerPrewarmStore.open_read_only(prewarm_path)
        cache = SharedCrawlCache.open_read_only(cache_path)
        if args.candidate_id is not None:
            try:
                plan = _canary_plan(store, cache, args.candidate_id)
            except Exception as exc:
                print(json.dumps({"outcome": "FAILED", "error": str(exc)}, ensure_ascii=False))
                return 2
            print(json.dumps({"mode": "plan-only", **plan}, ensure_ascii=False, sort_keys=True))
            return 0
        counts = {"candidates": 0, "cache_hits": 0, "local_capability": 0}

        for candidate in store.candidates():
            if candidate["cache_status"] not in {"ROUTING_BLOCKED", "REMOTE_DISPATCHED", "REMOTE_REUSED", "CACHE_HIT"}:
                continue
            counts["candidates"] += 1
            url = str(candidate["lookup_url"])
            cap = capability_for_url(str(candidate["mall"]), url, "prewarm") or capability_for_url("", url, "prewarm")
            if cap is not None:
                counts["local_capability"] += 1
            if cache.lookup_current(cap.mall_key if cap is not None else str(candidate["mall"]), url) is not None:
                counts["cache_hits"] += 1
        print(json.dumps({"mode": "plan-only", **counts}, ensure_ascii=False, sort_keys=True))
        return 0
    scope = None
    if args.candidate_id is not None:
        if (not args.expected_mall or not args.expected_url
                or args.expected_current_result_id is None
                or not re.fullmatch(r"[0-9a-fA-F]{64}", args.expected_plan_sha256 or "")):
            print("CANARY_SCOPE_INCOMPLETE")
            return 2
        try:
            plan = _canary_plan(
                CustomerPrewarmStore.open_read_only(prewarm_path),
                SharedCrawlCache.open_read_only(cache_path), args.candidate_id,
            )
        except Exception as exc:
            print(json.dumps({"outcome": "FAILED", "error": str(exc)}, ensure_ascii=False))
            return 2
        if (plan["candidate_id"] != args.candidate_id or plan["mall"] != args.expected_mall
                or plan["lookup_url"] != args.expected_url):
            print("CANARY_SCOPE_DRIFT")
            return 2
        if (plan["current_cache_result_id"] != args.expected_current_result_id
                or plan["canary_plan_sha256"] != args.expected_plan_sha256.lower()):
            print("CANARY_PLAN_DRIFT")
            return 2
        if plan["action"] == "ALREADY_RESOLVED":
            print(json.dumps({"mode": "live", "outcome": "CANARY_ALREADY_RESOLVED"}))
            return 0
        if plan["action"] != "CACHE_ENRICHMENT":
            print("CANARY_NOT_ELIGIBLE")
            return 2
        scope = LocalPrewarmCanaryScope(
            candidate_id=args.candidate_id, mall=args.expected_mall,
            lookup_url=args.expected_url, current_result_id=args.expected_current_result_id,
        )
    try:
        summary = run_local_prewarm_pass(
            CustomerPrewarmStore(prewarm_path), SharedCrawlCache(cache_path),
            runtime_root=root, max_jobs=max_jobs, canary_scope=scope,
        )
    except Exception as exc:
        print(json.dumps({"outcome": "FAILED", "error_type": type(exc).__name__, "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps({"mode": "live", **summary}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
