"""WP6 operator missing-price exception: structural + coverage validation.

Production code never auto-generates/approves an exception; these tests pin the
fail-closed loader/coverage contract and the CLI authorisation handoff.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.services.completion_integrity import (
    MissingPriceExceptionError,
    load_missing_price_exception,
    missing_price_records_sha256,
    record_id_for,
    validate_exception_coverage,
)

DATE = "2026-12-09"


def _records(count: int = 2):
    return [
        {
            "record_id": f"doc-{index}|sku-{index}|https://shop.example/{index}",
            "document_id": f"doc-{index}",
            "sku_id": f"sku-{index}",
            "ext_url": f"https://shop.example/{index}",
            "reason_code": "PREWARM_FAILED_LINK",
        }
        for index in range(count)
    ]


def _document(records=None, **overrides):
    records = list(records if records is not None else _records())
    document = {
        "schema_version": 1,
        "kind": "MISSING_PRICE_EXCEPTION",
        "approved_by": "业务审批-张三",
        "approved_at": "2026-12-09T21:00:00+08:00",
        "reason": "补采失败链接造成的缺价,业务批准以例外发布",
        "frozen_snapshot_id": 29,
        "business_date": DATE,
        "max_missing_price_rows": len(records),
        "records": records,
        "manifest_sha256": missing_price_records_sha256(records),
    }
    document.update(overrides)
    return document


def _write(tmp_path: Path, document) -> Path:
    path = tmp_path / "missing_price_exception.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def test_valid_exception_loads_and_exposes_digest(tmp_path):
    path = _write(tmp_path, _document())
    exception = load_missing_price_exception(
        path,
        expected_sha256=missing_price_records_sha256(_records()),
        expected_count=2,
    )
    assert exception.approved_by == "业务审批-张三"
    assert exception.record_ids() == {
        f"doc-{index}|sku-{index}|https://shop.example/{index}" for index in range(2)
    }
    digest = exception.digest()
    assert digest["record_count"] == 2
    assert digest["id"].startswith("sha256:")


def test_loader_rejects_missing_approval_fields(tmp_path):
    for field in ("approved_by", "approved_at", "reason"):
        document = _document(**{field: ""})
        with pytest.raises(MissingPriceExceptionError) as excinfo:
            load_missing_price_exception(_write(tmp_path, document))
        assert excinfo.value.reason_code == "STALE_EXCEPTION"


def test_loader_rejects_digest_mismatch_and_count_mismatch(tmp_path):
    document = _document()
    document["manifest_sha256"] = "0" * 64
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        load_missing_price_exception(_write(tmp_path, document))
    assert excinfo.value.reason_code == "STALE_EXCEPTION"

    path = _write(tmp_path, _document())
    with pytest.raises(MissingPriceExceptionError):
        load_missing_price_exception(path, expected_sha256="1" * 64)
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        load_missing_price_exception(path, expected_count=3)
    assert excinfo.value.reason_code == "EXCEPTION_COVERAGE_MISMATCH"


def test_loader_rejects_declared_count_and_duplicate_records(tmp_path):
    document = _document(max_missing_price_rows=3)
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        load_missing_price_exception(_write(tmp_path, document))
    assert excinfo.value.reason_code == "EXCEPTION_COVERAGE_MISMATCH"

    duplicated = _records() + [_records()[0]]
    document = _document(records=duplicated)
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        load_missing_price_exception(_write(tmp_path, document))
    assert excinfo.value.reason_code == "EXCEPTION_COVERAGE_MISMATCH"


def test_loader_rejects_c_drive_and_unreadable_files(tmp_path):
    path = _write(tmp_path, _document())
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        load_missing_price_exception(Path("C:/temp/exception.json"))
    assert excinfo.value.reason_code == "STALE_EXCEPTION"
    missing = tmp_path / "does-not-exist.json"
    with pytest.raises(MissingPriceExceptionError):
        load_missing_price_exception(missing)


def test_coverage_requires_exact_bidirectional_set(tmp_path):
    exception = load_missing_price_exception(_write(tmp_path, _document()))
    expected = exception.record_ids()
    validate_exception_coverage(
        exception, missing_record_ids=expected, frozen_snapshot_id=29
    )
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        validate_exception_coverage(
            exception,
            missing_record_ids=list(expected)[:-1],
            frozen_snapshot_id=29,
        )
    assert excinfo.value.reason_code == "EXCEPTION_COVERAGE_MISMATCH"
    extra = list(expected) + ["other|sku|https://shop.example/other"]
    with pytest.raises(MissingPriceExceptionError):
        validate_exception_coverage(
            exception, missing_record_ids=extra, frozen_snapshot_id=29
        )


def test_loader_rejects_relative_unc_and_c_drive_paths(tmp_path):
    """Spec §4.4 locality: exception must be a local absolute file.

    Relative paths resolve against an unrelated CWD and UNC paths are network
    reads; both are rejected before any file access.
    """
    for candidate in (
        Path("exception.json"),
        Path("\\\\server\\share\\exception.json"),
        Path("C:/temp/exception.json"),
        Path("C:\\temp\\exception.json"),
    ):
        with pytest.raises(MissingPriceExceptionError) as excinfo:
            load_missing_price_exception(candidate)
        assert excinfo.value.reason_code == "STALE_EXCEPTION"


def test_coverage_is_multiset_aware_and_rejects_duplicate_missing_identity(tmp_path):
    """Coverage counts rows, not just sets.

    Two missing rows that share a business identity cannot be approved by one
    unique exception record (the legitimate-duplicate-row boundary), and an
    exception can never cover fewer or more rows than the projection produced.
    """
    exception = load_missing_price_exception(_write(tmp_path, _document()))
    expected = sorted(exception.record_ids())
    # Exact multiset passes.
    validate_exception_coverage(
        exception, missing_record_ids=expected, frozen_snapshot_id=29
    )
    # One missing row uncovered (count direction) still fails.
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        validate_exception_coverage(
            exception,
            missing_record_ids=expected + [expected[0]],
            frozen_snapshot_id=29,
        )
    assert excinfo.value.reason_code == "EXCEPTION_COVERAGE_MISMATCH"
    # A duplicated missing identity cannot be covered by unique records.
    duplicate_document = _document(records=[_records()[0]])
    duplicate_document["max_missing_price_rows"] = 1
    duplicate_document["manifest_sha256"] = missing_price_records_sha256(
        duplicate_document["records"]
    )
    single = load_missing_price_exception(_write(tmp_path, duplicate_document))
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        validate_exception_coverage(
            single,
            missing_record_ids=[_records()[0]["record_id"]] * 2,
            frozen_snapshot_id=29,
        )
    assert excinfo.value.reason_code == "EXCEPTION_COVERAGE_MISMATCH"
    assert "duplicate missing-price row identity" in str(excinfo.value)


def test_coverage_rejects_stale_snapshot(tmp_path):
    exception = load_missing_price_exception(_write(tmp_path, _document()))
    with pytest.raises(MissingPriceExceptionError) as excinfo:
        validate_exception_coverage(
            exception,
            missing_record_ids=exception.record_ids(),
            frozen_snapshot_id=30,
        )
    assert excinfo.value.reason_code == "STALE_EXCEPTION"


def test_record_identity_supports_failed_links_without_sku():
    assert record_id_for("doc", "sku", "https://x") == "doc|sku|https://x"
    assert record_id_for("doc", "", "https://x") == "doc||https://x"
    assert record_id_for("", "sku", "https://x") == ""
    assert record_id_for("doc", "", "") == ""


def test_cli_force_finalize_rejects_stale_exception_sha(tmp_path, capsys):
    from scripts.incremental_price_audit import main
    from tests.test_incremental_price_audit_force_finalize import (
        DATE as BATCH_DATE,
        _exception_for_missing,
        _seed_force,
        _settle_no_result,
    )

    store, _snapshot, crawls = _seed_force(tmp_path)
    _settle_no_result(store, tmp_path, crawls)
    exception = _exception_for_missing(store)
    path = _write(tmp_path, exception.as_dict())
    code = main([
        "force-finalize",
        "--business-date", BATCH_DATE,
        "--runtime-root", str(tmp_path / "runtime"),
        "--missing-price-exception", str(path),
        "--expected-exception-sha256", "0" * 64,
    ])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_type"] == "STALE_EXCEPTION"
    assert payload["state"] == "BLOCKED"
    assert store.get_run(BATCH_DATE)["state"] != "FINALIZED"
