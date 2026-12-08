"""用户显式预算追加不重置调用记录，也不启动模型。"""
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import StateConflict, Store
from personal_ai.runtime import RuntimeService, RuntimeStore


@pytest.fixture
def exhausted(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('目标', '目标', mode='interactive', model_call_limit=1, system_messages=lambda _: (),
                                              tool_call_limit=3, tool_proposal_limit=5)
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='stop', tokens=13)
    runtime.finish(task, session, 'completed')
    return runtime, task, session


def test_addition_is_idempotent_and_preserves_evidence(exhausted):
    runtime, task, session = exhausted
    before_calls, before_permission = runtime.model_calls(task), runtime.permission(task)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: runtime.extend_model_budget(task, expected_total=1, total_limit=2,
                                                                     service_limit=8), range(2)))
    assert results[0] == results[1]
    assert results[0]['added_calls'] == 1
    assert runtime.model_calls(task) == before_calls
    assert runtime.permission(task) == before_permission
    assert runtime.task(task)['status'] == 'completed'
    assert runtime.task(task)['tool_call_limit'] == 3
    assert runtime.task(task)['tool_proposal_limit'] == 5
    assert runtime.latest_session(task)['id'] == session
    assert len([e for e in runtime.events(task) if e['type'] == 'model_budget_extended']) == 1
    with pytest.raises(StateConflict, match='已变化'):
        runtime.extend_model_budget(task, expected_total=1, total_limit=3, service_limit=8)
    with pytest.raises(StateConflict, match='尚未用完'):
        runtime.extend_model_budget(task, expected_total=2, total_limit=3, service_limit=8)


@pytest.mark.parametrize('expected,total', [(1,1),(1,0),(1,9),(-1,2),(True,2),(1,2.0)])
def test_invalid_budget_is_rejected_without_mutation(exhausted, expected, total):
    runtime, task, _ = exhausted
    with pytest.raises(StateConflict):
        runtime.extend_model_budget(task, expected_total=expected, total_limit=total, service_limit=8)
    assert runtime.task(task)['model_call_limit'] == 1


def test_exhausted_output_limit_accepts_explicit_budget_before_continuation(tmp_path):
    runtime = RuntimeStore(Store(tmp_path / 'state.sqlite3'))
    task, session = runtime.create_submission('目标', '目标', mode='interactive', model_call_limit=1,
                                              system_messages=lambda _: ())
    call = runtime.start_model_call(task, session, 1)
    runtime.finish_model_call(call, status='completed', stop_reason='length', tokens=13, partial_text='已保存正文')
    runtime.finish(task, session, 'output_limit', reason='output_limit')
    resume = dict(max_turns=2, require_authorized=False, tool_budget_caps=(None, None))

    service = RuntimeService(runtime, lambda: pytest.fail('预算追加不派发模型'), max_turns=2)
    action = service.diagnose(task)['next_action']
    assert f'runtime-budget {task} --expected-total 1 --total-limit <新总额>' in action
    assert 'runtime-continue-output' not in action
    assert 'runtime-budget' not in RuntimeService(runtime, None, max_turns=1).diagnose(task)['next_action']
    with pytest.raises(StateConflict, match='已耗尽'):
        runtime.continue_output(task, call, **resume)

    before = runtime.call_trace(task), runtime.partial_response(task), runtime.permission(task)
    assert service.extend_model_budget(task, expected_total=1, total_limit=2)['used'] == 1
    assert (runtime.call_trace(task), runtime.partial_response(task), runtime.permission(task)) == before
    assert runtime.task(task)['status'] == 'output_limit'
    assert f'runtime-continue-output {task} --expected-model-call-id {call}' in service.diagnose(task)['next_action']
    assert runtime.continue_output(task, call, **resume)[0] == session


@pytest.mark.parametrize('mode,status', [('background','completed'),('interactive','running'),
                                         ('interactive','paused'),('interactive','awaiting_user')])
def test_active_or_unattended_tasks_cannot_get_budget(exhausted, mode, status):
    runtime, task, _ = exhausted
    with runtime.store.session() as db:
        db.execute('UPDATE runtime_tasks SET mode=?,status=? WHERE id=?',(mode,status,task))
    with pytest.raises(StateConflict):
        runtime.extend_model_budget(task, expected_total=1, total_limit=2, service_limit=8)


def test_http_budget_requires_auth_and_never_dispatches(exhausted, tmp_path):
    runtime, task, _ = exhausted
    service = RuntimeService(runtime, lambda: pytest.fail('预算追加不派发模型'))
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service)) as client:
        path = f'/runtime/tasks/{task}/budget'
        body = {'expected_total':1,'total_limit':2}
        assert client.post(path,json=body).status_code == 401
        headers = {'Authorization':'Bearer test-token'}
        assert client.post(path,json={'expected_total':True,'total_limit':2},headers=headers).status_code == 422
        first = client.post(path,json=body,headers=headers)
        assert first.status_code == 200, first.text
        assert client.post(path,json=body,headers=headers).json() == first.json()
        assert runtime.task(task)['status'] == 'completed'
        assert len(runtime.model_calls(task)) == 1


def test_paused_feedback_waits_for_explicit_resume(exhausted):
    import asyncio
    runtime, task, session = exhausted
    async def run():
        service = RuntimeService(runtime, lambda: pytest.fail('暂停反馈不得派发'))
        service.extend_model_budget(task, expected_total=1, total_limit=2)
        handle = await service.followup(task, '只需草稿', start_paused=True)
        await asyncio.sleep(0)
        assert handle.session_id == session
        assert runtime.task(task)['status'] == 'paused'
        assert len(runtime.model_calls(task)) == 1
        await service.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('call_status,reason,allowed', [('blocked','context_limit',True),
    ('completed','stop',False),('failed','provider_error',False)])
def test_context_recovery_preserves_same_session_and_counts(exhausted, call_status, reason, allowed):
    runtime, task, session = exhausted
    with runtime.store.session() as db:
        db.execute('UPDATE runtime_model_calls SET status=?,stop_reason=? WHERE session_id=?',
                   (call_status,reason,session))
    runtime.finish(task,session,'context_limit',reason='context_limit')
    runtime.extend_model_budget(task,expected_total=1,total_limit=2,service_limit=8)
    before=runtime.model_calls(task)
    result=runtime.append_followup(task,'继续原目标',max_turns=8,start_paused=True)
    assert result == (session if allowed else None)
    assert runtime.model_calls(task)==before
    assert runtime.latest_session(task)['id']==session
    assert runtime.task(task)['status']==('paused' if allowed else 'context_limit')


@pytest.mark.parametrize('tool_status', ['unknown', 'dispatched'])
def test_context_recovery_does_not_bypass_unresolved_tool(exhausted, tool_status):
    from personal_ai.runtime import ToolCall
    runtime, task, session = exhausted
    runtime.record_tool_call(task, session, ToolCall('unresolved','bash',{'command':'node run.mjs'}),
                             status=tool_status, side_effect='process')
    with runtime.store.session() as db:
        db.execute("UPDATE runtime_model_calls SET status='blocked',stop_reason='context_limit' WHERE session_id=?", (session,))
    runtime.finish(task,session,'context_limit',reason='context_limit')
    runtime.extend_model_budget(task,expected_total=1,total_limit=2,service_limit=8)
    assert runtime.append_followup(task,'继续',max_turns=8,start_paused=True) is None
    assert runtime.task(task)['status']=='context_limit'
