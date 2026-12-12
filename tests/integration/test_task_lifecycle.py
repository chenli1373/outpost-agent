import asyncio
import sqlite3

import pytest

from personal_ai.application.task_lifecycle import TaskLifecycle
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore


def controls(service, validate=None):
    def unexpected_monitor(*args, **kwargs):
        pytest.fail('普通任务不能启动复验监视器')

    return TaskLifecycle(lambda: service.runtime.store, service, validate_model=validate, monitor_replay=unexpected_monitor)


def assert_state(runtime, task, status):
    assert runtime.task(task)['status'] == status
    assert runtime.latest_session(task)['status'] == status
    assert runtime.attempts(task)[-1]['status'] == status


def test_user_pause_survives_shutdown_and_recovery_until_explicit_resume(tmp_path):
    calls = []

    class Adapter:
        async def send(self, messages, tools):
            calls.append(messages[-1].content)
            return ModelTurn(text='完成')

    async def run():
        store = Store(tmp_path / 'state.sqlite3')
        service = RuntimeService(RuntimeStore(store), Adapter)
        handle = await service.submit('保留原任务')
        task = handle.task_id
        service.runtime.inputs.enqueue(task, 'queued', '下一条')
        await controls(service).pause(task)
        await service.shutdown()

        service = RuntimeService(RuntimeStore(store), Adapter)
        validated = []
        actions = controls(service, validated.append)
        await actions.startup(service.discovery)
        assert_state(service.runtime, task, 'paused')
        assert service.status(task)['recovery_required']
        assert (await actions.recover(task))['status'] == 'paused'
        with pytest.raises(StateConflict):
            await actions.recover(task)
        await asyncio.sleep(0)
        assert calls == []
        assert service.runtime.inputs.pending(task)[0]['status'] == 'queued'
        await actions.resume(task)
        assert_state(service.runtime, task, 'running')
        await service.wait(task)
        assert calls == ['保留原任务']
        assert validated == [task, task]
        assert service.runtime.latest_session(task)['id'] == handle.session_id
        assert_state(service.runtime, task, 'completed')
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('action,status', [('cancel', 'cancelled'), ('interrupt', 'interrupted')])
def test_stop_holds_local_inputs_before_scheduler_or_restart(tmp_path, action, status):
    async def run():
        store = Store(tmp_path / 'state.sqlite3')
        service = RuntimeService(RuntimeStore(store), lambda: pytest.fail('不应派发'))
        task = (await service.submit('不要执行')).task_id
        receipt = service.runtime.inputs.enqueue(task, 'next', '保留这条')
        await getattr(controls(service), action)(task)
        assert_state(service.runtime, task, status)
        assert service.runtime.inputs.pending(task)[0]['status'] == 'draft'
        await service.shutdown()
        reopened = RuntimeStore(store)
        assert not reopened.recovery_candidates(task_id=task)
        assert reopened.inputs.withdraw(task, receipt['id']) == '保留这条'

    asyncio.run(run())


def test_previous_executor_cannot_control_or_complete_new_attempt(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, old = runtime.create_submission('任务', '第一轮', system_messages=lambda _: [])
    runtime.finish(task, old, 'failed', reason='test')
    current, *_ = runtime.create_retry(task, require_authorized=False)
    assert not runtime.pause(task, old)
    assert runtime.pause(task, current)
    assert not runtime.resume(task, old)
    assert not runtime.record_recovery(task, old, 'paused', 1, 1)
    before = runtime.events(task)
    with pytest.raises(StateConflict):
        runtime.start_attempt(task, old)
    with pytest.raises(StateConflict):
        runtime.complete_reply(task, old, '迟到的回复', turn_detail={})
    assert_state(runtime, task, 'paused')
    assert runtime.events(task) == before
    assert runtime.artifacts(task) == []
    assert runtime.attempts(task)[0]['status'] == 'failed'
    assert runtime.resume(task, current)
    assert_state(runtime, task, 'running')


def test_recovery_rechecks_state_after_validation(tmp_path):
    async def run():
        runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
        task, session = runtime.create_submission('任务', '问题', system_messages=lambda _: [])
        service = RuntimeService(runtime, lambda: pytest.fail('不能执行旧计划'), max_tool_calls=1)
        assert not await service.resume_persisted(task, validate_model=lambda _: runtime.pause(task, session))
        assert_state(runtime, task, 'paused')
        assert runtime.task(task)['tool_call_limit'] is None
        assert not any(e['type'] == 'task_recovered' for e in runtime.events(task))
        await service.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('event', ['task_paused', 'task_recovered', 'session_finished'])
def test_lifecycle_event_failure_rolls_back_all_related_writes(tmp_path, event):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('任务', '问题', system_messages=lambda _: [])
    runtime.inputs.enqueue(task, 'pending', '不要丢失')
    with runtime.store.session() as db:
        db.execute(f"""CREATE TRIGGER abort_transition BEFORE INSERT ON runtime_events
            WHEN NEW.type='{event}' BEGIN SELECT RAISE(ABORT,'event failed'); END""")
    before = runtime.events(task)
    with pytest.raises(sqlite3.IntegrityError, match='event failed'):
        if event == 'task_recovered':
            runtime.record_recovery(task, session, 'running', 1, 1)
        elif event == 'task_paused':
            runtime.pause(task, session)
        else:
            runtime.finish(task, session, 'cancelled', reason='cancelled')
    assert_state(runtime, task, 'running')
    assert runtime.events(task) == before
    assert runtime.task(task)['tool_call_limit'] is None
    assert runtime.inputs.pending(task)[0]['status'] == 'queued'
