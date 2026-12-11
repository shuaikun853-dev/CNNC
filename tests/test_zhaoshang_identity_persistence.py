"""WP4 RED-first tests: Zhaoshang batch result identity evidence persistence.

Contract under test:
* Every batch SQL result carries structured identity evidence (submitted
  identity, returned candidates, diff, verdict) without weakening matching.
* Identity conflicts persist submitted+returned+diff evidence, park the crawl
  row in ``MANUAL_REQUIRED`` with ``result_json`` NULL and never become a
  normal success price.
* Matched results persist returned_url / page_sku_id / page_goods_no as
  additive provenance columns.
* qstbg ``count=1`` vs plain detail stays fail-closed until the HTTP 302
  Location proof exists (strict xfail), while different goods_id and other
  unproven variants remain conflicts.
* lxwl returned-identity drift stays fail-closed (no lxwl URL/SKU rules).
* mymro/ofs submitted-code-authoritative exception is preserved.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import json
import sqlite3

import pytest

from app.services.batch_sql_result_adapter import (
    BatchResultEvidence,
    BatchResultStatus,
    BatchResultTarget,
    BatchSqlResultAdapter,
)
from app.services.daily_audit_store import DailyAuditStore
from app.workflows.incremental_price_audit import (
    TickBudget,
    TickConfig,
    TickDependencies,
    _harvest,
)


DATE = "2026-08-12"
JF = "mrwang-0000000000000001"


# --------------------------------------------------------------------------- #
# SQLite fake connection (same pattern as tests/test_batch_sql_result_adapter)
# --------------------------------------------------------------------------- #
class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params):
        self.connection.calls.append((sql, tuple(params)))
        response = self.connection.handler(sql, tuple(params))
        if isinstance(response, BaseException):
            raise response
        self.rows = response

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def cursor(self):
        return _Cursor(self)

    def rollback(self):
        pass

    def close(self):
        pass


class _Factory:
    def __init__(self, handler):
        self.handler = handler

    def __call__(self):
        return _Connection(self.handler)


def _row(execute_number=JF, **overrides):
    row = {
        "execute_number": execute_number,
        "price_goods_no": "sku-1",
        "price_sku_id": "sku-1",
        "goods_no": "sku-1",
        "sku_id": "sku-1",
        "title": "Exact title",
        "price": Decimal("12.30"),
        "comment": "8",
        "url": "https://example.test/product/1",
        "is_self": "1",
        "spu_id": "spu-1",
        "spu_name": "SPU one",
    }
    row.update(overrides)
    return row


def _target(
    execute_number=JF,
    *,
    sku="sku-1",
    url="https://example.test/product/1",
    task_status="02",
    purpose="price-audit",
):
    return BatchResultTarget(
        execute_number=execute_number,
        expected_sku=sku,
        expected_url=url,
        purpose=purpose,
        evidence=BatchResultEvidence(
            task_status=task_status,
            query_progress="COMPLETED" if task_status in {"02", "03"} else "RUNNING",
        ),
    )


def _fetch(mall, rows, target):
    return BatchSqlResultAdapter(_Factory(lambda _sql, _params: rows)).fetch_batch_results(
        mall, [target]
    )[0]


# --------------------------------------------------------------------------- #
# B1 — result-level identity evidence (never weakens matching)
# --------------------------------------------------------------------------- #
def test_identity_conflict_carries_submitted_returned_and_diff_evidence():
    result = _fetch(
        "jd",
        [
            _row(
                price_goods_no="OTHER",
                price_sku_id="OTHER",
                goods_no="OTHER",
                sku_id="OTHER",
                url="https://item.jd.com/other.html",
            )
        ],
        _target(sku="EXPECTED", url="https://item.jd.com/expected.html"),
    )

    assert result.status is BatchResultStatus.IDENTITY_CONFLICT
    evidence = result.identity_evidence
    assert evidence["schema"] == "batch-sql-identity-evidence-v1"
    assert evidence["verdict"] == "IDENTITY_CONFLICT"
    assert evidence["review_status"] == "MANUAL_REQUIRED"
    assert evidence["submitted"]["sku"] == "EXPECTED"
    assert evidence["submitted"]["url"] == "https://item.jd.com/expected.html"
    assert evidence["submitted"]["execute_number"] == JF
    assert evidence["returned_candidates"][0]["sku_id"] == "OTHER"
    assert evidence["returned_candidates"][0]["url"] == "https://item.jd.com/other.html"
    assert evidence["diff"]["sku_match"] is False
    assert evidence["diff"]["url_match"] is False
    assert set(evidence["diff"]["mismatch_fields"]) == {"sku", "url"}


def test_identity_diff_reports_only_the_mismatched_dimension():
    result = _fetch(
        "jd",
        [_row(url="https://example.test/product/different")],
        _target(),
    )

    assert result.status is BatchResultStatus.IDENTITY_CONFLICT
    evidence = result.identity_evidence
    assert evidence["diff"]["sku_match"] is True
    assert evidence["diff"]["url_match"] is False
    assert evidence["diff"]["mismatch_fields"] == ["url"]


def test_matched_result_records_exact_url_rule_and_returned_identity():
    result = _fetch("jd", [_row()], _target())

    assert result.status is BatchResultStatus.FOUND
    evidence = result.identity_evidence
    assert evidence["verdict"] == "MATCHED"
    assert evidence["review_status"] is None
    assert evidence["diff"]["sku_match"] is True
    assert evidence["diff"]["url_match"] is True
    assert evidence["diff"]["url_rule"] == "exact"
    assert evidence["diff"]["mismatch_fields"] == []
    assert evidence["returned_candidates"][0]["url"] == "https://example.test/product/1"


def test_proven_batch_url_rewrite_rule_is_recorded_in_identity_evidence():
    result = _fetch(
        "qstbg",
        [_row(url="https://www.qstbg.com/gd/initParameter.do?goods_id=619178&formid=form1#title_detail")],
        _target(url="https://www.qstbg.com/gd/detail.do?goods_id=619178&count=1"),
    )

    assert result.status is BatchResultStatus.FOUND
    evidence = result.identity_evidence
    assert evidence["diff"]["url_rule"] == "proven_batch_rewrite"
    assert evidence["diff"]["mismatch_fields"] == []


def test_duplicate_candidates_record_candidate_count_without_matching():
    result = _fetch("jd", [_row(), _row()], _target())

    assert result.status is BatchResultStatus.IDENTITY_CONFLICT
    evidence = result.identity_evidence
    assert evidence["diff"]["candidate_count"] == 2
    assert evidence["review_status"] == "MANUAL_REQUIRED"


# --------------------------------------------------------------------------- #
# B5 — additive crawl_work identity evidence columns + store writers
# --------------------------------------------------------------------------- #
IDENTITY_COLUMNS = {
    "returned_url",
    "page_sku_id",
    "page_goods_no",
    "identity_evidence_json",
    "identity_checked_at",
    "review_status",
}


def _store(tmp_path) -> DailyAuditStore:
    store = DailyAuditStore(tmp_path / "state.sqlite3")
    store.ensure_run(DATE)
    return store


def _token(store):
    return store.acquire_lease(DATE, "test", 300)


def _seed_job(store, token, *, index=1, state="SUBMITTED", crawls=()):
    job = store.prepare_remote_intent(
        token, f"job-{index}", f"task-{index}", f"payload-{index}", mall_key="mall-a"
    )
    store.claim_remote_submission(token, int(job["id"]))
    identity = f"mall-a|task-{index}|number-{index}"
    job = store.reconcile_remote_job(
        token, int(job["id"]), remote_identity=identity, state=state
    )
    rows = []
    for ordinal, spec in enumerate(crawls):
        crawl = store.ensure_crawl_work(
            token,
            "mall-a",
            spec.get("sku", f"sku-{index}-{ordinal}"),
            spec.get("url", f"https://shop.example/{index}/{ordinal}"),
            "legacy-v1",
            spec.get("fingerprint", f"fp-{index}-{ordinal}"),
            source_id=spec.get("source_id", f"doc-{index}-{ordinal}"),
        )
        store.link_crawl_work_to_remote_job(token, int(crawl["id"]), int(job["id"]))
        rows.append(crawl)
    return job, rows


def _crawl_columns(store) -> set[str]:
    with sqlite3.connect(store.path) as connection:
        return {row[1] for row in connection.execute("PRAGMA table_info(crawl_work)")}


def test_crawl_work_identity_evidence_columns_are_additive(tmp_path):
    store = _store(tmp_path)
    columns = _crawl_columns(store)
    assert IDENTITY_COLUMNS <= columns, sorted(IDENTITY_COLUMNS - columns)


def test_old_rows_and_old_schema_stay_readable_with_null_identity_columns(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    _job, (crawl,) = _seed_job(store, token, crawls=({"sku": "sku-1"},))
    row = store.get_crawl_work(int(crawl["id"]))
    store.release_lease(token)

    for column in IDENTITY_COLUMNS:
        assert column in row
        assert row[column] is None
    # Old columns are untouched and still returned exactly as before.
    assert row["state"] == "PENDING"
    assert row["exact_url"] == crawl["exact_url"]


MATCHED_EVIDENCE = {
    "schema": "batch-sql-identity-evidence-v1",
    "purpose": "price-audit",
    "submitted": {
        "mall": "jd",
        "execute_number": JF,
        "sku": "sku-1",
        "url": "https://example.test/product/1",
    },
    "returned_candidates": [
        {
            "execute_number": JF,
            "goods_no": "G-1",
            "sku_id": "sku-1-returned",
            "url": "https://example.test/product/1",
        }
    ],
    "diff": {
        "candidate_count": 1,
        "matched_count": 1,
        "sku_match": True,
        "url_match": True,
        "url_rule": "exact",
        "mismatch_fields": [],
    },
    "verdict": "MATCHED",
    "review_status": None,
}

CONFLICT_EVIDENCE = {
    "schema": "batch-sql-identity-evidence-v1",
    "purpose": "price-audit",
    "submitted": {
        "mall": "lxwl",
        "execute_number": JF,
        "sku": "39323",
        "url": "https://www.66123123.com//Goods/GoodsDetail?id=39323",
    },
    "returned_candidates": [
        {
            "execute_number": JF,
            "goods_no": "OTHER",
            "sku_id": "OTHER",
            "url": "https://www.66123123.com//Goods/GoodsDetail?id=99999",
        }
    ],
    "diff": {
        "candidate_count": 1,
        "matched_count": 0,
        "sku_match": False,
        "url_match": False,
        "url_rule": "none",
        "mismatch_fields": ["sku", "url"],
    },
    "verdict": "IDENTITY_CONFLICT",
    "review_status": "MANUAL_REQUIRED",
}


def test_complete_crawl_work_persists_identity_evidence_columns(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    _job, (crawl,) = _seed_job(store, token, crawls=({"sku": "sku-1"},))
    store.complete_crawl_work(
        token,
        int(crawl["id"]),
        {"page_price_status": "OK", "page_price_value": "9.90", "page_price_source": "batch_sql:jd"},
        identity_evidence=MATCHED_EVIDENCE,
    )
    row = store.get_crawl_work(int(crawl["id"]))
    store.release_lease(token)

    assert row["state"] == "SUCCESS"
    assert row["returned_url"] == "https://example.test/product/1"
    assert row["page_sku_id"] == "sku-1-returned"
    assert row["page_goods_no"] == "G-1"
    assert row["review_status"] is None
    assert row["identity_checked_at"]
    assert json.loads(row["identity_evidence_json"])["verdict"] == "MATCHED"


def test_mark_partial_exact_crawl_manual_persists_conflict_evidence(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    job, (crawl,) = _seed_job(store, token, crawls=({"sku": "sku-1"},))
    store.mark_remote_manual(token, int(job["id"]), "exact SQL result identity matched 0 of 1 candidate rows")
    row = store.mark_partial_exact_crawl_manual(
        token,
        int(crawl["id"]),
        remote_job_id=int(job["id"]),
        remote_identity=str(job["remote_identity"]),
        error="exact SQL result identity matched 0 of 1 candidate rows",
        identity_evidence=CONFLICT_EVIDENCE,
    )
    store.release_lease(token)

    assert row["state"] == "MANUAL_REQUIRED"
    assert row["result_json"] is None
    assert row["review_status"] == "MANUAL_REQUIRED"
    assert row["returned_url"] == "https://www.66123123.com//Goods/GoodsDetail?id=99999"
    assert row["page_sku_id"] == "OTHER"
    assert json.loads(row["identity_evidence_json"])["diff"]["mismatch_fields"] == ["sku", "url"]


# --------------------------------------------------------------------------- #
# B1/B4 — harvest consumes the evidence map: success provenance + conflict
# --------------------------------------------------------------------------- #
def _config():
    return TickConfig(
        business_date=DATE,
        runtime_budget_seconds=60,
        heavy_work_reserve_seconds=10,
        lease_ttl_seconds=90,
        harvest_batch_size=6,
    )


def _run_harvest(store, token, harvest, *, counters=None):
    budget = TickBudget(0.0, 600.0, 30.0, lambda: 0.0)
    counters = counters or {"crawl_harvested": 0, "late_remote_ignored": 0}
    deps = TickDependencies(discover=lambda timeout: None, harvest=harvest)
    _harvest(store, token, deps, budget, counters, _config())
    return counters


def test_harvest_persists_identity_evidence_for_success_and_conflict(tmp_path):
    store = _store(tmp_path)
    token = _token(store)
    job, (matched, conflicted) = _seed_job(
        store,
        token,
        crawls=(
            {"sku": "sku-ok", "url": "https://shop.example/ok"},
            {"sku": "sku-bad", "url": "https://shop.example/bad"},
        ),
    )
    identity = str(job["remote_identity"])
    matched_result = {
        "page_price_status": "OK",
        "page_price_value": "9.90",
        "page_price_source": "batch_sql:jd",
    }

    def harvest(jobs, timeout):
        return {
            int(job["id"]): {
                "remote_identity": identity,
                "state": "COMPLETED",
                "crawl_results": {
                    str(matched["id"]): matched_result,
                    str(conflicted["id"]): {
                        "manual": True,
                        "error": "exact SQL result identity matched 0 of 1 candidate rows",
                    },
                },
                "identity_evidence": {
                    str(matched["id"]): {
                        **MATCHED_EVIDENCE,
                        "submitted": {
                            "mall": "mall-a",
                            "execute_number": JF,
                            "sku": "sku-ok",
                            "url": "https://shop.example/ok",
                        },
                    },
                    str(conflicted["id"]): CONFLICT_EVIDENCE,
                },
            }
        }

    _run_harvest(store, token, harvest)
    ok_row = store.get_crawl_work(int(matched["id"]))
    manual_row = store.get_crawl_work(int(conflicted["id"]))
    store.release_lease(token)

    assert ok_row["state"] == "SUCCESS"
    assert json.loads(ok_row["result_json"]) == matched_result
    assert ok_row["returned_url"] == "https://example.test/product/1"
    assert ok_row["page_sku_id"] == "sku-1-returned"
    assert ok_row["review_status"] is None

    assert manual_row["state"] == "MANUAL_REQUIRED"
    assert manual_row["result_json"] is None
    assert manual_row["review_status"] == "MANUAL_REQUIRED"
    assert json.loads(manual_row["identity_evidence_json"])["verdict"] == "IDENTITY_CONFLICT"
    assert manual_row["identity_evidence_json"] != ok_row["identity_evidence_json"]


# --------------------------------------------------------------------------- #
# B2 — qstbg count=1 stays fail-closed until the 302 Location proof
# --------------------------------------------------------------------------- #
@pytest.mark.xfail(
    strict=True,
    reason="requires HTTP 302 Location proof (U2): count=1 must map to the canonical detail page before equivalence is safe",
)
def test_qstbg_count1_plain_detail_equivalence_is_blocked_pending_302_proof():
    result = _fetch(
        "qstbg",
        [_row(url="https://www.qstbg.com/gd/detail.do?goods_id=619178")],
        _target(url="https://www.qstbg.com/gd/detail.do?goods_id=619178&count=1"),
    )
    assert result.status is BatchResultStatus.FOUND


def test_qstbg_count1_different_goods_id_stays_conflict():
    result = _fetch(
        "qstbg",
        [_row(url="https://www.qstbg.com/gd/detail.do?goods_id=619179")],
        _target(url="https://www.qstbg.com/gd/detail.do?goods_id=619178&count=1"),
    )
    assert result.status is BatchResultStatus.IDENTITY_CONFLICT
    assert result.identity_evidence["diff"]["url_rule"] == "none"


def test_qstbg_count2_is_not_a_proven_cache_buster_variant():
    result = _fetch(
        "qstbg",
        [_row(url="https://www.qstbg.com/gd/detail.do?goods_id=619178&count=2")],
        _target(url="https://www.qstbg.com/gd/detail.do?goods_id=619178"),
    )
    assert result.status is BatchResultStatus.IDENTITY_CONFLICT


# --------------------------------------------------------------------------- #
# B3 — lxwl returned identity drift stays fail-closed, only evidenced
# --------------------------------------------------------------------------- #
def test_lxwl_returned_url_drift_stays_fail_closed_with_diff_evidence():
    submitted = "https://www.66123123.com//Goods/GoodsDetail?id=39323"
    result = _fetch(
        "lxwl",
        [
            _row(
                price_goods_no="39323",
                price_sku_id="39323",
                goods_no="39323",
                sku_id="39323",
                url="https://www.66123123.com//Goods/GoodsDetail?id=99999",
            )
        ],
        _target(sku="39323", url=submitted),
    )
    assert result.status is BatchResultStatus.IDENTITY_CONFLICT
    evidence = result.identity_evidence
    assert evidence["diff"]["sku_match"] is True
    assert evidence["diff"]["url_match"] is False
    assert evidence["diff"]["mismatch_fields"] == ["url"]
    assert evidence["diff"]["url_rule"] == "none"


def test_lxwl_returned_sku_drift_stays_fail_closed_with_diff_evidence():
    submitted = "https://www.66123123.com//Goods/GoodsDetail?id=39323"
    result = _fetch(
        "lxwl",
        [
            _row(
                price_goods_no="99999",
                price_sku_id="99999",
                goods_no="99999",
                sku_id="99999",
                url=submitted,
            )
        ],
        _target(sku="39323", url=submitted),
    )
    assert result.status is BatchResultStatus.IDENTITY_CONFLICT
    evidence = result.identity_evidence
    assert evidence["diff"]["sku_match"] is False
    assert evidence["diff"]["url_match"] is True
    assert evidence["diff"]["mismatch_fields"] == ["sku"]


# --------------------------------------------------------------------------- #
# B7 — mymro/ofs submitted-code-authoritative exception must be preserved
# --------------------------------------------------------------------------- #
def test_mymro_submitted_code_authoritative_changed_result_identity_stays_found():
    result = _fetch(
        "mymro",
        [
            _row(
                price_goods_no="result-B",
                price_sku_id="result-B",
                goods_no="result-B",
                sku_id="result-B",
                url="https://www.mymro.cn/u-resultC.html",
            )
        ],
        _target(sku="submitted-A", url="https://www.mymro.cn/u-98S6010.html"),
    )
    assert result.status is BatchResultStatus.FOUND
    evidence = result.identity_evidence
    assert evidence["verdict"] == "MATCHED"
    assert evidence["diff"]["identity_rule"] == "submitted_code_authoritative"
    assert evidence["submitted"]["url"] == "https://www.mymro.cn/u-98S6010.html"
    assert evidence["returned_candidates"][0]["sku_id"] == "result-B"
