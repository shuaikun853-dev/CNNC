"""Page SKU proof survives the workbook adapter without promoting URL ids."""
from pathlib import Path
import os

import openpyxl
import pytest

from app.services.staples_prewarm import StaplesLocalCrawler
from scripts.monitor_stb_fallback import read_stbchina_results
from scripts import monitor_stb_fallback as wrapper
from types import SimpleNamespace
from app.services.staples_page_evidence import StaplesRiskStopError

URL = "https://www.stbchina.cn/item.html?itemId=7701954956EA"
PROOF = {
    "page_sku_id": "PAGE-SKU-1",
    "sku_evidence_source": "staples-main-product-code",
    "sku_source_url": URL,
    "sku_evidence_revision": "staples-product-code-v1",
}


def record(**changes):
    value = {"uid": "7701954956EA", "title": "Page product", "price": 643, **PROOF}
    value.update(changes)
    return value


def outcome(tmp_path, value):
    crawler = StaplesLocalCrawler(executor=lambda urls, work: {URL: value}, work_dir=tmp_path)
    return crawler.crawl([{"original_url": URL}])[URL]


def test_page_product_code_is_confirmed_not_the_url_uid(tmp_path):
    result = outcome(tmp_path, record())
    assert result.sku_status == "CONFIRMED"
    assert result.real_sku_id == "PAGE-SKU-1"
    assert result.crawler_uid_raw == "7701954956EA"
    assert result.sku_evidence_source == PROOF["sku_evidence_source"]
    assert result.sku_source_url == URL
    assert result.sku_evidence_revision == PROOF["sku_evidence_revision"]


@pytest.mark.parametrize("changes", [
    {"page_sku_id": ""}, {"page_sku_id": "zhpq-placeholder"},
    {"page_sku_id": "unknown"}, {"page_sku_id": "null"},
    {"page_sku_id": "SKU}}"}, {"page_sku_id": True}, {"page_sku_id": 123},
    {"sku_evidence_source": "URL"}, {"sku_evidence_revision": "unknown"},
    {"sku_source_url": URL.replace("7701954956EA", "other")},
    {"sku_source_url": URL.replace("www.stbchina.cn", "stbchina.cn.evil.example")},
])
def test_missing_or_misbound_proof_never_confirms_url_uid(tmp_path, changes):
    result = outcome(tmp_path, record(**changes))
    assert result.sku_status != "CONFIRMED"


@pytest.mark.parametrize("price", [float("nan"), float("inf"), float("-inf")])
def test_adapter_nonfinite_price_is_not_success(tmp_path, price):
    result = outcome(tmp_path, record(price=price))
    assert result.status != "SUCCESS"


def test_xlsx_reader_preserves_independent_page_sku_proof(tmp_path):
    path = tmp_path / "result.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.append(["商品链接", "商品价格", "采集状态", "uid", "商品标题", *PROOF])
    workbook.active.append([URL, 643, "成功", "7701954956EA", "Page product", *PROOF.values()])
    workbook.save(path)
    workbook.close()
    value = read_stbchina_results(path)[URL]
    assert {key: value[key] for key in PROOF} == PROOF
    assert value["uid"] == "7701954956EA"


def test_observed_dom_fixture_through_adapter_cache_and_step3(tmp_path):
    from app.services.staples_page_evidence import parse_staples_page_evidence
    from app.services.customer_prewarm_store import CustomerPrewarmStore
    from app.services.shared_crawl_cache import SharedCrawlCache
    from app.services.staples_prewarm import StaplesPrewarmStore, run_staples_prewarm
    from app.services.step3_prewarm_cache import apply_cached_customer_results
    fixture = Path(__file__).with_name("fixtures") / "staples_product_code_20260930.html"
    proof = parse_staples_page_evidence(fixture.read_text(encoding="utf-8"),
                                       submitted_url=URL, returned_url=URL, risk_state="SUCCESS")
    assert proof["page_sku_id"] == "7701954956EA"
    prewarm = CustomerPrewarmStore(tmp_path / "prewarm.sqlite3")
    staples = StaplesPrewarmStore(prewarm.path)
    shared = SharedCrawlCache(tmp_path / "cache.sqlite3")
    candidate = prewarm.upsert_link("D-OBSERVED", URL, mall="stbchina")["candidate"]
    prewarm.record_candidate_result(candidate["id"], cache_status="PENDING_PREWARM")
    value = {"uid": "7701954956EA", "title": "东瑞 DR0054 安全绳 100米 （单位：捆）", "price": 643, **proof}
    crawler = StaplesLocalCrawler(executor=lambda urls, work: {URL: value}, work_dir=tmp_path / "work")
    summary = run_staples_prewarm(prewarm_store=prewarm, staples_store=staples,
                                  shared_cache=shared, crawler=crawler, work_dir=tmp_path / "work")
    assert summary["cache_hit_after_crawl"] == 1
    row = SimpleNamespace(URL=URL, SKUID="", **{
        "供应商编码": "stbchina", "互联网标题": "", "价格": "", "销量_评论数": "",
    })
    consumed = apply_cached_customer_results([row], shared_cache=SharedCrawlCache.open_read_only(shared.path),
                                             mall_resolver=lambda url: "stbchina")
    assert consumed["applied"] == 1
    assert row.SKUID == proof["page_sku_id"]
    assert row.价格 == 643


def test_verified_risk_stop_becomes_final_not_automatic_retry(tmp_path):
    def stopped(urls, work):
        raise StaplesRiskStopError("RISK_STOP")
    crawler = StaplesLocalCrawler(executor=stopped, work_dir=tmp_path)
    requests = [{"original_url": URL}, {"original_url": URL.replace("7701954956EA", "OTHER")}]
    results = crawler.crawl(requests)
    assert all(result.status == "FINAL_FAILURE" for result in results.values())
    assert all(result.diagnostic == "RISK_STOP" for result in results.values())


def test_verified_wrapper_does_not_turn_risk_exit_into_plain_transient(tmp_path, monkeypatch):
    script = tmp_path / "verified.py"
    script.touch()
    monkeypatch.setattr(wrapper, "STB_VERIFIED_SCRIPT", script)
    monkeypatch.setattr(wrapper, "STB_VERIFIED_ROOT", tmp_path)
    monkeypatch.setattr(wrapper.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=3))
    with pytest.raises(StaplesRiskStopError):
        wrapper.run_stbchina_fallback([URL], tmp_path, require_page_sku=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows drive and child-temp contract")
@pytest.mark.parametrize("exit_code", [0, 5])
def test_verified_wrapper_keeps_child_temp_and_bytecode_on_e(tmp_path, monkeypatch, exit_code):
    script = tmp_path / "verified.py"
    script.touch()
    monkeypatch.setattr(wrapper, "STB_VERIFIED_SCRIPT", script)
    monkeypatch.setattr(wrapper, "STB_VERIFIED_ROOT", tmp_path)
    monkeypatch.setenv("TEMP", r"C:\unsafe")
    monkeypatch.setenv("TMP", r"C:\unsafe")
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", r"C:\unsafe")
    def run(command, **kwargs):
        for name in ("TEMP", "TMP", "PYTHONPYCACHEPREFIX"):
            assert Path(kwargs["env"][name]).resolve().drive.upper() == "E:"
        assert command[1] == str(script)
        assert kwargs["cwd"] == tmp_path
        assert "--cookies-dir" in command
        result_path = Path(command[command.index("--output") + 1])
        workbook = openpyxl.Workbook()
        workbook.active.append(["商品链接", "商品价格", "采集状态", "uid", "商品标题", *PROOF])
        workbook.active.append([URL, 643, "成功", "7701954956EA", "Page product", *PROOF.values()])
        workbook.save(result_path)
        workbook.close()
        return SimpleNamespace(returncode=exit_code)
    monkeypatch.setattr(wrapper.subprocess, "run", run)
    assert wrapper.run_stbchina_fallback([URL], tmp_path, require_page_sku=True)[URL]["page_sku_id"] == "PAGE-SKU-1"
