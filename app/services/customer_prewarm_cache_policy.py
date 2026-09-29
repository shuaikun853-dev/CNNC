"""Single authority for Customer Prewarm cache completeness."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from app.services.crawl_url_identity import SKU_STATUS_CONFIRMED


def is_usable_prewarm_cache_entry(entry: Mapping[str, Any] | None) -> bool:
    """True only when STEP3 can consume the current cache evidence as-is."""
    if not isinstance(entry, Mapping):
        return False
    try:
        price = Decimal(str(entry.get("price")))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (
        price.is_finite()
        and price > 0
        and str(entry.get("sku_status") or "") == SKU_STATUS_CONFIRMED
        and bool(str(entry.get("real_sku_id") or "").strip())
        and bool(str(entry.get("title") or "").strip())
    )


def is_usable_prewarm_cache_hit(hit: Mapping[str, Any] | None) -> bool:
    """Apply the same completeness rule to a lookup_current() result."""
    return isinstance(hit, Mapping) and is_usable_prewarm_cache_entry(hit.get("entry"))
