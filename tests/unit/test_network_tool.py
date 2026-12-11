import asyncio
import socket
from unittest.mock import call, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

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


def test_batch_returns_partial_results_and_deduplicates_urls_with_shared_limit():
    good = 'https://example.com/readme'
    missing = 'https://example.com/missing'

    def fetch(url, limit):
        if url == missing:
            raise HTTPError(url, 404, 'Not Found', {}, None)
        return {'url': url, 'status': 200, 'text': 'first page', 'truncated': False}

    with patch('personal_ai.capabilities.network._fetch', side_effect=fetch) as request:
        result = asyncio.run(NetworkGateway().execute(ToolCall('1', 'web_fetch', {
            'urls': [good, good + '#section', missing], 'max_bytes': 1024,
        }), WEB_FETCH_TOOL))

    assert request.call_count == 2
    request.assert_has_calls([call(good, 512), call(missing, 512)], any_order=True)
    assert result.status == 'ok'
    assert result.summary.index('first page') < result.summary.index('HTTP Error 404')
    assert '请勿重试相同请求' in result.summary


def test_batch_rejects_all_addresses_before_dispatch_if_one_is_private():
    with patch('personal_ai.capabilities.network._fetch') as request:
        result = asyncio.run(NetworkGateway().execute(ToolCall('1', 'web_fetch', {
            'urls': ['https://example.com', 'http://127.0.0.1/'],
        }), WEB_FETCH_TOOL))
    request.assert_not_called()
    assert result.status == 'failed' and not result.retryable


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


def test_fetch_extracts_main_content_and_resolves_links_from_final_url():
    from personal_ai.capabilities.network import _fetch

    html = b'''<html><head><style>.background {color:red}</style></head><body>
    <p>cookie banner</p><nav>navigation</nav>
    <script>'''+ b'x' * 3000 + b'''</script><main><h1>Agent Skills</h1>
    <p>Read the <a href="skills/pdf/SKILL.md">PDF skill</a>.</p>
    <div hidden><div>hidden text</div></div><p aria-hidden="true">hidden aria text</p>
    <p style="display: none !important">hidden style text</p>
    <a href="javascript:void(0)">unsupported link</a>
    </main><footer>footer</footer></body></html>'''
    source = {'url': 'https://example.com/repo/', 'status': 200, 'content_type': 'text/html; charset=UTF-8'}
    with patch('personal_ai.capabilities.network.fetch_bytes', return_value=(source, html)) as download:
        result = _fetch('https://example.org/start', 1024)
    assert download.call_args.kwargs['html_limit'] > 1024
    assert result['url'] == source['url'] and result['format'] == 'extracted_text'
    assert 'Agent Skills' in result['text']
    assert 'PDF skill (https://example.com/repo/skills/pdf/SKILL.md)' in result['text']
    assert all(fragment not in result['text'] for fragment in (
        'hidden', 'cookie banner', 'navigation', 'footer', 'javascript:', '<script>'))
    assert not result['truncated']


def test_fetch_preserves_markdown_and_caps_extracted_html_at_utf8_boundary():
    from personal_ai.capabilities.network import _fetch

    source = {'url': 'https://example.com/', 'status': 200, 'content_type': 'text/plain'}
    markdown = '# Skill\n\n- 文档\n'
    with patch('personal_ai.capabilities.network.fetch_bytes', return_value=(source, markdown.encode())):
        assert _fetch(source['url'], 1024)['text'] == markdown
    source['content_type'] = 'text/html'
    with patch('personal_ai.capabilities.network.fetch_bytes',
               return_value=(source, ('<article>' + '文' * 500 + '</article>').encode())):
        result = _fetch(source['url'], 1024)
    assert result['truncated'] and result['text'] == '文' * 341


def test_fetch_limits_html_download_separately_and_preserves_binary_download():
    from io import BytesIO

    from personal_ai.capabilities.network import fetch_bytes

    url = 'https://example.com/'
    for content_type, kwargs, expected in (
        ('text/html', {'html_limit': 16}, 17),
        ('application/zip', {'direct': True}, 9),
        ('text/plain', {'html_limit': 16}, 9),
    ):
        with patch('personal_ai.capabilities.network.HTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = content_type
            response.read1.side_effect = BytesIO(b'x' * 50).read1
            source, data = fetch_bytes(url, 8, **kwargs)
        assert source['content_type'] == content_type
        assert len(data) == expected


def test_fetch_keeps_html_prefix_if_only_extra_download_times_out():
    from personal_ai.capabilities.network import _fetch

    with patch('personal_ai.capabilities.network.HTTPSConnection') as connection:
        response = connection.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.getheader.return_value = 'text/html'
        response.read1.side_effect = [b'<main>Readable text</main>' + b' ' * 1024, TimeoutError()]
        result = _fetch('https://example.com/', 1024)
    assert result['text'] == 'Readable text'
    assert result['truncated'] and result['read_timed_out']
