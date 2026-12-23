"""Historical contracts for the private legacy hard-rule path.

The calibrated production adapter never applies these vetoes. Retaining
their tests preserves old behavior for historical diagnostics, not a
second judge for the current production result.
"""

from __future__ import annotations

import json

import pytest

from app.services.title_match_hard_rules import (
    evaluate_binary_contract_guard,
    evaluate_same_hard_rules,
)
from app.services.title_match_model_adapter import (
    TitleMatchModelRequest,
    _legacy_call_title_match_model as call_title_match_model,
    _legacy_call_title_match_model_batch as call_title_match_model_batch,
)


# ---------------------------------------------------------------------------
# R1 — model-code single-sided / conflicting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # 惠普 AR-EP65 硒鼓 原装
        ("惠普 AR-EP65 硒鼓 原装", "惠普 EP-25 硒鼓 原装"),
        # Explicit model present, candidate title never expresses it.
        ("世达 SATA 91403 两用批头", "世达 螺丝刀两用批头组套"),
        # Capacity explicitly on one side only.
        ("爱国者 U盘 128G 黑色", "爱国者 U盘 黑色"),
        ("得力 订书机 DS-320 中号", "得力 订书机 大号"),
        # Prefix collisions: a longer *different* model code that merely
        # contains the query's code as a substring is NOT the same model.
        ("球阀 DN20 黄铜", "球阀 DN200 黄铜"),
        ("得力 订书机 DS-320", "得力 订书机 DS-3200"),
        ("硒鼓 EP65 适配", "硒鼓 EP650 适配"),
        ("世达 批头 91403", "世达 批头 914030"),
        # A letter prefix is NOT brand evidence on its own: different
        # two-letter prefixes are different products, and an unknown fused
        # prefix is unverifiable.  Only the explicitly validated series
        # prefixes (SATA, BIZHUB) may ever be shed.
        ("AB-12345 型号测试", "CD-12345 型号测试"),
        ("HP-12345 打印机", "EP-12345 打印机"),
        ("球阀 DN20 黄铜", "球阀 ABDN20 黄铜"),
        ("世达 批头 91403", "世达 批头 XX91403"),
        ("硒鼓 EP65", "硒鼓 ADEP65"),
        # Stripping a storage suffix must never delete the capacity: TB may
        # flex to T, but G50-2TB is NOT G50-2/G502 and ABC128GB is NOT ABC128.
        ("闪迪 G50-2TB 移动固态硬盘", "闪迪 G50-2 移动固态硬盘"),
        ("闪迪 G50-2TB 移动固态硬盘", "闪迪 G502 移动固态硬盘"),
        ("ABC128GB 打印纸", "ABC128 打印纸"),
    ],
    ids=(
        "ar-ep65-vs-ep25",
        "model-missing",
        "capacity-missing",
        "another-model-missing",
        "dn20-vs-dn200",
        "ds320-vs-ds3200",
        "ep65-vs-ep650",
        "91403-vs-914030",
        "ab12345-vs-cd12345",
        "hp12345-vs-ep12345",
        "dn20-vs-abdn20",
        "91403-vs-xx91403",
        "ep65-vs-adep65",
        "g50-2tb-vs-g50-2",
        "g50-2tb-vs-g502",
        "abc128gb-vs-abc128",
    ),
)
def test_model_code_single_side_or_conflict_vetoes_same(query_str, sku_name):
    reason = evaluate_same_hard_rules(query_str, sku_name)
    assert reason is not None and reason.startswith("R1:"), reason


@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # Brand prefix / connector variants are equivalent spellings.
        ("世达 SATA-91403 批头", "世达 91403 两用批头"),
        ("世达 91403 批头", "SATA 世达91403批头"),
        # Storage suffix equivalence.
        ("闪迪 G50-2TB 移动固态硬盘", "闪迪 G50-2T 移动固态硬盘"),
        ("移动硬盘 1TB USB3.0", "移动硬盘 1T USB3.0"),
        # Metric unit equivalence: 500mm = 50cm = 0.5m.
        ("钢直尺 500mm 不锈钢", "钢板尺 50cm 不锈钢"),
        ("钢直尺 500mm 不锈钢", "钢直尺 0.5m 不锈钢"),
        # Spec ranges are not model codes: the measurement strip keeps
        # range tails out of the token extractor even with separators.
        ("钢直尺 100-150mm 不锈钢", "钢直尺 100-150毫米 不锈钢"),
        # Pure-letter words (sensor/marketing names) never anchor a veto.
        ("罗技 G502 HERO 有线鼠标", "罗技 G502 有线鼠标"),
        # Same code, different case and separators.
        ("KONICA MINOLTA bizhub 225i 复印机", "柯尼卡美能达 bizhub225i 复印机"),
        # Short codes (A4, 4K) are too weak to veto.
        ("复印纸 A4 70g 500张/包", "复印纸 A4 70g 每包500张"),
    ],
    ids=(
        "brand-prefix-equiv",
        "brand-prefix-equiv-reverse",
        "storage-tb-t-equiv",
        "tb-t-equiv",
        "mm-cm-equiv",
        "mm-m-equiv",
        "spec-range-mm",
        "pure-letter-not-strong",
        "case-separator-equiv",
        "short-code-weak",
    ),
)
def test_equivalent_model_spellings_do_not_veto(query_str, sku_name):
    assert evaluate_same_hard_rules(query_str, sku_name) is None


# ---------------------------------------------------------------------------
# R3 P1-A — separator-only model spelling is an equivalence, not a conflict
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # A space is a model-internal connector just like -/_//: a strong
        # code whose components are space-joined in the candidate title is
        # the same code ("忽略空格" per the prompt), not a missing model.
        ("闪迪 G50-2TB 移动固态硬盘", "闪迪 G50 2TB 移动固态硬盘"),
        ("得力 DS-320 订书机", "得力 DS 320 订书机"),
        ("惠普 AR-EP65 硒鼓", "惠普 AR EP65 硒鼓"),
        ("闪迪 G50_2TB 移动固态硬盘", "闪迪 G50 2TB 移动固态硬盘"),
        ("闪迪 G50/2TB 移动固态硬盘", "闪迪 G50 2TB 移动固态硬盘"),
        # The separator tolerance composes with the validated TB<->T flex.
        ("闪迪 G50-2TB 移动固态硬盘", "闪迪 G50 2T 移动固态硬盘"),
        # Separator deletion (fused spelling) stays equivalent.
        ("得力 DS-320 订书机", "得力 DS320 订书机"),
        ("闪迪 G50-2TB 移动固态硬盘", "闪迪 G502TB 移动固态硬盘"),
    ],
    ids=(
        "hyphen-vs-space",
        "hyphen-vs-space-ds320",
        "hyphen-vs-space-ar-ep65",
        "underscore-vs-space",
        "slash-vs-space",
        "space-composes-with-tb-t",
        "fused-ds320",
        "fused-g502tb",
    ),
)
def test_separator_only_model_spelling_does_not_veto(query_str, sku_name):
    assert evaluate_same_hard_rules(query_str, sku_name) is None


def test_standard_model_codes_present_is_separator_tolerant():
    from app.services.title_match_hard_rules import standard_model_codes_present

    assert standard_model_codes_present("闪迪 G50-2TB 移动固态硬盘", "闪迪 G50 2TB 移动固态硬盘") is True
    assert standard_model_codes_present("得力 DS-320 订书机", "得力 DS 320 订书机") is True
    # The tolerance stays boundary-aware: a longer digit run around the same
    # components (DS 320 inside DS 3200) is a different code and still fails
    # to prove presence.
    assert standard_model_codes_present("得力 DS-320 订书机", "得力 DS 3200 订书机") is False


# ---------------------------------------------------------------------------
# R4 P1 — separator symmetry: fused query codes meet separator-inserted
# candidates, and verdicts never depend on direction
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # The query code itself is fused (DS320/G502TB/AREP65): the candidate
        # may still realize it with separators inserted anywhere.
        ("得力 DS320 订书机", "得力 DS 320 订书机"),
        ("得力 DS320 订书机", "得力 DS-320 订书机"),
        ("闪迪 G502TB 移动固态硬盘", "闪迪 G50 2TB 移动固态硬盘"),
        # Fused T flex meets hyphenated TB (the TB<->T flex composes with
        # separator tolerance in the fused direction too).
        ("闪迪 G502T 移动固态硬盘", "闪迪 G50-2TB 移动固态硬盘"),
        ("惠普 AREP65 硒鼓", "惠普 AR EP65 硒鼓"),
    ],
    ids=(
        "fused-ds320-vs-space",
        "fused-ds320-vs-hyphen",
        "fused-g502tb-vs-space",
        "fused-g502t-vs-hyphen-tb",
        "fused-arep65-vs-space",
    ),
)
def test_fused_query_code_matches_separator_inserted_candidate(query_str, sku_name):
    assert evaluate_same_hard_rules(query_str, sku_name) is None


# The separator equivalence class is closed: any two spellings of one code
# are the same code in BOTH directions.
_DS320_SPELLINGS = ("DS320", "DS 320", "DS-320", "DS_320", "DS/320")


@pytest.mark.parametrize(
    ("left", "right"),
    [(a, b) for a in _DS320_SPELLINGS for b in _DS320_SPELLINGS],
    ids=[f"{a!r}-vs-{b!r}" for a in _DS320_SPELLINGS for b in _DS320_SPELLINGS],
)
def test_ds320_separator_equivalence_class_is_closed(left, right):
    assert evaluate_same_hard_rules(f"得力 {left} 订书机", f"得力 {right} 订书机") is None
    assert evaluate_same_hard_rules(f"得力 {right} 订书机", f"得力 {left} 订书机") is None


_SYMMETRY_SAFE_PAIRS = (
    ("得力 DS320 订书机", "得力 DS-320 订书机"),
    ("得力 DS320 订书机", "得力 DS 320 订书机"),
    ("闪迪 G502TB 移动固态硬盘", "闪迪 G50-2TB 移动固态硬盘"),
    ("闪迪 G502TB 移动固态硬盘", "闪迪 G50 2TB 移动固态硬盘"),
    ("闪迪 G502T 移动固态硬盘", "闪迪 G50-2TB 移动固态硬盘"),
    ("世达 SATA-91403 批头", "世达 91403 批头"),
    ("柯尼卡 bizhub225i 复印机", "柯尼卡 bizhub 225i 复印机"),
)


@pytest.mark.parametrize(
    ("left", "right"),
    _SYMMETRY_SAFE_PAIRS,
    ids=(
        "ds320-hyphen",
        "ds320-space",
        "g502tb-hyphen",
        "g502tb-space",
        "g502t-hyphen-tb",
        "sata-shed",
        "bizhub-shed",
    ),
)
def test_safe_equivalence_is_direction_invariant(left, right):
    assert evaluate_same_hard_rules(left, right) is None
    assert evaluate_same_hard_rules(right, left) is None


_SYMMETRY_COLLISION_PAIRS = (
    ("得力 DS320 订书机", "得力 DS3200 订书机"),
    ("球阀 DN20 黄铜", "球阀 DN200 黄铜"),
    ("硒鼓 EP65", "硒鼓 EP650"),
    ("世达 批头 91403", "世达 批头 914030"),
    ("得力 DS320 订书机", "得力 ABDS320 订书机"),
    ("世达 批头 91403", "世达 批头 XX91403"),
    ("闪迪 G502TB 移动固态硬盘", "闪迪 G502 移动固态硬盘"),
    ("闪迪 G502TB 移动固态硬盘", "闪迪 G50-2 移动固态硬盘"),
    ("ABC128GB 打印纸", "ABC128 打印纸"),
)


@pytest.mark.parametrize(
    ("left", "right"),
    _SYMMETRY_COLLISION_PAIRS,
    ids=(
        "ds320-vs-ds3200",
        "dn20-vs-dn200",
        "ep65-vs-ep650",
        "91403-vs-914030",
        "ds320-vs-abds320",
        "91403-vs-xx91403",
        "g502tb-vs-g502",
        "g502tb-vs-g50-2",
        "abc128gb-vs-abc128",
    ),
)
def test_collision_is_direction_invariant(left, right):
    forward = evaluate_same_hard_rules(left, right)
    backward = evaluate_same_hard_rules(right, left)
    assert forward is not None and forward.startswith("R1:"), forward
    assert backward is not None and backward.startswith("R1:"), backward


# ---------------------------------------------------------------------------
# R5 — query-side separator-aware strong model extraction (no vacuous passes)
# ---------------------------------------------------------------------------

def test_spaced_query_codes_are_truly_extracted():
    """The MOST important contract: a separator-spaced standard title must
    genuinely recognize its model code — standard_model_codes_present must
    be True, not a vacuous evaluate()==None ride on an empty query token
    set."""
    from app.services.title_match_hard_rules import standard_model_codes_present

    assert standard_model_codes_present("得力 DS 320 订书机", "得力 DS320 订书机") is True
    assert standard_model_codes_present("闪迪 G50 2TB 移动固态硬盘", "闪迪 G50-2TB 移动固态硬盘") is True


@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # A spaced query that now recognizes its code must also genuinely
        # veto real conflicts instead of vacuously passing.
        ("得力 DS 320 订书机", "得力 DS 3200 订书机"),
        ("得力 DS 320 订书机", "得力 大号订书机"),
        # G50 2TB == G50-2TB == G502TB contract => the bare stem G50 2 conflicts.
        ("闪迪 G50 2TB 移动固态硬盘", "闪迪 G50 2 移动固态硬盘"),
    ],
    ids=("spaced-ds320-vs-ds3200", "spaced-ds320-vs-generic", "spaced-capacity-vs-stem"),
)
def test_spaced_query_collisions_now_veto(query_str, sku_name):
    reason = evaluate_same_hard_rules(query_str, sku_name)
    assert reason is not None and reason.startswith("R1:"), reason


@pytest.mark.parametrize(
    ("left", "right"),
    _SYMMETRY_SAFE_PAIRS,
    ids=(
        "ds320-hyphen",
        "ds320-space",
        "g502tb-hyphen",
        "g502tb-space",
        "g502t-hyphen-tb",
        "sata-shed",
        "bizhub-shed",
    ),
)
def test_safe_pairs_prove_presence_in_both_directions(left, right):
    """Direction-invariance must be REAL: both sides prove the model code is
    present, never passing vacuously on an unextractable query."""
    from app.services.title_match_hard_rules import standard_model_codes_present

    assert standard_model_codes_present(left, right) is True
    assert standard_model_codes_present(right, left) is True
    assert evaluate_same_hard_rules(left, right) is None
    assert evaluate_same_hard_rules(right, left) is None


def test_english_series_titles_are_not_wholesale_fused():
    """False-positive protection: brand + ordinary English series word +
    number must never collapse into a giant fused code.  The letter-run
    guard (every alphabetic run in a fused form <= 4) rejects the
    LASERJET run, so no HPLASERJET1020 / LASERJET1020 token can appear,
    and a plain same-family candidate stays veto-free."""
    from app.services.title_match_hard_rules import _query_strong_model_tokens

    tokens = _query_strong_model_tokens("惠普 HP LaserJet 1020 激光打印机")
    assert tokens == [], tokens
    assert evaluate_same_hard_rules("惠普 HP LaserJet 1020 激光打印机", "惠普 1020 激光打印机") is None


def test_marketing_words_and_measure_tails_never_fuse():
    """More false-positive guards: a marketing word after a code (G502 HERO)
    and spec-shaped pieces (A4 70g grammage, 2TB 7200rpm spin speed,
    adjacent counts 1000 800, unit-before-number MM 300) must not fuse
    into fabricated codes."""
    from app.services.title_match_hard_rules import _query_strong_model_tokens

    assert _query_strong_model_tokens("罗技 G502 HERO 有线鼠标") == ["G502"]
    assert _query_strong_model_tokens("复印纸 A4 70g 500张/包") == []
    assert _query_strong_model_tokens("硬盘 2TB 7200转 3.5英寸") == []
    assert _query_strong_model_tokens("标签 1000 800枚装") == []
    assert _query_strong_model_tokens("胶带 MM 300 宽") == []
    # And the reordered-spec candidate stays veto-free (no A470G fabrication).
    assert evaluate_same_hard_rules("复印纸 A4 70g 500张/包", "复印纸 70g A4 每包500张") is None


def test_spaced_query_risk_guard_escape_parity(monkeypatch):
    """standard_model_codes_present also powers the substitute-risk guard
    escape.  A spaced query whose model the candidate provably carries must
    keep the model's SAME verdict on BOTH paths — a failed query-side
    extraction would fabricate a MANUAL_REVIEW here."""
    single, batched = _both_paths(
        monkeypatch,
        "得力 DS 320 订书机",
        "DS320 通用订书机 中号 办公",
        _SAME_JSON,
    )
    assert single.match_result == "SAME"
    assert batched.match_result == "SAME"
    assert single.reason == batched.reason
    assert single.risk_points == batched.risk_points


# ---------------------------------------------------------------------------
# R2 — multi-pack single-sided / conflicting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # 1000枚/盒 vs candidate without any multi-pack expression.
        ("标签贴纸 1000枚/盒 白色", "标签贴纸 白色 打印贴"),
        # Pack level present on one side only (包装层级不得被销售单位豁免).
        ("笔记本内页 100张/包", "笔记本内页 100张"),
        # Conflicting counts.
        ("标签贴纸 1000枚/盒", "标签贴纸 500枚/盒"),
        ("砂纸 50片/盒", "砂纸 80片/箱"),
        # Multi-pack declared only by the candidate.
        ("标签贴纸 白色", "标签贴纸 白色 800片/箱"),
    ],
    ids=(
        "pack-missing",
        "pack-level-missing",
        "pack-count-conflict",
        "pack-count-conflict-units",
        "sku-side-single",
    ),
)
def test_multipack_single_side_or_conflict_vetoes_same(query_str, sku_name):
    reason = evaluate_same_hard_rules(query_str, sku_name)
    assert reason is not None and reason.startswith("R2:"), reason


@pytest.mark.parametrize(
    ("query_str", "sku_name"),
    [
        # Equivalent pack expressions with the same count.
        ("标签贴纸 1000枚/盒 白色", "标签贴纸 1000张/盒 白色"),
        ("笔记本内页 100张/包", "笔记本内页 100张装"),
        ("打印纸 A4 500张/包", "打印纸 A4 每包500张"),
        # 4支/套 vs 四色套装4支: pack word + same piece count is equivalent.
        ("墨盒 四色套装 4支/套", "墨盒 黑色+彩色组合 四色套装4支"),
        # Single-piece sale units never constitute pack evidence.
        ("得力签字笔 0.5mm 黑色 单支装", "得力签字笔 0.5mm 黑色 1支"),
        ("剪刀 不锈钢 全钢 把", "剪刀 不锈钢 全钢 单把 1把"),
        # Neither side declares a pack.
        ("透明胶带 宽45mm", "透明胶带 45mm 宽"),
    ],
    ids=(
        "same-count-diff-piece-word",
        "denominator-vs-装",
        "denominator-vs-每",
        "set-word-equivalence",
        "single-piece-sale-unit",
        "single-piece-sale-unit-2",
        "no-pack-either-side",
    ),
)
def test_equivalent_pack_expressions_do_not_veto(query_str, sku_name):
    assert evaluate_same_hard_rules(query_str, sku_name) is None


def test_empty_inputs_never_veto():
    assert evaluate_same_hard_rules("", "x") is None
    assert evaluate_same_hard_rules("x", "") is None
    assert evaluate_same_hard_rules("  ", "  ") is None


# ---------------------------------------------------------------------------
# adapter integration: veto composes with the model verdict
# ---------------------------------------------------------------------------

def _same_response(index: int = 0) -> str:
    return json.dumps({
        "results": [
            {"index": index, "match_result": "SAME", "model_match": "exact", "confidence": 0.95}
        ]
    })


def _configure_env(monkeypatch):
    monkeypatch.setenv("TITLE_MATCH_MODEL_API_KEY", "test-key")
    monkeypatch.setenv("TITLE_MATCH_MODEL_BASE_URL", "https://model.invalid/v1")
    monkeypatch.setenv("TITLE_MATCH_MODEL_NAME", "test-model")


def test_model_same_is_downgraded_by_hard_rule(monkeypatch):
    import app.services.title_match_model_adapter as adapter

    _configure_env(monkeypatch)
    monkeypatch.setattr(
        adapter, "_post_model_payload",
        lambda _payload, timeout_seconds=None: json.dumps(
            {"match_result": "SAME", "model_match": "exact", "confidence": 0.95}
        ),
    )
    result = call_title_match_model(
        TitleMatchModelRequest(
            query_str="惠普 AR-EP65 硒鼓 原装",
            sku_name="惠普 EP-25 硒鼓 原装",
        )
    )
    assert result.match_result == "NOT_SAME"
    assert "硬规则否决(R1:" in result.reason
    assert any("hard-rule veto" in point for point in result.risk_points)


def test_model_not_same_and_manual_review_are_untouched(monkeypatch):
    import app.services.title_match_model_adapter as adapter

    _configure_env(monkeypatch)
    responses = iter((
        json.dumps({"match_result": "NOT_SAME", "model_match": "mismatch", "confidence": 0.9}),
        json.dumps({"match_result": "MANUAL_REVIEW", "model_match": "partial", "confidence": 0.5}),
    ))
    monkeypatch.setattr(
        adapter, "_post_model_payload",
        lambda _payload, timeout_seconds=None: next(responses),
    )
    first = call_title_match_model(
        TitleMatchModelRequest(query_str="惠普 AR-EP65 硒鼓", sku_name="惠普 EP-25 硒鼓")
    )
    second = call_title_match_model(
        TitleMatchModelRequest(query_str="惠普 AR-EP65 硒鼓", sku_name="惠普 EP-25 硒鼓")
    )
    assert first.match_result == "NOT_SAME"
    assert "硬规则否决" not in first.reason
    assert second.match_result == "MANUAL_REVIEW"
    assert "硬规则否决" not in second.reason


def test_batch_same_results_are_vetoed_per_row(monkeypatch):
    import app.services.title_match_model_adapter as adapter

    _configure_env(monkeypatch)
    monkeypatch.setattr(
        adapter, "_post_model_payload",
        lambda _payload, timeout_seconds=None: json.dumps({
            "results": [
                {"index": 0, "match_result": "SAME", "model_match": "exact", "confidence": 0.95},
                {"index": 1, "match_result": "SAME", "model_match": "exact", "confidence": 0.95},
            ]
        }),
    )
    results = call_title_match_model_batch([
        TitleMatchModelRequest(query_str="惠普 AR-EP65 硒鼓", sku_name="惠普 EP-25 硒鼓"),
        TitleMatchModelRequest(query_str="世达 SATA-91403 批头", sku_name="世达 91403 两用批头"),
    ])
    assert results[0].match_result == "NOT_SAME"
    assert "硬规则否决(R1:" in results[0].reason
    assert results[1].match_result == "SAME"


def test_prompt_version_invalidates_with_tightened_rules():
    """TITLE_MATCH_PROMPT_VERSION is content-addressed over the real prompt."""
    import app.services.title_match_model_adapter as adapter

    assert adapter.TITLE_MATCH_PROMPT_VERSION.startswith("sha256:")
    # The single-sided clause and the conditional key-field requirement are
    # part of the hashed template, so any later edit flips the version
    # automatically.
    assert "单边缺失" in adapter._PROMPT_TEMPLATE
    # P2-1 contract: the key-field SAME requirement is conditional on what
    # query_str actually expresses — the old unconditional "双侧都有明确表达"
    # phrasing (which read as "every product must carry capacity/power
    # fields on both sides") must not come back.
    assert "凡 query_str 已明确表达的关键标识字段" in adapter._PROMPT_TEMPLATE
    assert "不要求 sku_name 凭空补齐" in adapter._PROMPT_TEMPLATE
    assert "不得仅因商品本身不存在功率/容量等字段而输出 MANUAL_REVIEW" in adapter._PROMPT_TEMPLATE
    assert "双侧都有明确表达" not in adapter._PROMPT_TEMPLATE


# ---------------------------------------------------------------------------
# P2-2: single/batch post-validation parity
# ---------------------------------------------------------------------------

_SAME_JSON = json.dumps(
    {"match_result": "SAME", "model_match": "exact", "confidence": 0.95}
)


def _both_paths(monkeypatch, query_str, sku_name, model_json):
    """Run one input through the single and the batch call with the same
    model verdict JSON and return both final results."""
    import app.services.title_match_model_adapter as adapter

    _configure_env(monkeypatch)
    single_payload = json.loads(model_json)
    batch_payload = json.dumps({"results": [dict(single_payload, index=0)]})

    def fake_post(payload, timeout_seconds=None):
        content = payload["messages"][0]["content"]
        if "逐条判断待判断数据" in content:
            return batch_payload
        return model_json

    monkeypatch.setattr(adapter, "_post_model_payload", fake_post)
    single = call_title_match_model(
        TitleMatchModelRequest(query_str=query_str, sku_name=sku_name)
    )
    batch = call_title_match_model_batch(
        [TitleMatchModelRequest(query_str=query_str, sku_name=sku_name)]
    )
    return single, batch[0]


@pytest.mark.parametrize(
    ("query_str", "sku_name", "expected"),
    [
        # 适用机型 on a consumable is normal description (prompt rule 7):
        # the adapter-level blanket risk-word downgrade for 适用 is gone on
        # BOTH paths, so a correct model SAME survives.  (The work_01 final
        # approval gate keeps its own conservative 适用 handling — that layer
        # applies equally to every verdict and is out of scope here.)
        ("惠普 88A 硒鼓 原装", "惠普88A硒鼓 适用HP M126 打印机", "SAME"),
        # Substitute wording without a confirmed target model fails closed
        # on BOTH paths.
        ("订书机 中号 办公", "通用型订书机 中号 办公", "MANUAL_REVIEW"),
        # Prompt rule 7 escape, deterministic form: the substitute word is
        # present but the query's strong model code is provably in the title.
        ("世达 91403 两用批头", "91403 通用批头 两用", "SAME"),
    ],
    ids=("适用机型-not-an-adapter-risk", "通用-no-model-confirmed", "通用-model-confirmed"),
)
def test_single_and_batch_paths_agree_on_post_validation(monkeypatch, query_str, sku_name, expected):
    single, batched = _both_paths(monkeypatch, query_str, sku_name, _SAME_JSON)
    assert single.match_result == expected
    assert batched.match_result == expected
    # The visible business fields agree too, not just the verdict code.
    assert single.reason == batched.reason
    assert single.risk_points == batched.risk_points


def test_substitute_downgrade_reason_matches_final_verdict(monkeypatch):
    """P2-A: a SAME downgraded by the risk guard must carry a reason that
    explains the MANUAL_REVIEW verdict, while preserving the model's original
    rationale verbatim as evidence."""
    model_json = json.dumps(
        {"match_result": "SAME", "model_match": "exact", "confidence": 0.95, "reason": "品牌型号规格一致"}
    )
    single, batched = _both_paths(
        monkeypatch,
        "订书机 中号 办公",
        "通用型订书机 中号 办公",
        model_json,
    )
    for result in (single, batched):
        assert result.match_result == "MANUAL_REVIEW"
        # Original model rationale preserved verbatim...
        assert "品牌型号规格一致" in result.reason
        # ...and the downgrade cause is explicit, so the reason matches the
        # final verdict instead of reading as a SAME justification.
        assert "通用" in result.reason
        assert "降级人工确认" in result.reason
        assert any("通用" in point and "风险词" in point for point in result.risk_points)
    assert single.reason == batched.reason
    assert single.risk_points == batched.risk_points


def test_veto_keeps_model_self_assessment_as_evidence(monkeypatch):
    """P2-3: the veto changes only match_result/reason/risk_points.

    Downstream business decisions consume only match_result (confidence/
    reason/risk_points surface as audit evidence; model_match/spec_match/
    brand_match have no consumer).  The retained model self-assessment
    documents what the model claimed before the override, and the appended
    reason/risk marker keeps the evidence trail self-explanatory — so the
    veto must not silently rewrite those retained fields.
    """
    single, batched = _both_paths(
        monkeypatch,
        "惠普 AR-EP65 硒鼓 原装",
        "惠普 EP-25 硒鼓 原装",
        _SAME_JSON,
    )
    for result in (single, batched):
        assert result.match_result == "NOT_SAME"
        # Model self-assessment retained verbatim as evidence of what the
        # model claimed before the deterministic override.
        assert result.model_match == "exact"
        assert result.spec_match is None or result.spec_match is not False
        assert result.confidence == 0.95
        # The override itself is explicit in the human-readable fields.
        assert "硬规则否决(R1:" in result.reason
        assert any("hard-rule veto" in point for point in result.risk_points)


def test_separator_equivalent_same_survives_both_paths(monkeypatch):
    """R3 P1-A parity: a correct model SAME over a separator-only spelling
    difference must survive the hard-rule double-insurance on BOTH the
    single and the batch path."""
    single, batched = _both_paths(
        monkeypatch,
        "得力 DS-320 订书机",
        "得力 DS 320 订书机",
        _SAME_JSON,
    )
    assert single.match_result == "SAME"
    assert batched.match_result == "SAME"


# ---------------------------------------------------------------------------
# WP5: deterministic packaging contract guard for the binary policy path.
#
# The frozen prompt lists 包装规格/销售单位 as a mandatory identity dimension,
# but the binary model call has no post-validation hook.  This guard is the
# enforceable side: it only implements the frozen packaging clause and only
# ever downgrades a model SAME, so the legacy R1/substitute guards are not
# reintroduced.
# ---------------------------------------------------------------------------

_BAOKE_QUERY = "宝克 中性笔 PC1888 12支/盒 销售单位：盒 （中性笔） （计量单位：个）"
_BAOKE_TITLE_NO_PACK = "宝克 PC1888中性笔 黑色签字水笔0.7mm粗头办公学习写字用"


def _packaging_attrs():
    return [
        {"propName": "包装规格", "propValue": "12支/盒"},
        {"propName": "销售单位", "propValue": "盒"},
        {"propName": "单位换算系数", "propValue": "1:12"},
        {"propName": "基本计量单位名称", "propValue": "个"},
    ]


def test_binary_contract_guard_vetoes_missing_packaging_quantity():
    reason = evaluate_binary_contract_guard(
        _BAOKE_QUERY, _BAOKE_TITLE_NO_PACK, _packaging_attrs()
    )
    assert reason is not None
    assert "包装" in reason
    assert "12" in reason


def test_binary_contract_guard_keeps_packaging_expressed_same():
    assert (
        evaluate_binary_contract_guard(
            _BAOKE_QUERY, "宝克 PC1888中性笔 黑色 12支/盒 0.7mm", _packaging_attrs()
        )
        is None
    )


def test_binary_contract_guard_uses_customer_attribute_when_title_omits_it():
    reason = evaluate_binary_contract_guard(
        "宝克 中性笔 PC1888", _BAOKE_TITLE_NO_PACK, _packaging_attrs()
    )
    assert reason is not None
    assert "包装" in reason


def test_binary_contract_guard_without_packaging_evidence_never_vetoes():
    assert evaluate_binary_contract_guard("阀门 DN20", "阀门 DN20 内丝球阀", []) is None
