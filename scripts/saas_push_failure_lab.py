"""构造并验证 SaaS「推送失败」场景：先解绑商品的全部有效链接，再触发推送。

阶段（每次调用只执行一个阶段）：

- ``preview``：只读。按文档 ID 查监控行和关系列表，锁定要解绑的有效链接、推送行 ID 和清单 SHA-256。
- ``unbind``：把预览锁定的有效链接逐条置为 ``isValid=0``，任一失败立即停止；结束后复查必须为 0 条有效链接。
- ``recalc``：按门户抓包原样调用 ``zhPriceMonitorConsume`` 重算价格（``id`` 传商品池、``myCommodityId`` 传文档 ID）。
- ``push``：在 0 条有效链接的前提下调用 ``pushCommodityPrice``，记录返回；``rspCode!=0000`` 记为预期中的推送失败。
- ``restore``：按本批次解绑事件逐条恢复 ``isValid=1``，用于撤销实验。
- ``run``：一次执行 ``unbind`` → ``recalc``（默认）→ ``push``；``--skip-recalc`` 可跳过重算。

所有写请求只发送一次，不自动重试；只有预览锁定的数量和清单一致时才允许写入。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Sequence
import urllib.request
from urllib.parse import urlparse

try:
    from scripts.auth_manager import AuthManager
    from scripts.curl_utils import apply_curl_headers, load_curl_command
except ModuleNotFoundError:  # Direct invocation: python scripts/saas_push_failure_lab.py
    from auth_manager import AuthManager
    from curl_utils import apply_curl_headers, load_curl_command


ROOT = Path(__file__).resolve().parents[1]
TENANT_ID = "188605"
COMMODITY_POOL_ID = "222"
SAAS_HOST = "saasportal.iio.com"
MONITOR_PATH = "/improxy/saas/iio2/commodityMonitorResult/query"
RELATION_LIST_PATH = "/improxy/saas/iio2/commodityPoolRelation/queryRelationList"
RELATION_STATUS_PATH = "/improxy/saas/iio2/commodityPoolRelation/updateRelationStatus"
PUSH_PATH = "/improxy/saas/iio2/commodityPoolRelation/pushCommodityPrice"
RECALC_PATH = "/improxy/saas/iio2/commodityPriceMonitorConsume/zhPriceMonitorConsume"
DOCUMENT_ID_PATTERN = re.compile(r"^[0-9]{15,20}$")
PHASES = ("preview", "unbind", "recalc", "push", "restore", "run")


class LabError(RuntimeError):
    """A guard or a write failed; the batch must stop."""


@dataclass(frozen=True)
class MonitorTarget:
    document_id: str
    monitor_id: str
    my_commodity_id: str
    commodity_name: str
    is_sync: str
    is_sync_standard: str
    sync_price_status: str
    new_price: str
    last_sync_time: str

    def as_evidence(self) -> dict[str, str]:
        return {
            "documentId": self.document_id,
            "monitorId": self.monitor_id,
            "myCommodityId": self.my_commodity_id,
            "commodityName": self.commodity_name,
            "isSync": self.is_sync,
            "isSyncStandard": self.is_sync_standard,
            "syncPriceStatus": self.sync_price_status,
            "newPrice": self.new_price,
            "lastSyncTime": self.last_sync_time,
        }


@dataclass(frozen=True)
class RelationLink:
    my_commodity_id: str
    sku_id: str
    shop_code: str
    shop_name: str
    link_url: str
    is_valid: str
    created_time: str

    def as_evidence(self) -> dict[str, str]:
        return {
            "myCommodityId": self.my_commodity_id,
            "skuId": self.sku_id,
            "shopCode": self.shop_code,
            "shopName": self.shop_name,
            "linkUrl": self.link_url,
            "isValid": self.is_valid,
            "createdTime": self.created_time,
        }


def now_text() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def validate_query_curl(parsed_curl: dict[str, Any]) -> dict[str, Any]:
    """Lock host, method, tenant and commodity pool; return the template body."""
    parsed_url = urlparse(str(parsed_curl.get("url") or ""))
    if parsed_url.hostname != SAAS_HOST:
        raise ValueError(f"cURL host must be {SAAS_HOST}")
    if parsed_url.scheme not in {"http", "https"}:
        raise ValueError("cURL scheme must be HTTP or HTTPS")
    if str(parsed_curl.get("method") or "POST").upper() != "POST":
        raise ValueError("cURL method must be POST")
    if not str(parsed_curl.get("cookie") or "").strip():
        raise ValueError("cURL must contain a Cookie header")
    raw_body = parsed_curl.get("body", parsed_curl.get("data"))
    try:
        body = json.loads(str(raw_body or "{}"))
    except json.JSONDecodeError as exc:
        raise ValueError("cURL body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("cURL body must be a JSON object")
    if (str(body.get("tenantId")), str(body.get("commodityPoolId"))) != (
        TENANT_ID,
        COMMODITY_POOL_ID,
    ):
        raise ValueError("cURL tenantId or commodityPoolId is outside the project scope")
    return body


def validate_document_id(document_id: str) -> str:
    value = str(document_id).strip()
    if not DOCUMENT_ID_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid document ID: {value!r}")
    return value


def endpoint_url(parsed_curl: dict[str, Any], path: str) -> str:
    parsed_url = urlparse(str(parsed_curl["url"]))
    return parsed_url._replace(path=path).geturl()


def _build_request(
    parsed_curl: dict[str, Any], path: str, payload: dict[str, Any]
) -> urllib.request.Request:
    request = urllib.request.Request(
        endpoint_url(parsed_curl, path),
        data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        ),
        method="POST",
    )
    apply_curl_headers(
        request,
        parsed_curl.get("headers") or [],
        str(parsed_curl.get("cookie") or ""),
    )
    return request


def _post(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    path: str,
    payload: dict[str, Any],
    *,
    read_only: bool,
    opener: Any | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    return manager.request_json(
        "saas",
        lambda: _build_request(parsed_curl, path, payload),
        read_only=read_only,
        opener=opener,
        timeout=timeout,
    )


def _read_response(
    manager: AuthManager, parsed_curl: dict[str, Any], path: str, payload: dict[str, Any]
) -> dict[str, Any]:
    response = _post(manager, parsed_curl, path, payload, read_only=True)
    if str(response.get("rspCode")) != "0000":
        raise LabError(
            f"SaaS query failed: path={path}, rspCode={response.get('rspCode')}, "
            f"rspDesc={response.get('rspDesc')}"
        )
    return response


def query_monitor(
    manager: AuthManager, parsed_curl: dict[str, Any], document_id: str
) -> MonitorTarget:
    body = {
        "commodityPoolId": COMMODITY_POOL_ID,
        "commodityId": document_id,
        "commodityName": None,
        "collectStatusList": [],
        "sameStatusList": [],
        "priceAbnormalList": [],
        "sameAbnormalList": [],
        "pushStatusList": [],
        "tenantId": TENANT_ID,
        "page": 1,
        "limit": 10,
    }
    response = _read_response(manager, parsed_curl, MONITOR_PATH, body)
    rows = response.get("rows")
    if not isinstance(rows, list):
        raise LabError("SaaS monitor response rows must be a list")
    if len(rows) != 1 or not isinstance(rows[0], dict):
        raise LabError(
            f"Document ID {document_id} must map to exactly one monitor row; "
            f"got {len(rows)}"
        )
    try:
        if int(response.get("count", -1)) != len(rows):
            raise LabError("SaaS monitor count does not match returned rows")
    except (TypeError, ValueError) as exc:
        raise LabError("SaaS monitor count is not an integer") from exc
    row = rows[0]
    row_document_id = str(row.get("commodityId") or "").strip()
    if row_document_id and row_document_id != document_id:
        raise LabError(
            f"Monitor row commodityId {row_document_id} does not match the "
            f"requested document ID {document_id}"
        )
    monitor_id = str(row.get("id") or "").strip()
    if not monitor_id:
        raise LabError(f"Monitor row for {document_id} has no push id")
    return MonitorTarget(
        document_id=str(row.get("commodityId") or "").strip(),
        monitor_id=monitor_id,
        my_commodity_id=str(row.get("myCommodityId") or "").strip(),
        commodity_name=str(row.get("commodityName") or "").strip(),
        is_sync=str(row.get("isSync") or "").strip(),
        is_sync_standard=str(row.get("isSyncStandard") or "").strip(),
        sync_price_status=str(row.get("syncPriceStatus") or "").strip(),
        new_price=str(row.get("newPrice") or "").strip(),
        last_sync_time=str(row.get("lastSyncTime") or "").strip(),
    )


def query_relations(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    my_commodity_id: str,
    is_valid: str,
) -> list[RelationLink]:
    body = {
        "commodityPoolId": COMMODITY_POOL_ID,
        "myCommodityId": my_commodity_id,
        "tenantId": TENANT_ID,
        "isValid": is_valid,
        "page": 1,
        "limit": 500,
    }
    response = _read_response(manager, parsed_curl, RELATION_LIST_PATH, body)
    rows = response.get("rows")
    if not isinstance(rows, list):
        raise LabError("SaaS relation response rows must be a list")
    try:
        if int(response.get("count", -1)) != len(rows):
            raise LabError(
                "SaaS relation count does not match returned rows; refusing to "
                "unbind a truncated list"
            )
    except (TypeError, ValueError) as exc:
        raise LabError("SaaS relation count is not an integer") from exc
    links: list[RelationLink] = []
    for row in rows:
        if not isinstance(row, dict):
            raise LabError("SaaS relation response returned a non-object row")
        links.append(
            RelationLink(
                my_commodity_id=str(row.get("myCommodityId") or "").strip(),
                sku_id=str(row.get("skuId") or "").strip(),
                shop_code=str(row.get("shopCode") or "").strip(),
                shop_name=str(row.get("shopName") or "").strip(),
                link_url=str(row.get("linkUrl") or "").strip(),
                is_valid=str(row.get("isValid") or "").strip(),
                created_time=str(row.get("createdTime") or "").strip(),
            )
        )
    return links


def relation_keys(links: Sequence[RelationLink]) -> list[list[str]]:
    return [
        [sku_id, shop_code]
        for sku_id, shop_code in sorted({(link.sku_id, link.shop_code) for link in links})
    ]


def link_from_evidence(item: dict[str, Any]) -> RelationLink:
    return RelationLink(
        my_commodity_id=str(item.get("myCommodityId") or ""),
        sku_id=str(item.get("skuId") or ""),
        shop_code=str(item.get("shopCode") or ""),
        shop_name=str(item.get("shopName") or ""),
        link_url=str(item.get("linkUrl") or ""),
        is_valid=str(item.get("isValid") or ""),
        created_time=str(item.get("createdTime") or ""),
    )


def preview_sha256(
    target: MonitorTarget, valid_links: Sequence[RelationLink]
) -> str:
    canonical = {
        "documentId": target.document_id,
        "monitorId": target.monitor_id,
        "myCommodityId": target.my_commodity_id,
        "validLinks": relation_keys(valid_links),
    }
    encoded = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LabError(f"Required evidence file is missing: {path}") from exc
    except json.JSONDecodeError as exc:
        raise LabError(f"Evidence file is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise LabError(f"Evidence file must be a JSON object: {path}")
    return payload


def append_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as output:
        output.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())


def read_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise LabError(f"Required event log is missing: {path}")
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LabError(f"Event log is corrupted: {path}") from exc
        if not isinstance(event, dict):
            raise LabError(f"Event log contains a non-object entry: {path}")
        events.append(event)
    return events


def load_state(output_dir: Path) -> dict[str, Any]:
    return read_json(output_dir / "lab_state.json")


def save_state(output_dir: Path, state: dict[str, Any]) -> None:
    write_json(output_dir / "lab_state.json", state)


def render_batch_state(state: dict[str, Any]) -> str:
    lines = [
        f"# BATCH_STATE.md - {state['batchId']}",
        "",
        f"状态：{state['status']}",
        "步骤：专项维护 - 推送失败构造（解绑全部有效链接后推送）",
        f"批次 ID：{state['batchId']}",
        f"批次目录：{state['outputDir']}",
        "",
        "## 锁定范围",
        f"- 文档 ID：`{state['documentId']}`",
        f"- 监控行 ID（推送 id）：`{state['monitorId']}`",
        f"- myCommodityId：`{state['myCommodityId']}`",
        f"- 预览有效链接数：{state['validRelationCount']}",
        f"- 清单 SHA-256：`{state['manifestSha256']}`",
        "",
        "## 已完成且不得重复",
    ]
    completed = state.get("completed") or ["无"]
    lines.extend(f"- {item}" for item in completed)
    lines.extend(
        [
            "",
            "## 输出",
            "- `preview.json`、`unbind_events.jsonl`、`push_result.json`、`summary.json`"
            "（均在批次目录）",
            "",
            f"## 阻塞：{state.get('blocked') or '无'}",
            f"## 下一条动作：{state.get('nextAction') or '无'}",
            "## 后台进程：无",
            "## 上下文提醒：未提醒",
            "",
        ]
    )
    return "\n".join(lines)


def save_batch_state(output_dir: Path, state: dict[str, Any]) -> None:
    path = output_dir / "BATCH_STATE.md"
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(render_batch_state(state), encoding="utf-8", newline="\n")
    temporary.replace(path)


def new_state(
    output_dir: Path,
    document_id: str,
    target: MonitorTarget,
    preview: dict[str, Any],
) -> dict[str, Any]:
    return {
        "batchId": output_dir.name,
        "outputDir": str(output_dir.resolve()),
        "documentId": document_id,
        "monitorId": target.monitor_id,
        "myCommodityId": target.my_commodity_id,
        "validRelationCount": preview["validRelationCount"],
        "manifestSha256": preview["manifestSha256"],
        "status": "ACTIVE",
        "completed": [],
        "blocked": "",
        "nextAction": "",
        "phase": "PREVIEWED",
        "updatedAt": now_text(),
    }


def run_preview(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    output_dir: Path,
    document_id: str,
) -> dict[str, Any]:
    document_id = validate_document_id(document_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    preview_path = output_dir / "preview.json"
    if preview_path.exists():
        raise LabError("Preview already exists; use a new timestamped batch directory")

    target = query_monitor(manager, parsed_curl, document_id)
    all_links = query_relations(manager, parsed_curl, target.my_commodity_id, "")
    valid_links = [link for link in all_links if link.is_valid == "1"]
    digest = preview_sha256(target, valid_links)
    preview = {
        "generatedAt": now_text(),
        "tenantId": TENANT_ID,
        "commodityPoolId": COMMODITY_POOL_ID,
        "documentId": document_id,
        "monitor": target.as_evidence(),
        "validRelationCount": len(valid_links),
        "allRelationCount": len(all_links),
        "validRelations": [link.as_evidence() for link in valid_links],
        "allRelations": [link.as_evidence() for link in all_links],
        "manifestSha256": digest,
    }
    write_json(preview_path, preview)

    state = new_state(output_dir, document_id, target, preview)
    state["status"] = "WAITING_USER"
    state["completed"] = [
        f"只读预览：有效链接 {len(valid_links)} 条，监控行 {target.monitor_id}",
    ]
    state["nextAction"] = (
        f"python scripts\\saas_push_failure_lab.py --document-id {document_id} "
        f"--output-dir {output_dir} --phase unbind --expected-valid-count {len(valid_links)}"
    )
    save_state(output_dir, state)
    save_batch_state(output_dir, state)

    print(f"document_id={document_id}")
    print(f"monitor_id={target.monitor_id}")
    print(f"my_commodity_id={target.my_commodity_id}")
    print(f"valid_relation_count={len(valid_links)}")
    print(f"manifest_sha256={digest}")
    print(f"next_action={state['nextAction']}")
    return preview


def _require_preview(output_dir: Path, document_id: str) -> dict[str, Any]:
    preview = read_json(output_dir / "preview.json")
    if str(preview.get("documentId")) != document_id:
        raise LabError("Preview document ID does not match the requested document ID")
    return preview


def _require_phase(output_dir: Path, allowed: Sequence[str], action: str) -> dict[str, Any]:
    state = load_state(output_dir)
    if state.get("status") == "BLOCKED":
        raise LabError(
            f"{action} refused: batch is BLOCKED ({state.get('blocked') or 'no reason'})"
        )
    if state.get("phase") not in allowed:
        raise LabError(
            f"{action} requires phase {'/'.join(allowed)}; current phase is "
            f"{state.get('phase')!r}"
        )
    return state


def run_unbind(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    output_dir: Path,
    document_id: str,
    expected_valid_count: int | None,
) -> dict[str, Any]:
    document_id = validate_document_id(document_id)
    if expected_valid_count is None:
        raise LabError("--unbind requires --expected-valid-count from the preview")
    preview = _require_preview(output_dir, document_id)
    state = _require_phase(output_dir, ("PREVIEWED",), "unbind")

    target = query_monitor(manager, parsed_curl, document_id)
    if target.monitor_id != preview["monitor"]["monitorId"]:
        raise LabError("Monitor row ID changed since preview")
    if target.my_commodity_id != preview["monitor"]["myCommodityId"]:
        raise LabError("myCommodityId changed since preview")

    valid_links = query_relations(manager, parsed_curl, target.my_commodity_id, "1")
    if len(valid_links) != expected_valid_count:
        raise LabError(
            f"Valid link count changed: expected {expected_valid_count}, "
            f"actual {len(valid_links)}; nothing was written"
        )
    if relation_keys(valid_links) != relation_keys(
        [link_from_evidence(item) for item in preview["validRelations"]]
    ):
        raise LabError("Valid link set changed since preview; nothing was written")

    events_path = output_dir / "unbind_events.jsonl"
    if events_path.exists():
        raise LabError("Unbind evidence already exists; refusing to unbind twice")

    manager.refresh("saas")

    for index, link in enumerate(valid_links, start=1):
        payload = {
            "tenantId": TENANT_ID,
            "commodityPoolId": COMMODITY_POOL_ID,
            "myCommodityId": target.my_commodity_id,
            "skuId": link.sku_id,
            "isValid": "0",
            "shopCode": link.shop_code,
        }
        response = _post(
            manager, parsed_curl, RELATION_STATUS_PATH, payload, read_only=False
        )
        rsp_code = str(response.get("rspCode"))
        event = {
            "sequence": index,
            "skuId": link.sku_id,
            "shopCode": link.shop_code,
            "shopName": link.shop_name,
            "isValid": "0",
            "rspCode": rsp_code,
            "rspDesc": str(response.get("rspDesc") or "").strip(),
            "at": now_text(),
        }
        append_jsonl(events_path, event)
        if rsp_code != "0000":
            raise LabError(
                f"Unbind failed for skuId={link.sku_id}, shopCode={link.shop_code}: "
                f"rspCode={rsp_code}; remaining links were not touched"
            )

    remaining = query_relations(manager, parsed_curl, target.my_commodity_id, "1")
    if remaining:
        raise LabError(
            f"{len(remaining)} valid link(s) still remain after unbinding"
        )
    summary = {
        "documentId": document_id,
        "myCommodityId": target.my_commodity_id,
        "unboundCount": len(valid_links),
        "validRemaining": 0,
        "unboundAt": now_text(),
    }
    write_json(output_dir / "unbind_summary.json", summary)

    state.update(
        {
            "status": "WAITING_USER",
            "phase": "UNBOUND",
            "updatedAt": now_text(),
            "blocked": "",
            "completed": [
                *state.get("completed", []),
                f"解绑全部 {len(valid_links)} 条有效链接；复查有效链接 0 条",
            ],
            "nextAction": (
                f"python scripts\\saas_push_failure_lab.py --document-id {document_id} "
                f"--output-dir {output_dir} --phase recalc"
            ),
        }
    )
    save_state(output_dir, state)
    save_batch_state(output_dir, state)
    print(f"unbound_count={len(valid_links)}")
    print("valid_remaining=0")
    return summary


def run_recalc(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    output_dir: Path,
    document_id: str,
) -> dict[str, Any]:
    document_id = validate_document_id(document_id)
    preview = _require_preview(output_dir, document_id)
    state = _require_phase(output_dir, ("UNBOUND",), "recalc")

    valid_links = query_relations(
        manager, parsed_curl, preview["monitor"]["myCommodityId"], "1"
    )
    if valid_links:
        raise LabError("Refusing to recalc while valid links remain")

    manager.refresh("saas")
    payload = {
        "tenantId": TENANT_ID,
        "id": COMMODITY_POOL_ID,
        "myCommodityId": document_id,
    }
    response = _post(manager, parsed_curl, RECALC_PATH, payload, read_only=False)
    rsp_code = str(response.get("rspCode"))
    evidence = {
        "documentId": document_id,
        "requestFieldNote": "按门户抓包原样：id=商品池222，myCommodityId=文档ID",
        "rspCode": rsp_code,
        "rspDesc": str(response.get("rspDesc") or "").strip(),
        "at": now_text(),
    }
    write_json(output_dir / "recalc.json", evidence)
    if rsp_code != "0000":
        raise LabError(
            f"Price recalculation failed: rspCode={rsp_code}, "
            f"rspDesc={evidence['rspDesc']}"
        )

    after = query_monitor(manager, parsed_curl, document_id)
    write_json(output_dir / "recalc_monitor.json", after.as_evidence())

    state.update(
        {
            "status": "WAITING_USER",
            "phase": "RECALCULATED",
            "updatedAt": now_text(),
            "completed": [
                *state.get("completed", []),
                "价格重算 rspCode=0000",
            ],
            "nextAction": (
                f"python scripts\\saas_push_failure_lab.py --document-id {document_id} "
                f"--output-dir {output_dir} --phase push "
                f"--confirm-push-id {preview['monitor']['monitorId']}"
            ),
        }
    )
    save_state(output_dir, state)
    save_batch_state(output_dir, state)
    print(f"recalc_rsp_code={rsp_code}")
    print(f"new_price_after_recalc={after.new_price}")
    return evidence


def run_push(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    output_dir: Path,
    document_id: str,
    confirm_push_id: str | None,
    *,
    allow_valid_links: bool = False,
) -> dict[str, Any]:
    document_id = validate_document_id(document_id)
    preview = _require_preview(output_dir, document_id)
    allowed_phases = (
        ("PREVIEWED", "UNBOUND", "RECALCULATED")
        if allow_valid_links
        else ("UNBOUND", "RECALCULATED")
    )
    state = _require_phase(output_dir, allowed_phases, "push")
    if not confirm_push_id:
        raise LabError("--push requires --confirm-push-id from the preview")
    if confirm_push_id != preview["monitor"]["monitorId"]:
        raise LabError("--confirm-push-id does not match the previewed monitor row")

    valid_links = query_relations(
        manager, parsed_curl, preview["monitor"]["myCommodityId"], "1"
    )
    if valid_links and not allow_valid_links:
        raise LabError(
            f"Refusing to push: {len(valid_links)} valid link(s) remain, "
            "the push would not exercise the failure path; pass "
            "--allow-valid-links only for a price-check failure scenario"
        )

    target = query_monitor(manager, parsed_curl, document_id)
    if target.monitor_id != confirm_push_id:
        raise LabError("Monitor row ID changed since preview")
    if target.my_commodity_id != preview["monitor"]["myCommodityId"]:
        raise LabError("myCommodityId changed since preview")

    manager.refresh("saas")
    payload = {
        "tenantId": TENANT_ID,
        "commodityPoolId": COMMODITY_POOL_ID,
        "id": target.monitor_id,
    }
    response = _post(manager, parsed_curl, PUSH_PATH, payload, read_only=False)
    rsp_code = str(response.get("rspCode"))
    outcome = "PUSH_FAILED" if rsp_code != "0000" else "UNEXPECTED_SUCCESS"

    after_target = query_monitor(manager, parsed_curl, document_id)
    result = {
        "documentId": document_id,
        "monitorId": target.monitor_id,
        "myCommodityId": target.my_commodity_id,
        "outcome": outcome,
        "requestAt": now_text(),
        "validLinksAtPush": len(valid_links),
        "before": target.as_evidence(),
        "response": {
            "rspCode": rsp_code,
            "rspDesc": str(response.get("rspDesc") or "").strip(),
            "success": response.get("success"),
        },
        "after": after_target.as_evidence(),
    }
    write_json(output_dir / "push_result.json", result)
    write_json(
        output_dir / "summary.json",
        {
            "status": "COMPLETE" if outcome == "PUSH_FAILED" else "UNEXPECTED_SUCCESS",
            "documentId": document_id,
            "monitorId": target.monitor_id,
            "unboundCount": state.get("validRelationCount"),
            "validLinksAtPush": len(valid_links),
            "pushOutcome": outcome,
            "rspCode": rsp_code,
            "rspDesc": result["response"]["rspDesc"],
            "finishedAt": now_text(),
        },
    )

    state.update(
        {
            "status": "COMPLETE" if outcome == "PUSH_FAILED" else "BLOCKED",
            "phase": "PUSH_ATTEMPTED",
            "updatedAt": now_text(),
            "blocked": "" if outcome == "PUSH_FAILED" else "推送意外成功，未构造出失败场景",
            "completed": [
                *state.get("completed", []),
                f"推送尝试：rspCode={rsp_code}（{outcome}）",
            ],
            "nextAction": (
                "无。如需恢复链接：--phase restore"
                if outcome == "PUSH_FAILED"
                else "检查为何推送未失败；如需恢复链接：--phase restore"
            ),
        }
    )
    save_state(output_dir, state)
    save_batch_state(output_dir, state)
    print(f"push_outcome={outcome}")
    print(f"rsp_code={rsp_code}")
    print(f"rsp_desc={result['response']['rspDesc']}")
    return result


def run_restore(
    manager: AuthManager,
    parsed_curl: dict[str, Any],
    output_dir: Path,
    document_id: str,
) -> dict[str, Any]:
    document_id = validate_document_id(document_id)
    preview = _require_preview(output_dir, document_id)
    state = load_state(output_dir)
    if state.get("phase") not in {"UNBOUND", "RECALCULATED", "PUSH_ATTEMPTED", "RESTORED"}:
        raise LabError(
            f"restore requires an unbound batch; current phase is {state.get('phase')!r}"
        )
    events = read_events(output_dir / "unbind_events.jsonl")
    if not events:
        raise LabError("No unbind events to restore")

    restore_path = output_dir / "restore_events.jsonl"
    if restore_path.exists():
        raise LabError("Restore evidence already exists; refusing to restore twice")

    manager.refresh("saas")

    restored = 0
    for index, event in enumerate(events, start=1):
        payload = {
            "tenantId": TENANT_ID,
            "commodityPoolId": COMMODITY_POOL_ID,
            "myCommodityId": preview["monitor"]["myCommodityId"],
            "skuId": str(event["skuId"]),
            "isValid": "1",
            "shopCode": str(event["shopCode"]),
        }
        response = _post(
            manager, parsed_curl, RELATION_STATUS_PATH, payload, read_only=False
        )
        rsp_code = str(response.get("rspCode"))
        append_jsonl(
            restore_path,
            {
                "sequence": index,
                "skuId": payload["skuId"],
                "shopCode": payload["shopCode"],
                "isValid": "1",
                "rspCode": rsp_code,
                "rspDesc": str(response.get("rspDesc") or "").strip(),
                "at": now_text(),
            },
        )
        if rsp_code != "0000":
            raise LabError(
                f"Restore failed for skuId={payload['skuId']}: rspCode={rsp_code}"
            )
        restored += 1

    valid_links = query_relations(
        manager, parsed_curl, preview["monitor"]["myCommodityId"], "1"
    )
    if len(valid_links) != len(events):
        raise LabError(
            f"Restore verification failed: expected {len(events)} valid links, "
            f"found {len(valid_links)}"
        )

    write_json(
        output_dir / "restore_summary.json",
        {"documentId": document_id, "restoredCount": restored, "at": now_text()},
    )
    state.update(
        {
            "status": "COMPLETE",
            "phase": "RESTORED",
            "updatedAt": now_text(),
            "blocked": "",
            "completed": [*state.get("completed", []), f"恢复 {restored} 条有效链接"],
            "nextAction": "无",
        }
    )
    save_state(output_dir, state)
    save_batch_state(output_dir, state)
    print(f"restored_count={restored}")
    return {"restoredCount": restored}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Preview or execute the SaaS push-failure scenario "
            "(unbind all links, then push)."
        )
    )
    parser.add_argument("--document-id", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--query-curl",
        type=Path,
        default=ROOT / "data" / "saas_zhuangtai.curl",
    )
    parser.add_argument("--phase", choices=PHASES, default="preview")
    parser.add_argument("--expected-valid-count", type=int)
    parser.add_argument("--confirm-push-id")
    parser.add_argument(
        "--allow-valid-links",
        action="store_true",
        help=(
            "Allow push while valid links remain (price-check failure scenario); "
            "without it a push requires zero valid links."
        ),
    )
    parser.add_argument(
        "--skip-recalc",
        action="store_true",
        help="With --phase run: push right after unbinding, without recalculating.",
    )
    return parser


def run_main(
    argv: Sequence[str] | None = None,
    *,
    auth_manager: AuthManager | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    output_dir = Path(args.output_dir)
    document_id = str(args.document_id).strip()
    manager = auth_manager or AuthManager()

    try:
        document_id = validate_document_id(document_id)
        parsed_curl = load_curl_command(args.query_curl)
        validate_query_curl(parsed_curl)
        parsed_curl = manager.prepare_curl("saas", parsed_curl, refresh=False)
        if args.phase == "preview":
            run_preview(manager, parsed_curl, output_dir, document_id)
            return 0
        if args.phase == "unbind":
            run_unbind(
                manager,
                parsed_curl,
                output_dir,
                document_id,
                args.expected_valid_count,
            )
            return 0
        if args.phase == "recalc":
            run_recalc(manager, parsed_curl, output_dir, document_id)
            return 0
        if args.phase == "push":
            result = run_push(
                manager,
                parsed_curl,
                output_dir,
                document_id,
                args.confirm_push_id,
                allow_valid_links=args.allow_valid_links,
            )
            return 0 if result["outcome"] == "PUSH_FAILED" else 2
        if args.phase == "run":
            run_unbind(
                manager,
                parsed_curl,
                output_dir,
                document_id,
                args.expected_valid_count,
            )
            if not args.skip_recalc:
                run_recalc(manager, parsed_curl, output_dir, document_id)
            result = run_push(
                manager,
                parsed_curl,
                output_dir,
                document_id,
                args.confirm_push_id,
            )
            return 0 if result["outcome"] == "PUSH_FAILED" else 2
        run_restore(manager, parsed_curl, output_dir, document_id)
        return 0
    except Exception as exc:
        try:
            state = load_state(output_dir)
        except LabError:
            state = {
                "batchId": output_dir.name,
                "outputDir": str(output_dir.resolve()),
                "documentId": document_id,
                "monitorId": "",
                "myCommodityId": "",
                "validRelationCount": 0,
                "manifestSha256": "",
                "completed": [],
            }
        state.update(
            {
                "status": "BLOCKED",
                "updatedAt": now_text(),
                "blocked": f"{type(exc).__name__}: {exc}",
                "nextAction": "处理上述阻塞后，用新的时间戳目录重新预览；不要重复已发送的写请求",
            }
        )
        try:
            sent_events = read_events(output_dir / "unbind_events.jsonl")
        except LabError:
            sent_events = []
        if sent_events:
            state["blocked"] += (
                f"（已发送 {len(sent_events)} 条解绑事件，不得重复发送）"
            )
        output_dir.mkdir(parents=True, exist_ok=True)
        save_state(output_dir, state)
        save_batch_state(output_dir, state)
        print("status=BLOCKED")
        print(f"error={type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(run_main())
