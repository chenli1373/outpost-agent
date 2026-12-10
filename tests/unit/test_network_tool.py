import asyncio
from unittest.mock import patch

from personal_ai.capabilities.network import NetworkGateway, WEB_FETCH_TOOL
from personal_ai.domain.calls import ToolCall


def test_network_tool_rejects_private_urls():
    result = asyncio.run(NetworkGateway().execute(ToolCall('1', 'web_fetch', {'url': 'http://127.0.0.1/'}), WEB_FETCH_TOOL))
    assert result.status == 'failed'
    assert '私有网络' in result.summary or '本机' in result.summary


def test_network_tool_returns_source_and_body():
    with patch('personal_ai.capabilities.network._fetch', return_value={
        'url': 'https://example.com', 'status': 200, 'content_type': 'text/html',
        'text': 'hello', 'truncated': False,
    }):
        result = asyncio.run(NetworkGateway().execute(
            ToolCall('1', 'web_fetch', {'url': 'https://example.com'}), WEB_FETCH_TOOL))
    assert result.status == 'ok'
    assert result.data['url'] == 'https://example.com'
    assert 'hello' in result.summary
