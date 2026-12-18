from fastapi.testclient import TestClient
from personal_ai.interfaces.http.api import create_app
from personal_ai.application.memory_dialogue import intent


def test_profile(tmp_path):
    async def runner(prompt):
        raise AssertionError('no model calls')
    inbox=tmp_path/'inbox';inbox.mkdir()
    route='/daily-chat/memories/profile'
    with TestClient(create_app(tmp_path,inbox,'token',runner=runner),headers={'Authorization':'Bearer token'}) as client:
        for key,scope,text in [('a','global','喜欢滑冰'),('b','channel:wechat','回答用短句'),('c','other','私有')]:
            client.post('/memories',json=dict(key=key,scope=scope,text=text,kind='user')).raise_for_status()
        assert [x['group'] for x in client.get(route).json()['items']]==['兴趣与喜好','沟通习惯']
        assert not client.get(route+'?view=model').json()['items']
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        assert [x['text'] for x in client.get(route+'?view=model').json()['items']]==['喜欢滑冰']
        updated=client.put('/memories/1',json=dict(key='a',scope='global',kind='user',text='喜欢游泳')).raise_for_status().json()['id']
        assert [x['text'] for x in client.get(route+'?view=model').json()['items']]==['喜欢游泳']
        client.post(f'/memories/{updated}/disable').raise_for_status()
        assert not client.get(route+'?view=model').json()['items']
        client.post('/memories/1/delete').raise_for_status()
        assert '滑冰' not in client.get(route).text
    assert intent('你现在对我有哪些了解？')==('profile','local','')
    assert intent('当前模型能看到什么？')==('profile','model','')
    assert intent('微信可以读取哪些记忆？')==('profile','wechat','')


def test_memory_check(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue
    memory = Memory(Store(tmp_path/'db'))
    for key,scope,text in [('a','global','叫我青舟'),('b','global','叫我青舟'),('c','global','叫我白云'),('d','channel:wechat','叫我蓝田'),('e','project','叫我星空')]:
        memory.remember(MemoryValue(key=key,text=text,scope=scope,kind='user'))
    report=memory.personal_check()
    assert report['checked']==4 and [i['ids'] for i in report['items']]==[[2,1],[3,1]]
    assert '青舟' not in str(report)
    memory.disable(2)
    with memory.store.session() as db:db.execute('update memories set expires_at=1 where id=3')
    assert [i['kind'] for i in memory.personal_check()['items']]==['已过期']
    assert intent('我的记忆有没有冲突？')==('check','','')
    assert not intent('怎么检查我的记忆？')


def test_learning_summary(tmp_path):
    inbox=tmp_path/'inbox';inbox.mkdir()
    route='/skills/learning-status'
    with TestClient(create_app(tmp_path,inbox,'token'),headers={'Authorization':'Bearer token'}) as client:
        assert client.get(route).status_code==422
        assert client.get(route,params={'project_key':'甲'}).raise_for_status().json()['sources']==[dict(name='常规任务',total=0,accepted=0,batches=[],observe=True,extract=False,publish=False)]
    assert intent('这个项目学到了什么？')==('learning','','')
    assert not intent('这个项目学到了什么，发给同事')


def test_learning_counts_by_project(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.runtime import RuntimeStore
    inbox=tmp_path/'inbox';inbox.mkdir()
    store=Store(tmp_path/'tickets.sqlite3');runtime=RuntimeStore(store)
    for i,project in enumerate(('甲','甲','乙','乙','乙')):
        text=f'合成资料{i}'
        task,session=runtime.create_submission(text,text,system_messages=lambda _: (),skill_scope='weekly', project_key=project, observation_scope=str(inbox))
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})['id']
        if i!=0:runtime.accept_artifact(task,artifact)
        runtime.record_observation_review(task,artifact,inbox,'pass',model='test')
    with TestClient(create_app(tmp_path,inbox,'token'),headers={'Authorization':'Bearer token'}) as client:
        def status(project):
            return client.get('/skills/learning-status',params={'project_key':project}).raise_for_status().json()['sources'][0]
        one,two=status('甲'),status('乙')
        assert one['total']==2 and one['accepted']==1 and not one['batches']
        assert two['total']==3 and two['accepted']==3 and two['batches'][0]['status']=='awaiting_evaluation'
        assert one['closest']==dict(unique=2,accepted=1,repeats=0)
        assert two['closest']==dict(unique=3,accepted=3,repeats=0)
        assert not status('丙')['total']
        for review in (True,False):
            task,session=runtime.create_submission('合成资料0','合成资料0',system_messages=lambda _: (),skill_scope='weekly', project_key='甲', observation_scope=str(inbox))
            artifact=runtime.complete_reply(task,session,'成果',turn_detail={})['id']
            if review:runtime.record_observation_review(task,artifact,inbox,'pass',model='test')
        assert status('甲')['closest']==dict(unique=2,accepted=1,repeats=1)
        assert status('甲')['unreviewed']==1
        assert not status('甲')['batches']
    assert intent('这个项目离生成技能还差什么？')==('learning','','')
    assert not intent('生成技能还差什么，帮我发布')


def test_local_check_receipt_is_private_and_refreshed(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization import maintenance
    from personal_ai.personalization.memory import Memory, MemoryValue
    inbox=tmp_path/'inbox';inbox.mkdir()
    with TestClient(create_app(tmp_path,inbox,'token'),headers={'Authorization':'Bearer token'}) as client:
        m=Memory(Store(tmp_path/'tickets.sqlite3'))
        for key in ['one','two']:
            m.remember(MemoryValue(key=key,text='重复内容',scope='global',kind='user'))
        assert maintenance.inspect(m,automatic=True)['checked']==2
        assert maintenance.inspect(m,automatic=True) is None
        profile='/daily-chat/memories/profile'
        receipt=client.get(profile).json()['last_check']
        assert set(receipt)=={'day','issues'} and receipt['issues']==1
        assert 'last_check' not in client.get(profile+'?view=model').json()
        m.disable(2)
        assert not client.get('/daily-chat/memories/check').json()['items']
        assert client.get(profile).json()['last_check']['issues']==0


def test_scoped_subjects_dont_leak_into_other_people_or_domains():
    from personal_ai.personalization.chat_recall import select_memories
    from personal_ai.personalization.profile import profile_items
    rows = [dict(id=i, key=f'natural_{i}', scope='global', value=text, kind='user',
                 source_batch=None, source_ticket=None, replaced_id=None, expires_at=None)
            for i, text in enumerate(('给小周写信时语气要正式', '我对摄影是新手，回答请简短'), 1)]
    assert [r['subject'] for r in profile_items(rows)] == ['小周', '摄影']
    assert not select_memories(rows, '帮我给小陈写信')
    assert not select_memories(rows, '', proactive=True)
    assert select_memories(rows, '帮我给小周写信')[0]['id'] == 1
    assert select_memories(rows, '我想学摄影')[0]['id'] == 2
