"""受控的宿主只读联网能力。"""

import asyncio
import ipaddress
import json
from time import monotonic
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from .registry import PiToolBinding
from ..domain.calls import ToolResult


WEB_FETCH_TOOL = PiToolBinding(
    'web_fetch', 'network.read', 'read', 'none', 'task_authorization', adapter='harness',
    description='读取一个公开 HTTP(S) 网页，返回正文片段和来源信息。不会登录、提交表单或访问本机地址。',
    input_schema={
        'type': 'object',
        'properties': {
            'url': {'type': 'string', 'minLength': 1, 'maxLength': 2048},
            'max_bytes': {'type': 'integer', 'minimum': 1024, 'maximum': 1000000},
        },
        'required': ['url'], 'additionalProperties': False,
    },
)


def _validate_url(value):
    parsed = urlparse(value)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('只允许公开 HTTP(S) URL')
    host = parsed.hostname
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (address.is_private or address.is_loopback or address.is_link_local
                                or address.is_reserved or address.is_multicast):
        raise ValueError('不允许访问本机或私有网络地址')
    return value


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def fetch_bytes(url, limit, *, direct=False, deadline=None):
    request = Request(_validate_url(url), headers={'User-Agent': 'Outpost/1.0'}, method='GET')
    open_url = build_opener(_NoRedirects()).open if direct else urlopen
    timeout = 20 if deadline is None else min(20, deadline - monotonic())
    if timeout <= 0:
        raise TimeoutError('联网读取超过总时限')
    with open_url(request, timeout=timeout) as response:
        data = bytearray()
        while len(data) <= limit:
            chunk = response.read(min(1024 * 1024, limit + 1 - len(data)))
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError('联网读取超过总时限')
            if not chunk:
                break
            data.extend(chunk)
        return ({'url': response.geturl(), 'status': response.status,
                 'content_type': response.headers.get('content-type', '')[:200]}, bytes(data))


def _fetch(url, limit):
    source, data = fetch_bytes(url, limit)
    return source | {'text': data[:limit].decode('utf-8', errors='replace'), 'truncated': len(data) > limit}


class NetworkGateway:
    def __init__(self, fallback=None):
        self.fallback = fallback

    async def execute(self, call, binding):
        if binding != WEB_FETCH_TOOL:
            if self.fallback is None:
                return ToolResult('failed', '联网工具未注册')
            return await self.fallback.execute(call, binding)
        if set(call.arguments) - {'url', 'max_bytes'} or 'url' not in call.arguments:
            return ToolResult('failed', '联网工具参数无效')
        try:
            url = _validate_url(call.arguments['url'])
            limit = call.arguments.get('max_bytes', 200_000)
            if type(limit) is not int or not 1024 <= limit <= 1_000_000:
                return ToolResult('failed', 'max_bytes 必须在 1024 到 1000000 之间')
            result = await asyncio.to_thread(_fetch, url, limit)
        except Exception as error:
            return ToolResult('failed', f'读取网页失败：{type(error).__name__}：{error}', retryable=True)
        summary = json.dumps({key: value for key, value in result.items() if key != 'text'}, ensure_ascii=False)
        return ToolResult('ok', summary + '\n\n' + result['text'], data=result)
