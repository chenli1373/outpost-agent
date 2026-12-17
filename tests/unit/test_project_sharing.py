import pytest
from personal_ai.application.project_memory import ProjectMemory
from personal_ai.persistence.database import StateConflict,Store
from personal_ai.personalization.memory import Memory
from personal_ai.application.memory_dialogue import intent


def test_scope_and_revision(tmp_path):
    store=Store(tmp_path/'db'); memory=Memory(store); policy=ProjectMemory(memory).sharing_policy
    args=('A','project','model','configuration')
    with pytest.raises(StateConflict):policy(*args, enabled=True,expected=policy(*args)['revision'])
    store.set_auto('A',True,'model');store.set_auto('B',True,'model')
    before=policy(*args)
    grant=policy(*args,enabled=True,expected=before['revision'])
    assert grant==policy(*args) and grant['enabled']
    for i,other in enumerate(('B','other','another','newconfig')):
        changed=list(args); changed[i]=other
        assert not policy(*changed)['enabled']
        with pytest.raises(StateConflict):policy(*changed, enabled=True,expected=before['revision'])
    off=policy(*args,enabled=False,expected=grant['revision'])
    again=policy(*args,enabled=True,expected=off['revision'])
    with pytest.raises(StateConflict):policy(*args,enabled=False,expected=grant['revision'])
    assert again==policy(*args)
    store.set_auto('A',False,'model');store.set_auto('A',True,'model')
    assert not policy(*args)['enabled']
    memory.set_sharing('A','model',True)
    assert not policy(*args)['enabled']
    assert policy('A','other','model','configuration')['enabled']
    policy(*args,enabled=True,expected=policy(*args)['revision'])
    memory.set_sharing('A','model',False)
    assert not policy(*args)['enabled']


def test_intent():
    assert intent('开启项目记忆共享')==('project_sharing','on','')
    assert intent('关闭项目偏好共享')==('project_sharing','off','')
    assert intent('为什么这个项目没用我的偏好？')==('project_sharing','status','')
    assert intent('开启项目记忆共享并发送给同事') is None


@pytest.mark.parametrize('change',['paused','other_model','limit','revoked','invalid','missing_consent','ok'])
def test_first_setup_is_atomic(tmp_path, change):
    store=Store(tmp_path/'db'); store.configure_inbox('A','research')
    policy=ProjectMemory(Memory(store)).sharing_policy
    def read(**kw):return policy('A','project','model','cfg',setup=True,**kw)
    before=read()
    assert before['setup']['limit'] is None
    if change=='paused':store.pause('A')
    if change=='other_model':store.set_auto('A',True,'other')
    if change=='limit':store.set_automatic_daily_limit(12)
    if change=='revoked':
        store.set_auto('A',True,'model');store.set_auto('A',False,'model')
    args=dict(enabled=True,expected=before['revision'],consent=change!='missing_consent',daily_limit=0 if change=='invalid' else 5)
    if change=='ok':
        assert read(**args)==read()
        assert read()['enabled'] and store.auto_enabled('A','model') and not store.intake_enabled('A','model')
        assert store.automatic_usage()['limit']==5
    else:
        with pytest.raises(StateConflict):read(**args)
        assert not read()['enabled'] and not store.auto_enabled('A','model')
        assert store.automatic_usage()['limit']==(12 if change=='limit' else None)
        if change=='other_model':assert store.auto_enabled('A','other')
        if change=='paused':assert store.is_paused('A')
        if change=='limit':
            assert read(enabled=True,expected=read()['revision'],consent=True)['enabled']
            assert store.automatic_usage()['limit']==12
