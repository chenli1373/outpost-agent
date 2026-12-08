import pytest

from personal_ai.personalization.memory import Memory, MemoryValue
from personal_ai.persistence.database import StateConflict, Store


@pytest.mark.parametrize('key,text', [
    ('provider', 'DEEPSEEK_API_KEY=private-provider-value'),
    ('provider', '请使用API_KEY=private-provider-value'),
    ('provider', '配置DEEPSEEK_API_KEY=private-provider-value'),
    ('provider', '鉴权Bearer private-provider-value'),
    ('provider', '请使用ＡＰＩ＿ＫＥＹ＝private-provider-value'),
    ('provider', 'API Key: private-provider-value'),
    ('provider', 'Authorization: Bearer private-provider-value'),
    ('provider', 'Cookie: session=private-session-value'),
    ('login', '密码：不要存这个值'),
    ('login', 'password = private-login-value'),
    ('provider', 'sk-' + 'example-private-key-value' * 2),
    ('provider', '-----BEGIN OPENSSH PRIVATE KEY-----\nprivate-data'),
    ('api_key', 'private-provider-value'),
    ('deepseek_api_key', 'private-provider-value'),
])
def test_memory_write_rejects_credentials_without_echoing_them(tmp_path, key, text):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    with pytest.raises(StateConflict) as caught:
        memory.remember(MemoryValue(key=key, text=text, kind='reference', scope='alpha'))
    assert text not in str(caught.value)
    assert memory.list() == []


def test_sensitive_correction_does_not_disable_current_memory(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    value = MemoryValue(key='format', text='摘要使用列表', kind='user', scope='alpha')
    number = memory.remember(value)
    with pytest.raises(StateConflict):
        memory.correct(number, value.model_copy(update={'text': 'password=private-login-value'}))
    row, = memory.active_for('alpha')
    assert row['id'] == number
    assert row['value'] == '摘要使用列表'


def test_confirm_rechecks_old_candidate_credentials(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    with store.session() as db:
        number = db.execute("""INSERT INTO memories(key,value,scope,kind,status)
            VALUES ('provider','API_KEY=private-old-value','alpha','reference','candidate')""").lastrowid
    with pytest.raises(StateConflict):
        memory.confirm(number)
    assert memory.active_for('alpha') == []
    assert memory.list()[0]['status'] == 'candidate'


@pytest.mark.parametrize('text', [
    'API_KEY 在 .env 中配置，不将真实值写入文档',
    '通过 Authorization 头鉴权，凭据留在本地配置中',
    '每月轮换密钥，周报不展示任何密码',
    '请用中文写摘要，输出四个列表项',
])
def test_memory_privacy_allows_conventions_and_credential_locations(tmp_path, text):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    number = memory.remember(MemoryValue(key='convention', text=text, kind='reference', scope='alpha'))
    assert memory.active_for('alpha')[0]['id'] == number


def test_memory_http_rejection_does_not_return_secret_or_create_record(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    with TestClient(create_app(tmp_path, inbox, 'test-token'),
                    headers={'Authorization': 'Bearer test-token'}) as client:
        response = client.post('/memories', json={
            'key': 'provider', 'text': 'API_KEY=private-provider-value',
            'scope': str(inbox), 'kind': 'reference',
        })
        assert response.status_code == 409
        assert 'memory_sensitive_content' in response.text
        assert 'private-provider-value' not in response.text
        assert client.get('/memories').json()['items'] == []


def test_memory_physical_purge_rejects_missing_confirmation_and_dependencies(tmp_path):
    store = Store(tmp_path / 'tickets.db')
    memory = Memory(store)
    number = memory.remember(MemoryValue(key='tone', text='中文', kind='user', scope='global'))
    with pytest.raises(StateConflict, match='DELETE MEMORY'):
        memory.purge(number, 'no')
    assert memory.list()[0]['status'] == 'confirmed'
    result = memory.purge(number, f'DELETE MEMORY {number}')
    assert result['deleted'] is True
    assert result['impact']['external_model_data'] == '无法收回已经发送给外部模型的数据'
    assert result['impact']['backups'] == '不清理既有备份副本'
    assert memory.list() == []
    with store.session() as db:
        audit = dict(db.execute('SELECT * FROM memory_deletion_audit').fetchone())
    assert audit['memory_id'] == number
    assert '中文' not in str(audit) and 'tone' not in str(audit) and 'global' not in str(audit)
    remaining = memory.remember(MemoryValue(key='dep', text='不能直接删', kind='user', scope='global'))
    assert remaining > number
    with store.session() as db:
        db.execute('''CREATE TABLE skill_memory_dependencies(version TEXT, memory INTEGER)''')
        db.execute('INSERT INTO skill_memory_dependencies VALUES (?,?)', ('skill-v1', remaining))
    with pytest.raises(StateConflict, match='Skill 依赖'):
        memory.purge(remaining, f'DELETE MEMORY {remaining}')


def test_logical_deletion_hides_recall_and_replacement_history_blocks_purge(tmp_path):
    memory = Memory(Store(tmp_path / 'tickets.db'))
    value = MemoryValue(key='tone', text='中文', kind='user', scope='global')
    old = memory.remember(value)
    current = memory.correct(old, value.model_copy(update={'text': '简短中文'}))
    memory.delete(current)
    assert memory.active_for('alpha') == []
    assert [row['id'] for row in memory.search()] == [old]
    deleted = memory.search(status='deleted')[0]
    assert deleted['id'] == current
    assert deleted['value'] == '[已逻辑删除]'
    assert memory.status()['by_status']['deleted'] == 1
    with pytest.raises(StateConflict, match='替代历史'):
        memory.purge(old, f'DELETE MEMORY {old}')
    assert len(memory.list()) == 2
    with memory.store.session() as db:
        assert db.execute('SELECT COUNT(*) FROM memory_deletion_audit').fetchone()[0] == 0
