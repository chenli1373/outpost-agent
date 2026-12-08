import io
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from personal_ai.adapters.pi.balance import balance_route, query_balance


@pytest.mark.parametrize(('endpoint', 'base_url', 'expected'), [
    ('deepseek', 'https://api.deepseek.com/v1', ('deepseek', None)),
    ('kimi', 'https://api.moonshot.cn/v1', ('kimi', None)),
    ('kimi', 'https://api.moonshot.ai/v1', ('kimi', None)),
    ('openai', 'https://api.openai.com/v1', (None, 'openai_billing')),
    ('anthropic', 'https://api.anthropic.com', (None, 'anthropic_billing')),
    ('qwen', 'https://dashscope-intl.aliyuncs.com/compatible-mode/v1', (None, 'alibaba_billing')),
    ('relay-messages', 'https://relay.example/v1', ('new_api', None)),
    ('deepseek', 'https://api.deepseek.com.example/v1', ('new_api', None)),
    ('openai', 'https://relay.example/v1', ('new_api', None)),
    ('relay', 'http://relay.example/v1', (None, 'unsupported')),
])
def test_routes_only_supported_billing_endpoints(endpoint, base_url, expected):
    route, reason = balance_route(SimpleNamespace(endpoint=endpoint, base_url=base_url))
    assert (route[0] if route else None, reason) == expected


@pytest.fixture
def vendor_responses(monkeypatch):
    responses = []
    requests = []

    def open_request(request, *, timeout):
        requests.append((request.full_url, request.get_header('Authorization')))
        response = responses.pop(0)
        if isinstance(response, HTTPError):
            raise response
        return io.BytesIO(json.dumps(response).encode())

    def opener(redirect_handler):
        assert redirect_handler.redirect_request(None, None, 302, None, {}, 'https://other.example') is None
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr('personal_ai.adapters.pi.balance.build_opener', opener)
    return responses, requests


def test_deepseek_keeps_provider_currencies_and_zero_balance(vendor_responses):
    responses, requests = vendor_responses
    responses.append({'is_available': False, 'balance_infos': [
        {'currency': 'CNY', 'total_balance': '0.00'}, {'currency': 'USD', 'total_balance': '1.25'}]})
    result = query_balance(('deepseek', 'https://api.deepseek.com'), 'fixture')
    assert [(item['value'], item['currency']) for item in result['balances']] == [('0.00', 'CNY'), ('1.25', 'USD')]
    assert result['checked_at']
    assert requests == [('https://api.deepseek.com/user/balance', 'Bearer fixture')]


@pytest.mark.parametrize(('host', 'currency'), [('api.moonshot.cn', 'CNY'), ('api.moonshot.ai', 'USD')])
def test_kimi_reports_available_balance_in_region_currency(vendor_responses, host, currency):
    responses, requests = vendor_responses
    responses.append({'status': True, 'code': 0, 'data': {'available_balance': 0.0125}})
    result = query_balance(('kimi', 'https://' + host), 'fixture')
    assert (result['value'], result['currency']) == ('0.0125', currency)
    assert requests == [(f'https://{host}/v1/users/me/balance', 'Bearer fixture')]


@pytest.mark.parametrize(('display', 'unlimited', 'user_quota'), [('USD', True, None), ('TOKEN', False, 0)])
def test_new_api_checks_public_metadata_then_separates_account_from_key(
        vendor_responses, display, unlimited, user_quota):
    responses, requests = vendor_responses
    data = {'object': 'token_usage', 'unlimited_quota': unlimited, 'total_available': 250000}
    if user_quota is not None:
        data['user_quota'] = {'total_available': user_quota}
    responses.extend([{'success': True, 'data': {'quota_per_unit': 500000, 'quota_display_type': display}},
                      {'code': True, 'data': data}])
    result = query_balance(('new_api', 'https://relay.example'), 'fixture')
    assert requests == [('https://relay.example/api/status', None),
                        ('https://relay.example/api/usage/token/', 'Bearer fixture')]
    if unlimited:
        assert result['reason'] == 'account_permission'
        assert result['api_key'] == {'status': 'unlimited'}
    else:
        assert (result['value'], result['currency']) == ('0', '站点额度单位')
        assert result['api_key']['value'] == '250000'


def test_new_api_reports_usd_key_quota_without_account_permission(vendor_responses):
    responses, _ = vendor_responses
    responses.extend([
        {'success': True, 'data': {'quota_per_unit': 500000, 'quota_display_type': 'USD'}},
        {'code': True, 'data': {'object': 'token_usage', 'unlimited_quota': False, 'total_available': 625000}},
    ])
    result = query_balance(('new_api', 'https://relay.example'), 'fixture')
    assert result['status'] == 'unavailable'
    assert result['reason'] == 'account_permission'
    assert result['api_key'] == {'status': 'available', 'value': '1.25', 'currency': 'USD'}
    assert result['checked_at']


def test_new_api_does_not_send_key_without_supported_metadata(vendor_responses):
    responses, requests = vendor_responses
    responses.append({'data': {}})
    assert query_balance(('new_api', 'https://relay.example'), 'fixture')['reason'] == 'unsupported'
    assert requests == [('https://relay.example/api/status', None)]


@pytest.mark.parametrize(('code', 'reason'), [(403, 'auth'), (302, 'query_failed'), (503, 'query_failed')])
def test_provider_failure_returns_safe_reason(vendor_responses, code, reason):
    responses, _ = vendor_responses
    responses.append(HTTPError('https://api.deepseek.com/user/balance', code, 'private message', {}, None))
    assert query_balance(('deepseek', 'https://api.deepseek.com'), 'fixture') == {
        'status': 'unavailable', 'reason': reason}
