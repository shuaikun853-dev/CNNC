"""Deterministic CNNC attribute collection and grouping; no semantic merging."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

IDENTITY_NAMES = frozenset({"品牌", "名称", "型号"})
PACKAGING_NAMES = frozenset({"包装规格", "销售单位"})
EXCLUDED_NAME_PARTS = ("附件", "证书")
ATTRIBUTE_RULE_VERSION = "exact-name-groups-v1;identity=品牌,名称,型号;packaging=包装规格,销售单位;exclude=附件,证书"

#: The only accepted attribute containers in a CNNC list/detail payload.
ATTRIBUTE_CONTAINERS = ("specs", "materialSpecs")
ATTRIBUTE_VERIFIED_STATUSES = frozenset({"VERIFIED", "VERIFIED_EMPTY"})


class AttributeEvidenceError(ValueError):
    """The payload cannot prove the target's attributes.

    Raised for an unexpected structure, a foreign document/category, or a
    payload that simply has no ``specs``/``materialSpecs`` container.  A caller
    must turn this into a *technical* failure (retry / terminal), never into
    "no attributes" and never into a business ``NOT_SAME``.
    """


def collect_customer_attributes(*sources: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read every specs/materialSpecs item. Preserve absent vs null values.

    Exact name/value duplicates across sources disappear; differing names,
    values, boolean/number types and missing-value states never collapse.
    Original metadata remains in the caller's unmodified API snapshot.
    """
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources:
        for field in ("customerAttributes", "specs", "materialSpecs"):
            if field not in source:
                continue
            items = source[field]
            if not isinstance(items, list):
                raise ValueError(f"{field} must be an attribute array")
            for raw in items:
                if not isinstance(raw, Mapping) or not isinstance(raw.get("propName"), str) or not raw["propName"].strip():
                    raise ValueError(f"{field} contains an invalid attribute")
                if str(raw.get("isValid", "1")) == "0":
                    continue
                name = raw["propName"]
                if any(part in name for part in EXCLUDED_NAME_PARTS):
                    continue
                item = {"propName": name}
                if "propValue" in raw:
                    item["propValue"] = raw["propValue"]
                key = json.dumps(item, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if key not in seen:
                    seen.add(key)
                    result.append(item)
    return result


def group_customer_attributes(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {"技术身份": [], "技术规格": [], "包装与销售配置": []}
    for item in collect_customer_attributes({"customerAttributes": items}):
        name = item["propName"]
        group = "技术身份" if name in IDENTITY_NAMES else "包装与销售配置" if name in PACKAGING_NAMES else "技术规格"
        groups[group].append(item)
    return groups


def customer_attribute_cache_key(items: list[dict[str, Any]]) -> str:
    groups = group_customer_attributes(items)
    # API array ordering and duplicate metadata do not change model evidence.
    canonical = {name: sorted(values, key=lambda a: json.dumps(a, ensure_ascii=False, sort_keys=True)) for name, values in groups.items()}
    return json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def extract_attribute_evidence(
    *sources: Mapping[str, Any],
    expected_document_id: str = "",
    expected_category_id: str = "",
) -> dict[str, Any]:
    """Prove the attribute evidence of one target from raw payload sources.

    Contract (方案 §2.1 / audit fix 2):

    * only ``specs`` / ``materialSpecs`` containers count; each must be a list;
    * a source that carries a ``documentId``/``vCommodityId``/``fourCategoryId``
      must match the requested target - a foreign document is an error, never
      an empty attribute set;
    * at least one container must exist; a payload without one is an unexpected
      structure, not "no attributes";
    * a present-but-empty array is legal and is reported as
      ``VERIFIED_EMPTY`` (the model still runs: "no attributes" is real evidence);
    * attributes are collected by the program with the exact-name rule and the
      raw containers are preserved beside them.

    The returned mapping is meant to be merged into the Detail stage result.
    """
    document_id = str(expected_document_id or "").strip()
    category_id = str(expected_category_id or "").strip()
    containers: list[dict[str, Any]] = []
    raw_sources: list[dict[str, Any]] = []
    foreign: list[str] = []
    for index, source in enumerate(sources):
        if not isinstance(source, Mapping):
            raise AttributeEvidenceError(f"attribute source {index} is not an object")
        for id_field in ("documentId", "vCommodityId"):
            value = str(source.get(id_field) or "").strip()
            if value and document_id and value != document_id:
                foreign.append(f"{id_field}={value}")
        value = str(source.get("fourCategoryId") or "").strip()
        if value and category_id and value != category_id:
            foreign.append(f"fourCategoryId={value}")
        for field in ATTRIBUTE_CONTAINERS:
            if field not in source:
                continue
            items = source[field]
            if not isinstance(items, list):
                raise AttributeEvidenceError(
                    f"{field} is not an attribute array (unexpected structure)"
                )
            containers.append({"source": index, "field": field, "count": len(items)})
            raw_sources.append({"source": index, "field": field, "items": list(items)})
    if foreign:
        raise AttributeEvidenceError(
            "detail response belongs to another document/category: " + ", ".join(sorted(set(foreign)))
        )
    if not containers:
        raise AttributeEvidenceError(
            "detail response carries no specs/materialSpecs container"
        )
    attributes = collect_customer_attributes(*sources)
    raw_item_count = sum(container["count"] for container in containers)
    return {
        "customerAttributes": attributes,
        "attributeStatus": "VERIFIED_EMPTY" if raw_item_count == 0 else "VERIFIED",
        "attributeEvidence": {
            "verified": True,
            "rule_version": ATTRIBUTE_RULE_VERSION,
            "documentId": document_id,
            "fourCategoryId": category_id,
            "containers": containers,
            "rawItemCount": raw_item_count,
            "empty": raw_item_count == 0,
        },
        "rawAttributeSources": raw_sources,
    }


def attribute_evidence_is_verified(result: Mapping[str, Any] | None) -> bool:
    """True only for a Detail result that carries verified attribute evidence."""
    if not isinstance(result, Mapping):
        return False
    evidence = result.get("attributeEvidence")
    if not isinstance(evidence, Mapping) or evidence.get("verified") is not True:
        return False
    if str(result.get("attributeStatus") or "") not in ATTRIBUTE_VERIFIED_STATUSES:
        return False
    return isinstance(result.get("customerAttributes"), list)


def detail_payload_sources(payload: Any) -> list[Mapping[str, Any]]:
    """The raw attribute-bearing sources of a CNNC detail payload."""
    if not isinstance(payload, Mapping):
        return []
    data = payload.get("data")
    sources: list[Mapping[str, Any]] = [data] if isinstance(data, Mapping) else []
    rows = payload.get("rows", data.get("rows", []) if isinstance(data, Mapping) else [])
    if isinstance(rows, list):
        sources.extend(source for source in rows if isinstance(source, Mapping))
    return sources


def verify_detail_attribute_evidence(
    payload: Any,
    row: Mapping[str, Any],
    *,
    document_id: str = "",
    category_id: str = "",
) -> dict[str, Any]:
    """Verify the *detail* evidence, then merge the list row by exact dedupe.

    Shared by the incremental Detail worker and the one-shot file entry so the
    two entries cannot drift apart (second-audit fix 2/3).

    The detail response is verified on its own first: a list row that happens to
    carry ``specs`` never satisfies the requirement when the detail response has
    no recognised container, an unexpected structure, or a foreign document.
    Only after that does the list row join the attributes.
    """
    sources = detail_payload_sources(payload)
    detail_evidence = extract_attribute_evidence(
        *sources,
        expected_document_id=document_id,
        expected_category_id=category_id,
    )
    return merge_verified_detail_attributes(detail_evidence, row)


def merge_verified_detail_attributes(
    detail_evidence: Mapping[str, Any], row: Mapping[str, Any]
) -> dict[str, Any]:
    """Combine verified shared detail with only this row's list attributes."""
    list_sources = {
        field: list(row[field])
        for field in ATTRIBUTE_CONTAINERS
        if isinstance(row.get(field), list)
    }
    merged_attributes = collect_customer_attributes(detail_evidence, row)
    evidence = dict(detail_evidence)
    evidence["customerAttributes"] = merged_attributes
    evidence["attributeStatus"] = "VERIFIED" if merged_attributes else "VERIFIED_EMPTY"
    evidence["attributeEvidence"] = {
        **detail_evidence["attributeEvidence"],
        "detailEmpty": detail_evidence["attributeEvidence"].get("empty", False),
        "listContainers": [
            {"field": field, "count": len(items)} for field, items in list_sources.items()
        ],
        "mergedItemCount": len(merged_attributes),
    }
    evidence["rawListAttributeSources"] = [
        {"field": field, "items": items} for field, items in list_sources.items()
    ]
    evidence["attributeSource"] = "DETAIL+LIST" if list_sources else "DETAIL"
    return evidence


def unverified_attribute_evidence(error: str) -> dict[str, Any]:
    """Technical state for a row whose Detail attributes could not be verified."""
    return {
        "customerAttributes": [],
        "attributeStatus": "UNVERIFIED",
        "attributeEvidence": {"verified": False, "error": str(error)[:200]},
        "attributeSource": "DETAIL",
    }
