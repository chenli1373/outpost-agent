import asyncio
import json
import time
from datetime import datetime, timedelta
import pytest
from fastapi.testclient import TestClient
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.persistence.repositories import work_dreams as d
from personal_ai.application.work_dreams import validate, consolidate
from personal_ai.runtime.context import ContextBudget


def manage(r, action='dream_status'):
    key = manage(r)['confirmation'] if action == 'dream_on' else ''
    return d.manage(r, action, 'local', 'local', key)


def test_dream_lifecycle(tmp_path):
    now = datetime.now().astimezone()
    r = ProactiveChatRecords(Store(tmp_path/'db'), clock=lambda: now)
    r.user_activity(content='先讨论出行，预算500。')
    r.complete(r.reserve(source='reply'), '一是火车\n二是飞机：也可以加保险')
    assert not d.next_batch(r)
    manage(r, 'dream_on')
    now += timedelta(seconds=303)
    assert not d.next_batch(r)
    r.store.set_automatic_daily_limit(3)
    job = d.next_batch(r)
    one = {'section':'约束','text':'预算500','id':1}
    d.save(r.store,job,[one])
    assert not d.next_batch(r)
    r.user_activity(content='就选第二个')
    assert not d.next_batch(r)
    now += timedelta(seconds=301)
    job = d.next_batch(r)
    assert [m['id'] for m in job['messages']] == [2,3]
    two = {'section':'已定事项','id':3,'text':'就选第二个','proposal':{'id':2,'text':'二是飞机'}}
    for bad in (['已定事项',1],['已定事项',2,3],['已定事项',2,2]):
        with pytest.raises(ValueError):validate(job,json.dumps({'remove':[],'add':[bad]}))
    facts=validate(job,json.dumps({'remove':[],'add':[['已定事项',3,2]]}))
    assert facts[-1]['proposal']['text']=='二是飞机'
    d.save(r.store, job, facts)
    r.work_action('continue',source=1,last=3)
    assert manage(r)['snapshot']['version']==2
    r.user_activity(content='改为700')
    ctx = str(r.conversation_context(r.messages(),identity='local'))
    assert '历史工作摘要' in ctx and '改为700' in ctx
    assert '历史工作摘要' not in str(r.conversation_context(r.messages(),identity='other'))
    assert manage(r,'dream_undo')['snapshot']['version']==1
    assert not d.next_batch(r)
    r.work_action('correct',number=1,text='预算600')
    assert not manage(r)['snapshot']
    manage(r,'dream_retry')
    job=d.next_batch(r)
    assert '预算500' not in str(job)
    r.user_activity(content='新的要求')
    with pytest.raises(StateConflict): d.save(r.store,job,[one])
    manage(r,'dream_off')
    assert not d.next_batch(r)


def test_scheduler(tmp_path):
    calls=[]
    async def runner(prompt):
        calls.append(prompt)
        if '你在后台整理' in prompt:
            return '{"remove":[],"add":[["目标",2]]}'
        return '收到'
    (tmp_path/'inbox').mkdir()
    app=create_app(tmp_path,tmp_path/'inbox','token',runner=runner,context_budget=ContextBudget(20000,1000),interval=.2)
    with TestClient(app, headers={'Authorization':'Bearer token'}) as c:
        def dream(action='dream_status', **kw):
            return c.post('/daily-chat/dreaming', json=dict(action=action,**kw)).raise_for_status().json()
        c.post('/daily-chat',json={'prompt':'先讨论旅行，去杭州'}).raise_for_status()
        c.put('/model-budget',json={'daily_model_limit':2}).raise_for_status()
        dream('dream_on',confirmation=dream()['confirmation'])
        assert len(calls)==1
        dream('dream_retry')
        for _ in range(40):
            state=dream()
            if state['snapshot']:break
            time.sleep(.1)
        assert state['snapshot'] and state['budget']['used']==1, (state,len(calls))
        assert c.get('/daily-chat/dreaming/history').raise_for_status().json()['current']==state['snapshot']
        assert not dream('dream_off')['snapshot']


@pytest.mark.parametrize('interrupt', ['message','off','switch'])
def test_interrupt_background(tmp_path, interrupt):
    from threading import Event
    dispatched = Event()
    stopped = Event()
    async def runner(prompt):
        if '你在后台整理' in prompt:
            dispatched.set()
            try:
                await asyncio.sleep(15)
            finally:
                stopped.set()
        return '收到'
    (tmp_path/'inbox').mkdir()
    app = create_app(tmp_path, tmp_path/'inbox', 'token', runner=runner,
                     context_budget=ContextBudget(20000,1000), interval=.1)
    with TestClient(app, headers={'Authorization':'Bearer token'}) as client:
        def dream(action='dream_status', **kw):
            return client.post('/daily-chat/dreaming', json=dict(action=action,**kw)).raise_for_status().json()
        client.post('/daily-chat',json={'prompt':'先讨论旅行，去杭州'}).raise_for_status()
        client.put('/model-budget',json={'daily_model_limit':2}).raise_for_status()
        dream('dream_on',confirmation=dream()['confirmation'])
        dream('dream_retry')
        assert dispatched.wait(3)
        start = time.monotonic()
        if interrupt == 'message':
            client.post('/daily-chat',json={'prompt':'改为周三'}).raise_for_status()
        elif interrupt == 'off':
            dream('dream_off')
        else:
            client.put('/daily-chat/session',json={'action':'new'}).raise_for_status()
        assert stopped.wait(2) and time.monotonic() - start < 4
        state = dream()
        assert not state['snapshot'] and state['budget']['used'] == 1
        assert state['enabled'] == (interrupt == 'message')


def test_failed_patch_cannot_replace_progress_or_repeat(tmp_path):
    r = ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论出行，预算500。')
    manage(r,'dream_on')
    r.store.set_automatic_daily_limit(1)
    manage(r,'dream_retry')
    d.save(r.store,d.next_batch(r),[{'section':'约束','id':1,'text':'预算500'}])
    r.user_activity(content='改为周末')
    manage(r,'dream_retry')
    async def invalid(prompt):
        return '{"remove":[1],"add":[["目标",500]]}'
    asyncio.run(consolidate(r, d.next_batch(r), lambda:(invalid,'local','local'),lambda:False, ContextBudget(20000,1000)))
    state = manage(r)
    assert state['queue'][0]['status']=='failed' and state['snapshot']['version']==1
    assert not d.next_batch(r)
    manage(r,'dream_retry')
    assert not d.next_batch(r)
    r.store.set_automatic_daily_limit(2)
    assert d.next_batch(r)


def test_archive_restart_and_delete_source(tmp_path):
    store = Store(tmp_path/'db')
    r = ProactiveChatRecords(store)
    r.user_activity(content='先讨论活动，要求匿名')
    manage(r,'dream_on')
    r.store.set_automatic_daily_limit(3)
    manage(r,'dream_retry')
    r = ProactiveChatRecords(store)
    d.save(store,d.next_batch(r),[{'section':'约束','id':1,'text':'要求匿名'}])
    r.work_action('finish')
    r.user_activity(content='现在讨论春游，周五')
    r.work_action('continue',source=1,last=2)
    r.user_activity(content='继续')
    assert '要求匿名' not in str(r.conversation_context(r.messages(),identity='local'))
    assert '要求匿名' in str(r.work_action('inspect_item',number=1)['snapshot'])
    r.work_action('focus',number=1)
    assert '要求匿名' in str(r.conversation_context(r.messages(),identity='local'))
    r.change_session('open',1)
    r.delete_conversation()
    r.change_session('open',2)
    assert not manage(r)['snapshot']
    with store.session() as db:
        assert db.execute('select count(*) from daily_dream_versions').fetchone()[0]==0


def test_confirm_bound_to_model_and_scope(tmp_path):
    r = ProactiveChatRecords(Store(tmp_path/'db'))
    token = manage(r)['confirmation']
    with pytest.raises(StateConflict):d.manage(r,'dream_on','remote','remote',token)
    r.user_activity(content='先讨论活动，要求匿名')
    with pytest.raises(StateConflict):d.manage(r,'dream_on','local','local',token)
    assert not manage(r)['enabled']


def test_retention_and_edit_invalidate_all_revisions(tmp_path):
    r = ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    manage(r,'dream_on')
    for i in range(5):
        r.user_activity(content=f'先讨论活动，预算{i}')
        manage(r,'dream_retry')
        d.save(r.store,d.next_batch(r),[{'section':'约束','id':i+1,'text':f'预算{i}'}])
    with r.store.session() as db:
        assert db.execute('select count(*) from daily_dream_versions').fetchone()[0]==3
    r.work_action('remove',number=2)
    assert not manage(r)['snapshot']
    with pytest.raises(StateConflict):manage(r,'dream_undo')
    manage(r,'dream_retry')
    assert '预算1' not in str(d.next_batch(r))


def test_pending_selection_keeps_last_proposal_across_handoff(tmp_path):
    r = ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论展览，必须匿名')
    r.complete(r.reserve(source='reply'), '第一种纸质票，第二种电子票')
    manage(r,'dream_on')
    r.store.set_automatic_daily_limit(1)
    manage(r,'dream_retry')
    d.save(r.store,d.next_batch(r),[{'id':1,'section':'约束','text':'必须匿名'}])
    r.user_activity(content='就选第二个')
    r.work_action('continue',source=1,last=3)
    r.user_activity(content='我选了什么？')
    context = str(r.conversation_context(r.messages(),identity='local'))
    assert '第二种电子票' in context and '就选第二个' in context
    r.work_action('remove',number=2)
    context = str(r.conversation_context(r.messages(),identity='local'))
    assert '第二种电子票' not in context and '历史工作摘要' not in context


def test_dream_intents_and_confirmation():
    from personal_ai.interfaces.cli.handoff import handoff_intent, handle_handoff
    calls = []
    def api(path, *, method, body):
        calls.append(body['action'])
        return {'model':'test','confirmation':'abc'}
    handle_handoff(api, handoff_intent('请帮我开启空闲整理。'), display=lambda _: None,
                   choose=None,confirm=lambda _: False)
    assert calls == ['dream_status']
    assert handoff_intent('工作摘要整理好了吗？') == ('dream_status', {})
    assert handoff_intent('上次整理改了什么') == ('dream_history', {})
    assert handoff_intent('我想问一下开启空闲整理会发哪些内容') is None
    assert handoff_intent('不要自动整理工作摘要') == ('dream_off', {})


def test_dream_changes_in_order_and_undo(tmp_path):
    from personal_ai.interfaces.cli.handoff import handle_handoff, handoff_intent
    r = ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    assert d.history(r)['current'] is None
    r.user_activity(content='先讨论活动，预算500，人数10')
    manage(r,'dream_on')
    manage(r,'dream_retry')
    old = [{'section':'约束','id':1,'text':s} for s in ('预算500','人数10')]
    d.save(r.store, d.next_batch(r), old)
    first = d.history(r)
    assert first['previous'] is None and not first['added'] and not first['removed']
    r.user_activity(content='预算700，人数9')
    manage(r,'dream_retry')
    new = [{'section':'约束','id':2,'text':s} for s in ('预算700','人数9')]
    d.save(r.store,d.next_batch(r),new)
    data = d.history(r)
    assert data['added']==new and data['removed']==old
    lines = []
    assert handle_handoff(lambda path:data, handoff_intent('工作摘要有什么变化？'),
                          display=lines.append,choose=None,confirm=None) is None
    assert '查看原文 2' in lines[-1] and '预算500' in str(lines)
    manage(r,'dream_undo')
    assert d.history(r)==first
    r.work_action('correct',number=1,text='预算600')
    assert not d.history(r)['current']


def test_restart_does_not_repeat_claimed_batch(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论活动，预算500。')
    manage(r,'dream_on');manage(r,'dream_retry');r.store.set_automatic_daily_limit(3)
    job=d.next_batch(r)
    with r.store.session() as db:
        db.execute('BEGIN IMMEDIATE');d.claim(db,job,'claimed')
    with pytest.raises(StateConflict),r.store.session() as db:
        d.claim(db,job,'duplicate')
    with pytest.raises(StateConflict):manage(r,'dream_retry')
    r.restart()
    r.user_activity(content='还有一项要求')
    assert manage(r)['queue'][0]['status']=='uncertain' and d.next_batch(r) is None
    manage(r,'dream_retry')
    with pytest.raises(StateConflict):d.save(r.store,dict(job,stamp='claimed'),[],dispatched=True)
    assert d.next_batch(r)


def test_concurrent_claim(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论活动，预算500。')
    manage(r,'dream_on');manage(r,'dream_retry');r.store.set_automatic_daily_limit(3)
    job=d.next_batch(r)
    async def runner(prompt):
        await asyncio.sleep(.1)
        return '{"remove":[],"add":[["约束",2]]}'
    async def run():
        await asyncio.gather(*(consolidate(r,job,lambda:(runner,'local','local'),lambda:False,ContextBudget(20000,1000)) for _ in range(2)))
    asyncio.run(run())
    assert manage(r)['budget']['used']==1 and manage(r)['snapshot']['version']==1


def test_learning_exclusion_survives_handoff_and_requires_explicit_resume(tmp_path):
    store=Store(tmp_path/'db');r=ProactiveChatRecords(store)
    r.user_activity(content='先讨论活动，要求匿名')
    manage(r,'dream_on');manage(r,'dream_retry')
    owner=r.active_session_id()
    r.work_action('continue',source=owner,last=1)
    child=r.active_session_id()
    r.change_session('open',owner)
    assert manage(r,'dream_private')['private']
    r.change_session('open',child)
    assert d.history(r)['current'] is None and not d.next_batch(r)
    assert manage(r)['private'] and manage(r)['source_private']
    with pytest.raises(StateConflict):manage(r,'dream_on')
    with pytest.raises(StateConflict):d.manage(r,'dream_resume','local','local',manage(r)['confirmation'])
    r.change_session('open',owner)
    r.work_action('continue',source=owner,last=1)
    assert manage(r)['private']
    for number in (owner,child):
        r.change_session('open',number)
        state=d.manage(r,'dream_resume','local','local',manage(r)['confirmation'])
        assert not state['private'] and not state['enabled']


def test_dream_wait_message_tracks_quota():
    from personal_ai.interfaces.cli.handoff import _dream_control, handoff_intent
    assert handoff_intent('工作摘要怎么还没整理好？') == ('dream_status', {})
    for used,limit,blocked in [(0,None,True),(1,1,True),(1,2,False)]:
        output=[]
        state=dict(enabled=True,matches=True,budget=dict(used=used,limit=limit),
                   queue=[dict(title='工作',status=s) for s in ('requested','pending','uncertain')])
        _dream_control(lambda *args,**kwargs:state,'dream_status',output.append,None)
        assert sum('无需重复提交' in line for line in output)==(2 if blocked else 0)
        assert any('可能已扣费' in line for line in output)


@pytest.mark.parametrize('indirect', [False, True])
def test_dream_excludes_memory_linked_replies(tmp_path,indirect):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    r.user_activity(content='先讨论活动方案。预算上限为500元。')
    r.complete(r.reserve(source='reply'),'薄荷绿',recall=dict(available=1,selected=1,estimated_tokens=1,
        memory_ids=[] if indirect else [1], diagnostics={'history_memory_ids':[1]} if indirect else {}))
    manage(r,'dream_on');manage(r,'dream_retry')
    job=d.next_batch(r)
    assert '薄荷绿' not in str(job['messages'])
    assert '500元' in str(job['messages'])


def test_old_proposal_removed_before_background_retry(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    r.user_activity(content='先讨论活动方案。预算上限为500元。')
    r.complete(r.reserve(source='reply'),'薄荷绿',recall=dict(available=1,selected=1,estimated_tokens=1,memory_ids=[1]))
    r.user_activity(content='就选第一个')
    manage(r,'dream_on');manage(r,'dream_retry')
    job=d.next_batch(r)
    d.save(r.store,job,[dict(section='已定事项',text='就选第一个',id=3,proposal=dict(id=2,text='薄荷绿'))])
    r.user_activity(content='预算调整为650元。')
    manage(r,'dream_retry')
    retry=d.next_batch(r)
    assert '薄荷绿' not in str(retry['previous'])
    assert '就选第一个' in str(retry['previous'])


def test_delivered_draft_keeps_later_action(tmp_path):
    from personal_ai.application.work_dreams import prompt_for
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    r.work_action('start',text='稿件')
    r.user_activity(content='写一篇随笔')
    base=r.complete(r.reserve(source='reply'),'初稿')
    r.user_activity(content='润色第一版。之后还要找人核对。')
    with r.store.session() as db:
        db.execute('UPDATE proactive_chat_state SET last_message_id=last_message_id+1')
    r.complete(r.reserve(source='reply'),'薄荷绿',draft_base=base,recall=dict(available=1,selected=1,estimated_tokens=1,memory_ids=[1]))
    manage(r,'dream_on');manage(r,'dream_retry')
    job=d.next_batch(r)
    assert '已出稿的请求片段' in prompt_for(job) and '薄荷绿' not in prompt_for(job)
    facts=validate(job,json.dumps(dict(remove=[],add=[['下一步',3],['下一步',4]])))
    assert [f['section'] for f in facts]==['目标','下一步']


def test_dream_sensitive_input_title_and_legacy_snapshot(tmp_path):
    from personal_ai.application.work_dreams import prompt_for
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    r.work_action('start',text='口令：demo-only-title')
    r.user_activity(content='密码：demo-only-message')
    manage(r,'dream_on');manage(r,'dream_retry')
    assert d.next_batch(r) is None
    status=manage(r)
    assert 'demo-only' not in str(status) and status['queue'][0]['status']=='sensitive'
    assert status['budget']['used']==0
    r.user_activity(content='请确认时间。')
    manage(r,'dream_retry');job=d.next_batch(r)
    assert 'demo-only' not in prompt_for(job) and '请确认时间' in prompt_for(job)
    d.save(r.store,job,[dict(section='约束',text='密码：demo-only-old',id=1),
                        dict(section='目标',text='请确认时间',id=2,proposal=dict(id=1,text='口令：demo-only-option'))])
    assert 'demo-only' not in str(d.history(r))
    r.user_activity(content='我决定周三见。');manage(r,'dream_retry')
    assert 'demo-only' not in prompt_for(d.next_batch(r))


def test_skipped_dream_rows_do_not_starve_later_safe_input(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.store.set_automatic_daily_limit(3)
    r.work_action('start',text='预算')
    for i in range(25):r.user_activity(content=f'口令：demo-{i}')
    r.user_activity(content='预算是700元')
    manage(r,'dream_on');manage(r,'dream_retry')
    batch=d.next_batch(r)
    assert [m['text'] for m in batch['messages']]==['预算是700元']
    assert not batch['more']


def test_topic_is_not_a_future_step():
    job=dict(previous=None,title='活动方案',messages=[dict(id=1,role='user',text='先讨论活动方案。下一步讨论活动方案。')])
    patch=json.dumps(dict(remove=[],add=[['下一步',1],['下一步',2]]))
    assert [r['section'] for r in validate(job,patch)]==['目标','下一步']
    job['title']='另一个工作'
    assert validate(job,patch)[0]['section']=='下一步'


def test_background_method_hint_rechecks_before_showing(tmp_path):
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.personalization.memory import Memory
    from personal_ai.runtime import RuntimeStore
    store=Store(tmp_path/'db');r=ProactiveChatRecords(store);runtime=RuntimeStore(store);mem=Memory(store)
    for name in ['甲','乙']:
        r.work_action('start',text=name)
        r.user_activity(content='最有用的是先列清单。')
        task,session=runtime.create_submission(name,'请求',system_messages=lambda _: [],record_input=r.link_input(WorkLink(**r.work_link())),project_directory='/a')
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
    store.set_automatic_daily_limit(3);manage(r,'dream_on');manage(r,'dream_retry')
    job=d.next_batch(r)
    with store.session() as db:
        db.execute('BEGIN IMMEDIATE');d.claim(db,job,'claimed')
    claimed=dict(job,stamp='claimed')
    assert d.pending_methods(store,claimed)
    d.save(store,claimed,[],dispatched=True,suggestions=True)
    assert manage(r)['queue'][0]['status']=='suggestions'
    assert not mem.list()
    r.restart()
    assert manage(r)['queue'][0]['status']=='suggestions'
    mem.accept_method('inbox','/a',r.work_patterns()[0]['revision'],None)
    assert manage(r)['queue'][0]['status']=='done'
    assert not manage(r,'dream_off')['queue']


def test_enable_again_keeps_running_and_undo_paused(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论活动方案，预算500元。');r.store.set_automatic_daily_limit(3)
    assert not manage(r,'dream_on')['unchanged']
    manage(r,'dream_retry');job=d.next_batch(r)
    with r.store.session() as db:
        db.execute('BEGIN IMMEDIATE');d.claim(db,job,'claimed')
    assert manage(r,'dream_on')['queue'][0]['status']=='running'
    d.save(r.store,dict(job,stamp='claimed'),[dict(section='约束',id=1,text='预算500元')],dispatched=True)
    manage(r,'dream_undo')
    result=manage(r,'dream_on')
    assert result['unchanged'] and result['queue'][0]['status']=='paused'
    r.restart()
    assert manage(r,'dream_on')['queue'][0]['status']=='paused'
    assert not d.next_batch(r)


def test_enable_again_does_not_prompt_or_send_change():
    from personal_ai.interfaces.cli.handoff import _dream_control
    calls=[];output=[]
    def request(path,method,body):
        calls.append(body['action'])
        return {'enabled':True,'matches':True}
    _dream_control(request,'dream_on',output.append,None)
    assert calls==['dream_status'] and '已经开启' in output[0]
