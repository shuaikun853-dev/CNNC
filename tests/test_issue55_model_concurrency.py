"""Issue #55 RED tests: model concurrency ceiling + REAL parallel measurement.

Run from the worktree with PYTHONPATH set to the worktree root.
These tests are expected to FAIL on HEAD a4eb8c7 because the code hard
ceiling is 12 and the provider quota knob does not exist.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

WT = str(Path(__file__).resolve().parents[1])
if WT not in sys.path:
    sys.path.insert(0, WT)


# ---------------------------------------------------------------------------
# Part 1: the ceiling itself
# ---------------------------------------------------------------------------

def test_hard_ceiling_is_256_candidate_max():
    from app.services.same_product_match_policy import MAX_CONCURRENCY

    assert MAX_CONCURRENCY == 256


def test_policy_accepts_256_and_rejects_257():
    from app.services.same_product_match_policy import (
        BINARY_POLICY_VERSION,
        SameProductPolicy,
        SameProductPolicyError,
    )

    policy = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        selected=True,
        max_concurrency=256,
        model_name="offline-model",
    )
    assert policy.max_concurrency == 256

    with pytest.raises(SameProductPolicyError):
        SameProductPolicy(
            policy_version=BINARY_POLICY_VERSION,
            selected=True,
            max_concurrency=257,
            model_name="offline-model",
        )


def test_runtime_env_accepts_256():
    from app.services import incremental_audit_runtime as runtime

    assert runtime._runtime_model_max_concurrency_from({"TITLE_MATCH_MODEL_MAX_CONCURRENCY": "256"}) == 256


def test_runtime_env_rejects_257():
    from app.services import incremental_audit_runtime as runtime
    from app.services.incremental_audit_runtime import RuntimeConfigurationError

    with pytest.raises(RuntimeConfigurationError):
        runtime._runtime_model_max_concurrency_from({"TITLE_MATCH_MODEL_MAX_CONCURRENCY": "257"})


def test_provider_quota_clamps_effective_concurrency():
    from app.services.model_execution_gate import resolve_concurrency

    assert resolve_concurrency(256, provider_quota=32) == 32
    assert resolve_concurrency(256, provider_quota=None) == 256
    assert resolve_concurrency(256, provider_quota=999) == 256
    assert resolve_concurrency(8, provider_quota=32) == 8
    assert resolve_concurrency(0, provider_quota=None) == 1


def test_contract_hash_unchanged_by_concurrency():
    from app.services.same_product_match_policy import (
        BINARY_POLICY_VERSION,
        SameProductPolicy,
    )

    a = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION, selected=True, max_concurrency=4,
        model_name="m",
    )
    b = SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION, selected=True, max_concurrency=256,
        model_name="m",
    )
    assert a.contract_hash == b.contract_hash


# ---------------------------------------------------------------------------
# Part 2: REAL parallel measurement against a fake provider
# ---------------------------------------------------------------------------

class _FakeProvider:
    """Local HTTP double that records true concurrent in-flight requests."""

    def __init__(self, latency_seconds: float) -> None:
        self.latency = latency_seconds
        self.lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                with outer.lock:
                    outer.inflight += 1
                    outer.calls += 1
                    outer.max_inflight = max(outer.max_inflight, outer.inflight)
                try:
                    time.sleep(outer.latency)
                    body = json.dumps(
                        {"choices": [{"message": {"content": json.dumps(
                            {"是否同款": "是同款", "原因": "ok"}, ensure_ascii=False
                        )}}]},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    with outer.lock:
                        outer.inflight -= 1

            def log_message(self, *args):  # silence
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d/v1/chat/completions" % self.server.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _drive(concurrency: int, calls: int, latency: float, tmp_path: Path):
    from app.services.model_execution_gate import model_scope
    from app.services.title_match_model_adapter import (
        TitleMatchModelRequest,
        call_title_match_model_batch,
    )

    def one(i: int):
        req = TitleMatchModelRequest(
            query_str="中核商品%d" % i,
            sku_name="互联网标题%d" % i,
            policy_version="attributes_binary_v1",
        )
        with model_scope(
            source="issue55-red",
            business_date="2026-12-10",
            batch_key="b%d" % i,
            row_count=1,
            run_dir=tmp_path,
            model_name="fake",
        ):
            return call_title_match_model_batch([req], timeout_seconds=30.0)

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        outcomes = list(pool.map(one, range(calls)))
    elapsed = time.monotonic() - started
    return outcomes, elapsed


def test_gate_admits_exactly_the_configured_concurrency(tmp_path, monkeypatch):
    """The admission gate itself must not cap below the resolved limit."""
    from app.services import model_execution_gate as gate_mod

    # Keep the admission/audit side effects inside the test's tmp dir: an
    # unscoped call resolves its runtime root from CNNC_MODEL_RUNTIME_ROOT.
    monkeypatch.setenv("CNNC_MODEL_RUNTIME_ROOT", str(tmp_path / "runtime-root"))
    # An ambient Provider quota would cap the shared pool below the configured
    # 32 and make this admission test fail for an unrelated reason.
    monkeypatch.delenv("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("CNNC_MODEL_GATE_ROOT", raising=False)
    concurrency = 32
    gate_mod.reset_gate_for_tests()
    gate = gate_mod.get_gate()
    assert gate.configure(limit=concurrency) == concurrency

    lock = threading.Lock()
    state = {"now": 0, "peak": 0}
    barrier = threading.Barrier(concurrency, timeout=30)

    def hold(_index: int) -> None:
        ticket = gate.begin_call(timeout=30.0)
        try:
            barrier.wait()
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.10)
            with lock:
                state["now"] -= 1
        finally:
            gate.end_call(ticket, outcome="ok", http_status=200)

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(hold, range(concurrency)))

    assert state["peak"] == concurrency


def test_real_parallel_inflight_scales_past_the_old_12_ceiling(tmp_path, monkeypatch):
    latency = 0.20
    concurrency = 32
    calls = 96
    with _FakeProvider(latency) as provider:
        monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key-not-real")
        monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", provider.base_url)
        monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "fake-model")
        monkeypatch.setenv("TITLE_MATCH_MODEL_TIMEOUT", "30")
        monkeypatch.delenv("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", raising=False)
        monkeypatch.delenv("CNNC_MODEL_RUNTIME_ROOT", raising=False)
        monkeypatch.delenv("CNNC_MODEL_GATE_ROOT", raising=False)
        from app.services import model_execution_gate as gate_mod

        gate_mod.reset_gate_for_tests()
        assert gate_mod.get_gate().configure(limit=concurrency) == concurrency
        outcomes, elapsed = _drive(concurrency, calls, latency, tmp_path)
        observed = provider.max_inflight

    assert all(outcome[0].match_result == "SAME" for outcome in outcomes)
    # Real threads must actually be concurrent at the provider.  The end-to-end
    # path also claims/settles per row, so peak trails the configured bound; the
    # requirement is that it is far above the retired 12 ceiling and that the
    # run beats the ideal serial time.
    assert observed > 12, "provider observed only %d concurrent" % observed
    assert observed >= 20, "provider observed only %d concurrent" % observed
    assert elapsed < calls * latency / 2, "elapsed %.2fs is not parallel" % elapsed


# ---------------------------------------------------------------------------
# Part 3: the startup log must report the bound the binary tick really uses.
#
# `TITLE_MATCH_MODEL_MAX_CONCURRENCY` (process env / data/model.env) only seeds
# the initial TickConfig.  For the production binary policy `_config_for_policy`
# replaces it with the policy bound (config/same_product_match.json, 256).  The
# one-line `model_config_effective` log used to print only the pre-policy tuning, so a
# production tree that really ran at 256 could be read as "effective 12".
# ---------------------------------------------------------------------------

BUSINESS_DATE = "2026-12-11"
MODEL_NAME = "offline-model"


def _binary_policy(max_concurrency: int = 256):
    from app.services.same_product_match_policy import (
        BINARY_POLICY_VERSION,
        SameProductPolicy,
    )

    return SameProductPolicy(
        policy_version=BINARY_POLICY_VERSION,
        selected=True,
        max_concurrency=max_concurrency,
        model_name=MODEL_NAME,
    )


def _effective_payload(monkeypatch, *, tuning, policy):
    from app.services import incremental_audit_runtime as runtime

    monkeypatch.setattr(
        runtime, "_read_model_runtime_tuning", lambda path=None: dict(tuning)
    )
    monkeypatch.setattr(runtime, "_runtime_model_batch_size", lambda path=None: 1)
    monkeypatch.delenv("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", raising=False)
    try:
        return runtime._resolve_effective_model_config(
            day=BUSINESS_DATE, policy=policy, invocation="scheduler"
        )
    finally:
        os.environ.pop("TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY", None)


def test_startup_log_reports_binary_policy_bound_not_legacy_tuning(monkeypatch):
    payload = _effective_payload(
        monkeypatch,
        tuning={"TITLE_MATCH_MODEL_MAX_CONCURRENCY": "12"},
        policy=_binary_policy(256),
    )
    # effective_concurrency is what the tick really uses, not the pre-policy tuning.
    assert payload["effective_concurrency"] == 256
    assert payload["tuning_concurrency"] == 12
    assert payload["policy_max_concurrency"] == 256
    assert "binary_policy_overrides_tuning" in payload["concurrency_notes"]


def test_startup_log_reports_provider_quota_clamped_binary_bound(monkeypatch):
    payload = _effective_payload(
        monkeypatch,
        tuning={
            "TITLE_MATCH_MODEL_MAX_CONCURRENCY": "256",
            "TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY": "2",
        },
        policy=_binary_policy(256),
    )
    assert payload["effective_concurrency"] == 2
    assert payload["tuning_concurrency"] == 2
    assert payload["provider_quota"] == 2
    assert "binary_policy_overrides_tuning" not in payload["concurrency_notes"]


def test_legacy_policy_keeps_the_startup_bound(monkeypatch):
    from app.services.same_product_match_policy import LEGACY_POLICY

    payload = _effective_payload(
        monkeypatch,
        tuning={"TITLE_MATCH_MODEL_MAX_CONCURRENCY": "12"},
        policy=LEGACY_POLICY,
    )
    assert payload["effective_concurrency"] == 12
    assert payload["policy_max_concurrency"] is None
    assert payload["concurrency_notes"] == []


def test_tuning_below_hard_ceiling_without_provider_quota_is_flagged(monkeypatch):
    payload = _effective_payload(
        monkeypatch,
        tuning={"TITLE_MATCH_MODEL_MAX_CONCURRENCY": "12"},
        policy=_binary_policy(256),
    )
    assert (
        "tuning_below_hard_ceiling_without_provider_quota"
        in payload["concurrency_notes"]
    )


def test_tick_config_seed_stays_legacy_while_the_log_reports_the_real_bound(
    monkeypatch,
):
    """The log fix must not raise a LEGACY tick's historical concurrency."""
    from app.services import incremental_audit_runtime as runtime

    payload = _effective_payload(
        monkeypatch,
        tuning={"TITLE_MATCH_MODEL_MAX_CONCURRENCY": "12"},
        policy=_binary_policy(256),
    )
    assert payload["effective_concurrency"] == 256
    assert runtime._tick_config_tuning_concurrency(payload) == 12


def test_tick_config_seed_falls_back_to_effective_for_legacy_payloads():
    from app.services import incremental_audit_runtime as runtime

    assert (
        runtime._tick_config_tuning_concurrency({"effective_concurrency": 256})
        == 256
    )
