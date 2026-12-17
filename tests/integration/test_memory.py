from datetime import datetime, timedelta, timezone

import pytest

from personal_ai.personalization.memory import Memory, MemoryValue
from personal_ai.persistence.database import StateConflict, Store


def test_candidates_expiry_scope_and_correction(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    ticket = store.ingest(str(tmp_path / 'a.md'), 'a', 'source text', 'technical-research-v1')
    global_value = MemoryValue(key='format', text='Short', scope='global', kind='preference')
    with pytest.raises(StateConflict, match='explicit feedback'):
        memory.propose(global_value, ticket)
    store.change(ticket, 'observed', 'accepted', feedback='Prefer short briefs')
    global_id = memory.propose(global_value, ticket)
    assert memory.active_for('alpha') == []
    memory.confirm(global_id)

    now = datetime.now(timezone.utc)
    project_value = MemoryValue(key='format', text='Detailed', scope='alpha', kind='temporary_constraint',
                                expires_at=now + timedelta(days=1))
    project_id = memory.propose(project_value, ticket)
    memory.confirm(project_id)
    assert [item['value'] for item in memory.active_for('alpha', now)] == ['Detailed']
    assert [item['value'] for item in memory.active_for('beta', now)] == ['Short']
    assert [item['value'] for item in memory.active_for('alpha', now + timedelta(days=2))] == ['Short']

    with pytest.raises(StateConflict, match='confirmed value exists'):
        memory.confirm(memory.propose(global_value.model_copy(update={'text': 'Conflicting'}), ticket))
    corrected = memory.correct(global_id, global_value.model_copy(update={'text': 'One page'}))
    assert memory.active_for('beta')[0]['id'] == corrected
    assert memory.active_for('beta')[0]['replaced_id'] == global_id
    memory.disable(corrected)
    assert memory.active_for('beta') == []


@pytest.mark.parametrize('kind', ['user', 'feedback', 'project', 'reference'])
def test_four_memory_categories_are_persisted(tmp_path, kind):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    number = memory.remember(MemoryValue(key='example', text='已确认的内容', scope='alpha', kind=kind))
    assert memory.active_for('alpha')[0]['kind'] == kind
    assert memory.list()[0]['id'] == number


@pytest.mark.parametrize('old,new', [('preference', 'user'), ('project_fact', 'project'),
                                    ('temporary_constraint', 'project')])
def test_legacy_input_writes_canonical_category_and_preserves_expiry(tmp_path, old, new):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    expiry = datetime.now(timezone.utc) + timedelta(days=1)
    memory.remember(MemoryValue(key='example', text='兼容旧客户端', scope='alpha', kind=old, expires_at=expiry))
    row, = memory.list()
    assert row['kind'] == new
    assert row['expires_at'] == int(expiry.timestamp())


def test_existing_rows_are_not_rewritten_when_memory_store_reopens(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    with store.session() as db:
        db.execute("INSERT INTO memories(key,value,scope,kind,status) VALUES ('tone','旧偏好','alpha','preference','confirmed')")
    Memory(store)
    row, = memory.active_for('alpha')
    assert row['kind'] == 'preference'
    assert memory.list()[0]['category'] == 'user'
    with store.session() as db:
        assert db.execute('SELECT kind FROM memories').fetchone()[0] == 'preference'


def test_legacy_temporary_constraint_still_requires_expiry(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    with pytest.raises(StateConflict, match='expiry'):
        memory.remember(MemoryValue(key='temp', text='临时限制', scope='alpha', kind='temporary_constraint'))


def test_experience_agent_uses_four_categories_without_confirming_candidates(tmp_path):
    import asyncio
    import json

    from personal_ai.agents.experience import learn
    from personal_ai.knowledge.wiki import Wiki

    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    ticket_id = store.ingest(str(tmp_path / 'a.md'), 'source', '公开材料', 'technical-research-v1')
    store.change(ticket_id, 'observed', 'returned', feedback='之后的周报摘要都使用列表')
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return json.dumps({'one_off': [], 'task_methods': [], 'memories': [
            {'key': 'summary', 'text': '摘要使用列表', 'kind': 'feedback'},
        ]})

    result = asyncio.run(learn(runner, memory, Wiki(tmp_path / 'wiki', tmp_path),
                               store.get(ticket_id), scope='alpha'))
    assert '允许的 kind：user、feedback、project、reference' in prompts[0]
    assert result['candidate_ids']
    row, = memory.list()
    assert row['kind'] == 'feedback'
    assert row['status'] == 'candidate'
    assert row['scope'] == 'alpha'
    assert row['source_ticket'] == ticket_id
    assert memory.active_for('alpha') == []
    memory.confirm(row['id'])
    assert memory.active_for('alpha')[0]['kind'] == 'feedback'


def test_memory_search_and_status_are_filtered_and_explainable(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    user = memory.remember(MemoryValue(key='format', text='周报摘要使用列表', scope='alpha', kind='user'))
    project = memory.remember(MemoryValue(key='stack', text='项目使用 Python', scope='alpha', kind='project'))
    disabled = memory.remember(MemoryValue(key='old', text='周报旧格式', scope='alpha', kind='user'))
    memory.disable(disabled)
    rows = memory.search('请把周报摘要用列表展示', scope='alpha', status='confirmed')
    assert [row['id'] for row in rows] == [user]
    assert rows[0]['category'] == 'user'
    assert rows[0]['match_terms']
    assert memory.search('Python', kind='project', scope='alpha')[0]['id'] == project
    status = memory.status(scope='alpha')
    assert status['by_status'] == {'candidate': 0, 'confirmed': 2, 'disabled': 1, 'deleted': 0}
    assert status['by_category']['user'] == 2
    assert status['by_category']['project'] == 1


def test_management_search_keeps_history_and_canonical_legacy_categories(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    expired = memory.remember(MemoryValue(
        key='old', text='周报摘要列表', scope='alpha', kind='user',
        expires_at=datetime.now(timezone.utc) - timedelta(days=1)))
    with store.session() as db:
        legacy = db.execute("""INSERT INTO memories(key,value,scope,kind,status)
            VALUES ('legacy','周报摘要列表','alpha','preference','disabled')""").lastrowid
    assert {row['id'] for row in memory.search(kind='user', scope='alpha')} == {expired, legacy}
    assert {row['id'] for row in memory.search(kind='preference', scope='alpha')} == {expired, legacy}
    assert memory.active_for('alpha') == []
    assert memory.status(scope='alpha')['total'] == 2
    assert memory.search('使用 进行 需要 可以 如何', scope='alpha') == []
    assert memory.search('   ', scope='alpha')
    assert memory.search(scope='beta') == []


def test_management_search_ranks_more_matching_terms_first(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    partial = memory.remember(MemoryValue(key='partial', text='周报', scope='alpha', kind='reference'))
    full = memory.remember(MemoryValue(key='full', text='周报 摘要 列表', scope='alpha', kind='feedback'))
    rows = memory.search('周报 摘要 列表', scope='alpha')
    assert [row['id'] for row in rows] == [full, partial]
    assert len(rows[0]['match_terms']) > len(rows[1]['match_terms'])


def test_memories_http_filters_history_and_requires_authentication(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token')) as client:
        assert client.get('/memories').status_code == 401
        client.headers['Authorization'] = 'Bearer test-token'
        created = client.post('/memories', json={
            'key': 'summary', 'text': '周报摘要列表', 'kind': 'feedback', 'scope': 'global',
            'expires_at': (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        }).raise_for_status().json()['id']
        response = client.get('/memories', params={
            'q': '周报 摘要', 'scope': 'global', 'kind': 'feedback', 'status': 'confirmed',
        }).raise_for_status().json()
        assert response['items'][0]['id'] == created
        assert response['items'][0]['source'] == 'user'
        assert response['items'][0]['match_terms']
        assert response['status']['total'] == 1
        assert client.get('/memories', params={'scope': str(inbox)}).json()['items'] == []
        assert client.get('/memories', params={'q': '如何'}).json()['items'] == []
        assert client.get('/memories', params={'kind': 'invalid'}).status_code == 422
        assert client.get('/memories', params={'status': 'invalid'}).status_code == 422


def test_memory_query_resolves_current_project_and_frozen_task_scope(tmp_path):
    from hashlib import sha256
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    digest = sha256('项目甲'.encode()).hexdigest()
    task_scope = str(inbox) + ':project:' + digest
    records = {7: {'observation_scope': str(inbox), 'project_digest': digest, 'preference_ids': '[1]'}}
    service = SimpleNamespace(runtime=SimpleNamespace(task=lambda number: records[number]))
    app = create_app(tmp_path, inbox, 'test-token', runtime_service=service)
    memory = Memory(Store(tmp_path / 'tickets.sqlite3'))
    selected = memory.remember(MemoryValue(key='chosen', text='项目甲偏好', scope=task_scope, kind='feedback'))
    memory.remember(MemoryValue(key='other', text='其他项目', scope='elsewhere', kind='feedback'))
    with TestClient(app) as client:
        assert client.get('/memories', params={'task_id': 7}).status_code == 401
        client.headers['Authorization'] = 'Bearer test-token'
        for params in ({'task_id': 7}, {'current_scope': True, 'project_key': '项目甲'}):
            result = client.get('/memories', params=params).raise_for_status().json()
            assert result['scope'] == task_scope
            assert [row['id'] for row in result['items']] == [selected]
            assert result['status']['total'] == 1
        task_result = client.get('/memories', params={'task_id': 7}).json()
        assert task_result['task_memory_ids'] == [1]
        assert task_result['diagnostics']['frozen_ids'] == [1]
        assert task_result['diagnostics']['filtered'][0]['reason'] in {'当前模型未获共享授权', '当前来源模型未获执行授权'}
        assert client.get('/memories', params={'current_scope': True}).json()['scope'] == str(inbox)
        assert client.get('/memories', params={'scope': 'global', 'task_id': 7}).status_code == 422
        assert client.get('/memories', params={'task_id': 7, 'project_key': 'other'}).status_code == 422
        assert client.get('/memories', params={'task_id': 0}).status_code == 422
        assert client.get('/memories', params={'task_id': 8}).status_code == 404


def test_task_memory_diagnostics_distinguish_current_state_from_frozen_history(tmp_path):
    import json
    from hashlib import sha256
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    digest = sha256('项目甲'.encode()).hexdigest()
    scope = Memory.project_scope(str(inbox), digest)
    task = {'observation_scope': str(inbox), 'project_digest': digest,
            'preference_ids': '[]', 'memory_chars_used': 48, 'memory_token_estimate': 12,
            'context_chars_used': 500, 'context_chars_limit': 24000}
    service = SimpleNamespace(runtime=SimpleNamespace(task=lambda _: task))
    with TestClient(create_app(tmp_path, inbox, 'test-token', runtime_service=service),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        store = Store(tmp_path / 'tickets.sqlite3')
        memory = Memory(store)
        values = {}
        for key, kind, expiry, target in [
            ('valid', 'feedback', None, scope),
            ('disabled', 'user', None, scope),
            ('expired', 'feedback', datetime.now(timezone.utc) - timedelta(days=1), scope),
            ('reference', 'reference', None, scope),
            ('late', 'feedback', None, scope),
            ('candidate', 'feedback', None, scope),
            ('global', 'feedback', None, 'global'),
            ('other', 'feedback', None, 'other-project'),
        ]:
            values[key] = memory.remember(MemoryValue(key=key, text='不应回显到诊断的正文',
                                                     kind=kind, scope=target, expires_at=expiry))
        memory.disable(values['disabled'])
        with store.session() as db:
            db.execute("UPDATE memories SET status='candidate' WHERE id=?", (values['candidate'],))
        task['preference_ids'] = json.dumps([values[key] for key in
                                             ('valid', 'disabled', 'expired', 'reference', 'candidate')])
        frozen = task['preference_ids']
        store.set_auto(inbox, True, 'test', daily_limit=10)
        memory.set_sharing(inbox, 'test', True)

        def diagnostics(**filters):
            return client.get('/memories', params={'task_id': 1, **filters}).raise_for_status().json()['diagnostics']

        result = diagnostics(q='无匹配', status='disabled')
        assert result['currently_eligible_ids'] == [values['valid'], values['reference']]
        reasons = {item['id']: item['reason'] for item in result['filtered']}
        assert reasons[values['disabled']] == '状态不是已确认'
        assert reasons[values['candidate']] == '状态不是已确认'
        assert reasons[values['expired']] == '已过期'
        assert values['reference'] in result['currently_eligible_ids']
        assert reasons[values['late']] == '不在任务启动快照中'
        assert reasons[values['global']] == '不属于当前任务项目偏好范围'
        assert values['other'] not in reasons
        assert result['memory_tokens'] == 12 and result['memory_token_status'] == 'estimated'
        assert result['memory_chars_used'] == 48
        assert result['context_chars_used'] == 500 and result['context_chars_limit'] == 24000
        assert '不应回显到诊断的正文' not in json.dumps(result, ensure_ascii=False)
        memory.set_sharing(inbox, 'test', False)
        revoked = diagnostics()
        assert not revoked['currently_eligible_ids']
        assert {item['id']: item['reason'] for item in revoked['filtered']}[values['valid']] == '当前模型未获共享授权'
        memory.set_sharing(inbox, 'test', True)
        store.set_auto(inbox, False, 'test')
        assert {item['id']: item['reason'] for item in diagnostics()['filtered']}[values['valid']] == '当前来源模型未获执行授权'
        assert task['preference_ids'] == frozen
        assert store.automatic_usage()['used'] == 0


def test_memory_delete_modes_keep_auditable_history_and_require_explicit_purge(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app

    inbox = tmp_path / 'inbox'; inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token'),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        first = client.post('/memories', json={'key': 'one', 'text': '保留历史', 'scope': 'global', 'kind': 'user'}).json()['id']
        assert client.post(f'/memories/{first}/delete').json() == {'id': first, 'status': 'deleted', 'mode': 'logical'}
        assert client.get('/memories', params={'scope': 'global'}).json()['status']['by_status']['deleted'] == 1
        assert client.get('/memories', params={'scope': 'global'}).json()['items'] == []
        deleted_item = client.get('/memories', params={'scope': 'global', 'status': 'deleted'}).json()['items'][0]
        assert deleted_item['id'] == first
        assert deleted_item['value'] == '[已逻辑删除]'
        assert client.request('DELETE', f'/memories/{first}', json={'confirmation': f'DELETE MEMORY {first}'}).status_code == 200
        assert client.get('/memories', params={'scope': 'global'}).json()['items'] == []
        second = client.post('/memories', json={'key': 'two', 'text': '再次保留', 'scope': 'global', 'kind': 'user'}).json()['id']
        assert second > first
        assert client.request('DELETE', f'/memories/{first}', json={'confirmation': f'DELETE MEMORY {first}'}).status_code == 404
        assert client.request('DELETE', f'/memories/{second}', json={'confirmation': 'wrong'}).status_code == 409
        assert client.request('DELETE', f'/memories/{second}', json={'confirmation': f'DELETE MEMORY {second}'}).json()['deleted'] is True
        from personal_ai.persistence.database import Store
        with Store(tmp_path / 'tickets.sqlite3').session() as db:
            assert db.execute('SELECT COUNT(*) FROM memory_deletion_audit').fetchone()[0] == 2


def test_logical_delete_of_distinct_proposals_from_one_ticket_after_index_upgrade(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    # Recreate the legacy index to exercise reopening an existing database.
    with store.session() as db:
        db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS ticket_memory_candidate
            ON memories(source_ticket, scope, key, value) WHERE source_ticket IS NOT NULL AND replaced_id IS NULL''')
    ticket = store.ingest(str(tmp_path / 'a.md'), 'a', '原始材料', 'technical-research-v1')
    store.change(ticket, 'observed', 'accepted', feedback='调整报告格式')
    value = MemoryValue(key='format', text='使用表格', scope='global', kind='feedback')
    first = memory.propose(value, ticket)
    second = memory.propose(value.model_copy(update={'text': '使用列表'}), ticket)
    assert first != second
    memory.delete(first)
    memory = Memory(store)
    memory.delete(second)
    assert memory.active_for('global') == []
    assert [(item['id'], item['value']) for item in memory.search(status='deleted')] == [
        (first, '[已逻辑删除]'), (second, '[已逻辑删除]'),
    ]
    new = memory.propose(value, ticket)
    assert new > second
    assert memory.propose(value, ticket) == new


pytestmark = pytest.mark.usefixtures("legacy_personal_skills")


def test_task_diagnostics_skip_other_projects_and_recheck_evidence(tmp_path,monkeypatch):
    from personal_ai.application.project_memory import ProjectMemory
    store=Store(tmp_path/'db');mem=Memory(store);ctx=ProjectMemory(mem)
    store.set_auto('test',True);mem.set_sharing('test','test',True)
    ticket=store.ingest('x','hash','demo','v1');store.change(ticket,'observed','accepted')
    scope=mem.project_scope('test','here')
    first=mem.propose(MemoryValue(key='tone',text='示例',kind='feedback',scope=scope),ticket);mem.confirm(first)
    mem.remember(MemoryValue(key='tone',text='其他项目',kind='user',scope='other'))
    monkeypatch.setattr(mem,'list',lambda:pytest.fail('must not enumerate unrelated memories'))
    task=dict(observation_scope='test',project_digest='here',preference_ids=f'[{first}]')
    assert ctx.diagnostics(task,'test','test')['currently_eligible_ids']==[first]
    with store.session() as db:db.execute("update tickets set status='failed' where id=?",(ticket,))
    report=ctx.diagnostics(task,'test','test')
    assert not report['currently_eligible_ids'] and not ctx.context('test','here','test')
    assert report['filtered']==[{'id':first,'reason':'来源或适用条件已变化，暂不使用'}]
    assert '示例' not in str(report)
