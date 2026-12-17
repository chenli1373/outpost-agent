import asyncio
import json
import socket
from unittest.mock import call, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

from personal_ai.capabilities.network import DEEPSEEK_SEARCH_TOOL, NetworkGateway, WEB_FETCH_TOOL
from personal_ai.domain.calls import ToolCall


def test_batch_returns_partial_results_and_deduplicates_urls():
    good = 'https://example.com/readme'
    missing = 'https://example.com/missing'

    def fetch(url):
        if url == missing:
            raise HTTPError(url, 404, 'Not Found', {}, None)
        return {'url': url, 'content': 'first page'}

    with patch('personal_ai.capabilities.network.DeepSeekNetworkClient', autospec=True) as client:
        request = client.return_value.fetch
        request.side_effect = fetch
        result = asyncio.run(NetworkGateway(deepseek=client.return_value).execute(ToolCall('1', 'web_fetch', {
            'urls': [good, good + '#section', missing], 'max_bytes': 1024,
        }), WEB_FETCH_TOOL))

    assert request.call_count == 2
    request.assert_has_calls([call(good), call(missing)], any_order=True)
    assert result.status == 'ok'
    assert result.summary.index('first page') < result.summary.index('HTTP Error 404')
    assert not result.retryable


def test_batch_rejects_all_addresses_before_dispatch_if_one_is_private():
    with patch('personal_ai.capabilities.network.DeepSeekNetworkClient', autospec=True) as client:
        result = asyncio.run(NetworkGateway(deepseek=client.return_value).execute(ToolCall('1', 'web_fetch', {
            'urls': ['https://example.com', 'http://127.0.0.1/'],
        }), WEB_FETCH_TOOL))
    client.return_value.fetch.assert_not_called()
    assert result.status == 'failed' and not result.retryable
    assert '私有网络' in result.summary


def test_hostname_with_any_private_address_is_rejected_before_connecting(monkeypatch):
    import socket
    import pytest
    from personal_ai.capabilities.network import _connect_public

    records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, 443))
               for ip in ('93.184.216.34', '127.0.0.1')]
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args, **kwargs: records)
    with patch('personal_ai.capabilities.network.socket.socket') as create_socket:
        with pytest.raises(ValueError, match='私有网络'):
            _connect_public(('example.com', 443), 1)
    create_socket.assert_not_called()



@pytest.mark.parametrize(('bypass', 'proxied'), [('', True), ('example.com', False)])
def test_https_fetch_respects_proxy_and_no_proxy(monkeypatch, bypass, proxied):
    from personal_ai.capabilities import network

    monkeypatch.setenv('https_proxy', 'http://127.0.0.1:7897')
    monkeypatch.setenv('no_proxy', bypass)
    with patch.object(network, 'HTTPSConnection') as origin, patch.object(network, 'HTTPConnection') as proxy:
        response = origin.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.getheader.return_value = 'text/plain'
        response.read1.return_value = b''
        network.fetch_bytes('https://example.com/start', 2048)
        origin.assert_called_once()
        assert origin.call_args.args == ('example.com', None)
        connect = origin.return_value._create_connection
        if proxied:
            records = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('93.184.216.34', 443))]
            with patch.object(network.socket, 'getaddrinfo', return_value=records):
                assert connect(('example.com', 443), 1) is proxy.return_value.sock
            assert proxy.call_args.args == ('127.0.0.1', 7897)
            proxy.return_value.set_tunnel.assert_called_once_with('93.184.216.34', 443)
        else:
            assert connect is network._connect_public
            proxy.assert_not_called()


def test_proxy_rejects_private_dns_target_before_opening_tunnel(monkeypatch):
    from personal_ai.capabilities import network

    proxy_url = urlsplit('http://127.0.0.1:7897')
    records = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', (ip, 443))
               for ip in ('93.184.216.34', '127.0.0.1')]
    monkeypatch.setattr(network.socket, 'getaddrinfo', lambda *args, **kwargs: records)
    with patch.object(network, 'HTTPConnection') as proxy, pytest.raises(ValueError, match='私有网络'):
        network._connect_through_proxy(proxy_url, ('example.com', 443), 1)
    proxy.assert_not_called()


def test_redirect_to_private_address_is_blocked_before_opening_connection():
    import pytest
    from personal_ai.capabilities.network import fetch_bytes

    with patch('personal_ai.capabilities.network.HTTPSConnection') as connection:
        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status = 302
        response.getheader.return_value = 'http://169.254.169.254/example'
        with pytest.raises(ValueError, match='私有网络'):
            fetch_bytes('https://example.com/start', 2048)
        connection.assert_called_once()
        connection.return_value.close.assert_called_once()


def test_skill_archive_download_keeps_binary_and_bounds_size():
    from io import BytesIO

    from personal_ai.capabilities.network import fetch_bytes

    with patch('personal_ai.capabilities.network.HTTPSConnection') as connection:
        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.getheader.return_value = 'application/zip'
        response.read1.side_effect = BytesIO(b'x' * 50).read1
        source, data = fetch_bytes('https://example.com/', 8, direct=True)
    assert source['content_type'] == 'application/zip'
    assert data == b'x' * 9


@pytest.mark.parametrize(('binding', 'arguments', 'endpoint', 'payload', 'response_data'), [
    (DEEPSEEK_SEARCH_TOOL, {'query': '最新发布'}, '/v1/tools/search',
     {'query': '最新发布', 'need_content': False}, {'results': [{'url': 'https://example.com/'}]}),
    (WEB_FETCH_TOOL, {'url': 'https://example.com/'}, '/v1/tools/fetch',
     {'url': 'https://example.com/'}, {'url': 'https://example.com/', 'content': '公开正文'}),
])
def test_network_gateway_loads_deepseek_key_and_uses_official_endpoint(
    monkeypatch, binding, arguments, endpoint, payload, response_data,
):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture-official-key')
    monkeypatch.setenv('DEEPSEEK_API_BASE', 'https://other.example')
    monkeypatch.setenv('RELAY_API_KEY', 'fixture-relay-key')
    monkeypatch.setenv('RELAY_BASE_URL', 'https://relay.example/v1')
    with patch('personal_ai.capabilities.network.HTTPSConnection') as connection:
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(response_data).encode()
        gateway = NetworkGateway.from_environment()
        result = asyncio.run(gateway.execute(ToolCall('1', binding.pi_name, arguments), binding))
    assert result.status == 'ok'
    if binding == WEB_FETCH_TOOL:
        assert '公开正文' in result.summary
    connection.assert_called_once_with('api.deepseek.com', 443, timeout=30)
    method, actual_endpoint = connection.return_value.request.call_args.args
    request = connection.return_value.request.call_args.kwargs
    assert (method, actual_endpoint, json.loads(request['body'])) == ('POST', endpoint, payload)
    assert request['headers']['Authorization'] == 'Bearer fixture-official-key'


def test_network_gateway_uses_deepseek_search_without_local_fallback():
    from personal_ai.capabilities.network import (
        DEEPSEEK_SEARCH_TOOL, NetworkGateway,
    )
    from personal_ai.domain.calls import ToolCall

    class Client:
        def search(self, query, *, need_content=False):
            assert query == '资料'
            assert need_content is True
            return {'results': [{'title': '资料', 'url': 'https://example.com', 'content': '正文'}]}

    import asyncio
    result = asyncio.run(NetworkGateway(deepseek=Client()).execute(
        ToolCall('call-1', 'web_search', {'query': '资料', 'need_content': True}), DEEPSEEK_SEARCH_TOOL))
    assert result.status == 'ok'
    assert result.data['results'][0]['content'] == '正文'
    assert 'DeepSeek 官方搜索结果' in result.summary


@pytest.mark.parametrize(('binding', 'arguments'), [
    (DEEPSEEK_SEARCH_TOOL, {'query': '资料'}),
    (WEB_FETCH_TOOL, {'url': 'https://example.com/'}),
])
@pytest.mark.parametrize('key', [None, '  '])
def test_network_gateway_reports_missing_deepseek_configuration(monkeypatch, binding, arguments, key):
    if key is None:
        monkeypatch.delenv('DEEPSEEK_API_KEY', raising=False)
    else:
        monkeypatch.setenv('DEEPSEEK_API_KEY', key)
    monkeypatch.setenv('RELAY_API_KEY', 'fixture-relay-key')
    with (patch('personal_ai.capabilities.network.HTTPSConnection') as connection,
          patch('personal_ai.capabilities.network.fetch_bytes') as download):
        result = asyncio.run(NetworkGateway.from_environment().execute(
            ToolCall('1', binding.pi_name, arguments), binding))
    connection.assert_not_called()
    download.assert_not_called()
    assert result.status == 'failed'
    assert '.env' in result.summary and 'DEEPSEEK_API_KEY' in result.summary


def test_deepseek_uses_desktop_proxy_only_before_post(monkeypatch):
    from personal_ai.capabilities import network
    from unittest.mock import MagicMock
    monkeypatch.setattr(network, 'getproxies', lambda: {})
    monkeypatch.setattr(network, 'proxy_bypass', lambda host: False)
    direct, proxy = MagicMock(), MagicMock()
    direct.connect.side_effect = ConnectionResetError()
    proxy.getresponse.return_value.status = 200
    proxy.getresponse.return_value.read.return_value = b'{"results":[]}'
    with patch.object(network, 'HTTPSConnection', side_effect=[direct, proxy]), \
         patch.object(network, '_desktop_proxy', return_value=('127.0.0.1', 7897)):
        assert network.DeepSeekNetworkClient('fixture').search('test') == {'results': []}
    direct.request.assert_not_called()
    proxy.set_tunnel.assert_called_once_with('api.deepseek.com', 443)
    assert proxy.request.call_count == 1


@pytest.mark.parametrize('stage', ['certificate', 'response', 'bypass'])
def test_deepseek_does_not_switch_proxy_on_unsafe_replay(monkeypatch, stage):
    import ssl
    from personal_ai.capabilities import network
    monkeypatch.setattr(network, 'getproxies', lambda: {})
    monkeypatch.setattr(network, 'proxy_bypass', lambda host: stage == 'bypass')
    with patch.object(network, 'HTTPSConnection') as http, patch.object(network, '_desktop_proxy') as desktop:
        if stage == 'response':
            http.return_value.getresponse.side_effect = TimeoutError()
        else:
            http.return_value.connect.side_effect = ssl.SSLCertVerificationError() if stage == 'certificate' else TimeoutError()
        with pytest.raises(OSError):
            network.DeepSeekNetworkClient('fixture').search('test')
        desktop.assert_not_called()
        assert http.call_count == 1


def test_not_found_has_actionable_advice_and_does_not_expose_upstream_body():
    from personal_ai.capabilities import network
    with patch.object(network, 'DeepSeekNetworkClient', autospec=True) as client:
        client.return_value.fetch.side_effect = HTTPError('https://example.org', 404, 'not-for-display', {}, None)
        result = asyncio.run(NetworkGateway(deepseek=client.return_value).execute(
            ToolCall('id', 'web_fetch', {'url': 'https://example.org/a'}), WEB_FETCH_TOOL))
    assert not result.retryable and 'not-for-display' not in result.summary and '换原始来源' in result.summary
    assert result.data['missing_urls'] == ['https://example.org/a']
    assert network.fetch_identity('https://example.org/a?utm_campaign=foo#1') == network.fetch_identity('https://example.org/a')
    assert network.fetch_identity('https://example.org/a?id=1') != network.fetch_identity('https://example.org/a?id=2')


@pytest.mark.parametrize('target', ['api.github.com', 'raw.githubusercontent.com', 'www.anthropic.com',
                                    'help.openai.com', 'ai.google.dev', 'blog.google'])
def test_prefer_local_proxy_for_foreign_site(monkeypatch, target):
    from personal_ai.capabilities import network
    monkeypatch.setattr(network, 'getproxies', lambda: {})
    monkeypatch.setattr(network, 'proxy_bypass', lambda host: False)
    assert network._web_target({'query': f'site:{target} 说明'}) == target
    assert not network._preferred_host(target + '.example.org')
    with patch.object(network, 'HTTPSConnection') as http, \
         patch.object(network, '_desktop_proxy', return_value=('127.0.0.1', 7897)):
        network._connect_deepseek(urlsplit(network.DEEPSEEK_API_BASE), 30, target)
        http.assert_called_once_with('127.0.0.1', 7897, timeout=5)
        http.return_value.set_tunnel.assert_called_once_with('api.deepseek.com', 443)
        assert network._https_proxy(urlsplit(f'https://{target}/')).port == 7897


def test_weekly_search_without_url_and_proxy_failure(monkeypatch):
    from personal_ai.capabilities import network
    from unittest.mock import MagicMock
    monkeypatch.setattr(network, 'getproxies', lambda: {})
    monkeypatch.setattr(network, 'proxy_bypass', lambda host: False)
    proxy, direct = MagicMock(), MagicMock()
    proxy.connect.side_effect = ConnectionRefusedError()
    token = network.weekly_search_proxy.set(True)
    try:
        with patch.object(network, 'HTTPSConnection', side_effect=[proxy, direct]), \
             patch.object(network, '_desktop_proxy', return_value=('127.0.0.1', 7897)):
            assert network._connect_deepseek(urlsplit(network.DEEPSEEK_API_BASE), 30) is direct
            proxy.set_tunnel.assert_called_once_with('api.deepseek.com', 443)
            proxy.request.assert_not_called()
            direct.connect.assert_called_once()
    finally:
        network.weekly_search_proxy.reset(token)


def test_search_compacts_exact_duplicates_preserving_evidence():
    hit = {'url': 'https://example.org/a', 'title': '甲', 'content': '原始正文'}
    result = {'results': [hit, hit.copy(), dict(hit, content='更新正文')]}
    with patch('personal_ai.capabilities.network.DeepSeekNetworkClient', autospec=True) as client:
        client.return_value.search.return_value = result
        output = asyncio.run(NetworkGateway(deepseek=client.return_value).execute(
            ToolCall('1', 'web_search', {'query': '测试'}), DEEPSEEK_SEARCH_TOOL))
    assert len(output.data['results']) == 3
    assert json.loads(output.summary.partition('\n')[2])['results'] == [hit, result['results'][2]]


def test_fetch_truncation_is_explicit_and_keeps_redirect_url():
    with patch('personal_ai.capabilities.network.DeepSeekNetworkClient', autospec=True) as client:
        client.return_value.fetch.return_value = {'url': 'https://example.org/new', 'content': '中文🙂' * 500}
        output = asyncio.run(NetworkGateway(deepseek=client.return_value).execute(
            ToolCall('1', 'web_fetch', {'url': 'https://example.org/old', 'max_bytes': 1024}), WEB_FETCH_TOOL))
    assert 'https://example.org/new' in output.summary and 'https://example.org/old' in output.summary
    assert output.summary.endswith('[网页内容已截断]') and '�' not in output.summary
    assert len(output.summary.partition('\n')[2].encode()) <= 1024


def test_mixed_404_only_charges_new_pages(tmp_path):
    from datetime import datetime, timedelta, timezone
    from personal_ai.adapters.pi.model import PiModelAdapter
    from personal_ai.capabilities import ToolRegistry
    from personal_ai.persistence.database import Store
    from personal_ai.policy import PermissionBroker, PolicyReview
    from personal_ai.runtime import RuntimeStore
    runtime = RuntimeStore(Store(tmp_path / 'test.db'))
    task = runtime.create_task('网页核对', tool_call_limit=3)
    session = runtime.create_session(task)
    permission = PermissionBroker()
    permission.authorize({'network.read'}, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5))
    missing = 'https://example.org/missing'
    first, second = 'https://example.org/a', 'https://example.org/b'
    seen = []

    class Client:
        def fetch(self, url):
            seen.append(url)
            if url == missing:
                raise HTTPError(url, 404, 'Not Found', {}, None)
            return {'url': url, 'content': '正文'}

    adapter = PiModelAdapter(object(), registry=ToolRegistry((WEB_FETCH_TOOL,)))
    adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, policy=PolicyReview(),
                         permission=permission, gateway=NetworkGateway(deepseek=Client()))
    adapter._active_tools = ('web_fetch',)

    async def run():
        async def fetch(key, urls):
            return await adapter._execute_mcp({'id': key, 'tool_call_id': key, 'arguments': {'urls': urls}},
                                              WEB_FETCH_TOOL, asyncio.StreamReader())
        assert (await fetch('first', [first, missing]))['status'] == 'ok'
        assert not (await fetch('invalid', [missing, 'http://127.0.0.1/']))['allowed']
        result = await fetch('next', [missing + '#part', second])
        assert '已跳过' in result['text'] and result['text'].count(second) == 1
        assert '404' in (await fetch('again', [missing]))['reason']
    asyncio.run(run())
    assert sorted(seen) == sorted([first, missing, second])
    assert runtime.task(task)['tool_calls'] == 3


def test_search_duplicates_never_promote_an_unapproved_source():
    hit = {'url': 'https://example.org/approved', 'content': '有正文' * 100}
    extra = {'url': 'https://example.org/eleven', 'content': '第十一项'}
    result = {'results': [hit] * 10 + [extra]}
    with patch('personal_ai.capabilities.network.DeepSeekNetworkClient', autospec=True) as client:
        client.return_value.search.return_value = result
        output = asyncio.run(NetworkGateway(deepseek=client.return_value).execute(
            ToolCall('1', 'web_search', {'query': '测试'}), DEEPSEEK_SEARCH_TOOL))
    shown = json.loads(output.summary.partition('\n')[2])['results']
    assert shown[10] == extra and shown[0] == hit and extra not in shown[:10]
    assert output.summary.count(hit['content']) == 1
    assert output.data == result


def test_long_search_model_view_preserves_urls_content_and_original():
    from personal_ai.capabilities.network import search_model_view
    hit = {'url': 'https://example.org/', 'summary': 'a' * 9000, 'content': '正文' * 600}
    original = '外部资料\n' + json.dumps({'results': [hit]}, ensure_ascii=False)
    shown = search_model_view(original)
    entry = json.loads(shown.partition('\n')[2])['results'][0]
    assert entry['summary'].endswith('[摘要节选]') and len(shown) < len(original)
    assert entry['content'] == hit['content'] and entry['url'] == hit['url']
    assert json.loads(original.partition('\n')[2])['results'][0] == hit
    assert search_model_view('短摘要') == '短摘要'
