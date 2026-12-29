"""Current-batch model evidence; reading never invokes or resumes a model."""

import hashlib
import json
import os
from pathlib import Path

from app.schemas.workflow import SaasSameProductApprovalItem
from app.services.title_match_calibration import CALIBRATED_MODEL, build_calibrated_payload
from app.services.title_match_model_adapter import (
    BINARY_PROMPT_VERSION,
    BINARY_SCHEMA_VERSION,
    TITLE_MATCH_PROMPT_VERSION,
    TITLE_MATCH_SCHEMA_VERSION,
    TitleMatchModelRequest,
    TitleMatchModelResult,
    _binary_model_payload,
    _parse_binary_response,
    _parse_calibrated_response,
)
from app.services.same_product_match_policy import BINARY_POLICY_VERSION
from app.workflows.work_01_saas_approval_json_audit import (
    _model_evidence_required,
    _title_model_cache_key,
)


class TitleModelCheckpointError(RuntimeError):
    """Incomplete, mismatched, or damaged current-batch evidence."""


def _e_path(path):
    resolved = Path(path).resolve()
    if resolved.drive.upper() != "E:":
        raise TitleModelCheckpointError("Title model checkpoint must remain on E drive")
    return resolved


def reserve_title_model_checkpoint(output_xlsx):
    """Claim a fresh batch before any model or remote-task work can start."""
    output = _e_path(output_xlsx)
    path = _e_path(output.parent / f"{output.stem}_title_model_checkpoint")
    path.mkdir(parents=True, exist_ok=False)
    return path


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _sha(value):
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise TitleModelCheckpointError("Duplicate checkpoint JSON key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise TitleModelCheckpointError("Nonfinite checkpoint JSON value")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid_constant)


def _checkpoint_records(records):
    by_key = {}
    for record in records:
        if _model_evidence_required(record):
            by_key.setdefault(_title_model_cache_key(record), record)
    return by_key


def _manifest(path, records, *, model=None):
    binary = any(record.matchingPolicy == BINARY_POLICY_VERSION for record in records)
    if binary and not all(record.matchingPolicy == BINARY_POLICY_VERSION for record in records):
        raise TitleModelCheckpointError("Mixed strategies are invalid in a file checkpoint")
    keys = sorted(_checkpoint_records(records))
    model_name = model or os.environ.get("TITLE_MATCH_MODEL_NAME", "").strip() or CALIBRATED_MODEL
    return {
        "format_version": 2 if binary else 1,
        "checkpoint_path": str(path),
        "model": model_name if binary else CALIBRATED_MODEL,
        "policy_version": BINARY_PROMPT_VERSION if binary else TITLE_MATCH_PROMPT_VERSION,
        "schema_version": BINARY_SCHEMA_VERSION if binary else TITLE_MATCH_SCHEMA_VERSION,
        "input_sha256": _sha([record.model_dump(mode="json") for record in records]),
        "record_count": len(records),
        "keys": [list(key) for key in keys],
    }


def _verified_checkpoint_result(key, value, record, manifest):
    if manifest["format_version"] == 1:
        return _verified_result(key, value)
    result = TitleMatchModelResult.model_validate(value)
    req = TitleMatchModelRequest(
        query_str=record.queryStr,
        sku_name=record.skuName,
        customer_attributes=record.customerAttributes,
        policy_version=BINARY_POLICY_VERSION,
    )
    payload = _binary_model_payload(req, manifest["model"])
    request_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()
    if not result.raw_response or result.request_sha256 != request_sha:
        raise TitleModelCheckpointError("Missing or mismatched binary checkpoint request evidence")
    parsed = _parse_binary_response(result.raw_response)
    if result != parsed.model_copy(update={"request_sha256": request_sha}):
        raise TitleModelCheckpointError("Binary checkpoint result differs from its raw model response")
    return result


def _verified_result(key, value):
    result = TitleMatchModelResult.model_validate(value)
    if result.calibration_version != TITLE_MATCH_PROMPT_VERSION or not result.raw_response:
        raise TitleModelCheckpointError("Missing current-policy raw model evidence")
    payload = build_calibrated_payload(key[0], key[1])
    actual_request_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()
    if result.request_sha256 != actual_request_sha:
        raise TitleModelCheckpointError("Checkpoint request fingerprint mismatch")
    wire = _parse_calibrated_response(result.raw_response, TitleMatchModelRequest(query_str=key[0], sku_name=key[1]))
    for field in ("match_result", "reason", "conflicts", "missing_fields", "quantity_note"):
        if getattr(result, field) != wire[field]:
            raise TitleModelCheckpointError("Checkpoint result differs from its raw model response")
    if result.risk_points != ([wire["quantity_note"]] if wire["quantity_note"] else []):
        raise TitleModelCheckpointError("Checkpoint packaging risk differs from its raw model response")
    return result


class TitleModelCheckpoint:
    def __init__(self, path, records, *, reserved=False):
        self.path = _e_path(path)
        self.manifest = _manifest(self.path, records)
        self.records_by_key = _checkpoint_records(records)
        self.completed = set()
        if reserved:
            if not self.path.is_dir():
                raise TitleModelCheckpointError("Missing title model checkpoint reservation")
        else:
            self.path.mkdir(parents=True, exist_ok=False)
        with _e_path(self.path / "inputs.json").open("xb") as stream:
            stream.write(_json_bytes([record.model_dump(mode="json") for record in records]))
            stream.flush()
            os.fsync(stream.fileno())
        manifest_path = _e_path(self.path / "manifest.json")
        with manifest_path.open("xb") as stream:
            stream.write(_json_bytes(self.manifest))
            stream.flush()
            os.fsync(stream.fileno())
        with _e_path(self.path / "results.jsonl").open("xb"):
            pass

    def record(self, key, result):
        key = tuple(key)
        if key not in self.records_by_key or key in self.completed:
            raise TitleModelCheckpointError("Unexpected or duplicate checkpoint result")
        verified = _verified_checkpoint_result(key, result, self.records_by_key[key], self.manifest)
        entry = {"key": list(key), "result": verified.model_dump(mode="json")}
        entry["sha256"] = _sha(entry)
        line = _json_bytes(entry) + b"\n"
        # The workflow invokes this in the collecting thread, never its workers.
        with _e_path(self.path / "results.jsonl").open("ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        self.completed.add(key)


def load_title_model_checkpoint(path, records=None):
    """Require complete current-input evidence, without any model or business call."""
    path = _e_path(path)
    try:
        saved = _strict_json(_e_path(path / "manifest.json").read_text(encoding="utf-8"))
        inputs = _strict_json(_e_path(path / "inputs.json").read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or not isinstance(inputs, list) or saved.get("input_sha256") != _sha(inputs):
            raise TitleModelCheckpointError("Checkpoint frozen input fingerprint mismatch")
        frozen_records = [SaasSameProductApprovalItem.model_validate(record) for record in inputs]
        expected_records = frozen_records if records is None else records
        expected = _manifest(path, expected_records, model=saved.get("model"))
        records_by_key = _checkpoint_records(expected_records)
        if saved != expected:
            raise TitleModelCheckpointError("Checkpoint batch, input, or policy fingerprint mismatch")
        raw = _e_path(path / "results.jsonl").read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise TitleModelCheckpointError("Truncated checkpoint result")
        results = {}
        expected_keys = {tuple(key) for key in expected["keys"]}
        for line in raw.splitlines():
            entry = _strict_json(line.decode("utf-8"))
            if not isinstance(entry, dict) or set(entry) != {"key", "result", "sha256"}:
                raise TitleModelCheckpointError("Malformed checkpoint entry")
            checksum = entry.pop("sha256")
            if checksum != _sha(entry):
                raise TitleModelCheckpointError("Damaged checkpoint result")
            key_value = entry["key"]
            if not isinstance(key_value, list) or any(not isinstance(value, str) for value in key_value):
                raise TitleModelCheckpointError("Malformed checkpoint input key")
            key = tuple(key_value)
            if key not in expected_keys or key in results:
                raise TitleModelCheckpointError("Unexpected or duplicate checkpoint result")
            results[key] = _verified_checkpoint_result(key, entry["result"], records_by_key[key], expected)
        if set(results) != expected_keys:
            raise TitleModelCheckpointError("Incomplete title model checkpoint")
        return results
    except TitleModelCheckpointError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise TitleModelCheckpointError("Unreadable or invalid title model checkpoint") from exc
