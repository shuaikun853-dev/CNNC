from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest


DOCUMENT_ID = "725120263829086208"
MONITOR_ID = "698187"
MY_COMMODITY_ID = "20261023140000005725801664191725568"


def _module():
    try:
        return importlib.import_module("scripts.saas_push_failure_lab")
    except ModuleNotFoundError:
        pytest.fail("scripts.saas_push_failure_lab has not been implemented")


def _parsed_curl() -> dict:
    body = {
        "tenantId": "188605",
        "commodityPoolId": "222",
        "commodityId": DOCUMENT_ID,
        "page": 1,
        "limit": 10,
    }
    return {
        "url": "http://saasportal.iio.com/improxy/saas/iio2/commodityMonitorResult/query",
        "method": "POST",
        "cookie": "x-access-token=secret-token; refreshToken=secret-refresh",
        "headers": [("Content-Type", "application/json")],
        "body": json.dumps(body),
        "data": json.dumps(body),
    }


def _monitor_row(**overrides) -> dict:
    row = {
        "id": MONITOR_ID,
        "commodityId": DOCUMENT_ID,
        "myCommodityId": MY_COMMODITY_ID,
        "commodityName": "福禄克 接地电阻测试仪 FLUKE 1623-2",
        "isSync": "1",
        "isSyncStandard": "1",
        "syncPriceStatus": "1",
        "newPrice": "15601.45",
        "lastSyncTime": "2026-10-26 18:20:07",
    }
    row.update(overrides)
    return row


def _monitor_response(**overrides) -> dict:
    return {
        "rspCode": "0000",
        "rspDesc": "SUCCESS",
        "count": 1,
        "rows": [_monitor_row(**overrides)],
    }


def _relation_row(sku_id: str, shop_code: str, is_valid: str = "1") -> dict:
    return {
        "myCommodityId": MY_COMMODITY_ID,
        "skuId": sku_id,
        "shopCode": shop_code,
        "shopName": f"{shop_code}-mall",
        "linkUrl": f"https://example.test/{shop_code}/{sku_id}",
        "isValid": is_valid,
        "createdTime": "2026-10-26 18:17:48",
    }


def _relations_response(rows: list[dict]) -> dict:
    return {"rspCode": "0000", "rspDesc": "SUCCESS", "count": len(rows), "rows": rows}


def _ok() -> dict:
    return {"rspCode": "0000", "rspDesc": "SUCCESS", "success": True}


class _FakeAuthManager:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.refresh_count = 0

    def prepare_curl(self, system, parsed_curl, *, refresh=True):
        return parsed_curl

    def refresh(self, system, **kwargs):
        self.refresh_count += 1
        return None

    def request_json(
        self,
        system,
        request_factory,
        *,
        read_only,
        opener=None,
        timeout=60,
    ):
        request = request_factory()
        self.calls.append(
            {
                "readOnly": read_only,
                "url": request.full_url,
                "body": json.loads(request.data.decode("utf-8")),
            }
        )
        if not self.responses:
            raise AssertionError("Unexpected extra SaaS request")
        return self.responses.pop(0)


def _prepare_unbound_batch(
    module, output_dir: Path, links: list[dict]
) -> _FakeAuthManager:
    manager = _FakeAuthManager(
        [
            _monitor_response(),
            _relations_response(links),
            _monitor_response(),
            _relations_response(links),
            *[_ok() for _ in links],
            _relations_response([]),
        ]
    )
    module.run_preview(manager, _parsed_curl(), output_dir, DOCUMENT_ID)
    module.run_unbind(manager, _parsed_curl(), output_dir, DOCUMENT_ID, len(links))
    return manager


def test_preview_locks_valid_links_and_push_id_without_writing(tmp_path: Path) -> None:
    module = _module()
    links = [_relation_row("A1", "zjmi"), _relation_row("A2", "qstbg")]
    manager = _FakeAuthManager([_monitor_response(), _relations_response(links)])

    preview = module.run_preview(
        manager, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID
    )

    assert preview["validRelationCount"] == 2
    assert preview["monitor"]["monitorId"] == MONITOR_ID
    assert [item["skuId"] for item in preview["validRelations"]] == ["A1", "A2"]
    assert all(call["readOnly"] for call in manager.calls)
    text = (tmp_path / "batch" / "preview.json").read_text(encoding="utf-8")
    assert "secret-token" not in text
    assert json.loads(text)["manifestSha256"] == preview["manifestSha256"]


def test_preview_rejects_out_of_scope_tenant() -> None:
    module = _module()
    parsed = _parsed_curl()
    parsed["body"] = json.dumps({"tenantId": "999999", "commodityPoolId": "222"})
    with pytest.raises(ValueError, match="outside the project scope"):
        module.validate_query_curl(parsed)


def test_preview_requires_exactly_one_monitor_row(tmp_path: Path) -> None:
    module = _module()
    manager = _FakeAuthManager(
        [{"rspCode": "0000", "count": 0, "rows": []}]
    )
    with pytest.raises(module.LabError, match="exactly one monitor row"):
        module.run_preview(manager, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID)


def test_unbind_refuses_when_valid_count_changed(tmp_path: Path) -> None:
    module = _module()
    links = [_relation_row("A1", "zjmi"), _relation_row("A2", "qstbg")]
    manager = _FakeAuthManager([_monitor_response(), _relations_response(links)])
    module.run_preview(manager, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID)

    changed = _FakeAuthManager([_monitor_response(), _relations_response(links[:1])])
    with pytest.raises(module.LabError, match="Valid link count changed"):
        module.run_unbind(
            changed, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID, 2
        )
    assert [call for call in changed.calls if not call["readOnly"]] == []
    assert not (tmp_path / "batch" / "unbind_events.jsonl").exists()


def test_unbind_writes_is_valid_zero_and_stops_on_failure(tmp_path: Path) -> None:
    module = _module()
    links = [_relation_row("A1", "zjmi"), _relation_row("A2", "qstbg")]
    manager = _FakeAuthManager([_monitor_response(), _relations_response(links)])
    module.run_preview(manager, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID)

    failing = _FakeAuthManager(
        [
            _monitor_response(),
            _relations_response(links),
            _ok(),
            {"rspCode": "9999", "rspDesc": "解绑失败"},
        ]
    )
    with pytest.raises(module.LabError, match="Unbind failed"):
        module.run_unbind(
            failing, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID, 2
        )

    writes = [call for call in failing.calls if not call["readOnly"]]
    assert len(writes) == 2
    assert writes[0]["body"]["isValid"] == "0"
    assert writes[0]["body"]["skuId"] == "A1"
    events = [
        json.loads(line)
        for line in (tmp_path / "batch" / "unbind_events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [event["rspCode"] for event in events] == ["0000", "9999"]
    assert events[1]["skuId"] == "A2"


def test_push_refuses_while_a_valid_link_remains(tmp_path: Path) -> None:
    module = _module()
    links = [_relation_row("A1", "zjmi")]
    _prepare_unbound_batch(module, tmp_path / "batch", links)

    manager = _FakeAuthManager([_relations_response(links)])
    with pytest.raises(module.LabError, match="valid link\\(s\\) remain"):
        module.run_push(
            manager, _parsed_curl(), tmp_path / "batch", DOCUMENT_ID, MONITOR_ID
        )
    assert manager.calls == [
        {
            "readOnly": True,
            "url": "http://saasportal.iio.com/improxy/saas/iio2/"
            "commodityPoolRelation/queryRelationList",
            "body": {
                "commodityPoolId": "222",
                "myCommodityId": MY_COMMODITY_ID,
                "tenantId": "188605",
                "isValid": "1",
                "page": 1,
                "limit": 500,
            },
        }
    ]


def test_push_records_business_failure_as_expected_outcome(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    _prepare_unbound_batch(module, output_dir, [_relation_row("A1", "zjmi")])

    manager = _FakeAuthManager(
        [
            _relations_response([]),
            _monitor_response(),
            {"rspCode": "5000", "rspDesc": "商品没有有效的链接，无法推送"},
            _monitor_response(newPrice=""),
        ]
    )
    result = module.run_push(
        manager, _parsed_curl(), output_dir, DOCUMENT_ID, MONITOR_ID
    )

    assert result["outcome"] == "PUSH_FAILED"
    assert result["response"]["rspCode"] == "5000"
    summary = json.loads((output_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "COMPLETE"
    assert summary["pushOutcome"] == "PUSH_FAILED"
    push_calls = [call for call in manager.calls if call["url"].endswith("/pushCommodityPrice")]
    assert push_calls[0]["body"] == {
        "tenantId": "188605",
        "commodityPoolId": "222",
        "id": MONITOR_ID,
    }


def test_push_unexpected_success_is_flagged(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    _prepare_unbound_batch(module, output_dir, [_relation_row("A1", "zjmi")])

    manager = _FakeAuthManager(
        [
            _relations_response([]),
            _monitor_response(),
            _ok(),
            _monitor_response(),
        ]
    )
    result = module.run_push(
        manager, _parsed_curl(), output_dir, DOCUMENT_ID, MONITOR_ID
    )

    assert result["outcome"] == "UNEXPECTED_SUCCESS"
    state = json.loads((output_dir / "lab_state.json").read_text(encoding="utf-8"))
    assert state["status"] == "BLOCKED"


def test_push_requires_matching_confirm_id(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    _prepare_unbound_batch(module, output_dir, [_relation_row("A1", "zjmi")])

    manager = _FakeAuthManager([])
    with pytest.raises(module.LabError, match="confirm-push-id"):
        module.run_push(manager, _parsed_curl(), output_dir, DOCUMENT_ID, "1")


def test_push_with_valid_links_requires_explicit_flag(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    links = [_relation_row("A1", "zjmi")]
    manager = _FakeAuthManager([_monitor_response(), _relations_response(links)])
    module.run_preview(manager, _parsed_curl(), output_dir, DOCUMENT_ID)

    allowed = _FakeAuthManager(
        [
            _relations_response(links),
            _monitor_response(),
            {"rspCode": "5000", "rspDesc": "价格检测失败"},
            _monitor_response(),
        ]
    )
    result = module.run_push(
        allowed,
        _parsed_curl(),
        output_dir,
        DOCUMENT_ID,
        MONITOR_ID,
        allow_valid_links=True,
    )

    assert result["validLinksAtPush"] == 1
    assert result["outcome"] == "PUSH_FAILED"
    summary = json.loads((output_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["validLinksAtPush"] == 1


def test_blocked_batch_refuses_further_writes(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    _prepare_unbound_batch(module, output_dir, [_relation_row("A1", "zjmi")])

    state_path = output_dir / "lab_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["status"] = "BLOCKED"
    state["blocked"] = "unbind guard tripped"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    manager = _FakeAuthManager([])
    with pytest.raises(module.LabError, match="batch is BLOCKED"):
        module.run_push(
            manager, _parsed_curl(), output_dir, DOCUMENT_ID, MONITOR_ID
        )
    assert manager.calls == []


def test_restore_rebinds_only_recorded_links(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    links = [_relation_row("A1", "zjmi"), _relation_row("A2", "qstbg")]
    _prepare_unbound_batch(module, output_dir, links)

    manager = _FakeAuthManager(
        [_ok(), _ok(), _relations_response(links)]
    )
    result = module.run_restore(manager, _parsed_curl(), output_dir, DOCUMENT_ID)

    assert result["restoredCount"] == 2
    writes = [call for call in manager.calls if not call["readOnly"]]
    assert [call["body"]["skuId"] for call in writes] == ["A1", "A2"]
    assert all(call["body"]["isValid"] == "1" for call in writes)
    state = json.loads((output_dir / "lab_state.json").read_text(encoding="utf-8"))
    assert state["phase"] == "RESTORED"


def test_run_phase_unbinds_recalculates_and_pushes(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    links = [_relation_row("A1", "zjmi")]
    curl_path = tmp_path / "query.curl"
    curl_path.write_text(
        "curl 'http://saasportal.iio.com/improxy/saas/iio2/commodityMonitorResult/query' "
        "-H 'Content-Type: application/json' "
        "-b 'x-access-token=secret-token' "
        f"--data-raw '{json.dumps({'tenantId': '188605', 'commodityPoolId': '222'})}'",
        encoding="utf-8",
    )
    module.run_main(
        [
            "--document-id",
            DOCUMENT_ID,
            "--output-dir",
            str(output_dir),
            "--query-curl",
            str(curl_path),
        ],
        auth_manager=_FakeAuthManager([_monitor_response(), _relations_response(links)]),
    )

    manager = _FakeAuthManager(
        [
            _monitor_response(),
            _relations_response(links),
            _ok(),
            _relations_response([]),
            _relations_response([]),
            {"rspCode": "0000", "rspDesc": "SUCCESS"},
            _monitor_response(newPrice=""),
            _relations_response([]),
            _monitor_response(),
            {"rspCode": "5000", "rspDesc": "push rejected"},
            _monitor_response(),
        ]
    )
    exit_code = module.run_main(
        [
            "--document-id",
            DOCUMENT_ID,
            "--output-dir",
            str(output_dir),
            "--query-curl",
            str(curl_path),
            "--phase",
            "run",
            "--expected-valid-count",
            "1",
            "--confirm-push-id",
            MONITOR_ID,
        ],
        auth_manager=manager,
    )

    assert exit_code == 0
    assert (output_dir / "recalc.json").exists()
    summary = json.loads((output_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["pushOutcome"] == "PUSH_FAILED"
    assert summary["validLinksAtPush"] == 0


def test_run_main_returns_zero_for_expected_push_failure(tmp_path: Path) -> None:
    module = _module()
    output_dir = tmp_path / "batch"
    links = [_relation_row("A1", "zjmi")]
    curl_path = tmp_path / "query.curl"
    curl_path.write_text(
        "curl 'http://saasportal.iio.com/improxy/saas/iio2/commodityMonitorResult/query' "
        "-H 'Content-Type: application/json' "
        "-b 'x-access-token=secret-token' "
        f"--data-raw '{json.dumps({'tenantId': '188605', 'commodityPoolId': '222'})}'",
        encoding="utf-8",
    )

    assert (
        module.run_main(
            [
                "--document-id",
                DOCUMENT_ID,
                "--output-dir",
                str(output_dir),
                "--query-curl",
                str(curl_path),
            ],
            auth_manager=_FakeAuthManager(
                [_monitor_response(), _relations_response(links)]
            ),
        )
        == 0
    )
    assert (
        module.run_main(
            [
                "--document-id",
                DOCUMENT_ID,
                "--output-dir",
                str(output_dir),
                "--query-curl",
                str(curl_path),
                "--phase",
                "unbind",
                "--expected-valid-count",
                "1",
            ],
            auth_manager=_FakeAuthManager(
                [
                    _monitor_response(),
                    _relations_response(links),
                    _ok(),
                    _relations_response([]),
                ]
            ),
        )
        == 0
    )
    assert (
        module.run_main(
            [
                "--document-id",
                DOCUMENT_ID,
                "--output-dir",
                str(output_dir),
                "--query-curl",
                str(curl_path),
                "--phase",
                "push",
                "--confirm-push-id",
                MONITOR_ID,
            ],
            auth_manager=_FakeAuthManager(
                [
                    _relations_response([]),
                    _monitor_response(),
                    {"rspCode": "5000", "rspDesc": "push rejected"},
                    _monitor_response(),
                ]
            ),
        )
        == 0
    )
    summary = json.loads((output_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["pushOutcome"] == "PUSH_FAILED"
