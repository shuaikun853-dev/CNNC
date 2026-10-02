from __future__ import annotations

from app.services.customer_prewarm_store import CustomerPrewarmStore
from app.services.shared_crawl_cache import SharedCrawlCache
from app.services.daily_audit_store import DailyAuditStore
from app.services.incremental_audit_runtime import runtime_paths
import sqlite3
from datetime import UTC, datetime, timedelta
from openpyxl import Workbook
import subprocess
import pytest


DATE = "2026-09-28"


def complete_result(*, sku="1005056013", title="齐心测试商品", price="17.00"):
    return {"page_sku_id": sku, "page_title": title, "page_price_value": price, "page_price_status": "OK"}


def candidate(store, mall, original, lookup=None, *, document="D1", status="ROUTING_BLOCKED"):
    row = store.upsert_link(document, original, mall=mall, lookup_url=lookup or original, business_date=DATE)
    candidate_id = int(row["candidate"]["id"])
    store.record_candidate_result(candidate_id, cache_status="PENDING_PREWARM")
    store.record_candidate_result(candidate_id, cache_status=status)
    return candidate_id


def stores(tmp_path):
    return CustomerPrewarmStore(tmp_path / "prewarm.sqlite3"), SharedCrawlCache(tmp_path / "cache.sqlite3")


def run_local(store, cache, tmp_path, execute, **kwargs):
    from app.services.customer_prewarm_local import run_local_prewarm_pass

    return run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime", execute=execute,
        capability_ready=lambda _cap: True, **kwargs,
    )


def test_no_pending_links_exits_without_launching_crawler(tmp_path):
    store, cache = stores(tmp_path)
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {})
    assert summary == {
        "cache_hits": 0, "claimed": 0, "success": 0, "failed": 0,
        "script_missing": 0, "deferred": 0,
    }
    assert calls == []


def test_zdet_blocked_route_creates_one_durable_job_and_cache_hit(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=123"
    first = candidate(store, "zdet", url)
    store.upsert_link("D2", url, mall="zdet", lookup_url=url, business_date=DATE)
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {
        claims[0]["id"]: {"result": complete_result(sku="123", price="19.50")}
    })
    assert summary["success"] == 1 and len(calls) == 1
    assert store.candidate_by_id(first)["cache_status"] == "CACHE_HIT"
    assert len(store.links_for_candidate(first)) == 2
    assert cache.lookup_current("zdet", url)["entry"]["price"] == "19.50"
    assert store.local_jobs()[0]["state"] == "SUCCESS"


def test_local_prewarm_success_writes_complete_confirmed_cache(tmp_path):
    from app.services.crawl_url_identity import SKU_STATUS_CONFIRMED
    from app.services.shared_crawl_cache import PRODUCER_CUSTOMER_PREWARM_LOCAL

    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1005056013"
    candidate_id = candidate(store, "comix", url)
    summary = run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": complete_result(), "crawler_revision": "pinned-test-revision"}
    })
    entry = cache.lookup_current("comix", url)["entry"]
    assert summary["success"] == 1
    assert entry["real_sku_id"] == "1005056013"
    assert entry["sku_status"] == SKU_STATUS_CONFIRMED
    assert entry["title"] == "齐心测试商品"
    assert entry["price"] == "17.00"
    assert entry["producer"] == PRODUCER_CUSTOMER_PREWARM_LOCAL
    assert entry["comment_count"] is None
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"


def _canary_scope(candidate_id, url, result_id):
    from app.services.customer_prewarm_local import LocalPrewarmCanaryScope

    return LocalPrewarmCanaryScope(
        candidate_id=candidate_id, mall="nbdeli", lookup_url=url,
        current_result_id=result_id,
    )


def _incomplete_canary_candidate(store, cache, sku, *, document):
    url = f"https://b2b.nbdeli.com/pcweb/detail?sku={sku}"
    candidate_id = candidate(store, "nbdeli", url, document=document, status="CACHE_HIT")
    result = cache.record_success(
        "nbdeli", url, real_sku_id=sku, sku_status="UPSTREAM_PROVIDED",
        title=f"商品{sku}", price="17.00", source="remote",
    )
    return candidate_id, url, result


def test_canary_scope_claims_only_exact_candidate_without_other_writes(tmp_path):
    store, cache = stores(tmp_path)
    first, url, prior = _incomplete_canary_candidate(store, cache, "122870175", document="D1")
    second, other_url, other_prior = _incomplete_canary_candidate(store, cache, "122870176", document="D2")
    calls = []
    summary = run_local(
        store, cache, tmp_path,
        lambda claims: calls.append(tuple(claims)) or {claims[0]["id"]: {
            "result": complete_result(sku="122870175")}},
        canary_scope=_canary_scope(first, url, prior["id"]), max_jobs=1,
    )
    assert summary["success"] == 1
    assert len(calls) == 1 and len(calls[0]) == 1
    assert calls[0][0]["exact_url"] == url
    assert store.candidate_by_id(second)["cache_status"] == "CACHE_HIT"
    assert cache.lookup_current("nbdeli", other_url)["entry"]["id"] == other_prior["id"]
    assert all(job["lookup_url"] == url for job in store.local_jobs())


def test_canary_scope_url_drift_is_zero_write_and_zero_crawler(tmp_path):
    store, cache = stores(tmp_path)
    first, url, prior = _incomplete_canary_candidate(store, cache, "122870175", document="D1")
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE prewarm_candidates SET lookup_url=? WHERE id=?", (
            "https://b2b.nbdeli.com/pcweb/detail?sku=122870177", first,
        ))
    calls = []
    with pytest.raises(ValueError, match="CANARY_SCOPE_DRIFT"):
        run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {},
                  canary_scope=_canary_scope(first, url, prior["id"]), max_jobs=1)
    assert calls == [] and store.local_jobs() == []


def test_canary_scope_current_result_drift_is_zero_write_and_zero_crawler(tmp_path):
    store, cache = stores(tmp_path)
    first, url, prior = _incomplete_canary_candidate(store, cache, "122870175", document="D1")
    newer = cache.record_success(
        "nbdeli", url, real_sku_id="122870175", sku_status="UPSTREAM_PROVIDED",
        title="更新标题", price="18.00", source="remote",
    )
    assert newer["id"] != prior["id"]
    calls = []
    with pytest.raises(ValueError, match="CANARY_PLAN_DRIFT"):
        run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {},
                  canary_scope=_canary_scope(first, url, prior["id"]), max_jobs=1)
    assert calls == [] and store.local_jobs() == []


def test_canary_scope_complete_remote_race_skips_crawler(tmp_path, monkeypatch):
    store, cache = stores(tmp_path)
    first, url, prior = _incomplete_canary_candidate(store, cache, "122870175", document="D1")
    lookup = cache.lookup_current
    reads = []
    def racing_lookup(mall, lookup_url):
        reads.append((mall, lookup_url))
        if len(reads) == 2:
            cache.record_success(
                "nbdeli", url, real_sku_id="122870175", sku_status="CONFIRMED",
                title="远端完整商品", price="18.00", source="remote",
            )
        return lookup(mall, lookup_url)
    monkeypatch.setattr(cache, "lookup_current", racing_lookup)
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {},
                        canary_scope=_canary_scope(first, url, prior["id"]), max_jobs=1)
    assert calls == []
    assert summary["cache_hits"] == 1
    assert store.local_jobs() == []


def test_canary_scope_rejects_multiple_jobs_before_writes(tmp_path):
    store, cache = stores(tmp_path)
    first, url, prior = _incomplete_canary_candidate(store, cache, "122870175", document="D1")
    with pytest.raises(ValueError, match="CANARY_MAX_JOBS"):
        run_local(store, cache, tmp_path, lambda _claims: {},
                  canary_scope=_canary_scope(first, url, prior["id"]), max_jobs=2)
    assert store.local_jobs() == []


@pytest.mark.parametrize("sku,title", [("", "齐心测试商品"), ("1005056013", "")])
def test_local_prewarm_incomplete_success_cannot_be_cache_hit(tmp_path, sku, title):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1005056013"
    candidate_id = candidate(store, "comix", url)
    run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": complete_result(sku=sku, title=title)}
    })
    assert cache.lookup_current("comix", url) is None
    assert store.candidate_by_id(candidate_id)["cache_status"] != "CACHE_HIT"
    assert store.local_jobs()[0]["state"] != "SUCCESS"
    assert store.local_jobs()[0]["error_text"] == "INCOMPLETE_CRAWLER_EVIDENCE"


def test_local_prewarm_placeholder_sku_is_rejected_by_shared_cache(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1005056013"
    candidate_id = candidate(store, "comix", url)
    run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": complete_result(sku="zhpq-placeholder")}
    })
    assert cache.lookup_current("comix", url) is None
    assert store.candidate_by_id(candidate_id)["cache_status"] != "CACHE_HIT"
    assert store.local_jobs()[0]["state"] != "SUCCESS"


def test_local_prewarm_non_success_status_cannot_write_complete_cache(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1005056013"
    candidate_id = candidate(store, "comix", url)
    result = complete_result()
    result["page_price_status"] = "FAILED"
    run_local(store, cache, tmp_path, lambda claims: {claims[0]["id"]: {"result": result}})
    assert cache.lookup_current("comix", url) is None
    assert store.candidate_by_id(candidate_id)["cache_status"] != "CACHE_HIT"


def test_price_only_remote_cache_is_enriched_by_complete_local_result(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1005056013"
    candidate_id = candidate(store, "comix", url)
    old = cache.record_success("comix", url, price="22.00", source="remote")
    summary = run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": complete_result()}
    })
    current = cache.lookup_current("comix", url)["entry"]
    assert summary["success"] == 1
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"
    assert current["price"] == "17.00"
    assert current["real_sku_id"] == "1005056013"
    assert current["sku_status"] == "CONFIRMED"
    assert cache.get_result(old["id"])["id"] == old["id"]


def test_lookup_url_cache_hit_absorbs_jslink_without_local_request(tmp_path):
    store, cache = stores(tmp_path)
    original = "https://www.jslink.com/item/7"
    lookup = "https://b2b.nbdeli.com/item/7"
    candidate_id = candidate(store, "nbdeli", original, lookup, status="REMOTE_DISPATCHED")
    cache.record_success("nbdeli", lookup, real_sku_id="7", sku_status="CONFIRMED",
                         title="得力商品", price="8.20", source="remote")
    summary = run_local(store, cache, tmp_path, lambda _claims: (_ for _ in ()).throw(AssertionError("duplicate crawl")))
    assert summary["cache_hits"] == 1
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"
    assert store.local_jobs() == []


def test_local_zero_price_never_becomes_customer_cache_success(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=321"
    candidate_id = candidate(store, "zdet", url)
    run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": {"page_price_value": "0", "page_price_status": "PRICE_IS_ZERO"}}
    })
    assert cache.lookup_current("zdet", url) is None
    assert store.candidate_by_id(candidate_id)["cache_status"] == "ROUTING_BLOCKED"
    assert store.local_jobs()[0]["state"] == "FAILED"


def test_remote_cache_win_before_local_commit_is_not_overwritten(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=456"
    candidate_id = candidate(store, "zdet", url)
    def execute(claims):
        cache.record_success("zdet", url, real_sku_id="456", sku_status="CONFIRMED",
                             title="远端商品", price="22.00", source="remote")
        return {claims[0]["id"]: {"result": complete_result(sku="456", price="21.00")}}
    run_local(store, cache, tmp_path, execute)
    assert cache.lookup_current("zdet", url)["entry"]["price"] == "22.00"
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"


def test_remote_candidate_without_terminal_proof_never_local_crawls(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1"
    candidate(store, "comix", url, status="REMOTE_DISPATCHED")
    run_local(store, cache, tmp_path,
              lambda _claims: (_ for _ in ()).throw(AssertionError("remote still uncertain")),
              remote_proof=lambda _candidate: "SUBMIT_IDENTITY_UNCERTAIN")
    assert store.local_jobs() == []


def test_terminal_comix_exact_no_result_uses_local_once(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/1005056013.html"
    candidate_id = candidate(store, "comix", url, status="REMOTE_DISPATCHED")
    summary = run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": complete_result()}
    }, remote_proof=lambda _candidate: "SAFE_FOR_LOCAL")
    assert summary["success"] == 1
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"


def test_lock_busy_defers_without_burning_local_attempt(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=999")
    summary = run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"deferred": True, "reason": "LOCK_BUSY"}
    })
    assert summary["deferred"] == 1
    assert store.local_jobs()[0]["state"] == "PENDING"
    assert store.local_jobs()[0]["attempt_count"] == 0


def test_risk_stop_does_not_launch_next_local_job(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=101")
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=102", document="D2")
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.append(claims[0]["exact_url"]) or {
        claims[0]["id"]: {"error": "RISK_STOP: 429"}
    })
    assert summary["failed"] == 2 and len(calls) == 1
    assert [job["state"] for job in store.local_jobs()] == ["RISK_STOP", "RISK_STOP"]


def test_default_remote_proof_accepts_exact_comix_no_result_only(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/1005056013.html"
    candidate_id = candidate(store, "comix", url, status="REMOTE_DISPATCHED")
    paths = runtime_paths(DATE, tmp_path / "runtime")
    day_store = DailyAuditStore(paths.state_path)
    day_store.ensure_run(DATE)
    token = day_store.acquire_lease(DATE, "seed", 60)
    job = day_store.prepare_remote_intent(token, "job", "task", "hash", mall_key="comix")
    crawl = day_store.ensure_crawl_work(token, "comix", "sku", url, "legacy-v1", "fp", source_id="D1")
    day_store.link_crawl_work_to_remote_job(token, crawl["id"], job["id"])
    with sqlite3.connect(day_store.path) as conn:
        conn.execute("UPDATE remote_jobs SET state='COMPLETED', remote_identity='remote-1' WHERE id=?", (job["id"],))
        conn.execute("UPDATE crawl_work SET state='NO_RESULT' WHERE id=?", (crawl["id"],))
    day_store.release_lease(token)
    store.record_candidate_result(candidate_id, cache_status="REMOTE_DISPATCHED", remote_job_id=int(job["id"]))
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {
        claims[0]["id"]: {"result": complete_result(price="23.00")}
    })
    assert summary["success"] == 1 and len(calls) == 1


def test_customer_unknown_submit_handoff_requires_four_prior_misses_and_fresh_absence(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/700"
    candidate_id = candidate(store, "comix", url, status="REMOTE_DISPATCHED")
    paths = runtime_paths(DATE, tmp_path / "runtime")
    day_store = DailyAuditStore(paths.state_path)
    day_store.ensure_run(DATE)
    token = day_store.acquire_lease(DATE, "seed", 60)
    job = day_store.prepare_remote_intent(token, "job", "task", "hash", mall_key="comix")
    crawl = day_store.ensure_crawl_work(token, "comix", "sku", url, "legacy-v1", "fp", source_id="D1")
    day_store.link_crawl_work_to_remote_job(token, crawl["id"], job["id"])
    with sqlite3.connect(day_store.path) as conn:
        conn.execute("UPDATE remote_jobs SET state='SUBMIT_UNKNOWN', post_attempted=1, recovery_attempts=3, remote_identity=NULL WHERE id=?", (job["id"],))
        conn.execute("UPDATE crawl_work SET state='SUBMIT_UNKNOWN' WHERE id=?", (crawl["id"],))
    day_store.release_lease(token)
    store.record_candidate_result(candidate_id, cache_status="REMOTE_DISPATCHED", remote_job_id=int(job["id"]))
    calls = []
    executor = lambda claims: calls.extend(claims) or {claims[0]["id"]: {
        "result": complete_result(sku="700", price="6.00"),
    }}
    run_local(store, cache, tmp_path, executor, fresh_reconcile=lambda _job, _day: "NOT_FOUND")
    assert calls == []
    with sqlite3.connect(day_store.path) as conn:
        conn.execute("UPDATE remote_jobs SET recovery_attempts=4 WHERE id=?", (job["id"],))
    summary = run_local(store, cache, tmp_path, executor, fresh_reconcile=lambda _job, _day: "NOT_FOUND")
    assert summary["success"] == 1 and len(calls) == 1


def test_unknown_submit_diagnostic_is_not_absence_proof():
    from app.services.submit_reconcile_policy import submit_absence_ready
    assert not submit_absence_ready({
        "state": "SUBMIT_UNKNOWN", "post_attempted": 1,
        "remote_identity": None, "recovery_attempts": 4,
        "reconcile_diagnostic": "request failed before a conclusive answer",
    })


def test_batch_unknown_fresh_reconcile_uses_exact_read_only_adapter(monkeypatch):
    from app.services.customer_prewarm_local import _fresh_reconcile_unknown
    from app.services import batch_zhaoshang_adapter as batch_module
    from types import SimpleNamespace

    calls = []
    class FakeBatchAdapter:
        def __init__(self, *, write_enabled):
            calls.append(("init", write_enabled))
        def restore_job(self, payload, *, expected_logical_job_key, expected_payload_sha256):
            calls.append(("restore", expected_logical_job_key, expected_payload_sha256))
            return payload
        def reconcile_unknown(self, prepared, *, timeout_seconds):
            calls.append(("reconcile", prepared["purpose"], timeout_seconds))
            return SimpleNamespace(status="NOT_FOUND", diagnostic="")
    monkeypatch.setattr(batch_module, "CnncBatchZhaoshangAdapter", FakeBatchAdapter)
    job = {
        "payload_json": '{"contract_version":"zhaoshang-batch-url-v1","purpose":"customer-prewarm"}',
        "logical_key": "exact-logical", "payload_hash": "exact-hash",
    }
    assert _fresh_reconcile_unknown(job, DATE) == "NOT_FOUND"
    assert calls == [("init", False), ("restore", "exact-logical", "exact-hash"),
                     ("reconcile", "customer-prewarm", 20.0)]


def test_cache_writer_preserves_remote_win_atomically(tmp_path):
    _store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/998"
    remote = cache.record_success("comix", url, price="22.00", source="remote")
    local = cache.record_success(
        "comix", url, price="21.00", source="customer-prewarm-local",
        preserve_valid_current=True,
    )
    assert local["id"] == remote["id"]
    assert cache.lookup_current("comix", url)["entry"]["price"] == "22.00"


def test_remote_win_between_recheck_and_atomic_cache_commit_stays_remote(tmp_path, monkeypatch):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=500"
    candidate(store, "zdet", url)
    original_record = cache.record_success
    def racing_record(mall, submitted, **kwargs):
        original_record(mall, submitted, real_sku_id="500", sku_status="CONFIRMED",
                        title="远端商品", price="22.00", source="remote")
        return original_record(mall, submitted, **kwargs)
    monkeypatch.setattr(cache, "record_success", racing_record)
    summary = run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"result": complete_result(sku="500", price="21.00")}
    })
    assert cache.lookup_current("zdet", url)["entry"]["price"] == "22.00"
    assert store.local_jobs()[0]["state"] == "CACHE_HIT"
    assert summary["cache_hits"] == 1


def test_missing_zdet_environment_is_durable_script_missing_not_manual(tmp_path):
    from app.services.customer_prewarm_local import run_local_prewarm_pass

    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=42"
    candidate(store, "zdet", url)
    summary = run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime",
        execute=lambda _claims: (_ for _ in ()).throw(AssertionError("missing script executed")),
        capability_ready=lambda _cap: False,
    )
    assert summary["script_missing"] == 1
    assert store.local_jobs()[0]["state"] == "SCRIPT_MISSING"


def test_existing_fixed_python_makes_zdet_ready_without_script_missing(tmp_path):
    from app.services import customer_prewarm_local as module
    from app.services.incremental_local_fallback import DEFAULT_CRAWLER_PYTHON
    from app.services.local_crawler_capability import capability_for_url

    if not DEFAULT_CRAWLER_PYTHON.is_file():
        pytest.skip("fixed production crawler Python is not installed on this host")
    url = "https://b.zdet.net/mall/item?id=42"
    capability = capability_for_url("zdet", url, "prewarm")
    assert capability is not None
    assert module._ready(capability)
    store, cache = stores(tmp_path)
    candidate(store, "zdet", url)
    calls = []
    summary = module.run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime",
        execute=lambda claims: calls.extend(claims) or {
            claims[0]["id"]: {"result": complete_result(sku="42", price="19.50")}
        },
    )
    assert summary["script_missing"] == 0
    assert summary["success"] == 1 and len(calls) == 1


def test_zdet_default_executor_uses_step1_fixed_python(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module
    from app.services.incremental_local_fallback import DEFAULT_CRAWLER_PYTHON

    url = "https://b.zdet.net/mall/item?id=123"
    monkeypatch.setattr(module, "verify_crawler_revision", lambda _root: "9e4c1c1b182adcf3776a8ae5fcbbd6ba59a5911b")
    commands = []
    def fake_run(command, **_kwargs):
        commands.append(command)
        book = Workbook()
        sheet = book.active
        sheet.append(["商城商品编码", "商品标题", "商品价格", "商品链接", "采集状态", "失败原因"])
        sheet.append(["123", "item", "31.00", url, "SUCCESS", ""])
        book.save(command[command.index("--output") + 1])
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    outcome = module.execute_pinned_zdet_crawler(
        [{"id": 7, "mall_key": "zdet", "exact_url": url}],
        runtime_root=tmp_path / "runtime", crawler_root=tmp_path / "release",
    )
    assert commands[0][0] == str(DEFAULT_CRAWLER_PYTHON)
    assert outcome[7]["result"]["page_price_value"] == "31.00"


def test_executor_configuration_failure_settles_claim_and_stops_batch(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=101")
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=102", document="D2")
    calls = []
    def broken(_claims):
        calls.append(1)
        raise ValueError("pinned crawler revision mismatch")
    summary = run_local(store, cache, tmp_path, broken)
    assert len(calls) == 1 and summary["failed"] == 2
    assert [job["state"] for job in store.local_jobs()] == ["FAILED", "FAILED"]


def test_zdet_accepts_explicit_python_override_and_exact_xlsx(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    url = "https://b.zdet.net/mall/item?id=123"
    python_path = tmp_path / "zdet-python.exe"
    python_path.touch()
    monkeypatch.setattr(module, "verify_crawler_revision", lambda _root: "9e4c1c1b182adcf3776a8ae5fcbbd6ba59a5911b")
    def fake_run(command, **_kwargs):
        assert command[0] == str(python_path)
        assert command[command.index("--site") + 1] == "zdet"
        book = Workbook()
        sheet = book.active
        sheet.append(["商城商品编码", "商品标题", "商品价格", "商品链接", "采集状态", "失败原因"])
        sheet.append(["123", "item", "31.00", url, "SUCCESS", ""])
        book.save(command[command.index("--output") + 1])
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    outcome = module.execute_pinned_zdet_crawler(
        [{"id": 7, "mall_key": "zdet", "exact_url": url}],
        runtime_root=tmp_path / "runtime", crawler_root=tmp_path / "release",
        python_path=python_path,
    )
    assert outcome[7]["result"]["page_price_value"] == "31.00"


def test_default_local_executor_budget_stays_below_scheduler_child_limit(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    calls = []
    monkeypatch.setattr(module, "execute_pinned_crawler", lambda _claims, **kwargs: calls.append(kwargs) or {})
    module._default_execute(
        [{"id": 1, "mall_key": "comix", "exact_url": "https://www.qx.com/item/1"}],
        tmp_path / "runtime",
    )
    assert calls[0]["timeout_seconds"] <= 105


def test_prewarm_local_stale_claim_recovers(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=701"
    candidate(store, "zdet", url)
    job = store.ensure_local_job("zdet", url, "ROUTING_BLOCKED")
    start = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    assert store.claim_local_job(job["id"], start.isoformat())
    calls = []
    blocked = run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {}, now=start)
    assert blocked["claimed"] == 0 and calls == []
    assert store.local_jobs()[0]["state"] == "CLAIMED"
    recovered = run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {
        claims[0]["id"]: {"result": complete_result(sku="701", price="12.00")}
    }, now=start + timedelta(minutes=30))
    assert recovered["success"] == 1 and len(calls) == 1
    assert store.local_jobs()[0]["attempt_count"] == 2
    assert store.local_jobs()[0]["state"] == "SUCCESS"


def test_prewarm_local_claim_lease_boundary_and_crash_attempt_cap(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=710"
    candidate(store, "zdet", url)
    job = store.ensure_local_job("zdet", url, "ROUTING_BLOCKED")
    start = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    assert store.claim_local_job(job["id"], start.isoformat())
    never = lambda _claims: (_ for _ in ()).throw(AssertionError("lease not expired"))
    run_local(store, cache, tmp_path, never, now=start + timedelta(seconds=149))
    assert store.local_jobs()[0]["state"] == "CLAIMED"
    for offset in (151, 302):
        now = start + timedelta(seconds=offset)
        assert store.recover_stale_local_claims(now.isoformat()) == 1
        assert store.claim_local_job(job["id"], now.isoformat())
    assert store.local_jobs()[0]["state"] == "CLAIMED"
    run_local(store, cache, tmp_path, never, now=start + timedelta(seconds=453))
    assert store.local_jobs()[0]["state"] == "FAILED"
    assert store.local_jobs()[0]["attempt_count"] == 3


def test_prewarm_local_transient_failure_retries(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=702")
    start = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    calls = []
    def execute(claims):
        calls.append(claims)
        return {claims[0]["id"]: {"error": "NETWORK_TIMEOUT", "retryable": True}} if len(calls) == 1 else {
            claims[0]["id"]: {"result": complete_result(sku="702", price="12.00")}
        }
    run_local(store, cache, tmp_path, execute, now=start)
    assert store.local_jobs()[0]["state"] == "RETRY_WAIT"
    run_local(store, cache, tmp_path, execute, now=start + timedelta(seconds=59))
    assert len(calls) == 1
    run_local(store, cache, tmp_path, execute, now=start + timedelta(seconds=60))
    assert len(calls) == 2
    assert store.local_jobs()[0]["state"] == "SUCCESS"
    assert store.local_jobs()[0]["attempt_count"] == 2


def test_prewarm_local_temporary_error_never_becomes_terminal_from_false_flag(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=718")
    run_local(store, cache, tmp_path, lambda claims: {
        claims[0]["id"]: {"error": "TEMPORARY_TIMEOUT", "retryable": False}
    })
    assert store.local_jobs()[0]["state"] == "RETRY_WAIT"


def test_prewarm_local_retry_caps(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=703")
    start = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    calls = []
    def execute(claims):
        calls.append(claims)
        return {claims[0]["id"]: {"error": "TEMPORARY_TIMEOUT", "retryable": True}}
    for offset in (0, 60, 180):
        run_local(store, cache, tmp_path, execute, now=start + timedelta(seconds=offset))
    run_local(store, cache, tmp_path, execute, now=start + timedelta(days=1))
    assert len(calls) == 3
    assert store.local_jobs()[0]["attempt_count"] == 3
    assert store.local_jobs()[0]["state"] == "FAILED"


def test_prewarm_local_risk_stop_never_retries(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=704")
    start = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    calls = []
    def execute(claims):
        calls.append(claims)
        return {claims[0]["id"]: {"error": "CAPTCHA: 403", "retryable": True}}
    run_local(store, cache, tmp_path, execute, now=start)
    run_local(store, cache, tmp_path, execute, now=start + timedelta(days=1))
    assert len(calls) == 1
    assert store.local_jobs()[0]["state"] == "RISK_STOP"


def test_prewarm_local_pass_respects_total_budget(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=705")
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {}, pass_budget_seconds=1)
    assert summary["claimed"] == 0 and calls == []
    assert store.local_jobs() == []


def test_prewarm_local_budget_stops_before_unbounded_remote_proof(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "comix", "https://www.qx.com/item/717", status="REMOTE_DISPATCHED")
    proofs = []
    run_local(store, cache, tmp_path, lambda _claims: {},
              remote_proof=lambda row: proofs.append(row) or "SAFE_FOR_LOCAL",
              pass_budget_seconds=1)
    assert proofs == []
    assert store.local_jobs() == []


def test_prewarm_local_batches_claims_in_one_executor_call(tmp_path):
    store, cache = stores(tmp_path)
    for index in (706, 707, 708):
        candidate(store, "zdet", f"https://b.zdet.net/mall/item?id={index}", document=f"D{index}")
    calls = []
    def execute(claims):
        calls.append(tuple(claims))
        return {claim["id"]: {"result": complete_result(
            sku=claim["exact_url"].split("=")[-1], price="12.00",
        )} for claim in claims}
    summary = run_local(store, cache, tmp_path, execute, max_jobs=5)
    assert len(calls) == 1 and len(calls[0]) == 3
    assert summary["success"] == 3


def test_prewarm_local_one_executor_kind_per_pass(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=711")
    candidate(store, "comix", "https://www.qx.com/item/712", document="D2")
    calls = []
    def execute(claims):
        calls.append(tuple(claims))
        return {claim["id"]: {"result": complete_result(
            sku=claim["exact_url"].split("/")[-1] if claim["mall_key"] == "comix" else "711",
            price="12.00",
        )} for claim in claims}
    run_local(store, cache, tmp_path, execute)
    run_local(store, cache, tmp_path, execute)
    assert len(calls) == 2
    assert [[claim["mall_key"] for claim in batch] for batch in calls] == [["zdet"], ["comix"]]


class LocalBudgetClock:
    def __init__(self):
        self.elapsed = 0.0

    def monotonic(self):
        return self.elapsed

    def advance(self, seconds):
        self.elapsed += seconds


@pytest.mark.parametrize("ready_count", [1, 2])
def test_ready_zdet_batch_executes_before_other_kind_remote_proofs(tmp_path, monkeypatch, ready_count):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    ready_urls = [f"https://b.zdet.net/mall/item?id={730 + index}" for index in range(ready_count)]
    for index, url in enumerate(ready_urls):
        candidate(store, "zdet", url, document=f"ready-{index}")
    for index in range(3):
        candidate(store, "comix", f"https://www.qx.com/item/{740 + index}",
                  document=f"other-{index}", status="REMOTE_DISPATCHED")
    proofs = []
    executions = []

    def proof(row):
        proofs.append(row["id"])
        clock.advance(20)
        return "SAFE_FOR_LOCAL"

    def execute(claims):
        executions.append(tuple(claims))
        return {claim["id"]: {"result": complete_result(sku=claim["exact_url"].split("=")[-1])}
                for claim in claims}

    summary = run_local(store, cache, tmp_path, execute, remote_proof=proof, max_jobs=5)
    assert summary["success"] == ready_count and summary["deferred"] == 0
    assert len(executions) == 1
    assert [claim["exact_url"] for claim in executions[0]] == ready_urls
    assert proofs == []
    assert all(job["state"] == "SUCCESS" and job["attempt_count"] == 1 for job in store.local_jobs())
    assert len(store.local_jobs()) == ready_count
    assert all(cache.lookup_current("zdet", url)["entry"]["sku_status"] == "CONFIRMED" for url in ready_urls)


def test_ready_same_kind_batch_reserves_execution_before_later_double_proof(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    first = candidate(store, "zdet", "https://b.zdet.net/mall/item?id=750")
    second = candidate(store, "zdet", "https://b.zdet.net/mall/item?id=751", document="D2", status="REMOTE_DISPATCHED")
    third = candidate(store, "zdet", "https://b.zdet.net/mall/item?id=752", document="D3", status="REMOTE_DISPATCHED")
    proofs = []
    remaining_at_execute = []

    def proof(row):
        proofs.append(row["id"])
        clock.advance(20)
        return "SAFE_FOR_LOCAL"

    def execute(claims):
        remaining_at_execute.append(110 - clock.elapsed)
        return {claim["id"]: {"result": complete_result(sku=claim["exact_url"].split("=")[-1])}
                for claim in claims}

    summary = run_local(store, cache, tmp_path, execute, remote_proof=proof, max_jobs=5)
    assert summary["success"] == 2 and summary["deferred"] == 0
    assert remaining_at_execute == [70]
    assert proofs == [second, second]
    assert store.candidate_by_id(first)["cache_status"] == "CACHE_HIT"
    assert store.candidate_by_id(second)["cache_status"] == "CACHE_HIT"
    assert store.candidate_by_id(third)["cache_status"] == "REMOTE_DISPATCHED"
    assert [job["state"] for job in store.local_jobs()] == ["SUCCESS", "SUCCESS"]


def test_ready_batch_keeps_execution_reserve_before_opening_second_claim(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    first = candidate(store, "zdet", "https://b.zdet.net/mall/item?id=760")
    second = candidate(store, "zdet", "https://b.zdet.net/mall/item?id=761", document="D2", status="REMOTE_DISPATCHED")
    proofs = []
    remaining_at_execute = []

    def proof(row):
        proofs.append(row["id"])
        clock.advance(20)
        return "SAFE_FOR_LOCAL"

    def execute(claims):
        remaining_at_execute.append(90 - clock.elapsed)
        return {claim["id"]: {"result": complete_result(sku=claim["exact_url"].split("=")[-1])}
                for claim in claims}

    summary = run_local(store, cache, tmp_path, execute, remote_proof=proof, pass_budget_seconds=90)
    assert summary["success"] == 1
    assert remaining_at_execute == [70]
    assert proofs == [second]
    assert store.candidate_by_id(first)["cache_status"] == "CACHE_HIT"
    assert store.candidate_by_id(second)["cache_status"] == "REMOTE_DISPATCHED"
    assert summary["claimed"] == 1 and summary["deferred"] == 0
    assert len(store.local_jobs()) == 1
    assert store.local_jobs()[0]["state"] == "SUCCESS"
    assert store.local_jobs()[0]["attempt_count"] == 1


def test_max_jobs_ready_batch_flushes_without_probing_next_candidate(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    first_url = "https://b.zdet.net/mall/item?id=770"
    candidate(store, "zdet", first_url)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=771", document="D2", status="REMOTE_DISPATCHED")
    proofs = []
    timeouts = []

    def proof(row):
        proofs.append(row["id"])
        clock.advance(20)
        return "SAFE_FOR_LOCAL"

    def execute(claims, _root, *, timeout_seconds):
        timeouts.append(timeout_seconds)
        return {claim["id"]: {"result": complete_result(sku="770")} for claim in claims}

    monkeypatch.setattr(module, "_default_execute", execute)
    summary = module.run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime", capability_ready=lambda _cap: True,
        remote_proof=proof, max_jobs=1,
    )
    assert summary["success"] == 1
    assert proofs == []
    assert timeouts == [95]
    assert len(store.local_jobs()) == 1
    assert cache.lookup_current("zdet", first_url)["entry"]["real_sku_id"] == "770"


def test_unavailable_executor_never_spends_remote_proof_budget(tmp_path):
    from app.services.customer_prewarm_local import run_local_prewarm_pass

    store, cache = stores(tmp_path)
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=780", status="REMOTE_DISPATCHED")
    proofs = []
    summary = run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime",
        capability_ready=lambda _cap: False,
        remote_proof=lambda row: proofs.append(row["id"]) or "SAFE_FOR_LOCAL",
        execute=lambda _claims: pytest.fail("unavailable executor must not run"),
    )
    assert proofs == []
    assert summary["claimed"] == 0 and summary["script_missing"] == 1
    assert store.local_jobs()[0]["state"] == "SCRIPT_MISSING"
    assert store.local_jobs()[0]["attempt_count"] == 0


@pytest.mark.parametrize("second_proof", ["SUBMIT_IDENTITY_UNCERTAIN", "REMOTE_STILL_ACTIVE", "REMOTE_RESULT_WON"])
def test_ready_batch_does_not_bypass_later_exact_remote_preflight(tmp_path, second_proof):
    store, cache = stores(tmp_path)
    first_url = "https://b.zdet.net/mall/item?id=790"
    second_url = "https://b.zdet.net/mall/item?id=791"
    candidate(store, "zdet", first_url)
    second = candidate(store, "zdet", second_url, document="D2", status="REMOTE_DISPATCHED")
    proofs = iter(("SAFE_FOR_LOCAL", second_proof))
    executed_urls = []

    def execute(claims):
        executed_urls.extend(claim["exact_url"] for claim in claims)
        return {claim["id"]: {"result": complete_result(sku="790")} for claim in claims}

    summary = run_local(store, cache, tmp_path, execute, remote_proof=lambda _row: next(proofs))
    assert summary["success"] == 1 and summary["deferred"] == 1
    assert executed_urls == [first_url]
    assert store.candidate_by_id(second)["cache_status"] == "REMOTE_DISPATCHED"
    assert cache.lookup_current("zdet", second_url) is None
    assert store.local_jobs()[1]["state"] == "PENDING"
    assert store.local_jobs()[1]["attempt_count"] == 0


def test_ready_batch_retains_second_cache_winner_before_remote_preflight(tmp_path):
    store, cache = stores(tmp_path)
    first_url = "https://b.zdet.net/mall/item?id=795"
    second_url = "https://b.zdet.net/mall/item?id=796"
    candidate(store, "zdet", first_url)
    second = candidate(store, "zdet", second_url, document="D2", status="REMOTE_DISPATCHED")
    proofs = []
    executed_urls = []

    def proof(row):
        proofs.append(row["id"])
        cache.record_success("zdet", second_url, real_sku_id="796", sku_status="CONFIRMED",
                             title="remote winner", price="23.00", source="remote")
        return "SAFE_FOR_LOCAL"

    def execute(claims):
        executed_urls.extend(claim["exact_url"] for claim in claims)
        return {claim["id"]: {"result": complete_result(sku="795")} for claim in claims}

    summary = run_local(store, cache, tmp_path, execute, remote_proof=proof)
    assert summary["success"] == 1 and summary["cache_hits"] == 1
    assert executed_urls == [first_url]
    assert proofs == [second]
    assert store.local_jobs()[1]["state"] == "CACHE_HIT"
    assert cache.lookup_current("zdet", second_url)["entry"]["source"] == "remote"


@pytest.mark.parametrize("maintenance_mall", ["zdet", "comix"])
def test_ready_batch_executes_before_full_cached_candidate_absorption(tmp_path, monkeypatch, maintenance_mall):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    first_url = "https://b.zdet.net/mall/item?id=800"
    first = candidate(store, "zdet", first_url)
    maintenance_ids = set()
    for index in range(5):
        url = (f"https://b.zdet.net/mall/item?id={810 + index}" if maintenance_mall == "zdet"
               else f"https://www.qx.com/item/{810 + index}")
        item_id = candidate(store, maintenance_mall, url, document=f"cached-{index}", status="CACHE_HIT")
        maintenance_ids.add(item_id)
        cache.record_success(maintenance_mall, url, real_sku_id=str(810 + index), sku_status="CONFIRMED",
                             title="cached fixture", price="17.00", source="remote")
    original_record = store.record_candidate_result
    absorbed_ids = []
    events = []

    def slow_record(candidate_id, **kwargs):
        if candidate_id in maintenance_ids:
            assert store.local_jobs()[0]["state"] == "SUCCESS"
            events.append("maintenance")
            absorbed_ids.append(candidate_id)
            clock.advance(80)
        return original_record(candidate_id, **kwargs)

    monkeypatch.setattr(store, "record_candidate_result", slow_record)
    executed_urls = []

    def execute(claims):
        assert absorbed_ids == []
        events.append("execute")
        executed_urls.extend(claim["exact_url"] for claim in claims)
        return {claim["id"]: {"result": complete_result(sku="800")} for claim in claims}

    summary = run_local(store, cache, tmp_path, execute)
    assert summary["success"] == 1 and summary["deferred"] == 0
    assert executed_urls == [first_url]
    assert absorbed_ids == ([min(maintenance_ids)] if maintenance_mall == "zdet" else [])
    assert events == (["execute", "maintenance"] if maintenance_mall == "zdet" else ["execute"])
    assert store.candidate_by_id(first)["cache_status"] == "CACHE_HIT"
    assert len(store.local_jobs()) == 1 and store.local_jobs()[0]["attempt_count"] == 1
    assert len(cache.document_references("cached-0")) == int(maintenance_mall == "zdet")
    assert all(cache.document_references(f"cached-{index}") == [] for index in range(1, 5))


def test_ready_batch_does_not_spend_budget_on_unsupported_script_missing_writes(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    first_url = "https://b.zdet.net/mall/item?id=820"
    candidate(store, "zdet", first_url)
    for index in range(5):
        candidate(store, "jd", f"https://item.jd.com/{830 + index}.html", document=f"unsupported-{index}")
    original_missing = store.mark_local_script_missing
    missing_writes = []

    def slow_missing(mall, url, reason):
        missing_writes.append(mall)
        clock.advance(80)
        return original_missing(mall, url, reason)

    monkeypatch.setattr(store, "mark_local_script_missing", slow_missing)
    summary = run_local(store, cache, tmp_path, lambda claims: {
        claim["id"]: {"result": complete_result(sku="820")} for claim in claims
    })
    assert summary["success"] == 1 and summary["deferred"] == 0
    assert missing_writes == []
    assert [job["state"] for job in store.local_jobs()] == ["SUCCESS"]
    assert store.local_jobs()[0]["attempt_count"] == 1


def test_ready_batch_flushes_before_unavailable_same_kind_maintenance(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    for index in range(6):
        candidate(store, "zdet", f"https://b.zdet.net/mall/item?id={840 + index}", document=f"same-{index}")
    original_claim = store.claim_local_job
    original_missing = store.mark_local_script_missing
    first_claimed = []
    missing_writes = []
    events = []

    def claim(*args, **kwargs):
        value = original_claim(*args, **kwargs)
        if value is not None:
            first_claimed.append(value["id"])
        return value

    def slow_missing(mall, url, reason):
        assert store.local_jobs()[0]["state"] == "SUCCESS"
        events.append("maintenance")
        missing_writes.append(mall)
        clock.advance(80)
        return original_missing(mall, url, reason)

    monkeypatch.setattr(store, "claim_local_job", claim)
    monkeypatch.setattr(store, "mark_local_script_missing", slow_missing)

    def execute(claims):
        assert missing_writes == []
        events.append("execute")
        return {claim["id"]: {"result": complete_result(sku="840")} for claim in claims}

    summary = module.run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime",
        capability_ready=lambda _cap: not first_claimed,
        execute=execute,
    )
    assert summary["success"] == 1 and summary["deferred"] == 0
    assert missing_writes == ["zdet"] and events == ["execute", "maintenance"]
    assert [job["state"] for job in store.local_jobs()] == ["SUCCESS", "SCRIPT_MISSING"]
    assert [job["attempt_count"] for job in store.local_jobs()] == [1, 0]


@pytest.mark.parametrize("lookup_cost, expected_success, expected_remaining, expected_reads", [
    (20, 2, 70, 2), (30, 1, 80, 1),
])
def test_ready_batch_reserves_execution_before_later_cache_miss_reads(
    tmp_path, monkeypatch, lookup_cost, expected_success, expected_remaining, expected_reads,
):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    first_url = "https://b.zdet.net/mall/item?id=850"
    candidate(store, "zdet", first_url)
    later_urls = [f"https://b.zdet.net/mall/item?id={851 + index}" for index in range(4)]
    for index, url in enumerate(later_urls):
        candidate(store, "zdet", url, document=f"later-{index}")
    original_lookup = cache.lookup_current
    selection_reads = []

    def slow_lookup(mall, url):
        if url in later_urls:
            selection_reads.append(url)
            clock.advance(lookup_cost)
        return original_lookup(mall, url)

    monkeypatch.setattr(cache, "lookup_current", slow_lookup)
    remaining_at_execute = []

    def execute(claims):
        remaining_at_execute.append(110 - clock.elapsed)
        # The simulated cost belongs to selection; settlement uses normal reads.
        monkeypatch.setattr(cache, "lookup_current", original_lookup)
        return {claim["id"]: {"result": complete_result(sku=claim["exact_url"].split("=")[-1])}
                for claim in claims}

    summary = run_local(store, cache, tmp_path, execute)
    assert summary["success"] == expected_success and summary["deferred"] == 0
    assert remaining_at_execute == [expected_remaining]
    assert selection_reads == [later_urls[0]] * expected_reads
    assert [job["state"] for job in store.local_jobs()] == ["SUCCESS"] * expected_success


@pytest.mark.parametrize("maintenance_kind", ["cache", "script_missing"])
def test_two_phase_executes_later_zdet_before_two_heavy_maintenance_items(
    tmp_path, monkeypatch, maintenance_kind,
):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    maintenance_ids = []
    for index in range(2):
        mall = "zdet" if maintenance_kind == "cache" else "jd"
        url = (f"https://b.zdet.net/mall/item?id={880 + index}" if mall == "zdet"
               else f"https://item.jd.com/{880 + index}.html")
        maintenance_ids.append(candidate(store, mall, url, document=f"maintenance-{index}"))
        if maintenance_kind == "cache":
            cache.record_success(mall, url, real_sku_id=str(880 + index), sku_status="CONFIRMED",
                                 title="cached fixture", price="17.00", source="remote")
    later_url = "https://b.zdet.net/mall/item?id=882"
    later = candidate(store, "zdet", later_url, document="later")
    events = []
    states_at_maintenance = []
    original_record = store.record_candidate_result
    original_missing = store.mark_local_script_missing

    def maintain():
        events.append("maintenance")
        jobs = [job for job in store.local_jobs() if job["lookup_url"] == later_url]
        states_at_maintenance.append(jobs[0]["state"] if jobs else None)
        clock.advance(80)

    def record(candidate_id, **kwargs):
        if candidate_id in maintenance_ids:
            maintain()
        return original_record(candidate_id, **kwargs)

    def missing(*args, **kwargs):
        maintain()
        return original_missing(*args, **kwargs)

    monkeypatch.setattr(store, "record_candidate_result", record)
    monkeypatch.setattr(store, "mark_local_script_missing", missing)

    def execute(claims):
        events.append("execute")
        assert [claim["exact_url"] for claim in claims] == [later_url]
        return {claim["id"]: {"result": complete_result(sku="882")} for claim in claims}

    summary = run_local(store, cache, tmp_path, execute)
    assert summary["success"] == 1 and summary["deferred"] == 0
    assert events[0] == "execute" and "maintenance" in events[1:]
    assert states_at_maintenance == ["SUCCESS"] * len(states_at_maintenance)
    assert store.candidate_by_id(later)["cache_status"] == "CACHE_HIT"
    assert next(job for job in store.local_jobs() if job["lookup_url"] == later_url)["attempt_count"] == 1


def test_two_phase_without_jobs_drains_cache_and_missing_maintenance(tmp_path):
    store, cache = stores(tmp_path)
    cached_url = "https://b.zdet.net/mall/item?id=890"
    cached = candidate(store, "zdet", cached_url, document="cached-doc")
    cache.record_success("zdet", cached_url, real_sku_id="890", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    candidate(store, "jd", "https://item.jd.com/891.html", document="missing-doc")
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("no executable jobs"))
    assert summary["claimed"] == 0 and summary["cache_hits"] == 1 and summary["script_missing"] == 1
    assert store.candidate_by_id(cached)["cache_status"] == "CACHE_HIT"
    assert len(cache.document_references("cached-doc")) == 1
    assert [job["state"] for job in store.local_jobs()] == ["SCRIPT_MISSING"]


def test_two_phase_maintenance_stops_before_next_item_when_deadline_is_spent(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    cached_ids = []
    for index in range(3):
        url = f"https://b.zdet.net/mall/item?id={900 + index}"
        cached_ids.append(candidate(store, "zdet", url, document=f"cached-{index}"))
        cache.record_success("zdet", url, real_sku_id=str(900 + index), sku_status="CONFIRMED",
                             title="cached fixture", price="17.00", source="remote")
    original_record = store.record_candidate_result
    maintained = []

    def record(candidate_id, **kwargs):
        maintained.append(candidate_id)
        result = original_record(candidate_id, **kwargs)
        clock.advance(101)
        return result

    monkeypatch.setattr(store, "record_candidate_result", record)
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("no executable jobs"))
    assert maintained == [cached_ids[0]]
    assert summary["cache_hits"] == 1
    assert store.candidate_by_id(cached_ids[1])["cache_status"] == "ROUTING_BLOCKED"
    assert store.candidate_by_id(cached_ids[2])["cache_status"] == "ROUTING_BLOCKED"


def test_two_phase_checks_deadline_again_after_fresh_maintenance_lookup(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    url = "https://b.zdet.net/mall/item?id=910"
    cached = candidate(store, "zdet", url, document="cached-doc")
    cache.record_success("zdet", url, real_sku_id="910", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    original_lookup = cache.lookup_current
    reads = []

    def lookup(mall, target):
        reads.append(target)
        result = original_lookup(mall, target)
        if len(reads) == 2:
            clock.advance(101)
        return result

    monkeypatch.setattr(cache, "lookup_current", lookup)
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("no executable jobs"))
    assert reads == [url, url]
    assert summary["cache_hits"] == 0
    assert store.candidate_by_id(cached)["cache_status"] == "ROUTING_BLOCKED"
    assert cache.document_references("cached-doc") == []


@pytest.mark.parametrize("lookup_cost, expected_adopted", [(20, 2), (80, 0)])
def test_two_phase_cache_only_collection_preserves_maintenance_budget(
    tmp_path, monkeypatch, lookup_cost, expected_adopted,
):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    cached_ids = []
    for index in range(10):
        url = f"https://b.zdet.net/mall/item?id={970 + index}"
        cached_ids.append(candidate(store, "zdet", url, document=f"cached-{index}"))
        cache.record_success("zdet", url, real_sku_id=str(970 + index), sku_status="CONFIRMED",
                             title="cached fixture", price="17.00", source="remote")
    original_lookup = cache.lookup_current
    original_record = store.record_candidate_result
    original_attach = cache.attach_document_reference
    operation_starts = []

    def lookup(mall, url):
        operation_starts.append(("lookup", clock.elapsed))
        result = original_lookup(mall, url)
        clock.advance(lookup_cost)
        return result

    def record(*args, **kwargs):
        operation_starts.append(("record", clock.elapsed))
        return original_record(*args, **kwargs)

    def attach(*args, **kwargs):
        operation_starts.append(("attach", clock.elapsed))
        return original_attach(*args, **kwargs)

    monkeypatch.setattr(cache, "lookup_current", lookup)
    monkeypatch.setattr(store, "record_candidate_result", record)
    monkeypatch.setattr(cache, "attach_document_reference", attach)
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    assert summary["cache_hits"] == expected_adopted and summary["claimed"] == 0
    assert all(start < 110 for _operation, start in operation_starts)
    assert [store.candidate_by_id(item_id)["cache_status"] for item_id in cached_ids] == (
        ["CACHE_HIT"] * expected_adopted + ["ROUTING_BLOCKED"] * (10 - expected_adopted)
    )
    assert sum(bool(cache.document_references(f"cached-{index}")) for index in range(10)) == expected_adopted


def test_two_phase_stops_before_lookup_after_slow_fresh_candidate_read(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    url = "https://b.zdet.net/mall/item?id=985"
    cached = candidate(store, "zdet", url, document="cached-doc")
    cache.record_success("zdet", url, real_sku_id="985", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    original_candidate = store.candidate_by_id
    original_lookup = cache.lookup_current
    lookup_starts = []

    def read_candidate(candidate_id):
        result = original_candidate(candidate_id)
        clock.advance(101)
        return result

    def lookup(mall, target):
        lookup_starts.append(clock.elapsed)
        return original_lookup(mall, target)

    monkeypatch.setattr(store, "candidate_by_id", read_candidate)
    monkeypatch.setattr(cache, "lookup_current", lookup)
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    assert lookup_starts == [0]
    assert summary["cache_hits"] == 0
    assert original_candidate(cached)["cache_status"] == "ROUTING_BLOCKED"
    assert cache.document_references("cached-doc") == []


def test_two_phase_bounds_each_document_reference_in_cache_maintenance(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    url = "https://b.zdet.net/mall/item?id=920"
    cached = candidate(store, "zdet", url, document="reference-0")
    for index in range(1, 4):
        store.upsert_link(f"reference-{index}", url, mall="zdet", lookup_url=url, business_date=DATE)
    cache.record_success("zdet", url, real_sku_id="920", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    original_attach = cache.attach_document_reference
    attached = []

    def attach(document_id, **kwargs):
        attached.append(document_id)
        result = original_attach(document_id, **kwargs)
        clock.advance(55)
        return result

    monkeypatch.setattr(cache, "attach_document_reference", attach)
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("no executable jobs"))
    assert attached == ["reference-0", "reference-1"]
    assert summary["cache_hits"] == 1 and store.candidate_by_id(cached)["cache_status"] == "CACHE_HIT"
    assert cache.document_references("reference-2") == []
    assert cache.document_references("reference-3") == []
    second = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    assert second["cache_hits"] == 1
    assert attached == [f"reference-{index}" for index in range(4)]
    assert all(len(cache.document_references(f"reference-{index}")) == 1 for index in range(4))
    third = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    assert third["cache_hits"] == 1 and len(attached) == 4


@pytest.mark.parametrize("mismatch", ["identity_id", "mall", "original_url"])
def test_two_phase_does_not_skip_inexact_existing_document_references(tmp_path, monkeypatch, mismatch):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=925"
    candidate(store, "zdet", url, document="cached-doc")
    cache.record_success("zdet", url, real_sku_id="925", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    cache.attach_document_reference("cached-doc", mall="zdet", url=url, source="detail")
    original_references = cache.document_references
    original_attach = cache.attach_document_reference
    attached = []

    def references(document_id):
        rows = original_references(document_id)
        for row in rows:
            row[mismatch] = -1 if mismatch == "identity_id" else "different fixture key"
        return rows

    def attach(document_id, **kwargs):
        attached.append(document_id)
        if mismatch == "identity_id":
            from app.services.shared_crawl_cache import AliasConflictError
            raise AliasConflictError("fixture conflicting document identity")
        return original_attach(document_id, **kwargs)

    monkeypatch.setattr(cache, "document_references", references)
    monkeypatch.setattr(cache, "attach_document_reference", attach)
    if mismatch == "identity_id":
        from app.services.shared_crawl_cache import AliasConflictError
        with pytest.raises(AliasConflictError, match="fixture conflicting document identity"):
            run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    else:
        summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
        assert summary["cache_hits"] == 1
    assert attached == ["cached-doc"]
    assert original_references("cached-doc")[0]["source"] == "detail"


def test_two_phase_existing_reference_preserves_first_source_without_another_transaction(tmp_path, monkeypatch):
    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=927"
    candidate(store, "zdet", url, document="cached-doc")
    cache.record_success("zdet", url, real_sku_id="927", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    cache.attach_document_reference("cached-doc", mall="zdet", url=url, source="first-source")
    prior = cache.document_references("cached-doc")
    monkeypatch.setattr(cache, "attach_document_reference", lambda *_args, **_kwargs: pytest.fail("exact reference needs no transaction"))
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    assert summary["cache_hits"] == 1
    assert cache.document_references("cached-doc") == prior


def test_two_phase_stops_attach_after_slow_existing_reference_read(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    clock = LocalBudgetClock()
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    url = "https://b.zdet.net/mall/item?id=928"
    item_id = candidate(store, "zdet", url, document="cached-doc")
    cache.record_success("zdet", url, real_sku_id="928", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    original_references = cache.document_references

    def references(document_id):
        rows = original_references(document_id)
        clock.advance(101)
        return rows

    monkeypatch.setattr(cache, "document_references", references)
    summary = run_local(store, cache, tmp_path, lambda _claims: pytest.fail("cache-only pass"))
    assert summary["cache_hits"] == 1 and store.candidate_by_id(item_id)["cache_status"] == "CACHE_HIT"
    assert original_references("cached-doc") == []


def test_owned_absorption_keeps_original_reference_writes_without_maintenance_deadline(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    url = "https://b.zdet.net/mall/item?id=926"
    item_id = candidate(store, "zdet", url, document="owned-doc")
    cache.record_success("zdet", url, real_sku_id="926", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    cache.attach_document_reference("owned-doc", mall="zdet", url=url, source="detail")
    original_attach = cache.attach_document_reference
    attached = []

    def attach(document_id, **kwargs):
        attached.append(document_id)
        return original_attach(document_id, **kwargs)

    monkeypatch.setattr(cache, "attach_document_reference", attach)
    monkeypatch.setattr(cache, "document_references", lambda _document_id: pytest.fail("owned path must not read maintenance references"))
    module._absorb(store, cache, store.candidate_by_id(item_id), cache.lookup_current("zdet", url))
    assert attached == ["owned-doc"]


@pytest.mark.parametrize("replacement_complete", [True, False])
def test_two_phase_rereads_cache_changed_during_execution(tmp_path, monkeypatch, replacement_complete):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    cached_url = "https://b.zdet.net/mall/item?id=930"
    cached = candidate(store, "zdet", cached_url, document="cached-doc")
    prior = cache.record_success("zdet", cached_url, real_sku_id="930", sku_status="CONFIRMED",
                                 title="old fixture", price="17.00", source="old")
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=931", document="ready-doc")
    original_absorb = module._absorb
    adopted = []
    winner = []

    def absorb(prewarm_store, shared_cache, row, hit, **kwargs):
        if row["id"] == cached:
            adopted.append(hit["entry"]["id"])
        return original_absorb(prewarm_store, shared_cache, row, hit, **kwargs)

    monkeypatch.setattr(module, "_absorb", absorb)

    def execute(claims):
        assert cache.document_references("cached-doc") == []
        winner.append(cache.record_success(
            "zdet", cached_url, real_sku_id="930",
            sku_status="CONFIRMED" if replacement_complete else "UPSTREAM_PROVIDED",
            title="new fixture", price="23.00", source="new",
        ))
        return {claim["id"]: {"result": complete_result(sku="931")} for claim in claims}

    summary = run_local(store, cache, tmp_path, execute)
    assert summary["success"] == 1
    assert winner[0]["id"] != prior["id"]
    assert adopted == ([winner[0]["id"]] if replacement_complete else [])
    assert summary["cache_hits"] == int(replacement_complete)
    assert store.candidate_by_id(cached)["cache_status"] == (
        "CACHE_HIT" if replacement_complete else "ROUTING_BLOCKED"
    )
    assert len(cache.document_references("cached-doc")) == int(replacement_complete)


def test_two_phase_skips_missing_maintenance_when_capability_recovers_during_execution(tmp_path):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    missing_url = "https://www.qx.com/item/940"
    candidate(store, "comix", missing_url, document="missing-doc")
    ready_url = "https://b.zdet.net/mall/item?id=941"
    candidate(store, "zdet", ready_url, document="ready-doc")
    recovered = []

    def execute(claims):
        assert [job["mall_key"] for job in store.local_jobs()] == ["zdet"]
        recovered.append(True)
        return {claim["id"]: {"result": complete_result(sku="941")} for claim in claims}

    summary = module.run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime", execute=execute,
        capability_ready=lambda cap: cap.executor_kind == "zdet" or bool(recovered),
    )
    assert summary["success"] == 1 and summary["script_missing"] == 0
    assert [job["state"] for job in store.local_jobs()] == ["SUCCESS"]


def test_two_phase_existing_missing_job_recovers_same_id_once_when_capability_returns(tmp_path):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/942"
    item_id = candidate(store, "comix", url)
    missing = module.run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime", capability_ready=lambda _cap: False,
        execute=lambda _claims: pytest.fail("missing capability cannot execute"),
    )
    job_id = store.local_jobs()[0]["id"]
    assert missing["script_missing"] == 1
    assert store.local_jobs()[0]["state"] == "SCRIPT_MISSING"
    assert store.local_jobs()[0]["attempt_count"] == 0
    executions = []

    def execute(claims):
        executions.append(tuple(claims))
        return {claim["id"]: {"result": complete_result(sku="942")} for claim in claims}

    recovered = run_local(store, cache, tmp_path, execute)
    cached = run_local(store, cache, tmp_path, execute)
    assert recovered["success"] == 1 and cached["claimed"] == 0
    assert len(executions) == 1 and [claim["id"] for claim in executions[0]] == [job_id]
    assert len(store.local_jobs()) == 1
    assert store.local_jobs()[0]["id"] == job_id
    assert store.local_jobs()[0]["state"] == "SUCCESS" and store.local_jobs()[0]["attempt_count"] == 1
    assert store.candidate_by_id(item_id)["cache_status"] == "CACHE_HIT"


def test_two_phase_skips_queued_candidate_identity_drift(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    cached_url = "https://b.zdet.net/mall/item?id=950"
    cached = candidate(store, "zdet", cached_url, document="cached-doc")
    cache.record_success("zdet", cached_url, real_sku_id="950", sku_status="CONFIRMED",
                         title="cached fixture", price="17.00", source="remote")
    candidate(store, "zdet", "https://b.zdet.net/mall/item?id=951", document="ready-doc")
    drift = []
    original_candidate = store.candidate_by_id

    def read_candidate(candidate_id):
        result = original_candidate(candidate_id)
        if candidate_id == cached and drift:
            result["lookup_url"] = "https://b.zdet.net/mall/item?id=999"
        return result

    monkeypatch.setattr(store, "candidate_by_id", read_candidate)

    def execute(claims):
        drift.append(True)
        return {claim["id"]: {"result": complete_result(sku="951")} for claim in claims}

    summary = run_local(store, cache, tmp_path, execute)
    assert summary["success"] == 1 and summary["cache_hits"] == 0
    assert original_candidate(cached)["cache_status"] == "ROUTING_BLOCKED"
    assert cache.document_references("cached-doc") == []


@pytest.mark.parametrize("protected_state", ["RISK_STOP", "FAILED", "CLAIMED"])
def test_two_phase_missing_maintenance_never_resets_or_counts_protected_jobs(tmp_path, protected_state):
    from app.services import customer_prewarm_local as module

    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/960"
    candidate(store, "comix", url)
    job = store.ensure_local_job("comix", url, "REMOTE_TERMINAL")
    tick = datetime.now(UTC)
    store.claim_local_job(job["id"], tick.isoformat())
    if protected_state != "CLAIMED":
        store.settle_local_job(job["id"], tick.isoformat(), state=protected_state, error="fixture terminal")
    summary = module.run_local_prewarm_pass(
        store, cache, runtime_root=tmp_path / "runtime", now=tick,
        capability_ready=lambda _cap: False, execute=lambda _claims: pytest.fail("protected job cannot execute"),
    )
    assert summary["claimed"] == 0 and summary["script_missing"] == 0
    assert store.local_jobs()[0]["state"] == protected_state
    assert store.local_jobs()[0]["attempt_count"] == 1


def test_generic_local_pass_leaves_staples_to_its_own_runner(tmp_path):
    store, cache = stores(tmp_path)
    candidate(store, "stbchina", "https://www.stbchina.cn/item/719")
    calls = []
    run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {})
    assert calls == [] and store.local_jobs() == []


def test_prewarm_local_default_batch_gets_one_bounded_child_timeout(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module
    store, cache = stores(tmp_path)
    for index in (713, 714):
        candidate(store, "comix", f"https://www.qx.com/item/{index}", document=f"D{index}")
    calls = []
    def fake_default(claims, _root, *, timeout_seconds):
        calls.append((claims, timeout_seconds))
        return {claim["id"]: {"result": complete_result(sku=claim["exact_url"].split("/")[-1], price="12.00")}
                for claim in claims}
    monkeypatch.setattr(module, "_default_execute", fake_default)
    module.run_local_prewarm_pass(store, cache, runtime_root=tmp_path / "runtime",
                                  capability_ready=lambda _cap: True)
    assert len(calls) == 1 and len(calls[0][0]) == 2
    assert 60 <= calls[0][1] <= 95


@pytest.mark.parametrize("second_proof", ["REMOTE_RESULT_WON", "REMOTE_STILL_ACTIVE"])
def test_prewarm_local_second_remote_preflight_can_cancel(tmp_path, second_proof):
    store, cache = stores(tmp_path)
    candidate(store, "comix", "https://www.qx.com/item/709", status="REMOTE_DISPATCHED")
    proofs = iter(("SAFE_FOR_LOCAL", second_proof))
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.extend(claims) or {},
                        remote_proof=lambda _candidate: next(proofs))
    assert calls == [] and summary["deferred"] == 1
    assert store.local_jobs()[0]["state"] == "PENDING"
    assert store.local_jobs()[0]["attempt_count"] == 0


def test_zdet_timeout_is_retryable_without_live_request(tmp_path, monkeypatch):
    from app.services import customer_prewarm_local as module
    url = "https://b.zdet.net/mall/item?id=715"
    python_path = tmp_path / "python.exe"
    python_path.touch()
    monkeypatch.setattr(module, "verify_crawler_revision", lambda _root: "9e4c1c1b182adcf3776a8ae5fcbbd6ba59a5911b")
    def timeout(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 10)
    monkeypatch.setattr(module.subprocess, "run", timeout)
    result = module.execute_pinned_zdet_crawler(
        [{"id": 1, "mall_key": "zdet", "exact_url": url}], runtime_root=tmp_path / "runtime",
        crawler_root=tmp_path / "release", python_path=python_path,
    )
    assert result[1] == {"error": "TEMPORARY_TIMEOUT", "retryable": True}


def test_incomplete_cache_hit_supported_mall_auto_enriches(tmp_path):
    from app.services.crawl_url_identity import SKU_STATUS_CONFIRMED
    from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry

    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/1005056013"
    candidate_id = candidate(store, "comix", url, status="CACHE_HIT")
    old = cache.record_success(
        "comix", url, price="20.00", source="remote",
        producer="customer-prewarm-zhaoshang",
    )
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.append(tuple(claims)) or {
        claims[0]["id"]: {"result": {
            "page_sku_id": "1005056013", "page_title": "测试商品",
            "page_price_value": "17.00", "page_price_status": "OK",
        }, "crawler_revision": "rev"}
    })
    current = cache.lookup_current("comix", url)["entry"]
    assert summary["success"] == 1 and len(calls) == 1
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"

    job = store.local_jobs()[0]
    assert job["reason"] == "CACHE_ENRICHMENT"
    assert job["state"] == "SUCCESS"
    assert current["real_sku_id"] == "1005056013"
    assert current["sku_status"] == SKU_STATUS_CONFIRMED
    assert current["title"] == "测试商品"
    assert current["price"] == "17.00"
    assert current["producer"] == "customer-prewarm-local"
    assert is_usable_prewarm_cache_entry(current)
    assert cache.get_result(old["id"])["id"] == old["id"]


def test_complete_cache_hit_never_creates_enrichment_job(tmp_path):
    from app.services.crawl_url_identity import SKU_STATUS_CONFIRMED

    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/complete"
    candidate(store, "comix", url, status="CACHE_HIT")
    cache.record_success(
        "comix", url, real_sku_id="1005056013",
        sku_status=SKU_STATUS_CONFIRMED, title="完整商品",
        price="18.00", source="remote",
    )
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {})
    assert summary["cache_hits"] == 1
    assert calls == []
    assert store.local_jobs() == []


def test_incomplete_cache_hit_unsupported_mall_never_auto_crawls(tmp_path):
    store, cache = stores(tmp_path)
    url = "https://item.jd.com/1005056013.html"
    candidate(store, "jd", url, status="CACHE_HIT")
    cache.record_success("jd", url, price="20.00", source="remote")
    calls = []
    run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {})
    assert calls == []
    assert store.candidate_by_id(1)["cache_status"] == "CACHE_HIT"
    assert store.local_jobs()[0]["state"] == "SCRIPT_MISSING"


def test_enrichment_second_cache_preflight_can_cancel_local_request(tmp_path, monkeypatch):
    from app.services.crawl_url_identity import SKU_STATUS_CONFIRMED

    store, cache = stores(tmp_path)
    url = "https://www.qx.com/item/race"
    candidate_id = candidate(store, "comix", url, status="CACHE_HIT")
    cache.record_success("comix", url, price="20.00", source="old-remote")
    original_lookup = cache.lookup_current
    lookups = {"count": 0}

    def racing_lookup(mall, submitted_url):
        lookups["count"] += 1
        if lookups["count"] == 2:
            cache.record_success(
                "comix", url, real_sku_id="1005056013",
                sku_status=SKU_STATUS_CONFIRMED, title="远端补全",
                price="19.00", source="remote",
                producer="customer-prewarm-zhaoshang",
            )
        return original_lookup(mall, submitted_url)

    monkeypatch.setattr(cache, "lookup_current", racing_lookup)
    calls = []
    summary = run_local(store, cache, tmp_path, lambda claims: calls.append(claims) or {})
    assert calls == []
    assert summary["cache_hits"] == 1
    assert store.candidate_by_id(candidate_id)["cache_status"] == "CACHE_HIT"
    assert store.local_jobs()[0]["state"] == "CACHE_HIT"
    assert original_lookup("comix", url)["entry"]["title"] == "远端补全"
