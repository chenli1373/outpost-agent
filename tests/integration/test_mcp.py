import asyncio
import json
import os
import sys
from datetime import datetime, timezone

import pytest

from personal_ai.capabilities import ToolRegistry
from personal_ai.capabilities.mcp import McpClient, McpError, McpRegistry, McpServerSpec, McpToolGateway
from personal_ai.domain.calls import ToolCall
from personal_ai.policy import PermissionBroker, PolicyReview


FAKE_SERVER = r'''
import json
import os
import sys
import time
from pathlib import Path

if os.environ.get('MCP_TEST_VERBOSE') == '1':
    sys.stderr.write('local diagnostic\n' * 65536)

for line in sys.stdin:
    request = json.loads(line)
    method = request.get('method')
    if method == 'notifications/initialized':
        continue
    if method == 'initialize':
        result = {'protocolVersion': os.environ.get('MCP_TEST_VERSION', '2025-06-18'),
                  'capabilities': {} if os.environ.get('MCP_TEST_NO_TOOLS') else {'tools': {}},
                  'serverInfo': {'name': 'fake', 'version': '1'}}
    elif method == 'tools/list':
        result = {'tools': [{'name': 'echo', 'description': 'Echo input',
                             'inputSchema': {'type': 'object', 'properties': {
                                 'text': {'type': 'integer' if Path('changed-schema').exists() else 'string'}}},
                             'riskLevel': 'read', 'capability': 'document.read'}]}
        if os.environ.get('MCP_TEST_NO_SCHEMA'):
            del result['tools'][0]['inputSchema']
        if schema := os.environ.get('MCP_TEST_SCHEMA'):
            result['tools'][0]['inputSchema'] = json.loads(schema)
        pagination = os.environ.get('MCP_TEST_PAGINATION')
        cursor = request['params'].get('cursor')
        if pagination == 'unbounded':
            result = {'tools': [], 'nextCursor': str(request['id'])}
        elif pagination and cursor is None:
            result['nextCursor'] = 'opaque page / 2'
        elif pagination:
            assert cursor == 'opaque page / 2'
            if pagination == 'repeated':
                result = {'tools': [], 'nextCursor': cursor}
            elif pagination == 'complete':
                result['tools'][0]['name'] = 'second'
    elif method == 'tools/call':
        if os.environ.get('MCP_TEST_RECORD_DISPATCH'):
            Path('tool-dispatched').touch()
        text = request['params']['arguments']['text']
        if text == 'check-environment':
            keys = ('PATH', 'TERM', 'MCP_TEST_PARENT_SECRET', 'MCP_TEST_SERVER_SETTING')
            text = json.dumps({key: os.environ.get(key) for key in keys})
        if text == 'check-replay-input':
            try:
                Path('blocked-write').touch()
                writable = True
            except OSError:
                writable = False
            text = json.dumps({'input': Path('frozen.txt').read_text(), 'writable': writable,
                               'host_visible': Path(sys.argv[1]).exists(),
                               'network': os.readlink('/proc/self/ns/net'),
                               'credential_present': 'MCP_TEST_PARENT_SECRET' in os.environ})
        if text == 'wait-for-close':
            sys.stdin.read()
            break
        if text == 'notifications-only':
            while True:
                print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message'}), flush=True)
                time.sleep(0.01)
        result = {'content': [{'type': 'text', 'text': text}]}
        if invalid_result := os.environ.get('MCP_TEST_INVALID_RESULT'):
            result = json.loads(invalid_result)
    else:
        result = {}
    if 'id' in request:
        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}) + '\n')
        sys.stdout.flush()
'''


@pytest.mark.skipif(os.environ.get('PERSONAL_AI_TEST_MCP_REPLAY') != '1',
                    reason='需要宿主机 Bubblewrap 命名空间')
def test_formal_replay_opens_independent_frozen_read_only_mcp_connections(tmp_path, monkeypatch):
    from pathlib import Path

    from personal_ai.evaluation.mcp_replay import freeze_mcp_replay, open_mcp_replay

    private_file = tmp_path / 'host-only'
    private_file.touch()
    monkeypatch.setenv('MCP_TEST_PARENT_SECRET', 'synthetic credential')
    spec = McpServerSpec('fake', '/usr/bin/python3', ('-u', '-c', FAKE_SERVER, str(private_file)),
                         version='1', tool_risks=(('echo', 'analyze'),),
                         replay_mounts=tuple(Path(path) for path in
                                             ('/usr/bin/python3', '/usr/lib', '/lib', '/lib64') if Path(path).exists()))
    registry = McpRegistry()
    registry.register(spec)
    names = ('mcp:fake:echo',)
    events = []

    async def run():
        frozen = await freeze_mcp_replay(registry, names, tmp_path)
        result_networks = set()
        for arm in ('baseline', 'candidate'):
            workspace = tmp_path / arm
            workspace.mkdir()
            (workspace / 'frozen.txt').write_text('相同的冻结输入')
            async with open_mcp_replay(registry, names, frozen, workspace,
                                       lambda event, _: events.append(event)) as (bindings, gateway):
                binding, = bindings
                result = await gateway.execute(ToolCall(arm, binding.pi_name, {'text': 'check-replay-input'}), binding)
                assert result.status == 'ok'
                observed = json.loads(result.summary)
                result_networks.add(observed.pop('network'))
                assert observed == {'input': '相同的冻结输入', 'writable': False,
                                    'host_visible': False, 'credential_present': False}
        assert len(result_networks) == 2 and os.readlink('/proc/self/ns/net') not in result_networks
        assert events.count('mcp_closed') == 2
        (workspace / 'changed-schema').touch()
        with pytest.raises(McpError, match='frozen tool snapshot'):
            async with open_mcp_replay(registry, names, frozen, workspace, None):
                pytest.fail('工具 schema 变化后不能开启回放')

    asyncio.run(run())


def test_registry_rejects_unregistered_duplicates(tmp_path):
    registry = McpRegistry()
    spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path)
    registry.register(spec)
    assert registry.get('fake') == spec
    with pytest.raises(ValueError, match='already registered'):
        registry.register(spec)


def test_local_mcp_snapshot_call_and_lifecycle(tmp_path):
    asyncio.run(_test_local_mcp_snapshot_call_and_lifecycle(tmp_path))


async def _test_local_mcp_snapshot_call_and_lifecycle(tmp_path):
    events = []

    async def record(event_type, detail):
        events.append((event_type, detail))

    spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path, version='1',
                         tool_risks=(('echo', 'analyze'),))
    async with McpClient(spec, event_sink=record) as client:
        snapshot = client.snapshot
        assert snapshot is not None
        assert snapshot.server == 'fake'
        assert snapshot.tools[0].name == 'echo'
        assert snapshot.tools[0].input_schema['type'] == 'object'
        assert snapshot.tools[0].risk_level == 'analyze'
        assert snapshot.tools[0].capability == 'mcp:fake:echo'
        result = await client.call_tool('echo', {'text': 'hello'})
        assert result['content'][0]['text'] == 'hello'
        with pytest.raises(McpError, match='not in the schema snapshot'):
            await client.call_tool('missing', {})

    assert [event[0] for event in events] == [
        'mcp_started', 'mcp_schema_snapshot', 'mcp_tool_call_started', 'mcp_tool_call_finished', 'mcp_closed',
    ]


@pytest.mark.parametrize(('env', 'message'), [
    ({'MCP_TEST_VERSION': '2024-11-05'}, 'unsupported protocol version'),
    ({'MCP_TEST_NO_TOOLS': '1'}, 'did not advertise tool support'),
])
def test_mcp_rejects_incompatible_handshake_without_publishing_tools(tmp_path, env, message):
    async def run():
        events = []
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path, env=env,
                             tool_risks=(('echo', 'analyze'),))
        client = McpClient(spec, timeout=2, event_sink=lambda name, _: events.append(name))
        with pytest.raises(McpError, match=message):
            await client.start()
        assert client.process is None and client.snapshot is None
        assert events == ['mcp_started', 'mcp_closed']

    asyncio.run(run())


def test_mcp_does_not_publish_tool_without_input_schema(tmp_path):
    async def run():
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_NO_SCHEMA': '1'}, tool_risks=(('echo', 'analyze'),))
        client = McpClient(spec, timeout=2)
        with pytest.raises(McpError, match='schema is invalid'):
            await client.start()
        assert client.process is None and client.snapshot is None

    asyncio.run(run())


@pytest.mark.parametrize('payload', [{}, {'content': [{'type': 'text', 'text': 1}]},
                                     {'content': [], 'isError': 'false'}])
def test_mcp_does_not_report_malformed_tool_response_as_success(tmp_path, payload):
    async def run():
        events = []
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_INVALID_RESULT': json.dumps(payload)}, tool_risks=(('echo', 'analyze'),))
        async with McpClient(spec, timeout=2, event_sink=lambda name, _: events.append(name)) as client:
            binding, = client.bindings()
            call = ToolCall('call-1', binding.pi_name, {'text': 'synthetic input'})
            result = await McpToolGateway({'fake': client}).execute(call, binding)
            assert result.status == 'failed'
            assert 'mcp_tool_call_finished' not in events
            assert events[-1] == 'mcp_tool_call_failed'

    asyncio.run(run())


def test_mcp_snapshot_includes_later_pages_and_preserves_local_classification(tmp_path):
    async def run():
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_PAGINATION': 'complete'}, tool_risks=(('second', 'analyze'),))
        async with McpClient(spec, timeout=2) as client:
            assert {tool.name for tool in client.snapshot.tools} == {'echo', 'second'}
            binding, = client.bindings()
            assert binding.target == 'second'
            result = await client.call_tool('second', {'text': 'later page'})
            assert result['content'][0]['text'] == 'later page'

    asyncio.run(run())


@pytest.mark.parametrize(('mode', 'message'), [
    ('repeated', 'repeated tool cursor'), ('unbounded', 'exceeded the page limit'),
    ('duplicate', 'duplicate names'),
])
def test_mcp_never_publishes_a_partial_snapshot(tmp_path, mode, message):
    async def run():
        events = []
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_PAGINATION': mode})
        client = McpClient(spec, timeout=2, event_sink=lambda name, _: events.append(name))
        with pytest.raises(McpError, match=message):
            await client.start()
        assert client.process is None and client.snapshot is None
        assert events == ['mcp_started', 'mcp_closed']

    asyncio.run(run())


@pytest.mark.parametrize('registered_env', [{}, {'MCP_TEST_SERVER_SETTING': 'explicit'}])
def test_mcp_child_inherits_only_basic_and_explicit_environment(tmp_path, monkeypatch, registered_env):
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    monkeypatch.setenv('TERM', '() synthetic exported function')
    monkeypatch.setenv('MCP_TEST_PARENT_SECRET', 'synthetic parent credential')

    async def run():
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env=registered_env, tool_risks=(('echo', 'analyze'),))
        async with McpClient(spec, timeout=2) as client:
            result = await client.call_tool('echo', {'text': 'check-environment'})
        assert json.loads(result['content'][0]['text']) == {
            'PATH': '/usr/bin:/bin',
            'TERM': None,
            'MCP_TEST_PARENT_SECRET': None,
            'MCP_TEST_SERVER_SETTING': registered_env.get('MCP_TEST_SERVER_SETTING'),
        }

    asyncio.run(run())


def test_mcp_verbose_stderr_does_not_block_concurrent_requests(tmp_path):
    async def run():
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_VERBOSE': '1'}, tool_risks=(('echo', 'analyze'),))
        async with McpClient(spec, timeout=2) as client:
            replies = await asyncio.gather(*(client.call_tool('echo', {'text': text})
                                             for text in ['first', 'second']))
        assert [reply['content'][0]['text'] for reply in replies] == ['first', 'second']

    asyncio.run(run())


def test_mcp_close_does_not_race_inflight_response_reader(tmp_path, monkeypatch):
    async def run():
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             tool_risks=(('echo', 'analyze'),))
        tool_started = asyncio.Event()

        def record(event, _detail):
            if event == 'mcp_tool_call_started':
                tool_started.set()

        async with McpClient(spec, timeout=2, event_sink=record) as client:
            process = client.process
            waiting = asyncio.Event()
            read_response = client._read

            async def mark_read():
                if tool_started.is_set():
                    waiting.set()
                return await read_response()

            monkeypatch.setattr(client, '_read', mark_read)
            call = asyncio.create_task(client.call_tool('echo', {'text': 'wait-for-close'}))
            await asyncio.wait_for(waiting.wait(), timeout=2)
            try:
                await client.close()
            finally:
                with pytest.raises(McpError, match='closed its response stream'):
                    await call
            assert process.returncode is not None
            assert client.snapshot is None and client.process is None

    asyncio.run(run())


@pytest.mark.parametrize('cancel', [False, True])
def test_mcp_notifications_do_not_extend_deadline_or_prevent_cleanup(tmp_path, cancel):
    async def run():
        events = []
        started = asyncio.Event()

        def record(event, detail):
            events.append(event)
            if event == 'mcp_tool_call_started':
                started.set()

        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             tool_risks=(('echo', 'analyze'),))
        async with McpClient(spec, timeout=1, event_sink=record) as client:
            process = client.process
            binding, = client.bindings()
            gateway = McpToolGateway({'fake': client})
            request = ToolCall('unanswered', binding.pi_name, {'text': 'notifications-only'})
            call = asyncio.create_task(gateway.execute(request, binding))
            if cancel:
                await asyncio.wait_for(started.wait(), timeout=2)
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                result = await asyncio.wait_for(call, timeout=3)
                assert (result.status, result.summary, result.retryable) == ('timeout', 'mcp_request_timeout', False)
            blocked = await gateway.execute(ToolCall('second', binding.pi_name, {'text': 'blocked'}), binding)
            assert (blocked.status, blocked.summary) == ('denied', 'mcp_tool_snapshot_mismatch')
            assert events.count('mcp_tool_call_started') == 1
        assert client.process is None and process.returncode is not None
        assert events[-2:] == ['mcp_tool_call_cancelled' if cancel else 'mcp_tool_call_failed', 'mcp_closed']

    asyncio.run(run())


def test_mcp_tool_uses_shared_registry_permission_policy_and_gateway(tmp_path):
    asyncio.run(_test_mcp_tool_uses_shared_registry_permission_policy_and_gateway(tmp_path))


def test_mcp_validates_nested_arguments_before_sending(tmp_path):
    async def run():
        schema = {'type': 'object', 'additionalProperties': False, 'properties': {
            'text': {'type': 'string'},
            'options': {'type': 'object', 'required': ['weights'], 'properties': {
                'weights': {'type': 'array', 'items': {'type': 'number'}},
                'mode': {'enum': ['summary']},
            }},
        }}
        events = []
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_SCHEMA': json.dumps(schema)}, tool_risks=(('echo', 'analyze'),))
        async with McpClient(spec, timeout=2, event_sink=lambda name, _: events.append(name)) as client:
            binding, = client.bindings()
            for options, extra, reason in [
                ({}, {}, 'options.weights_required'),
                ({'weights': [True]}, {}, 'options.weights[0]_has_invalid_type'),
                ({'weights': [2]}, {'unexpected': 1}, 'unexpected_not_allowed'),
                ({'weights': [2], 'mode': 'summary'}, {}, 'tool_schema_unsupported'),
            ]:
                arguments = {'text': 'fixture', 'options': options, **extra}
                call = ToolCall('invalid', binding.pi_name, arguments)
                assert ToolRegistry().validate(call, binding) == reason
                with pytest.raises(McpError) as error:
                    await client.call_tool('echo', arguments)
                assert str(error.value) == reason
            assert 'mcp_tool_call_started' not in events
            result = await client.call_tool('echo', {'text': 'fixture', 'options': {'weights': [2, 1.5]}})
            assert result['content'][0]['text'] == 'fixture'

    asyncio.run(run())


async def _test_mcp_tool_uses_shared_registry_permission_policy_and_gateway(tmp_path):
    spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path, version='1',
                         tool_risks=(('echo', 'analyze'),))
    async with McpClient(spec) as client:
        binding = client.bindings()[0]
        registry = ToolRegistry()
        registry.register(binding)
        call = ToolCall('call-1', binding.pi_name, {'text': 'through gateway'})
        assert registry.validate(call, binding) is None
        permission = PermissionBroker()
        permission.authorize({binding.capability}, expires_at=datetime.max.replace(tzinfo=timezone.utc))
        assert permission.review(call, binding).allowed
        assert PolicyReview().review(call, binding).allowed
        result = await McpToolGateway({'fake': client}).execute(call, binding)
        assert result.status == 'ok'
        assert result.summary == 'through gateway'

    (tmp_path / 'changed-schema').touch()
    async with McpClient(spec) as client:
        assert client.bindings()[0].input_schema != binding.input_schema
        result = await McpToolGateway({'fake': client}).execute(call, binding)
        assert (result.status, result.summary) == ('denied', 'mcp_tool_snapshot_mismatch')


@pytest.mark.parametrize('sandbox', [False, pytest.param(True, id='bubblewrap', marks=pytest.mark.skipif(
    os.environ.get('PERSONAL_AI_TEST_MCP_REPLAY') != '1', reason='需要宿主机 Bubblewrap 命名空间'))])
def test_mcp_replay_validates_frozen_snapshot_on_every_connection(tmp_path, monkeypatch, sandbox):
    from dataclasses import replace

    async def run():
        registered = McpRegistry()
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), version='1',
                             tool_risks=(('echo', 'analyze'),))
        registered.register(spec)
        async with McpClient(registered.get('fake')) as client:
            frozen = client.snapshot
        private_file = tmp_path / 'host-only'
        private_file.touch()
        networks = set()
        monkeypatch.setenv('MCP_TEST_PARENT_SECRET', 'synthetic credential')
        for name in ('baseline', 'candidate'):
            workspace = tmp_path / name
            workspace.mkdir()
            (workspace / 'frozen.txt').write_text('相同的冻结输入', encoding='utf-8')
            replay = replace(registered.get('fake'), cwd=workspace)
            if sandbox:
                replay = replace(replay, command='/usr/bin/bwrap', args=(
                    '--unshare-all', '--die-with-parent', '--cap-drop', 'ALL', '--clearenv',
                    '--ro-bind', '/usr/bin/python3', '/usr/bin/python3',
                    '--ro-bind', '/usr/lib', '/usr/lib', '--ro-bind', '/lib', '/lib',
                    '--ro-bind-try', '/lib64', '/lib64', '--proc', '/proc',
                    '--ro-bind', str(workspace), '/workspace', '--chdir', '/workspace',
                    '--', '/usr/bin/python3', *spec.args, str(private_file),
                ))
            async with McpClient(replay, expected_snapshot=frozen) as client:
                binding, = client.bindings()
                request = 'check-replay-input' if sandbox else '相同的冻结输入'
                call = ToolCall(name, binding.pi_name, {'text': request})
                result = await McpToolGateway({'fake': client}).execute(call, binding)
                assert result.status == 'ok'
                if sandbox:
                    observed = json.loads(result.summary)
                    networks.add(observed.pop('network'))
                    assert observed == {'input': '相同的冻结输入', 'writable': False,
                                        'host_visible': False, 'credential_present': False}
                else:
                    assert result.summary == request
        if sandbox:
            assert len(networks) == 2 and os.readlink('/proc/self/ns/net') not in networks

        (workspace / 'changed-schema').touch()
        events = []
        client = McpClient(replay, expected_snapshot=frozen, event_sink=lambda event, _: events.append(event))
        with pytest.raises(McpError, match='frozen tool snapshot'):
            await client.start()
        assert client.snapshot is None and client.process is None
        assert events == ['mcp_started', 'mcp_schema_changed', 'mcp_closed']

    asyncio.run(run())


def test_mcp_schema_change_in_open_connection_blocks_dispatch(tmp_path):
    async def run():
        events = []
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path,
                             env={'MCP_TEST_RECORD_DISPATCH': '1'}, tool_risks=(('echo', 'analyze'),))
        async with McpClient(spec, event_sink=lambda event, detail: events.append(event)) as client:
            binding, = client.bindings()
            gateway = McpToolGateway({'fake': client})
            (tmp_path / 'changed-schema').touch()
            call = ToolCall('call-1', binding.pi_name, {'text': 'frozen input'})
            results = await asyncio.gather(gateway.execute(call, binding), gateway.execute(call, binding))
            assert [(result.status, result.summary) for result in results] == [
                ('denied', 'mcp_tool_snapshot_mismatch'),
                ('denied', 'mcp_tool_snapshot_mismatch'),
            ]
            assert client.snapshot is None
            assert 'mcp_tool_call_started' not in events
        assert events.count('mcp_schema_changed') == 1
        assert not (tmp_path / 'tool-dispatched').exists()

    asyncio.run(run())


def test_mcp_server_cannot_classify_its_own_tool_as_read_only(tmp_path):
    async def run():
        events = []
        spec = McpServerSpec('fake', sys.executable, ('-u', '-c', FAKE_SERVER), cwd=tmp_path)
        async with McpClient(spec, event_sink=lambda event, detail: events.append(event)) as client:
            assert client.snapshot.tools[0].risk_level == 'unclassified'
            assert client.bindings() == ()
            with pytest.raises(McpError, match='not approved by local configuration'):
                await client.call_tool('echo', {'text': 'not dispatched'})
        assert 'mcp_tool_call_started' not in events

    asyncio.run(run())
