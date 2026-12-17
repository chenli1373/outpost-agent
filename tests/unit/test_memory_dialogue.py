from personal_ai.application.memory_dialogue import remember_request


def test_explicit_request_is_stable_and_keeps_user_wording():
    first = remember_request('请记住，以后比较方案时先给结论。')
    second = remember_request('请记住，以后比较方案时先给结论。')
    assert first == second
    assert first['kind'] == 'user'
    assert first['scope'] == 'global'
    assert first['text'] == '以后比较方案时先给结论'


def test_temporary_request_is_not_long_term_memory():
    assert remember_request('这次先简短一点。') is None
    assert remember_request('临时不要用表格。') is None
    assert remember_request('请总结一下这份文件。') is None


def test_project_scope_requires_an_existing_project_key():
    assert remember_request('请记住，只在这个项目里保留原文件。', project_key='/work/demo')['scope'] == '/work/demo'
    assert remember_request('请记住，只在这个项目里保留原文件.')['scope'] is None

import pytest
from personal_ai.application.memory_dialogue import candidates, intent
from personal_ai.interfaces.cli.memory import manage_personal_memory

@pytest.mark.parametrize('text',['请把我的论文改为中文','不要再使用表格','把我的图片改成黑白','请把我的标题改成第一个'])
def test_edits_not_memory(text):
    assert intent(text) is None

@pytest.mark.parametrize('text',['请记住我的密码是测试值','请记住，只在另一个项目里使用短标题','请记住，今天临时叫我小明','请记住这个'])
def test_no_write(text):
    with pytest.raises(ValueError):
        remember_request(text)

def test_cancel_or_missing_never_updates_records():
    rows=[dict(category='user',key='test',value='以后叫我小蓝',id=1,expires_at=None),
          dict(category='user',key='another',value='喜欢桔子',id=2,expires_at=None)]
    def call(path, **kw):
        if 'channel:wechat' in path: return {'items':[]}
        assert path in ('/memories?scope=global&status=confirmed','/memories?scope=global') and not kw
        return {'items':[dict(row,status='confirmed') for row in rows]}
    def choose(title,options,selected):
        assert len(options)==2 and '小蓝' in options[0] and selected==1
        return selected
    for text in ('请把我的称呼改为星河九号','忘掉我的称呼','停用记忆 #99','忘掉关于动物的偏好'):
        assert manage_personal_memory(text,call,choose,print)

def test_grant_cancel_protects_existing_settings():
    def call(path,**kw):
        assert path=='/daily-chat?limit=1' and not kw
        return {'memory_sharing':{'enabled':False,'model':'test'}}
    assert manage_personal_memory('开启记忆共享',call,lambda *a,**kw:None,print)

@pytest.mark.parametrize('text',['查看记忆 #3 的来源','看看个人记忆3来源','查看记忆 ＃ 3 的来源'])
def test_source_spaces(text):
    assert intent(text)==('source','3','')


def test_history_upgrade_and_boundaries(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.interfaces.cli.memory import personal_history_text
    store = Store(tmp_path / 'old.db')
    with store.session() as db:
        db.execute('''CREATE TABLE memories(id INTEGER PRIMARY KEY, key TEXT,value TEXT,scope TEXT,kind TEXT,
                   expires_at INTEGER,status TEXT,source_ticket INTEGER,replaced_id INTEGER)''')
        db.execute("INSERT INTO memories VALUES(5,'a','旧值','global','preference',NULL,'confirmed',NULL,NULL)")
    memory = Memory(store)
    value = MemoryValue(key='a',scope='global',kind='user',text='中间值')
    mid = memory.correct(5,value)
    head = memory.correct(mid,value.model_copy(update={'text':'新值'}))
    memory = Memory(store)
    rows = memory.personal_history(mid)
    assert rows == memory.personal_history(head) == memory.personal_history(5)
    assert [r['origin'] for r in rows] == ['user','correction','correction']
    assert rows[0]['recorded_at'] is None and rows[1]['recorded_at'] > 0
    assert '记录时间未知' in personal_history_text(rows,5,history=True)
    memory.delete(mid)
    assert memory.personal_history(mid) == []
    assert [r['origin'] for r in memory.personal_history(head)] == ['unknown']
    assert len(memory.personal_history(5)) == 1
    with store.session() as db:
        db.execute("UPDATE memories SET scope='private',status='disabled' WHERE id=?",(mid,))
    assert not memory.personal_history(mid)
    assert len(memory.personal_history(head)) == 1
    assert memory.status(scope='global')['total'] == len(memory.list(scope='global')) == 2


def test_history_choice_cancel_and_expiry():
    def call(path):
        if 'channel:wechat' in path: return {'items':[]}
        assert path == '/memories?scope=global'
        return {'items':[dict(id=1,value='以前',category='user',status='disabled',expires_at=None),
                         dict(id=2,value='后来',category='feedback',status='confirmed',expires_at=1)]}
    def choose(title,options,selected):
        assert '已停用' in options[0] and '已过期' in options[1]
        return None
    out=[]
    assert manage_personal_memory('这条记忆哪来的',call,choose,out.append)
    assert out == ['已取消查看。']

@pytest.mark.parametrize('text',['帮我忘掉记忆 #2','删除记忆 ＃ 2','把记忆 #2 删掉','删除第2条记忆'])
def test_removal_intent(text):
    op, target, _ = intent(text)
    assert op == 'delete'
    assert candidates([{'id':2}], target) == [{'id':2}]


def test_stale_removal_and_scope(tmp_path):
    from personal_ai.persistence.database import Store, StateConflict
    from personal_ai.personalization.memory import Memory, MemoryValue
    memory = Memory(Store(tmp_path / 'old.db'))
    v = MemoryValue(key='a',scope='global',kind='feedback',text='原值')
    first = memory.remember(v)
    project = memory.remember(v.model_copy(update={'scope':'other'}))
    with pytest.raises(StateConflict):
        memory.personal_removal(project)
    preview = memory.personal_removal(first)
    second = memory.correct(first,v.model_copy(update={'text':'更正'}))
    with pytest.raises(StateConflict):
        memory.personal_removal(first,confirmation=preview['revision'],all_versions=True)
    assert len(memory.personal_history(second)) == 2
    preview = memory.personal_removal(first)
    assert memory.personal_removal(first,confirmation=preview['revision']) == {'deleted_ids':[first]}
    assert memory.personal_history(second)[0]['value'] == '更正'
    assert memory.active_for('other')[0]['id'] == project


def test_explicit_bounded_memory_gets_expiry_without_treating_one_turn_as_long_term():
    from datetime import datetime
    item = remember_request('请记住，写报告时先给结论，有效到本周末。')
    assert item['text']=='写报告时先给结论'
    assert item['expires_at'] and datetime.fromisoformat(item['expires_at']).tzinfo
    with pytest.raises(ValueError):
        remember_request('请记住，这次先用列表。')


@pytest.mark.parametrize('text', ['请记住，临时用列表。', '请记住，本次先不要联网。'])
def test_bounded_memory_still_rejects_unbounded_temporary_language(text):
    with pytest.raises(ValueError):
        remember_request(text)

@pytest.mark.parametrize('day, expected',[('今天',15),('本周五',19),('本周末',21),('下周一',22),('2026年12月20日',21)])
def test_calendar_end(day,expected):
    from datetime import datetime
    item=remember_request('记住，回答简洁，有效到'+day,now=datetime(2026,12,14))
    assert item['text']=='回答简洁'
    assert datetime.fromisoformat(item['expires_at']).astimezone().replace(tzinfo=None)==datetime(2026,12,expected)

@pytest.mark.parametrize('value',['明天用短句','今天用短句，有效到本周末','最近用短句','用短句，有效到2026年2月30日','用短句，有效到昨晚'])
def test_unclear_timing(value):
    with pytest.raises(ValueError):
        remember_request('记住'+value)


def test_renew_expired(tmp_path):
    from datetime import datetime,timezone
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory,MemoryValue
    m=Memory(Store(tmp_path/'db'))
    old=MemoryValue(key='a',scope='global',kind='user',text='用短句',expires_at=datetime(2020,1,1,tzinfo=timezone.utc))
    n=m.remember(old)
    m.set_sharing('daily-chat','x',True)
    assert m.daily_context('x')==[]
    renewed=m.remember(old.model_copy(update={'expires_at':None}))
    assert [r['id'] for r in m.daily_context('x')]==[renewed]
    assert [r['id'] for r in m.personal_history(n)]==[n,renewed]


def test_channel_scope_is_not_global():
    item = remember_request('请记住，以后只在微信里用分点回答。')
    assert item['scope'] == 'channel:wechat'
    assert item['text'] == '以后用分点回答'
    assert remember_request('请记住，以后用分点回答。')['scope'] == 'global'


def test_channel_context_does_not_enter_desktop(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue
    m=Memory(Store(tmp_path/'db'))
    m.remember(MemoryValue(key='a',text='电脑偏好',scope='global',kind='user'))
    m.remember(MemoryValue(key='b',text='微信偏好',scope='channel:wechat',kind='user'))
    m.set_sharing('daily-chat','model',True)
    assert [r['value'] for r in m.daily_context('model')] == ['电脑偏好']
    binding=dict(active=1,daily_session_id=3,memory_identity='model',memory_mode='channel')
    assert [r['value'] for r in m.shared_context('model',binding,3)]==['微信偏好']
    assert m.shared_context('other',binding,3)==m.shared_context('model',binding,4)==[]
    binding['memory_mode']='combined'
    assert [r['value'] for r in m.shared_context('model',binding,3)]==['电脑偏好','微信偏好']
    assert remember_request('记住我常用微信')['text']=='我常用微信'
    assert remember_request('以后微信里都分点说')['scope']=='channel:wechat'


def test_slots_and_override(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.domain.preference import preference_slot
    assert preference_slot('默认语言是中文') == preference_slot('默认语言是英文') == '默认语言'
    assert preference_slot('写作语言是中文') != preference_slot('默认语言是中文')
    assert preference_slot('如果写作语言是英文') is None
    m=Memory(Store(tmp_path/'db'))
    main=m.remember(MemoryValue(**remember_request('记住以后叫我阿木')))
    other=m.remember(MemoryValue(**remember_request('记住只在微信里叫我北风')))
    assert [r['id'] for r in m.active_for('channel:wechat')]==[other]
    m.disable(other)
    assert [r['id'] for r in m.active_for('channel:wechat')]==[main]

@pytest.mark.parametrize('action',['disable','delete','correct'])
def test_override_fallback_and_invalidations(tmp_path,action):
    from datetime import datetime,timezone,timedelta
    from personal_ai.persistence.database import Store,StateConflict
    from personal_ai.personalization.memory import Memory,MemoryValue
    from personal_ai.domain.preference import override_key
    m=Memory(Store(tmp_path/'db'))
    default=MemoryValue(**remember_request('记住默认语言是中文'))
    main=m.remember(default)
    end=datetime.now(timezone.utc).replace(microsecond=0)+timedelta(days=1)
    override=default.model_copy(update=dict(key=override_key(main),text='默认语言是英文',expires_at=end))
    temp=m.remember(override)
    assert [r['id'] for r in m.active_for('global')]==[temp]
    assert [r['id'] for r in m.active_for('global',end)]==[main]
    if action=='correct':
        m.correct(main,default.model_copy(update={'text':'默认语言是法文'}))
    else:
        getattr(m,action)(main)
    assert not {main,temp} & {r['id'] for r in m.active_for('global')}
    with pytest.raises(StateConflict):m.remember(override)


@pytest.mark.parametrize('reply', [None,'','  ','以后叫我青舟'])
def test_manage_cancel(reply):
    def call(path, **kw):
        assert not kw
        return {'items': [] if 'wechat' in path else [dict(scope='global',category='user',kind='user',key='test',value='以后叫我小蓝',id=1,expires_at=None,status='confirmed')]}
    choices=iter([3,0,0,None])
    assert manage_personal_memory('管理记忆',call,lambda *a,**kw:next(choices),lambda text:None,ask=lambda _:reply)
    assert intent('看看我的记忆')==('list','','')


def test_retained_usage_only(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    from personal_ai.personalization.memory import Memory, MemoryValue
    store=Store(tmp_path/'db'); records=ProactiveChatRecords(store); memory=Memory(store)
    number=memory.remember(MemoryValue(scope='global',kind='user',key='test',text='叫我小蓝'))
    before=memory.personal_removal(number)
    records.user_activity(content='你好')
    records.complete(records.reserve(source='reply'),'你好',recall=dict(available=1,selected=1,memory_ids=[number],estimated_tokens=12))
    assert memory.personal_details(number)[0]['sent']==1
    assert memory.personal_removal(number)==before
    records.delete_conversation()
    assert memory.personal_details(number)[0]['sent']==0


def test_local_archive_excludes_deleted_and_current():
    def call(path):
        if 'wechat' in path:
            return {'items': []}
        return {'items': [dict(id=i, category='user', status=status, expires_at=expiry, value='叫我'+name)
                          for i, (name,status,expiry) in enumerate([
                              ('旧名','disabled',None),('新名','confirmed',None),('临时名','confirmed',1),
                              ('已删','deleted',None),('草稿','candidate',None)],1)]}
    for query, expected in [('以前叫我什么？', ['旧名','临时名']),('查看过期的偏好',['临时名']),('哪些偏好已经停用了？',['旧名'])]:
        out=[]
        assert manage_personal_memory(query,call,None,out.append)
        assert [name for name in ['旧名','新名','临时名','已删','草稿'] if name in ''.join(out)]==expected


def test_stop_recent_requires_selection():
    calls=[]
    def call(path, **kw):
        calls.append((path,kw))
        return {'items':[dict(id=13,text='简短回答'),dict(id=20,text='叫我小明')]}
    for selection in [None,2,1]:
        calls.clear()
        assert manage_personal_memory('以后不要这样了',call,lambda *a,**kw:selection,lambda msg:None)
        assert calls[1:]==([('/memories/20/disable',{'method':'POST'})] if selection==1 else [])
    assert intent('以后不要这样处理我发的文件了') is None


def test_compare_versions_with_temporary_override():
    from personal_ai.domain.preference import override_key
    rows=[dict(category='user',status='confirmed',id=1,key='default',value='文件格式是PDF',expires_at=None),
          dict(category='user',status='confirmed',id=2,key=override_key(1),value='文件格式是DOCX',expires_at=2000000000),
          dict(category='user',status='disabled',id=3,key='old',value='文件格式是TXT',expires_at=None)]
    out=[]
    assert manage_personal_memory('我的文件格式以前是什么，现在呢？',lambda path:{'items':rows if 'global' in path else []},None,out.append)
    assert 'DOCX' in out[1] and 'PDF' in out[3] and 'TXT' in out[5]

@pytest.mark.parametrize('prompt', ['重复上一句，只输出原文','请把你刚才的回答再说一遍','你刚才说了什么？','复述一下上一条回复'])
def test_local_repetition(prompt):
    seen = []
    def history(path):
        assert path == '/daily-chat?limit=1'
        return {'messages':[{'role':'assistant','content':'第一行\n第二行\x1b'}]}
    assert manage_personal_memory(prompt, history, None, seen.append)
    assert seen == ['第一行\n第二行']

@pytest.mark.parametrize('prompt', ['不要重复上一句','把上一句翻译成英文','我说的上一句是什么','你刚才说了什么，解释一下'])
def test_no_accidental_history(prompt):
    assert intent(prompt) is None


def test_ambiguous_preferences_and_review_intents():
    assert intent('我之前说错了，把那个偏好改掉。')==('edit','','')
    assert intent('以后只在这个项目里这样做。')==('project_rule','','')
    assert intent('别再使用关于这件事的记忆。')==('forget','','')
    assert intent('看看最近整理出了哪些新的记忆候选。')==('suggestions','','')
    assert intent('帮我查看待确认的记忆建议')==('suggestions','','')
    assert intent('忘掉关于称呼的偏好')==('delete','称呼','')
    assert intent('我说错了，把那个文件改掉') is None
    assert intent('以后只在这个项目里这样做吗') is None


def test_suggestions_recheck_source_and_filter_project(tmp_path):
    from personal_ai.persistence.database import Store, StateConflict
    from personal_ai.personalization.memory import Memory, MemoryValue
    store=Store(tmp_path/'db');mem=Memory(store)
    ticket=store.ingest('x','hash','demo','v1');store.change(ticket,'observed','accepted')
    value=MemoryValue(key='a',scope='global',text='叫我小晴',kind='user')
    first=mem.propose(value,ticket)
    second=mem.propose(value.model_copy(update={'scope':'another'}),ticket)
    assert [r['id'] for r in mem.suggestions('global')]==[first]
    mem.confirm(second)
    with store.session() as db:db.execute("update tickets set status='failed' where id=?",(ticket,))
    assert not mem.suggestions('global') and not mem.active_for('another')
    with pytest.raises(StateConflict):mem.confirm(first)


def test_review_cancel_and_project_scope():
    shown=[];calls=[]
    def call(path,**kw):
        calls.append((path,kw))
        return {'items':[dict(id=4,label='全局',value='短句',expires_at=None,source_ticket=2)]}
    def cancel(*args,**kwargs):return kwargs['selected']
    assert manage_personal_memory('查看记忆建议',call,cancel,shown.append)
    assert calls==[('/daily-chat/memories/suggestions',{})]
    assert manage_personal_memory('以后只在这个项目里这样做',call,cancel,shown.append)
    assert '当前没有打开项目' in shown[-1]


def test_suggestion_endpoint_only_returns_current_project(tmp_path):
    from fastapi.testclient import TestClient
    from hashlib import sha256
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.persistence.database import Store
    inbox=tmp_path/'inbox';inbox.mkdir()
    with TestClient(create_app(tmp_path,inbox,'test-token'),headers={'Authorization':'Bearer test-token'}) as client:
        store=Store(tmp_path/'tickets.sqlite3');mem=Memory(store)
        ticket=store.ingest('x','hash','demo','v1');store.change(ticket,'observed','accepted')
        for name in ('one','two'):
            scope=mem.project_scope(inbox,sha256(name.encode()).hexdigest())
            mem.propose(MemoryValue(scope=scope,key='style',text=name,kind='user'),ticket)
        endpoint='/daily-chat/memories/suggestions'
        assert client.get(endpoint).json()=={'items':[]}
        response=client.get(endpoint,params={'project_key':'one'})
        assert [x['value'] for x in response.json()['items']]==['one']
        assert str(inbox) not in response.text
        client.post('/memories/1/confirm').raise_for_status()
        rejected=client.post('/memories/1/dismiss')
        assert rejected.status_code==409 and '没有修改记忆' in rejected.text
        client.post('/memories/2/dismiss').raise_for_status()
        assert client.post('/memories/2/confirm').status_code==409
        with store.session() as db:
            assert [r[0] for r in db.execute('select status from memories order by id')]==['confirmed','disabled']


def test_project_preference_choices_only_target_current_project():
    calls=[];shown=[]
    def call(path,**kwargs):
        calls.append((path,kwargs))
        if kwargs:return {}
        return {'items':[dict(id=n,status=status,value='先核对',origin='已验收工作',available=False,expires_at=None)
                         for n,status in ((1,'disabled'),(2,'confirmed'))]}
    for query in ('这个项目记住了什么？','查看项目记忆','看看这个项目的偏好'):
        assert manage_personal_memory(query,call,None,shown.append,'/demo')
        assert '依据或适用条件有变化' in str(shown) and '已停用' in str(shown)
    assert manage_personal_memory('停用项目偏好 #1',call,None,shown.append,'/demo')
    assert manage_personal_memory('停用项目偏好',call,lambda *a,**kw:None,shown.append,'/demo')
    assert not any(k for _,k in calls)
    assert manage_personal_memory('停用项目偏好',call,lambda *a,**kw:0,shown.append,'/demo')
    assert calls[-1]==('/memories/2/disable',{'method':'POST'})


def test_old_suggestion_choice_is_not_a_disable_command():
    from urllib.error import HTTPError
    shown=[]; picks=iter([0,1])
    def call(path, **kw):
        if not kw:
            return {'items':[dict(id=4,label='全局',value='短句',expires_at=None,source_ticket=2)]}
        assert path=='/memories/4/dismiss'
        raise HTTPError(path,409,'conflict',{},None)
    assert manage_personal_memory('查看记忆建议',call,lambda *a,**kw:next(picks),shown.append)
    assert '没有修改记忆' in shown[-1]


def test_project_suggestion_pages_and_source_isolation(tmp_path):
    from fastapi.testclient import TestClient
    from hashlib import sha256
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.persistence.database import Store
    research, weekly = tmp_path/'research', tmp_path/'weekly'
    research.mkdir(); weekly.mkdir()
    with TestClient(create_app(tmp_path, research, 'test', weekly_inbox=weekly), headers={'Authorization':'Bearer test'}) as client:
        store = Store(tmp_path/'tickets.sqlite3')
        mem = Memory(store)
        project = sha256(b'demo').hexdigest()
        scope = mem.project_scope(weekly, project)
        def propose(where, n):
            t = store.ingest(str(weekly/f'{n}.md'), str(n), '材料', 'v')
            store.change(t, 'observed', 'accepted')
            return mem.propose(MemoryValue(scope=where,key=f'k{n}',text=f'偏好{n}',kind='feedback'), t)
        ids = [propose(scope,n) for n in range(22)]
        for n,other in enumerate(('global','channel:wechat',mem.project_scope(research,project),mem.project_scope(weekly,'other')),30):
            propose(other,n)
        route = '/daily-chat/memories/suggestions'
        params = dict(source='weekly',project_key='demo')
        def count():
            return client.get('/skills/learning-status?project_key=demo').json()['memory_suggestions']
        assert count()==23
        first = client.get(route,params=params).json()
        assert [r['id'] for r in first['items']]==ids[::-1][:20]
        assert 'methods' not in first
        client.post(f'/memories/{ids[-1]}/dismiss').raise_for_status()
        second = client.get(route,params=dict(params,before=first['next_before'])).json()
        assert [r['id'] for r in second['items']]==ids[1::-1] and 'next_before' not in second
        assert count()==22
        assert [r['value'] for r in client.get(route,params=dict(params,source='research')).json()['items']]==['偏好32']
        steps=iter(['下一页','上一页','下一页','偏好0','确认记住'])
        def choose(title,choices,**kwargs):
            step=next(steps)
            return next(i for i,v in enumerate(choices) if step in v)
        def call(path,method='GET'):
            response=client.request(method,path).raise_for_status()
            return response.json() if response.content else None
        assert manage_personal_memory('看看这个项目的周报记忆建议',call,choose,print,'demo')
        assert count()==21 and [v['id'] for v in mem.active_for(scope)]==[ids[0]]
        assert manage_personal_memory('看看这个项目的周报记忆建议',None,None,print)
        assert intent('查看常规任务记忆建议')==('suggestions','research','')
        assert not intent('查看周报记忆建议并全部确认')
        research_id = client.get(route,params=dict(params,source='research')).json()['items'][0]['id']
        client.post(f'/memories/{research_id}/confirm').raise_for_status()
        shown=[]
        assert manage_personal_memory('查看项目记忆',call,None,shown.append,'demo')
        assert any('周报任务' in line and '偏好0' in line for line in shown)
        assert any('常规任务' in line and '偏好32' in line for line in shown)
        steps=iter(['周报任务'])
        assert manage_personal_memory('停用项目偏好',call,choose,shown.append,'demo')
        assert not mem.active_for(scope)
        assert [r['id'] for r in call('/daily-chat/memories/project?project_key=demo')['items']]==[research_id]
        assert [r['id'] for r in mem.active_for(mem.project_scope(research,project))]==[research_id]


def test_review_project_classification(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.persistence.database import Store
    from personal_ai.runtime import RuntimeService, RuntimeStore
    from urllib.error import HTTPError
    inbox, weekly = tmp_path/'inbox', tmp_path/'weekly'
    inbox.mkdir(); weekly.mkdir()
    store=Store(tmp_path/'tickets.sqlite3'); rt=RuntimeStore(store)
    task, session=rt.create_submission('分类', '私有输入', project_key='甲',system_messages=lambda _: ())
    rt.complete_reply(task,session,'私有成果',turn_detail={})
    rt.propose_workflow(task,inbox,'research')
    digest=rt.task(task)['project_digest']
    app=create_app(tmp_path,inbox,'token',weekly_inbox=weekly,runtime_service=RuntimeService(rt, lambda: None))
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        def call(path,method='GET',body=None):
            response=client.request(method,path,json=body)
            if response.is_error:raise HTTPError(path,response.status_code,'conflict',{},None)
            return response.json()
        shown=[]
        assert not intent('查看项目分类并直接确认')
        assert manage_personal_memory('查看项目分类',None,None,shown.append)
        assert manage_personal_memory('看看这个项目的分类建议',call,None,shown.append,'乙')
        assert '没有待确认' in shown[-1]
        assert client.put(f'/runtime/tasks/{task}/classification?project_key=乙',json={'workflow':'research'}).status_code==409
        assert manage_personal_memory('这个项目学到了什么',call,None,shown.append,'甲')
        assert '尚未生效' in str(shown) and '私有' not in str(shown)
        def cancel(title, choices, **kwargs):
            assert choices[kwargs['selected']]=='暂不决定'
            return kwargs['selected']
        assert manage_personal_memory('这个项目属于哪一类？',call,cancel,shown.append,'甲')
        assert rt.proposed_workflow(digest) is None
        def disable(title,choices,**kwargs):
            store.set_skill_observation_policy(weekly,project_digest=digest,observe_enabled=False)
            return choices.index('周报任务')
        assert manage_personal_memory('确认项目分类',call,disable,shown.append,'甲')
        assert '本次没有保存' in shown[-1] and rt.proposed_workflow(digest) is None
        assert call('/skills/learning-status?project_key=甲')['classification']['options']==['research']
        store.set_skill_observation_policy(weekly,project_digest=digest,observe_enabled=True)
        assert manage_personal_memory('查看项目分类',call,lambda t,c,**k:c.index('周报任务'),shown.append,'甲')
        assert rt.proposed_workflow(digest)=='weekly'
        assert manage_personal_memory('查看项目分类',call,None,shown.append,'甲')
        assert '默认分类为“周报任务”' in shown[-1]
        snapshot=call('/skills/learning-status?project_key=甲')
        assert manage_personal_memory('这个项目分类选错了',call,lambda t,c,**k:k['selected'],shown.append,'甲')
        assert rt.proposed_workflow(digest)=='weekly'
        assert manage_personal_memory('撤销当前项目的默认分类',call,lambda *a,**k:0,shown.append,'甲')
        assert rt.proposed_workflow(digest) is None and rt.task(task)['skill_scope']=='weekly'
        assert client.post('/runtime/project-workflow/reset?project_key=甲',json={'expected':'weekly','revision':snapshot['workflow_revision']}).status_code==409
        assert not intent('撤销项目分类并删除以前的资料')
        assert manage_personal_memory('取消项目分类',call,None,shown.append,'甲')
        assert '无需撤销' in shown[-1]


def test_retry_classification_menu_guard(tmp_path):
    from fastapi.testclient import TestClient
    from hashlib import sha256
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.persistence.database import Store
    from personal_ai.runtime import RuntimeService, RuntimeStore
    from urllib.error import HTTPError
    inbox=tmp_path/'inbox';inbox.mkdir()
    store=Store(tmp_path/'tickets.sqlite3');rt=RuntimeStore(store)
    digest=sha256('甲'.encode()).hexdigest()
    store.set_auto(inbox,True,daily_limit=3)
    store.set_skill_observation_policy(inbox,project_digest=digest,extract_enabled=True)
    task,session=rt.create_submission('分类','合成问题',project_key='甲',system_messages=lambda _: ())
    rt.complete_reply(task,session,'合成成果',turn_detail={})
    assert rt.claim_classification([inbox])==(task,inbox)
    rt.event(task,None,'runtime_classification_stopped',{'error_code':'invalid_model_output','automatic':True})
    prompts=[]
    async def runner(prompt):
        prompts.append(prompt)
        return '错误' if len(prompts)==1 else '{"workflow":"research"}'
    app=create_app(tmp_path,inbox,'token',runner,runtime_service=RuntimeService(rt,lambda:None))
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        def call(path,method='GET',body=None):
            response=client.request(method,path,json=body)
            if response.is_error:raise HTTPError(path,response.status_code,'conflict',{},None)
            return response.json()
        shown=[]
        assert manage_personal_memory('重试项目分类',call,lambda t,c,**kw:kw['selected'],shown.append,'甲')
        assert not prompts and '取消' in shown[-1]
        old=call('/skills/learning-status?project_key=甲')['classification_retry']
        route='/runtime/project-workflow/retry?project_key='
        body={'allow_model_review':True,'revision':old['revision']}
        assert client.post(route+'乙',json=body).status_code==409
        def changed(*a,**k):
            for b in (False,True):store.set_skill_observation_policy(inbox,project_digest=digest,extract_enabled=b)
            return 0
        assert manage_personal_memory('项目分类失败了，再试一次',call,changed,shown.append,'甲')
        assert not prompts and '变化' in shown[-1]
        body['revision']=call('/skills/learning-status?project_key=甲')['classification_retry']['revision']
        assert manage_personal_memory('再试一次项目分类',call,lambda *a,**k:0,shown.append,'甲')
        assert len(prompts)==1 and '没有得到' in shown[-1]
        assert client.post(route+'甲',json=body).status_code==409
        assert manage_personal_memory('重试项目分类',call,lambda *a,**k:0,shown.append,'甲')
        assert len(prompts)==2 and '还没有生效' in shown[-1]
        assert manage_personal_memory('重试项目分类',call,None,shown.append,'甲')
        assert len(prompts)==2 and rt.proposed_workflow(digest) is None


def test_retry_never_guesses_between_project_sources(tmp_path):
    from fastapi.testclient import TestClient
    from hashlib import sha256
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.persistence.database import Store
    from personal_ai.runtime import RuntimeService, RuntimeStore
    inbox,weekly=tmp_path/'inbox',tmp_path/'weekly'
    inbox.mkdir();weekly.mkdir()
    store=Store(tmp_path/'tickets.sqlite3');rt=RuntimeStore(store)
    digest=sha256('甲'.encode()).hexdigest()
    store.configure_inbox(weekly,"weekly")
    for path in (weekly,inbox):
        store.set_auto(path,True,daily_limit=3)
        store.set_skill_observation_policy(path,project_digest=digest,extract_enabled=True)
    task,session=rt.create_submission('分类','合成问题',project_key='甲',system_messages=lambda _: ())
    rt.complete_reply(task,session,'合成成果',turn_detail={})
    assert rt.claim_classification([weekly])==(task,weekly)
    def stop(**extra):
        rt.event(task,None,'runtime_classification_stopped',dict(error_code='invalid_model_output',automatic=True,**extra))
    stop()
    async def runner(prompt):
        return '{"workflow":"weekly"}'
    app=create_app(tmp_path,inbox,'token',runner,weekly_inbox=weekly,runtime_service=RuntimeService(rt,lambda:None))
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        def preview():
            return client.get('/skills/learning-status?project_key=甲').raise_for_status().json()
        assert 'classification_retry' not in preview()
        stop(source='weekly')
        retry=preview()['classification_retry']
        assert retry['source']=='weekly'
        store.set_skill_observation_policy(weekly,project_digest=digest,extract_enabled=False)
        assert 'classification_retry' not in preview()
        assert client.post('/runtime/project-workflow/retry?project_key=甲',json=dict(allow_model_review=True,revision=retry['revision'])).status_code==409
        with store.session() as db:
            assert db.execute('select count(*) from model_calls').fetchone()[0]==0
