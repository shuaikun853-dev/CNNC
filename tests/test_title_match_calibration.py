import copy
import hashlib
import importlib
import importlib.util
import json
from collections import Counter
from pathlib import Path

import pytest


MODULE_NAME = "app.services.title_match_calibration"
CASE_PATH = Path(__file__).parents[1] / "app/services/title_match_calibration_cases.json"


@pytest.fixture
def calibration():
    assert importlib.util.find_spec(MODULE_NAME) is not None, "calibration module has not been implemented"
    return importlib.import_module(MODULE_NAME)


def _context(payload):
    content = payload["messages"][0]["content"]
    return json.loads(content.split("\nINPUT:\n", 1)[1])


def _same_result(index=0):
    return {"index": index, "match_result": "SAME", "reason": "共同商品身份一致",
            "conflicts": [], "missing_fields": [], "quantity_note": ""}


def test_frozen_cases_are_confirmed_raw_279_canonical_277_and_four_independent_negatives(calibration):
    cases = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    assert len(cases["same_examples"]) == 279
    assert len(cases["negative_examples"]) == 4
    assert all(set(example) == {"query_str", "sku_name", "label"} and example["label"] == "SAME"
               for example in cases["same_examples"])
    assert all(set(example) == {"query_str", "sku_name", "label"} and example["label"] == "NOT_SAME"
               for example in cases["negative_examples"])
    canonical = calibration._canonical_pool(cases["same_examples"], "SAME")
    assert len(canonical) == 277
    assert cases["provenance"]["source_workbook_sha256"] == "9dde52d07b747ca68b85fd2b0e1210b15be560208a2209bfee371b25910080ee"


def test_payload_is_single_seed_target_and_contains_no_current_gold_or_upstream_fields(calibration):
    payload = calibration.build_calibrated_payload("Target Query", "Target Selected SKU", index=27)
    assert set(payload) == {"model", "messages", "temperature", "response_format"}
    assert payload["model"] == calibration.CALIBRATED_MODEL == "doubao-seed-2-0-mini-260215"
    assert payload["temperature"] == 0 and payload["response_format"] == {"type": "json_object"}
    assert len(payload["messages"]) == 1 and payload["messages"][0]["role"] == "user"
    context = _context(payload)
    assert set(context) == {"examples", "target"}
    assert context["target"] == {"index": 27, "query_str": "Target Query", "sku_name": "Target Selected SKU"}
    assert Counter(example["label"] for example in context["examples"]) == {"SAME": 6, "NOT_SAME": 4}
    assert all(set(example) == {"query_str", "sku_name", "label"} for example in context["examples"])
    assert _context(calibration.build_calibrated_payload("Target Query", "Target Selected SKU", index=27)) == context


def test_normalized_same_query_or_sku_is_excluded_before_retrieval(calibration):
    cases = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    target = cases["same_examples"][0]
    query = "  " + target["query_str"].lower() + "\t"
    sku = " " + target["sku_name"].lower() + " "
    context = _context(calibration.build_calibrated_payload(query, sku))
    for example in context["examples"]:
        assert calibration._normalize_title(example["query_str"]) != calibration._normalize_title(query)
        assert calibration._normalize_title(example["sku_name"]) != calibration._normalize_title(sku)
    assert len([example for example in context["examples"] if example["label"] == "SAME"]) == 6


def test_normalization_covers_nfkc_uppercase_and_all_whitespace(calibration):
    assert calibration._normalize_title(" ＡＢ\t１\n ") == "AB1"


def test_same_negative_demo_title_is_excluded_without_forcing_four_examples(calibration):
    cases = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    target = cases["negative_examples"][0]
    context = _context(calibration.build_calibrated_payload(target["query_str"], "Unseen candidate title"))
    assert Counter(example["label"] for example in context["examples"]) == {"SAME": 6, "NOT_SAME": 3}
    assert all(calibration._normalize_title(example["query_str"]) != calibration._normalize_title(target["query_str"])
               for example in context["examples"])


def test_query_similarity_precedes_sku_similarity_and_sha_stably_breaks_ties(calibration):
    pool = [{"query_str": query, "sku_name": sku, "label": "SAME"}
            for query, sku in [("ABCDEFG", "nomatch"), ("nomatch", "UVWXYZ"), ("tie-one", "sku-one"),
                               ("tie-two", "sku-two"), ("tie-three", "sku-three"), ("tie-four", "sku-four"),
                               ("tie-five", "sku-five"), ("tie-six", "sku-six")]]
    selected = calibration._select_examples("ABCDEFGH", "UVWXYZA", pool, [])
    expected = sorted(pool, key=lambda example: (-calibration._jaccard("ABCDEFGH", example["query_str"]),
                                                 -calibration._jaccard("UVWXYZA", example["sku_name"]),
                                                 calibration._pair_sha(example)))[:6]
    assert selected == expected
    assert selected[0]["query_str"] == "ABCDEFG"
    assert calibration._select_examples("ABCDEFGH", "UVWXYZA", list(reversed(pool)), []) == selected


def test_insufficient_context_is_configuration_error_not_a_business_verdict(calibration):
    pool = [{"query_str": f"q{i}", "sku_name": f"s{i}", "label": "SAME"} for i in range(5)]
    with pytest.raises(calibration.CalibrationConfigurationError):
        calibration._select_examples("target query", "target sku", pool, [])


def test_fixed_pool_worst_query_and_sku_degree_still_leaves_at_least_six(calibration):
    cases = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    canonical = calibration._canonical_pool(cases["same_examples"], "SAME")
    queries = Counter(calibration._normalize_title(example["query_str"]) for example in canonical)
    skus = Counter(calibration._normalize_title(example["sku_name"]) for example in canonical)
    # A target can exclude one query group and one SKU group; the sum is an upper bound.
    assert len(canonical) - max(queries.values()) - max(skus.values()) >= 6
    for example in canonical:
        selected = calibration._select_examples(example["query_str"], example["sku_name"], cases["same_examples"], [])
        assert len(selected) == 6


def test_version_binds_prompt_schema_cases_retriever_normalizer_and_post_policy(calibration):
    components = calibration.CALIBRATION_VERSION_COMPONENTS
    assert set(components) == {"prompt", "schema", "cases", "retrieval", "normalization", "post_processing"}
    assert all(len(value) == 64 and int(value, 16) >= 0 for value in components.values())
    expected = "sha256:" + hashlib.sha256(json.dumps(components, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert calibration.CALIBRATION_VERSION == expected


def test_binary_prompt_keeps_packaging_notice_and_does_not_request_manual_review(calibration):
    prompt = calibration.build_calibrated_payload("Target Q", "Target S")["messages"][0]["content"].split("\nINPUT:\n", 1)[0]
    assert "MANUAL_REVIEW" not in prompt
    assert "人工复核" not in prompt
    assert "quantity_note" in prompt and "必须" in prompt and "包装" in prompt
    assert "examples" in prompt and "target" in prompt


@pytest.mark.parametrize("query,sku,index", [("", "sku", 0), ("query", "\t", 0), (None, "sku", 0),
                                           ("query", "sku", True), ("query", "sku", -1)])
def test_invalid_target_is_rejected_before_payload_creation(calibration, query, sku, index):
    with pytest.raises(calibration.CalibrationContractError):
        calibration.build_calibrated_payload(query, sku, index=index)


def test_other_model_is_configuration_error(calibration):
    with pytest.raises(calibration.CalibrationConfigurationError):
        calibration.build_calibrated_payload("query", "sku", model_name="other-model")


def test_same_with_packaging_warning_stays_same_and_input_dict_is_unchanged(calibration):
    result = _same_result()
    result["missing_fields"] = ["包装数量未表达"]
    result["quantity_note"] = "包装计价需按盒与单件另行核对"
    before = copy.deepcopy(result)
    validated = calibration.validate_calibrated_result(result, "Q", "S")
    assert validated == result == before
    validated["missing_fields"].append("local mutation")
    assert result == before


def test_not_same_accepts_exact_both_target_quotes_or_explicit_missing_fields(calibration):
    result = _same_result(index=5)
    result.update(match_result="NOT_SAME", conflicts=[{"field": "model", "query_quote": "LC1D09", "sku_quote": "LC1D12"}])
    assert calibration.validate_calibrated_result(result, "Schneider LC1D09", "Schneider LC1D12", index=5)["match_result"] == "NOT_SAME"
    result.update(conflicts=[], missing_fields=["候选主商品型号未表达，身份无法确定"])
    assert calibration.validate_calibrated_result(result, "Schneider LC1D09", "Schneider contactor", index=5)["match_result"] == "NOT_SAME"


@pytest.mark.parametrize("change", [
    {"match_result": "MANUAL_REVIEW"}, {"match_result": ["SAME"]}, {"match_result": "MODEL_UNAVAILABLE"},
    {"index": True}, {"index": "0"}, {"index": 3}, {"extra": "forbidden"},
    {"reason": " "}, {"reason": 1}, {"conflicts": None}, {"missing_fields": "model"},
    {"missing_fields": [False]}, {"missing_fields": [""]}, {"missing_fields": ["model", "model"]},
    {"quantity_note": False}, {"match_result": "NOT_SAME"},
    {"conflicts": [{"field": "model", "query_quote": "Q", "sku_quote": "S"}]},
])
def test_bad_result_fields_do_not_become_manual_review_or_not_same(calibration, change):
    result = _same_result()
    result.update(change)
    with pytest.raises(calibration.CalibrationContractError):
        calibration.validate_calibrated_result(result, "Q", "S")


@pytest.mark.parametrize("conflict", [
    {"field": "model", "query_quote": True, "sku_quote": "S"},
    {"field": "model", "query_quote": "", "sku_quote": "S"},
    {"field": "model", "query_quote": "Other example", "sku_quote": "S"},
    {"field": "model", "query_quote": "Q", "sku_quote": "Other example"},
    {"query_quote": "Q", "sku_quote": "S"},
    {"field": "model", "query_quote": "Q", "sku_quote": "S", "extra": "forbidden"},
    "model conflict",
])
def test_not_same_invalid_conflict_shape_or_non_target_quotes_are_contract_errors(calibration, conflict):
    result = _same_result()
    result.update(match_result="NOT_SAME", conflicts=[conflict])
    with pytest.raises(calibration.CalibrationContractError):
        calibration.validate_calibrated_result(result, "Q", "S")


def test_duplicate_conflicts_and_missing_wire_fields_are_rejected(calibration):
    result = _same_result()
    conflict = {"field": "model", "query_quote": "Q", "sku_quote": "S"}
    result.update(match_result="NOT_SAME", conflicts=[conflict, dict(conflict)])
    with pytest.raises(calibration.CalibrationContractError):
        calibration.validate_calibrated_result(result, "Q", "S")
    result = _same_result()
    del result["quantity_note"]
    with pytest.raises(calibration.CalibrationContractError):
        calibration.validate_calibrated_result(result, "Q", "S")
