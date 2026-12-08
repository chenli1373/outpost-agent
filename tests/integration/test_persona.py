import asyncio
import json

from fastapi.testclient import TestClient

from personal_ai.interfaces.http.api import create_app
from personal_ai.runtime import Message, ModelTurn, RuntimeService, RuntimeStore
from personal_ai.persistence.database import Store
from personal_ai.personalization.persona import PersonaChange, PersonaProfile, PersonaStore


AUTH = {'Authorization': 'Bearer test-token'}


def test_persona_can_be_saved_and_rolled_back(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        original = client.get('/persona', headers=AUTH).raise_for_status().json()
        assert original['active'] is True
        assert original['profile']['language'] == 'zh-CN'

        changed = client.put('/persona', headers=AUTH, json={
            'reason': '用户明确要求先给结论再给依据',
            'profile': {
                **original['profile'],
                'tone': '直接、克制，先给结论再给依据',
                'directness': 'high',
            },
        }).raise_for_status().json()
        assert changed['id'] != original['id']
        assert changed['profile']['tone'].startswith('直接')

        versions = client.get('/persona/versions', headers=AUTH).raise_for_status().json()
        assert len(versions) == 2
        restored = client.post(f"/persona/rollback/{original['id']}", headers=AUTH)
        assert restored.raise_for_status().json()['id'] == original['id']
        assert client.get('/persona', headers=AUTH).json()['id'] == original['id']


def test_persona_bindings_are_controlled_by_api(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        current = client.get('/persona', headers=AUTH).raise_for_status().json()
        assert client.post('/persona/bindings', headers=AUTH, json={
            'scope_type': 'project', 'scope_key': 'weekly', 'version': current['id'],
        }).json() == {'scope_type': 'project', 'scope_key': 'weekly', 'version': current['id']}
        assert client.get('/persona/bindings', headers=AUTH).json() == [{
            'scope_type': 'project', 'scope_key': 'weekly', 'version': current['id'],
        }]
        assert client.delete('/persona/bindings/project/weekly', headers=AUTH).json() == {'removed': True}


def test_persona_natural_language_change_is_only_a_proposal(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    proposed_profile = {
        'name': '严谨搭档',
        'identity': '帮助用户完成研究和工程任务的个人 Agent',
        'traits': ['直接', '审慎'],
        'tone': '平实、直接、克制',
        'verbosity': 'low',
        'initiative': 'high',
        'directness': 'high',
        'humor': 'off',
        'language': 'zh-CN',
        'address_user': '',
        'forbidden_styles': ['卖萌', '防御性措辞'],
        'examples': [],
    }

    async def runner(_prompt):
        return json.dumps({'profile': proposed_profile, 'reason': '根据用户的自然语言要求生成提案'}, ensure_ascii=False)

    with TestClient(create_app(tmp_path, inbox, 'test-token', runner)) as client:
        before = client.get('/persona', headers=AUTH).raise_for_status().json()
        proposal = client.post('/persona/proposals', headers=AUTH,
                               json={'change': '以后回答更直接，少铺垫'}).raise_for_status().json()
        assert proposal['profile']['name'] == '严谨搭档'
        assert proposal['diff']['name'] == {'before': before['profile']['name'], 'after': '严谨搭档'}
        assert client.get('/persona', headers=AUTH).json()['id'] == before['id']
        change = {key: proposal[key] for key in ('profile', 'reason', 'base_version')}
        saved = client.put('/persona', headers=AUTH, json=change).raise_for_status().json()
        assert saved['profile']['name'] == '严谨搭档'
        assert client.put('/persona', headers=AUTH, json=change).status_code == 409


def test_runtime_service_prepends_persona_to_new_sessions(tmp_path):
    class Adapter:
        async def send(self, messages, tools):
            assert messages[0] == Message('system', '人格：直接、克制')
            return ModelTurn(text='完成', stop_reason='stop')

    runtime = RuntimeStore(Store(tmp_path / 'tickets.sqlite3'))
    service = RuntimeService(runtime, Adapter)
    service.set_persona('人格：直接、克制')

    async def run():
        handle = await service.submit('完成任务')
        assert (await service.wait(handle.task_id)).status == 'completed'
        return runtime.messages(handle.session_id)

    messages = asyncio.run(run())
    assert messages[0] == Message('system', '人格：直接、克制')
    assert messages[1] == Message('user', '完成任务')


def test_persona_scope_resolution_prefers_task_then_project_then_global(tmp_path):
    persona = PersonaStore(Store(tmp_path / 'tickets.sqlite3'))
    global_version = persona.current()['id']
    project = persona.save(PersonaChange(
        profile=PersonaProfile(name='项目人格'), reason='项目约束', base_version=global_version))
    task = persona.save(PersonaChange(
        profile=PersonaProfile(name='任务人格'), reason='任务约束', base_version=project['id']))

    persona.bind('project', 'weekly', project['id'])
    assert persona.resolve([('project', 'weekly')])['profile'].name == '项目人格'
    assert persona.resolve([('project', 'weekly'), ('task', '42')])['profile'].name == '项目人格'

    persona.bind('task', '42', task['id'])
    resolved = persona.resolve([('project', 'weekly'), ('task', '42')])
    assert resolved['profile'].name == '任务人格'
    assert resolved['scope_type'] == 'task'
    assert persona.resolve([('project', 'missing')])['profile'].name == '任务人格'


def test_persona_scope_binding_rejects_unknown_version_and_unbinds(tmp_path):
    persona = PersonaStore(Store(tmp_path / 'tickets.sqlite3'))
    try:
        persona.bind('project', 'weekly', 999)
    except KeyError:
        pass
    else:
        raise AssertionError('unknown persona version must be rejected')
    version = persona.current()['id']
    assert persona.bind('project', 'weekly', version)['version'] == version
    assert persona.unbind('project', 'weekly') is True
    assert persona.unbind('project', 'weekly') is False


def test_runtime_service_uses_project_and_task_persona_binding(tmp_path):
    persona = PersonaStore(Store(tmp_path / 'tickets.sqlite3'))
    base = persona.current()['id']
    project = persona.save(PersonaChange(
        profile=PersonaProfile(name='项目人格'), reason='项目约束', base_version=base))
    task = persona.save(PersonaChange(
        profile=PersonaProfile(name='任务人格'), reason='任务约束', base_version=project['id']))
    persona.bind('project', 'weekly', project['id'])
    persona.bind('task', '1', task['id'])

    class Adapter:
        async def send(self, messages, tools):
            assert messages[0].role == 'system'
            assert '名称：任务人格' in messages[0].content
            return ModelTurn(text='完成', stop_reason='stop')

    runtime = RuntimeStore(Store(tmp_path / 'runtime.sqlite3'))
    service = RuntimeService(runtime, Adapter, persona_store=persona)

    async def run():
        handle = await service.submit('完成任务', project_key='weekly')
        return await service.wait(handle.task_id)

    assert asyncio.run(run()).status == 'completed'
