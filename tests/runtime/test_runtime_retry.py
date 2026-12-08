import asyncio
import sqlite3

import pytest

from personal_ai.application.runtime_service import RuntimeService
from personal_ai.domain.session import Message
from personal_ai.policy.permissions import PermissionBroker
from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.runtime import RuntimeStore
from personal_ai.runtime import ModelTurn, ToolCall


class Adapter:
    async def send(self, messages, tools):
        return ModelTurn(text='重跑完成')


@pytest.mark.parametrize('permission_factory', [None, PermissionBroker])
def test_runtime_retry_preserves_old_attempt_and_only_copies_source_messages(tmp_path, permission_factory):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task_id = runtime.create_task('需要重跑', skill_version='weekly-v1', skill_scope='weekly')
        first_session = runtime.create_session(task_id)
        runtime.append_message(first_session, Message('system', '固定规则'))
        runtime.append_message(first_session, Message('user', '原始输入'))
        runtime.append_message(first_session, Message('assistant', '旧答案'))
        runtime.record_artifact(task_id, first_session, kind='draft', format='text/plain', content_ref='draft://1')
        runtime.finish(task_id, first_session, 'failed', reason='model_error')
        service = RuntimeService(runtime, Adapter, permission_factory=permission_factory)
        handle = await service.retry(task_id)
        result = await service.wait(task_id)
        return handle, result, runtime

    handle, result, runtime = asyncio.run(run())
    assert result.status == 'completed'
    assert handle.session_id != 1
    attempts = runtime.attempts(handle.task_id)
    assert [item['number'] for item in attempts] == [1, 2]
    assert attempts[0]['status'] == 'failed'
    assert attempts[1]['status'] == 'completed'
    assert [item['skill_version'] for item in attempts] == ['weekly-v1', 'weekly-v1']
    earlier, completed = runtime.artifacts(handle.task_id)
    assert (earlier['attempt_id'], earlier['skill_version']) == (attempts[0]['id'], 'weekly-v1')
    assert runtime.read_artifact(handle.task_id, completed['id']) == completed | {'content': '重跑完成'}
    assert (completed['attempt_id'], completed['skill_version']) == (attempts[1]['id'], 'weekly-v1')
    assert [(message.role, message.content) for message in runtime.messages(handle.session_id)] == [
        ('system', '固定规则'), ('user', '原始输入'), ('assistant', '重跑完成'),
    ]


def test_retry_after_repeated_output_limit_drops_only_internal_continuation(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task_id, session_id = runtime.create_submission('原始输入', '原始输入', model_call_limit=3,
                                                    system_messages=lambda _: ())
    runtime.append_message(session_id, Message('user', '继续'))
    first = runtime.start_model_call(task_id, session_id, 1)
    runtime.finish_model_call(first, status='completed', stop_reason='length', partial_text='第一段')
    runtime.finish(task_id, session_id, 'output_limit', reason='output_limit')
    runtime.continue_output(task_id, first, max_turns=3, require_authorized=False, tool_budget_caps=(None, None))
    second = runtime.start_model_call(task_id, session_id, 2)
    runtime.finish_model_call(second, status='completed', stop_reason='length', partial_text='第二段')
    runtime.finish(task_id, session_id, 'output_limit', reason='output_limit')
    old_messages = runtime.messages(session_id)
    first_attempt = runtime.attempts(task_id)[0]['id']
    old_trace = runtime.call_trace(task_id, attempt_id=first_attempt)
    assert any(message.name == 'output_continuation' for message in old_messages)

    class SourceCheckingAdapter:
        async def send(self, messages, tools):
            assert [(message.role, message.content, message.name) for message in messages] == [
                ('user', '原始输入', None), ('user', '继续', None),
            ]
            return ModelTurn(text='重跑完成')

    async def run():
        service = RuntimeService(runtime, SourceCheckingAdapter)
        handle = await service.retry(task_id, expected_attempt_id=first_attempt)
        assert handle.session_id != session_id
        assert (await service.wait(task_id)).status == 'completed'

    asyncio.run(run())
    assert runtime.messages(session_id) == old_messages
    assert runtime.call_trace(task_id, attempt_id=first_attempt) == old_trace
    assert [attempt['status'] for attempt in runtime.attempts(task_id)] == ['output_limit', 'completed']


@pytest.mark.parametrize(('task_status', 'call_status', 'side_effect'), [
    ('awaiting_user', 'unknown', 'filesystem'),
    ('failed', 'unknown', 'filesystem'),
    ('failed', 'dispatched', 'filesystem'),
    ('failed', 'dispatched', None),
])
def test_runtime_retry_does_not_replay_unknown_side_effects(tmp_path, task_status, call_status, side_effect):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task_id = runtime.create_task('结果不明确')
        session_id = runtime.create_session(task_id)
        runtime.append_message(session_id, Message('user', '写入文件'))
        runtime.record_tool_call(task_id, session_id, ToolCall('old-write', 'write', {}),
                                 status=call_status, side_effect=side_effect)
        runtime.finish(task_id, session_id, task_status, reason='unknown')
        service = RuntimeService(runtime, Adapter)
        assert await service.retry(task_id) is None
        assert len(runtime.attempts(task_id)) == 1

    asyncio.run(run())


@pytest.mark.parametrize('trigger', [
    "BEFORE INSERT ON runtime_events WHEN NEW.type='attempt_restarted'",
    'BEFORE UPDATE OF tool_proposal_limit ON runtime_tasks',
])
def test_retry_write_failure_preserves_old_session_and_allows_clean_retry(tmp_path, trigger):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task_id = runtime.create_task('需要重跑', tool_proposal_limit=4)
        first_session = runtime.create_session(task_id)
        runtime.append_message(first_session, Message('user', '原始输入'))
        runtime.finish(task_id, first_session, 'failed', reason='model_error')
        old_events = runtime.events(task_id)
        with runtime.store.session() as db:
            db.execute(f'''CREATE TRIGGER fail_retry {trigger}
                           BEGIN SELECT RAISE(ABORT, 'retry write failed'); END''')

        service = RuntimeService(runtime, Adapter, max_tool_proposals=2)
        with pytest.raises(sqlite3.IntegrityError, match='retry write failed'):
            await service.retry(task_id)
        assert runtime.task(task_id)['status'] == 'failed'
        assert runtime.task(task_id)['tool_proposal_limit'] == 4
        assert runtime.latest_session(task_id)['id'] == first_session
        assert [attempt['number'] for attempt in runtime.attempts(task_id)] == [1]
        assert runtime.events(task_id) == old_events

        with runtime.store.session() as db:
            db.execute('DROP TRIGGER fail_retry')
        handle = await service.retry(task_id)
        assert handle.session_id != first_session
        assert (await service.wait(task_id)).status == 'completed'
        assert [attempt['number'] for attempt in runtime.attempts(task_id)] == [1, 2]
        assert runtime.task(task_id)['tool_proposal_limit'] == 2

    asyncio.run(run())
