from __future__ import annotations

from app.services.customer_prewarm_store import CustomerPrewarmStore
from app.services.shared_crawl_cache import SharedCrawlCache
import json


def test_plan_only_missing_stores_does_not_create_them(tmp_path):
    from scripts.customer_prewarm_local import main

    root = tmp_path / "runtime"
    assert main(["--runtime-root", str(root), "--plan-only"]) == 2
    assert not root.exists()


def test_live_cli_invokes_bounded_pass_without_remote_adapter(tmp_path, monkeypatch):
    import scripts.customer_prewarm_local as cli

    root = tmp_path / "runtime"
    CustomerPrewarmStore(root / "customer_prewarm.sqlite3")
    SharedCrawlCache(root / "shared_crawl_cache.sqlite3")
    calls = []
    monkeypatch.setattr(cli, "run_local_prewarm_pass", lambda *_args, **kwargs: calls.append(kwargs) or {
        "cache_hits": 0, "claimed": 0, "success": 0, "failed": 0,
        "script_missing": 0, "deferred": 0,
    })
    assert cli.main(["--runtime-root", str(root), "--max-jobs", "3"]) == 0
    assert len(calls) == 1 and calls[0]["max_jobs"] == 3


def test_canary_plan_only_includes_incomplete_cache_hit_without_writes(tmp_path, monkeypatch, capsys):
    import scripts.customer_prewarm_local as cli

    root = tmp_path / "runtime"
    store = CustomerPrewarmStore(root / "customer_prewarm.sqlite3")
    cache = SharedCrawlCache(root / "shared_crawl_cache.sqlite3")
    url = "https://b2b.nbdeli.com/pcweb/detail?sku=122870175"
    candidate = store.upsert_link("D1", url, mall="nbdeli", lookup_url=url, business_date="2026-09-29")["candidate"]
    store.record_candidate_result(candidate["id"], cache_status="PENDING_PREWARM")
    store.record_candidate_result(candidate["id"], cache_status="CACHE_HIT")
    prior = cache.record_success(
        "nbdeli", url, real_sku_id="122870175", sku_status="UPSTREAM_PROVIDED",
        title="测试商品", price="17.00", source="remote",
    )
    monkeypatch.setattr(cli, "verify_crawler_revision", lambda _root: "9e4c1c1b182adcf3776a8ae5fcbbd6ba59a5911b", raising=False)
    assert cli.main(["--runtime-root", str(root), "--candidate-id", str(candidate["id"]), "--plan-only"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["action"] == "CACHE_ENRICHMENT"
    assert plan["candidate_id"] == candidate["id"]
    assert plan["mall"] == "nbdeli" and plan["lookup_url"] == url
    assert plan["current_cache_result_id"] == prior["id"]
    assert plan["current_sku_status"] == "UPSTREAM_PROVIDED"
    assert plan["local_site_code"] == "nbdeli"
    assert len(plan["canary_plan_sha256"]) == 64
    assert store.local_jobs() == []
    assert cache.lookup_current("nbdeli", url)["entry"]["id"] == prior["id"]


def test_canary_cli_rejects_max_jobs_over_one(tmp_path):
    from scripts.customer_prewarm_local import main

    root = tmp_path / "runtime"
    CustomerPrewarmStore(root / "customer_prewarm.sqlite3")
    SharedCrawlCache(root / "shared_crawl_cache.sqlite3")
    assert main(["--runtime-root", str(root), "--candidate-id", "1", "--max-jobs", "2"]) == 2
