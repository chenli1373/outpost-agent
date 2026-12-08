import asyncio
from contextlib import suppress
import inspect
import json
import os
from typing import Awaitable, Callable

from ..registry import PiToolBinding
from ..schemas import validate_mcp_arguments
from .registry import McpServerSpec, McpTool, McpToolSnapshot
from ...domain.calls import ToolCall, ToolResult


EventSink = Callable[[str, dict], Awaitable[None] | None]
PROTOCOL_VERSION = '2025-06-18'
MAX_TOOL_PAGES = 64
INHERITED_ENV = ('HOME', 'LOGNAME', 'PATH', 'SHELL', 'TERM', 'USER')


class McpError(RuntimeError):
    pass


class McpSchemaChanged(McpError):
    pass


class McpRequestTimeout(McpError):
    pass


class McpClient:
    """Small stdio MCP client for one explicitly registered local server."""

    def __init__(self, spec: McpServerSpec, *, event_sink: EventSink | None = None, timeout=30,
                 expected_snapshot: McpToolSnapshot | None = None):
        self.spec = spec
        self.event_sink = event_sink
        self.timeout = timeout
        self.expected_snapshot = expected_snapshot
        self.process: asyncio.subprocess.Process | None = None
        self.snapshot: McpToolSnapshot | None = None
        self._next_id = 0
        self._request_lock = asyncio.Lock()
        self._call_lock = asyncio.Lock()

    async def start(self) -> McpToolSnapshot:
        if self.process is not None:
            raise McpError('MCP client is already started')
        env = {key: value for key in INHERITED_ENV
               if (value := os.getenv(key)) is not None and not value.startswith('()')}
        env.update(self.spec.env)
        self.process = await asyncio.create_subprocess_exec(
            self.spec.command, *self.spec.args, cwd=self.spec.cwd, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await self._emit('mcp_started', {'server': self.spec.name, 'version': self.spec.version})
            initialized = await self._request('initialize', {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {},
                'clientInfo': {'name': 'personal-ai', 'version': '0.1.0'},
            })
            if not isinstance(initialized, dict) or initialized.get('protocolVersion') != PROTOCOL_VERSION:
                raise McpError('MCP server returned an unsupported protocol version')
            capabilities = initialized.get('capabilities')
            if not isinstance(capabilities, dict) or not isinstance(capabilities.get('tools'), dict):
                raise McpError('MCP server did not advertise tool support')
            await self._notify('notifications/initialized', {})
            tools = await self._list_tools()
            snapshot = McpToolSnapshot.from_tools(self.spec, tools)
            expected = self.expected_snapshot
            if expected is not None and (snapshot.server, snapshot.version, snapshot.fingerprint) != (
                    expected.server, expected.version, expected.fingerprint):
                await self._emit('mcp_schema_changed', {
                    'server': self.spec.name, 'expected': expected.fingerprint, 'observed': snapshot.fingerprint,
                })
                raise McpSchemaChanged('MCP server does not match the frozen tool snapshot')
            self.snapshot = snapshot
            await self._emit('mcp_schema_snapshot', {
                'server': self.spec.name, 'version': self.spec.version,
                'tool_count': len(tools), 'fingerprint': self.snapshot.fingerprint,
            })
            return self.snapshot
        except BaseException:
            await self.close()
            raise

    async def call_tool(self, name: str, arguments: dict):
        async with self._call_lock:
            if self.process is None:
                raise McpError('MCP client is not started')
            snapshot = self.snapshot
            if snapshot is None:
                raise McpSchemaChanged('MCP tool snapshot is unavailable before dispatch')
            tool = next((tool for tool in snapshot.tools if tool.name == name), None)
            if tool is None:
                raise McpError(f'MCP tool is not in the schema snapshot: {name}')
            if tool.risk_level == 'unclassified':
                raise McpError('MCP tool is not approved by local configuration')
            if error := validate_mcp_arguments(arguments, tool.input_schema):
                raise McpError(error)
            try:
                current = McpToolSnapshot.from_tools(self.spec, await self._list_tools())
                if current.fingerprint != snapshot.fingerprint:
                    self.snapshot = None
                    await self._emit('mcp_schema_changed', {
                        'server': self.spec.name, 'expected': snapshot.fingerprint, 'observed': current.fingerprint,
                    })
                    raise McpSchemaChanged('MCP tool snapshot changed before dispatch')
                await self._emit('mcp_tool_call_started', {'server': self.spec.name, 'tool': name})
                result = await self._request('tools/call', {'name': name, 'arguments': arguments})
                if (not isinstance(result, dict) or not isinstance(result.get('content'), list)
                        or ('isError' in result and not isinstance(result['isError'], bool))
                        or any(not isinstance(item, dict) or not isinstance(item.get('type'), str)
                               or (item['type'] == 'text' and not isinstance(item.get('text'), str))
                               for item in result['content'])):
                    raise McpError('MCP server returned an invalid tool result')
            except McpSchemaChanged:
                raise
            except asyncio.CancelledError:
                self.snapshot = None
                await self._emit('mcp_tool_call_cancelled', {'server': self.spec.name, 'tool': name})
                raise
            except Exception as error:
                await self._emit('mcp_tool_call_failed', {
                    'server': self.spec.name, 'tool': name, 'error': type(error).__name__,
                    **({'reason': 'timeout'} if isinstance(error, McpRequestTimeout) else {}),
                })
                raise
            await self._emit('mcp_tool_call_finished', {
                'server': self.spec.name, 'tool': name, 'is_error': bool(result.get('isError')),
            })
            return result

    def bindings(self):
        if self.snapshot is None:
            raise McpError('MCP client is not started')
        return tuple(
            PiToolBinding(
                pi_name=tool.capability,
                capability=tool.capability,
                risk_level=tool.risk_level,
                side_effect='none',
                default_approval='policy_required', adapter='mcp', target=tool.name,
                server=self.spec.name, input_schema=tool.input_schema, description=tool.description,
            )
            for tool in self.snapshot.tools
            if tool.risk_level != 'unclassified'
        )

    async def close(self):
        process, self.process = self.process, None
        self.snapshot = None
        if process is None:
            return
        process.stdin.close()

        async def drain_and_wait():
            async with self._request_lock:
                while await process.stdout.read(65536):
                    pass
            await process.wait()

        for stop in (None, process.terminate, process.kill):
            if stop is not None:
                with suppress(ProcessLookupError):
                    stop()
            try:
                await asyncio.wait_for(drain_and_wait(), self.timeout)
                break
            except TimeoutError:
                if stop == process.kill:
                    raise McpError('MCP server did not close its response stream') from None
        await self._emit('mcp_closed', {'server': self.spec.name})

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        await self.close()

    async def _list_tools(self):
        tools = []
        params = {}
        seen = set()
        try:
            async with asyncio.timeout(self.timeout):
                for _ in range(MAX_TOOL_PAGES):
                    page = await self._request('tools/list', params)
                    if not isinstance(page, dict) or not isinstance(page.get('tools'), list):
                        raise McpError('MCP server returned an invalid tool list')
                    tools.extend(self._tool_from_payload(item) for item in page['tools'])
                    if 'nextCursor' not in page:
                        if len({tool.name for tool in tools}) != len(tools):
                            raise McpError('MCP tool listing contains duplicate names')
                        return tools
                    cursor = page['nextCursor']
                    if not isinstance(cursor, str) or cursor in seen:
                        raise McpError('MCP server returned an invalid or repeated tool cursor')
                    seen.add(cursor)
                    params = {'cursor': cursor}
        except TimeoutError as error:
            self.snapshot = None
            raise McpRequestTimeout('MCP tool discovery timed out') from error
        raise McpError('MCP tool discovery exceeded the page limit')

    async def _request(self, method, params):
        async with self._request_lock:
            self._next_id += 1
            request_id = self._next_id
            try:
                async with asyncio.timeout(self.timeout):
                    await self._send({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
                    while True:
                        response = await self._read()
                        if response.get('id') != request_id:
                            continue
                        if 'error' in response:
                            raise McpError(response['error'].get('message', 'MCP request failed'))
                        return response.get('result', {})
            except TimeoutError as error:
                self.snapshot = None
                raise McpRequestTimeout('MCP server response timed out') from error

    async def _notify(self, method, params):
        await self._send({'jsonrpc': '2.0', 'method': method, 'params': params})

    async def _send(self, payload):
        if self.process is None or self.process.stdin is None:
            raise McpError('MCP client is not started')
        self.process.stdin.write((json.dumps(payload, ensure_ascii=False) + '\n').encode())
        await self.process.stdin.drain()

    async def _read(self):
        if self.process is None or self.process.stdout is None:
            raise McpError('MCP client is not started')
        line = await self.process.stdout.readline()
        if not line:
            raise McpError('MCP server closed its response stream')
        try:
            return json.loads(line)
        except json.JSONDecodeError as error:
            raise McpError('MCP server returned invalid JSON-RPC') from error

    @staticmethod
    def _tool_from_payload(payload):
        if not isinstance(payload, dict):
            raise McpError('MCP server returned an invalid tool definition')
        name = payload.get('name')
        if not isinstance(name, str) or not name.strip() or ':' in name:
            raise McpError('MCP tool schema has no valid name')
        schema = payload.get('inputSchema')
        if not isinstance(schema, dict) or schema.get('type') != 'object':
            raise McpError(f'MCP tool schema is invalid: {name}')
        return McpTool(
            server='', name=name, description=payload.get('description', ''), input_schema=schema,
        )

    async def _emit(self, event_type, detail):
        if self.event_sink is None:
            return
        result = self.event_sink(event_type, detail)
        if inspect.isawaitable(result):
            await result


class McpToolGateway:
    """Maps registered MCP tools into the shared Runtime ToolGateway contract."""

    def __init__(self, clients: dict[str, McpClient]):
        self.clients = clients

    async def execute(self, call: ToolCall, binding: PiToolBinding) -> ToolResult:
        client = self.clients.get(binding.server)
        if client is None or binding.adapter != 'mcp':
            return ToolResult('denied', 'mcp_client_not_registered')
        if client.snapshot is None or binding not in client.bindings():
            return ToolResult('denied', 'mcp_tool_snapshot_mismatch')
        try:
            result = await client.call_tool(binding.target or call.name, call.arguments)
        except McpSchemaChanged:
            return ToolResult('denied', 'mcp_tool_snapshot_mismatch')
        except McpRequestTimeout:
            return ToolResult('timeout', 'mcp_request_timeout', side_effect=binding.side_effect)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return ToolResult('failed', str(error), retryable=False, side_effect=binding.side_effect)
        summary = '\n'.join(item['text'] for item in result['content'] if item['type'] == 'text')
        status = 'failed' if result.get('isError') else 'ok'
        return ToolResult(status, summary, data=result, side_effect=binding.side_effect)
