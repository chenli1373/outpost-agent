import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from personal_ai.domain.calls import ToolCall
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.policy import PermissionBroker
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


@pytest.fixture
def project_runtime(tmp_path):
    state, inbox, project = (tmp_path / name for name in ('state', 'inbox', 'project'))
    for directory in (state, inbox, project):
        directory.mkdir()

    def reopen(adapter):
        runtime = RuntimeStore(Store(state / 'tickets.sqlite3'))
        service = RuntimeService(runtime, adapter, permission_factory=PermissionBroker, max_turns=5)
        return runtime, service, create_app(state, inbox, 'test-token', runtime_service=service)

    return project, reopen


@pytest.mark.parametrize('shutdown', ['graceful', 'crash'])
def test_project_schedule_recovers_same_round_once(project_runtime, shutdown):
    project, reopen = project_runtime

    async def run():
        started = asyncio.Event()
        seen = []

        class Adapter:
            async def send(self, messages, tools):
                seen.append(messages)
                if len(seen) == 1:
                    return ModelTurn(text='首次简报', tokens=11)
                if len(seen) == 2 and shutdown == 'graceful':
                    started.set()
                    await asyncio.Future()
                return ModelTurn(text='恢复后的简报', tokens=17)

        runtime, service, _ = reopen(Adapter)
        handle = await service.submit('跟进验收', project_path=project)
        task_id, session_id = handle.task_id, handle.session_id
        await service.wait(task_id)
        first_artifact, = runtime.artifacts(task_id)
        attempt, = runtime.attempts(task_id)
        # Keep the next schedule in the future while recovering the claimed one.
        due = datetime.now(timezone.utc).timestamp()
        runtime.set_project_schedule(task_id, interval_seconds=3600, due_at=due, repetitions=2)
        if shutdown == 'graceful':
            await service.dispatch_project_schedules(due, validate_model=lambda _: None)
            await asyncio.wait_for(started.wait(), 2)
            await service.shutdown()
        else:
            assert runtime.append_followup(task_id, '定时检查进度', max_turns=5, scheduled_due=due) == session_id
            runtime.start_model_call(task_id, session_id, 2)
        assert runtime.task(task_id)['status'] == 'running'
        assert runtime.is_chat_detached(task_id)

        reopened, recovered, app = reopen(Adapter)
        async with app.router.lifespan_context(app):
            assert (await asyncio.wait_for(recovered.wait(task_id), 2)).status == 'completed'
            assert reopened.latest_session(task_id)['id'] == session_id
            assert [item['id'] for item in reopened.attempts(task_id)] == [attempt['id']]
            assert [item['tokens'] for item in reopened.model_calls(task_id)] == [11, None, 17]
            assert reopened.model_calls(task_id)[1]['status'] == ('cancelled' if shutdown == 'graceful' else 'interrupted')
            assert reopened.artifacts(task_id)[0] == first_artifact
            assert len(reopened.artifacts(task_id)) == 2
            assert reopened.project_schedule(task_id)['remaining'] == 1
            row, = recovered.background_tasks()
            assert row['id'] == task_id and row['recovered'] and row['has_artifacts']
            assert [message.role for message in seen[-1] if message.role != 'system'] == ['user', 'assistant', 'user']

        final, _, app = reopen(Adapter)
        async with app.router.lifespan_context(app):
            assert len(final.model_calls(task_id)) == 3
            assert len(final.artifacts(task_id)) == 2
            events = [event['type'] for event in final.events(task_id)]
            assert events.count('project_schedule_dispatched') == events.count('task_recovered') == 1

    asyncio.run(run())


@pytest.mark.parametrize('condition', ['paused', 'cancelled', 'revoked', 'expired', 'unknown_write', 'budget_exhausted'])
def test_project_restart_respects_user_controls_and_safety(project_runtime, condition):
    project, reopen = project_runtime

    class Adapter:
        async def send(self, messages, tools):
            pytest.fail('This task must not call the model after restart')

    async def run():
        runtime, service, _ = reopen(Adapter)
        handle = await service.submit('跟进验收', project_path=project)
        task_id, session_id = handle.task_id, handle.session_id
        runtime.mark_chat_detached(task_id)
        if condition == 'paused':
            assert await service.pause(task_id)
        elif condition == 'cancelled':
            assert await service.cancel(task_id)
        elif condition in {'revoked', 'expired'}:
            runtime.set_permission(task_id, PermissionBroker('revoked' if condition == 'revoked' else 'authorized',
                frozenset({'document.read'}), datetime.now(timezone.utc) - timedelta(minutes=1)))
        elif condition == 'unknown_write':
            runtime.record_tool_call(task_id, session_id, ToolCall('write-1', 'write'),
                                     status='dispatched', side_effect='filesystem')
        elif condition == 'budget_exhausted':
            for turn in range(1, 6):
                record_id = runtime.start_model_call(task_id, session_id, turn)
                runtime.finish_model_call(record_id, status='completed', tokens=7)
        await service.shutdown()

        reopened, recovered, app = reopen(Adapter)
        async with app.router.lifespan_context(app):
            if condition == 'budget_exhausted':
                assert (await asyncio.wait_for(recovered.wait(task_id), 2)).status == 'iteration_limit'
            status = recovered.status(task_id)
            expected = {'revoked': 'running', 'expired': 'running', 'unknown_write': 'awaiting_user',
                        'budget_exhausted': 'iteration_limit'}.get(condition, condition)
            assert status['status'] == expected
            if condition in {'revoked', 'expired'}:
                assert status['recovery_required'] and '授权' in status['recovery_block_message']
                row, = recovered.background_tasks()
                assert row['pending_action'] == 'recover'
                assert row['recovery_block_message'] == status['recovery_block_message']
            if condition == 'unknown_write':
                assert status['pending_confirmation']['tool'] == 'write'
                assert len(reopened.tool_calls(task_id)) == 1
            assert len(reopened.model_calls(task_id)) == (5 if condition == 'budget_exhausted' else 0)

    asyncio.run(run())
