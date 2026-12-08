"""Read-only account and key balances for configured provider endpoints."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def balance_route(profile):
    url = urlsplit(profile.base_url)
    origin = f'https://{url.hostname}'
    if url.scheme != 'https' or url.netloc.lower() not in {url.hostname, f'{url.hostname}:443'}:
        return None, 'unsupported'
    path = url.path.rstrip('/')
    host = url.hostname
    if host == 'api.deepseek.com' and path in {'', '/v1'}:
        return ('deepseek', origin), None
    if host in {'api.moonshot.cn', 'api.moonshot.ai'} and path in {'', '/v1'}:
        return ('kimi', origin), None
    if host == 'api.openai.com':
        return None, 'openai_billing'
    if host == 'api.anthropic.com':
        return None, 'anthropic_billing'
    if re.fullmatch(r'dashscope(?:-[a-z0-9-]+)?\.aliyuncs\.com', host):
        return None, 'alibaba_billing'
    if path in {'', '/v1'}:
        return ('new_api', origin), None
    return None, 'unsupported'


def _amount(value, currency):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise ValueError('Invalid balance')
    number = Decimal(value)
    if not number.is_finite() or abs(number.adjusted()) > 64:
        raise ValueError('Invalid balance')
    return {'status': 'available', 'value': format(number, 'f'), 'currency': currency}


def _new_api_balance(read):
    try:
        public = read('/api/status', authenticated=False)
    except HTTPError as error:
        if error.code in (404, 405):
            return {'status': 'unavailable', 'reason': 'unsupported'}
        raise
    except json.JSONDecodeError:
        return {'status': 'unavailable', 'reason': 'unsupported'}
    site = public.get('data') if isinstance(public, dict) and public.get('success') is True else None
    unit = site.get('quota_per_unit') if isinstance(site, dict) else None
    if type(unit) is not int or unit <= 0 or not isinstance(site.get('quota_display_type'), str):
        return {'status': 'unavailable', 'reason': 'unsupported'}
    usage = read('/api/usage/token/')
    if usage.get('code') is not True:
        raise ValueError('Token usage lookup failed')
    data = usage['data']
    if data.get('object') != 'token_usage' or type(data.get('unlimited_quota')) is not bool:
        raise ValueError('Invalid token usage response')

    def quota(value):
        if type(value) is not int:
            raise ValueError('Invalid quota')
        if site.get('quota_display_type') == 'USD':
            return _amount(Decimal(value) / unit, 'USD')
        return _amount(value, '站点额度单位')

    user = data.get('user_quota')
    result = (quota(user['total_available']) if user is not None else
              {'status': 'unavailable', 'reason': 'account_permission'})
    result['api_key'] = ({'status': 'unlimited'} if data['unlimited_quota'] else quota(data['total_available']))
    return result


def query_balance(route, key):
    provider, origin = route
    opener = build_opener(_NoRedirect())

    def read(path, *, authenticated=True):
        headers = {'Authorization': f'Bearer {key}'} if authenticated else {}
        with opener.open(Request(origin + path, headers=headers), timeout=4) as response:
            return json.loads(response.read(65536), parse_float=Decimal)

    try:
        if provider == 'new_api':
            result = _new_api_balance(read)
        elif provider == 'deepseek':
            accounts = []
            for item in read('/user/balance')['balance_infos']:
                currency = item['currency']
                if not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
                    raise ValueError('Invalid currency')
                accounts.append(_amount(item['total_balance'], currency))
            result = ({'status': 'available', 'balances': accounts} if accounts else
                      {'status': 'unavailable', 'reason': 'no_balance'})
        else:  # Kimi uses distinct billing regions for its domestic and international APIs.
            data = read('/v1/users/me/balance')
            if data.get('status') is not True:
                raise ValueError('Balance lookup failed')
            currency = 'CNY' if origin == 'https://api.moonshot.cn' else 'USD'
            result = _amount(data['data']['available_balance'], currency)
        if result.get('reason') != 'unsupported':
            result['checked_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        return result
    except HTTPError as error:
        reason = 'auth' if error.code in (401, 403) else 'query_failed'
    except (OSError, HTTPException, KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        reason = 'query_failed'
    return {'status': 'unavailable', 'reason': reason}
