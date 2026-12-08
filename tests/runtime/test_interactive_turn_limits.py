"""交互默认无回合硬限，显式额度和后台边界仍可复现。"""
import asyncio

import pytest

from personal_ai.domain.calls import ModelTurn
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.runtime import RuntimeService, RuntimeStore


class Reply:
    async def send(self, messages, tools):
        return ModelTurn(text='已记录')


def test_interactive_followups_survive_eight_turns_and_restart(tmp_path):
    async def run():
        path = tmp_path / 'state.sqlite3'
        runtime = RuntimeStore(Store(path))
        service = RuntimeService(runtime, Reply)
        handle = await service.submit('第一轮')
        assert (await service.wait(handle.task_id)).status == 'completed'
        for index in range(8):
            assert await service.followup(handle.task_id, f'追问{index}') == handle
            assert (await service.wait(handle.task_id)).status == 'completed'
        await service.shutdown()
        reopened = RuntimeService(RuntimeStore(Store(path)), Reply)
        assert await reopened.followup(handle.task_id, '重启后继续') == handle
        assert (await reopened.wait(handle.task_id)).status == 'completed'
        status = reopened.status(handle.task_id)
        assert status['model_call_limit'] is None
        assert status['usage']['model_turns'] == 10
        assert status['usage']['model_turns_remaining'] is None
        assert len(reopened.runtime.attempts(handle.task_id)) == 1
        assert [call['turn'] for call in reopened.runtime.model_calls(handle.task_id)] == list(range(1, 11))
        assert '可在当前会话追问' in reopened.diagnose(handle.task_id)['next_action']
        await reopened.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('mode,requested,expected', [
    ('interactive', None, None), ('interactive', 12, 12),
    ('background', None, 8), ('background', 2, 2), ('background', 12, 8),
])
def test_submission_freezes_mode_and_explicit_limits(tmp_path, mode, requested, expected):
    async def run():
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'state.sqlite3')), Reply)
        handle = await service.submit('预算', mode=mode, model_call_limit=requested, start_paused=True)
        assert service.status(handle.task_id)['model_call_limit'] == expected
        await service.shutdown()
    asyncio.run(run())


def test_explicit_budget_can_be_extended_beyond_old_default_without_dispatch(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, Reply)
        handle = await service.submit('有限任务', model_call_limit=1)
        await service.wait(handle.task_id)
        assert await service.followup(handle.task_id, '不能自动追加') is None
        result = service.extend_model_budget(handle.task_id, expected_total=1, total_limit=12)
        assert result['current_total'] == 12
        assert len(runtime.model_calls(handle.task_id)) == 1
        assert runtime.task(handle.task_id)['status'] == 'completed'
        await service.shutdown()
    asyncio.run(run())


def test_unlimited_task_cannot_use_budget_extension_as_implicit_change(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        service = RuntimeService(runtime, Reply)
        handle = await service.submit('默认任务')
        await service.wait(handle.task_id)
        with pytest.raises(StateConflict):
            service.extend_model_budget(handle.task_id, expected_total=0, total_limit=12)
        assert runtime.task(handle.task_id)['model_call_limit'] is None
        await service.shutdown()
    asyncio.run(run())


def test_legacy_missing_limit_is_migrated_once_and_finite_limits_preserved(tmp_path):
    path = tmp_path / 'state.sqlite3'
    runtime = RuntimeStore(Store(path))
    old = runtime.create_task('历史未保存上限')
    finite = runtime.create_task('历史显式上限', model_call_limit=3)
    with runtime.store.session() as db:
        db.execute('DROP TABLE IF EXISTS runtime_schema_migrations')
    reopened = RuntimeStore(Store(path))
    assert reopened.task(old)['model_call_limit'] == 8
    assert reopened.task(finite)['model_call_limit'] == 3
    new = reopened.create_task('新无限额任务')
    assert RuntimeStore(Store(path)).task(new)['model_call_limit'] is None


def test_unlimited_loop_runs_more_than_eight_turns_and_keeps_tool_records(tmp_path):
    from personal_ai.domain.calls import ToolCall, ToolResult
    from personal_ai.runtime.engine import AgentLoop

    class Adapter:
        def __init__(self):
            self.calls = 0

        async def send(self, messages, tools):
            self.calls += 1
            if self.calls <= 9:
                return ModelTurn(tool_calls=(ToolCall(str(self.calls), 'document.read', {'path': 'notes.md'}),),
                                 stop_reason='tool_calls')
            return ModelTurn(text='完成')

    class Gateway:
        async def execute(self, call, binding):
            return ToolResult('ok', '读取完成')

    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task = runtime.create_task('连续读取')
    session = runtime.create_session(task)
    result = asyncio.run(AgentLoop(Adapter(), runtime, gateway=Gateway()).run(task, session, '继续处理'))
    assert result.status == 'completed'
    assert len(runtime.model_calls(task)) == 10
    assert len(runtime.tool_calls(task)) == 9


def test_unlimited_task_still_cancels_pending_model_call(tmp_path):
    async def run():
        started = asyncio.Event()

        class Waiting:
            async def send(self, messages, tools):
                started.set()
                await asyncio.Event().wait()

        service = RuntimeService(RuntimeStore(Store(tmp_path / 'state.sqlite3')), Waiting)
        handle = await service.submit('等待模型')
        await started.wait()
        await service.cancel(handle.task_id)
        assert service.status(handle.task_id)['status'] == 'cancelled'
        assert len(service.runtime.model_calls(handle.task_id)) == 1
        await service.shutdown()
    asyncio.run(run())
