import asyncio
import json

from fastapi.testclient import TestClient
import pytest

from personal_ai.adapters.pi.profiles import ModelCatalog
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store
from personal_ai.runtime import ModelTurn, RuntimeStore


@pytest.mark.parametrize('blocker', [
    'none', 'sharing', 'source', 'disabled', 'deleted', 'purged', 'recall_initial', 'recall_frozen',
])
def test_project_preference_recheck(tmp_path, monkeypatch, caplog, blocker):
    from hashlib import sha256
    from sqlite3 import OperationalError
    from personal_ai.adapters.pi.runner import PiRunner
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.runtime.context import ContextBudget

    inbox, state = tmp_path / 'inbox', tmp_path / 'state'
    inbox.mkdir()
    state.mkdir()
    monkeypatch.setenv('FIXTURE_API_KEY', 'fixture-secret')
    options = {'endpoint': 'relay', 'base_url': 'http://127.0.0.1:1/v1', 'protocol': 'openai-responses',
               'credential_env': 'FIXTURE_API_KEY', 'context_window': 32000, 'max_output_tokens': 1024}
    catalog = ModelCatalog.model_validate({'default': 'first', 'models': {
        'first': options | {'model': 'first-id'}, 'second': options | {'model': 'second-id'},
    }})
    runner = catalog.runner(state, 'first', workspace=state / 'runtime-workspace')
    store = Store(state / 'tickets.sqlite3')
    memory = Memory(store)
    project = tmp_path / 'work'
    project.mkdir()
    scope = memory.project_scope(inbox, sha256(str(project).encode()).hexdigest())
    memory_id = memory.remember(MemoryValue(key='stack', text='项目使用 Python', scope=scope, kind='feedback'))
    memory.remember(MemoryValue(key='ref', text='Python 内部资料', scope=scope, kind='reference'))
    received = []
    dispatch_guards = []

    class Adapter:
        def __init__(self, _runner, *, authorize_dispatch, **_kwargs):
            dispatch_guards.append(authorize_dispatch)

        async def send(self, messages, tools):
            received.append(messages)
            return ModelTurn(text='完成')

    async def budget(self, **_kwargs):
        return ContextBudget(32000, 1024)

    monkeypatch.setattr('personal_ai.interfaces.http.api.PiModelAdapter', Adapter)
    monkeypatch.setattr(PiRunner, 'budget', budget)
    headers = {'Authorization': 'Bearer test-token'}
    with TestClient(create_app(state, inbox, 'test-token', runner, model_catalog=catalog), headers=headers) as client:
        def authorize(alias):
            selection = catalog.selection(alias)
            identity = f"{selection['provider']}/{selection['model']}"
            store.set_auto(inbox, True, identity)
            memory.set_sharing(inbox, identity, True)
            return identity

        def unavailable(*_args, **_kwargs):
            raise OperationalError('private database failure detail')

        authorize('first')
        if blocker == 'recall_initial':
            monkeypatch.setattr(Memory, 'active_for', unavailable)
        handle = client.post('/runtime/tasks', json={
            'prompt': '解释 Python 实现', 'goal': '普通事项', 'project_path': str(project),
        }).raise_for_status().json()
        runtime = RuntimeStore(store)

        async def wait():
            async with asyncio.timeout(3):
                while runtime.task(handle['task_id'])['status'] == 'running':
                    await asyncio.sleep(0.01)

        client.portal.call(wait)
        before = runtime.task(handle['task_id'])
        assert before['status'] == 'completed'
        if blocker == 'recall_initial':
            assert json.loads(before['preference_ids']) == []
            assert len(received) == 1
            assert all('项目使用 Python' not in m.content for m in received[0])
            assert '项目记忆读取失败' in caplog.text
            assert 'private database failure detail' not in caplog.text
            return
        assert json.loads(before['preference_ids']) == [memory_id]
        assert any('项目使用 Python' in m.content for m in received[0] if m.role == 'system')
        identity = authorize('second')
        if blocker == 'sharing':
            memory.set_sharing(inbox, identity, False)
        elif blocker == 'source':
            store.set_auto(inbox, False, identity)
        elif blocker == 'disabled':
            memory.disable(memory_id)
        elif blocker in {'deleted', 'purged'}:
            client.post(f'/memories/{memory_id}/delete').raise_for_status()
            if blocker == 'purged':
                client.request('DELETE', f'/memories/{memory_id}',
                               json={'confirmation': f'DELETE MEMORY {memory_id}'}).raise_for_status()
            diagnostics = client.get('/memories', params={'task_id': handle['task_id']}).raise_for_status().json()
            assert [item['key'] for item in diagnostics['items']] == ['ref']
            assert diagnostics['task_memory_ids'] == [memory_id]
            assert diagnostics['diagnostics']['currently_eligible_ids'] == []
            reason = '记忆已逻辑删除' if blocker == 'deleted' else '冻结记录已不存在或不在当前范围中'
            assert {'id': memory_id, 'reason': reason} in diagnostics['diagnostics']['filtered']
        elif blocker == 'recall_frozen':
            monkeypatch.setattr(Memory, 'active_for', unavailable)
        if blocker in {'deleted', 'purged', 'recall_frozen'}:
            from personal_ai.domain.calls import ModelDispatchBlocked

            with pytest.raises(ModelDispatchBlocked) as blocked:
                dispatch_guards[0](handle['task_id'])
            assert blocked.value.reason == 'memory_not_authorized'
        response = client.put(f"/runtime/tasks/{handle['task_id']}/model", json={'alias': 'second'})
        assert response.status_code == (200 if blocker == 'none' else 409)
        after = runtime.task(handle['task_id'])
        assert after['model_selection']['alias'] == ('second' if blocker == 'none' else 'first')
        assert after['preference_ids'] == before['preference_ids']
        assert len(received) == 1
        assert all('内部资料' not in m.content for m in received[0])
