"""Contract tests for the STEP-1 ``attributes_binary_v1`` matching policy.

These tests are the executable form of 方案 §2/§3/§4/§5: the frozen short
prompt, the strict two-label response protocol, the fail-closed switch and
effective date, the durable per-run contract pin, and the bounded run
parameters.  Every test is offline: no real model call, no network, no writes
outside pytest's tmp_path.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import same_product_match_policy as policy_module
from app.services.customer_match_attributes import group_customer_attributes
from app.services.same_product_match_policy import (
    BINARY_POLICY_VERSION,
    BINARY_PROMPT_HASH,
    BINARY_RESPONSE_PROTOCOL_VERSION,
    LEGACY_POLICY,
    SameProductContractDriftError,
    SameProductPolicyError,
    build_binary_prompt_text,
    load_same_product_policy,
    model_input_fingerprint,
    pin_same_product_contract,
    resolve_run_policy,
)
from app.services.title_match_model_adapter import (
    BINARY_PROMPT_VERSION,
    ModelConfigurationError,
    ModelResponseContractError,
    TitleMatchModelRequest,
    build_binary_prompt,
    parse_binary_result,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ATTRS = [
    {"propName": "品牌", "propValue": "砂威"},
    {"propName": "名称", "propValue": "砂轮切割片"},
    {"propName": "型号", "propValue": "41-WA/F300R8BF"},
    {"propName": "包装规格", "propValue": "1片/片"},
    {"propName": "销售单位", "propValue": "片"},
    {"propName": "附件", "propValue": "不含"},
]
QUERY = "砂威 砂轮切割片 41-WA/F300R8BF 1片/片 销售单位：片"
SKU = "砂威SAWA 砂轮切割片 T41-400 400*3.2*32mm (单位:片)"


def _write_config(tmp_path: Path, **overrides) -> Path:
    document = {
        "schema_version": 1,
        "enabled": True,
        "policy_version": BINARY_POLICY_VERSION,
        "effective_business_date": "2026-11-24",
        "request_timeout_seconds": 180,
        "max_concurrency": 4,
        "batch_size": 1,
        "max_attempts": 3,
        "max_elapsed_seconds": 300,
        "highlight_not_same": True,
        "not_same_fill_color": "FFEB9C",
        "highlight_scope": "cell",
    }
    document.update(overrides)
    for key, value in list(document.items()):
        if value is _DROP:
            document.pop(key)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "same_product_match.json").write_text(
        json.dumps(document, ensure_ascii=False), encoding="utf-8"
    )
    return tmp_path


class _DROP:
    """Sentinel that removes a key from the generated config."""


class _FakeStore:
    """Minimal store surface used by pin_same_product_contract."""

    def __init__(self, run: dict | None = None) -> None:
        self.run = dict(run) if run else None
        self.writes: list[dict] = []

    def get_run(self, business_date: str):  # noqa: ARG002 - fake surface
        return self.run

    def update_daily_metrics(self, token, metrics):  # noqa: ARG002 - fake surface
        self.writes.append(dict(metrics))
        base = json.loads(str((self.run or {}).get("metrics_json") or "{}"))
        base.update(metrics)
        self.run = dict(self.run or {})
        self.run["metrics_json"] = json.dumps(base, ensure_ascii=False)
        return self.run


TOKEN = SimpleNamespace(business_date="2026-11-24", run_id=1, owner="test", generation=1)


# ---------------------------------------------------------------------------
# Frozen prompt (方案 §3)
# ---------------------------------------------------------------------------
def test_frozen_instruction_hash_is_the_recorded_one() -> None:
    assert policy_module.BINARY_INSTRUCTION_SHA256 == "83b24afa7da24e620d5fdb8d8a9b032348d9bf5d683bfb3faca07f371deef6ab"
    assert policy_module._sha256(policy_module._BINARY_INSTRUCTION) == policy_module.BINARY_INSTRUCTION_SHA256


def test_prompt_is_instruction_newline_compact_json() -> None:
    prompt = build_binary_prompt(
        TitleMatchModelRequest(query_str=QUERY, sku_name=SKU, customer_attributes=ATTRS)
    )
    assert prompt.startswith(policy_module._BINARY_INSTRUCTION + "\n")
    body = prompt.split("\n", 1)[1]
    payload = json.loads(body)
    assert list(payload) == ["中核商品", "商城商品"]
    assert payload["中核商品"]["标题"] == QUERY
    assert payload["商城商品"]["标题"] == SKU
    groups = group_customer_attributes(ATTRS)
    # 技术身份 -> 包装与销售配置 -> 技术规格: packaging evidence is presented early.
    assert list(payload["中核商品"]["属性"]) == ["技术身份", "包装与销售配置", "技术规格"]
    assert payload["中核商品"]["属性"]["技术身份"] == groups["技术身份"]
    assert payload["中核商品"]["属性"]["包装与销售配置"] == groups["包装与销售配置"]
    assert payload["中核商品"]["属性"]["技术规格"] == groups["技术规格"]
    # Compact separators, no spaces after ':' or ','.
    assert '": ' not in body and '", "' not in body


def test_prompt_excludes_legacy_rules_and_upstream_fields() -> None:
    prompt = build_binary_prompt(
        TitleMatchModelRequest(
            query_str=QUERY,
            sku_name=SKU,
            model_audit_result="1",
            is_match="1",
            customer_attributes=ATTRS,
        )
    )
    for forbidden in (
        "MANUAL_REVIEW",
        "match_result",
        "confidence",
        "brand_match",
        "query_str=",
        "sku_name=",
        "你是中核 SaaS 同款审批预审助手",
        "query_str",
        "sku_name",
    ):
        assert forbidden not in prompt
    # Upstream match flags are recorded on the request but never sent.
    assert '"1"' not in prompt


def test_attribute_groups_follow_exact_name_rules() -> None:
    groups = group_customer_attributes(ATTRS)
    assert [item["propName"] for item in groups["技术身份"]] == ["品牌", "名称", "型号"]
    assert [item["propName"] for item in groups["包装与销售配置"]] == ["包装规格", "销售单位"]
    assert [item["propName"] for item in groups["技术规格"]] == []
    assert all(item["propName"] != "附件" for group in groups.values() for item in group)


# ---------------------------------------------------------------------------
# Strict two-label response protocol (方案 §3)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("label,expected", [("是同款", "SAME"), ("不是同款", "NOT_SAME")])
def test_binary_contract(label: str, expected: str) -> None:
    result = parse_binary_result({"是否同款": label, "原因": "测试依据"})
    assert result.match_result == expected


@pytest.mark.parametrize(
    "data",
    [
        {"是否同款": "无法确认", "原因": "缺信息"},
        {"是否同款": "是同款"},
        {},
        {"是否同款": "不是同款", "原因": ""},
        {"是否同款": "是", "原因": "旧标签"},
        {"是否同款": "SAME", "原因": "英文标签"},
        {"原因": "缺标签"},
        {"是否同款": None, "原因": "空标签"},
        {"是否同款": "是同款", "原因": "   "},
        {"是否同款": "是同款", "原因": 3},
    ],
)
def test_invalid_response_is_technical_error(data: dict) -> None:
    with pytest.raises(ModelResponseContractError):
        parse_binary_result(data)


def test_binary_result_does_not_fabricate_confidence() -> None:
    result = parse_binary_result({"是否同款": "是同款", "原因": "品牌型号一致"})
    assert result.confidence == 0.0
    assert result.model_match == "unknown"
    assert result.reason == "品牌型号一致"
    assert result.brand_match is None and result.spec_match is None


def test_provider_noise_keys_are_ignored() -> None:
    result = parse_binary_result(
        {"是否同款": "不是同款", "原因": "型号冲突", "confidence": 0.99, "extra": [1]}
    )
    assert result.match_result == "NOT_SAME"
    assert result.confidence == 0.0


# ---------------------------------------------------------------------------
# Switch, effective date, bounds (方案 §4/§5.1)
# ---------------------------------------------------------------------------
def test_missing_config_is_legacy(tmp_path: Path) -> None:
    policy = load_same_product_policy(tmp_path, "2026-11-24")
    assert policy.is_legacy and policy.contract_hash == "legacy"
    assert not policy.selected


def test_disabled_never_selects(tmp_path: Path) -> None:
    root = _write_config(tmp_path, enabled=False)
    policy = load_same_product_policy(root, "2026-12-31")
    assert policy.policy_version == BINARY_POLICY_VERSION  # config is valid and understood
    assert not policy.selected  # but the switch is off
    assert policy.is_legacy  # every downstream decision is the historic path


def test_effective_date_selects_only_from_that_day(tmp_path: Path) -> None:
    root = _write_config(tmp_path)
    before = load_same_product_policy(root, "2026-11-23")
    on_day = load_same_product_policy(root, "2026-11-24")
    after = load_same_product_policy(root, "2026-11-25")
    assert not before.selected and before.is_legacy
    assert on_day.selected and after.selected
    assert on_day.is_binary and on_day.effective_business_date == "2026-11-24"


@pytest.mark.parametrize(
    "overrides",
    [
        {"effective_business_date": None},
        {"effective_business_date": "2026-11-31"},
        {"effective_business_date": "24/11/2026"},
        {"effective_business_date": 20261124},
        {"request_timeout_seconds": 181},
        {"request_timeout_seconds": 0},
        {"request_timeout_seconds": "180"},
        {"max_concurrency": 257},
        {"max_concurrency": 0},
        {"batch_size": 10},
        {"max_attempts": 4},
        {"max_elapsed_seconds": 301},
        {"schema_version": 2},
        {"enabled": "true"},
        {"policy_version": "attributes_binary_v2"},
        {"not_same_fill_color": "FFFF00"},
        {"not_same_fill_color": "FFC7CE"},
        {"not_same_fill_color": "yellow"},
        {"highlight_scope": "column"},
        {"highlight_not_same": "yes"},
    ],
)
def test_invalid_config_raises_instead_of_silently_legacy(tmp_path: Path, overrides: dict) -> None:
    root = _write_config(tmp_path, **overrides)
    with pytest.raises(SameProductPolicyError):
        load_same_product_policy(root, "2026-11-24")


def test_bounds_are_the_frozen_ceiling(tmp_path: Path) -> None:
    root = _write_config(tmp_path)
    policy = load_same_product_policy(root, "2026-11-24")
    assert policy.request_timeout_seconds == 180
    assert policy.max_concurrency == 4
    assert policy.batch_size == 1
    assert policy.max_attempts == 3
    assert policy.max_elapsed_seconds == 300


def test_contract_hash_covers_policy_model_prompt_protocol_and_attributes() -> None:
    policy = load_same_product_policy(REPO_ROOT, "2026-11-24").with_model("doubao-seed-2-0-mini-260428")
    assert policy.contract_hash == policy.with_model("doubao-seed-2-0-mini-260428").contract_hash
    assert policy.contract_hash != policy.with_model("another-model").contract_hash
    # Tuning values are explicitly not part of the business contract.
    assert policy.contract_hash == policy_module.replace(policy, request_timeout_seconds=60).contract_hash
    contract = policy.as_contract()
    assert contract["prompt_hash"] == BINARY_PROMPT_HASH
    assert contract["response_protocol"] == BINARY_RESPONSE_PROTOCOL_VERSION


# ---------------------------------------------------------------------------
# Durable pin and selection order (方案 §5.1)
# ---------------------------------------------------------------------------
def test_pin_writes_contract_and_is_idempotent(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    store = _FakeStore()
    first = pin_same_product_contract(store, TOKEN, policy, created_in_this_invocation=True)
    second = pin_same_product_contract(store, TOKEN, policy, created_in_this_invocation=True)
    assert first == second
    assert first["contract_hash"] == policy.contract_hash
    assert len(store.writes) == 1
    assert json.loads(store.run["metrics_json"])["matching_contract"]["model_name"] == "m"


def test_pin_refuses_a_different_contract(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    store = _FakeStore()
    pin_same_product_contract(store, TOKEN, policy, created_in_this_invocation=True)
    other = load_same_product_policy(
        _write_config(tmp_path / "other", not_same_fill_color="FFD966"), "2026-11-24"
    ).with_model("m")
    # A presentation-only change does not move the contract.
    assert other.contract_hash == policy.contract_hash
    drifted = policy.with_model("different-model")
    with pytest.raises(SameProductContractDriftError):
        pin_same_product_contract(store, TOKEN, drifted, created_in_this_invocation=True)


def test_pin_requires_creating_invocation_for_binary(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    store = _FakeStore(run={"metrics_json": "{}"})
    with pytest.raises(SameProductContractDriftError):
        pin_same_product_contract(store, TOKEN, policy, created_in_this_invocation=False)


def test_pin_requires_a_model_identifier(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24")
    store = _FakeStore()
    with pytest.raises(SameProductPolicyError):
        pin_same_product_contract(store, TOKEN, policy, created_in_this_invocation=True)


def test_existing_unpinned_run_stays_legacy(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24")
    run = {"metrics_json": "{}", "state": "ACTIVE"}
    assert resolve_run_policy(policy, run, created_in_this_invocation=False).is_legacy
    # Even when the caller claims it created the run, an existing row wins.
    assert resolve_run_policy(policy, run, created_in_this_invocation=True).is_legacy


def test_new_run_selects_the_date_policy(tmp_path: Path) -> None:
    root = _write_config(tmp_path)
    on_day = load_same_product_policy(root, "2026-11-24")
    early = load_same_product_policy(root, "2026-11-23")
    assert resolve_run_policy(on_day, None, created_in_this_invocation=True).is_binary
    assert resolve_run_policy(early, None, created_in_this_invocation=True).is_legacy
    assert resolve_run_policy(on_day, None, created_in_this_invocation=False).is_legacy


def test_pinned_contract_wins_over_the_current_switch(tmp_path: Path) -> None:
    root = _write_config(tmp_path)
    policy = load_same_product_policy(root, "2026-11-24").with_model("m")
    pinned = {"policy_version": BINARY_POLICY_VERSION, "contract_hash": policy.contract_hash, "model_name": "m"}
    run = {"metrics_json": json.dumps({"matching_contract": pinned})}
    resolved = resolve_run_policy(policy, run, created_in_this_invocation=False)
    assert resolved.is_binary and resolved.contract_hash == policy.contract_hash
    legacy_pin = {"policy_version": "legacy", "contract_hash": "legacy", "model_name": ""}
    resolved_legacy = resolve_run_policy(
        policy, {"metrics_json": json.dumps({"matching_contract": legacy_pin})}, created_in_this_invocation=False
    )
    assert resolved_legacy.is_legacy


def test_pinned_contract_drift_fails_closed(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    pinned = {"policy_version": BINARY_POLICY_VERSION, "contract_hash": "sha256:stale", "model_name": "m"}
    with pytest.raises(SameProductContractDriftError):
        resolve_run_policy(policy, {"metrics_json": json.dumps({"matching_contract": pinned})}, created_in_this_invocation=False)


def test_unknown_pinned_version_fails_closed(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    pinned = {"policy_version": "attributes_binary_v9", "contract_hash": "x", "model_name": "m"}
    with pytest.raises(SameProductPolicyError):
        resolve_run_policy(policy, {"metrics_json": json.dumps({"matching_contract": pinned})}, created_in_this_invocation=False)


# ---------------------------------------------------------------------------
# Adapter behaviour under the new policy
# ---------------------------------------------------------------------------
def test_request_defaults_to_legacy() -> None:
    assert TitleMatchModelRequest(query_str="a", sku_name="b").policy_version == "legacy"
    assert not TitleMatchModelRequest(query_str="a", sku_name="b").uses_binary_policy


def test_binary_call_raises_without_model_configuration(monkeypatch) -> None:
    from app.services.title_match_model_adapter import call_title_match_model

    monkeypatch.delenv("TITLE_MATCH_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("TITLE_MATCH_MODEL_BASE_URL", raising=False)
    with pytest.raises(ModelConfigurationError):
        call_title_match_model(
            TitleMatchModelRequest(query_str="a", sku_name="b", policy_version=BINARY_POLICY_VERSION)
        )


def _binary_response(label: str, reason: str = "依据") -> str:
    content = json.dumps({"是否同款": label, "原因": reason}, ensure_ascii=False)
    return json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False)


def test_binary_call_bypasses_legacy_post_validation(monkeypatch) -> None:
    """The new policy must never run the hard-rule veto / substitute guard."""
    from app.services import title_match_model_adapter as adapter

    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://example.invalid/v1/chat/completions")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "test-model")
    monkeypatch.setattr(adapter, "_post_model_payload", lambda payload, timeout_seconds=None: _binary_response("是同款"))

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("legacy post-validation must not run for attributes_binary_v1")

    monkeypatch.setattr(adapter, "_apply_shared_post_validation", _forbidden)
    monkeypatch.setattr(adapter, "_parse_model_response", _forbidden)
    result = adapter.call_title_match_model(
        TitleMatchModelRequest(
            query_str="砂威 砂轮切割片",
            sku_name="砂威 替代款 砂轮切割片",  # would trip the legacy substitute guard
            customer_attributes=ATTRS,
            policy_version=BINARY_POLICY_VERSION,
        )
    )
    assert result.match_result == "SAME"
    assert result.reason == "依据"


def test_binary_invalid_response_raises_instead_of_not_same(monkeypatch) -> None:
    from app.services import title_match_model_adapter as adapter

    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://example.invalid/v1/chat/completions")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "test-model")
    monkeypatch.setenv("TITLE_MATCH_MODEL_RETRY_SLEEP", "0.001")
    monkeypatch.setattr(
        adapter, "_post_model_payload", lambda payload, timeout_seconds=None: _binary_response("无法确认", "缺信息")
    )
    with pytest.raises(adapter.ModelCallRetryExhaustedError):
        adapter.call_title_match_model(
            TitleMatchModelRequest(query_str="a", sku_name="b", policy_version=BINARY_POLICY_VERSION)
        )


def test_binary_batch_sends_one_candidate_per_request(monkeypatch) -> None:
    from app.services import title_match_model_adapter as adapter

    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://example.invalid/v1/chat/completions")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "test-model")
    payloads: list[dict] = []
    labels = iter(["是同款", "不是同款"])

    def _post(payload, timeout_seconds=None):
        payloads.append(payload)
        return _binary_response(next(labels))

    monkeypatch.setattr(adapter, "_post_model_payload", _post)
    results = adapter.call_title_match_model_batch(
        [
            TitleMatchModelRequest(query_str="q1", sku_name="s1", customer_attributes=ATTRS, policy_version=BINARY_POLICY_VERSION),
            TitleMatchModelRequest(query_str="q2", sku_name="s2", customer_attributes=ATTRS, policy_version=BINARY_POLICY_VERSION),
        ]
    )
    assert [payload["messages"].__len__() for payload in payloads] == [1, 1]
    assert len(payloads) == 2
    assert results[0].match_result == "SAME" and results[1].match_result == "NOT_SAME"
    for payload in payloads:
        body = payload["messages"][0]["content"]
        assert body.count('"商城商品"') == 1
        assert payload["temperature"] == 0
        assert payload["response_format"] == {"type": "json_object"}


def test_mixed_batch_is_rejected() -> None:
    from app.services.title_match_model_adapter import call_title_match_model_batch

    with pytest.raises(ValueError):
        call_title_match_model_batch(
            [
                TitleMatchModelRequest(query_str="a", sku_name="b"),
                TitleMatchModelRequest(query_str="c", sku_name="d", policy_version=BINARY_POLICY_VERSION),
            ]
        )


def test_binary_timeout_is_bounded_by_the_180_second_ceiling() -> None:
    from app.services import title_match_model_adapter as adapter

    assert adapter._binary_timeout_seconds(None, 10_000) == 180
    assert adapter._binary_timeout_seconds(600, 10_000) == 180
    assert adapter._binary_timeout_seconds(90, 10_000) == 90
    assert adapter._binary_timeout_seconds(180, 12) == 12


# ---------------------------------------------------------------------------
# Orchestration markers (方案 §5.2)
# ---------------------------------------------------------------------------
def test_model_input_fingerprint_binds_contract_model_and_attributes(tmp_path: Path) -> None:
    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    base = model_input_fingerprint(policy, "m", QUERY, SKU, ATTRS)
    assert base == model_input_fingerprint(policy, "m", QUERY, SKU, ATTRS)
    assert base != model_input_fingerprint(policy, "other", QUERY, SKU, ATTRS)
    assert base != model_input_fingerprint(policy, "m", QUERY + "2", SKU, ATTRS)
    assert base != model_input_fingerprint(policy, "m", QUERY, SKU + "2", ATTRS)
    assert base != model_input_fingerprint(policy, "m", QUERY, SKU, [{"propName": "型号", "propValue": "X"}])
    # Attribute array order is not part of the identity.
    reordered = [ATTRS[1], ATTRS[0], *ATTRS[2:]]
    assert base == model_input_fingerprint(policy, "m", QUERY, SKU, reordered)


def test_legacy_policy_gets_no_highlight_and_no_markers() -> None:
    assert LEGACY_POLICY.not_same_highlight is None
    from app.workflows.incremental_price_audit import TickConfig, _config_for_policy

    config = TickConfig(business_date="2026-11-23", matching_policy=load_same_product_policy(REPO_ROOT, "2026-11-24"))
    effective = _config_for_policy(config, LEGACY_POLICY)
    assert effective.matching_policy.is_legacy
    assert effective.model_timeout_seconds == config.model_timeout_seconds
    assert effective.model_batch_size == config.model_batch_size


def test_binary_policy_overrides_only_model_run_parameters(tmp_path: Path) -> None:
    from app.workflows.incremental_price_audit import TickConfig, _config_for_policy

    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    config = TickConfig(business_date="2026-11-24", external_timeout_seconds=60, model_batch_size=10, model_max_concurrency=12)
    effective = _config_for_policy(config, policy)
    assert effective.model_batch_size == 1
    assert effective.model_max_concurrency == 4
    assert effective.model_max_attempts == 3
    assert effective.model_max_elapsed_seconds == 300
    assert effective.model_timeout_seconds == 180
    assert effective.model_prompt_version == BINARY_PROMPT_VERSION
    # Detail / Zhaoshang waits are untouched.
    assert effective.external_timeout_seconds == 60
    assert effective.matching_policy.contract_hash == policy.contract_hash


def test_binary_config_takes_the_model_from_the_runtime_when_unbound(tmp_path: Path) -> None:
    from app.workflows.incremental_price_audit import TickConfig, _config_for_policy

    unbound = load_same_product_policy(_write_config(tmp_path), "2026-11-24")
    assert unbound.model_name == ""
    effective = _config_for_policy(TickConfig(business_date="2026-11-24", model_name="runtime-model"), unbound)
    assert effective.matching_policy.model_name == "runtime-model"
    assert effective.model_name == "runtime-model"


def test_orchestration_markers_are_computed_from_the_sent_row(tmp_path: Path) -> None:
    from app.workflows.incremental_price_audit import TickConfig, _config_for_policy, _model_result_markers

    policy = load_same_product_policy(_write_config(tmp_path), "2026-11-24").with_model("m")
    config = _config_for_policy(TickConfig(business_date="2026-11-24", model_name="m"), policy)
    row = {"queryStr": QUERY, "skuName": SKU, "customerAttributes": ATTRS}
    markers = _model_result_markers(config, row)
    assert markers["_matching_contract_hash"] == policy.contract_hash
    assert markers["_model_input_fingerprint"] == model_input_fingerprint(policy, "m", QUERY, SKU, ATTRS)
    assert _model_result_markers(TickConfig(business_date="2026-11-24"), row) == {}

def test_existing_production_batch_can_retune_concurrency_within_hard_ceiling(tmp_path):
    """WP2: the pinned contract stays authoritative, but operational tuning may
    only move INSIDE the code hard ceiling.  A config value above the ceiling is
    an invalid configuration and must fail loudly instead of silently bypassing
    the ceiling (the old behaviour raised concurrency to 256)."""
    import pytest

    from app.services.same_product_match_policy import SameProductPolicyError
    from app.workflows.incremental_price_audit import TickConfig, _config_for_policy

    day = "2026-12-04"
    current = load_same_product_policy(_write_config(tmp_path / "current"), day).with_model("m")
    tuned = load_same_product_policy(
        _write_config(tmp_path / "tuned", max_concurrency=8), day
    ).with_model("m")
    pinned = {"metrics_json": json.dumps({policy_module.CONTRACT_METRIC_KEY: current.as_contract()})}
    effective = resolve_run_policy(tuned, pinned, created_in_this_invocation=False)
    runtime = _config_for_policy(TickConfig(business_date=day, model_name="m"), effective)

    assert runtime.model_max_concurrency == 8
    assert runtime.matching_policy.contract_hash == current.contract_hash
    assert runtime.model_batch_size == 1

    with pytest.raises(SameProductPolicyError):
        load_same_product_policy(
            _write_config(tmp_path / "over_ceiling", max_concurrency=257), day
        )
