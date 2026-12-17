import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from time import sleep

import pytest

from personal_ai.runtime import AgentLoop, ModelTurn, RuntimeHooks, RuntimeStore, ToolCall, ToolResult
from personal_ai.capabilities.registry import PiToolBinding, ToolRegistry
from personal_ai.domain.session import Message
from personal_ai.runtime.context import ContextLimit, compact_tool_result
from personal_ai.runtime.hooks import emit_compaction_hook, observe_tool_batch
from personal_ai.policy import PermissionBroker, PolicyReview
from personal_ai.persistence.database import Store


def test_permission_write_scope_survives_reopen_and_rejects_other_directory(tmp_path):
    allowed = tmp_path / 'allowed'
    denied = tmp_path / 'denied'
    allowed.mkdir()
    denied.mkdir()
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('写入草稿')
    session_id = runtime.create_session(task_id)
    permission = PermissionBroker()
    permission.authorize({'artifact.write'}, expires_at=datetime.max.replace(tzinfo=timezone.utc),
                         write_roots=[str(allowed)])
    runtime.set_permission(task_id, permission, session_id=session_id, event_type='permission_authorized')

    reopened = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    broker = reopened.permission_broker(task_id)
    assert broker.write_roots == frozenset({str(allowed.resolve())})
    from personal_ai.capabilities.registry import ToolRegistry
    write = ToolRegistry().get('artifact.write')
    assert broker.review(ToolCall('allowed', 'write', {'path': str(allowed / 'draft.md'), 'content': 'x'}), write).allowed
    assert not broker.review(ToolCall('denied', 'write', {'path': str(denied / 'draft.md'), 'content': 'x'}), write).allowed


class FakeAdapter:
    def __init__(self):
        self.calls = 0

    async def send(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            assert messages[-1].role == 'user'
            assert {tool.capability for tool in tools} >= {'document.read', 'shell.command'}
            return ModelTurn(tool_calls=(ToolCall('call-1', 'document.read', {'path': 'notes.md'}),),
                             stop_reason='tool_calls')
        assert messages[-1].role == 'tool'
        return ModelTurn(text='完成', stop_reason='stop')


class FakeGateway:
    async def execute(self, call, binding):
        assert call.name == binding.capability == 'document.read'
        return ToolResult('ok', '读取完成', data={'text': '内容'})


@pytest.mark.parametrize('outcome', ['success', 'first_failure', 'last_failure', 'observer_timeout', 'observer_block',
                                     'observer_continue_false', 'context', 'invalid_context', 'oversized_context',
                                     'context_threshold', 'context_file_error', 'context_budget', 'last_denied'])
def test_gateway_observes_only_resolved_tool_batches_before_model_dispatch(tmp_path, outcome, monkeypatch):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取两份资料', context_chars_limit=300 if outcome == 'context_budget' else None)
    session_id = runtime.create_session(task_id)
    batches = []
    events = []
    long_context = '甲' * 10_000 + '正文末尾'
    if outcome == 'context_file_error':
        def fail_save(*args):
            raise OSError('磁盘不可写')

        monkeypatch.setattr(runtime, 'save_hook_context_file', fail_save)

    class Adapter:
        async def send(self, messages, tools):
            if not events:
                events.append('first_model')
                return ModelTurn(tool_calls=tuple(ToolCall(call_id, 'document.read', {'path': f'{call_id}.md'})
                                                  for call_id in ('b', 'a')), stop_reason='tool_calls')
            events.append('second_model')
            if len(batches) == 1:
                responses = {message.tool_call_id: message.content for message in messages if message.role == 'tool'}
                assert all(call['tool_response'] == responses[call['tool_call_id']]
                           for call in batches[0]['tool_calls'])
            attached = [message.content for message in messages if '工具批次 Hook 附加上下文' in message.content]
            if outcome in {'oversized_context', 'context_file_error', 'context_threshold'}:
                context, = attached
                assert '正文末尾' not in context
                files = list((tmp_path / 'hook-context').rglob('*.txt'))
                if outcome == 'oversized_context':
                    path, = files
                    assert path.read_text() == long_context and str(path) in context
                    assert path.parent.name == str(session_id)
                    assert path.stat().st_mode & 0o777 == 0o600
                else:
                    assert files == []
                assert context.count('甲') == (10_000 if outcome == 'context_threshold' else 2_000)
            else:
                assert attached == (['<system-reminder>\n工具批次 Hook 附加上下文：\n批次补充\n</system-reminder>']
                                    if outcome == 'context' else [])
            return ModelTurn(text='完成', stop_reason='stop')

    class Gateway:
        async def execute(self, call, binding):
            events.append(call.id)
            fails = (outcome, call.id) in {('first_failure', 'b'), ('last_failure', 'a')}
            return ToolResult('failed' if fails else 'ok', '读取结果')

    async def observe(payload):
        records = runtime.tool_calls(task_id)
        assert all(record['finished_at'] is not None for record in records)
        assert [record['status'] for record in records] == [call['status'] for call in payload['tool_calls']]
        batches.append(payload)
        events.append('batch')
        if outcome == 'observer_timeout':
            await asyncio.Event().wait()
        if outcome in {'observer_block', 'last_failure'}:
            return {'decision': 'block', 'reason': '先\x1b\n核对', 'hookSpecificOutput': {'additionalContext': '批次补充'}}
        if outcome == 'observer_continue_false':
            return {'continue': False, 'stopReason': '先核对', 'reason': '备用原因',
                    'hookSpecificOutput': {'additionalContext': '批次补充'}}
        context = {'context': '批次补充', 'invalid_context': 23, 'oversized_context': long_context,
                   'context_threshold': '甲' * 10_000, 'context_file_error': long_context,
                   'context_budget': '甲' * 300}.get(outcome)
        return {'hookSpecificOutput': {'additionalContext': context}} if context is not None else None

    def before_tool(payload):
        if outcome == 'last_denied' and payload['tool_call_id'] == 'a':
            return 'deny'

    result = asyncio.run(AgentLoop(
        Adapter(), runtime, gateway=Gateway(),
        hooks=RuntimeHooks({'after_tool_batch': observe, 'before_tool_call': before_tool}),
        tool_hook_timeout=0.01,
    ).run(task_id, session_id, '读取'))

    if outcome == 'first_failure':
        assert result.status == 'blocked'
        assert events == ['first_model', 'b'] and batches == []
        return
    batch, = batches
    assert [call['tool_call_id'] for call in batch['tool_calls']] == ['b', 'a']
    assert [(call['tool_use_id'], call['tool_name']) for call in batch['tool_calls']] == [
        ('b', 'document.read'), ('a', 'document.read')]
    assert [call['tool_input'] for call in batch['tool_calls']] == [{'path': 'b.md'}, {'path': 'a.md'}]
    if outcome == 'last_denied':
        assert (result.status, result.reason) == ('blocked', 'tool_hook_denied')
        assert events == ['first_model', 'b', 'batch']
        message, = [message for message in runtime.messages(session_id)
                    if message.role == 'tool' and message.tool_call_id == 'a']
        response = batch['tool_calls'][-1]['tool_response']
        assert response == message.content
        assert json.loads(response) == {'status': 'denied', 'summary': 'tool_hook_denied'}
        return
    assert all(json.loads(call['tool_response'])['summary'] == '读取结果' for call in batch['tool_calls'])
    assert '读取结果' not in json.dumps(runtime.events(task_id), ensure_ascii=False)
    assert events[:4] == ['first_model', 'b', 'a', 'batch']
    if outcome in {'last_failure', 'observer_block', 'observer_continue_false'}:
        expected_reason = 'failed' if outcome == 'last_failure' else 'tool_batch_hook_blocked'
        assert result.status == 'blocked' and result.reason == expected_reason and len(events) == 4
        assert runtime.batch_hook_stop_message(task_id) == {
            'last_failure': None, 'observer_block': '先 核对', 'observer_continue_false': '先核对',
        }[outcome]
    elif outcome == 'context_budget':
        assert result.status == 'context_limit' and len(events) == 4
    else:
        assert result.status == 'completed' and events[4:] == ['second_model']
    assert [message.role for message in runtime.messages(session_id)
            if '工具批次 Hook 附加上下文' in message.content] == (
                ['hook_context'] if outcome in {'context', 'context_budget', 'oversized_context',
                                                'context_threshold', 'context_file_error'} else [])
    failures = [event['detail'] for event in runtime.events(task_id) if event['type'] == 'runtime_hook_failed']
    error = {'observer_timeout': 'TimeoutError', 'invalid_context': 'InvalidAdditionalContext',
             'context_file_error': 'OSError'}.get(outcome)
    assert failures == ([{'hook': 'after_tool_batch', 'error': error}] if error else [])
    if outcome in {'context', 'oversized_context'}:
        resumed = asyncio.run(AgentLoop(Adapter(), runtime, gateway=Gateway()).run(
            task_id, session_id, '继续核对'))
        assert resumed.status == 'completed' and events[-2:] == ['second_model', 'second_model']
        assert len(batches) == 1
    if outcome == 'observer_block':
        runtime.append_message(session_id, Message('user', '开始下一轮'))
        assert runtime.batch_hook_stop_message(task_id) is None


@pytest.mark.parametrize('blocked', [False, True])
def test_batch_hook_handlers_combine_in_registration_order_and_isolate_failures(tmp_path, blocked):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('检查批次')
    session_id = runtime.create_session(task_id)
    calls = [{'tool': 'read', 'tool_call_id': 'a', 'tool_input': {'path': 'original'}}]

    async def run():
        second_finished = asyncio.Event()

        async def first(payload):
            payload['tool_calls'][0]['tool_input']['path'] = 'changed'
            await second_finished.wait()
            if blocked:
                return {'decision': 'block', 'reason': '第一条原因'}
            return {'hookSpecificOutput': {'additionalContext': '第一条补充'}}

        async def second(payload):
            assert payload['tool_calls'][0]['tool_input']['path'] == 'original'
            second_finished.set()
            if blocked:
                return {'continue': False, 'stopReason': '第二条原因'}
            return {'hookSpecificOutput': {'additionalContext': '第二条补充'}}

        async def fails(_payload):
            raise RuntimeError('仅用于测试')

        async def times_out(_payload):
            await asyncio.Event().wait()

        return await observe_tool_batch(
            RuntimeHooks({'after_tool_batch': (first, fails, times_out, second)}),
            runtime, task_id, session_id, timeout=0.1, model_call_id=1, tool_calls=calls,
        )

    stopped, message, files = asyncio.run(run())
    assert not files
    assert stopped is blocked
    if blocked:
        assert message == '第一条原因'
    else:
        assert message.index('第一条补充') < message.index('第二条补充')
    assert calls[0]['tool_input'] == {'path': 'original'}
    assert [event['detail']['error'] for event in runtime.events(task_id) if event['type'] == 'runtime_hook_failed'] == [
        'RuntimeError', 'TimeoutError',
    ]


def test_agent_loop_persists_messages_events_and_tool_roundtrip(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料并总结')
    session_id = runtime.create_session(task_id)

    result = asyncio.run(AgentLoop(FakeAdapter(), runtime, gateway=FakeGateway()).run(
        task_id, session_id, '请读取 notes.md'))

    assert result.status == 'completed'
    assert result.text == '完成'
    assert [message.role for message in runtime.messages(session_id)] == ['user', 'tool', 'assistant']
    assert len(runtime.model_calls(task_id)) == 2
    assert runtime.model_calls(task_id)[-1]['stop_reason'] == 'stop'
    assert runtime.tool_calls(task_id)[0]['tool'] == 'document.read'
    assert runtime.tool_calls(task_id)[0]['argument_keys'] == ['path']
    assert [event['type'] for event in runtime.events(task_id)] == [
        'task_created', 'session_started', 'user_message', 'model_turn',
        'tool_reviewed', 'approval_decision', 'tool_finished', 'model_turn', 'artifact_written', 'session_finished',
    ]
    assert runtime.artifacts(task_id)[0]['content_ref'].startswith('runtime-message://')


def test_agent_loop_emits_ordered_lifecycle_hooks(tmp_path):
    seen = []
    def inspect_tool(payload):
        seen.append('before_tool_call')
        assert payload['tool_input'] == {'path': 'notes.md'}
        payload['tool_input']['path'] = 'rewritten.md'

    class Gateway(FakeGateway):
        async def execute(self, call, binding):
            assert call.arguments == {'path': 'notes.md'}
            return await super().execute(call, binding)

    hooks = RuntimeHooks({
        name: lambda _payload, name=name: seen.append(name)
        for name in ('before_model_call', 'after_model_call', 'after_tool_call', 'artifact_written')
    } | {'before_tool_call': inspect_tool})
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料并总结')
    session_id = runtime.create_session(task_id)

    result = asyncio.run(AgentLoop(
        FakeAdapter(), runtime, gateway=Gateway(), hooks=hooks,
    ).run(task_id, session_id, '请读取 notes.md'))

    assert result.status == 'completed'
    assert seen == [
        'before_model_call', 'after_model_call', 'before_tool_call', 'after_tool_call',
        'before_model_call', 'after_model_call', 'artifact_written',
    ]

    payloads = []
    async def observe(payload):
        payloads.append(payload)

    runtime = RuntimeStore(Store(tmp_path / 'payload-state.sqlite3'))
    task_id = runtime.create_task('读取资料并总结')
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        FakeAdapter(), runtime, gateway=FakeGateway(), hooks=RuntimeHooks({'after_tool_call': observe}),
    ).run(task_id, session_id, '请读取 notes.md'))
    assert result.status == 'completed'
    assert payloads[0]['tool_input'] == {'path': 'notes.md'}
    assert payloads[0]['tool_result']['summary'] == '读取完成'


@pytest.mark.parametrize('error', ['RuntimeError', 'TimeoutError', 'CancelledError'])
@pytest.mark.parametrize('status', ['ok', 'failed', 'partial', 'timeout'])
def test_after_tool_hook_failure_does_not_override_completed_result(tmp_path, error, status):
    observer_tasks = []
    observed_failures = []
    sibling_results = []
    sibling_started = asyncio.Event()

    def sibling(payload):
        sibling_results.append(payload['tool_result']['data'])
        sibling_started.set()

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult(status, '已保存的工具结果', data={'count': 1})

    async def fail_after_tool(payload):
        payload['tool_result']['data']['count'] = 2
        observer_tasks.append(asyncio.current_task())
        await sibling_started.wait()
        if error == 'TimeoutError':
            await asyncio.Event().wait()
        if error == 'CancelledError':
            raise asyncio.CancelledError('tool observer failed')
        raise RuntimeError('tool observer failed')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料并总结')
    session_id = runtime.create_session(task_id)
    loop = AgentLoop(
        FakeAdapter(), runtime, gateway=Gateway(),
        hooks=RuntimeHooks({'after_tool_call': (fail_after_tool, sibling), 'after_tool_failure': observed_failures.append}),
        tool_hook_timeout=0.01,
    )
    result = asyncio.run(asyncio.wait_for(loop.run(task_id, session_id, '请读取 notes.md'), 2))

    expected = 'completed' if status == 'ok' else 'blocked'
    assert result.status == runtime.task(task_id)['status'] == expected
    assert runtime.tool_calls(task_id)[0]['status'] == status
    assert all(task.done() for task in observer_tasks)
    failures = [event for event in runtime.events(task_id)
                if event['type'] == 'runtime_hook_failed']
    assert failures and failures[0]['detail'] == {
        'hook': 'after_tool_call', 'error': error,
    }
    assert 'tool observer failed' not in str(failures)
    assert sibling_results == [{'count': 1}]
    if status == 'ok':
        assert observed_failures == []
    else:
        observation, = observed_failures
        assert observation['status'] == status
        assert observation['tool_result']['data'] == {'count': 1}


def test_model_observer_timeout_preserves_tool_dispatch_and_final_reply(tmp_path, monkeypatch):
    monkeypatch.setattr('personal_ai.runtime.turn.MODEL_OBSERVER_TIMEOUT', 0.05)
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料并总结')
    session_id = runtime.create_session(task_id)
    observations = []
    stalled_calls = []

    async def run():
        sibling_finished = asyncio.Event()

        async def stall(payload):
            payload['stop_reason'] = 'changed'
            await sibling_finished.wait()
            stalled_calls.append(payload['model_call_id'])
            sibling_finished.clear()
            await asyncio.Future()

        def observe(payload):
            call = runtime.model_calls(task_id)[-1]
            assert (call['id'], call['status']) == (payload['model_call_id'], 'completed')
            observations.append(payload)
            sibling_finished.set()
            return {'decision': 'block'}

        loop = AgentLoop(FakeAdapter(), runtime, gateway=FakeGateway(),
                         hooks=RuntimeHooks({'after_model_call': [stall, observe]}))
        return await asyncio.wait_for(loop.run(task_id, session_id, '请读取 notes.md'), timeout=2)

    result = asyncio.run(run())
    assert result.status == 'completed'
    calls = runtime.model_calls(task_id)
    assert len(calls) == len(observations) == 2
    assert stalled_calls == [call['id'] for call in calls]
    assert [(row['model_call_id'], row['stop_reason']) for row in observations] == [
        (call['id'], call['stop_reason']) for call in calls
    ]
    assert [call['status'] for call in runtime.tool_calls(task_id)] == ['ok']
    assert len(runtime.artifacts(task_id)) == 1
    assert [event['detail'] for event in runtime.events(task_id) if event['type'] == 'runtime_hook_failed'] == [
        {'hook': 'after_model_call', 'error': 'TimeoutError'},
        {'hook': 'after_model_call', 'error': 'TimeoutError'},
    ]


@pytest.mark.parametrize('hook_name', ['after_model_call', 'artifact_written'])
def test_cancel_after_reply_commit_does_not_undo_completion(tmp_path, hook_name):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('总结')
    session_id = runtime.create_session(task_id)

    class Adapter:
        async def send(self, messages, tools):
            return ModelTurn(text='完成')

    async def run():
        committed = asyncio.Event()

        async def observe(_payload):
            committed.set()
            await asyncio.Future()

        hooks = RuntimeHooks({hook_name: observe})
        job = asyncio.create_task(AgentLoop(Adapter(), runtime, hooks=hooks).run(task_id, session_id, '总结'))
        await asyncio.wait_for(committed.wait(), timeout=2)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    asyncio.run(run())
    assert runtime.task(task_id)['status'] == 'completed'
    assert runtime.session(session_id)['status'] == 'completed'
    artifact, = runtime.artifacts(task_id)
    assert runtime.read_artifact(task_id, artifact['id'])['content'] == '完成'
    assert runtime.events(task_id)[-1]['detail']['status'] == 'completed'


def test_failed_reply_commit_retains_usage_without_recording_success(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('总结')
    session_id = runtime.create_session(task_id)

    class Adapter:
        async def send(self, messages, tools):
            return ModelTurn(text='完成', tokens=25)

    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER fail_reply BEFORE INSERT ON runtime_artifacts
                      BEGIN SELECT RAISE(ABORT, 'reply commit failed'); END""")
    result = asyncio.run(AgentLoop(Adapter(), runtime).run(task_id, session_id, '总结'))
    assert (result.status, result.reason) == ('failed', 'reply_commit_failed')
    call, = runtime.model_calls(task_id)
    assert (call['status'], call['stop_reason'], call['tokens']) == ('failed', 'reply_commit_failed', 25)
    assert runtime.artifacts(task_id) == []
    assert [message.role for message in runtime.messages(session_id)] == ['user']


def test_final_reply_does_not_complete_task_with_unknown_tool_result(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('总结')
    session_id = runtime.create_session(task_id)

    class Adapter:
        async def send(self, messages, tools):
            runtime.record_tool_call(task_id, session_id, ToolCall('call-1', 'write'),
                                     status='dispatched', side_effect='filesystem')
            return ModelTurn(text='完成', tokens=25)

    result = asyncio.run(AgentLoop(Adapter(), runtime).run(task_id, session_id, '总结'))
    assert result.status == 'awaiting_user'
    assert runtime.pending_confirmation(task_id)['call_id'] == 'call-1'
    assert runtime.artifacts(task_id) == []
    call, = runtime.model_calls(task_id)
    assert call['tokens'] == 25


def test_tool_result_projection_keeps_summary_and_bounds_payload():
    original = json.dumps({
        'status': 'ok',
        'summary': '读取完成',
        'data': {'text': '重要内容 ' * 2000, 'rows': list(range(100))},
        'raw_ref': 'artifact://tool-result-1',
        'side_effect': 'none',
    }, ensure_ascii=False)
    compacted, changed = compact_tool_result(original, 300)
    payload = json.loads(compacted)

    assert changed
    assert len(compacted) <= 300
    assert payload['status'] == 'ok'
    assert payload['summary'] == '读取完成'
    assert payload['raw_ref'] == 'artifact://tool-result-1'
    assert payload['truncated'] is True


def test_tool_result_projection_keeps_valid_json_when_summary_contains_escapes():
    original = json.dumps({'status': 'unknown', 'summary': '原始摘要\n"\\' * 100,
                           'raw_ref': 'artifact://original', 'side_effect': 'filesystem'})
    compacted, changed = compact_tool_result(original, 150)
    payload = json.loads(compacted)

    assert changed and len(compacted) <= 150
    assert payload['truncated'] is True
    assert payload['status'] == 'unknown'
    assert payload['raw_ref'] == 'artifact://original'
    assert payload['side_effect'] == 'filesystem'
    assert payload['summary'].startswith('原始摘要')


@pytest.mark.parametrize('line', ['技术材料说明\n', '技术材料说明 "\\"\n'])
def test_tool_result_projection_keeps_longest_prefix_with_truncation_marker(line):
    summary = line * 600
    original = json.dumps({'status': 'ok', 'summary': summary}, ensure_ascii=False)
    limit = 2400
    compacted, changed = compact_tool_result(original, limit)
    payload = json.loads(compacted)
    marker = '...[已截断]'
    assert changed and len(compacted) <= limit
    assert payload['truncated'] is True
    assert payload['summary'].endswith(marker)
    prefix = payload['summary'].removesuffix(marker)
    assert summary.startswith(prefix)
    payload['summary'] = summary[:len(prefix) + 1] + marker
    assert len(json.dumps(payload, ensure_ascii=False, separators=(',', ':'))) > limit


@pytest.mark.parametrize('payload', [['\\' * 300], '\\' * 300])
def test_tool_result_projection_bounds_other_structured_payloads(payload):
    compacted, changed = compact_tool_result(json.dumps(payload), 60)

    assert changed and len(compacted) <= 60
    assert json.loads(compacted)['truncated'] is True


def test_tool_result_projection_does_not_omit_oversized_reference():
    original = json.dumps({'status': 'ok', 'raw_ref': 'x' * 300})

    with pytest.raises(ContextLimit):
        compact_tool_result(original, 60)


@pytest.mark.parametrize('byte_budget', [False, True])
def test_context_pressure_preserves_newest_tool_result_when_older_preview_frees_space(byte_budget):
    from personal_ai.domain.session import Message
    from personal_ai.runtime.context import compact_messages

    older = Message('tool', json.dumps({'status': 'ok', 'data': '早' * 6000}, ensure_ascii=False),
                    'read', 'old-call')
    newest = Message('tool', json.dumps({'status': 'ok', 'data': '新' * 2800}, ensure_ascii=False),
                     'read', 'new-call')
    messages = [Message('user', '继续分析'), older, newest]
    max_chars = 10000 if byte_budget else 5400
    max_bytes = 16000 if byte_budget else None
    projected, detail = compact_messages(messages, max_chars, max_bytes=max_bytes)

    assert projected[0] == messages[0]
    assert projected[1].tool_call_id == 'old-call'
    assert json.loads(projected[1].content)['truncated'] is True
    assert projected[-1] == newest
    assert detail['tool_results_compacted'] == 1
    assert sum(len(message.content) for message in projected) <= max_chars
    if byte_budget:
        assert sum(len(message.content.encode('utf-8')) for message in projected) <= max_bytes


@pytest.mark.parametrize('context_limit', [320, 2800])
def test_agent_loop_sends_compacted_tool_result_but_persists_original(tmp_path, context_limit):
    class Adapter:
        def __init__(self):
            self.calls = 0

        async def send(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return ModelTurn(tool_calls=(ToolCall('call-1', 'read', {'path': 'notes.md'}),),
                                 stop_reason='tool_calls')
            tool = messages[-1]
            assert tool.role == 'tool'
            payload = json.loads(tool.content)
            assert sum(len(message.content) for message in messages) <= context_limit
            assert payload['truncated'] and payload['status'] == 'ok'
            assert payload['raw_ref'] == 'artifact://tool-result-1'
            return ModelTurn(text='完成', stop_reason='stop')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', '读取完成：' + '很长的工具输出 ' * 2000,
                              raw_ref='artifact://tool-result-1')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料并总结')
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        Adapter(), runtime, gateway=Gateway(), max_context_chars=context_limit,
    ).run(task_id, session_id, '请读取 notes.md'))

    assert result.status == 'completed'
    stored_tool = next(message for message in runtime.messages(session_id) if message.role == 'tool')
    assert len(stored_tool.content) > 2400
    event = next(event for event in runtime.events(task_id) if event['type'] == 'context_compacted')
    assert event['detail']['tool_results_compacted'] == 1


@pytest.mark.parametrize('outcome', ['chars', 'bytes', 'overflow'])
def test_gateway_batch_hook_observes_request_projection(tmp_path, outcome):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    model = {'context_window': 4096, 'max_output_tokens': 1024} if outcome == 'bytes' else None
    task = runtime.create_task('读取两份档案', context_chars_limit=4000 if model else 650, model_selection=model)
    session = runtime.create_session(task)
    observed = {}
    sent = []

    class Adapter:
        async def send(self, messages, tools):
            sent.append(messages)
            if len(sent) == 1:
                return ModelTurn(tool_calls=tuple(ToolCall(key, 'document.read', {'path': key + '.md'})
                                                  for key in ('甲', '乙')), stop_reason='tool_calls')
            return ModelTurn(text='已核对', stop_reason='stop')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', call.id * 1500 + '仅原文可见的结尾')

    def observe(payload):
        observed.update((call['tool_use_id'], call['tool_response']) for call in payload['tool_calls'])
        if outcome == 'overflow':
            return {'hookSpecificOutput': {'additionalContext': '补充资料' * 200}}

    result = asyncio.run(AgentLoop(Adapter(), runtime, gateway=Gateway(),
                                   hooks=RuntimeHooks({'after_tool_batch': observe})).run(task, session, '开始核对'))
    assert set(observed) == {'甲', '乙'}
    assert all(json.loads(value)['truncated'] for value in observed.values())
    transcript = runtime.messages(session)
    assert sum('仅原文可见的结尾' in message.content for message in transcript if message.role == 'tool') == 2
    if outcome == 'overflow':
        assert result.status == 'context_limit' and len(sent) == 1
        assert any(message.role == 'hook_context' and '补充资料' in message.content for message in transcript)
    else:
        assert result.status == 'completed' and len(sent) == 2
        assert observed == {message.tool_call_id: message.content for message in sent[1] if message.role == 'tool'}
        assert next(event['detail']['tool_results_compacted'] for event in runtime.events(task)
                    if event['type'] == 'context_compacted') == 2


def test_agent_loop_does_not_send_tool_result_without_execution_metadata(tmp_path):
    class Adapter:
        async def send(self, messages, tools):
            assert not any(message.role == 'tool' for message in messages)
            return ModelTurn(tool_calls=(ToolCall('call-1', 'read', {'path': 'notes.md'}),),
                             stop_reason='tool_calls')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', '读取完成', raw_ref='artifact://original')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料')
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        Adapter(), runtime, gateway=Gateway(), max_context_chars=60,
    ).run(task_id, session_id, '请读取 notes.md'))

    assert result.status == 'context_limit'
    assert result.turns == 1
    stored = json.loads(runtime.messages(session_id)[-1].content)
    assert stored['status'] == 'ok'
    assert stored['raw_ref'] == 'artifact://original'


def test_batch_hook_reminder_does_not_leave_a_skill_note_without_its_page(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('核对流程', context_chars_limit=1150)
    session = runtime.create_session(task)
    body = '流程' * 220
    observed = {}
    sent = []

    class Adapter:
        async def send(self, messages, tools):
            sent.append(messages)
            if len(sent) <= 2:
                return ModelTurn(tool_calls=(ToolCall(f'load-{len(sent)}', 'skill', {'name': 'reader'}),),
                                 stop_reason='tool_calls')
            return ModelTurn(text='已核对', stop_reason='stop')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', '已加载项目 Skill reader（固定版本 v1）。\n' + body,
                              data={'version': 'v1', 'invocation_digest': 'same', 'offset': 0})

    def observe(payload):
        call, = payload['tool_calls']
        observed[call['tool_use_id']] = call['tool_response']
        if call['tool_use_id'] == 'load-2':
            return {'hookSpecificOutput': {'additionalContext': '补充资料' * 95}}

    registry = ToolRegistry((PiToolBinding('skill', 'skill', 'read', 'none', 'automatic_if_authorized',
                                          input_schema={'type': 'object'}),))
    result = asyncio.run(AgentLoop(Adapter(), runtime, gateway=Gateway(), registry=registry,
                                   hooks=RuntimeHooks({'after_tool_batch': observe})).run(task, session, '开始核对'))

    assert result.status == 'completed', result
    visible = {message.tool_call_id: message.content for message in sent[-1] if message.name == 'skill'}
    assert visible['load-2'] == observed['load-2']
    assert any(body in content for content in visible.values()), visible.keys()
    assert all(body in message.content for message in runtime.messages(session) if message.name == 'skill')


def test_agent_loop_stops_when_tool_result_is_unknown(tmp_path):
    detail = '执行结果不明确：fixture-private-output'

    class UnknownGateway:
        async def execute(self, call, binding):
            return ToolResult('unknown', detail, side_effect='filesystem')

    class OneTool:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('call-1', 'artifact.write', {
                'path': str(tmp_path / 'draft.md'), 'content': 'draft',
            }),), stop_reason='tool_calls')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    goal = '写入产物 fixture-private-goal'
    task_id = runtime.create_task(goal)
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(OneTool(), runtime, gateway=UnknownGateway()).run(task_id, session_id, '写入'))

    assert result.status == 'awaiting_user'
    assert result.reason == 'unknown'
    assert runtime.task(task_id)['goal'] == goal
    assert runtime.tool_calls(task_id)[0]['reason'] == 'unknown'
    events = runtime.events(task_id)
    assert next(e['detail']['reason'] for e in events if e['type'] == 'awaiting_user') == 'tool_result_unknown'
    assert 'fixture-private-' not in str(events)
    assert detail in runtime.messages(session_id)[-1].content


@pytest.mark.parametrize('tool_name, arguments, side_effect', [
    ('artifact.write', {'path': 'draft.md', 'content': 'draft'}, 'filesystem'),
    ('document.read', {'path': 'draft.md'}, 'none'),
])
@pytest.mark.parametrize('interruption', ['exception', 'cancel', 'commit_failure'])
def test_gateway_interruption_preserves_dispatch_evidence(tmp_path, tool_name, arguments,
                                                         side_effect, interruption):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('处理材料', mode='background', tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    if interruption == 'commit_failure':
        with runtime.store.session() as db:
            db.execute('''CREATE TRIGGER fail_tool_finish BEFORE INSERT ON runtime_events
                          WHEN NEW.type='tool_finished'
                          BEGIN SELECT RAISE(ABORT, 'tool result commit failed'); END''')

    class Adapter:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('call-1', tool_name, arguments),))

    async def run():
        entered = asyncio.Event()

        class Gateway:
            async def execute(self, call, binding):
                row, = runtime.tool_calls(task_id)
                assert (row['status'], row['side_effect']) == ('dispatched', side_effect)
                if interruption == 'exception':
                    raise RuntimeError('gateway connection lost')
                if interruption == 'commit_failure':
                    return ToolResult('ok', '工具已返回', side_effect=side_effect)
                entered.set()
                await asyncio.Future()

        loop = AgentLoop(Adapter(), runtime, gateway=Gateway())
        if interruption == 'cancel':
            job = asyncio.create_task(loop.run(task_id, session_id, '处理材料'))
            await asyncio.wait_for(entered.wait(), timeout=2)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        elif side_effect == 'none':
            error, reason = ((sqlite3.IntegrityError, 'tool result commit failed')
                             if interruption == 'commit_failure' else (RuntimeError, 'gateway connection lost'))
            with pytest.raises(error, match=reason):
                await loop.run(task_id, session_id, '处理材料')
        else:
            result = await loop.run(task_id, session_id, '处理材料')
            assert result.status == 'awaiting_user'

    asyncio.run(run())
    row, = runtime.tool_calls(task_id)
    assert row['status'] == ('cancelled' if side_effect == 'none' else 'unknown')
    assert row['reason'] == 'tool_result_missing'
    assert runtime.task(task_id)['tool_calls'] == 1
    assert len(runtime.model_calls(task_id)) == 1
    assert all(message.role != 'tool' for message in runtime.messages(session_id))
    assert all(event['type'] != 'tool_finished' for event in runtime.events(task_id))
    pending = runtime.pending_confirmation(task_id)
    if side_effect == 'none':
        assert pending is None
    else:
        assert pending['id'] == row['id']
        assert runtime.task(task_id)['status'] == 'awaiting_user'
        assert runtime.events(task_id)[-1]['detail']['status'] == 'awaiting_user'


def test_persistent_tool_budget_survives_turns_and_blocks_before_second_execution(tmp_path):
    class Adapter:
        def __init__(self):
            self.calls = 0

        async def send(self, messages, tools):
            self.calls += 1
            return ModelTurn(
                tool_calls=(ToolCall(f'call-{self.calls}', 'read', {'path': str(tmp_path / 'notes.md')}),),
                stop_reason='tool_calls',
            )

    class Gateway:
        def __init__(self):
            self.calls = 0

        async def execute(self, call, binding):
            self.calls += 1
            return ToolResult('ok', '读取完成')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('受限读取', tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    gateway = Gateway()
    result = asyncio.run(AgentLoop(
        Adapter(), runtime, gateway=gateway,
        policy=PolicyReview(allowed_roots=(tmp_path,)), max_turns=3,
    ).run(task_id, session_id, '读取'))

    assert result.status == 'blocked'
    assert result.reason == 'denied'
    assert gateway.calls == 1
    assert runtime.task(task_id)['tool_calls'] == 1
    assert any(event['detail']['reason'] == 'tool_budget_exhausted'
               for event in runtime.events(task_id) if event['type'] == 'tool_denied')


def test_persistent_tool_budget_is_stored_and_invalid_calls_do_not_consume_it(tmp_path):
    database = tmp_path / 'tickets.sqlite3'
    runtime = RuntimeStore(Store(database))
    task_id = runtime.create_task('持久预算', tool_call_limit=1)
    assert runtime.reserve_tool_call(task_id)
    assert not runtime.reserve_tool_call(task_id)

    reopened = RuntimeStore(Store(database))
    assert reopened.task(task_id)['tool_calls'] == 1
    assert reopened.task(task_id)['tool_call_limit'] == 1

    class InvalidAdapter:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('invalid', 'write', {
                'path': str(tmp_path / 'draft.md'), 'content': 42,
            }),), stop_reason='tool_calls')

    invalid_task = reopened.create_task('非法调用', tool_call_limit=1)
    invalid_session = reopened.create_session(invalid_task)
    result = asyncio.run(AgentLoop(
        InvalidAdapter(), reopened, gateway=object(),
        policy=PolicyReview(writable_roots=(tmp_path,)),
    ).run(invalid_task, invalid_session, '写入'))

    assert result.status == 'blocked'
    assert reopened.task(invalid_task)['tool_calls'] == 0


def test_persistent_tool_budgets_are_scoped_to_tasks(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    first = runtime.create_task('任务一', tool_call_limit=1)
    second = runtime.create_task('任务二', tool_call_limit=1)

    assert runtime.reserve_tool_call(first)
    assert runtime.reserve_tool_call(second)
    assert not runtime.reserve_tool_call(first)
    assert not runtime.reserve_tool_call(second)
    assert runtime.task(first)['tool_calls'] == 1
    assert runtime.task(second)['tool_calls'] == 1


def test_agent_loop_cancellation_persists_cancelled_state(tmp_path):
    started = asyncio.Event()

    class HangingAdapter:
        async def send(self, messages, tools):
            started.set()
            await asyncio.Future()

    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
        task_id = runtime.create_task('等待')
        session_id = runtime.create_session(task_id)
        job = asyncio.create_task(AgentLoop(HangingAdapter(), runtime).run(task_id, session_id, '开始'))
        await started.wait()
        job.cancel()
        try:
            await job
        except asyncio.CancelledError:
            pass
        return runtime.events(task_id)

    events = asyncio.run(run())
    assert events[-1]['detail']['status'] == 'cancelled'


def test_tool_registry_resolves_pi_names_and_policy_denies_before_gateway(tmp_path):
    from personal_ai.capabilities import ToolRegistry

    registry = ToolRegistry()
    assert registry.get('read').capability == 'document.read'
    assert registry.get('document.read').pi_name == 'read'

    class OneTool:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('call-1', 'write', {
                'path': str(tmp_path / 'draft.md'), 'content': 'draft',
            }),), stop_reason='tool_calls')

    class MustNotRun:
        async def execute(self, call, binding):
            raise AssertionError('denied tool reached gateway')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('写入草稿')
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        OneTool(), runtime, gateway=MustNotRun(),
        policy=PolicyReview(writable_roots=(tmp_path,), protected_roots=(tmp_path,), max_tool_calls=1),
    ).run(task_id, session_id, '写入'))

    assert result.status == 'blocked'
    assert result.reason == 'denied'
    assert any(event['type'] == 'tool_denied' and event['detail']['reason'] == 'protected_path'
               for event in runtime.events(task_id))


def test_policy_rejects_unsafe_shell_and_out_of_scope_path(tmp_path):
    policy = PolicyReview(allowed_roots=(tmp_path,), allowed_commands=frozenset({'rg'}))
    from personal_ai.capabilities import ToolRegistry

    assert not policy.review(ToolCall('1', 'bash', {'command': 'rg x; rm -rf /', 'cwd': str(tmp_path)}),
                             ToolRegistry().get('bash')).allowed
    assert policy.review(ToolCall('1b', 'bash', {'command': 'rg x\nrg y', 'cwd': str(tmp_path)}),
                         ToolRegistry().get('bash')).reason == 'shell_operator_not_authorized'
    assert not policy.review(ToolCall('2', 'read', {'path': '/etc/passwd'}),
                             ToolRegistry().get('read')).allowed


def test_policy_does_not_grant_local_paths_with_empty_roots(tmp_path):
    from personal_ai.capabilities import ToolRegistry

    policy = PolicyReview(allowed_commands=frozenset({'printf'}), max_tool_calls=1)
    registry = ToolRegistry()
    for name, args, reason in (
        ('read', {'path': str(tmp_path / 'notes.md')}, 'path_outside_authorized_roots'),
        ('write', {'path': str(tmp_path / 'draft.md'), 'content': 'draft'}, 'write_path_outside_authorized_roots'),
        ('bash', {'command': 'printf fixture', 'cwd': str(tmp_path)}, 'working_directory_outside_authorized_roots'),
    ):
        assert policy.review(ToolCall('1', name, args), registry.get(name)).reason == reason


def test_write_cannot_use_model_overwrite_flag_as_confirmation(tmp_path):
    from personal_ai.capabilities import ToolRegistry

    policy = PolicyReview(writable_roots=(tmp_path,), max_tool_calls=1)
    binding = ToolRegistry().get('write')
    existing = tmp_path / 'existing.md'
    existing.write_text('original', encoding='utf-8')
    args = {'path': str(existing), 'content': 'replacement', 'overwrite': True}
    decision = policy.review(ToolCall('1', 'write', args), binding)
    assert not decision.allowed and decision.reason == 'overwrite_requires_explicit_authorization'
    assert '-original' in decision.edit_preview['diff']
    assert '+replacement' in decision.edit_preview['diff']
    assert existing.read_text(encoding='utf-8') == 'original'
    assert policy.review(ToolCall('2', 'write', args | {'path': str(tmp_path / 'new.md')}), binding).allowed


def test_gateway_shows_denied_overwrite_preview_without_executing(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('改写草稿')
    session_id = runtime.create_session(task_id)
    target = tmp_path / 'draft.md'
    target.write_text('original\n', encoding='utf-8')

    class Adapter:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('write-1', 'write', {
                'path': str(target), 'content': 'replacement\n',
            }),), stop_reason='tool_calls')

    class Gateway:
        async def execute(self, call, binding):
            raise AssertionError('denied overwrite reached gateway')

    permission = PermissionBroker()
    permission.authorize({'artifact.write'}, expires_at=datetime.max.replace(tzinfo=timezone.utc))
    result = asyncio.run(AgentLoop(Adapter(), runtime, gateway=Gateway(), permission=permission,
                                   policy=PolicyReview(writable_roots=(tmp_path,))).run(
        task_id, session_id, '改写草稿'))
    assert result.status == 'blocked'
    preview, = runtime.edit_previews(task_id, tool='write')
    assert preview['status'] == 'denied'
    assert '-original\n+replacement\n' in preview['diff']
    assert 'original' not in runtime.messages(session_id)[-1].content
    assert runtime.artifacts(task_id) == []
    assert target.read_text(encoding='utf-8') == 'original\n'


def test_write_preview_rejects_content_above_limit_before_budget(tmp_path):
    from personal_ai.capabilities import ToolRegistry

    policy = PolicyReview(writable_roots=(tmp_path,), max_tool_calls=1)
    binding = ToolRegistry().get('write')
    call = ToolCall('large', 'write', {'path': str(tmp_path / 'large.md'), 'content': 'x' * (256 * 1024 + 1)})

    decision = policy.review(call, binding)

    assert decision.reason == 'write_preview_limit'
    assert policy._tool_calls == 0


def test_edit_preview_requires_exact_match_before_reserving_budget(tmp_path):
    from personal_ai.capabilities import ToolRegistry

    policy = PolicyReview(writable_roots=(tmp_path,), max_tool_calls=1)
    binding = ToolRegistry().get('edit')
    target = tmp_path / 'draft.md'
    target.write_text('unchanged line\nCurrent value\n', encoding='utf-8')
    args = {'path': str(target), 'old_text': 'current value', 'new_text': 'New value'}
    assert policy.review(ToolCall('1', 'edit', args), binding).reason == 'edit_requires_unique_exact_match'
    exact = args | {'old_text': 'Current value'}
    accepted = policy.review(ToolCall('2', 'edit', exact), binding)
    assert accepted.allowed
    assert '-Current value\n+New value\n' in accepted.edit_preview['diff']
    assert 'unchanged line' not in accepted.edit_preview['diff']
    assert policy.review(ToolCall('3', 'edit', exact), binding).reason == 'tool_budget_exhausted'


def test_agent_loop_saves_edit_snapshot_before_gateway_runs(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('编辑草稿')
    session_id = runtime.create_session(task_id)
    target = tmp_path / 'draft.md'
    target.write_bytes(b'before\r\nunchanged')

    class Adapter:
        async def send(self, messages, tools):
            if messages[-1].role == 'tool':
                return ModelTurn(text='完成')
            return ModelTurn(tool_calls=(ToolCall('edit-1', 'edit', {
                'path': str(target), 'old_text': 'before', 'new_text': 'after',
            }),), stop_reason='tool_calls')

    class Gateway:
        async def execute(self, call, binding):
            preview, = runtime.edit_previews(task_id)
            assert preview['status'] == 'dispatched'
            snapshot = runtime.read_artifact(task_id, preview['snapshot_artifact_id'])
            assert snapshot['content'].encode() == target.read_bytes()
            target.write_bytes(b'after\r\nunchanged')
            return ToolResult('ok', '已编辑', side_effect='filesystem')

    permission = PermissionBroker()
    permission.authorize({'artifact.edit'}, expires_at=datetime.max.replace(tzinfo=timezone.utc))
    result = asyncio.run(AgentLoop(Adapter(), runtime, gateway=Gateway(), permission=permission,
                                   policy=PolicyReview(writable_roots=(tmp_path,))).run(
        task_id, session_id, '编辑草稿'))
    assert result.status == 'completed'
    assert target.read_bytes() == b'after\r\nunchanged'


def test_schema_rejects_invalid_tool_arguments_before_policy_or_gateway(tmp_path):
    class InvalidTool:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('call-1', 'write', {
                'path': str(tmp_path / 'draft.md'), 'content': 42,
            }),), stop_reason='tool_calls')

    class MustNotRun:
        async def execute(self, call, binding):
            raise AssertionError('invalid tool reached gateway')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('写入草稿')
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        InvalidTool(), runtime, gateway=MustNotRun(), policy=PolicyReview(writable_roots=(tmp_path,))
    ).run(task_id, session_id, '写入'))

    assert result.status == 'blocked'
    assert result.reason == 'denied'
    events = runtime.events(task_id)
    assert any(event['type'] == 'tool_denied' and event['detail']['reason'] == 'content_required'
               for event in events)
    assert not any(event['type'] == 'tool_reviewed' for event in events)


def test_permission_broker_requires_authorization_and_honors_revoke(tmp_path):
    from personal_ai.capabilities import ToolRegistry

    broker = PermissionBroker()
    binding = ToolRegistry().get('read')
    call = ToolCall('call-1', 'read', {'path': str(tmp_path / 'notes.md')})
    assert broker.state == 'declared'
    assert broker.review(call, binding).reason == 'permission_not_authorized'
    assert broker.authorize({'document.read'}, expires_at=datetime.max.replace(tzinfo=timezone.utc))
    assert broker.review(call, binding).allowed
    assert broker.revoke()
    assert broker.review(call, binding).reason == 'permission_not_authorized'


def test_agent_loop_rechecks_expiration_after_async_hook(tmp_path, monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 1, 1, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr('personal_ai.policy.permissions.datetime', Clock)
    broker = PermissionBroker()
    deadline = datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert broker.authorize({'document.read'}, expires_at=deadline)

    async def expire(_payload):
        Clock.current = deadline

    class MustNotRun:
        def __getattr__(self, name):
            if name not in {'review', 'execute'}:
                raise AttributeError(name)
            raise AssertionError(f'expired tool reached {name}')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料', tool_call_limit=1)
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        FakeAdapter(), runtime, gateway=MustNotRun(), policy=MustNotRun(), permission=broker,
        hooks=RuntimeHooks({'before_tool_call': expire}),
    ).run(task_id, session_id, '读取'))

    assert result.status == 'blocked'
    assert runtime.task(task_id)['tool_calls'] == 0
    assert runtime.tool_calls(task_id)[0]['reason'] == 'permission_expired'


def test_agent_loop_denies_unapproved_capability_before_gateway(tmp_path):
    class OneTool:
        async def send(self, messages, tools):
            return ModelTurn(tool_calls=(ToolCall('call-1', 'read', {
                'path': str(tmp_path / 'notes.md'),
            }),), stop_reason='tool_calls')

    class MustNotRun:
        async def execute(self, call, binding):
            raise AssertionError('unapproved tool reached gateway')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    task_id = runtime.create_task('读取资料')
    session_id = runtime.create_session(task_id)
    result = asyncio.run(AgentLoop(
        OneTool(), runtime, gateway=MustNotRun(), permission=PermissionBroker()
    ).run(task_id, session_id, '读取'))

    assert result.status == 'blocked'
    assert any(event['detail']['reason'] == 'permission_not_authorized'
               for event in runtime.events(task_id) if event['type'] == 'tool_denied')


@pytest.mark.parametrize('scenario', ['success', 'block', 'timeout', 'hook_cancel'])
def test_automatic_compaction_commits_view_before_model_and_survives_reopen(tmp_path, monkeypatch, scenario):
    from personal_ai.domain.session import Message
    from personal_ai.runtime import hooks as hooks_module

    monkeypatch.setattr(hooks_module, 'COMPACTION_HOOK_TIMEOUT', 0.02)

    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('研究项目')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '研究项目'))
    constraint = '不得写客户全名，只写代号'
    runtime.append_message(session, Message('user', constraint))
    for index in range(12):
        runtime.append_message(session, Message('assistant', f'过程 {index}' + '分析' * 300))
    runtime.append_message(session, Message('user', '继续'))
    _, through = runtime.model_messages(session)
    seen = []
    lifecycle = []

    async def before(payload):
        assert payload['trigger'] == 'auto'
        assert payload['custom_instructions'] is None
        assert not runtime.context_checkpoints(session)
        lifecycle.append('before')
        if scenario == 'timeout':
            await asyncio.Future()
        if scenario == 'hook_cancel':
            raise asyncio.CancelledError
        return {'decision': 'block', 'reason': '先\x1b\n核对来源'} if scenario == 'block' else None

    async def after(payload):
        assert payload['trigger'] == 'auto'
        assert payload['compact_summary'] is None
        assert len(runtime.context_checkpoints(session)) == 1
        lifecycle.append('after')
        if scenario == 'timeout':
            await asyncio.Future()
        if scenario == 'hook_cancel':
            raise asyncio.CancelledError

    class Adapter:
        async def send(self, messages, tools):
            with runtime.store.session() as db:
                view = db.execute('SELECT * FROM runtime_context_views WHERE session_id=?', (session,)).fetchone()
            assert view is not None and view['through_message_id'] == through
            assert lifecycle == ['before', 'after']
            seen.extend(messages)
            return ModelTurn(text='完成')

    hooks = RuntimeHooks({'before_compact': before, 'after_compact': after})
    async def run():
        return await asyncio.wait_for(AgentLoop(Adapter(), runtime, max_context_chars=350, hooks=hooks).run(
            task, session, append_prompt=False,
        ), 2)

    result = asyncio.run(run())
    if scenario == 'block':
        assert result.status == 'context_limit'
        assert result.reason == runtime.attempts(task)[-1]['reason'] == 'context_compaction_blocked'
        assert RuntimeStore(Store(path)).auto_compaction_block_reason(task) == '先 核对来源'
        assert lifecycle == ['before']
        assert runtime.context_checkpoints(session) == []
        assert runtime.model_calls(task) == []
        assert runtime.model_messages(session)[0] == runtime.messages(session)
        return
    assert result.status == 'completed'
    reopened = RuntimeStore(Store(path))
    projected, _ = reopened.model_messages(session)
    assert projected == seen + [Message('assistant', '完成')]
    assert any(message.role == 'user' and message.content == constraint for message in projected)
    assert len(reopened.messages(session)) > len(projected)
    event, = [event for event in reopened.events(task) if event['type'] == 'context_compacted']
    assert event['detail']['manual'] is False
    assert event['detail']['through_message_id'] == through
    assert len(event['detail']['projection_digest']) == 64
    failures = [event['detail'] for event in reopened.events(task) if event['type'] == 'runtime_hook_failed']
    error = {'timeout': 'TimeoutError', 'hook_cancel': 'CancelledError'}.get(scenario)
    assert failures == ([{'hook': hook, 'error': error} for hook in ('before_compact', 'after_compact')]
                        if error else [])


def test_compaction_hooks_cap_each_instruction_and_merge_in_configuration_order(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('压缩会话')
    session = runtime.create_session(task)
    limit = 10_000

    async def run():
        later_finished = asyncio.Event()

        async def first(payload):
            payload['custom_instructions'] = '处理器修改'
            await later_finished.wait()
            return '甲' * (limit + 1)

        def second(payload):
            assert payload['custom_instructions'] == '用户指定'
            later_finished.set()
            return '乙' * limit

        return await asyncio.wait_for(emit_compaction_hook(
            RuntimeHooks({'before_compact': (first, second)}), runtime, task, session, 'before_compact',
            custom_instructions='用户指定',
        ), timeout=2)

    assert asyncio.run(run()) == '甲' * limit + '…[已截断]\n\n' + '乙' * limit


def test_compaction_hook_propagates_caller_cancellation(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('压缩会话')
    session = runtime.create_session(task)

    async def run():
        started = asyncio.Event()

        async def hook(_):
            started.set()
            await asyncio.Future()

        pending = asyncio.create_task(emit_compaction_hook(
            RuntimeHooks({'before_compact': hook}), runtime, task, session, 'before_compact',
        ))
        await asyncio.wait_for(started.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    asyncio.run(run())
    assert not any(event['type'] == 'runtime_hook_failed' for event in runtime.events(task))


def test_compaction_discards_late_synchronous_block(tmp_path, monkeypatch):
    from personal_ai.runtime import hooks as hooks_module

    monkeypatch.setattr(hooks_module, 'COMPACTION_HOOK_TIMEOUT', 0.01)
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('压缩会话')
    session = runtime.create_session(task)

    def late_block(_):
        sleep(0.03)
        return {'decision': 'block'}

    assert asyncio.run(emit_compaction_hook(RuntimeHooks({'before_compact': late_block}), runtime,
                                           task, session, 'before_compact')) is None
    assert [event['detail'] for event in runtime.events(task) if event['type'] == 'runtime_hook_failed'] == [
        {'hook': 'before_compact', 'error': 'TimeoutError'},
    ]


def test_runtime_skips_compaction_hooks_when_context_fits(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('简短任务')
    session = runtime.create_session(task)
    observed = []
    hooks = RuntimeHooks({'before_compact': observed.append, 'after_compact': observed.append})

    class Adapter:
        async def send(self, messages, tools):
            return ModelTurn(text='完成')

    result = asyncio.run(AgentLoop(Adapter(), runtime, max_context_chars=1000, hooks=hooks).run(
        task, session, '简短任务',
    ))
    assert result.status == 'completed'
    assert observed == []


def test_automatic_compaction_failure_prevents_model_dispatch_and_rolls_back_view(tmp_path):
    from personal_ai.domain.session import Message

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('研究项目')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '研究项目'))
    runtime.append_message(session, Message('assistant', '冗长过程' * 200))
    runtime.append_message(session, Message('user', '继续'))
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER reject_compaction BEFORE INSERT ON runtime_events
                      WHEN NEW.type='context_compacted'
                      BEGIN SELECT RAISE(ABORT,'compaction commit rejected'); END""")

    class Adapter:
        async def send(self, messages, tools):
            pytest.fail('未提交压缩检查点时不能派发模型请求')

    with pytest.raises(sqlite3.IntegrityError, match='compaction commit rejected'):
        asyncio.run(AgentLoop(Adapter(), runtime, max_context_chars=300).run(task, session, append_prompt=False))
    with runtime.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM runtime_context_views').fetchone()[0] == 0
    assert runtime.context_checkpoints(session) == []
    assert runtime.model_calls(task) == []


def test_compaction_blocks_before_dispatch_when_user_constraints_alone_exceed_limit(tmp_path):
    from personal_ai.domain.session import Message

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('项目拆解')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '项目拆解'))
    runtime.append_message(session, Message('user', '必须保留的工作要求' * 80))
    runtime.append_message(session, Message('assistant', '过程分析' * 80))
    runtime.append_message(session, Message('user', '继续'))
    original = runtime.messages(session)

    class Adapter:
        async def send(self, messages, tools):
            pytest.fail('不能通过丢弃中途要求勉强发送请求')

    result = asyncio.run(AgentLoop(Adapter(), runtime, max_context_chars=100).run(task, session, append_prompt=False))
    assert result.status == 'context_limit'
    assert runtime.task(task)['status'] == 'context_limit'
    assert runtime.model_calls(task) == []
    assert runtime.messages(session) == original
    with runtime.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM runtime_context_views').fetchone()[0] == 0


def test_context_checkpoints_keep_each_projection_across_reopen(tmp_path):
    from dataclasses import asdict
    from hashlib import sha256
    from personal_ai.domain.session import Message

    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('拆解项目')
    session = runtime.create_session(task)
    original = [Message('user', '拆解项目'), Message('assistant', '完整过程' * 100)]
    for message in original:
        runtime.append_message(session, message)
    _, through = runtime.model_messages(session)
    first = [original[0], Message('assistant', '第一版过程摘录')]
    runtime.save_context_view(task, session, through, first, {}, manual=True)
    correction = Message('user', '保留授权范围，不运行外部写入')
    runtime.append_message(session, correction)
    _, next_through = runtime.model_messages(session)
    second = [original[0], Message('assistant', '第二版过程摘录'), correction]
    runtime.save_context_view(task, session, next_through, second, {}, manual=False)

    reopened = RuntimeStore(Store(path))
    checkpoints = reopened.context_checkpoints(session)
    expected_projections = [[asdict(message) for message in messages] for messages in (first, second)]
    assert [row['projection'] for row in checkpoints] == json.loads(json.dumps(expected_projections))
    assert [row['through_message_id'] for row in checkpoints] == [through, next_through]
    assert [row['manual'] for row in checkpoints] == [True, False]
    events = [event for event in reopened.events(task) if event['type'] == 'context_compacted']
    for checkpoint, event in zip(checkpoints, events, strict=True):
        serialized = json.dumps(checkpoint['projection'], ensure_ascii=False)
        assert checkpoint['projection_digest'] == sha256(serialized.encode()).hexdigest()
        assert event['detail']['checkpoint_id'] == checkpoint['id']
        assert event['detail']['projection_digest'] == checkpoint['projection_digest']
    assert reopened.model_messages(session) == (second, next_through)
    assert reopened.messages(session) == original + [correction]
    other_task = reopened.create_task('另一个项目')
    other_session = reopened.create_session(other_task)
    assert reopened.context_checkpoints(other_session) == []


def test_failed_compaction_keeps_previous_checkpoint_and_latest_view(tmp_path):
    from personal_ai.domain.session import Message

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('拆解项目')
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '拆解项目'))
    messages, through = runtime.model_messages(session)
    runtime.save_context_view(task, session, through, messages, {})
    previous = runtime.context_checkpoints(session)
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER reject_checkpoint_event BEFORE INSERT ON runtime_events
                      WHEN NEW.type='context_compacted'
                      BEGIN SELECT RAISE(ABORT,'checkpoint event rejected'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='checkpoint event rejected'):
        runtime.save_context_view(task, session, through, messages + [Message('assistant', '新摘录')], {})
    assert runtime.context_checkpoints(session) == previous
    assert runtime.model_messages(session) == (messages, through)
    assert len([event for event in runtime.events(task) if event['type'] == 'context_compacted']) == 1



def test_runtime_transcript_keeps_image_counts_without_exposing_files(tmp_path):
    from personal_ai.domain.session import ImageAttachment, Message

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('看图')
    session = runtime.create_session(task)
    image = ImageAttachment('/tmp/outpost-clipboard-fixture/test.png', 'image/png')
    runtime.append_message(session, Message('user', '看图', images=(image, image)))
    runtime.append_message(session, Message('assistant', '收到。'))
    expected = [
        {'role': 'user', 'content': '看图', 'image_count': 2},
        {'role': 'assistant', 'content': '收到。'},
    ]
    messages, through = runtime.model_messages(session)
    runtime.save_context_view(task, session, through, messages, {})
    reopened = RuntimeStore(runtime.store)
    assert reopened.interactive_transcript(task) == expected
    assert reopened.compacted_transcript(session) == expected
    assert reopened.model_messages(session) == (messages, through)


def test_legacy_latest_projection_is_preserved_without_fabricating_history(tmp_path):
    from dataclasses import asdict
    from personal_ai.domain.session import Message

    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    task = runtime.create_task('旧任务')
    session = runtime.create_session(task)
    messages = [Message('user', '旧任务')]
    runtime.append_message(session, messages[0])
    _, through = runtime.model_messages(session)
    with runtime.store.session() as db:
        db.execute('DROP TABLE runtime_context_checkpoints')
        db.execute('INSERT INTO runtime_context_views VALUES (?,?,?)',
                   (session, through, json.dumps([asdict(message) for message in messages], ensure_ascii=False)))
    reopened = RuntimeStore(Store(path))
    assert reopened.context_checkpoints(session) == []
    assert reopened.model_messages(session) == (messages, through)
    reopened.save_context_view(task, session, through, messages, {})
    assert len(RuntimeStore(Store(path)).context_checkpoints(session)) == 1


@pytest.mark.parametrize('rules, expected', [('中文规则' * 1800 + ' source.md ' * 160, 'completed'),
                                             ('中文规则' * 2300, 'completed'),
                                             ('中文规则' * 7000, 'context_limit')])
def test_model_window_preflight_uses_token_estimate_without_discarding_rules(tmp_path, rules, expected):
    from personal_ai.domain.session import Message
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('项目拆解', model_selection={'context_window': 32000, 'max_output_tokens': 4096})
    session = runtime.create_session(task)
    runtime.append_message(session, Message('system', rules))
    seen = []

    class Adapter:
        async def send(self, messages, tools):
            seen.extend(messages)
            return ModelTurn(text='完成')

    result = asyncio.run(AgentLoop(Adapter(), runtime, max_context_chars=24000).run(task, session, '分析项目'))
    assert result.status == expected
    if expected == 'completed':
        assert seen[0] == Message('system', rules)
        assert len(runtime.model_calls(task)) == 1
    else:
        assert seen == []
        assert runtime.model_calls(task) == []
        from personal_ai.runtime import RuntimeService

        terminal = runtime.events(task)[-1]
        diagnosis = RuntimeService(runtime, Adapter).diagnose(task)
        assert diagnosis['repair_layer'] == 'none'
        assert '本地上下文预检' in diagnosis['next_action']
        assert '24000 字符' in diagnosis['next_action']
        assert '77568 UTF-8 字节' in diagnosis['next_action']
        assert diagnosis['evidence']['context_preflight_event_id'] == terminal['id']


@pytest.mark.parametrize('case', ['recover', 'native', 'window_unavailable', 'budget', 'repeated',
                                  'summary_failed', 'after_output', 'hook_blocked', 'local_recover', 'local_budget',
                                  'local_unmarked', 'local_hook_blocked', 'local_repeated', 'local_summary_failed'])
def test_context_rejection_uses_one_budgeted_automatic_summary(tmp_path, case):
    from personal_ai.domain.calls import ModelProviderError
    from personal_ai.domain.session import Message

    from personal_ai.persistence.database import StateConflict
    from personal_ai.runtime.context import ContextBudget, ContextLimit

    native = case in {'native', 'window_unavailable'}
    selection = {'alias': 'native'} if native else {'context_window': 8192, 'max_output_tokens': 1024}
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('核对记录', model_call_limit=2 if case in {'budget', 'local_budget'} else 5,
                               model_selection=selection)
    session = runtime.create_session(task)
    original = [Message('user', '核对记录'), Message('assistant', '早期会议摘要'), Message('user', '保留原始约束')]
    for message in original:
        runtime.append_message(session, message)
    requests = []
    checkpoints = []
    probes = []

    async def probe(frozen):
        probes.append(frozen)
        if case == 'window_unavailable':
            raise StateConflict('配置发生变化')
        return ContextBudget(8192, 1024)

    recovers = case in {'recover', 'native', 'local_recover'}
    repeated = case in {'repeated', 'local_repeated'}
    summary_failed = case in {'summary_failed', 'local_summary_failed'}

    class Adapter:
        async def send(self, messages, tools):
            requests.append(messages)
            if len(requests) == 2:
                assert tools == ()
                assert '中文交接摘要' in messages[0].content
                if summary_failed:
                    raise ModelProviderError('provider_http_503')
                return ModelTurn(text='会议记录已核对', tokens=5)
            if len(requests) == 3 and (recovers or repeated):
                assert messages[-1] == original[-1]
                assert original[1] not in messages
                assert any('较早对话摘要' in message.content for message in messages)
                if recovers:
                    return ModelTurn(text='核对完成', tokens=9)
            if case.startswith('local_'):
                raise ContextLimit('Pi 预检', can_compact_context=case != 'local_unmarked')
            raise ModelProviderError('provider_context_limit', can_compact_context=case != 'after_output')

    def before(payload):
        assert payload['trigger'] == 'auto'
        if case in {'hook_blocked', 'local_hook_blocked'}:
            return {'decision': 'block', 'reason': '先核对材料'}

    hooks = RuntimeHooks({'before_compact': before, 'after_compact': checkpoints.append})
    loop = AgentLoop(Adapter(), runtime, hooks=hooks, model_budget_factory=probe)
    outcome = asyncio.run(loop.run(task, session, append_prompt=False))
    expected = 3 if recovers or repeated else 2 if summary_failed else 1
    assert probes == ([selection] if native else [])
    assert len(requests) == len(runtime.model_calls(task)) == expected
    if case.startswith('local_'):
        first = runtime.model_calls(task)[0]
        assert (first['status'], first['stop_reason']) == ('blocked', 'context_limit')
    assert outcome.status == ('completed' if recovers else 'context_limit')
    if case in {'hook_blocked', 'local_hook_blocked'}:
        assert outcome.reason == 'context_compaction_blocked'
    assert len(checkpoints) == len(runtime.context_checkpoints(session)) == int(recovers or repeated)
    assert runtime.messages(session)[:len(original)] == original
    if summary_failed or case == 'window_unavailable':
        event_type = ('preflight_context_compaction_failed' if case == 'local_summary_failed'
                      else 'provider_context_compaction_failed')
        report, = [event['detail'] for event in runtime.events(task) if event['type'] == event_type]
        assert report['summary_reason'] == ('context_window_unavailable' if native else 'provider_http_503')


@pytest.mark.parametrize('scenario', ['success', 'truncated', 'timeout', 'one_turn', 'cancelled'])
def test_context_summary_uses_task_budget_and_preserves_transcript(tmp_path, scenario):
    from personal_ai.domain.calls import ModelTimeout
    from personal_ai.domain.session import Message

    state = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(state))
    task = runtime.create_task('整理项目记录', context_chars_limit=2400,
                               model_call_limit={'one_turn': 1, 'cancelled': 3}.get(scenario, 2),
                               model_selection={'context_window': 8192, 'max_output_tokens': 1024})
    session = runtime.create_session(task)
    original = [Message('system', '保留真实引用'), Message('user', '整理项目记录')]
    original.extend(Message('assistant', f'早期记录 {index} ' + '进展' * 480) for index in range(7))
    original.append(Message('user', '统一使用项目代号'))
    for message in original:
        runtime.append_message(session, message)
    seen = []
    observed = []
    model_failures = []
    hooks = RuntimeHooks({'before_compact': lambda _: '保留工具结果边界',
                          'after_compact': observed.append, 'after_model_failure': model_failures.append})

    class Adapter:
        async def send(self, messages, tools):
            seen.append(messages)
            if '中文交接摘要' in messages[0].content:
                assert tools == ()
                assert '保留工具结果边界' in messages[0].content
                assert '早期记录' in messages[1].content
                if scenario == 'timeout':
                    raise ModelTimeout(tokens=9)
                if scenario == 'cancelled':
                    raise asyncio.CancelledError
                return ModelTurn(text='已核对入口，待检查输出。', tokens=9,
                                 stop_reason='length' if scenario == 'truncated' else 'stop')
            assert original[0] in messages and original[-1] in messages
            assert any('较早对话摘要' in item.content for item in messages) is (scenario == 'success')
            return ModelTurn(text='已整理', tokens=12)

    if scenario == 'cancelled':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(AgentLoop(Adapter(), runtime, hooks=hooks).run(task, session, append_prompt=False))
        runtime = RuntimeStore(Store(state))
        assert runtime.context_checkpoints(session) == []
        assert runtime.model_call_progress(session) == (1, 1)
        runtime.mark_interrupted(task, session)
    result = asyncio.run(AgentLoop(Adapter(), runtime, hooks=hooks).run(task, session, append_prompt=False))
    assert result.status == 'completed'
    assert [item['compact_summary'] for item in observed] == [
        '已核对入口，待检查输出。' if scenario == 'success' else None,
    ]
    assert model_failures == []
    assert len(seen) == (1 if scenario == 'one_turn' else 2)
    assert runtime.messages(session) == [*original, Message('assistant', '已整理')]
    calls = runtime.model_calls(task)
    assert len(calls) == len(seen)
    if scenario != 'one_turn':
        assert calls[0]['tokens'] == (None if scenario == 'cancelled' else 9)
        assert calls[0]['status'] == {'cancelled': 'cancelled', 'timeout': 'failed'}.get(scenario, 'completed')
        events = runtime.events(task)
        started = next(event for event in events if event['type'] == 'context_summary_started')
        assert started['detail']['model_call_id'] == calls[0]['id']
        checkpoint = next(event['detail'] for event in events if event['type'] == 'context_compacted')
        assert checkpoint.get('summary_status') == {'success': 'completed', 'timeout': 'failed',
                                                     'truncated': 'unusable', 'cancelled': None}[scenario]


def test_context_summary_can_run_again_after_a_new_user_message(tmp_path):
    from personal_ai.domain.session import Message

    state = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(state))
    task = runtime.create_task('整理记录', context_chars_limit=2400, model_call_limit=4,
                               model_selection={'context_window': 8192, 'max_output_tokens': 1024})
    session = runtime.create_session(task)
    runtime.append_message(session, Message('user', '整理记录'))
    for index in range(5):
        runtime.append_message(session, Message('assistant', f'早期记录 {index} ' + '进展' * 450))
    seen = []

    class Adapter:
        async def send(self, messages, tools):
            summary = '中文交接摘要' in messages[0].content
            seen.append(summary)
            if summary:
                assert tools == ()
                return ModelTurn(text='已核对入口。', tokens=9)
            return ModelTurn(text='后续细节' * 525, tokens=12)

    first = asyncio.run(AgentLoop(Adapter(), runtime).run(task, session, '第一版按项目组织'))
    assert first.status == 'completed'
    runtime = RuntimeStore(Store(state))
    assert runtime.has_context_summary_attempt_for_user_turn(task, session)
    second = asyncio.run(AgentLoop(Adapter(), runtime).run(task, session, '第二版保留项目代号'))
    assert second.status == 'completed'
    assert seen == [True, False, True, False]
    events = [e for e in runtime.events(task) if e['type'] == 'context_summary_started']
    assert len(events) == 2
    assert events[0]['detail']['through_message_id'] < events[1]['detail']['through_message_id']
    assert len(runtime.model_calls(task)) == 4


def test_model_window_estimate_does_not_freeze_a_pi_character_limit(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('检查容量', model_call_limit=1,
                               model_selection={'context_window': 6500, 'max_output_tokens': 2048})
    session = runtime.create_session(task)

    class Adapter:
        async def send(self, messages, tools):
            current = runtime.task(task)
            assert current['context_chars_limit'] is None
            assert current['context_chars_used'] == len('检查容量')
            return ModelTurn(text='完成')

    result = asyncio.run(AgentLoop(Adapter(), runtime).run(task, session, '检查容量'))
    assert result.status == 'completed'


def test_context_summary_call_rolls_back_if_start_event_cannot_be_saved(tmp_path):
    from personal_ai.capabilities.registry import ToolRegistry
    from personal_ai.runtime.turn import ModelTurnRunner

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('整理项目记录')
    session = runtime.create_session(task)
    with runtime.store.session() as db:
        db.execute("""CREATE TRIGGER reject_summary_event BEFORE INSERT ON runtime_events
                      WHEN NEW.type = 'context_summary_started'
                      BEGIN SELECT RAISE(ABORT, '注入写入错误'); END""")

    runner = ModelTurnRunner(FakeAdapter(), runtime, registry=ToolRegistry())
    with pytest.raises(sqlite3.IntegrityError, match='注入写入错误'):
        asyncio.run(runner.run(task, session, 1, [], context_summary_through=1))

    assert runner.adapter.calls == 0
    assert runtime.model_call_progress(session) == (0, 0)

@pytest.mark.parametrize(('hook_mode', 'reason'), [
    ('timeout', 'tool_policy_timeout'), ('error', 'tool_hook_failed'), ('deny', 'tool_hook_denied'),
    ('cancel', 'tool_hook_failed'), ('late_sync', 'tool_policy_timeout'),
])
def test_agent_loop_tool_hook_denial_is_persisted_before_dispatch(tmp_path, hook_mode, reason):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id = runtime.create_task('读取资料', tool_call_limit=1, tool_proposal_limit=1)
    session_id = runtime.create_session(task_id)
    executed = []

    async def before_tool(_payload):
        if hook_mode == 'timeout':
            await asyncio.Future()
        if hook_mode == 'deny':
            return 'deny'
        if hook_mode == 'cancel':
            raise asyncio.CancelledError('private hook detail')
        raise RuntimeError('hook failed')

    class OneTool:
        async def send(self, messages, tools):
            if executed:
                return ModelTurn(text='工具已执行')
            return ModelTurn(tool_calls=(ToolCall('call-hook', 'document.read', {'path': 'notes.md'}),),
                             stop_reason='tool_calls')

    class Gateway:
        async def execute(self, call, binding):
            executed.append(True)
            return ToolResult('ok', '不应执行')

    def late_sync(_):
        sleep(0.03)

    result = asyncio.run(AgentLoop(
        OneTool(), runtime, gateway=Gateway(),
        hooks=RuntimeHooks({'before_tool_call': late_sync if hook_mode == 'late_sync' else before_tool}),
        tool_hook_timeout=0.01,
    ).run(task_id, session_id, '读取'))

    assert result.status == 'blocked' and result.reason == reason
    assert executed == []
    call, = runtime.tool_calls(task_id)
    assert (call['status'], call['reason']) == ('denied', reason)
    assert runtime.task(task_id)['tool_calls'] == 0
    assert any(event['type'] == 'tool_denied' and event['detail']['reason'] == reason
               for event in runtime.events(task_id))
    if hook_mode == 'cancel':
        failures = [event['detail'] for event in runtime.events(task_id) if event['type'] == 'runtime_hook_failed']
        assert failures == [{'hook': 'before_tool_call', 'error': 'CancelledError'}]
