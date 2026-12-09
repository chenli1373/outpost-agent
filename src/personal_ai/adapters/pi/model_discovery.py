"""Discover model IDs and limits at the configured API endpoint."""

import json
import os
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .profiles import ModelProfile

FALLBACK_OUTPUT = 32_000
FALLBACK_WINDOW = 32_000
OFFICIAL_HOSTS = {'api.deepseek.com', 'api.openai.com', 'api.anthropic.com',
                  'api.moonshot.cn', 'api.moonshot.ai', 'dashscope.aliyuncs.com'}


class DirectoryUnavailable(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def official(base_url):
    url = urlsplit(base_url)
    return url.scheme == 'https' and url.hostname in OFFICIAL_HOSTS and url.netloc.lower() in (url.hostname, f'{url.hostname}:443')


def model_id(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and all(c.isprintable() and not c.isspace() for c in value)


def _limit(*values):
    return next((value for value in values if type(value) is int and 0 < value < 2**53), None)


def fetch_models(base_url, protocol, key):
    url = urlsplit(base_url)
    path = url.path.rstrip('/')
    for suffix in ('/chat/completions', '/responses', '/messages'):
        if path.endswith(suffix):
            path = path.removesuffix(suffix)
            break
    if protocol == 'anthropic-messages':
        if not path.endswith('/v1'):
            path += '/v1'
        headers = {'x-api-key': key, 'anthropic-version': '2023-06-01'}
    else:
        headers = {'Authorization': f'Bearer {key}'}
    headers.update({'Accept': 'application/json'})
    target = urlunsplit(url._replace(path=path + '/models'))
    try:
        with build_opener(NoRedirect()).open(Request(target, headers=headers), timeout=4) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise DirectoryUnavailable('模型目录响应过大')
        result = json.loads(raw)
    except (OSError, URLError, ValueError) as error:
        raise DirectoryUnavailable('无法读取模型目录，可使用本地模型或手动添加') from error
    rows = result.get('data', result.get('models')) if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise DirectoryUnavailable('模型目录格式无法识别，可手动添加')
    found = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get('id', row.get('slug'))
        if not model_id(name) or name in found:
            continue
        limit = row.get('limit') if isinstance(row.get('limit'), dict) else {}
        tools = row.get('supports_tools')
        found[name] = {
            'context_window': _limit(row.get('context_window'), row.get('context_length'), row.get('contextWindow'), limit.get('context')),
            'max_output_tokens': _limit(row.get('max_output_tokens'), row.get('max_completion_tokens'), row.get('max_tokens'), row.get('maxTokens'), limit.get('output')),
            'supports_tools': tools if isinstance(tools, bool) else None,
        }
    return found


def discovered_profile(connection, name, metadata, *, context_window=None, max_output_tokens=None, supports_tools=None,
                       previous=None, previous_tools=None):
    fields = ('context_window', 'max_output_tokens')
    preset = {}
    if (official(connection['base_url']) and urlsplit(connection['base_url']).hostname == 'api.deepseek.com'
            and name in ('deepseek-flash', 'deepseek-v4-pro')):
        preset = {'context_window': 1_000_000, 'max_output_tokens': 384_000, 'supports_tools': True}
    limits, sources = {}, {}
    previous = previous or {}
    previous_sources = previous.get('limit_sources', {})
    previous_values = {'context_window': previous.get('context_window'), 'max_output_tokens': previous.get('output_target')}
    for field, override, fallback in zip(fields, (context_window, max_output_tokens), (FALLBACK_WINDOW, FALLBACK_OUTPUT)):
        saved_source = previous_sources.get(field)
        saved = previous_values[field]
        if override is None and saved_source == 'manual':
            override = saved
        for source, value in (('manual', override), ('api', metadata.get(field)), ('preset', preset.get(field)),
                              (saved_source, saved), ('temporary', fallback)):
            if value is not None:
                limits[field], sources[field] = value, source
                break
    window, target = (limits[field] for field in fields)
    if sources['max_output_tokens'] == 'manual' and target >= window:
        raise ValueError('最大输出必须小于上下文窗口')
    # Pi reserves the whole generation allowance before projecting input.
    output = min(target, window - max(1, min(8192, window // 2))) if (
        'temporary' in sources.values() or target >= window) else target
    tools = previous_tools if previous_tools is not None else metadata.get('supports_tools')
    if tools is None:
        tools = preset.get('supports_tools', False)
    if supports_tools is not None:
        tools = supports_tools
    profile = ModelProfile(**connection, model=name, context_window=window, max_output_tokens=output, supports_tools=tools)
    return profile, {'limit_sources': sources, 'output_target': target, 'max_output_tokens': profile.effective_output_tokens,
                     'context_window': window}


def discover_default(alias, base_url, prefix, default_protocol):
    protocol = os.getenv(f'{prefix}_PROTOCOL') or default_protocol
    credential = f'{prefix}_API_KEY'
    connection = {'endpoint': alias, 'base_url': base_url, 'protocol': protocol, 'credential_env': credential}
    # Validate the configured address before attaching credentials.
    discovered_profile(connection, 'preflight', {})
    try:
        models = fetch_models(base_url, protocol, os.environ[credential])
    except DirectoryUnavailable:
        models = {}
    if not models:
        raise ValueError(f'未能自动发现模型，请在 .env 设置 {prefix}_MODEL 后启动')
    preferred = 'deepseek-flash' if urlsplit(base_url).hostname == 'api.deepseek.com' else None
    name = preferred if preferred in models else next(iter(models))
    return discovered_profile(connection, name, models[name])[0]
