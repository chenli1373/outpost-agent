from personal_ai.persistence.database import Store
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
from personal_ai.domain.work_events import event_request


def test_scoped_events(tmp_path):
    records = ProactiveChatRecords(Store(tmp_path/'db'))
    for text in ['如果我决定用甲呢','你建议选哪个','我决定选丙吗？','决定用密码:abc', '昨天我决定用乙，因为成本低。','我已经完成了草案']:
        records.user_activity(content=text, now='2026-01-01T00:01:00+08:00')
    first, second = records.work_events()['items']
    assert first['day']=='2025-12-31' and first['reason']=='成本低'
    assert second['kind']=='用户报告的结果'
    owner=records.active_session_id()
    records.work_action('continue',source=owner,last=second['message'])
    records.work_action('correct',number=first['message'],text='我决定用丁')
    event,=records.work_events(decisions_only=True)['items']
    assert event['corrected'] and event['reason'] is None and '丁' in event['statement']
    records.work_action('remove',number=first['message'])
    assert not records.work_events(decisions_only=True)['items']
    records.work_action('clear')
    assert not records.work_events()['items']


def test_event_queries():
    assert event_request('我之前做过哪些决定？')=='decisions'
    assert event_request('当时为什么这么选')=='decisions'
    assert event_request('查看工作时间线')=='timeline'
    assert not event_request('帮我设计工作时间线')


def test_events_without_focus_still_use_current_session(tmp_path):
    records = ProactiveChatRecords(Store(tmp_path/'db'))
    records.user_activity(content='我决定保留当前方案，因为风险更低。', now='2026-01-01T00:00:00+08:00')
    assert records.work_events(decisions_only=True)['items'][0]['reason'] == '风险更低'


def test_two_works_and_archive(tmp_path):
    r=ProactiveChatRecords(Store(tmp_path/'db'))
    r.work_action('start',text='甲')
    r.user_activity(content='我决定采用蓝色')
    r.work_action('hold')
    r.work_action('start',text='乙')
    r.user_activity(content='我决定采用红色')
    assert [v['statement'] for v in r.work_events()['items']] == ['决定采用红色']
    r.work_action('finish')
    assert not r.work_events()['items']
    r.work_action('focus',text='甲')
    assert [v['statement'] for v in r.work_events()['items']] == ['决定采用蓝色']


def test_routes(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.application.runtime_service import RuntimeService
    from personal_ai.persistence.repositories.runtime import RuntimeStore
    inbox=tmp_path/'inbox'; inbox.mkdir()
    runtime=RuntimeStore(Store(tmp_path/'tickets.sqlite3'))
    service=RuntimeService(runtime,lambda: None)
    app=create_app(tmp_path,inbox,'token',runtime_service=service)
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        assert client.get('/daily-chat/work-events').raise_for_status().json()['items']==[]
        reply=client.post('/runtime/tasks/2/local-approval',json=dict(once=True,approved=False,request_id='0'*32))
        assert reply.status_code==409 and '已失效' in reply.text


def test_correction_clock_survives_handoff(tmp_path):
    from datetime import datetime
    r=ProactiveChatRecords(Store(tmp_path/'db'),clock=lambda:datetime.fromisoformat('2026-03-01T00:01:00+08:00'))
    r.user_activity(content='我决定采用甲',now='2026-01-01T00:01:00+08:00')
    r.work_action('correct',number=1,text='昨天我决定采用乙')
    r.work_action('continue',source=r.active_session_id(),last=1)
    event,=r.work_events()['items']
    assert event['day']=='2026-02-28' and event['original_at'].startswith('2026-01')


def test_real_receipt_required(tmp_path):
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.runtime import RuntimeStore
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store)
    callback=chat.link_input(WorkLink(**chat.work_link()))
    task,session=runtime.create_submission('工作','请求',system_messages=lambda _: [],record_input=callback)
    artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
    assert not chat.work_events()['items']
    runtime.accept_artifact(task,artifact['id'])
    event,=chat.work_events()['items']
    assert event['artifact']==artifact['id'] and event['kind']=='正式验收'
    assert not chat.work_events(decisions_only=True)['items']
    chat.work_action('remove',number=event['message'])
    assert not chat.work_events()['items']


def test_review_requires_receipt_and_keeps_user_evidence(tmp_path):
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.runtime import RuntimeStore
    from personal_ai.domain.work_events import event_request
    assert event_request('帮我复盘一下这项工作？')=='review'
    assert not event_request('帮我复盘一下这项工作并发给别人')
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store)
    chat.work_action('start',text='测试')
    callback=chat.link_input(WorkLink(**chat.work_link()))
    task,session=runtime.create_submission('工作','请求',system_messages=lambda _: [],record_input=callback)
    artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
    assert not chat.work_events(review=True)['items']
    runtime.accept_artifact(task,artifact['id'])
    chat.user_activity(content='成功的关键是提前核对。失败的原因是遗漏了附件。问题出在设备吗？')
    for i in range(25):chat.user_activity(content=f'我决定采用第{i}版')
    items=chat.work_events(review=True)['items']
    assert items[0]['artifact']==artifact['id']
    assert '提前核对' in str(items) and '遗漏了附件' in str(items) and '设备' not in str(items)
    chat.work_action('remove',number=items[0]['message'])
    assert not chat.work_events(review=True)['items']


def test_patterns_scoped_and_invalidated(tmp_path):
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.runtime import RuntimeStore
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store)
    def add(name,project,observation):
        chat.work_action('start',text=name)
        chat.user_activity(content=observation)
        callback=chat.link_input(WorkLink(**chat.work_link()))
        task,session=runtime.create_submission('工作','请求',system_messages=lambda _: [],record_input=callback,project_directory=project)
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
    add('甲','/a','最有用的是先列清单。最有用的是先列清单。')
    assert not chat.work_patterns()
    add('乙','/b','最有用的是先列清单。')
    assert not chat.work_patterns()
    add('丙','/a','有效的做法：先列清单。')
    add('丁','/a','不适合的做法是先列清单。')
    item,=chat.work_patterns()
    assert len(item['support'])==2 and len(item['exceptions'])==1
    chat.work_action('remove',number=item['support'][0]['message'])
    assert not chat.work_patterns()
    add('戊','/a','有效的做法：先列清单。')
    assert chat.work_patterns()
    runtime.create_submission('工作','其他项目',system_messages=lambda _: [],record_input=chat.link_input(WorkLink(**chat.work_link())),project_directory='/b')
    assert not chat.work_patterns()


def test_learning_exclusion_natural_language():
    from personal_ai.interfaces.cli.handoff import handoff_intent
    assert handoff_intent('这段对话不要拿去学习') == ('dream_private', {})
    assert handoff_intent('恢复这段对话的学习') == ('dream_resume', {})


def test_pattern_privacy_takes_priority_over_missing_work(tmp_path):
    from personal_ai.persistence.repositories import work_dreams
    store = Store(tmp_path/'db')
    chat = ProactiveChatRecords(store)
    assert chat.work_pattern_report()['reason'] == 'no_work'
    chat.work_action('start', text='只在本地讨论')
    assert chat.work_pattern_report()['reason'] == 'unaccepted'
    work_dreams.manage(chat, 'dream_private', 'test', 'test', None)
    assert chat.work_pattern_report() == {'items': [], 'reason': 'private'}


def test_confirm_method_requires_current_independent_receipts(tmp_path):
    import pytest
    from personal_ai.persistence.database import StateConflict
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.personalization.memory import Memory
    from personal_ai.runtime import RuntimeStore
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store); memory=Memory(store)
    def add(name,observation):
        chat.work_action('start',text=name)
        chat.user_activity(content=observation)
        callback=chat.link_input(WorkLink(**chat.work_link()))
        task,session=runtime.create_submission(name,'请求',system_messages=lambda _: [],record_input=callback,project_directory='/a')
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
    add('活动一','最有用的是先列清单。')
    add('活动二','有效的做法：先列清单。')
    report=chat.work_pattern_report();revision=report['items'][0]['revision'];scope=memory.project_scope('inbox',report['project'])
    with pytest.raises(StateConflict):memory.accept_method('inbox','/b',revision,None)
    mid=memory.accept_method('inbox','/a',revision,None)
    assert [r['id'] for r in memory.active_for(scope)]==[mid]
    assert not memory.active_for('global')
    add('其他认可','我觉得先列清单这招很有用。')
    assert len(chat.work_patterns()[0]['support'])==3
    assert [r['id'] for r in memory.active_for(scope)]==[mid]
    add('活动三','不适合的做法是先列清单。')
    assert not memory.active_for(scope)
    with pytest.raises(StateConflict):memory.accept_method('inbox','/a',revision,None)
    current=chat.work_patterns()[0]
    with pytest.raises(StateConflict):memory.accept_method('inbox','/a',current['revision'],None)
    number=memory.accept_method('inbox','/a',current['revision'],'涉及多份材料时先列清单')
    assert [r['id'] for r in memory.active_for(scope)]==[number]
    chat.work_action('remove',number=min(r['message'] for r in current['support']))
    assert not memory.active_for(scope)


def test_method_decision_survives_handoff_and_rejects_stale_confirmations(tmp_path):
    import pytest
    from personal_ai.persistence.database import StateConflict
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.personalization.memory import Memory
    from personal_ai.runtime import RuntimeStore
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store); memory=Memory(store)
    for name in ['甲','乙']:
        chat.work_action('start',text=name)
        chat.user_activity(content='最有用的是先列清单。')
        task,session=runtime.create_submission(name,'请求',system_messages=lambda _: [],record_input=chat.link_input(WorkLink(**chat.work_link())),project_directory='/a')
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
    report=chat.work_pattern_report();revision=report['items'][0]['revision'];scope=memory.project_scope('inbox',report['project'])
    mid=memory.accept_method('inbox','/a',revision,None)
    owner=chat.active_session_id()
    with store.session() as db:last=db.execute('SELECT max(id) FROM daily_chat_messages').fetchone()[0]
    chat.work_action('continue',source=owner,last=last)
    chat.work_action('focus',text='乙')
    group,=chat.work_patterns()
    assert revision!=group['revision']
    assert chat.method_reviewed([row['key'] for row in memory.list(scope=scope)],report['project'],group)
    with pytest.raises(StateConflict,match='已经处理'):memory.accept_method('inbox','/a',group['revision'],None)
    with pytest.raises(StateConflict,match='工作、项目'):memory.accept_method('inbox','/a',revision,None)

    assert [r['id'] for r in memory.active_for(scope)]==[mid]
    chat.user_activity(content='不适合的做法是先列清单。')
    assert chat.work_patterns()[0]['exceptions']
    assert not memory.active_for(scope)
    chat.work_action('remove',number=chat.work_patterns()[0]['exceptions'][0]['message'])
    assert [r['id'] for r in memory.active_for(scope)]==[mid]
    chat.work_action('remove',number=group['support'][0]['message'])
    assert not memory.active_for(scope)


def test_one_off_reviews_remain_visible_but_not_learned(tmp_path):
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.runtime import RuntimeStore
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store)
    for name in ('甲','乙'):
        chat.work_action('start',text=name)
        chat.user_activity(content='最有用的是先列清单。仅限这次。')
        chat.user_activity(content='这次最有用的是先说明现状。')
        task,session=runtime.create_submission(name,'请求',system_messages=lambda _: [],project_directory='/a',
            record_input=chat.link_input(WorkLink(**chat.work_link())))
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
        assert '先列清单' in str(chat.work_events(review=True))
    group, = chat.work_patterns()
    assert group['method']=='先说明现状' and len(group['support'])==2


def test_only_immediate_clarification_retracts_pattern(tmp_path):
    from personal_ai.interfaces.http.api import WorkLink
    from personal_ai.personalization.memory import Memory
    from personal_ai.runtime import RuntimeStore
    from personal_ai.persistence.database import StateConflict
    import pytest
    store=Store(tmp_path/'db'); chat=ProactiveChatRecords(store); runtime=RuntimeStore(store); memory=Memory(store)
    for name in ('甲','乙'):
        chat.work_action('start',text=name)
        callback=chat.link_input(WorkLink(**chat.work_link()))
        task,session=runtime.create_submission(name,'请求',system_messages=lambda _: [],record_input=callback,project_directory='/a')
        artifact=runtime.complete_reply(task,session,'成果',turn_detail={})
        runtime.accept_artifact(task,artifact['id'])
        chat.user_activity(content='最有用的是先列清单。')
        chat.user_activity(content='另一个问题')
        chat.user_activity(content='只限这次。')
        chat.user_activity(content='最有用的是用短句。')
    report = chat.work_pattern_report()
    old = next(item for item in report['items'] if item['method']=='用短句')
    scope = memory.project_scope('inbox',report['project'])
    mid = memory.accept_method('inbox','/a',old['revision'],None)
    assert [r['id'] for r in memory.active_for(scope)] == [mid]
    chat.user_activity(content='但只限这次。')
    assert [item['method'] for item in chat.work_patterns()]==['先列清单']
    assert not memory.active_for(scope)
    with pytest.raises(StateConflict, match='已变化'):
        memory.accept_method('inbox','/a',old['revision'],None)
