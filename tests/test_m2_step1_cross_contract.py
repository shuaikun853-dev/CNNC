# -*- coding: utf-8 -*-
"""M2 auth × STEP_1 cross contract (WP7).

Guards the integration contract that must hold on the fix branch **before** any
M2 merge/deploy: the deployed STEP_1 hotfix markers and the auth seam must
co-exist, and the 100 000-row snapshot policy must actually reach the adapter.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

B1_CAPTURE = "380ec48f5319ab35dda3fb7e6a2882b74c5e02a8"
PROD_HEAD = "49bcd0d36f23b6e73223cf78a5d525baf2f1b660"
M2_HARDENING = "2e18dd9c8912cea4c0a4ac3237f7940473f73098"


def _read(rel: str) -> str:
    return (PROJECT_ROOT / rel).read_text(encoding="utf-8")


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


# ---- topology facts (read-only; skipped when the shared refs are absent) ----

def test_m2_candidate_is_sibling_of_the_deployed_capture_not_its_descendant():
    if _git("rev-parse", "--verify", "fix/cnnc-new-portal-auth-hardening-20261207") is None:
        pytest.skip("M2 candidate ref not present in this checkout")
    base = _git("merge-base", B1_CAPTURE, "fix/cnnc-new-portal-auth-hardening-20261207")
    assert base == PROD_HEAD, (
        "M2 must share the prod HEAD as merge-base and must NOT contain the "
        f"deployed hotfix capture {B1_CAPTURE[:12]}; got merge-base {base}"
    )
    m2_head = _git("rev-parse", "fix/cnnc-new-portal-auth-hardening-20261207")
    assert m2_head == M2_HARDENING


# ---- STEP_1 hotfix markers must be present on the fix branch ---------------

def test_step1_hotfix_markers_present():
    runtime_source = _read("app/services/incremental_audit_runtime.py")
    adapter_source = _read("app/services/cnnc_saas_snapshot_adapter.py")
    workflow_source = _read("app/workflows/incremental_price_audit.py")
    finalize_source = _read("app/workflows/incremental_price_audit_finalize.py")
    store_source = _read("app/services/daily_audit_store.py")

    # 100k page-size policy + its wiring into build_default_dependencies.
    assert "MAX_SAAS_PAGE_SIZE = 100_000" in adapter_source
    assert "MAX_CUSTOMER_PAGE_SIZE = 100_000" in adapter_source
    assert "saas_page_size" in adapter_source
    assert "policy=SnapshotFetchPolicy(" in runtime_source
    assert "saas_page_size=MAX_SAAS_PAGE_SIZE" in runtime_source

    # 1,417-line deployed hotfix behaviour markers.
    assert "MODEL_DEADLINE_TOLERANCE_SECONDS" in workflow_source
    assert "_config_for_policy" in workflow_source
    assert "ModelSettleDeadlineExceeded" in workflow_source
    assert "matchingPolicy" in finalize_source
    assert "invalidate_stage_work" in store_source


def test_attributes_binary_policy_present_and_config_tracked():
    policy_source = _read("app/services/same_product_match_policy.py")
    assert 'BINARY_POLICY_VERSION = "attributes_binary_v1"' in policy_source
    config_path = PROJECT_ROOT / "config" / "same_product_match.json"
    assert config_path.is_file(), "attributes_binary_v1 config must ship with the fix branch"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["policy_version"] == "attributes_binary_v1"
    assert config["batch_size"] == 1
    # The loader hard-bounds the configured concurrency; the value itself may be
    # tuned only inside the frozen ceiling.
    from app.services.same_product_match_policy import MAX_CONCURRENCY

    assert 1 <= int(config["max_concurrency"]) <= MAX_CONCURRENCY


def test_auth_bridge_is_cycle_safe_and_consumed_by_runtime():
    auth_source = _read("scripts/cnnc_auth_core.py")
    runtime_source = _read("app/services/incremental_audit_runtime.py")

    # The provider API STEP_1 depends on exists...
    for symbol in ("def preflight_check", "def get_access_token", "def ensure_valid"):
        assert symbol in auth_source, f"auth provider contract missing {symbol}"
    # ...and the runtime consumes the preflight result explicitly (WP7).
    assert "auth-preflight:" in runtime_source
    assert "discover.auth_preflight_status" in runtime_source
    assert "CnncAuthUnavailable" in runtime_source

    # Cycle safety: auth core must not import app.services at module load time
    # (all such imports are lazy/inside functions, i.e. indented).
    for line in auth_source.splitlines():
        if line.lstrip().startswith("from app.services"):
            assert line.startswith((" ", "\t")), (
                "scripts/cnnc_auth_core.py must keep app.services imports lazy "
                f"to stay cycle-safe: {line!r}"
            )


# ---- the 100k policy must actually reach the adapter -----------------------

class _Headers:
    def get_content_charset(self):
        return "utf-8"


class _Response:
    headers = _Headers()

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Opener:
    def __init__(self, events):
        self.events = list(events)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        return _Response(self.events.pop(0))


def _config(url, body):
    return {
        "url": url,
        "method": "POST",
        "headers": [],
        "cookie": "",
        "data": json.dumps(body),
    }


def test_100k_snapshot_policy_reaches_adapter_and_requests():
    from app.services.cnnc_saas_snapshot_adapter import (
        MAX_CUSTOMER_PAGE_SIZE,
        MAX_SAAS_PAGE_SIZE,
        CnncSaasSnapshotAdapter,
        SnapshotFetchPolicy,
    )

    saas_config = _config(
        "https://saasportal.iio.com/improxy/saas/iio2/sameAudit/queryAll",
        {"tenantId": "188605", "commodityPoolId": "222"},
    )
    customer_config = _config(
        "https://one.cnncecp.com/emp/onecode/improxy/iio2/quasiStandardCommodityDocumentModel/query",
        {"sassCheckStatuss": ["0"]},
    )
    opener = _Opener([
        {"rspCode": "0000", "count": 1, "rows": [{"documentId": "SAAS-1"}]},
        {"rspCode": "0000", "count": 1, "rows": [{"documentId": "CUST-1"}]},
    ])
    adapter = CnncSaasSnapshotAdapter(
        saas_config,
        customer_config,
        opener=opener,
        monotonic=lambda: 0.0,
        sleep=lambda _seconds: None,
        policy=SnapshotFetchPolicy(
            saas_page_size=MAX_SAAS_PAGE_SIZE,
            customer_page_size=MAX_CUSTOMER_PAGE_SIZE,
        ),
    )

    adapter.fetch(max_elapsed_seconds=30)

    assert adapter.policy.saas_page_size == 100_000
    assert adapter.policy.customer_page_size == 100_000
    limits = [
        json.loads(request.data.decode("utf-8"))["limit"]
        for request in opener.requests
    ]
    assert limits and all(limit == 100_000 for limit in limits), limits
