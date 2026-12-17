from fastapi.testclient import TestClient
import pytest
from personal_ai.interfaces.http.api import create_app
from personal_ai.persistence.database import Store, StateConflict
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.runtime.context import ContextBudget
from personal_ai.interfaces.cli.handoff import handoff_intent


def test_handoff(tmp_path):
    calls=[]
    async def runner(prompt):
        calls.append(prompt)
        return '收到'
    def client():
        app=create_app(tmp_path, tmp_path/'inbox','token',runner=runner,context_budget=ContextBudget(20000,1000),interval=60,project_archive_root=tmp_path/'outputs')
        return TestClient(app, headers={'Authorization':'Bearer token'})
    (tmp_path/'inbox').mkdir()
    def talk(text):
        return c.post('/daily-chat',json={'prompt':text}).raise_for_status().json()
    def hand(action, **kw):
        return c.post('/daily-chat/work',json=dict(action=action,**kw)).raise_for_status().json()
    with client() as c:
        talk('要求：编号 A001，周二提交')
        active=c.get('/daily-chat/work-options').json()['current']
        hand('continue',source=active['id'],last=active['last'])
        assert not c.get('/daily-chat').json()['messages']
        hand('correct', number=1,text='编号 B002，周四提交')
        assert 'A001' in hand('original',number=1)['original']
        talk('之前怎么说的？')
        assert 'B002' in calls[-1] and 'A001' not in calls[-1]
    with client() as c:
        talk('接着说')
        assert 'B002' in calls[-1]
        hand('remove',number=1)
        talk('编号是什么')
        assert 'B002' not in calls[-1]
        c.put('/daily-chat/session',json={'action':'new'}).raise_for_status()
        talk('新话题')
        assert 'B002' not in calls[-1] and '接着说' not in calls[-1]


def test_history_limits_and_delete(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='必须保留 K108')
    source=r.active_session_id()
    for i in range(90):r.user_activity(content=str(i))
    history=r.messages(limit=64)
    assert 'K108' in str(r.conversation_context(history)[1])
    new=r.work_action('continue',source=source,last=history[-1]['id'])['session']
    r.user_activity(content='next')
    r.change_session('open',source);r.user_activity(content='later')
    with pytest.raises(StateConflict):r.work_action('continue',source=source,last=history[-1]['id'])
    r.change_session('open',new)
    assert 'later' not in str(r.work_action('show'))
    r.change_session('open',source);r.change_session('delete');r.change_session('open',new)
    assert 'K108' not in str(r.work_action('show'))


def test_intents():
    assert handoff_intent('换个新会话继续')[0]=='current'
    assert handoff_intent('继续上一个会话的工作')[0]=='previous'
    assert not handoff_intent('怎么实现换个新会话继续')


def test_live_receipt(tmp_path):
    from personal_ai.runtime import RuntimeStore
    from personal_ai.application.project_work import ProjectWork
    store=Store(tmp_path/'db');r=ProactiveChatRecords(store);runtime=RuntimeStore(store)
    task,_=runtime.create_submission('验收','项目进度',system_messages=lambda _:[], project_directory=str(tmp_path))
    reply=r.complete(r.reserve(source='reply'),'转交',work_route=True)
    ProjectWork(runtime,tmp_path).detach(task,r,reply_id=reply)
    r.work_action('continue',source=r.active_session_id(),last=reply)
    with store.session() as db:
        db.execute("UPDATE runtime_tasks SET status='completed' WHERE id=?",(task,))
    assert 'completed' in str(r.work_action('show'))
    with store.session() as db:
        db.execute("UPDATE runtime_tasks SET session_deleted_at='2026' WHERE id=?",(task,))
    assert 'completed' not in str(r.work_action('show'))


def test_unrelated_sessions(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='甲')
    one=r.active_session_id()
    r.change_session('new');r.user_activity(content='乙')
    r.user_activity(content='丙',proactive_session=True,create_proactive_session=True)
    assert r.work_options()['others'][0]['id']==one
    assert len(r.work_options()['others'])==1
    with pytest.raises(StateConflict):
        r.work_action('continue',source=r.proactive_session()['id'],last=3)
    r.work_action('continue',source=one,last=1)
    r.user_activity(content='丁')
    assert len(r.messages())==1
    assert [i['text'] for i in r.work_action('show')['items']]==['甲','丁']
    r.work_action('clear')
    assert [i['text'] for i in r.work_action('show')['items']]==['丁']


def test_find_and_correct(tmp_path):
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 10, 22, tzinfo=timezone.utc)
    r=ProactiveChatRecords(Store(tmp_path/'db'),clock=lambda:now)
    r.user_activity(content='术语表 P901')
    r.user_activity(content='另外一个话题')
    assert len(r.work_action('show',text='P901')['items'])==1
    assert not r.work_action('show',text='未找到')['items']
    r.work_action('correct',number=1,text='术语表 P902')
    r.change_session('new');now += timedelta(days=1)
    assert len(r.work_options('昨天的术语表')['others'])==1
    assert not r.work_options('今天')['others']
    r.work_action('continue',source=1,last=2)
    assert 'P901' not in str(r.work_action('show'))
    assert 'P902' in str(r.work_action('show'))


def test_item_scope(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    def context():return str(r.conversation_context(r.messages(limit=64)))
    def act(prompt):
        action,params=handoff_intent(prompt)
        return r.work_action(action,**params)
    r.user_activity(content='先讨论采购，预算 A712。')
    r.complete(r.reserve(source='reply'),'已完成，历史暗号 BLUE')
    assert '采购' in str(act('查看工作清单'))
    act('这个先放一下，等到货')
    r.user_activity(content='现在讨论出行，预算 B824。')
    assert '等到货' in context() and 'BLUE' not in context() and 'A712' not in context()
    act('这个做完了');act('切回采购')
    r.user_activity(content='继续')
    assert '出行' not in context() and 'B824' not in context() and 'BLUE' in context()
    assert 'B824' in str(act('查看归档出行')) and 'B824' not in context()
    act('引用记录 3');assert 'B824' in context()
    new=r.work_action('continue',source=1,last=4)['session']
    r=ProactiveChatRecords(Store(tmp_path/'db'));r.user_activity(content='继续')
    assert 'B824' in context()
    act('取消引用记录 3');assert 'B824' not in context()
    act('重新打开出行');r.user_activity(content='继续')
    assert 'B824' in context() and 'BLUE' not in context()
    r.change_session('open',1);assert '出行' in str(act('查看归档'))
    r.change_session('delete');r.change_session('open',new)
    assert not act('查看工作清单')['works'] and 'BLUE' not in context()


def test_accepted_standalone(tmp_path):
    from personal_ai.runtime import RuntimeStore
    from personal_ai.application.project_work import ProjectWork
    store=Store(tmp_path/'db');r=ProactiveChatRecords(store);runtime=RuntimeStore(store)
    r.user_activity(content='独立任务：整理清单。')
    task,session=runtime.create_submission('清单','清单',system_messages=lambda _:[], project_directory=str(tmp_path))
    reply=r.complete(r.reserve(source='reply'),'转交',work_route=True)
    ProjectWork(runtime,tmp_path).detach(task,r,reply_id=reply)
    artifact=runtime.complete_reply(task,session,'清单已整理',turn_detail={})['id']
    assert not r.work_action('archives')['works']
    runtime.accept_artifact(task,artifact)
    assert r.work_action('archives')['works'][0]['title']=='整理清单'
    r.work_action('undo_finish')
    assert r.work_action('overview')['works'][0]['state']=='当前'


def test_archived_context_and_ambiguity(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.work_action('start',text='活动甲')
    r.user_activity(content='要求：SECRET_A')
    r.work_action('start',text='活动乙')
    with pytest.raises(StateConflict):r.work_action('finish',text='活动')
    r.work_action('cancel_item',text='活动甲')
    for i in range(70):r.user_activity(content=f'材料 {i}')
    r.user_activity(content='要求是什么')
    ctx=str(r.conversation_context(r.messages(limit=64)))
    assert 'SECRET_A' not in ctx and '活动甲' not in ctx and '活动乙' in ctx
    r.work_action('review')
    assert r.work_action('overview')['works'][0]['state']=='等待验收'
    assert not handoff_intent('这个任务完成了吗？')
    assert not handoff_intent('第三章已经做完了')
    assert not handoff_intent('继续处理这份文件')


def test_reference_prompt_and_export(tmp_path):
    calls=[]
    async def runner(prompt):
        calls.append(prompt)
        return '收到'
    (tmp_path/'inbox').mkdir()
    app=create_app(tmp_path,tmp_path/'inbox','token',runner=runner,context_budget=ContextBudget(20000,1000),interval=60,project_archive_root=tmp_path/'outputs')
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        def talk(prompt):client.post('/daily-chat',json={'prompt':prompt}).raise_for_status()
        def manage(action,**kw):return client.post('/daily-chat/work',json=dict(action=action,**kw)).raise_for_status().json()
        manage('start',text='已结束活动');talk('展板宽137厘米');talk('代号 NIGHT')
        manage('finish');manage('start',text='场地设计');manage('reference',number=1)
        talk('参考资料有什么？')
        from pathlib import Path
        for content in (calls[-1],Path(manage('export')['path']).read_text()):
            assert '场地设计' in content and '137' in content
            assert 'NIGHT' not in content and '已结束活动' not in content


def test_compound_switch(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论答辩PPT，代号 T918。')
    r.user_activity(content='现在讨论论文，代号 P310。')
    raw='论文今天就先这样吧，明天再改。对了，上次那个答辩的 PPT，你帮我看看还有什么地方需要补充。'
    assert handoff_intent(raw) is None
    r.user_activity(content=raw)
    now,other=r.work_action('overview')['works']
    assert now['title']=='答辩PPT' and other['state']=='搁置' and other['note']=='明天再改'
    recent,prior=r.conversation_context(r.messages())
    assert recent[-1]['content'].startswith('上次那个') and 'T918' in str(recent) and 'P310' not in str(recent)
    assert r.work_action('original',number=3)['original']==raw
    r.user_activity(content='这个做完了，切回论文，告诉我原代号。')
    assert r.work_action('archives')['works'][0]['title']=='答辩PPT'
    r.work_action('continue',source=1,last=4)
    r.user_activity(content='继续')
    context=str(r.conversation_context(r.messages()))
    assert 'P310' in context and 'T918' not in context and '这个做完了' not in context
    r.user_activity(content='上次那个答辩的PPT还要再改一下')
    assert not r.work_action('archives')['works']
    assert 'T918' in str(r.conversation_context(r.messages()))
    assert '明天再改' not in str(r.work_action('export'))


def test_switch_atomic_and_lifecycle(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    for topic in ('春季预算','秋季预算','展览'):
        r.work_action('start', text=topic)
    before=r.work_action('overview')
    for text in ('这个先放一下，切回预算，报一下金额。','这个做完了，切回不存在的工作，接着说。','展览完成了，回到展览，继续。'):
        with pytest.raises(StateConflict):r.user_activity(content=text)
        assert before==r.work_action('overview') and not r.messages()
    for text in ('如果这个做完了，切回秋季预算，行吗？','第三章完成了','这个做完了吗？','这个还没完成，继续吧'):
        r.user_activity(content=text)
        assert before==r.work_action('overview')
    def manage(text):
        action,params=handoff_intent(text)
        return r.work_action(action,**params)
    manage('这个先放一下，切回春季预算')
    assert r.work_action('overview')['works'][0]['title']=='春季预算'
    manage('这个等我验收，切回秋季预算')
    assert r.work_action('overview')['works'][1]['state']=='等待验收'
    r.user_activity(content='这项工作完成了，现在讨论旅行，先计划交通。')
    assert r.work_action('overview')['works'][0]['title']=='旅行'
    assert r.work_action('archives')['works'][0]['title']=='秋季预算'
    assert '秋季预算' not in str(r.conversation_context(r.messages()))
    assert handoff_intent('这个先放一下，今天先把汇报做完') is None


def test_compound_user_request_and_notice(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论展览，代号 EX172')
    raw='这个先放一下，帮我整理旅行清单，只讨论不执行。'
    assert handoff_intent(raw) is None
    changes=r.user_activity(content=raw)
    assert [(c['title'],c['state']) for c in changes]==[('展览','搁置'),('旅行清单','当前')]
    assert '只讨论不执行' in str(r.conversation_context(r.messages()))
    assert not r.user_activity(content='也带上雨伞')
    assert not r.user_activity(content='继续旅行清单')


def test_work_summary_scoped_and_correctable(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论夏令营。目标是安排两天活动，预算3200元，交通预算600元，必须匿名，已确定采用大巴。')
    r.complete(r.reserve(source='reply'),'决定采用火车。预算6800元。已完成采购。')
    r.user_activity(content='场地还没确认。待解决：午餐。下一步确认场地。')
    r.user_activity(content='场地已确认，预算要改成4000元吗？预算调整为3600元。')
    assert handoff_intent('看看工作摘要')==('summary', {})
    facts=r.work_action('summary')['summary']
    assert all(t in str(facts) for t in ('两天活动','3600','交通预算600元','必须匿名','大巴','场地已确认','午餐'))
    assert all(t not in str(facts) for t in ('3200','火车','6800','采购','4000','还没确认','下一步'))
    r.user_activity(content='下一步核对名单。')
    for i in range(70):r.user_activity(content=f'补充 {i}')
    ctx=str(r.conversation_context(r.messages(limit=64))[1])
    assert '当前工作摘要' in ctx and '下一步核对名单' in ctx
    r.work_action('continue',source=1,last=75)
    r.work_action('correct',number=4,text='场地已确认，预算调整为3900元。')
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    facts=r.work_action('export')['summary']
    assert '3900' in str(facts) and '3600' not in str(facts)
    r.work_action('remove',number=5)
    assert '核对名单' not in str(r.work_action('summary'))
    r.work_action('finish');assert not r.work_action('summary')['summary']
    r.user_activity(content='现在讨论设计。目标是设计海报。')
    assert '3900' not in str(r.work_action('summary'))
    r.work_action('focus', text='夏令营');assert '3900' in str(r.work_action('summary'))
    r.work_action('clear');assert not r.work_action('summary')['summary']


def test_summary_pending_and_hypothetical():
    from personal_ai.domain.work_summary import WorkSummary
    summary=WorkSummary()
    summary.add(1,'如果选择方案一，预算500元。目标是整理材料，已完成初稿，预算要不要改成120元？')
    summary.add(2,'下一步核对引用。尚未核对引用。')
    assert '初稿' in str(summary.rows()) and '预算' not in str(summary.rows())
    summary.add(3,'已完成核对引用。')
    assert '未解决' not in str(summary.rows()) and '下一步' not in str(summary.rows())
    summary.add(4,'引用尚未确认。')
    assert '未解决' in str(summary.rows()) and '已完成核对引用' not in str(summary.rows())


def test_summary_ignores_report_requests_and_retired_limits():
    from personal_ai.domain.work_summary import WorkSummary
    summary=WorkSummary()
    summary.add(1,'预算4800元，期限为周三，目标是整理发票。')
    summary.add(2,'请把预算调整到3900元。取消期限限制。')
    summary.add(3,'简短说明最新预算、交通预算、隐私要求、票种、已完成的事、没解决的问题和下一步。只用已知信息。')
    summary.add(4,'帮我复述之前的目标和预算。')
    assert [fact['text'] for fact in summary.rows()]==['目标是整理发票','请把预算调整到3900元']


def test_summary_keeps_retirement_evidence_after_long_chat(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.user_activity(content='先讨论设计。期限为周五。')
    r.user_activity(content='取消期限限制。')
    for i in range(70):r.user_activity(content=f'预算改为{1000+i}元。')
    r.work_action('continue',source=1,last=72)
    r.user_activity(content='期限是什么？')
    def summary():
        _,history=r.conversation_context(r.messages())
        return next(entry['当前工作摘要'] for entry in history if '当前工作摘要' in entry)
    assert {'id':2,'section':'已撤销','text':'取消期限限制'} in summary()
    assert '周五' not in str(r.work_action('summary'))
    r.user_activity(content='期限为周日。')
    r.user_activity(content='目前进度')
    assert '已撤销' not in str(summary()) and '期限为周日' in str(summary())
