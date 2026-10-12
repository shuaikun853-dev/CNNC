import json
import hashlib
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
import urllib.request

import pytest
import requests

from app.services import title_match_model_adapter as adapter
from scripts import audit_saas_excel_file as audit


@pytest.fixture(autouse=True)
def forbid_real_transports_and_children(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("checkpoint regression must not perform real network or subprocess work")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def _run_failed_mall(tmp_path, monkeypatch, *, fail_not_same=False,
                     expected_error=RuntimeError, error_match="招商局阶段未完成", mall_calls=None):
    rows = [
        {"vCommodityId": "doc-1", "queryStr": "SATA 06005A", "skuName": "SATA 06005A",
         "skuId": "1", "price": "10", "extLink": "https://item.jd.com/1.html"},
        {"vCommodityId": "doc-2", "queryStr": "SATA 06005A", "skuName": "SATA 06005B",
         "skuId": "2", "price": "10", "extLink": "https://item.jd.com/2.html"},
        {"vCommodityId": "doc-3", "queryStr": "SATA 06005A", "skuName": "SATA 06005A",
         "skuId": "3", "price": "10", "extLink": "https://item.jd.com/3.html"},
    ]
    saas = tmp_path / "saas.json"
    customer = tmp_path / "customer.json"
    saas.write_text(json.dumps({"rows": rows, "count": len(rows), "rspCode": "0000"}), encoding="utf-8")
    customer.write_text(json.dumps({"rows": [], "count": 0, "rspCode": "0000"}), encoding="utf-8")
    calls = []

    def post(payload, timeout_seconds=None):
        target = json.loads(payload["messages"][0]["content"].split("\nINPUT:\n", 1)[1])["target"]
        same = target["sku_name"] == target["query_str"]
        if fail_not_same:
            if not same:
                raise HTTPError("https://model.invalid", 403, "denied", {}, None)
            time.sleep(0.1)
        result = {"index": 0, "match_result": "SAME" if same else "NOT_SAME",
                  "reason": "matching identity" if same else "different main model",
                  "conflicts": [] if same else [{"field": "main_model", "query_quote": "06005A", "sku_quote": "06005B"}],
                  "missing_fields": [], "quantity_note": ""}
        raw = json.dumps({"model": adapter.CALIBRATED_MODEL, "choices": [
            {"message": {"content": json.dumps({"results": [result]})}}]})
        calls.append(raw)
        return raw

    monkeypatch.setenv("AUDIT_SUPPRESS_EXCLUDED_EXPORT", "1")
    monkeypatch.setenv("TITLE_MATCH_MODEL_CONCURRENCY", "2")
    monkeypatch.setattr(adapter, "_model_env", lambda: ("fake", "https://model.invalid", adapter.CALIBRATED_MODEL))
    monkeypatch.setattr(adapter, "_post_model_payload", post)
    monkeypatch.setattr(audit, "load_zhaoshang_auth_env", lambda: None)
    def mall(**kwargs):
        if mall_calls is not None:
            mall_calls.append(kwargs)
        return {"fake mall": {"ok": False, "error": "result identity unresolved"}}

    monkeypatch.setattr(audit, "run_zhaoshang_tasks", mall)
    monkeypatch.setattr(audit, "run_crawler_subprocess", lambda **kwargs: pytest.fail("no crawler allowed"))
    records = []
    original = audit.build_records

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        records.extend(result)
        return result

    monkeypatch.setattr(audit, "build_records", capture)
    output = tmp_path / "out.xlsx"
    with pytest.raises(expected_error, match=error_match):
        audit.run_main(output_xlsx=output, input_saas_json=saas, input_customer_json=customer,
                       use_model=True, zhaoshang_task_enabled=True)
    return output, records, calls


def test_run_main_retains_real_binary_answers_before_failed_mall_gate(tmp_path, monkeypatch):
    mall_calls = []
    output, records, calls = _run_failed_mall(tmp_path, monkeypatch, mall_calls=mall_calls)
    checkpoint = tmp_path / "out_title_model_checkpoint"
    assert (checkpoint / "results.jsonl").is_file()
    from app.services.title_match_checkpoint import load_title_model_checkpoint

    results = load_title_model_checkpoint(checkpoint, records)
    assert sorted(result.match_result for result in results.values()) == ["NOT_SAME", "SAME"]
    assert {result.raw_response for result in results.values()} == set(calls)
    assert all(result.request_sha256 and result.calibration_version == adapter.TITLE_MATCH_PROMPT_VERSION
               for result in results.values())
    assert len(calls) == 2
    assert not output.exists()
    before_mall_calls = list(mall_calls)
    monkeypatch.setattr(adapter, "_post_model_payload", lambda *args, **kwargs: pytest.fail("reader must not replay model"))
    load_title_model_checkpoint(checkpoint, records)
    assert len(calls) == 2
    assert mall_calls == before_mall_calls


def test_successful_inflight_response_is_checkpointed_after_other_model_fails(tmp_path, monkeypatch):
    output, records, calls = _run_failed_mall(
        tmp_path, monkeypatch, fail_not_same=True, expected_error=HTTPError, error_match="403",
    )
    checkpoint = tmp_path / "out_title_model_checkpoint"
    lines = (checkpoint / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["result"]["match_result"] == "SAME"
    assert entry["result"]["raw_response"] == calls[0]
    assert len(calls) == 1
    assert not output.exists()
    from app.services.title_match_checkpoint import TitleModelCheckpointError, load_title_model_checkpoint
    with pytest.raises(TitleModelCheckpointError, match="Incomplete"):
        load_title_model_checkpoint(checkpoint, records)


def test_checkpoint_reopens_independently_from_frozen_inputs(tmp_path, monkeypatch):
    output, records, calls = _run_failed_mall(tmp_path, monkeypatch)
    checkpoint = tmp_path / "out_title_model_checkpoint"
    assert (checkpoint / "inputs.json").is_file()
    from app.services.title_match_checkpoint import load_title_model_checkpoint
    monkeypatch.setattr(adapter, "_post_model_payload", lambda *args, **kwargs: pytest.fail("offline reader must not call model"))
    restored = load_title_model_checkpoint(checkpoint)
    assert len(restored) == 2
    assert {result.raw_response for result in restored.values()} == set(calls)
    assert len(json.loads((checkpoint / "inputs.json").read_text(encoding="utf-8"))) == len(records)


def test_existing_checkpoint_is_rejected_before_any_mall_or_model_call(tmp_path, monkeypatch):
    (tmp_path / "out_title_model_checkpoint").mkdir()
    mall_calls = []
    _, records, calls = _run_failed_mall(tmp_path, monkeypatch, expected_error=FileExistsError,
                                        error_match=None, mall_calls=mall_calls)
    assert mall_calls == []
    assert calls == []


def test_checkpoint_batch_reservation_is_atomic_before_any_workers(tmp_path):
    from app.services.title_match_checkpoint import reserve_title_model_checkpoint
    output = tmp_path / "out.xlsx"

    def reserve():
        try:
            return reserve_title_model_checkpoint(output)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        paths = list(executor.map(lambda _: reserve(), range(2)))
    assert sum(path is not None for path in paths) == 1
    assert (tmp_path / "out_title_model_checkpoint").is_dir()


@pytest.mark.parametrize("damage", ["truncated", "missing", "duplicate", "checksum", "request", "raw_result", "inputs", "policy"])
def test_checkpoint_damage_is_rejected_without_model_replay(tmp_path, monkeypatch, damage):
    _, records, calls = _run_failed_mall(tmp_path, monkeypatch)
    checkpoint = tmp_path / "out_title_model_checkpoint"
    result_path = checkpoint / "results.jsonl"
    lines = result_path.read_bytes().splitlines(keepends=True)
    if damage == "truncated":
        result_path.write_bytes(b"".join(lines)[:-1])
    elif damage == "missing":
        result_path.write_bytes(lines[0])
    elif damage == "duplicate":
        result_path.write_bytes(b"".join(lines) + lines[0])
    elif damage in {"checksum", "request", "raw_result"}:
        entry = json.loads(lines[0])
        if damage == "request":
            entry["result"]["request_sha256"] = "0" * 64
        else:
            entry["result"]["reason"] = "not the model reason"
        if damage != "checksum":
            body = {key: value for key, value in entry.items() if key != "sha256"}
            entry["sha256"] = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                                        separators=(",", ":")).encode("utf-8")).hexdigest()
        result_path.write_bytes(json.dumps(entry).encode("utf-8") + b"\n" + lines[1])
    elif damage == "inputs":
        path = checkpoint / "inputs.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data[0]["queryStr"] += " changed"
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        path = checkpoint / "manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["policy_version"] = "old-policy"
        path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(adapter, "_post_model_payload", lambda *args, **kwargs: pytest.fail("no replay allowed"))
    from app.services.title_match_checkpoint import TitleModelCheckpointError, load_title_model_checkpoint
    with pytest.raises(TitleModelCheckpointError):
        load_title_model_checkpoint(checkpoint)
    assert len(calls) == 2


def test_changed_current_input_cannot_read_an_old_checkpoint(tmp_path, monkeypatch):
    _, records, _ = _run_failed_mall(tmp_path, monkeypatch)
    changed = [records[0].model_copy(update={"queryStr": "different title"}), *records[1:]]
    from app.services.title_match_checkpoint import TitleModelCheckpointError, load_title_model_checkpoint
    with pytest.raises(TitleModelCheckpointError, match="fingerprint mismatch"):
        load_title_model_checkpoint(tmp_path / "out_title_model_checkpoint", changed)


def test_checkpoint_fsync_failure_propagates_without_model_retry(tmp_path, monkeypatch):
    from app.services import title_match_checkpoint as checkpoint_module
    original = checkpoint_module.os.fsync
    sync_calls = []

    def sync(fd):
        sync_calls.append(fd)
        if len(sync_calls) == 3:
            raise OSError("checkpoint fsync failed")
        return original(fd)

    monkeypatch.setattr(checkpoint_module.os, "fsync", sync)
    output, records, calls = _run_failed_mall(tmp_path, monkeypatch, expected_error=OSError,
                                             error_match="checkpoint fsync failed")
    assert len(calls) == 2
    assert not output.exists()
    with pytest.raises(checkpoint_module.TitleModelCheckpointError, match="Incomplete"):
        checkpoint_module.load_title_model_checkpoint(tmp_path / "out_title_model_checkpoint", records)


def test_checkpoint_refuses_c_drive_before_any_creation():
    from app.services.title_match_checkpoint import TitleModelCheckpointError, reserve_title_model_checkpoint
    with pytest.raises(TitleModelCheckpointError, match="E drive"):
        reserve_title_model_checkpoint("C:/forbidden-title-checkpoint/out.xlsx")
