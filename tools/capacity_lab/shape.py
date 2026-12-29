"""Production-shape SaaS/customer row generator for the offline capacity lab.

The generator reproduces the 2026-12-04 production distribution measured in
``CNNC_STEP1_10K_CAPACITY_DESIGN_20261209.md`` §1 and
``_run/cnnc-step1-10k-20261209/logs/sqlite_1204.txt``:

* 25-field SaaS row from ``audit_items.row_json`` (real key set and value
  types), tuned to **889 B/row** average;
* **14.70 SaaS rows per distinct documentId** (one DETAIL request per document);
* **34 exact duplicate rows** (legal ``duplicate_ordinal > 0`` in production);
* **16 malls** exactly as measured in the 2026-12-04 frozen snapshot (38),
  including the late `qstbg/tima/xfs/guangbo/zkh/ehsy` sources.  The earlier
  generator invented 18 malls from the design document and used wrong
  `mall_source_id` values; that made the crawler task count incomparable with
  production.  `source_id`/`shop_name` are carried per mall so the scheduler
  can group by the production ``(mall_key, mall_source_id, mall_name)`` key.
* customer documents at **9.74 SaaS rows per customer document**.

No network, no production reads. Everything is deterministic from a seed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

ROWS_PER_DOCUMENT_ID = 14.70
ROWS_PER_CUSTOMER_DOCUMENT = 9.74
TARGET_ROW_BYTES = 889
PRODUCTION_DUPLICATE_ROWS = 34

# 16 malls measured in the 2026-12-04 frozen snapshot 38 (crawl-required rows
# with an extLink, grouped by the production 3-key).  ``weight`` is the measured
# row count; total = 6,671 rows = 74 tasks at 100 URLs/job.  Using this
# distribution instead of the design-document guess is what makes the
# submit/harvest cost comparable with production.
MALLS: tuple[dict[str, Any], ...] = (
    {"mall_key": "lxwl", "source_id": "34", "vendor_name": "领先未来", "shop_name": "领先未来",
     "url": "https://www.66123123.com//Goods/GoodsDetail?id={sku}", "weight": 887},
    {"mall_key": "nbdeli", "source_id": "19", "vendor_name": "得力商城", "shop_name": "得力商城",
     "url": "https://b2b.nbdeli.com/item/{sku}", "weight": 886},
    {"mall_key": "comix", "source_id": "29", "vendor_name": "齐心商城", "shop_name": "齐心商城",
     "url": "https://www.comix.com.cn/goods/{sku}", "weight": 848},
    {"mall_key": "zjmi", "source_id": "40", "vendor_name": "浙江物产", "shop_name": "浙江物产",
     "url": "https://www.zkh.com/item/{sku}.html", "weight": 829},
    {"mall_key": "xhgj", "source_id": "31", "vendor_name": "咸亨国际", "shop_name": "咸亨国际",
     "url": "https://www.xhgj.com/goods/{sku}", "weight": 626},
    {"mall_key": "lxwlmall", "source_id": "83", "vendor_name": "领先未来新商城", "shop_name": "领先未来新商城",
     "url": "https://www.lxwlmall.com/goods/{sku}", "weight": 464},
    {"mall_key": "qstbg", "source_id": "42", "vendor_name": "企事通", "shop_name": "企事通",
     "url": "https://www.qstbg.invalid/item/{sku}", "weight": 382},
    {"mall_key": "tima", "source_id": "39", "vendor_name": "浙江宏伟", "shop_name": "浙江宏伟",
     "url": "https://www.tima.invalid/item/{sku}", "weight": 350},
    {"mall_key": "xfs", "source_id": "20", "vendor_name": "鑫方盛商城", "shop_name": "鑫方盛商城",
     "url": "https://www.xfs.invalid/item/{sku}", "weight": 340},
    {"mall_key": "guangbo", "source_id": "45", "vendor_name": "广博", "shop_name": "广博",
     "url": "https://www.guangbo.invalid/item/{sku}", "weight": 332},
    {"mall_key": "zkh", "source_id": "18", "vendor_name": "震坤行商城", "shop_name": "震坤行商城",
     "url": "https://www.zkh.invalid/item/{sku}", "weight": 294},
    {"mall_key": "colipu", "source_id": "6", "vendor_name": "科力普商城", "shop_name": "科力普商城",
     "url": "https://www.colipu.com/item/{sku}", "weight": 154},
    {"mall_key": "haoxiny", "source_id": "35", "vendor_name": "云中鹤", "shop_name": "云中鹤",
     "url": "https://www.haoxiny.com/item/{sku}", "weight": 136},
    {"mall_key": "ehsy", "source_id": "7", "vendor_name": "西域商城", "shop_name": "西域商城",
     "url": "https://www.ehsy.invalid/item/{sku}", "weight": 92},
    {"mall_key": "mymro", "source_id": "9", "vendor_name": "固安捷商城", "shop_name": "固安捷商城",
     "url": "https://www.mymro.cn/item/{sku}", "weight": 44},
    {"mall_key": "ofs", "source_id": "1", "vendor_name": "欧菲斯办公用品", "shop_name": "欧菲斯办公用品",
     "url": "https://www.ofs.com/item/{sku}", "weight": 7},
)

# (category id, name) pairs from the production family mix; document-stable.
CATEGORIES: tuple[tuple[str, str], ...] = (
    ("44020201", "中性笔"), ("44020213", "钢笔"), ("44030102", "紧固件"),
    ("44040101", "办公用纸"), ("44050203", "扳手"), ("44060304", "印台"),
    ("44070105", "白板笔"), ("44080206", "文件夹"), ("44090307", "计算器"),
    ("44100408", "胶粘剂"), ("44110509", "劳保手套"), ("44120610", "电工耗材"),
)


def _build_mall_deck() -> tuple[int, ...]:
    """Smooth weighted round-robin deck of ``sum(weights)`` mall indices.

    A simple ``(index * 37) % total`` stride can miss small malls entirely in
    a 1,000-row run (e.g. ``ofs`` has 7 of 6,671 rows), which would make the
    generated task count look smaller than production for reasons that have
    nothing to do with the workload.  The smooth WRR deck preserves the exact
    measured proportions and guarantees every mall appears early enough to be
    represented at 1,000+ rows.
    """
    total = sum(int(m["weight"]) for m in MALLS)
    current = [0] * len(MALLS)
    deck: list[int] = []
    for _ in range(total):
        for index, mall in enumerate(MALLS):
            current[index] += int(mall["weight"])
        chosen = max(range(len(MALLS)), key=lambda index: current[index])
        current[chosen] -= total
        deck.append(chosen)
    return tuple(deck)


_MALL_DECK = _build_mall_deck()


def _weighted_mall(index: int) -> dict[str, Any]:
    return MALLS[_MALL_DECK[index % len(_MALL_DECK)]]


def _document_sizes(rows: int, documents: int) -> list[int]:
    """Partition ``rows`` into ``documents`` sizes with a 122-row long tail.

    Production ratio is 14.70 rows/documentId and the maximum observed was 122.
    We reproduce both: exactly one 122-row document, the rest as even as
    possible, so ``sum(sizes) == rows`` always holds.
    """
    if rows <= 0:
        return []
    documents = max(1, min(documents, rows))
    sizes = [1] * documents
    remaining = rows - documents
    # one document with the production maximum, only when the batch is big
    # enough for it not to distort a tiny smoke run
    if documents >= 20 and remaining >= 121:
        sizes[0] += 121
        remaining -= 121
    base, remainder = divmod(remaining, documents)
    for index in range(documents):
        sizes[index] += base + (1 if index < remainder else 0)
    # Production never exceeded 122 rows for one documentId; redistribute any
    # excess from the long-tail document instead of exceeding that measured max.
    excess = sizes[0] - 122
    if excess > 0:
        sizes[0] = 122
        index = 1
        while excess > 0 and index < len(sizes):
            room = 122 - sizes[index]
            take = min(room, excess)
            sizes[index] += take
            excess -= take
            index += 1
    return sizes


def _category(document_index: int) -> tuple[str, str]:
    return CATEGORIES[document_index % len(CATEGORIES)]


def _base_row(
    row_index: int,
    document_id: str,
    document_index: int,
    row_in_document: int,
    sku_id: str,
    mall: dict[str, Any],
    category_id: str,
    category_name: str,
    list_price: str,
) -> dict[str, Any]:
    template = str(mall["url"])
    url = template.format(sku=sku_id, doc=document_id)
    query = (
        f"{category_name} {document_id} {row_in_document + 1}支/支 "
        f"销售单位：支 （{category_name}） （计量单位：个）"
    )
    sku_name = (
        f"{mall['vendor_name']} {category_name} {sku_id} "
        f"{row_in_document + 1}支/盒 办公学习用"
    )
    return {
        "__crawl_backend_version": "batch-url-v1",
        "__crawl_mall_key": str(mall["mall_key"]),
        "__crawl_mall_source_id": str(mall["source_id"]),
        "__crawl_required": True,
        "commentNum": str((row_index * 7) % 50),
        "createTime": "2026-12-04 08:50:42",
        "customerPrice": None,
        "customer_lookup_status": "MATCHED",
        "documentId": document_id,
        "extLink": url,
        "fourCategoryId": category_id,
        "fourCategoryName": category_name,
        "isMatch": "1",
        "list_reference_price": list_price,
        "modelAuditResult": "1",
        "pageActualPrice": None,
        "price": list_price,
        "queryStr": query,
        "sassVCommodityName": f"客户商品 {document_id}",
        "shopName": str(mall["shop_name"]),
        "skuId": sku_id,
        "skuName": sku_name,
        "updateTime": "2026-12-04 08:50:46",
        "vCommodityId": document_id,
        "vendorName": str(mall["vendor_name"]),
    }


def _row_bytes(row: dict[str, Any]) -> int:
    return len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _pad_row(row: dict[str, Any]) -> None:
    """Pad ``vendorName`` with ASCII bytes so the average row is 889 B (measured).

    ``shopName`` is *not* safe to pad: production groups crawler tasks by
    ``(mall_key, mall_source_id, mall_name)`` and ``mall_name`` is the
    ``shopName`` value, so per-row padding would create one task per row.
    ``vendorName`` is display-only and not part of the crawl identity or the
    model prompt.
    """
    size = _row_bytes(row)
    pad = TARGET_ROW_BYTES - size
    if pad > 0:
        row["vendorName"] = str(row["vendorName"]) + "x" * pad


@dataclass
class Shape:
    rows: list[dict[str, Any]]
    customer_documents: list[dict[str, Any]]
    documents: list[str]
    malls: list[str]
    duplicate_rows: int
    stats: dict[str, Any] = field(default_factory=dict)

    def expected_identity_order(self) -> list[tuple[str, str, str]]:
        return [
            (str(row.get("vCommodityId") or ""), str(row.get("skuId") or ""), str(row.get("extLink") or ""))
            for row in self.rows
        ]

    def unique_identities(self) -> set[tuple[str, str, str]]:
        return set(self.expected_identity_order())


def generate(rows: int, seed: int = 20261204) -> Shape:
    if rows <= 0:
        raise ValueError("rows must be positive")
    documents_count = max(1, round(rows / ROWS_PER_DOCUMENT_ID))
    sizes = _document_sizes(rows, documents_count)

    raw_rows: list[dict[str, Any]] = []
    documents: list[str] = []
    mall_counts: dict[str, int] = {}
    row_index = 0
    for document_index, size in enumerate(sizes):
        document_id = str(740_600_000_000_000_000 + document_index * 1_000)
        documents.append(document_id)
        category_id, category_name = _category(document_index)
        list_price = f"{20 + (document_index * 13) % 300}.{(document_index * 7) % 100:02d}"
        for row_in_document in range(size):
            mall = _weighted_mall(row_index + seed)
            sku_id = str(120_000 + row_index)
            row = _base_row(
                row_index, document_id, document_index, row_in_document,
                sku_id, mall, category_id, category_name, list_price,
            )
            _pad_row(row)
            raw_rows.append(row)
            mall_counts[str(mall["mall_key"])] = mall_counts.get(str(mall["mall_key"]), 0) + 1
            row_index += 1

    assert len(raw_rows) == rows, (len(raw_rows), rows)

    # 34 legal duplicate rows: same business identity (vCommodityId, skuId,
    # extLink) as another row, but with different volatile observations
    # (commentNum/updateTime), exactly like production re-observations of the
    # same business row. The identity duplicate is preserved (snapshot member
    # duplicate_ordinal), while the source fingerprint differs so the durable
    # stage/claim model keeps one work row per observation - the same shape
    # production's incremental path sees between snapshots.
    duplicate_rows = 0
    if rows >= 2:
        targets = min(PRODUCTION_DUPLICATE_ROWS, max(1, rows // 10))
        for offset in range(targets):
            copy_index = (rows - 1) - offset * 3
            if copy_index <= 0:
                break
            source_index = (copy_index * 7 + 11) % max(1, copy_index)
            if source_index == copy_index:
                source_index = max(0, copy_index - 1)
            copied = dict(raw_rows[source_index])
            copied["commentNum"] = str((int(copied["commentNum"]) + 7) % 50)
            copied["updateTime"] = "2026-12-04 09:07:11"
            # A re-observed row may carry a different legacy match flag; keep the
            # business identity (vCommodityId, skuId, extLink) identical while
            # making the durable source/model fingerprint distinct exactly as a
            # legitimate second observation does.
            copied["isMatch"] = "0"
            raw_rows[copy_index] = copied
            duplicate_rows += 1

    # customer-side documents: one customer document per 9.74 SaaS rows. The
    # joined subset is exactly ``documents``; the remaining customer documents
    # are observed by the snapshot but have no SaaS row (production: 694
    # customer docs vs 460 joined documentIds).
    customer_total = max(len(documents), round(rows / ROWS_PER_CUSTOMER_DOCUMENT))
    customer_documents: list[dict[str, Any]] = []
    for index in range(customer_total):
        if index < len(documents):
            doc_id = documents[index]
            category_id, category_name = _category(index)
            price = f"{20 + (index * 13) % 300}.{(index * 7) % 100:02d}"
        else:
            doc_id = str(999_000_000_000_000_000 + index)
            category_id, category_name = CATEGORIES[index % len(CATEGORIES)]
            price = "0.00"
        customer_documents.append(
            {
                "documentId": doc_id,
                "fourCategoryId": category_id,
                "fourCategoryName": category_name,
                "referencePrice": price,
                "commodityName": f"客户商品 {doc_id}",
                "referenceLink": "",
            }
        )

    total_bytes = sum(_row_bytes(row) for row in raw_rows)
    unique = len({(str(r["vCommodityId"]), str(r["skuId"]), str(r["extLink"])) for r in raw_rows})
    stats = {
        "rows": rows,
        "documents_joined": len(documents),
        "documents_customer": customer_total,
        "rows_per_joined_document": round(rows / max(1, len(documents)), 3),
        "rows_per_customer_document": round(rows / max(1, customer_total), 3),
        "max_rows_in_one_document": max(sizes) if sizes else 0,
        "duplicate_rows": duplicate_rows,
        "unique_identities": unique,
        "avg_row_bytes": round(total_bytes / rows, 1),
        "malls": sorted(mall_counts),
        "mall_counts": dict(sorted(mall_counts.items(), key=lambda kv: -kv[1])),
    }
    shape = Shape(
        rows=raw_rows,
        customer_documents=customer_documents,
        documents=documents,
        malls=sorted(mall_counts),
        duplicate_rows=duplicate_rows,
        stats=stats,
    )
    return shape
