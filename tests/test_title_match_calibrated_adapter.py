import hashlib
import json
from urllib.error import HTTPError

import pytest

from app.services import title_match_model_adapter as adapter


MODEL = 'doubao-seed-2-0-mini-260428'
QUERY = '松下 伺服电机 MSMF202L1G6M-AC200V/2kW 3000r/min'
SKU = '松下 MSMF202L1G6M 伺服电机'


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv('TITLE_MATCH_MODEL_API_KEY', 'fake-key')
    monkeypatch.setenv('TITLE_MATCH_MODEL_BASE_URL', 'https://model.invalid/v1')
    monkeypatch.setenv('TITLE_MATCH_MODEL_NAME', MODEL)
    monkeypatch.setenv('TITLE_MATCH_MODEL_RETRY_SLEEP', '0.001')
    monkeypatch.setattr(adapter.time, 'sleep', lambda seconds: None)


def wire(label='SAME', note=''):
    return {'index': 0, 'match_result': label, 'reason': '品牌与主型号一致',
            'conflicts': [], 'missing_fields': [], 'quantity_note': note}


def raw(result, model=MODEL):
    return json.dumps({'model': model, 'choices': [{'message': {'content': json.dumps(
        {'results': [result]}, ensure_ascii=False)}}]}, ensure_ascii=False)


def test_default_seed_path_is_binary_calibrated_and_does_not_apply_r1(configured, monkeypatch):
    calls = []
    response = raw(wire(note='外包装与单件计价应分开核对'))

    def post(payload, timeout_seconds=None):
        calls.append(payload)
        return response

    monkeypatch.setattr(adapter, '_post_model_payload', post)
    result = adapter.call_title_match_model(adapter.TitleMatchModelRequest(
        query_str=QUERY, sku_name=SKU, model_audit_result='do-not-send', is_match='do-not-send'))
    assert result.match_result == 'SAME'
    assert result.raw_response == response
    assert result.quantity_note == '外包装与单件计价应分开核对'
    assert result.quantity_note in result.risk_points
    assert result.conflicts == []
    assert '硬规则否决' not in result.reason
    assert len(calls) == 1
    context = json.loads(calls[0]['messages'][0]['content'].split('\nINPUT:\n', 1)[1])
    assert context['target'] == {'index': 0, 'query_str': QUERY, 'sku_name': SKU}
    assert set(context) == {'examples', 'target'}
    assert all(set(example) == {'query_str', 'sku_name', 'label'} for example in context['examples'])
    assert calls[0]['model'] == MODEL
    assert calls[0]['temperature'] == 0
    assert result.request_sha256 == hashlib.sha256(json.dumps(calls[0], ensure_ascii=False).encode()).hexdigest()
    assert result.calibration_version == adapter.TITLE_MATCH_PROMPT_VERSION


@pytest.mark.parametrize('label', ['MANUAL_REVIEW', 'MODEL_UNAVAILABLE', 'unknown'])
def test_third_answer_is_contract_failure_not_business_negative(configured, monkeypatch, label):
    calls = []
    monkeypatch.setattr(adapter, '_post_model_payload', lambda payload, timeout_seconds=None:
                        calls.append(payload) or raw(wire(label)))
    with pytest.raises(adapter.ModelCallRetryExhaustedError):
        adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU),
                                       max_attempts=2, max_elapsed_seconds=10)
    assert len(calls) == 2


@pytest.mark.parametrize('duplicate', ['"index":999,', '"match_result":"NOT_SAME",'])
def test_duplicate_wire_keys_cannot_hide_invalid_result(configured, monkeypatch, duplicate):
    content = '{"results":[' + json.dumps(wire()).replace('{', '{' + duplicate, 1) + ']}'
    response = json.dumps({'model': MODEL, 'choices': [{'message': {'content': content}}]})
    monkeypatch.setattr(adapter, '_post_model_payload', lambda *args, **kwargs: response)
    with pytest.raises(adapter.ModelCallRetryExhaustedError):
        adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU),
                                       max_attempts=1, max_elapsed_seconds=10)


def test_not_same_can_explain_missing_decisive_identity_without_invented_quotes(configured, monkeypatch):
    item = wire('NOT_SAME')
    item['reason'] = '候选缺少决定性主型号'
    item['missing_fields'] = ['主型号']
    monkeypatch.setattr(adapter, '_post_model_payload', lambda payload, timeout_seconds=None: raw(item))
    result = adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name='伺服电机'))
    assert result.match_result == 'NOT_SAME'
    assert result.missing_fields == ['主型号']


def test_batch_api_uses_one_actual_target_per_call(configured, monkeypatch):
    calls = []
    monkeypatch.setattr(adapter, '_post_model_payload', lambda payload, timeout_seconds=None:
                        calls.append(payload) or raw(wire()))
    requests = [adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU),
                adapter.TitleMatchModelRequest(query_str='阀门 DN20', sku_name='阀门 DN20')]
    results = adapter.call_title_match_model_batch(requests)
    assert set(results) == {0, 1}
    assert all(result.match_result == 'SAME' for result in results.values())
    assert len(calls) == 2
    assert all(set(json.loads(payload['messages'][0]['content'].split('\nINPUT:\n', 1)[1])['target'])
               == {'index', 'query_str', 'sku_name'} for payload in calls)


def test_other_configured_model_is_rejected_before_network(configured, monkeypatch):
    monkeypatch.setenv('TITLE_MATCH_MODEL_NAME', 'other-model')
    monkeypatch.setattr(adapter, '_post_model_payload', lambda *args, **kwargs: pytest.fail('must not call model'))
    with pytest.raises(adapter.CalibrationConfigurationError):
        adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU))


def test_response_from_other_model_is_not_accepted(configured, monkeypatch):
    monkeypatch.setattr(adapter, '_post_model_payload', lambda payload, timeout_seconds=None: raw(wire(), 'other-model'))
    with pytest.raises(adapter.CalibrationConfigurationError):
        adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU))


def test_missing_configuration_is_technical_failure(monkeypatch):
    monkeypatch.delenv('TITLE_MATCH_MODEL_API_KEY', raising=False)
    monkeypatch.delenv('TITLE_MATCH_MODEL_BASE_URL', raising=False)
    monkeypatch.setattr(adapter, '_post_model_payload', lambda *args, **kwargs: pytest.fail('must not call model'))
    with pytest.raises(adapter.CalibrationConfigurationError):
        adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU))


def test_access_denied_is_not_retried_or_converted(configured, monkeypatch):
    calls = []

    def post(payload, timeout_seconds=None):
        calls.append(payload)
        raise HTTPError('https://model.invalid', 403, 'denied', {}, None)

    monkeypatch.setattr(adapter, '_post_model_payload', post)
    with pytest.raises(HTTPError):
        adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU))
    assert len(calls) == 1


def test_runtime_preserves_raw_only_for_audited_calibrated_results(configured, monkeypatch):
    from app.services.incremental_audit_runtime import _persistable_model_result

    response = raw(wire())
    monkeypatch.setattr(adapter, '_post_model_payload', lambda payload, timeout_seconds=None: response)
    result = adapter.call_title_match_model(adapter.TitleMatchModelRequest(query_str=QUERY, sku_name=SKU))
    saved = _persistable_model_result(result)
    assert saved['raw_response'] == response
    assert saved['request_sha256'] == result.request_sha256
    historical = adapter.TitleMatchModelResult(match_result='SAME', raw_response='historical unverified raw')
    assert 'raw_response' not in _persistable_model_result(historical)


def test_calibrated_runtime_defaults_are_single_pair_and_the_candidate_ceiling(monkeypatch, tmp_path):
    import pytest

    from app.services import incremental_audit_runtime as runtime

    monkeypatch.setattr(runtime, '_read_model_runtime_tuning', lambda path=None: {})
    assert runtime._runtime_model_batch_size() == 1
    assert runtime._runtime_model_max_concurrency() == 256
    # WP2: the hard ceiling is authoritative.  A tuning value may LOWER it but
    # may never bypass it; an out-of-range value fails loudly at startup instead
    # of being silently clamped.
    monkeypatch.setattr(runtime, '_read_model_runtime_tuning', lambda path=None:
                        {'TITLE_MATCH_MODEL_INCREMENTAL_BATCH_SIZE': '10'})
    assert runtime._runtime_model_batch_size() == 1  # still one target per request
    monkeypatch.setattr(runtime, '_read_model_runtime_tuning', lambda path=None:
                        {'TITLE_MATCH_MODEL_MAX_CONCURRENCY': '8'})
    assert runtime._runtime_model_max_concurrency() == 8
    monkeypatch.setattr(runtime, '_read_model_runtime_tuning', lambda path=None:
                        {'TITLE_MATCH_MODEL_MAX_CONCURRENCY': '257'})
    with pytest.raises(runtime.RuntimeConfigurationError):
        runtime._runtime_model_max_concurrency()
    monkeypatch.setattr(runtime, '_read_model_runtime_tuning', lambda path=None:
                        {'TITLE_MATCH_MODEL_MAX_CONCURRENCY': '0'})
    with pytest.raises(runtime.RuntimeConfigurationError):
        runtime._runtime_model_max_concurrency()


def test_calibrated_work01_defaults_are_single_pair_and_four_workers(monkeypatch):
    from app.workflows import work_01_saas_approval_json_audit as workflow

    monkeypatch.setenv('TITLE_MATCH_MODEL_BATCH_SIZE', '10')
    monkeypatch.setenv('TITLE_MATCH_MODEL_CONCURRENCY', '99')
    assert workflow._title_model_batch_size() == 1
    assert workflow._title_model_concurrency() == 4
