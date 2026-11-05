"""SaaS customer cohort coverage: exact documentId cardinality, no invented stages."""
from __future__ import annotations

import pytest

from app.services.customer_saas_coverage import classify_customer_coverage


def test_all_22_with_links_and_no_saas_monitor_rows_are_visible():
    customer = [{"documentId": f"D{i}", "referenceLink": "https://reference.test/link"}
                for i in range(22)]
    result = classify_customer_coverage(customer, [])
    assert result == {
        "cohort_customer_count": 22, "customer_with_reference_link": 22,
        "monitor_matched": 0, "monitor_missing": 22,
        "monitor_collecting": 0, "monitor_collected": 0,
        "monitor_other": 0,
    }


def test_exact_match_and_no_double_count():
    customer = [{"documentId": f"D{i}", "referenceLink": "x"} for i in range(3)]
    monitors = [
        {"commodityId": "D0", "isSync": "1"},
        {"commodityId": "D1", "isSync": "2"},
    ]
    result = classify_customer_coverage(customer, monitors)
    assert result["cohort_customer_count"] == 3
    assert result["monitor_matched"] == 2
    assert result["monitor_missing"] == 1
    assert result["monitor_collected"] == 1
    assert result["monitor_collecting"] == 1
    assert sum(result[k] for k in ("monitor_missing", "monitor_collecting",
                                    "monitor_collected", "monitor_other")) == 3


@pytest.mark.parametrize("customer,monitors", [
    ([{"documentId": "D1"}, {"documentId": "D1"}], []),
    ([{"documentId": ""}], []),
    ([{"documentId": "D1"}], [{"commodityId": "NOT_REQUESTED"}]),
    ([{"documentId": "D1"}], [{"commodityId": "D1"}, {"commodityId": "D1"}]),
])
def test_ambiguous_evidence_fails_instead_of_faking_zero(customer, monitors):
    with pytest.raises(ValueError):
        classify_customer_coverage(customer, monitors)


def test_dashboard_coverage_api_rejects_unknown_scope_and_uses_live_cohort(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app import dashboard_api

    seen = []
    def fake_coverage(date, today):
        seen.append((date, today))
        return {
            "status": "ok",
            "cohort_customer_count": 22,
            "monitor_matched": 0,
            "monitor_missing": 22,
        }
    monkeypatch.setattr(dashboard_api, "get_customer_saas_coverage", fake_coverage)
    with TestClient(app) as client:
        r = client.get("/dashboard/api/customer-saas-coverage?date=2026-10-23")
        assert r.status_code == 200
        assert r.json()["monitor_missing"] == 22
        assert seen[0][0] == "2026-10-23"
        assert client.get("/dashboard/api/customer-saas-coverage?tenant_id=999").status_code == 400
        assert client.get("/dashboard/api/customer-saas-coverage?date=2026-02-31").status_code == 400


def test_coverage_read_error_never_returns_fake_zero(monkeypatch):
    from app.services import customer_saas_coverage as coverage

    monkeypatch.setattr(coverage, "_LAST", None)
    def broken():
        raise ConnectionError("private endpoint unavailable")
    monkeypatch.setattr(coverage, "_read_live", broken)
    result = coverage.get_customer_saas_coverage("2026-10-23", "2026-10-23")
    assert result["status"] == "unavailable"
    assert result["cohort_customer_count"] is None
    assert "private endpoint unavailable" not in str(result)
