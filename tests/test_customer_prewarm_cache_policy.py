from __future__ import annotations

from app.services.crawl_url_identity import (
    SKU_STATUS_CONFIRMED,
    SKU_STATUS_UNRESOLVED,
    SKU_STATUS_UPSTREAM_PROVIDED,
)
from app.services.shared_crawl_cache import SharedCrawlCache


def complete_entry(**overrides):
    entry = {
        "price": "17.00",
        "sku_status": SKU_STATUS_CONFIRMED,
        "real_sku_id": "1005056013",
        "title": "测试商品",
    }
    entry.update(overrides)
    return entry


def test_usable_prewarm_cache_policy_requires_complete_evidence():
    from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry

    assert is_usable_prewarm_cache_entry(complete_entry())
    assert not is_usable_prewarm_cache_entry(complete_entry(title=None))
    assert not is_usable_prewarm_cache_entry(complete_entry(real_sku_id=None))
    assert not is_usable_prewarm_cache_entry(complete_entry(sku_status=SKU_STATUS_UNRESOLVED))
    assert not is_usable_prewarm_cache_entry(complete_entry(sku_status=SKU_STATUS_UPSTREAM_PROVIDED))

    for bad_price in ("0", "-1", "NaN", None):
        assert not is_usable_prewarm_cache_entry(complete_entry(price=bad_price))


def test_incomplete_current_does_not_block_complete_local_append(tmp_path):
    from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry

    cache = SharedCrawlCache(tmp_path / "cache.sqlite3")
    url = "https://www.qx.com/item/1005056013"
    old = cache.record_success(
        "comix", url, price="20.00", source="remote",
        producer="customer-prewarm-zhaoshang",
    )
    local = cache.record_success(
        "comix", url,
        real_sku_id="1005056013",
        sku_status=SKU_STATUS_CONFIRMED,
        title="测试商品", price="17.00",
        source="本地兜底:comix", producer="customer-prewarm-local",
        preserve_current_if=is_usable_prewarm_cache_entry,
    )
    current = cache.lookup_current("comix", url)["entry"]
    assert local["id"] != old["id"]
    assert current["id"] == local["id"]
    assert is_usable_prewarm_cache_entry(current)


def test_complete_remote_current_still_wins_over_complete_local(tmp_path):
    from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry

    cache = SharedCrawlCache(tmp_path / "cache.sqlite3")
    url = "https://www.qx.com/item/1005056013"
    remote = cache.record_success(
        "comix", url,
        real_sku_id="1005056013", sku_status=SKU_STATUS_CONFIRMED,
        title="远端完整商品", price="20.00",
        source="remote", producer="customer-prewarm-zhaoshang",
    )
    local = cache.record_success(
        "comix", url,
        real_sku_id="1005056013", sku_status=SKU_STATUS_CONFIRMED,
        title="本地完整商品", price="17.00",
        source="本地兜底:comix", producer="customer-prewarm-local",
        preserve_current_if=is_usable_prewarm_cache_entry,
    )
    current = cache.lookup_current("comix", url)["entry"]
    assert local["id"] == remote["id"]
    assert current["id"] == remote["id"]
    assert current["title"] == "远端完整商品"


def test_atomic_policy_reads_latest_current_inside_record_transaction(tmp_path):
    from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry

    cache = SharedCrawlCache(tmp_path / "cache.sqlite3")
    url = "https://www.qx.com/item/1005056013"
    cache.record_success(
        "comix", url, price="20.00",
        source="old-remote", producer="customer-prewarm-zhaoshang",
    )
    # Simulate local preflight observing the incomplete current first.
    observed = cache.lookup_current("comix", url)["entry"]
    assert not is_usable_prewarm_cache_entry(observed)

    remote = cache.record_success(
        "comix", url,
        real_sku_id="1005056013", sku_status=SKU_STATUS_CONFIRMED,
        title="远端抢先补全", price="19.00",
        source="remote", producer="customer-prewarm-zhaoshang",
    )
    local = cache.record_success(
        "comix", url,
        real_sku_id="1005056013", sku_status=SKU_STATUS_CONFIRMED,
        title="本地结果", price="17.00",
        source="本地兜底:comix", producer="customer-prewarm-local",
        preserve_current_if=is_usable_prewarm_cache_entry,
    )
    assert local["id"] == remote["id"]
    assert cache.lookup_current("comix", url)["entry"]["id"] == remote["id"]


def test_legacy_preserve_valid_current_semantics_are_unchanged(tmp_path):
    cache = SharedCrawlCache(tmp_path / "cache.sqlite3")
    url = "https://www.qx.com/item/legacy"
    first = cache.record_success("comix", url, price="20.00", source="legacy")
    second = cache.record_success(
        "comix", url,
        real_sku_id="1005056013", sku_status=SKU_STATUS_CONFIRMED,
        title="后来完整", price="17.00", source="local",
        preserve_valid_current=True,
    )
    assert second["id"] == first["id"]
    assert cache.lookup_current("comix", url)["entry"]["id"] == first["id"]


def test_incomplete_newer_timestamp_cannot_outrank_complete_local(tmp_path):
    from app.services.customer_prewarm_cache_policy import is_usable_prewarm_cache_entry

    cache = SharedCrawlCache(tmp_path / "cache.sqlite3")
    url = "https://www.qx.com/item/timestamp-rank"
    old = cache.record_success(
        "comix", url, price="20.00", source="remote",
        succeeded_at="2030-01-01T00:00:00+00:00",
        producer="customer-prewarm-zhaoshang",
    )
    local = cache.record_success(
        "comix", url, real_sku_id="1005056013",
        sku_status=SKU_STATUS_CONFIRMED, title="完整本地商品",
        price="17.00", source="本地兜底:comix",
        succeeded_at="2026-09-28T00:00:00+00:00",
        producer="customer-prewarm-local",
        preserve_current_if=is_usable_prewarm_cache_entry,
    )
    current = cache.lookup_current("comix", url)["entry"]
    assert current["id"] == local["id"]
    assert current["id"] != old["id"]
