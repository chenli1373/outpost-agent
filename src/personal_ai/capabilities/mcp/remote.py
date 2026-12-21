"""Minimal Streamable HTTP MCP client.

The remote client deliberately has the same narrow interface as the stdio
client. It does not persist credentials and only exposes tools frozen by the
current Outpost run.
"""
from __future__ import annotations

import asyncio
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .adapter import MAX_TOOL_PAGES, PROTOCOL_VERSION, McpClient, McpError, McpRequestTimeout
from ..schemas import validate_mcp_arguments
from .registry import McpServerSpec, McpToolSnapshot


class McpRemoteClient:
    def __init__(self, spec: McpServerSpec, *, event_sink=None, timeout=30,
                 expected_snapshot: McpToolSnapshot | None = None):
        if not spec.endpoint:
            raise McpError('远程 MCP Server 缺少 endpoint')
        self.spec = spec
        self.event_sink = event_sink
        self.timeout = timeout
        self.expected_snapshot = expected_snapshot
        self.snapshot = None
        self._next_id = 0
        self._session_id = None
        self._lock = asyncio.Lock()
        self._call_lock = asyncio.Lock()

    async def _emit(self, event_type, detail):
        if self.event_sink is None:
            return
        result = self.event_sink(event_type, detail)
        if asyncio.iscoroutine(result):
            await result

    async def _request(self, method, params):
        async with self._lock:
            self._next_id += 1
            payload = json.dumps({'jsonrpc': '2.0', 'id': self._next_id, 'method': method,
                                  'params': params}, ensure_ascii=False).encode()
            try:
                result, session_id = await asyncio.to_thread(self._post, payload, True)
            except TimeoutError as error:
                raise McpRequestTimeout('MCP 远程请求超时') from error
            except (HTTPError, URLError, OSError, ValueError) as error:
                raise McpError('MCP 远程请求失败') from error
            if session_id:
                self._session_id = session_id
            if not isinstance(result, dict):
                raise McpError('MCP 远程响应不是 JSON 对象')
            if 'error' in result:
                error = result['error']
                raise McpError(error.get('message', 'MCP request failed')
                               if isinstance(error, dict) else 'MCP request failed')
            return result.get('result', {})

    async def _notify(self, method, params):
        async with self._lock:
            payload = json.dumps({'jsonrpc': '2.0', 'method': method, 'params': params},
                                 ensure_ascii=False).encode()
            try:
                _, session_id = await asyncio.to_thread(self._post, payload, False)
            except TimeoutError as error:
                raise McpRequestTimeout('MCP 远程通知超时') from error
            except (HTTPError, URLError, OSError, ValueError) as error:
                raise McpError('MCP 远程通知失败') from error
            if session_id:
                self._session_id = session_id

    def _post(self, payload, expect_response):
        headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        if self._session_id:
            headers['Mcp-Session-Id'] = self._session_id
        if self.spec.auth_env:
            token = os.getenv(self.spec.auth_env)
            if not token:
                raise McpError('MCP 远程 Server 凭据环境变量未配置')
            headers['Authorization'] = f'Bearer {token}'
        request = Request(self.spec.endpoint, data=payload, method='POST', headers=headers)
        with urlopen(request, timeout=self.timeout) as response:
            session_id = response.headers.get('Mcp-Session-Id')
            body = response.read()
        if not body:
            if expect_response:
                raise ValueError('MCP 远程响应为空')
            return None, session_id
        # JSON is the required first transport; SSE envelopes are accepted when
        # a server uses a single data event for the JSON-RPC response.
        text = body.decode('utf-8')
        if text.lstrip().startswith('data:'):
            text = next((line[5:].strip() for line in text.splitlines() if line.startswith('data:')), '')
        return json.loads(text), session_id

    async def start(self):
        await self._emit('mcp_started', {'server': self.spec.name, 'version': self.spec.version, 'transport': 'http'})
        try:
            initialized = await self._request('initialize', {
                'protocolVersion': PROTOCOL_VERSION, 'capabilities': {},
                'clientInfo': {'name': 'personal-ai', 'version': '0.1.0'},
            })
            if not isinstance(initialized, dict) or initialized.get('protocolVersion') != PROTOCOL_VERSION:
                raise McpError('MCP 远程 Server 返回了不支持的协议版本')
            capabilities = initialized.get('capabilities')
            if not isinstance(capabilities, dict) or not isinstance(capabilities.get('tools'), dict):
                raise McpError('MCP 远程 Server 未声明工具能力')
            await self._notify('notifications/initialized', {})
            tools = await self._list_tools()
            snapshot = McpToolSnapshot.from_tools(self.spec, tools)
            if self.expected_snapshot is not None and (snapshot.server, snapshot.version, snapshot.fingerprint) != (
                    self.expected_snapshot.server, self.expected_snapshot.version, self.expected_snapshot.fingerprint):
                await self._emit('mcp_schema_changed', {
                    'server': self.spec.name, 'expected': self.expected_snapshot.fingerprint,
                    'observed': snapshot.fingerprint,
                })
                raise McpError('MCP 远程工具快照发生变化')
            self.snapshot = snapshot
            await self._emit('mcp_schema_snapshot', {'server': self.spec.name, 'version': self.spec.version,
                                                     'tool_count': len(tools), 'fingerprint': snapshot.fingerprint})
            return snapshot
        except BaseException:
            await self.close()
            raise

    async def _list_tools(self):
        tools, cursor, seen = [], None, set()
        for _ in range(MAX_TOOL_PAGES):
            params = {} if cursor is None else {'cursor': cursor}
            result = await self._request('tools/list', params)
            if not isinstance(result, dict) or not isinstance(result.get('tools'), list):
                raise McpError('MCP 远程 Server 返回了无效工具列表')
            for item in result['tools']:
                tool = McpClient._tool_from_payload(item)
                if any(existing.name == tool.name for existing in tools):
                    raise McpError('MCP 远程工具列表包含重复名称')
                tools.append(tool)
            next_cursor = result.get('nextCursor')
            if next_cursor is None:
                return tools
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
                raise McpError('MCP 远程工具 cursor 无效或重复')
            seen.add(next_cursor)
            cursor = next_cursor
        raise McpError('MCP 远程工具发现超过分页上限')

    async def call_tool(self, name, arguments):
        async with self._call_lock:
            if self.snapshot is None:
                raise McpError('MCP 远程工具快照不可用')
            tool = next((item for item in self.snapshot.tools if item.name == name), None)
            if tool is None or tool.risk_level == 'unclassified':
                raise McpError('MCP 工具未被当前运行授权')
            if error := validate_mcp_arguments(arguments, tool.input_schema):
                raise McpError(error)
            await self._emit('mcp_tool_call_started', {'server': self.spec.name, 'tool': name})
            try:
                current = McpToolSnapshot.from_tools(self.spec, await self._list_tools())
                if current.fingerprint != self.snapshot.fingerprint:
                    expected = self.snapshot.fingerprint
                    self.snapshot = None
                    await self._emit('mcp_schema_changed', {
                        'server': self.spec.name, 'expected': expected, 'observed': current.fingerprint,
                    })
                    raise McpError('MCP 远程工具快照发生变化')
                result = await self._request('tools/call', {'name': name, 'arguments': arguments})
                if not isinstance(result, dict) or not isinstance(result.get('content'), list):
                    raise McpError('MCP 远程工具结果无效')
            except BaseException as error:
                await self._emit('mcp_tool_call_failed', {
                    'server': self.spec.name, 'tool': name, 'error': type(error).__name__,
                    **({'reason': 'timeout'} if isinstance(error, McpRequestTimeout) else {}),
                })
                raise
            await self._emit('mcp_tool_call_finished', {'server': self.spec.name, 'tool': name,
                                                        'is_error': bool(result.get('isError'))})
            return result

    def bindings(self):
        if self.snapshot is None:
            raise McpError('MCP 远程客户端尚未启动')
        return McpClient.bindings(self)

    async def close(self):
        self.snapshot = None
        self._session_id = None
        await self._emit('mcp_closed', {'server': self.spec.name, 'transport': 'http'})

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        await self.close()
