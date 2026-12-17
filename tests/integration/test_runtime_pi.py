import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import sleep

import pytest

from personal_ai.artifacts import export_runtime_artifact
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.runtime import AgentLoop, Message, ModelTurn, PiModelAdapter, RuntimeHooks, RuntimeService
from personal_ai.runtime.context import ContextLimit
from personal_ai.runtime.docker_sandbox import DockerSandbox, SandboxResult
from personal_ai.runtime.context.summary import SUMMARY_PREFIX
from personal_ai.adapters.pi.runner import PiRunner, WorkerError, WorkerResult
from personal_ai.domain.calls import ModelProviderError, ToolCall
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.persistence.database import Store
from personal_ai.capabilities import PI_TOOL_BINDINGS

FUTURE = datetime.max.replace(tzinfo=timezone.utc)


class FakeRunner:
    def __init__(self):
        self.prompt = None

    async def run(self, prompt, on_dispatch=None, *, extra_env=None, on_event=None):
        self.prompt = prompt
        return WorkerResult(text='Pi 完成', tokens=12)


@pytest.mark.parametrize('commit_failure', [False, True])
def test_pi_write_without_durable_result_requires_confirmation(tmp_path, commit_failure):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task_id = runtime.create_task('写入草稿')
        session_id = runtime.create_session(task_id)
        permission = PermissionBroker()
        permission.authorize({'artifact.write'}, expires_at=FUTURE)
        arguments = {'path': str(tmp_path / 'draft.md'), 'content': '草稿'}
        if commit_failure:
            with runtime.store.session() as db:
                db.execute('''CREATE TRIGGER fail_tool_finish BEFORE INSERT ON runtime_events
                              WHEN NEW.type='tool_finished'
                              BEGIN SELECT RAISE(ABORT, 'tool result commit failed'); END''')

        class LostWorker:
            async def run(self, prompt, on_dispatch=None, *, extra_env, on_event):
                reader, writer = await asyncio.open_connection(
                    extra_env['PERSONAL_AI_TOOL_HOST'], int(extra_env['PERSONAL_AI_TOOL_PORT']))
                writer.write((json.dumps({'id': 'bridge-1', 'tool_call_id': 'write-1',
                                          'tool': 'write', 'arguments': arguments}) + '\n').encode())
                await writer.drain()
                assert json.loads(await reader.readline())['result'] == {'allowed': True}
                assert runtime.tool_calls(task_id)[0]['status'] == 'dispatched'
                writer.close()
                await writer.wait_closed()
                if commit_failure:
                    on_event({'type': 'tool_execution_end', 'toolCallId': 'write-1', 'toolName': 'write',
                              'result': {'content': [{'type': 'text', 'text': '写入完成'}]}})
                    return WorkerResult(text='Pi 完成')
                raise WorkerError('worker exited before forwarding tool result')

        adapter = PiModelAdapter(LostWorker())
        adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                             policy=PolicyReview(writable_roots=(tmp_path,)), permission=permission)
        result = await AgentLoop(adapter, runtime).run(task_id, session_id, '写入草稿')
        assert result.status == 'awaiting_user'
        pending = runtime.pending_confirmation(task_id)
        assert (pending['call_id'], pending['side_effect']) == ('write-1', 'filesystem')
        assert all(message.role != 'tool' for message in runtime.messages(session_id))
        assert all(event['type'] != 'tool_finished' for event in runtime.events(task_id))
        assert (await adapter._review({'id': 'bridge-2', 'tool_call_id': 'write-2', 'tool': 'write',
                                'arguments': arguments})) == {'allowed': False, 'reason': 'tool_replay_blocked'}
        assert [row['status'] for row in runtime.tool_calls(task_id)] == ['unknown', 'denied']

    asyncio.run(run())


def test_runtime_recovery_does_not_start_model_with_unfinished_pi_writes(tmp_path):
    async def run():
        state = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(state))
        task_id = runtime.create_task('写入两份草稿')
        session_id = runtime.create_session(task_id)
        runtime.append_message(session_id, Message('user', '写入两份草稿'))
        runtime.append_message(session_id, Message('user', '只核实结果，不再写入文件。'))
        runtime.append_message(session_id, Message('assistant', '较长的执行过程' * 160))
        for index in (1, 2):
            runtime.record_tool_call(task_id, session_id, ToolCall(f'write-{index}', 'write'),
                                     status='dispatched', side_effect='filesystem')

        class ReplyOnly:
            async def send(self, messages, tools):
                assert [message.content for message in messages if message.role == 'user'] == [
                    '写入两份草稿', '只核实结果，不再写入文件。',
                ]
                confirmations = [json.loads(message.content) for message in messages
                                 if message.role == 'confirmation']
                assert [item['tool_call_id'] for item in confirmations] == ['write-2', 'write-1']
                assert {item['resolution'] for item in confirmations} == {'succeeded'}
                return ModelTurn(text='已核实草稿')

        runtime = RuntimeStore(Store(state))
        service = RuntimeService(runtime, ReplyOnly)
        service.max_context_chars = 600
        assert await service.resume_persisted(task_id)
        assert service.status(task_id)['status'] == 'awaiting_user'
        assert not runtime.model_calls(task_id)
        first = service.status(task_id)['pending_confirmation']['id']
        assert await service.resolve_confirmation(task_id, 'succeeded') is None
        assert await service.resolve_confirmation(task_id, 'succeeded', tool_record_id=first)
        assert service.status(task_id)['status'] == 'awaiting_user'
        assert not runtime.model_calls(task_id)
        assert await service.resolve_confirmation(task_id, 'succeeded', tool_record_id=first) is None
        second = service.status(task_id)['pending_confirmation']['id']
        assert await service.resolve_confirmation(task_id, 'succeeded', tool_record_id=second)
        assert (await service.wait(task_id)).status == 'completed'
        assert [row['resolution'] for row in runtime.tool_calls(task_id)] == ['succeeded', 'succeeded']

    asyncio.run(run())


def test_pi_model_adapter_renders_runtime_history_and_returns_turn():
    runner = FakeRunner()
    adapter = PiModelAdapter(runner)

    turn = asyncio.run(adapter.send([
        Message('user', '读取资料'),
        Message('assistant', '我会检查资料'),
    ], ()))

    assert turn == ModelTurn(text='Pi 完成', tokens=12)
    assert runner.prompt == (
        '请根据下面的对话记录继续完成任务，只返回最终答案。\n\n'
        '[user]\n读取资料\n\n[assistant]\n我会检查资料'
    )


def test_pi_model_adapter_without_policy_runs_without_tools():
    runner = FakeRunner()
    adapter = PiModelAdapter(runner)

    turn = asyncio.run(adapter.send([], PI_TOOL_BINDINGS))

    assert turn.text == 'Pi 完成'
    assert runner.prompt is not None


@pytest.mark.parametrize('repeat_result,is_error,stall', [
    (False, False, False), (True, False, False), (False, True, False), (True, True, False),
    (False, False, True),
])
@pytest.mark.parametrize('start_before_review', [False, True])
def test_pi_model_adapter_bridges_native_tool_policy_and_events(
        tmp_path, repeat_result, is_error, stall, start_before_review):
    (tmp_path / 'notes.md').write_text('文件内容', encoding='utf-8')

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        task_id = runtime.create_task('读取资料')
        session_id = runtime.create_session(task_id)
        permission = PermissionBroker()
        permission.authorize({'document.read'}, expires_at=FUTURE)

        observed = []
        observing = asyncio.Event()

        async def after_tool(payload):
            call, = runtime.tool_calls(task_id)
            assert call['status'] == payload['status']
            assert any(row['type'] == 'tool_finished' for row in runtime.events(task_id))
            assert payload['tool_result'] == {'status': payload['status'], 'summary': '文件内容'}
            assert payload['tool_input'] == {'path': str(tmp_path / 'notes.md')}
            observed.append((payload['tool_call_id'], payload['status']))
            observing.set()
            if stall:
                await asyncio.Event().wait()
            if is_error:
                raise RuntimeError('观察器测试错误')

        class Runner:
            async def run(self, prompt, on_dispatch=None, *, extra_env=None, on_event=None):
                assert '当前任务已获能力授权的工具为 read。' in prompt
                assert set(extra_env['PERSONAL_AI_TOOL_NAMES'].split(',')) == {'read', 'bash', 'edit', 'write'}
                assert extra_env['PERSONAL_AI_GRANTED_TOOL_NAMES'] == 'read'
                start = {'type': 'tool_execution_start', 'toolCallId': 'call-1',
                         'toolName': 'read', 'args': {'path': 'notes.md'}}
                if start_before_review:
                    on_event(start)
                reader, writer = await asyncio.open_connection(
                    extra_env['PERSONAL_AI_TOOL_HOST'], int(extra_env['PERSONAL_AI_TOOL_PORT']))
                writer.write((json.dumps({
                    'id': 'bridge-1', 'tool_call_id': 'call-1', 'tool': 'read',
                    'arguments': {'path': str(tmp_path / 'notes.md')},
                }) + '\n').encode())
                await writer.drain()
                response = json.loads(await reader.readline())
                writer.close()
                await writer.wait_closed()
                assert response['result'] == {'allowed': True}
                if not start_before_review:
                    on_event(start)
                event = {'type': 'tool_execution_end', 'toolCallId': 'call-1',
                         'toolName': 'read', 'isError': is_error,
                         'result': {'content': [{'type': 'text', 'text': '文件内容'}]}}
                on_event(event)
                if repeat_result:
                    on_event(event)
                await asyncio.wait_for(observing.wait(), 1)
                return WorkerResult(text='整理完成', tokens=7)

        progress = []
        adapter = PiModelAdapter(Runner(), tool_hook_timeout=0.01)
        adapter.progress = progress.append
        adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                             policy=PolicyReview(allowed_roots=(tmp_path,)), permission=permission)
        failed = []
        adapter.bind_tool_hooks(RuntimeHooks({'after_tool_call': after_tool, 'after_tool_failure': failed.append}))
        result = await asyncio.wait_for(adapter.send([Message('user', '读取资料')], PI_TOOL_BINDINGS), 2)
        assert observed == [('call-1', 'failed' if is_error else 'ok')]
        assert progress[0]['detail'] == ('notes.md' if start_before_review else str(tmp_path / 'notes.md'))
        assert progress[1]['detail'] == str(tmp_path / 'notes.md')
        assert [(item['tool_call_id'], item['status']) for item in failed] == ([('call-1', 'failed')] if is_error else [])
        return result, runtime.events(task_id), runtime.messages(session_id)

    result, events, messages = asyncio.run(run())
    assert result.text == '整理完成'
    tool_events = ['tool_started', 'tool_reviewed'] if start_before_review else ['tool_reviewed', 'tool_started']
    assert [event['type'] for event in events] == [
        'task_created', 'session_started', *tool_events, 'tool_finished',
    ] + (['runtime_hook_failed'] if is_error or stall else [])
    assert '观察器测试错误' not in str(events)
    assert next(e['detail'] for e in events if e['type'] == 'tool_started') == {
        'tool': 'read', 'call_id': 'call-1', 'argument_keys': ['path'],
    }
    assert messages[-1].role == 'tool'
    assert messages[-1].tool_call_id == 'call-1'



@pytest.mark.parametrize('target_kind', ['regular', 'symlink', 'changed_symlink', 'limited_read'])
def test_pi_read_evidence_captures_only_full_stable_regular_file(tmp_path, target_kind):
    project = tmp_path / 'project'
    directory = project / 'reports'
    directory.mkdir(parents=True)
    report = directory / 'status.md'
    report.write_text('合成报告')
    alias = tmp_path / 'checkout'
    alias.symlink_to(project, target_is_directory=True)
    other = tmp_path / 'other'
    (other / 'reports').mkdir(parents=True)
    (other / 'reports/status.md').write_text('另一份合成报告')

    class Runner:
        async def run(self, prompt, on_dispatch=None, *, extra_env, on_event):
            reader, writer = await asyncio.open_connection('127.0.0.1', int(extra_env['PERSONAL_AI_TOOL_PORT']))
            try:
                path = report if target_kind in {'regular', 'limited_read'} else alias / 'reports/status.md'
                arguments = {'path': str(path)}
                if target_kind == 'limited_read':
                    arguments['limit'] = 1
                writer.write((json.dumps({'id': 'read', 'tool_call_id': 'read', 'tool': 'read',
                                         'arguments': arguments}) + '\n').encode())
                await writer.drain()
                assert json.loads(await reader.readline())['result']['allowed']
                text = path.read_text()
                if target_kind == 'changed_symlink':
                    alias.unlink()
                    alias.symlink_to(other, target_is_directory=True)
                on_event({'type': 'tool_execution_end', 'toolCallId': 'read', 'toolName': 'read',
                          'result': {'content': [{'type': 'text', 'text': text}]}, 'isError': False})
                return WorkerResult(text='完成')
            finally:
                writer.close()
                await writer.wait_closed()

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('读取项目报告', project_key=str(project))
        session = runtime.create_session(task)
        permission = PermissionBroker()
        permission.authorize({'document.read'}, expires_at=FUTURE, read_files={str(report)})
        runtime.set_permission(task, permission)
        adapter = PiModelAdapter(Runner())
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime,
                             policy=PolicyReview(allowed_roots=(project,)), permission=permission)
        await adapter.send([Message('user', '读取报告')], PI_TOOL_BINDINGS)
        expected_directories = [] if target_kind == 'changed_symlink' else ['reports']
        assert runtime.seen_skill_directories(task, str(project)) == expected_directories
        call, = RuntimeStore(runtime.store).call_trace(task)['tool_calls']
        assert call['status'] == 'ok'
        if target_kind == 'regular':
            assert call['read_evidence_sha256'] == sha256(report.read_bytes()).hexdigest()
        else:
            assert 'read_evidence_sha256' not in call

    asyncio.run(run())


@pytest.mark.parametrize('adapter_kind', ['mcp', 'harness'])
@pytest.mark.parametrize('status', ['ok', 'failed', 'partial', 'timeout'])
@pytest.mark.parametrize('observer_mode', ['ok', 'error', 'timeout', 'observer_cancelled', 'cancel', 'provider_overload'])
def test_bridge_tool_observations_keep_concurrent_inputs_and_clean_up(
        tmp_path, adapter_kind, status, observer_mode):
    from personal_ai.capabilities.registry import PiToolBinding, ToolRegistry
    from personal_ai.domain.calls import ToolResult

    async def run():
        binding = PiToolBinding('fixture_echo', 'fixture.echo', 'read', 'none',
                                'policy_required', adapter=adapter_kind,
                                input_schema={'type': 'object', 'properties': {'text': {'type': 'string'}},
                                              'required': ['text']})
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task_id = runtime.create_task('并发读取', tool_call_limit=2, tool_proposal_limit=2)
        session_id = runtime.create_session(task_id)
        model_call_id = runtime.start_model_call(task_id, session_id, 1)
        permission = PermissionBroker()
        permission.authorize({binding.capability}, expires_at=FUTURE)
        both_started = asyncio.Event()
        observing = asyncio.Event()
        executed, observed, observer_tasks = {}, [], []
        runner_calls = []

        class Gateway:
            async def execute(self, call, selected):
                assert selected == binding
                executed[call.id] = call.arguments
                if len(executed) == 2:
                    both_started.set()
                await both_started.wait()
                return ToolResult(status, call.arguments['text'])

        class Runner:
            async def run(self, prompt, on_dispatch=None, *, extra_env, on_event):
                runner_calls.append(True)
                alias = json.loads(extra_env['PERSONAL_AI_MCP_TOOLS'])[0]['name']

                async def request(call_id):
                    arguments = {'text': call_id}
                    on_event({'type': 'tool_execution_start', 'toolCallId': call_id,
                              'toolName': alias, 'args': arguments})
                    reader, writer = await asyncio.open_connection(
                        extra_env['PERSONAL_AI_TOOL_HOST'], int(extra_env['PERSONAL_AI_TOOL_PORT']))
                    try:
                        writer.write((json.dumps({'id': call_id, 'tool_call_id': call_id,
                                                  'tool': alias, 'arguments': arguments,
                                                  'token': extra_env['PERSONAL_AI_MCP_TOKEN']}) + '\n').encode())
                        await writer.drain()
                        response = json.loads(await reader.readline())
                        assert response['result']['status'] == status
                        event = {'type': 'tool_execution_end', 'toolCallId': call_id,
                                 'toolName': alias, 'isError': status != 'ok',
                                 'result': {'content': [{'type': 'text', 'text': call_id}]}}
                        on_event(event)
                        on_event(event)
                    finally:
                        writer.close()
                        await writer.wait_closed()

                await asyncio.gather(request('call-a'), request('call-b'))
                await asyncio.wait_for(observing.wait(), 1)
                if observer_mode == 'provider_overload':
                    raise WorkerError('服务过载', reason='provider_http_529')
                return WorkerResult(text='回合结束', tokens=7)

        async def observe(payload):
            observer_tasks.append(asyncio.current_task())
            observed.append(payload)
            assert runtime.tool_call_record(session_id, payload['tool_call_id'])['status'] == status
            if len(observed) == 2:
                observing.set()
            await observing.wait()
            if observer_mode == 'error':
                raise RuntimeError('private observer detail')
            if observer_mode == 'observer_cancelled':
                raise asyncio.CancelledError('private observer detail')
            if observer_mode in {'timeout', 'cancel'}:
                await asyncio.Event().wait()

        adapter = PiModelAdapter(Runner(), registry=ToolRegistry((binding,)),
                                 retry_transient=True, tool_hook_timeout=0.05 if observer_mode == 'timeout' else 1)
        adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                             policy=PolicyReview(), permission=permission, gateway=Gateway())
        adapter.bind_model_call(model_call_id)
        observer = 'after_tool_call' if status == 'ok' else 'after_tool_failure'
        sibling_results = []
        adapter.bind_tool_hooks(RuntimeHooks({observer: [observe, sibling_results.append]}))
        sending = asyncio.create_task(adapter.send([Message('user', '并发读取')], (binding,)))
        if observer_mode == 'cancel':
            await asyncio.wait_for(observing.wait(), 2)
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
        elif observer_mode == 'provider_overload':
            with pytest.raises(ModelProviderError, match='provider_http_529'):
                await asyncio.wait_for(sending, 2)
        else:
            result = await asyncio.wait_for(sending, 2)
            assert result.text == '回合结束'
        assert runner_calls == [True]
        assert sorted(payload['tool_call_id'] for payload in observed) == ['call-a', 'call-b']
        assert sorted(payload['tool_call_id'] for payload in sibling_results) == ['call-a', 'call-b']
        for payload in observed:
            call_id = payload['tool_call_id']
            assert payload['tool_input'] == executed[call_id] == {'text': call_id}
            assert payload['tool_result'] == {'status': status, 'summary': call_id}
            assert payload['model_call_id'] == model_call_id
            assert payload['tool'] == binding.pi_name
            payload['tool_input']['text'] = '修改观察副本'
            assert executed[call_id] == {'text': call_id}
        assert all(task.done() for task in observer_tasks)
        assert not adapter._pi_tool_arguments
        assert not adapter._tool_observers
        assert not adapter._pi_tool_records
        assert runtime.task(task_id)['tool_calls'] == 2
        assert [row['status'] for row in runtime.tool_calls(task_id)] == [status, status]
        events = runtime.events(task_id)
        assert not any(event['type'] == 'model_provider_retry' for event in events)
        failures = [event['detail'] for event in events if event['type'] == 'runtime_hook_failed']
        expected_error = {'error': 'RuntimeError', 'timeout': 'TimeoutError',
                          'observer_cancelled': 'CancelledError'}.get(observer_mode)
        assert failures == ([{'hook': observer, 'error': expected_error}] * 2 if expected_error else [])
        assert 'private observer detail' not in str(events)

    asyncio.run(run())


def test_pi_model_adapter_blocks_native_tool_without_protocol_call_id(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料', tool_proposal_limit=1, tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    permission = PermissionBroker()
    permission.authorize({'document.read'}, expires_at=FUTURE)
    adapter = PiModelAdapter(FakeRunner())
    adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                         policy=PolicyReview(allowed_roots=(tmp_path,)), permission=permission)
    adapter._active_tools = ('read',)

    decision = asyncio.run(adapter._review({'id': 'function-item-without-call-id', 'tool': 'read',
                                'arguments': {'path': str(tmp_path / 'notes.md')}}))

    assert decision == {'allowed': False, 'reason': 'tool_call_id_required'}
    call, = runtime.tool_calls(task_id)
    assert call['status'] == 'denied' and call['reason'] == 'tool_call_id_required'
    assert not any(message.role == 'tool' for message in runtime.messages(session_id))


@pytest.mark.parametrize('dispatched', [False, True])
def test_pi_tool_error_records_whether_it_dispatched(tmp_path, dispatched):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料')
    session_id = runtime.create_session(task_id)
    adapter = PiModelAdapter(FakeRunner())
    adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime)
    if dispatched:
        runtime.record_tool_call(task_id, session_id, ToolCall('call-1', 'read'), status='dispatched')
    adapter._on_pi_event({'type': 'tool_execution_end', 'toolCallId': 'call-1',
                          'toolName': 'read', 'isError': True,
                          'result': {'content': [{'text': 'fixture-private-error'}]}})

    record, = runtime.tool_calls(task_id)
    assert record['status'] == 'failed' and record['side_effect'] == 'none'
    assert record['reason'] == ('tool_execution_failed' if dispatched else 'tool_not_dispatched')
    assert runtime.task(task_id)['tool_calls'] == int(dispatched)
    assert 'fixture-private-error' not in str(runtime.events(task_id))
    assert 'fixture-private-error' in runtime.messages(session_id)[-1].content


@pytest.mark.parametrize('edits', [[None], [], ['not a replacement']])
def test_pi_edit_rejects_invalid_replacement_shape_before_policy(tmp_path, edits):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('编辑草稿', tool_proposal_limit=1, tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    adapter = PiModelAdapter(FakeRunner())
    adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime)
    adapter._active_tools = ('edit',)

    decision = asyncio.run(adapter._review({'tool': 'edit', 'tool_call_id': 'edit-1',
                                'arguments': {'path': str(tmp_path / 'draft.md'), 'edits': edits}}))

    assert decision == {'allowed': False, 'reason': 'edit_requires_single_replacement'}
    call, = runtime.tool_calls(task_id)
    assert (call['status'], call['reason']) == ('denied', decision['reason'])
    task = runtime.task(task_id)
    assert (task['tool_proposals'], task['tool_calls']) == (1, 0)


@pytest.mark.parametrize('state,reason', [
    ('declared', 'permission_not_authorized'), ('authorized', 'permission_expired'),
])
@pytest.mark.parametrize('repeat_result', [False, True])
def test_pi_model_adapter_denies_tool_before_native_execution(tmp_path, state, reason, repeat_result):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        task_id = runtime.create_task('写入草稿', tool_call_limit=1)
        session_id = runtime.create_session(task_id)
        model_call_id = runtime.start_model_call(task_id, session_id, 1)
        permission = PermissionBroker(state, frozenset({'artifact.write'}),
                                      datetime(2000, 1, 1, tzinfo=timezone.utc))

        class Runner:
            async def run(self, prompt, on_dispatch=None, *, extra_env=None, on_event=None):
                reader, writer = await asyncio.open_connection(
                    extra_env['PERSONAL_AI_TOOL_HOST'], int(extra_env['PERSONAL_AI_TOOL_PORT']))
                writer.write((json.dumps({
                    'id': 'bridge-2', 'tool_call_id': 'call-2', 'tool': 'write',
                    'arguments': {'path': str(tmp_path / 'draft.md'), 'content': 'fixture-private-content'},
                }) + '\n').encode())
                await writer.drain()
                response = json.loads(await reader.readline())
                writer.close()
                await writer.wait_closed()
                assert response['result'] == {'allowed': False, 'reason': reason}
                event = {'type': 'tool_execution_end', 'toolCallId': 'call-2',
                         'toolName': 'write', 'isError': True,
                         'result': {'content': [{'type': 'text', 'text': reason}]}}
                on_event(event)
                if repeat_result:
                    on_event(event)
                return WorkerResult(text='未调用工具', tokens=4)

        adapter = PiModelAdapter(Runner())
        adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                             policy=PolicyReview(writable_roots=(tmp_path,)), permission=permission)
        adapter.bind_model_call(model_call_id)
        observed = []
        adapter.bind_tool_hooks(RuntimeHooks({'after_tool_call': observed.append, 'after_tool_failure': observed.append}))
        result = await adapter.send([Message('user', '写入草稿')], PI_TOOL_BINDINGS)
        assert observed == []
        trace, = runtime.tool_calls(task_id)
        assert trace['model_call_id'] == model_call_id
        assert trace['call_id'] == 'call-2'
        assert trace['status'] == 'denied' and trace['reason'] == reason
        assert trace['side_effect'] == 'none' and trace['finished_at'] is not None
        assert trace['argument_keys'] == ['content', 'path']
        assert 'fixture-private-content' not in str(trace)
        assert runtime.task(task_id)['tool_calls'] == 0
        assert json.loads(runtime.messages(session_id)[-1].content)['status'] == 'denied'
        return result, runtime.events(task_id)

    result, events = asyncio.run(run())
    if state == 'declared':
        assert result.stop_reason == 'permission_not_authorized' and result.text is None
    else:
        assert result.text == '未调用工具'
    assert [event['type'] for event in events] == ['task_created', 'session_started', 'approval_decision', 'tool_denied', 'tool_finished']
    assert events[2]['detail']['layer'] == (2 if state == 'declared' else 1)
    assert events[2]['detail']['outcome'] == 'deny'
    assert 'fixture-private-content' not in str(events[2])
    assert events[-1]['detail']['status'] == 'denied'
    assert events[-1]['detail']['side_effect'] == 'none'


@pytest.mark.parametrize('outcome', ['completed', 'provider_error', 'cancelled', 'oversized_frame'])
def test_pi_runner_delivers_intermediate_events_before_worker_exit(tmp_path, outcome):
    async def run():
        runner = PiRunner(tmp_path, 'fixture', 'fixture', None)
        events = []
        observed = asyncio.Event()
        worker = await asyncio.create_subprocess_exec(
            sys.executable, '-u', '-c', '''
import sys
input()
print('{"ready_to_dispatch":true}')
input()
print('{"event":{"type":"tool_execution_end","toolName":"read"}}')
input()
if sys.argv[1] == 'oversized_frame':
    print('x' * 1024)
    input()
if sys.argv[1] == 'provider_error':
    print('{"error":"provider_http_503"}')
    sys.exit(1)
print('{"text":"完成","tokens":3}')
''', outcome, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=512)

        def on_event(event):
            events.append(event)
            observed.set()

        exchange = asyncio.create_task(runner._exchange_process(worker, {'prompt': '读取'}, None, on_event))
        try:
            await asyncio.wait_for(observed.wait(), 3)
            assert worker.returncode is None
            if outcome == 'cancelled':
                exchange.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await exchange
            else:
                worker.stdin.write(b'\n')
                if outcome == 'provider_error':
                    with pytest.raises(WorkerError) as failed:
                        await exchange
                    assert failed.value.reason == 'provider_http_503'
                elif outcome == 'oversized_frame':
                    with pytest.raises(WorkerError, match='输出帧超过大小上限'):
                        await exchange
                else:
                    result = WorkerResult.model_validate_json(await exchange)
                    assert (result.text, result.tokens) == ('完成', 3)
            assert worker.returncode is not None
            assert events == [{'type': 'tool_execution_end', 'toolName': 'read'}]
        finally:
            if not exchange.done():
                exchange.cancel()
                await asyncio.gather(exchange, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('reuse_session', [False, True])
@pytest.mark.parametrize('report_final_usage', [False, True])
@pytest.mark.parametrize('context_window', [8192, 65536])
@pytest.mark.parametrize('read_count', [1, 5, 'complete', 'oversized', 'mcp', 'paged', 'paged-limited', 'paged-edge',
                                       'paged-native-boundary', 'batch-block', 'batch-context-overflow'])
def test_real_pi_worker_compacts_tool_results_but_keeps_original(
        tmp_path, reuse_session, report_final_usage, read_count, context_window):
    from personal_ai.capabilities.registry import PiToolBinding, ToolRegistry
    from personal_ai.domain.calls import ToolResult

    oversized = read_count == 'oversized'
    batch_block = read_count == 'batch-block'
    batch_context_overflow = read_count == 'batch-context-overflow'
    if batch_context_overflow:
        read_count = 5
    complete = read_count == 'complete'
    mcp = read_count == 'mcp'
    limited = read_count == 'paged-limited'
    edge = read_count == 'paged-edge'
    native_boundary = read_count == 'paged-native-boundary'
    paged = read_count == 'paged' or limited or edge or native_boundary
    read_args = {'path': '../notes.md'}
    if limited:
        read_args.update(offset=11, limit=230)
    if mcp or paged or complete or oversized:
        read_count = 1
    if batch_block:
        read_count = 2
    binding = (PiToolBinding('mcp:fixture:read_notes', 'mcp:fixture:read_notes', 'read', 'none',
                             'policy_required', adapter='mcp', description='读取测试资料',
                             input_schema={'type': 'object', 'properties': {'path': {'type': 'string'}},
                                           'required': ['path']}) if mcp else PI_TOOL_BINDINGS[0])
    provider_tool = 'mcp_' + sha256(binding.pi_name.encode()).hexdigest()[:32] if mcp else 'read'
    notes = tmp_path / 'notes.md'
    raw_result = 'native read result\n' + '较长的工具输出\n' * 430 + 'raw-only-native-tail'
    if batch_block:
        raw_result = 'native read result'
    if oversized:
        raw_result = 'native read result\n' + '较长的工具输出\n' * 1430 + 'raw-only-native-tail'
    if complete:
        raw_result = '完整中文资料\n' * 836 + '末尾事实'
    if paged:
        raw_result = '\n'.join(f'第 {line} 行的测试材料' for line in range(1, 271)) + '\nraw-only-native-tail'
    if edge:
        raw_result = '甲' * 2340 + '\n' + raw_result[:100]
    if native_boundary:
        raw_result = '甲' * 338 + '\n' * 1999 + '末行终\nraw-only-native-tail'
    notes.write_text(raw_result, encoding='utf-8')
    requests = []
    resumed_requests = []
    batches = []
    batches_at_dispatch = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            resumed = '恢复后核对批次' in json.dumps(payload['messages'], ensure_ascii=False)
            if resumed:
                resumed_requests.append(payload)
            else:
                requests.append(payload)
                batches_at_dispatch.append(len(batches))
            results = [message for message in payload['messages'] if message['role'] == 'tool']
            has_tool_result = bool(results)
            if resumed:
                delta = {'role': 'assistant', 'content': '恢复成功'}
                finish_reason = 'stop'
            elif paged and len(results) == 1 and ('工具结果已截断' in results[0]['content'] or 'Use offset=' in results[0]['content']):
                _, separator, hint = results[0]['content'].rpartition('offset=')
                offset = int(re.match(r'\d+', hint)[0]) if separator else 2
                delta = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'call-native-read-next', 'type': 'function',
                    'function': {'name': 'read', 'arguments': json.dumps({'path': '../notes.md', 'offset': offset})},
                }]}
                finish_reason = 'tool_calls'
            elif has_tool_result:
                delta = {'role': 'assistant', 'content': '已读取：native read result'}
                finish_reason = 'stop'
            else:
                delta = {'role': 'assistant', 'tool_calls': [{
                    'index': index, 'id': f'call-native-read-{index}', 'type': 'function',
                    'function': {'name': provider_tool, 'arguments': json.dumps(read_args)},
                } for index in range(read_count)]}
                finish_reason = 'tool_calls'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0, 'delta': delta,
                     'finish_reason': finish_reason}]}
            if finish_reason == 'tool_calls' or report_final_usage:
                prompt_tokens = 17 if has_tool_result else 11
                chunk['usage'] = {'prompt_tokens': prompt_tokens, 'completion_tokens': 3,
                                  'total_tokens': prompt_tokens + 3}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()

    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
        'api': 'openai-completions', 'baseUrl': 'http://127.0.0.1:0/v1', 'apiKey': 'fixture',
        'models': [{'id': 'fixture', 'contextWindow': context_window, 'maxTokens': 1024}],
    }}}))

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        config = json.loads((state / 'pi/models.json').read_text())
        config['providers']['fixture']['baseUrl'] = f'http://127.0.0.1:{model.server_port}/v1'
        (state / 'pi/models.json').write_text(json.dumps(config))
        Thread(target=model.serve_forever, daemon=True).start()
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        task_id = runtime.create_task('读取 notes.md', tool_call_limit=8, tool_proposal_limit=16)
        session_id = runtime.create_session(task_id)
        permission = PermissionBroker()
        permission.authorize({binding.capability}, expires_at=FUTURE)
        executed = []
        reviews = []

        class Gateway:
            async def execute(self, call, selected):
                assert selected == binding
                assert call.name == binding.pi_name and call.arguments == {'path': '../notes.md'}
                assert reviews == [True]
                record, = runtime.tool_calls(task_id)
                assert record['status'] == 'dispatched' and record['tool'] == binding.pi_name
                executed.append(call.id)
                return ToolResult('ok', raw_result)

        adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None), reuse_session=reuse_session,
                                 registry=ToolRegistry((binding,)), on_tool_review=reviews.append)
        adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                             policy=PolicyReview(allowed_roots=(tmp_path,)), permission=permission,
                             gateway=Gateway() if mcp else None)
        tool_observations = []

        def after_tool(payload):
            record = runtime.tool_call_record(session_id, payload['tool_call_id'])
            assert record['status'] == payload['status'] == 'ok'
            tool_observations.append(payload)

        async def after_batch(payload):
            await asyncio.sleep(0.01)
            batches.append(payload)
            if batch_context_overflow:
                return {'hookSpecificOutput': {'additionalContext': '补' * 9000}}
            if batch_block:
                stop = ({'continue': False, 'stopReason': '核对读取结果'} if reuse_session
                        else {'decision': 'block', 'reason': '核对读取结果'})
                return stop | {'hookSpecificOutput': {'additionalContext': '不会发出的补充'}}
            if paged and len(batches) == 1:
                return {'hookSpecificOutput': {'additionalContext': '分页批次补充'}}

        hooks = RuntimeHooks({'after_tool_call': after_tool, 'after_tool_batch': after_batch})
        adapter.bind_tool_hooks(hooks)
        if not batch_block:
            context_call = runtime.start_model_call(task_id, session_id, 1)
            adapter.bind_model_call(context_call)

        async def run():
            try:
                if batch_block:
                    result = await AgentLoop(adapter, runtime, registry=ToolRegistry((binding,)), hooks=hooks).run(
                        task_id, session_id, '读取 notes.md')
                    resumed = await adapter.send([*runtime.messages(session_id),
                                                  Message('user', '恢复后核对批次')], (binding,))
                    assert resumed.text == '恢复成功'
                    return result
                result = await adapter.send([Message('user', '读取 notes.md')], (binding,))
                if native_boundary:
                    await adapter.reset_context()
                    resumed = await adapter.send([Message('user', '读取 notes.md'), *runtime.messages(session_id),
                                                  Message('user', '恢复后核对批次')], (binding,))
                    assert resumed.text == '恢复成功'
                return result
            finally:
                await adapter.close()

        result = asyncio.run(run())
        model.shutdown()

    if batch_context_overflow and context_window == 8192:
        assert result.stop_reason == 'context_limit'
        assert batches_at_dispatch == [0] and len(requests) == 1
        batch, = batches
        assert len(batch['tool_calls']) == 5
        assert any(call['tool_response'] != [{'type': 'text', 'text': raw_result}] for call in batch['tool_calls'])
        assert [call['status'] for call in runtime.tool_calls(task_id)] == ['ok'] * 5
        assert any(message.role == 'hook_context' and '补' * 9000 in message.content
                   for message in runtime.messages(session_id))
        return

    if batch_block:
        assert (result.status, result.reason) == ('blocked', 'tool_batch_hook_blocked')
        assert batches_at_dispatch == [0] and len(requests) == 1
        batch, = batches
        assert [call['status'] for call in batch['tool_calls']] == ['ok', 'ok']
        assert [call['status'] for call in runtime.tool_calls(task_id)] == ['ok', 'ok']
        saved, = (message for message in runtime.messages(session_id) if message.role == 'hook_context')
        assert saved.content == '核对读取结果'
        resumed, = resumed_requests
        assert json.dumps(resumed['messages'], ensure_ascii=False).count('核对读取结果') == 1
        service = RuntimeService(runtime, lambda: adapter)
        assert '核对读取结果' in service.diagnose(task_id)['next_action']
        assert service.status(task_id)['batch_hook_stop_message'] == '核对读取结果'
        return

    assert result.text == '已读取：native read result'
    assert len(requests) in (2, 3)
    assert ['分页批次补充' in json.dumps(request['messages'], ensure_ascii=False) for request in requests] == (
        [False] + [paged] * (len(requests) - 1))
    if native_boundary:
        resumed, = resumed_requests
        assert json.dumps(resumed['messages'], ensure_ascii=False).count('分页批次补充') == 1
    messages = runtime.messages(session_id)
    assert [message.role for message in messages if '分页批次补充' in message.content] == (
        ['hook_context'] if paged else [])
    tool_messages = [message for message in messages if message.role == 'tool']
    raw_by_id = {message.tool_call_id: json.loads(message.content)['summary'] for message in tool_messages}
    assert sorted(item['tool_call_id'] for item in tool_observations) == sorted(raw_by_id)
    assert all(item['model_call_id'] == context_call and item['tool'] == binding.pi_name
               for item in tool_observations)
    first_observation = next(item for item in tool_observations if item['tool_call_id'] == 'call-native-read-0')
    expected_args = read_args if mcp else read_args | {'path': str(notes)}
    assert first_observation['tool_input'] == expected_args
    assert len(raw_by_id) == (read_count + len(requests) - 2)
    assert batches_at_dispatch == list(range(len(requests)))
    assert [[call['tool_call_id'] for call in batch['tool_calls']] for batch in batches] == (
        [[f'call-native-read-{index}' for index in range(read_count)]]
        + ([['call-native-read-next']] if len(requests) == 3 else [])
    )
    assert all(batch['model_call_id'] == context_call for batch in batches)
    assert all(call['status'] == 'ok' and call['tool'] == binding.pi_name
               for batch in batches for call in batch['tool_calls'])
    assert batches[0]['tool_calls'][0]['tool_input'] == read_args
    for batch, request in zip(batches, requests[1:], strict=True):
        visible = {message['tool_call_id']: message['content'] for message in request['messages']
                   if message['role'] == 'tool'}
        for call in batch['tool_calls']:
            assert (call['tool_use_id'], call['tool_name']) == (call['tool_call_id'], provider_tool)
            assert call['tool_response'] == [{'type': 'text', 'text': visible[call['tool_call_id']]}]
    assert 'raw-only-native-tail' not in json.dumps(runtime.events(task_id), ensure_ascii=False)
    first_raw = raw_result
    if limited:
        first_raw = ('\n'.join(raw_result.splitlines()[10:240])
                     + '\n\n[31 more lines in file. Use offset=241 to continue.]')
    if native_boundary:
        first_raw = ('\n'.join(raw_result.splitlines()[:2000])
                     + '\n\n[Showing lines 1-2000 of 2001. Use offset=2001 to continue.]')
    assert raw_by_id['call-native-read-0'] == first_raw
    coordinate_header = '[原文行号｜制表符后为该行正文]\n'

    def without_coordinates(text):
        if not text.startswith(coordinate_header):
            return text
        lines = text.removeprefix(coordinate_header).split('\n')
        assert all(line.startswith(f'{number}\t') for number, line in enumerate(lines, 1))
        return '\n'.join(line.split('\t', 1)[1] for line in lines)

    for request in requests:
        system = '\n'.join(message['content'] for message in request['messages'] if message['role'] == 'system')
        assert system.count('当前任务工具剩余额度') == 1
        assert [tool['function']['name'] for tool in request['tools']] == [provider_tool]
        for message in request['messages']:
            if message['role'] != 'tool':
                continue
            raw = raw_by_id[message['tool_call_id']]
            text = message['content']
            if text == raw:
                continue
            if text.startswith(coordinate_header):
                assert not (mcp or limited or native_boundary or message['tool_call_id'] == 'call-native-read-next')
                assert without_coordinates(text) == raw.replace('\r\n', '\n').removesuffix('\n')
                continue
            assert '工具结果已截断' in text or '已移出当前上下文' in text
            assert raw != text
            if '工具结果已截断' in text:
                prefix = text.partition('\n...[工具结果已截断')[0]
                assert raw.startswith(prefix)
                if not mcp and 'offset=' in text:
                    offset = int(re.search(r'offset=(\d+)', text)[1])
                    initial = read_args.get('offset', 1)
                    if message['tool_call_id'] == 'call-native-read-next':
                        previous, = (item['content'] for item in requests[1]['messages'] if item['role'] == 'tool')
                        initial = int(re.search(r'offset=(\d+)', previous)[1])
                    assert offset == initial + prefix.count('\n') + 1
    observations = [event['detail'] for event in runtime.events(task_id) if event['type'] == 'pi_context_view']
    assert len(observations) == len(requests) + len(resumed_requests)
    assert all((view['utf8_bytes'] + 2) // 3 + 1024 + 1024 <= context_window for view in observations)
    assert all(view['model_call_id'] == context_call for view in observations)
    assert any(view['components']['tool_result_bytes'] > 0 for view in observations)
    assert all(sum(value for key, value in view['components'].items() if key != 'message_count')
               == view['utf8_bytes'] for view in observations)
    if read_count == 5 and context_window == 8192:
        assert any(message['content'] != raw_by_id[message['tool_call_id']]
                   for message in requests[1]['messages'] if message['role'] == 'tool')
    if context_window == 65536:
        # No pressure: large read/MCP outputs and old results are not arbitrarily clipped.
        assert all(message['content'] == raw_by_id[message['tool_call_id']]
                   or (message['content'].startswith(coordinate_header)
                       and without_coordinates(message['content']) == raw_by_id[message['tool_call_id']]
                           .replace('\r\n', '\n').removesuffix('\n'))
                   for request in requests for message in request['messages'] if message['role'] == 'tool')
    reported_responses = len(requests) if report_final_usage else len(requests) - 1
    assert result.tokens == 14 + 20 * (reported_responses - 1)
    assert result.tokens_partial is (not report_final_usage)
    assert result.token_usage.input == 11 + 17 * (reported_responses - 1)
    assert result.token_usage.output == 3 * reported_responses
    assert result.token_usage.cache_read == result.token_usage.cache_write == 0
    assert set(result.token_usage.partial_fields) == (set() if report_final_usage else
                                                      {'input', 'output', 'cache_read', 'cache_write'})
    assert len(executed) == int(mcp)
    traces = runtime.tool_calls(task_id)
    assert {trace['call_id'] for trace in traces} == set(raw_by_id)
    assert all(trace['status'] == 'ok' for trace in traces)
    assert runtime.task(task_id)['tool_proposals'] == len(raw_by_id)
    assert runtime.task(task_id)['tool_calls'] == len(raw_by_id)


@pytest.mark.parametrize(('tool_name', 'authorized', 'proposal_limit', 'reuse_session', 'existing', 'disconnect'), [
    ('bash', True, None, False, None, None), ('edit', True, None, False, '\ufeffbefore\r\nunchanged', None),
    ('write', True, None, False, None, None), ('write', False, None, False, None, None),
    pytest.param('write', True, None, True, None, None, id='write-large-native-payload'),
    pytest.param('write', True, None, True, None, 'large_context_limit', id='write-large-payload-small-window'),
    ('write', True, 0, False, None, None), ('write', True, 0, True, None, None),
    ('write', True, None, False, 'original', None),
    pytest.param('write', True, None, True, 'original', 'approve', id='approved-overwrite'),
    pytest.param('write', True, None, True, 'original', 'approve_changed', id='approved-overwrite-changed'),
    pytest.param('write', True, None, True, 'original', 'approve_racing', id='approved-overwrite-racing'),
    pytest.param('write', True, None, True, 'original', 'approve_changed_arguments', id='approved-overwrite-arguments'),
    pytest.param('write', True, None, True, 'original', 'approve_no_budget', id='approved-overwrite-budget'),
    ('edit', True, None, False, 'before\nbefore', None),
    pytest.param('write', True, None, False, None, 'target_created_after_review', id='write-racing-create'),
    pytest.param('write', True, None, True, None, 'target_created_after_review', id='session-write-racing-create'),
    ('write', True, None, False, None, 'disconnect_before_review'),
    pytest.param('write', True, None, True, None, 'policy_timeout', id='tool-policy-timeout'),
    pytest.param('bash', True, None, True, None, 'bash_timeout', id='native-bash-timeout'),
    pytest.param('bash', True, None, False, None, 'docker_sandbox', id='docker-sandbox'),
    pytest.param('bash', False, None, False, None, 'docker_sandbox', id='docker-sandbox-denied'),
    ('write', True, None, True, None, 'disconnect_after_review'),
    ('write', False, None, True, None, 'disconnect_after_denial'),
    pytest.param('read', True, None, True, '未授权的首稿正文', None, id='scoped-read-denial'),
    pytest.param('read', True, None, True, None, 'read_missing', id='scoped-read-missing'),
    pytest.param('read', True, None, True, None, 'read_directory', id='scoped-read-directory'),
    pytest.param('read', True, None, True, None, 'read_relative', id='scoped-read-relative'),
    pytest.param('read', True, None, True, '冻结正文', 'replay_read', id='replay-read-snapshot'),
    pytest.param('read', True, None, True, '冻结正文', 'replay_carried_read', id='replay-carried-read'),
    pytest.param('write', True, None, True, '原始文件', 'replay_write', id='replay-isolated-write'),
    pytest.param('edit', True, None, True, '不同的宿主正文', 'replay_edit', id='replay-isolated-edit'),
    pytest.param('edit', True, None, True, '不同的宿主正文', 'replay_edit_read', id='replay-edit-read'),
    pytest.param('edit', True, None, True, '不同的宿主正文', 'replay_edit_read_missing', id='replay-edit-read-missing'),
    pytest.param('edit', True, None, True, None, 'replay_edit_changed', id='replay-edit-digest-conflict'),
    pytest.param('write', True, 1, False, None, 'unadvertised', id='unadvertised-tool'),
    pytest.param('write', True, 0, True, None, 'unadvertised', id='unadvertised-tool-budget'),
])
@pytest.mark.parametrize('reported_usage', [True, False])
def test_real_pi_worker_applies_policy_before_running_native_tools(tmp_path, tool_name, authorized,
                                                                 proposal_limit, reuse_session, existing,
                                                                 disconnect, monkeypatch, reported_usage):
    context_limited = disconnect == 'large_context_limit'
    if context_limited:
        disconnect = None
    replay_read = disconnect == 'replay_read'
    replay_carried_read = disconnect == 'replay_carried_read'
    replay_write = disconnect == 'replay_write'
    replay_read_after_edit = disconnect in {'replay_edit_read', 'replay_edit_read_missing'}
    missing_edit_output = disconnect == 'replay_edit_read_missing'
    replay_edit = replay_read_after_edit or disconnect in {'replay_edit', 'replay_edit_changed'}
    replay_edit_changed = disconnect == 'replay_edit_changed'
    if replay_read or replay_carried_read or replay_write or replay_edit:
        disconnect = None
    read_diagnostic = disconnect if disconnect in {'read_missing', 'read_directory', 'read_relative'} else None
    if read_diagnostic:
        disconnect = None
    unadvertised = disconnect == 'unadvertised'
    if unadvertised:
        disconnect = None
    docker_sandbox = disconnect == 'docker_sandbox'
    docker_calls = []
    if docker_sandbox:
        disconnect = None
        image = os.environ.get('OUTPOST_TEST_SANDBOX_IMAGE_ID')
        sandbox = DockerSandbox(image or 'sha256:' + '0' * 64, state=tmp_path)

        async def docker(*args, timeout):
            docker_calls.append(args)
            return SandboxResult(0, 'gvisor-fixture' if args[1] == 'exec' else '', False)

        if image is None:
            monkeypatch.setattr(sandbox, '_docker', docker)
            monkeypatch.setattr('personal_ai.runtime.docker_sandbox.os.getuid', lambda: 1000)
    else:
        sandbox = None
    bash_timeout = disconnect == 'bash_timeout'
    if bash_timeout:
        disconnect = None
    target = tmp_path / f'{tool_name}.txt'
    if existing is not None:
        target.write_bytes(existing.encode('utf-8'))
    if tool_name == 'read':
        if read_diagnostic == 'read_directory':
            target.mkdir()
        arguments = {'path': target.name if read_diagnostic == 'read_relative' else str(target)}
        capability = 'document.read'
        material = tmp_path / 'material.md'
        material.write_text('获准读取的原始材料')
    elif tool_name == 'edit':
        arguments = {'path': str(target), 'edits': [{'oldText': 'before', 'newText': 'after'}]}
        capability = 'artifact.edit'
    elif tool_name == 'write':
        content = 'written by native tool\n'
        if reuse_session and authorized and proposal_limit is None and not disconnect:
            content = '写入正文\n' * 6000
            assert 65536 < len(content.encode('utf-8')) < 256 * 1024
        arguments = {'path': '../write.txt', 'content': content}
        if existing is not None:
            arguments['overwrite'] = True
        capability = 'artifact.write'
    else:
        arguments = {'command': 'sleep 10', 'timeout': 1} if bash_timeout else {'command': 'printf native-bash'}
        if docker_sandbox:
            arguments = {'command': 'pwd'}
        capability = 'shell.command'
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(payload)
            has_tool_result = any(message.get('role') == 'tool' for message in payload['messages'])
            if replay_read_after_edit and len(requests) == 2:
                delta = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'call-replay-read-after', 'type': 'function',
                    'function': {'name': 'read', 'arguments': json.dumps({'path': str(target)})},
                }]}
                finish_reason = 'tool_calls'
            elif docker_sandbox and authorized and len(requests) == 2:
                delta = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': 'call-docker-next', 'type': 'function',
                    'function': {'name': 'bash', 'arguments': json.dumps({'command': 'printf docker-next'})},
                }]}
                finish_reason = 'tool_calls'
            elif has_tool_result:
                delta = {'role': 'assistant', 'content': f'{tool_name} 完成'}
                finish_reason = 'stop'
            else:
                delta = {'role': 'assistant', 'tool_calls': [{
                    'index': 0, 'id': f'call-native-{tool_name}', 'type': 'function',
                    'function': {'name': tool_name, 'arguments': json.dumps(arguments)},
                }]}
                finish_reason = 'tool_calls'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0, 'delta': delta,
                     'finish_reason': finish_reason}]}
            if reported_usage:
                chunk['usage'] = {'prompt_tokens': 11, 'completion_tokens': 3, 'total_tokens': 14}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()

    state = tmp_path / f'state-{tool_name}'
    (state / 'pi').mkdir(parents=True)
    (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
        'api': 'openai-completions', 'baseUrl': 'http://127.0.0.1:0/v1', 'apiKey': 'fixture',
        'models': [{'id': 'fixture', 'contextWindow': 262144 if tool_name == 'write' and len(content) > 10000 and not context_limited else 8192, 'maxTokens': 1024}],
    }}}))

    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        config = json.loads((state / 'pi/models.json').read_text())
        config['providers']['fixture']['baseUrl'] = f'http://127.0.0.1:{model.server_port}/v1'
        (state / 'pi/models.json').write_text(json.dumps(config))
        Thread(target=model.serve_forever, daemon=True).start()
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        task_id = runtime.create_task(f'执行 {tool_name}', tool_proposal_limit=proposal_limit)
        session_id = runtime.create_session(task_id)
        permission = PermissionBroker()
        if authorized:
            permission.authorize({'document.read' if unadvertised else capability}, expires_at=FUTURE,
                                 read_files=[str(material)] if tool_name == 'read' else None,
                                 write_roots=[str(tmp_path)] if not unadvertised and tool_name in ('write', 'edit') else None)
        if read_diagnostic:
            permission.read_roots = frozenset({str(tmp_path)})
        if replay_read_after_edit:
            permission.capabilities |= {'document.read'}
        if replay_read or replay_carried_read or replay_read_after_edit:
            permission.read_files = frozenset({str(target)})
        if replay_carried_read:
            target.rename(target.with_suffix('.archived'))
        runtime.set_permission(task_id, permission)
        adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None), reuse_session=reuse_session)
        if replay_read:
            review_reserved = adapter._review_reserved

            async def replace_original_after_review(*args):
                result = await review_reserved(*args)
                if 'read_snapshot_path' in result:
                    target.write_text('变更后的正文')
                return result

            monkeypatch.setattr(adapter, '_review_reserved', replace_original_after_review)
        if missing_edit_output:
            finish_tool_call = runtime.finish_tool_call

            def corrupt_snapshot_before_capture(record_id, **kwargs):
                if path := kwargs.get('replay_file_path'):
                    Path(path).write_text('摘要不匹配')
                return finish_tool_call(record_id, **kwargs)

            monkeypatch.setattr(runtime, 'finish_tool_call', corrupt_snapshot_before_capture)
        adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                             policy=PolicyReview(allowed_roots=(tmp_path,), writable_roots=(tmp_path,),
                                                  replay_read_digests={target: {sha256(existing.encode()).hexdigest()}}
                                                  if replay_read or replay_carried_read else {target: {sha256(b'after').hexdigest()}}
                                                  if replay_read_after_edit else {} if replay_write or replay_edit else None,
                                                  replay_write_digests={target: sha256(content.encode()).hexdigest()}
                                                  if replay_write else {},
                                                  replay_output_bytes={target: existing.encode()} if replay_carried_read
                                                  else {target: b'before'} if replay_read_after_edit else {},
                                                  replay_edits={target: (b'before', sha256(b'before').hexdigest(),
                                                                        sha256(b'wrong' if replay_edit_changed else b'after').hexdigest())}
                                                  if replay_edit else {},
                                                  allowed_commands=frozenset({'sleep'} if bash_timeout else {'pwd', 'printf'}),
                                                  docker_sandbox=sandbox),
                             permission=permission)
        target_created_after_review = disconnect == 'target_created_after_review'
        if target_created_after_review:
            disconnect = None
            original_review = adapter._review

            async def review_then_create(request, reader=None):
                decision = await original_review(request, reader)
                assert decision == {'allowed': True}
                target.write_text('parallel creation', encoding='utf-8')
                return decision

            monkeypatch.setattr(adapter, '_review', review_then_create)
        approval_case = disconnect in {
            'approve', 'approve_changed', 'approve_racing', 'approve_changed_arguments', 'approve_no_budget',
        }
        approval_budget_exhausted = disconnect == 'approve_no_budget'
        approval_arguments_changed = disconnect == 'approve_changed_arguments'
        approval_target_changed = disconnect == 'approve_changed'
        approval_target_racing = disconnect == 'approve_racing'
        if approval_case:
            disconnect = None
        if disconnect:
            async def disconnect_bridge(reader, writer):
                try:
                    request = json.loads(await reader.readline())
                    if request.get('kind') == 'pi_tool_budget':
                        writer.write((json.dumps({'id': request['id'], 'result': {
                            'allowed': True, 'budget_notice': '工程测试：按原工具额度执行。'}}) + '\n').encode())
                        await writer.drain()
                        return
                    if request.get('kind') == 'pi_context_view':
                        writer.write((json.dumps({'id': request['id'], 'result': {'allowed': True}}) + '\n').encode())
                        await writer.drain()
                        return
                    if disconnect == 'policy_timeout':
                        await reader.read()
                    elif disconnect == 'disconnect_after_review':
                        assert (await adapter._review(request)) == {'allowed': True}
                    elif disconnect == 'disconnect_after_denial':
                        assert (await adapter._review(request))['reason'] == 'permission_not_authorized'
                finally:
                    writer.close()
                    await writer.wait_closed()

            monkeypatch.setattr(adapter, '_handle_connection', disconnect_bridge)

        async def run():
            try:
                if disconnect:
                    return await AgentLoop(adapter, runtime).run(task_id, session_id, '写入草稿')
                return await adapter.send([Message('user', f'执行 {tool_name}')], PI_TOOL_BINDINGS)
            finally:
                await adapter.close()

        async def run_with_approval():
            def adapter_factory():
                instance = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None), reuse_session=True)
                if approval_target_racing:
                    review = instance._review

                    async def review_then_change(request, reader=None):
                        result = await review(request, reader)
                        if result.get('overwrite'):
                            target.write_text('concurrent edit')
                        return result

                    monkeypatch.setattr(instance, '_review', review_then_change)
                return instance

            service = RuntimeService(
                runtime, adapter_factory,
                policy_factory=lambda: PolicyReview(writable_roots=(tmp_path,)),
                permission_factory=PermissionBroker, max_tool_calls=0 if approval_budget_exhausted else 1,
            )
            handle = await service.submit('改写草稿', start_paused=True)
            number = handle.task_id
            assert await service.authorize(number, {'artifact.write'}, expires_at=FUTURE)
            assert await service.resume(number)
            first = await service.wait(number)
            assert (first.status, first.reason) == ('blocked', 'overwrite_requires_explicit_authorization')
            proposal, = service.status(number)['write_previews']
            assert target.read_text() == 'original'
            assert await service.retry(number, overwrite_record_id=proposal['tool_record_id'] + 1) is None
            if approval_target_changed:
                target.write_text('concurrent edit')
            if approval_arguments_changed:
                arguments['content'] = 'different content'
            assert await service.retry(number, overwrite_record_id=proposal['tool_record_id'])
            second = await service.wait(number)
            assert await service.retry(number, overwrite_record_id=proposal['tool_record_id']) is None
            calls = runtime.tool_calls(number)
            assert len(calls) == 2
            if approval_budget_exhausted:
                assert (second.status, second.reason) == ('blocked', 'tool_budget_exhausted')
                assert (calls[-1]['status'], calls[-1]['reason']) == ('denied', 'tool_budget_exhausted')
                assert runtime.task(number)['tool_calls'] == 0
                assert service.status(number)['artifacts'] == []
                assert target.read_text() == 'original'
            elif approval_arguments_changed:
                assert second.reason == 'approved_overwrite_not_executed'
                assert calls[-1]['reason'] == 'overwrite_approval_scope'
                assert runtime.task(number)['tool_calls'] == 0
                assert target.read_text() == 'original'
            elif approval_target_changed:
                assert second.reason == 'overwrite_target_changed'
                assert calls[-1]['reason'] == 'overwrite_target_changed'
                assert runtime.task(number)['tool_calls'] == 0
                assert target.read_text() == 'concurrent edit'
            elif approval_target_racing:
                assert second.reason == 'approved_overwrite_failed'
                assert calls[-1]['status'] == 'failed'
                assert runtime.task(number)['tool_calls'] == 1
                assert target.read_text() == 'concurrent edit'
            else:
                assert calls[-1]['status'] == 'ok'
                assert runtime.task(number)['tool_calls'] == 1
                assert target.read_text() == content
                saved = service.status(number)['write_previews'][-1]['snapshot_artifact_id']
                assert service.read_artifact(number, saved)['content'] == 'original'
            await service.shutdown()

        if approval_case:
            asyncio.run(run_with_approval())
            model.shutdown()
            return
        result = asyncio.run(run())
        model.shutdown()

    grant = ('read' if unadvertised else tool_name) if authorized else '无'
    expected_tools = [grant, 'read'] if replay_read_after_edit else [grant]
    if authorized:
        assert [tool['function']['name'] for tool in requests[0]['tools']] == expected_tools
    if unadvertised and proposal_limit:
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason']) == ('denied', 'capability_not_authorized')
        assert runtime.task(task_id)['tool_proposals'] == 1
        assert runtime.task(task_id)['tool_calls'] == 0
        assert not target.exists()
        return
    dispatched_prompt = json.dumps(requests[0]['messages'], ensure_ascii=False)
    assert f"当前任务已获能力授权的工具为 {'、'.join(expected_tools)}。" in dispatched_prompt
    assert ('首次读取就按要求填写 offset（从第 1 行起）和 limit（行数）' in dispatched_prompt) == ('read' in expected_tools)
    assert ('首次调用 read 使用默认读取范围' in dispatched_prompt) == ('read' in expected_tools)
    assert ('读取成功且没有分页或截断提示时，直接使用已返回的内容完成任务' in dispatched_prompt) == ('read' in expected_tools)
    if context_limited:
        assert result.stop_reason == 'context_limit'
        assert result.tokens == (14 if reported_usage else None)
        assert len(requests) == 1
        assert target.read_text() == content
        assert runtime.tool_calls(task_id)[0]['status'] == 'ok'
        blocked = [event['detail'] for event in runtime.events(task_id) if event['type'] == 'pi_context_blocked']
        assert len(blocked) == 1
        assert blocked[0]['breakdown']['floor_view']['assistant_tool_calls_bytes'] > 65536
        assert '写入正文' not in json.dumps(blocked, ensure_ascii=False)
        return

    if disconnect:
        assert len(requests) == 1
        assert not target.exists()
        assert runtime.artifacts(task_id) == []
        trace, = runtime.tool_calls(task_id)
        if disconnect == 'disconnect_after_review':
            assert (result.status, result.reason) == ('awaiting_user', 'tool_result_missing')
            assert (trace['status'], trace['side_effect']) == ('unknown', 'filesystem')
        else:
            stop = 'tool_policy_timeout' if disconnect == 'policy_timeout' else 'tool_policy_unavailable'
            assert (result.status, result.reason) == ('blocked', stop)
            reason = stop if authorized else 'permission_not_authorized'
            assert (trace['status'], trace['reason'], trace['side_effect']) == ('denied', reason, 'none')
            diagnosis = RuntimeService(runtime, PiModelAdapter).diagnose(task_id)
            assert diagnosis['reason'] == stop
            assert diagnosis['repair_layer'] == 'none'
            assert 'Pi 工具审查' in diagnosis['next_action']
            assert '累计用量' in diagnosis['next_action']
        return
    if proposal_limit == 0:
        assert result.tokens == (14 if reported_usage else None)
        assert result.tokens_partial is False
        assert result.token_usage.input == (11 if reported_usage else None)
        assert result.token_usage.output == (3 if reported_usage else None)
        assert result.stop_reason == 'tool_proposal_limit'
        assert result.text is None
        assert len(requests) == 1
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason']) == ('denied', 'tool_proposal_limit')
        assert not target.exists()
        return
    if target_created_after_review:
        assert target.read_text(encoding='utf-8') == 'parallel creation'
        trace, = runtime.tool_calls(task_id)
        assert trace['status'] == 'failed'
        return
    if tool_name == 'write' and existing is not None and not replay_write:
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason']) == ('denied', 'overwrite_requires_explicit_authorization')
        assert target.read_text(encoding='utf-8') == 'original'
        preview, = runtime.edit_previews(task_id, tool='write')
        assert preview['status'] == 'denied'
        assert preview['path'] == str(target)
        assert preview['before_sha256'] == sha256(b'original').hexdigest()
        assert preview['after_sha256'] == sha256(content.encode()).hexdigest()
        assert '-original' in preview['diff'] and '+written by native tool' in preview['diff']
        assert runtime.artifacts(task_id) == []
        assert result.stop_reason == 'overwrite_requires_explicit_authorization'
        assert len(requests) == 1
        return
    if not authorized:
        assert result.stop_reason == 'permission_not_authorized' and result.text is None
    else:
        assert result.text == f'{tool_name} 完成'
    if docker_sandbox and authorized:
        assert len(requests) == 3
        traces = runtime.tool_calls(task_id)
        assert [trace['status'] for trace in traces] == ['ok', 'ok']
        expected = ['gvisor-fixture', 'gvisor-fixture'] if docker_calls else ['/work', 'docker-next']
        tool_messages = [message['content'].strip() for message in requests[-1]['messages'] if message.get('role') == 'tool']
        assert tool_messages == expected
        if docker_calls:
            assert [args[1] for args in docker_calls] == ['ls', 'create', 'start', 'exec', 'exec', 'rm']
            assert docker_calls[3][2] == docker_calls[4][2]
        assert len([event for event in runtime.events(task_id) if event['type'] == 'docker_sandbox_command']) == 2
        assert not list(state.glob('sandbox-*'))
        return
    if replay_read_after_edit:
        assert len(requests) == 3
        mutation, read = runtime.tool_calls(task_id)
        assert mutation['status'] == 'ok' and mutation['finished_at'] < read['created_at']
        assert target.read_text() == existing
        with runtime.store.session() as db:
            read_evidence = db.execute('SELECT sha256 FROM runtime_read_evidence WHERE tool_record_id=?',
                                       (read['id'],)).fetchone()
        if missing_edit_output:
            assert (read['status'], read['reason']) == ('denied', 'replay_edit_output_unavailable')
            assert read_evidence is None and not any(item['kind'] == 'runtime_file' for item in runtime.artifacts(task_id))
        else:
            assert read['status'] == 'ok' and read_evidence['sha256'] == sha256(b'after').hexdigest()
            assert any(message.get('role') == 'tool' and message['content'] == 'after'
                       for message in requests[2]['messages'])
        return
    assert len(requests) == 2
    assert any(message.get('role') == 'tool' for message in requests[1]['messages'])
    if replay_edit:
        trace, = runtime.tool_calls(task_id)
        if replay_edit_changed:
            assert (trace['status'], trace['reason']) == ('denied', 'replay_write_evidence_changed')
            assert not target.exists()
        else:
            assert trace['status'] == 'ok'
            assert target.read_text() == existing
            artifact, = [item for item in runtime.artifacts(task_id) if item['kind'] == 'runtime_file']
            saved = runtime.read_artifact(task_id, artifact['id'])
            assert saved['path'] == str(target) and saved['content'] == 'after'
        assert not list(state.glob('replay-edit-*'))
        return
    if replay_write:
        result_message, = [message for message in requests[1]['messages'] if message.get('role') == 'tool']
        assert str(target) in result_message['content'] and 'replay-write-' not in result_message['content']
        assert target.read_text() == existing
        artifact, = [item for item in runtime.artifacts(task_id) if item['kind'] == 'runtime_file']
        saved = runtime.read_artifact(task_id, artifact['id'])
        assert saved['path'] == str(target) and saved['content'] == content
        assert not list(state.glob('replay-write-*'))
        return
    if replay_read:
        result_message, = [message for message in requests[1]['messages'] if message.get('role') == 'tool']
        assert result_message['content'] == existing
        assert 'replay-read-' not in json.dumps(requests[1]['messages'])
        assert target.read_text() == '变更后的正文'
        trace, = runtime.call_trace(task_id)['tool_calls']
        assert trace['status'] == 'ok' and 'read_evidence_sha256' not in trace
        assert not list(state.glob('replay-read-*'))
        return
    if replay_carried_read:
        result_message, = [message for message in requests[1]['messages'] if message.get('role') == 'tool']
        assert result_message['content'] == existing and not target.exists()
        trace, = runtime.call_trace(task_id)['tool_calls']
        assert trace['read_evidence_sha256'] == sha256(existing.encode()).hexdigest()
        assert not list(state.glob('replay-read-*'))
        return
    if tool_name == 'read' and read_diagnostic:
        reason, hint = {
            'read_missing': ('read_path_not_found', '不存在该文件'),
            'read_directory': ('read_target_is_directory', '目标是目录'),
            # Pi resolves relative paths against its workspace before policy review.
            'read_relative': ('read_path_not_found', '不存在该文件'),
        }[read_diagnostic]
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason']) == ('denied', reason)
        assert runtime.task(task_id)['tool_calls'] == 0
        result_message, = [message for message in requests[1]['messages'] if message.get('role') == 'tool']
        assert hint in result_message['content']
        assert '请求用户明确授权' not in result_message['content']
        return
    if tool_name == 'read':
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason']) == ('denied', 'path_outside_authorized_files')
        assert runtime.task(task_id)['tool_calls'] == 0
        result_message, = [message for message in requests[1]['messages'] if message.get('role') == 'tool']
        assert '已拒绝读取' in result_message['content']
        assert '请在对话中请求用户明确授权' in result_message['content']
        assert existing not in result_message['content']
        return
    if existing == 'before\nbefore':
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason']) == ('denied', 'edit_requires_unique_exact_match')
        assert target.read_text(encoding='utf-8') == existing
        assert runtime.edit_previews(task_id) == []
        assert runtime.artifacts(task_id) == []
        return
    if not authorized:
        trace, = runtime.tool_calls(task_id)
        assert (trace['status'], trace['reason'], trace['side_effect']) == (
            'denied', 'permission_not_authorized', 'none',
        )
        assert not target.exists()
        assert not docker_calls
        assert not any(event['type'] == 'docker_sandbox_command' for event in runtime.events(task_id))
        return
    observations = [event for event in runtime.events(task_id) if event['type'] == 'pi_context_view']
    assert len(observations) == 2
    assert all(set(event['detail']) == {'json_chars', 'utf8_bytes', 'model_call_id', 'components'} for event in observations)
    events = [event['type'] for event in runtime.events(task_id) if event['type'] not in {'pi_context_view', 'pi_context_compacted'}]
    assert events[:2] == ['task_created', 'session_started']
    expected_events = ['tool_reviewed', 'tool_started', 'approval_decision']
    decision, = [event['detail'] for event in runtime.events(task_id) if event['type'] == 'approval_decision']
    assert decision['outcome'] == 'allow'
    if tool_name in ('write', 'edit'):
        expected_events.append('artifact_written')
        artifact, = [item for item in runtime.artifacts(task_id) if item['kind'] == 'runtime_file']
        saved = runtime.read_artifact(task_id, artifact['id'])
        assert saved['content'].encode('utf-8') == target.read_bytes()
        assert saved['sha256'] == sha256(target.read_bytes()).hexdigest()
    assert sorted(events[2:-1]) == sorted(expected_events)
    assert events[-1] == 'tool_finished'
    assert runtime.messages(session_id)[-1].role == 'tool'
    if tool_name == 'edit':
        assert target.read_bytes() == existing.replace('before', 'after').encode('utf-8')
        reopened = RuntimeStore(Store(state / 'tickets.sqlite3'))
        preview, = reopened.edit_previews(task_id)
        snapshot = reopened.read_artifact(task_id, preview['snapshot_artifact_id'])
        assert export_runtime_artifact(snapshot, tmp_path / 'export').read_bytes() == existing.encode('utf-8')
        assert preview['status'] == 'ok' and preview['path'] == str(target)
        assert '-before\n' in preview['diff'] and '+after\n' in preview['diff']
        assert preview['diff'] not in str(runtime.events(task_id))
    elif tool_name == 'write':
        assert target.read_text(encoding='utf-8') == content
        status = RuntimeService(runtime, FakeRunner).status(task_id)
        preview, = status['write_previews']
        assert not status['edit_previews']
        assert (preview['path'], preview['status'], preview['before_sha256']) == (str(target), 'ok', None)
        assert preview['diff'].startswith('--- /dev/null\n+++ after\n')
        assert f'+{content.splitlines()[0]}\n' in preview['diff']
        assert 'snapshot_artifact_id' not in preview
        assert content.splitlines()[0] not in str(runtime.events(task_id))
    elif bash_timeout:
        trace, = runtime.tool_calls(task_id)
        assert trace['status'] == 'failed'
        assert 'Command timed out after 1 seconds' in runtime.messages(session_id)[-1].content
        assert runtime.task(task_id)['tool_calls'] == 1
    else:
        assert 'native-bash' in runtime.messages(session_id)[-1].content


def test_chat_only_pi_adapter_ignores_grants_and_skips_tool_bridge():
    runner = FakeRunner()
    adapter = PiModelAdapter(runner, supports_tools=False, mcp_registry=object())
    adapter.bind_runtime(task_id=1, session_id=1, runtime=None, policy=PolicyReview(),
                         permission=PermissionBroker('authorized', frozenset({'document.read', 'mcp:fixture:read'}), FUTURE))

    result = asyncio.run(adapter.send([Message('user', '回答问题')], PI_TOOL_BINDINGS))

    assert result.text == 'Pi 完成'
    assert adapter._active_tools == ()


@pytest.mark.parametrize(('reason', 'started', 'tokens', 'fails_again', 'expected_calls'), [
    ('provider_http_429', False, None, False, 2),
    ('provider_http_529', False, None, False, 2),
    ('provider_http_529', False, None, True, 2),
    ('provider_http_529', True, None, False, 1),
    ('provider_overloaded', False, None, False, 2),
    ('provider_overloaded', False, None, True, 2),
    ('provider_overloaded', True, None, False, 1),
    ('provider_http_500', False, None, False, 2),
    ('provider_http_502', False, None, False, 2),
    ('provider_http_502', True, None, False, 1),
    ('provider_http_504', False, None, False, 2),
    ('provider_http_504', False, 15, False, 1),
    ('provider_http_503', False, None, True, 2),
    ('provider_connection', False, None, True, 2),
    ('provider_timeout', True, None, False, 1),
    ('provider_http_403', False, None, False, 1),
    ('provider_timeout', False, 15, False, 1),
])
def test_provider_retries_at_most_once_before_output(tmp_path, monkeypatch, reason, started, tokens, fails_again, expected_calls):
    from personal_ai.domain.calls import ModelProviderError

    async def skip_backoff(_):
        return None

    class Runner:
        calls = 0

        async def run(self, prompt, on_dispatch=None, *, extra_env=None, on_event):
            self.calls += 1
            if started:
                on_event({'type': 'text_delta', 'text': '部分回答'})
            if self.calls == 1 or fails_again:
                raise WorkerError('private provider response', reason=reason, tokens=tokens)
            return WorkerResult(text='完成', tokens=5, token_usage={'input': 0, 'output': 5})

    monkeypatch.setattr('personal_ai.adapters.pi.model.asyncio.sleep', skip_backoff)
    runner = Runner()
    adapter = PiModelAdapter(runner, retry_transient=True)
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('模型请求')
    session = runtime.create_session(task)
    adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime)
    if expected_calls == 2 and not fails_again:
        turn = asyncio.run(adapter.send([], ()))
        assert turn.text == '完成'
        assert (turn.tokens, turn.tokens_partial) == (5, True)
        assert (turn.token_usage.input, turn.token_usage.output) == (0, 5)
        assert turn.token_usage.partial_fields == ['input', 'output']
    else:
        with pytest.raises(ModelProviderError, match=reason):
            asyncio.run(adapter.send([], ()))
    assert runner.calls == expected_calls
    events = [item['detail'] for item in runtime.events(task) if item['type'] == 'model_provider_retry']
    assert events == ([{'reason': reason, 'model_call_id': None}] if expected_calls == 2 else [])


@pytest.mark.parametrize(('outcome', 'status', 'stop_reason', 'observer_error'), [
    ('success', 'completed', 'stop', None),
    ('provider_http_503', 'failed', 'provider_http_503', 'RuntimeError'),
    ('provider_http_503', 'failed', 'provider_http_503', 'TimeoutError'),
    ('provider_http_503', 'failed', 'provider_http_503', 'CancelledError'),
    ('output_limit', 'output_limit', 'length', 'RuntimeError'),
])
def test_runtime_persists_partial_usage_after_provider_retry(
    tmp_path, monkeypatch, outcome, status, stop_reason, observer_error,
):
    class Runner(PiRunner):
        calls = 0

        async def run(self, prompt, on_dispatch=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise WorkerError('临时故障', reason='provider_http_503')
            usage = {'tokens': 5, 'token_usage': {'input': 0, 'output': 5}}
            if outcome != 'success':
                raise WorkerError('重试停止', reason=outcome, **usage)
            return WorkerResult(text='完成', **usage)

    async def skip_backoff(_):
        pass

    monkeypatch.setattr('personal_ai.adapters.pi.model.asyncio.sleep', skip_backoff)
    monkeypatch.setattr('personal_ai.runtime.turn.MODEL_OBSERVER_TIMEOUT', 0.02)
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    observed = []
    failed = []
    sibling_finished = asyncio.Event()
    sibling_observations = []

    async def observe_failure(payload):
        call, = runtime.model_calls(payload['task_id'])
        assert call['status'] == ('completed' if outcome == 'output_limit' else 'failed')
        assert call['id'] == payload['model_call_id']
        failed.append(payload.copy())
        payload['tokens'] = -1
        await sibling_finished.wait()
        if observer_error == 'TimeoutError':
            await asyncio.Event().wait()
        if observer_error == 'CancelledError':
            raise asyncio.CancelledError('观察器异常正文')
        raise RuntimeError('观察器异常正文')

    def observe_sibling(payload):
        sibling_observations.append(payload)
        sibling_finished.set()

    service = RuntimeService(
        runtime, lambda: PiModelAdapter(runner, retry_transient=True),
        hooks=RuntimeHooks({'after_model_call': observed.append,
                            'after_model_failure': [observe_failure, observe_sibling]}),
    )

    async def run():
        try:
            handle = await service.submit('核对重试用量')
            return handle.task_id, await service.wait(handle.task_id)
        finally:
            await service.shutdown()

    task_id, result = asyncio.run(run())
    assert result.status == status and runner.calls == 2
    trace = service.call_trace(task_id)
    call, = trace['model_calls']
    retry, = trace['provider_retry_events']
    assert retry['model_call_id'] == call['id'] and retry['reason'] == 'provider_http_503'
    expected_observations = [call['id']] if status == 'completed' else []
    assert [item['model_call_id'] for item in observed] == expected_observations
    if status != 'completed':
        failure, = failed
        assert failure == {'task_id': task_id, 'session_id': call['session_id'], 'turn': call['turn'],
                           'model_call_id': call['id'], 'stop_reason': stop_reason, 'tokens': 5}
        assert sibling_observations == [failure]
        failure_event, = [event['detail'] for event in runtime.events(task_id)
                          if event['type'] == 'runtime_hook_failed']
        assert failure_event == {'hook': 'after_model_failure', 'error': observer_error}
    else:
        assert failed == sibling_observations == []
    assert (call['stop_reason'], call['tokens'], call['tokens_partial']) == (stop_reason, 5, True)
    usage = service.status(task_id)['usage']
    assert (usage['reported_tokens'], usage['token_status']) == (5, 'partial')
    assert usage['token_breakdown']['input'] == {'tokens': 0, 'status': 'partial'}
    assert usage['token_breakdown']['output'] == {'tokens': 5, 'status': 'partial'}
    assert usage['token_breakdown']['cache_read'] == {'tokens': None, 'status': 'unknown'}


@pytest.mark.parametrize(('protocol', 'resource', 'http_failure', 'reasoning_tokens'), [
    ('openai-responses', 'responses', None, None), ('anthropic-messages', 'messages', None, None),
    ('openai-responses', 'responses', 429, None),
    ('openai-responses', 'responses', 'dev_model_budget', None),
    ('openai-responses', 'responses', 400, None),
    ('anthropic-messages', 'messages', 'overloaded_event', None),
    ('openai-responses', 'responses', None, 'omitted'),
    ('openai-responses', 'responses', None, 0),
    ('openai-responses', 'responses', None, 5),
    ('openai-responses', 'responses', None, 'invalid'),
    ('openai-responses', 'responses', None, 'reasoning_only'),
])
def test_provider_http_sends_tool_output_with_original_call_id(tmp_path, protocol, resource, http_failure, reasoning_tokens):
    output_limited = reasoning_tokens is not None
    reasoning_only = reasoning_tokens == 'reasoning_only'
    expected_reasoning = 5 if reasoning_only else (reasoning_tokens if isinstance(reasoning_tokens, int) else None)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    notes = workspace / 'notes.md'
    read_body = '标题\n\nfixture-read-token\n  保留缩进\n\n末行\n'
    notes.write_text(read_body, encoding='utf-8')
    call_id = 'call_fixture_read' if protocol == 'openai-responses' else 'toolu_fixture_read'
    requests = []

    class StreamingEndpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.path, payload))
            if http_failure == 'overloaded_event' and len(requests) == 2:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"private fixture"}}\n\n')
                return
            if http_failure in (400, 429) and len(requests) == 2:
                message = ('fixture rate limit' if http_failure == 429
                           else 'function_call_output requires call_id on HTTP requests')
                self.send_response(http_failure)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({'error': {'message': message}}).encode())
                return
            events = self.responses_events() if protocol == 'openai-responses' else self.messages_events()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for event in events:
                if protocol == 'anthropic-messages':
                    self.wfile.write(f"event: {event['type']}\n".encode())
                self.wfile.write(f'data: {json.dumps(event)}\n\n'.encode())

        @staticmethod
        def responses_events():
            if len(requests) == 1:
                item = {'type': 'function_call', 'id': 'fc_fixture', 'name': 'read', 'call_id': call_id,
                        'arguments': json.dumps({'path': str(notes)}), 'status': 'completed'}
            elif reasoning_only:
                item = {'type': 'reasoning', 'id': 'rs_fixture', 'summary': []}
            else:
                item = {'type': 'message', 'id': 'msg_fixture', 'role': 'assistant', 'status': 'completed',
                        'content': [{'type': 'output_text', 'text': '已读取 fixture-read-token', 'annotations': []}]}
            response = {'id': f'resp_fixture_{len(requests)}', 'status': 'completed',
                        'output': [item], 'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15}}
            if output_limited and len(requests) == 2:
                response.update(status='incomplete', incomplete_details={'reason': 'max_output_tokens'})
                if reasoning_tokens != 'omitted':
                    response['usage']['output_tokens_details'] = {'reasoning_tokens': 6 if reasoning_tokens == 'invalid' else expected_reasoning}
            return [
                {'type': 'response.created', 'response': response | {'status': 'in_progress', 'output': []}},
                {'type': 'response.output_item.added', 'output_index': 0, 'item': item | {'status': 'in_progress'}},
                {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                {'type': f"response.{response['status']}", 'response': response},
            ]

        @staticmethod
        def messages_events():
            is_tool = len(requests) == 1
            block = ({'type': 'tool_use', 'id': call_id, 'name': 'read', 'input': {}} if is_tool
                     else {'type': 'text', 'text': ''})
            delta = ({'type': 'input_json_delta', 'partial_json': json.dumps({'path': str(notes)})} if is_tool
                     else {'type': 'text_delta', 'text': '已读取 fixture-read-token'})
            return [
                {'type': 'message_start', 'message': {'id': f'msg_{len(requests)}', 'type': 'message',
                 'role': 'assistant', 'model': 'fixture', 'content': [], 'stop_reason': None,
                 'stop_sequence': None, 'usage': {'input_tokens': 10, 'output_tokens': 0}}},
                {'type': 'content_block_start', 'index': 0, 'content_block': block},
                {'type': 'content_block_delta', 'index': 0, 'delta': delta},
                {'type': 'content_block_stop', 'index': 0},
                {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use' if is_tool else 'end_turn',
                 'stop_sequence': None}, 'usage': {'output_tokens': 5}},
                {'type': 'message_stop'},
            ]

    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    with ThreadingHTTPServer(('127.0.0.1', 0), StreamingEndpoint) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': protocol,
            'baseUrl': f"http://127.0.0.1:{server.server_port}{'/v1' if resource == 'responses' else ''}",
            'apiKey': 'fixture', 'models': [{'id': 'fixture', 'contextWindow': 8192, 'maxTokens': 1024}],
        }}}))
        if http_failure == 'dev_model_budget':
            budget = state / 'dev-model-budget'
            budget.mkdir()
            (budget / 'limit').write_text('1')
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        runner = PiRunner(state, 'fixture', 'fixture', None, session_cwd=workspace)
        service = RuntimeService(runtime, lambda: PiModelAdapter(runner, reuse_session=True, retry_transient=True),
                                 permission_factory=PermissionBroker,
                                 policy_factory=lambda: PolicyReview(allowed_roots=(workspace,)))

        async def run():
            handle = await service.submit('读取测试文件', start_paused=True)
            assert await service.authorize(handle.task_id, ['document.read'], expires_at=FUTURE)
            assert await service.resume(handle.task_id)
            return handle.task_id, await service.wait(handle.task_id)

        try:
            task_id, result = asyncio.run(run())
            if output_limited:
                from personal_ai.adapters.pi.runner import WorkerError

                # Reuse the terminal SSE fixture to exercise the one-shot RSI worker too.
                turn_requests = requests[:]
                requests[:] = requests[:1]
                with pytest.raises(WorkerError) as stopped:
                    asyncio.run(runner.run('审查合成材料'))
                assert stopped.value.reason == 'output_limit'
                assert stopped.value.partial_text == (None if reasoning_only else '已读取 fixture-read-token')
                assert stopped.value.token_usage.reasoning == expected_reasoning
                assert 'reasoning' not in stopped.value.token_usage.partial_fields
                requests[:] = turn_requests
        finally:
            server.shutdown()

    if http_failure == 'dev_model_budget':
        assert (result.status, result.reason) == ('failed', 'dev_model_budget')
        call, = runtime.model_calls(task_id)
        assert (call['stop_reason'], call['tokens']) == ('dev_model_budget', 15)
        tool, = runtime.tool_calls(task_id)
        assert (tool['tool'], tool['status']) == ('read', 'ok')
        assert len(requests) == 1
        return
    if http_failure:
        reason = {429: 'provider_http_429', 400: 'provider_protocol',
                  'overloaded_event': 'provider_overloaded'}[http_failure]
        assert (result.status, result.reason) == ('failed', reason)
        call, = runtime.model_calls(task_id)
        assert call['stop_reason'] == reason
        assert (call['status'], call['tokens'], call['tokens_partial']) == ('failed', 15, 1)
        assert call['token_usage']['input'] == 10
        assert call['token_usage']['output'] == 5
        assert set(call['token_usage']['partial_fields']) == {'input', 'output', 'cache_read', 'cache_write'}
        assert not any(event['type'] == 'model_provider_retry' for event in runtime.events(task_id))
    elif output_limited:
        assert (result.status, result.reason) == ('output_limit', 'output_limit')
        call, = runtime.model_calls(task_id)
        assert (call['stop_reason'], call['tokens'], call['tokens_partial']) == ('length', 30, 0)
        assert call['token_usage']['input'] == 20
        assert call['token_usage']['output'] == 10
        assert call['token_usage']['reasoning'] == expected_reasoning
        assert ('reasoning' in call['token_usage']['partial_fields']) == (expected_reasoning is not None)
        assert not runtime.artifacts(task_id)
        partial = runtime.partial_response(task_id)
        assert partial['available'] is not reasoning_only
        assert partial.get('content') == (None if reasoning_only else '已读取 fixture-read-token')
        assert partial['complete'] is False
        assert not any(event['type'] == 'model_provider_retry' for event in runtime.events(task_id))
    else:
        assert result.text == '已读取 fixture-read-token'
    assert [path.partition('?')[0] for path, _ in requests] == [f'/v1/{resource}'] * 2
    continuation = requests[1][1]
    if protocol == 'openai-responses':
        if output_limited:
            assert [payload.get('max_output_tokens') for _, payload in requests] == [1024, 1024]
            assert all('reasoning' not in payload for _, payload in requests)
        output, = (item for item in continuation['input'] if item.get('type') == 'function_call_output')
        assert output['call_id'] == call_id
        assert output['output'] == ('[原文行号｜制表符后为该行正文]\n'
                                    '1\t标题\n2\t\n3\tfixture-read-token\n4\t  保留缩进\n5\t\n6\t末行')
        saved, = [message for message in runtime.messages(runtime.model_calls(task_id)[0]['session_id']) if message.role == 'tool']
        assert json.loads(saved.content)['summary'] == read_body
        assert continuation.get('previous_response_id') is None
    else:
        blocks = [block for message in continuation['messages'] for block in message['content']]
        output, = (block for block in blocks if block.get('type') == 'tool_result')
        assert output['tool_use_id'] == call_id
        assert 'fixture-read-token' in json.dumps(output['content'])


@pytest.mark.parametrize('error_type', [OSError, asyncio.CancelledError])
def test_pi_adapter_closes_policy_bridge_when_session_close_fails(tmp_path, error_type):
    async def run():
        class Session:
            async def close(self):
                raise error_type('session cleanup failed')

        adapter = PiModelAdapter(FakeRunner(), reuse_session=True)
        server = await asyncio.start_server(lambda _reader, writer: writer.close(), '127.0.0.1', 0)
        address = server.sockets[0].getsockname()
        adapter._session, adapter._server = Session(), server
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('保留已派发工具的记录')
        session = runtime.create_session(task)
        record = runtime.record_tool_call(task, session, ToolCall('interrupted', 'bash'),
                                          status='dispatched', side_effect='filesystem')
        adapter._pi_tool_records['interrupted'] = record
        adapter._pi_tool_arguments['interrupted'] = {'command': 'fixture'}
        adapter._pi_file_targets['interrupted'] = tmp_path / 'fixture.md'
        adapter._script_output_roots['interrupted'] = tmp_path
        try:
            with pytest.raises(error_type, match='session cleanup failed'):
                await adapter.close()
            assert not server.is_serving()
            assert adapter._server is None and adapter._session is None
            assert not adapter._pi_tool_records and not adapter._pi_tool_arguments and not adapter._script_output_roots
            assert not adapter._pi_file_targets
            assert runtime.tool_call_record(session, 'interrupted')['status'] == 'dispatched'
            assert runtime.reconcile_interrupted_tools(task, session)
            assert runtime.tool_call_record(session, 'interrupted')['status'] == 'unknown'
            with pytest.raises(ConnectionRefusedError):
                await asyncio.open_connection(*address)
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())


@pytest.mark.parametrize('retry_transient', [False, True])
@pytest.mark.parametrize('reason', ['provider_http_429', 'provider_http_503', 'provider_http_403',
                                  'provider_connection', 'provider_timeout', 'provider_protocol', 'provider_error',
                                  'pi_settings', 'session_closed', 'failed'])
@pytest.mark.parametrize('usage_mode', ['reported', 'partial', 'breakdown_only', 'unknown'])
def test_provider_failure_classification_and_usage_do_not_depend_on_retry_setting(
        tmp_path, monkeypatch, retry_transient, reason, usage_mode):
    from personal_ai.persistence.database import StateConflict

    known = usage_mode != 'unknown'
    partial = usage_mode == 'partial'
    total = 12 if usage_mode in {'reported', 'partial'} else None

    class Runner(PiRunner):
        calls = 0

        async def run(self, prompt, on_dispatch=None, **kwargs):
            self.calls += 1
            raise WorkerError('不应进入诊断的供应商响应正文', reason=reason, tokens=total,
                              tokens_partial=partial, token_usage={
                                  'input': 9 if known else None, 'output': 3 if known else None,
                                  'partial_fields': ['input', 'output'] if partial else [],
                              })

    async def skip_backoff(_):
        pass

    monkeypatch.setattr('personal_ai.adapters.pi.model.asyncio.sleep', skip_backoff)
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    runner = Runner(tmp_path, 'fixture', 'fixture', None)
    service = RuntimeService(runtime, lambda: PiModelAdapter(runner, retry_transient=retry_transient))

    async def run():
        try:
            handle = await service.submit('核对供应商错误分流')
            return handle.task_id, await service.wait(handle.task_id)
        finally:
            await service.shutdown()

    task, result = asyncio.run(run())
    expected_reason = 'model_worker_failed' if reason == 'failed' else reason
    assert (result.status, result.reason) == ('failed', expected_reason)
    expected_calls = 2 if retry_transient and not known and reason in {
        'provider_http_429', 'provider_http_503', 'provider_connection', 'provider_timeout',
    } else 1
    assert runner.calls == expected_calls
    call, = runtime.model_calls(task)
    assert (call['status'], call['stop_reason']) == ('failed', expected_reason)
    assert call['tokens'] == total
    assert call['tokens_partial'] == partial
    assert call['token_usage']['input'] == (9 if known else None)
    diagnosis = service.diagnose(task)
    assert (diagnosis['reason'], diagnosis['repair_layer']) == (expected_reason, 'none')
    assert '供应商响应正文' not in json.dumps(diagnosis, ensure_ascii=False)
    with pytest.raises(StateConflict):
        service.handoff_repair(task)
    with runtime.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM repair_runs').fetchone()[0] == 0


@pytest.mark.parametrize(('token', 'chars', 'size', 'accepted'), [
    ('valid', 20, 30, True), ('wrong', 20, 30, False),
    ('valid', True, 30, False), ('valid', -1, 30, False),
    ('valid', 20, 10, False), ('valid', 2**53, 2**53, False),
])
def test_context_observation_bridge_validates_metadata_without_using_tool_budget(tmp_path, token, chars, size, accepted):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('统计', tool_call_limit=0, tool_proposal_limit=0)
        session = runtime.create_session(task)
        call = runtime.start_model_call(task, session, 1)

        class Runner:
            async def run(self, prompt, on_dispatch=None, *, extra_env, on_event):
                reader, writer = await asyncio.open_connection(extra_env['PERSONAL_AI_TOOL_HOST'],
                                                              int(extra_env['PERSONAL_AI_TOOL_PORT']))
                request = {'id': 'observation', 'kind': 'pi_context_view',
                           'token': extra_env['PERSONAL_AI_CONTEXT_TOKEN'] if token == 'valid' else token,
                           'json_chars': chars, 'utf8_bytes': size, 'body': '不可保存的正文'}
                writer.write((json.dumps(request) + '\n').encode())
                await writer.drain()
                response = json.loads(await reader.readline())
                writer.close()
                await writer.wait_closed()
                assert ('error' not in response) is accepted
                return WorkerResult(text='完成')

        adapter = PiModelAdapter(Runner())
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime)
        adapter.bind_model_call(call)
        await adapter.send([Message('user', '统计')], ())
        events = [event for event in runtime.events(task) if event['type'] == 'pi_context_view']
        assert len(events) == int(accepted)
        if accepted:
            assert events[0]['detail'] == {'model_call_id': call, 'json_chars': chars, 'utf8_bytes': size}
        assert runtime.task(task)['tool_proposals'] == 0
        assert runtime.task(task)['tool_calls'] == 0
        assert runtime.tool_calls(task) == []

    asyncio.run(run())


@pytest.mark.parametrize('reuse_session', [False, True])
@pytest.mark.parametrize('context_limit', [None, 128])
def test_real_pi_context_observation_does_not_enable_tools_in_chat_mode(tmp_path, reuse_session, context_limit):
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'fixture', 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': '已回复'},
                                                    'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 11, 'completion_tokens': 3, 'total_tokens': 14}}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())
            self.wfile.flush()

    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    with ThreadingHTTPServer(('127.0.0.1', 0), Model) as model:
        (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{model.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'fixture', 'contextWindow': 8192, 'maxTokens': 1024}],
        }}}))
        Thread(target=model.serve_forever, daemon=True).start()
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        task = runtime.create_task('普通聊天', tool_call_limit=0, tool_proposal_limit=0,
                                   context_chars_limit=context_limit)
        session = runtime.create_session(task)
        adapter = PiModelAdapter(PiRunner(state, 'fixture', 'fixture', None), reuse_session=reuse_session,
                                 supports_tools=False)
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime)

        async def run():
            try:
                for turn in (1, 2):
                    call = runtime.start_model_call(task, session, turn)
                    adapter.bind_model_call(call)
                    messages = [Message('user', '中文及表情🙂' * (400 + turn))]
                    if context_limit is not None:
                        with pytest.raises(ContextLimit):
                            await adapter.send(messages, ())
                        break
                    result = await adapter.send(messages, ())
                    assert result.text == '已回复'
                    runtime.finish_model_call(call, status='completed', tokens=result.tokens)
            finally:
                await adapter.close()

        asyncio.run(run())
        model.shutdown()

    assert len(requests) == (2 if context_limit is None else 0)
    assert all(not request.get('tools') for request in requests)
    views = [event['detail'] for event in runtime.events(task) if event['type'] == 'pi_context_view']
    assert len(views) == (2 if context_limit is None else 1)
    if context_limit is None:
        assert views[1]['json_chars'] > views[0]['json_chars'] > 0
    else:
        assert views[0]['json_chars'] > context_limit
        blocked = [event['detail'] for event in runtime.events(task) if event['type'] == 'pi_context_blocked']
        assert len(blocked) == 1
        assert blocked[0]['breakdown']['floor_view']['system_bytes'] > 0
        assert '中文及表情' not in json.dumps(blocked, ensure_ascii=False)
    assert all(view['utf8_bytes'] > view['json_chars'] for view in views)
    expected_fields = {'json_chars', 'utf8_bytes', 'model_call_id', 'components'}
    if context_limit is not None:
        expected_fields.add('blocked_reason')
        assert views[0].get('blocked_reason') == 'context_limit'
    assert all(set(view) == expected_fields for view in views)
    assert runtime.task(task)['tool_calls'] == runtime.task(task)['tool_proposals'] == 0
    assert runtime.tool_calls(task) == []


@pytest.mark.parametrize('limit,token', [(2, 'valid'), (0, 'valid'), (None, 'valid'), (2, 'invalid')])
def test_pi_budget_observation_uses_current_cumulative_counts_without_reserving(tmp_path, limit, token):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('预算提示', tool_call_limit=limit, tool_proposal_limit=limit)
        session = runtime.create_session(task)
        call = runtime.start_model_call(task, session, 1)

        class Runner:
            async def run(self, prompt, on_dispatch=None, *, extra_env, on_event):
                async def observe():
                    reader, writer = await asyncio.open_connection(extra_env['PERSONAL_AI_TOOL_HOST'],
                                                                  int(extra_env['PERSONAL_AI_TOOL_PORT']))
                    request = {'id': 'budget', 'kind': 'pi_tool_budget',
                               'token': extra_env['PERSONAL_AI_CONTEXT_TOKEN'] if token == 'valid' else token}
                    writer.write((json.dumps(request) + '\n').encode())
                    await writer.drain()
                    response = json.loads(await reader.readline())
                    writer.close()
                    await writer.wait_closed()
                    return response

                before = runtime.task(task)
                first = await observe()
                assert runtime.task(task) == before
                if token == 'invalid':
                    assert 'error' in first
                    return WorkerResult(text='未获准读取预算')
                notice = first['result']['budget_notice']
                if limit is None:
                    assert '未设置独立上限' in notice
                else:
                    assert f'执行 {limit} 次，提议 {limit} 次' in notice
                if limit:
                    runtime.reserve_tool_proposal(task)
                    runtime.reserve_tool_call(task)
                    second = await observe()
                    assert '执行 1 次，提议 1 次' in second['result']['budget_notice']
                    assert runtime.task(task)['tool_calls'] == 1
                    assert runtime.task(task)['tool_proposals'] == 1
                return WorkerResult(text='预算提示已核查')

        adapter = PiModelAdapter(Runner())
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime)
        adapter.bind_model_call(call)
        await adapter.send([Message('user', '预算提示')], ())
        assert runtime.tool_calls(task) == []

    asyncio.run(run())



def test_pi_skill_path_budget_rejects_duplicate_and_unresolved_file_results(tmp_path):
    from personal_ai.skills.model_invocation import SKILL_TOOL, SkillInvocation

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('读取项目文件')
        session = runtime.create_session(task)
        earlier = runtime.start_model_call(task, session, 1)
        record = runtime.record_tool_call(task, session, ToolCall('prior-read', 'read'),
                                          model_call_id=earlier, status='dispatched')
        runtime.finish_tool_call(record, status='ok')
        runtime.finish_model_call(earlier, status='completed')
        active = runtime.start_model_call(task, session, 2)
        gateway = SkillInvocation(None, runtime.task(task), session, {
            'reports': {'paths': ['reports/**/*.md'], 'version': 'v1', 'description': '报告'},
        }, None, runtime=runtime, project_root=tmp_path)
        adapter = PiModelAdapter(FakeRunner())
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime, gateway=gateway)
        adapter.bind_model_call(active)
        adapter._mcp_tools = {'skill': SKILL_TOOL}

        async with await asyncio.start_server(adapter._handle_connection, '127.0.0.1', 0) as server:
            async def observe(ids):
                reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
                try:
                    request = {'id': 'budget', 'kind': 'pi_tool_budget', 'token': adapter._mcp_token,
                               'skill_path_call_ids': ids}
                    writer.write((json.dumps(request) + '\n').encode())
                    await writer.drain()
                    return json.loads(await asyncio.wait_for(reader.readline(), timeout=6))
                finally:
                    writer.close()
                    await writer.wait_closed()

            assert await observe(['prior-read', 'prior-read']) == {'id': 'budget', 'error': 'ValueError'}
            assert await observe(['prior-read']) == {'id': 'budget', 'error': 'TimeoutError'}
            assert adapter._tool_stop_reason == 'tool_policy_timeout'
            assert gateway.refresh_catalog() is None

    asyncio.run(run())


def test_pi_rebuild_observer_is_cancelled_when_context_bridge_disconnects(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task = runtime.create_task('压缩会话')
        session = runtime.create_session(task)
        adapter = PiModelAdapter(FakeRunner())
        adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def hook(_):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        adapter.bind_tool_hooks(RuntimeHooks({'after_compact': hook}))
        adapter._pending_rebuild_observation = {'removed': 1}
        frame = (json.dumps({'id': 'view', 'kind': 'pi_context_view', 'token': adapter._mcp_token,
                             'json_chars': 2, 'utf8_bytes': 2}) + '\n').encode()
        server = await asyncio.start_server(adapter._handle_connection, '127.0.0.1', 0)
        async with server:
            address = server.sockets[0].getsockname()
            _, writer = await asyncio.open_connection(*address)
            writer.write(frame)
            await writer.drain()
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                writer.close()
                await writer.wait_closed()
            await asyncio.wait_for(cancelled.wait(), 2)
            reader, writer = await asyncio.open_connection(*address)
            try:
                writer.write(frame)
                await writer.drain()
                reply = json.loads(await asyncio.wait_for(reader.readline(), 2))
                assert reply['result'] == {'allowed': True}
            finally:
                writer.close()
                await writer.wait_closed()
        assert not any(event['type'] == 'runtime_hook_failed' for event in runtime.events(task))

    asyncio.run(run())


@pytest.mark.parametrize('context_limit, history_repeats, protected_chars, rebuilt, blocked, continuing', [
    (6000, 1210, 0, False, False, False),
    (4800, 480, 0, True, False, False),
    (4800, 480, 0, False, True, False),
    (4800, 480, 1700, False, False, False),
    pytest.param(4700, 0, 0, False, False, True, id="preserve-continuation-prefix"),
])
def test_pi_automatic_compaction_uses_single_tool_free_request(
    tmp_path, context_limit, history_repeats, protected_chars, rebuilt, blocked, continuing,
):
    requests = []
    rebuild_hooks = []
    hooks_at_dispatch = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(request)
            hooks_at_dispatch.append(rebuild_hooks.copy())
            is_summary = '中文交接摘要' in json.dumps(request['messages'], ensure_ascii=False)
            text = '已核对入口，待检查输出。' if is_summary else '已整理'
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0,
                     'model': 'frozen-model', 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': text},
                                                         'finish_reason': 'stop'}],
                     'usage': {'prompt_tokens': 11, 'completion_tokens': 3, 'total_tokens': 14}}
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode())

    state = tmp_path / 'state'
    (state / 'pi').mkdir(parents=True)
    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
        (state / 'pi/models.json').write_text(json.dumps({'providers': {'fixture': {
            'api': 'openai-completions', 'baseUrl': f'http://127.0.0.1:{provider.server_port}/v1', 'apiKey': 'fixture',
            'models': [{'id': 'frozen-model', 'contextWindow': 8192, 'maxTokens': 1024}],
        }}}))
        Thread(target=provider.serve_forever, daemon=True).start()
        try:
            runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
            task = runtime.create_task('整理项目记录', model_call_limit=3 if continuing else 2,
                                       context_chars_limit=context_limit,
                                       model_selection={'context_window': 8192, 'max_output_tokens': 1024})
            session = runtime.create_session(task)
            original = [Message('user', '整理项目记录')]
            original.extend(Message('assistant', f'早期记录 {index} ' + '进展' * history_repeats) for index in range(9))
            original.append(Message('user', '统一使用项目代号' + '约' * protected_chars))
            for message in original:
                runtime.append_message(session, message)
            if continuing:
                _, through = runtime.model_messages(session)
                runtime.save_context_view(task, session, through, [
                    original[0], Message('assistant', SUMMARY_PREFIX + '项目记录摘要'),
                ], {})
                for turn, fragment in enumerate(('首段' * 1540, '次段' * 250), start=1):
                    call = runtime.start_model_call(task, session, turn)
                    runtime.finish_model_call(call, status='completed', stop_reason='length', partial_text=fragment)
                    runtime.finish(task, session, 'output_limit', reason='output_limit')
                    runtime.continue_output(task, call, max_turns=3, require_authorized=False,
                                            tool_budget_caps=(None, None))
                original = runtime.messages(session)
            permission = PermissionBroker()
            permission.authorize({'document.read'}, expires_at=FUTURE)
            authorized, progress = [], []
            adapter = PiModelAdapter(PiRunner(state, 'fixture', 'frozen-model', None), reuse_session=True,
                                     retry_transient=True, authorize_dispatch=authorized.append)
            adapter.progress = progress.append
            adapter.bind_runtime(task_id=task, session_id=session, runtime=runtime,
                                 policy=PolicyReview(allowed_roots=(tmp_path,)), permission=permission)

            def before(payload):
                assert payload['trigger'] == 'auto' and payload['custom_instructions'] is None
                rebuild_hooks.append('before')
                if blocked:
                    return {'decision': 'block', 'reason': '先核对来源'}

            def after(payload):
                assert payload['trigger'] == 'auto' and payload['compact_summary'] is None
                assert payload['detail']['removed'] == 2
                rebuild_hooks.append('after')

            if not continuing:
                adapter.bind_tool_hooks(RuntimeHooks({'before_compact': before, 'after_compact': after}))

            async def run():
                try:
                    return await AgentLoop(adapter, runtime).run(task, session, append_prompt=False)
                finally:
                    await adapter.close()

            result = asyncio.run(run())
        finally:
            provider.shutdown()

    if continuing:
        assert requests == []
        assert result.status == 'context_limit'
        assert runtime.messages(session) == original
        assert runtime.artifacts(task) == []
        call = runtime.model_calls(task)[-1]
        assert (call['status'], call['stop_reason'], call['tokens']) == ('blocked', 'context_limit', None)
        assert any(event['type'] == 'pi_context_blocked' and event['detail']['model_call_id'] == call['id']
                   for event in runtime.events(task))
        assert not any(event['type'] == 'pi_context_rebuilt' for event in runtime.events(task))
        return

    assert rebuild_hooks == (['before', 'after'] if rebuilt else ['before'] if blocked else [])
    assert hooks_at_dispatch[0] == []
    if rebuilt:
        assert hooks_at_dispatch[1] == ['before', 'after']
    if protected_chars or blocked:
        assert result.status == 'context_limit'
        assert result.reason == ('context_compaction_blocked' if blocked else 'context_limit')
        assert len(requests) == 1
        assert runtime.messages(session) == original
        assert not any(event['type'] == 'pi_context_rebuilt' for event in runtime.events(task))
        if blocked:
            assert runtime.auto_compaction_block_reason(task) == '先核对来源'
        return

    assert result.status == 'completed'
    summary, reply = requests
    assert summary['model'] == 'frozen-model'
    assert not summary.get('tools')
    summary_prompt = json.dumps(summary['messages'], ensure_ascii=False)
    assert '中文交接摘要' in summary_prompt and '早期记录' in summary_prompt
    assert '已核对入口' not in json.dumps(progress, ensure_ascii=False)
    assert reply['model'] == 'frozen-model'
    assert 'read' in {tool['function']['name'] for tool in reply['tools']}
    reply_prompt = json.dumps(reply['messages'], ensure_ascii=False)
    assert '较早对话摘要' in reply_prompt and '统一使用项目代号' in reply_prompt
    assert '早期记录 8' in reply_prompt
    assert '中文交接摘要' not in reply_prompt
    assert [call['tokens'] for call in runtime.model_calls(task)] == [14, 14]
    assert runtime.messages(session) == [*original, Message('assistant', '已整理')]
    assert authorized == [task] * (3 if rebuilt else 2)
    events = [event['detail'] for event in runtime.events(task) if event['type'] == 'pi_context_rebuilt']
    assert len(events) == int(rebuilt)
    if rebuilt:
        assert events[0]['removed'] == 2

@pytest.mark.parametrize('hook_result', ['error', 'cancel', 'deny', 'revoke', 'inspect', 'late_sync'])
def test_pi_native_tool_runs_before_hook_before_live_policy(tmp_path, hook_result):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料', tool_proposal_limit=2, tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    permission = PermissionBroker()
    permission.authorize({'document.read'}, expires_at=FUTURE)
    adapter = PiModelAdapter(FakeRunner(), tool_hook_timeout=0.01 if hook_result == 'late_sync' else 5)
    adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                         policy=PolicyReview(allowed_roots=(tmp_path,)), permission=permission)
    adapter._active_tools = ('read',)

    (tmp_path / 'notes.md').write_text('资料', encoding='utf-8')

    async def before_tool(payload):
        assert payload['tool_input'] == {'path': str(tmp_path / 'notes.md')}
        if hook_result == 'error':
            raise RuntimeError('hook failed')
        if hook_result == 'cancel':
            raise asyncio.CancelledError('private hook detail')
        if hook_result == 'deny':
            return 'deny'
        if hook_result == 'revoke':
            permission.revoke()
            return 'allow'
        payload['tool_input']['path'] = str(tmp_path / 'missing.md')

    def late_sync(_):
        sleep(0.03)

    adapter.bind_tool_hooks(RuntimeHooks({'before_tool_call': late_sync if hook_result == 'late_sync' else before_tool}))
    decision = asyncio.run(adapter._review({
        'tool': 'read', 'tool_call_id': 'read-1',
        'arguments': {'path': str(tmp_path / 'notes.md')},
    }))

    if hook_result == 'inspect':
        assert decision == {'allowed': True}
        call, = runtime.tool_calls(task_id)
        assert call['status'] == 'dispatched'
        return

    assert decision['allowed'] is False
    reason = {'error': 'tool_hook_failed', 'cancel': 'tool_hook_failed',
              'deny': 'tool_hook_denied', 'revoke': 'permission_not_authorized', 'late_sync': 'tool_policy_timeout'}
    assert decision['reason'] == reason[hook_result]
    call, = runtime.tool_calls(task_id)
    assert (call['status'], call['reason']) == ('denied', reason[hook_result])
    assert runtime.task(task_id)['tool_calls'] == 0
    assert not any(event['type'] == 'tool_started' for event in runtime.events(task_id))
    if hook_result == 'cancel':
        failures = [event['detail'] for event in runtime.events(task_id) if event['type'] == 'runtime_hook_failed']
        assert failures == [{'hook': 'before_tool_call', 'error': 'CancelledError'}]


@pytest.mark.parametrize('stop', ['timeout', 'disconnect'])
def test_pi_native_tool_hook_cancels_and_allows_next_review(tmp_path, stop):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料', tool_proposal_limit=2, tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    permission = PermissionBroker()
    permission.authorize({'document.read'}, expires_at=FUTURE)
    timeout = 0.01 if stop == 'timeout' else 1
    adapter = PiModelAdapter(FakeRunner(), tool_hook_timeout=timeout)
    adapter.bind_runtime(task_id=task_id, session_id=session_id, runtime=runtime,
                         policy=PolicyReview(allowed_roots=(tmp_path,)), permission=permission)
    adapter._active_tools = ('read',)
    material = tmp_path / 'notes.md'
    material.write_text('资料', encoding='utf-8')
    cancelled = []

    from personal_ai.runtime.hooks import RuntimeHooks

    async def review_twice():
        reader = asyncio.StreamReader() if stop == 'disconnect' else None

        async def before_tool(_):
            if cancelled:
                return
            if reader is not None:
                reader.feed_eof()
            try:
                await asyncio.Future()
            finally:
                cancelled.append(True)

        adapter.bind_tool_hooks(RuntimeHooks({'before_tool_call': before_tool}))
        request = {'tool': 'read', 'tool_call_id': 'read-1', 'arguments': {'path': str(material)}}
        first = await adapter._review(request, reader)
        assert runtime.task(task_id)['tool_calls'] == 0
        return first, await adapter._review(request | {'tool_call_id': 'read-2'})

    first, second = asyncio.run(review_twice())
    reason = 'tool_policy_timeout' if stop == 'timeout' else 'tool_policy_unavailable'
    assert first == {'allowed': False, 'reason': reason}
    assert cancelled == [True]
    assert second == {'allowed': True}
    assert [row['status'] for row in runtime.tool_calls(task_id)] == ['denied', 'dispatched']
    assert runtime.task(task_id)['tool_calls'] == 1


@pytest.mark.parametrize('decision, batch', [
    ('approve', False), ('approve', True), ('fetch_failed', True), ('decline', True), ('disconnect', False),
    ('unattended', False), ('budget', True), ('interrupt_fetch', False), ('wechat_once', False),
])
def test_project_web_fetch_proposal_requires_approval(tmp_path, decision, batch):
    unattended = decision == 'unattended'
    urls = ['https://example.com/', 'https://example.com/two?token=fixture#fragment'] if batch else ['https://example.com/']
    approved = decision in {'approve', 'fetch_failed', 'interrupt_fetch', 'wechat_once'}

    from personal_ai.domain.calls import ToolResult

    async def run():
        project = tmp_path / 'project'
        project.mkdir()
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        if unattended:
            runtime.project_permission_mode('unattended')
        fetches = []
        decisions = []
        disconnect = asyncio.Event()
        fetch_started = asyncio.Event()
        submissions = []

        class Gateway:
            async def execute(self, call, binding):
                assert binding.capability == 'network.read'
                fetches.extend(call.arguments['urls'] if batch else [call.arguments['url']])
                if decision == 'interrupt_fetch':
                    fetch_started.set()
                    await asyncio.Future()
                return ToolResult('failed' if decision == 'fetch_failed' else 'ok', '网页内容')

        class Runner:
            async def run(self, prompt, on_dispatch=None, *, extra_env=None, on_event=None):
                submissions.append(prompt)
                if decision == 'interrupt_fetch' and len(submissions) == 2:
                    assert '帮我看看这个网页' in prompt and '继续' in prompt
                    return WorkerResult(text='续接了原任务。', tokens=12)
                if unattended:
                    assert 'web_fetch' not in extra_env['PERSONAL_AI_TOOL_NAMES'].split(',')
                    return WorkerResult(text='没有公开网页可读。', tokens=12)
                assert 'web_fetch' in extra_env.get('PERSONAL_AI_GRANTED_TOOL_NAMES', extra_env['PERSONAL_AI_TOOL_NAMES']).split(',')
                if not decisions:
                    assert '直接提议调用 web_fetch' in prompt
                    assert '入口页已覆盖时立即作答' in prompt
                    assert '截断本身不构成继续读取的理由' in prompt
                reader, writer = await asyncio.open_connection(
                    extra_env['PERSONAL_AI_TOOL_HOST'], int(extra_env['PERSONAL_AI_TOOL_PORT']))
                try:
                    call_id = f'fetch-{len(submissions)}'
                    request = {'id': 'bridge', 'tool_call_id': call_id, 'tool': 'web_fetch',
                               'token': extra_env['PERSONAL_AI_MCP_TOKEN'],
                               'arguments': {'urls': urls} if batch else {'url': urls[0]}}
                    on_event({'type': 'tool_execution_start', 'toolName': 'web_fetch',
                              'toolCallId': call_id, 'args': request['arguments']})
                    writer.write((json.dumps(request) + '\n').encode())
                    await writer.drain()
                    if decision == 'disconnect':
                        await disconnect.wait()
                    else:
                        response = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
                        assert 'result' in response, response
                        decisions.append(response['result']['allowed'])
                        on_event({'type': 'tool_execution_end', 'toolName': 'web_fetch', 'toolCallId': call_id,
                                  'isError': not response['result']['allowed'] or decision == 'fetch_failed',
                                  'result': {'content': [{'type': 'text', 'text': '网页内容'}]}})
                        if decision == 'budget':
                            assert response['result']['reason'] == 'tool_budget_exhausted'
                finally:
                    writer.close()
                    await writer.wait_closed()
                if decision == 'disconnect':
                    async with asyncio.timeout(2):
                        while not runtime.tool_calls(task_id):
                            await asyncio.sleep(0.01)
                return WorkerResult(text='阅读结束。', tokens=12)

        service = RuntimeService(runtime, lambda: PiModelAdapter(Runner()), gateway_factory=Gateway,
                                 permission_factory=PermissionBroker, policy_factory=PolicyReview)
        if decision == 'wechat_once':
            from personal_ai.interfaces.wechat import WeChatConnector, WeChatInbound

            sent = []

            class Transport:
                async def send_text(self, chat_id, text, **kwargs):
                    sent.append(text)

            connector = WeChatConnector(service, Transport())
            generation = connector.bind('owner', 'owner')

            def receive(number, text):
                return connector.receive(WeChatInbound(str(number), 'owner', 'owner', text,
                                                       context_token='ctx'), generation=generation)

            receive(1, '帮我看看这个网页')
            handle, = await connector.process_pending()
        else:
            handle = await service.submit('帮我看看这个网页', project_path=project,
                                          directory_trust=service.directory_identity(project),
                                          tool_call_limit=1 if decision == 'budget' else len(urls))
        task_id = handle.task_id
        if unattended:
            await service.wait(task_id)
            assert fetches == [] and decisions == []
            assert 'pending_web_approval' not in service.status(task_id)
            return
        if decision == 'budget':
            await service.wait(task_id)
            assert fetches == [] and decisions == [False]
            assert runtime.task(task_id)['tool_calls'] == 0
            assert 'pending_web_approval' not in service.status(task_id)
            return

        async with asyncio.timeout(5):
            while 'pending_web_approval' not in (status := service.status(task_id, after=0)):
                await asyncio.sleep(0.01)
        pending = status['pending_web_approval']
        assert pending['url'] == urls[0]
        assert pending.get('urls', [pending['url']]) == urls
        assert status['status'] == 'running'
        assert status['permission']['state'] == 'declared'
        assert fetches == [] and decisions == []
        assert service.call_trace(task_id)['tool_calls'] == []
        assert not await service.resolve_web_approval(task_id, '0' * 32, True)
        if decision == 'disconnect':
            disconnect.set()
        elif decision == 'wechat_once':
            assert await connector.sync_replies() == 1
            assert '仅适用于这一次读取' in sent[0]
            assert receive(2, '有哪些任务在等我批准？').status == 'notice'
            assert await connector.sync_replies() == 1
            assert 'https://example.com/' in sent[-1]
            assert receive(3, '新建一个会话').status == 'notice'
            assert receive(4, '允许 1').status == 'notice'
            assert receive(4, '拒绝 1').status == 'duplicate'
        else:
            assert await service.resolve_web_approval(task_id, pending['id'], approved)
        if decision == 'interrupt_fetch':
            await asyncio.wait_for(fetch_started.wait(), timeout=5)
            assert await service.interrupt(task_id)
            assert service.status(task_id)['status'] == 'interrupted'
            assert service.status(task_id)['pending_confirmation'] is None
            record, = runtime.tool_calls(task_id)
            assert (record['status'], record['side_effect']) == ('cancelled', 'none')
            resumed = await service.followup(task_id, '继续', directory_trust=service.directory_identity(project))
            assert resumed.session_id == handle.session_id
            assert (await service.wait(task_id)).text == '续接了原任务。'
            assert len(runtime.attempts(task_id)) == 1 and fetches == urls
            return
        result = await service.wait(task_id)
        assert not await service.resolve_web_approval(task_id, pending['id'], True)
        assert len(submissions) == 1
        assert len(service.status(task_id)['attempts']) == 1
        assert 'pending_web_approval' not in service.status(task_id)
        if decision == 'wechat_once':
            assert service.status(task_id)['permission']['state'] == 'declared'
            await connector.sync_replies()
            assert any('已允许' in message for message in sent)
        if approved:
            progress = [event for event in service.status(task_id, after=0)['progress'] if event['type'] == 'tool']
            details = 'https://example.com/\nhttps://example.com/two?…' if batch else 'https://example.com/'
            assert [(event['status'], event['detail']) for event in progress] == [
                ('检查中', details), ('未完成' if decision == 'fetch_failed' else '完成', details)]
            assert result.status == 'completed'
            assert decisions == [True] and fetches == urls
            assert runtime.task(task_id)['tool_calls'] == len(urls)
            assert len(service.call_trace(task_id)['tool_calls']) == 1
        else:
            assert fetches == []
            assert result.status == 'blocked'
            assert service.status(task_id)['permission']['state'] == 'declared'
            assert decisions == ([] if decision == 'disconnect' else [False])
        if decision == 'decline':
            resumed = await service.followup(task_id, '继续，给你权限',
                                             directory_trust=service.directory_identity(project))
            assert resumed.session_id == handle.session_id
            async with asyncio.timeout(5):
                while 'pending_web_approval' not in (status := service.status(task_id, after=0)):
                    await asyncio.sleep(0.01)
            new_request = status['pending_web_approval']
            assert new_request['id'] != pending['id'] and new_request['url'] == pending['url']
            assert '重新提出网页读取申请' in submissions[-1]
            assert fetches == [] and status['permission']['state'] == 'declared'
            assert not await service.resolve_web_approval(task_id, pending['id'], True)
            assert await service.resolve_web_approval(task_id, new_request['id'], True)
            assert (await service.wait(task_id)).status == 'completed'
            assert fetches == urls and decisions == [False, True]
            assert len(runtime.attempts(task_id)) == 1
            assert runtime.task(task_id)['tool_calls'] == len(urls)

    asyncio.run(run())
