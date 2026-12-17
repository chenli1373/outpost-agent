import pytest
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.personalization.memory import Memory, MemoryValue
from personal_ai.skills.registry import SkillVersions

@pytest.mark.parametrize('invalid', ['ticket', 'method', 'expiry', 'disabled'])
def test_invalid_source_blocks_skill_and_rollback(tmp_path, invalid):
    store=Store(tmp_path/'tickets.sqlite3')
    memory=Memory(store)
    versions=SkillVersions(store)
    scope=str(tmp_path)
    source=memory.remember(MemoryValue(key='note',text='先说明结论',scope=scope,kind='user'))
    with store.session() as db:
        db.execute("INSERT INTO skill_versions(id,markdown,scope,published_by_evaluation) VALUES ('v-test','示例',?,1)",(scope,))
        db.execute("INSERT INTO skill_memory_dependencies VALUES ('v-test',?)",(source,))
    versions.rollback(scope,'v-test')
    assert versions.current(scope)=='v-test' and memory.active_for(scope)
    if invalid=='ticket':
        store.ingest(str(tmp_path/'ticket.md'),'data','任务','v-test')
    with store.session() as db:
        change={'ticket':'source_ticket=1','method':"key='work_method_invalid'",'expiry':'expires_at=1','disabled':"status='disabled'"}[invalid]
        db.execute('UPDATE memories SET '+change+' WHERE id=?',(source,))
    assert not memory.active_for(scope)
    assert versions.current(scope)!='v-test'
    with pytest.raises(StateConflict):versions.rollback(scope,'v-test')
