from personal_ai.personalization.chat_recall import select_memories


def rows(*texts):
    return [dict(id=i, key=f'natural_{i}', scope='global',value=text) for i,text in enumerate(texts,1)]


def test_select():
    items=rows('以后叫我青舟','我喜欢攀岩','我常用的文档格式是 PDF','我喜欢攀岩')
    assert select_memories(items,'你好！')==items[:1]
    assert select_memories(items,'我的爱好是什么？')==[items[3],items[0]]
    assert select_memories(items,'我通常用哪种文件格式？')==[items[0],items[2]]
    assert not select_memories(items,'你好',limit=10)


def test_last_recall_and_revoke(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox=tmp_path/'inbox'; inbox.mkdir()
    prompts=[]
    async def runner(prompt):
        prompts.append(prompt)
        return '收到'
    with TestClient(create_app(tmp_path,inbox,'token',runner=runner,context_budget=ContextBudget(20000,1000)),headers={'Authorization':'Bearer token'}) as client:
        route='/daily-chat/memories/last-recall'
        assert client.get(route).json()['record'] is None
        for row in rows('以后叫我青舟','我喜欢攀岩'):
            client.post('/memories',json=dict(key=row['key'],scope='global',text=row['value'],kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        client.post('/daily-chat',json={'prompt':'你好'}).raise_for_status()
        data=client.get(route).raise_for_status().json()
        assert data['record']['available']==2 and data['record']['sent']==1
        assert data['items'][0]['id']==1 and '攀岩' not in prompts[-1]
        client.put('/daily-chat/memories/sharing',json={'enabled':False}).raise_for_status()
        assert client.get(route).json()['items']==[]


def test_upgrade_and_clear(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    store=Store(tmp_path/'db'); records=ProactiveChatRecords(store)
    records.user_activity(content='你好'); records.complete(records.reserve(source='reply'),'你好')
    with store.session() as db:db.execute('DROP TABLE daily_memory_recall')
    records=ProactiveChatRecords(store)
    assert records.last_recall() is None and len(records.messages())==2
    assert records.recall_dependencies([1,2])=={2:None}
    records.user_activity(content='再见')
    records.complete(records.reserve(source='reply'),'再见',recall=dict(available=1,selected=1,memory_ids=[1],estimated_tokens=20))
    assert ProactiveChatRecords(store).last_recall()['memory_ids']==[1]
    records.delete_conversation()
    with store.session() as db:assert not db.execute('select * from daily_memory_recall').fetchall()


def test_noise_and_identifiers():
    items=rows('以后叫我青舟','我常用的文档格式是 PDF','K7是我常用的设备代号','课程资料通常用自然语言表示','K78是另一台设备')
    assert select_memories(items,'我通常用哪种文件格式？')==items[:2]
    assert select_memories(items,'K7是什么？')==[items[0],items[2]]
    assert select_memories(items,'你好！')==items[:1]


def test_filter_accounting():
    items=rows('以后叫我青舟','喜欢攀岩','喜欢攀岩','我常用的设备代号是K7','喜欢'+'蓝'*500)
    stats={}
    selected=select_memories(items,'我的爱好是什么？',limit=500,diagnostics=stats)
    assert stats==dict(limit_bytes=500,unrelated=1,duplicate=1,budget=1,weaker=0)
    assert len(selected)==2


def test_related_activities():
    items=rows('比较几个方案时用表格','总结时列出出处','翻译时保留缩写','讲解时从例子开始')
    for i,query in enumerate(['这两个有什么区别','帮我概括一下','译成德语','解释一下']):
        assert select_memories(items,query)==[items[i]]


def test_conditional_preferences_match_the_trigger_not_the_output():
    items=rows('总结时先给结论','以后叫我小明','翻译时必须保留缩写','回答时分点说','如果我问到旅行，回答要简短')
    for query,expected in [('你好',{2,4}),('请概括一下这段资料',{1,2,4}),('译成英语',{2,3,4}),('午餐吃什么，简短回答',{2,4}),('旅行带什么',{2,4,5})]:
        assert {item['id'] for item in select_memories(items,query)}==expected


def test_adverbs_are_not_conditions():
    items=rows('我平时用的文件格式是PDF','请随时叫我小明','我所在的时区是东八区','做总结的时候先给结论')
    assert select_memories(items,'我用哪种文档格式？')==[items[1],items[0]]
    assert select_memories(items,'你好')==[items[1]]
    assert select_memories(items,'我在哪个时区？')==[items[1],items[2]]
    assert select_memories(items,'概括一下')==[items[3],items[1]]


def test_older_indirect_evidence_kept_when_relevant(monkeypatch):
    monkeypatch.setattr('personal_ai.personalization.chat_recall.time.time',lambda:100*86400)
    items=rows('我喜欢插花','我喜欢读书','我喜欢登山','我喜欢画画')
    stats={}
    items[-1].update(source_ticket=1,recorded_at=1)
    assert items[-1] not in select_memories(items,'我的爱好是什么',diagnostics=stats)
    assert stats['older']==1
    assert items[-1] in select_memories(items,'画画')
    for patch in [dict(recorded_at=None),dict(recorded_at=11*86400),dict(replaced_id=2),dict(source_ticket=None)]:
        last={**items[-1],**patch}
        assert last in select_memories(items[:-1]+[last],'我的爱好是什么')


def test_qualified_document_topic():
    from personal_ai.application.memory_dialogue import candidates
    items=rows('我的文件格式是PDF','我的活动类型是游泳','翻译时必须保留缩写')
    assert select_memories(items,'我一般用什么文档类型')==items[:1]
    assert not select_memories(items,'合同是什么类型')
    assert select_memories(items,'把资料翻成法语')==items[2:]
    assert candidates(items,'文档类型',browsing=True)==items[:1]
    assert not candidates(items,'文档类型')


import pytest

@pytest.mark.parametrize('operation', ['disable', 'delete', 'withdraw', 'correct'])
def test_retired_preference_not_resent_through_history(tmp_path, operation):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return ['收到安排', '你好，青舟三号', '不知道'][len(prompts)-1]
    app = create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000,1000))
    with TestClient(app, headers={'Authorization':'Bearer token'}) as client:
        def ask(text):
            client.post('/daily-chat', json={'prompt':text}).raise_for_status()
        ask('周三讨论计划')
        client.post('/memories',json=dict(key='natural_1',scope='global',text='叫我青舟三号',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        ask('你好')
        if operation == 'withdraw':
            client.put('/daily-chat/memories/sharing',json={'enabled':False}).raise_for_status()
        elif operation == 'correct':
            client.put('/memories/1',json=dict(key='natural_1',scope='global',text='叫我云帆八号',kind='user')).raise_for_status()
        else:
            client.post('/memories/1/'+operation).raise_for_status()
        ask('现在怎么称呼我？')
        assert '青舟三号' in prompts[1] and '青舟三号' not in prompts[2]
        assert client.get('/daily-chat/memories/last-recall').json()['record']['diagnostics']['hidden_replies'] == 1
        assert '周三讨论计划' in prompts[2] and '收到安排' in prompts[2]
        assert any('青舟三号' in row['content'] for row in client.get('/daily-chat').json()['messages'])


def test_time_topics_are_directional():
    items = rows('工作日提醒我早点休息', '周末的安排是画画', '我所在的时区是东八区',
                 '我平时晚上十一点睡觉', '我通常早上七点起床')
    for query, expected in [('我周末有什么安排', {2}), ('我在哪个时区', {3}), ('我几点起床', {5}),
                            ('周六周日我做什么', {2}), ('我几点睡觉', {4}), ('我平时的作息是什么', {4, 5}),
                            ('我几点入睡', {4}), ('我几点起身', set()), ('工作日有什么提醒', {1})]:
        assert {item['id'] for item in select_memories(items, query)} == expected, query


def test_personal_topics_and_unrelated_questions():
    items = rows('我常住宁波','我的业余爱好是木工','我很喜欢古筝','我的通勤方式是地铁',
                 '我喜欢的颜色是紫色','我喜欢的电影是蓝桥','我的饮食口味偏淡')
    for query in ('我朋友住在哪儿','我想知道定居是什么意思','给我解释通勤的意思','我喜欢的运动是什么？','通勤是什么意思'):
        assert not select_memories(items, query), query
    for query, n in [('我喜欢的电影是什么？',6),('我住哪里',1),('我有什么消遣',2),('我怎么去上班',4),
                     ('我的口味怎么样',7),('我平时喜欢什么颜色',5)]:
        assert select_memories(items, query) == [items[n-1]], query


def test_indirect_recall_is_filtered_without_inflating_usage(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return ['紫色', '你喜欢紫色', '不知道'][len(prompts)-1]
    app = create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000,1000))
    with TestClient(app, headers={'Authorization':'Bearer token'}) as client:
        def ask(text):
            client.post('/daily-chat', json={'prompt':text}).raise_for_status()
            return client.get('/daily-chat/memories/last-recall').json()['record']
        client.post('/memories',json=dict(key='natural_1',scope='global',text='我喜欢的颜色是紫色',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        assert ask('我喜欢的颜色是什么？')['sent'] == 1
        repeat = ask('重复上一句')
        assert '紫色' in prompts[1] and repeat['sent'] == 0
        client.put('/daily-chat/memories/sharing',json={'enabled':False}).raise_for_status()
        last = ask('我喜欢的颜色是什么？')
        assert '紫色' not in prompts[2]
        assert last['diagnostics']['hidden_replies'] == 2
        assert repeat['diagnostics']['history_count'] == 1
        assert 'history_memory_ids' not in repeat['diagnostics']


def test_history_repetition_is_literal_without_provenance_claim(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'; inbox.mkdir(); prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return ['薄荷绿', '薄荷绿'][len(prompts)-1]
    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000,1000)), headers={'Authorization':'Bearer token'}) as client:
        client.post('/memories', json=dict(key='natural_1', scope='global', text='我喜欢的颜色是薄荷绿', kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing', json={'enabled': True}).raise_for_status()
        client.post('/daily-chat', json={'prompt':'我喜欢的颜色是什么？'}).raise_for_status()
        client.post('/daily-chat', json={'prompt':'重复上一句，只输出原文'}).raise_for_status()
        assert prompts[-1].count('薄荷绿') == 1
        assert '未列出不代表从未保存' in prompts[-1]
        assert '仅要求重复时直接输出可见原文' in prompts[-1]


def test_history_reference_cannot_bypass_memory_revoke(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'; inbox.mkdir(); prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return ['薄荷绿', '薄荷绿', '不知道'][len(prompts)-1]
    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000,1000)), headers={'Authorization':'Bearer token'}) as client:
        client.post('/memories',json=dict(key='natural_1',scope='global',text='我喜欢的颜色是薄荷绿',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        client.post('/daily-chat',json={'prompt':'我喜欢的颜色是什么？'}).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':False}).raise_for_status()
        client.post('/daily-chat',json={'prompt':'重复上一句，只输出原文'}).raise_for_status()
        assert '薄荷绿' not in prompts[-1]


def test_recall_reports_context_trimmed_count(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'; inbox.mkdir(); prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return '收到'
    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000, 100)), headers={'Authorization':'Bearer token'}) as client:
        monkeypatch.setattr(ContextBudget, 'fits', lambda self, prompt: prompt.count('以后叫我名字') <= 2)
        for i in range(4):
            client.post('/memories', json=dict(key=f'natural_{i}', scope='global', text=f'以后叫我名字{i}号', kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing', json={'enabled':True}).raise_for_status()
        client.post('/daily-chat', json={'prompt':'我的称呼是什么？'}).raise_for_status()
        record = client.get('/daily-chat/memories/last-recall').json()['record']
        assert record['selected'] == 4 and record['sent'] == 2
        assert prompts[-1].count('以后叫我名字') == 2
        assert 'sent_reasons' not in record['diagnostics']
        assert record['diagnostics'].get('context_trimmed', 0) == record['selected'] - record['sent']


def test_refill_memory_after_old_history_is_trimmed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return '收到'
    app = create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000,1000))
    with TestClient(app, headers={'Authorization':'Bearer token'}) as client:
        client.post('/daily-chat',json={'prompt':'旧材料' * 200}).raise_for_status()
        client.post('/memories',json=dict(key='natural_1',scope='global',text='我常住宁波',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        monkeypatch.setattr(ContextBudget, 'fits', lambda self, prompt: '旧材料' not in prompt)
        client.post('/daily-chat',json={'prompt':'我住哪里？'}).raise_for_status()
        data = client.get('/daily-chat/memories/last-recall').json()
        assert '旧材料' not in prompts[-1] and '我常住宁波' in prompts[-1]
        assert data['record']['selected'] == data['record']['sent'] == 1
        assert not data['record']['diagnostics'].get('context_trimmed')
        assert data['items'][0]['reason'] == 'topic'


def test_aging_only_demotes_unused_derived_memory(monkeypatch):
    monkeypatch.setattr('personal_ai.personalization.chat_recall.time.time', lambda: 200 * 86400)
    items = rows('我喜欢插花','我喜欢读书','我喜欢登山','我喜欢画画')
    items[-1].update(kind='feedback', source_batch=1, recorded_at=1)
    assert items[-1] not in select_memories(items, '我有什么爱好', recent_matches=lambda _: set())
    assert items[-1] in select_memories(items, '我有什么爱好', recent_matches=lambda _: {4})
    items[-1].update(kind='user', source_batch=None)
    assert items[-1] in select_memories(items, '我有什么爱好', recent_matches=lambda _: set())


def test_recent_direct_matches_respect_channel_and_exclusions(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    records = ProactiveChatRecords(Store(tmp_path/'db'))
    for channel, number in [(None, 1), ('wechat', 2)]:
        records.user_activity(content='测试')
        records.complete(records.reserve(source='reply'), '收到', recall=dict(available=3,selected=3,
            memory_ids=[number,3,4],estimated_tokens=50,diagnostics=dict(channel=channel,sent_reasons=['keyword','topic','core'])))
    session = records.active_session_id()
    assert records.recent_matches(0) == {1}
    assert records.recent_matches(0,session) == {2}
    assert not records.recent_matches(records.clock().timestamp()+10)
    with records.store.session() as db:
        db.execute('INSERT INTO daily_learning_exclusions(owner) VALUES (?)',(session,))
    assert not records.recent_matches(0)


def test_aging_does_not_hide_directly_matched_memory(monkeypatch):
    monkeypatch.setattr('personal_ai.personalization.chat_recall.time.time', lambda: 200 * 86400)
    item = rows('项目资料采用 PDF 格式')[0]
    item.update(kind='feedback', source_batch=1, recorded_at=1, use_count=0)
    assert item in select_memories([item], '项目资料格式是什么？')


def test_filtered_memory_does_not_authorize_claim_about_prior_answer(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox=tmp_path/'inbox'; inbox.mkdir(); prompts=[]
    async def runner(prompt): prompts.append(prompt); return '收到'
    with TestClient(create_app(tmp_path,inbox,'token',runner=runner,context_budget=ContextBudget(20000,1000)),headers={'Authorization':'Bearer token'}) as client:
        client.post('/daily-chat',json={'prompt':'上轮你列过插花、读书、登山'}).raise_for_status()
        client.post('/memories',json=dict(key='natural_1',scope='global',text='我喜欢画画',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        client.post('/daily-chat',json={'prompt':'我现在有什么爱好？'}).raise_for_status()
        assert '历史回复可能来自不同的问题、时间或授权范围' in prompts[-1]
        assert '不要评价历史回复是否准确' in prompts[-1]


def test_draft_respects_revocation(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox = tmp_path / 'inbox'; inbox.mkdir(); prompts = []
    async def runner(prompt):
        prompts.append(prompt)
        return '薄荷绿的清晨，远处有一片森林。'
    with TestClient(create_app(tmp_path, inbox, 'token', runner=runner, context_budget=ContextBudget(20000,1000)), headers={'Authorization':'Bearer token'}) as client:
        client.post('/memories',json=dict(key='natural_1',scope='global',text='我喜欢的颜色是薄荷绿',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        client.post('/daily-chat',json={'prompt':'用我喜欢的颜色写一篇随笔'}).raise_for_status()
        assert '薄荷绿' in prompts[0]
        client.put('/daily-chat/memories/sharing',json={'enabled':False}).raise_for_status()
        response=client.post('/daily-chat',json={'prompt':'润色第一版','draft_base':2})
        assert len(prompts)==1
        assert response.status_code==409 and '原稿' in response.text
        assert len(client.get('/daily-chat').json()['messages'])==2


def test_proactive_session_revoke(tmp_path):
    from fastapi.testclient import TestClient
    from personal_ai.interfaces.http.api import create_app
    from personal_ai.runtime.context import ContextBudget
    inbox=tmp_path/'inbox'; inbox.mkdir(); prompts=[]
    async def runner(prompt):
        prompts.append(prompt)
        return '薄荷绿' if '薄荷绿' in prompt else '不知道'
    with TestClient(create_app(tmp_path,inbox,'token',runner=runner,context_budget=ContextBudget(20000,1000)),headers={'Authorization':'Bearer token'}) as client:
        client.put('/proactive-chat',json={'enabled':True}).raise_for_status()
        path='/proactive-chat/session/'+str(client.get('/proactive-chat/session').json()['id'])
        client.post('/memories',json=dict(key='natural_1',scope='global',text='我喜欢的颜色是薄荷绿',kind='user')).raise_for_status()
        client.put('/daily-chat/memories/sharing',json={'enabled':True}).raise_for_status()
        for text in ['我喜欢的颜色是什么？','重复上一句。']:
            client.post(path,json={'prompt':text}).raise_for_status()
            assert '薄荷绿' in prompts[-1]
        client.put('/daily-chat/memories/sharing',json={'enabled':False}).raise_for_status()
        client.post(path,json={'prompt':'我喜欢的颜色是什么？'}).raise_for_status()
        assert '薄荷绿' not in prompts[-1]
        assert '薄荷绿' in client.get(path).text
        assert client.get('/daily-chat/memories/last-recall').json()['record'] is None


def test_legacy_recall_cutoff_is_idempotent(tmp_path):
    from personal_ai.persistence.database import Store
    from personal_ai.personalization.memory import Memory, MemoryValue
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords
    from personal_ai.persistence.repositories import work_dreams
    store = Store(tmp_path/'db')
    chat = ProactiveChatRecords(store)
    Memory(store).remember(MemoryValue(key='natural_1',scope='global',kind='user',text='我喜欢的颜色是薄荷绿'))
    chat.work_action('start',text='活动')
    chat.user_activity(content='写一段短稿')
    old = chat.complete(chat.reserve(source='reply'),'薄荷绿')
    chat.user_activity(content='下一步讨论经费')
    known = chat.complete(chat.reserve(source='reply'),'经费',recall=dict(available=0,selected=0,memory_ids=[],estimated_tokens=0))
    with store.session() as db:db.execute("DELETE FROM settings WHERE key='legacy_recall_through'")
    chat = ProactiveChatRecords(store)
    chat.user_activity(content='继续讨论')
    new = chat.complete(chat.reserve(source='reply'),'继续')
    chat = ProactiveChatRecords(store)
    assert chat.recall_dependencies([old,known,new])=={old:None}
    with store.session() as db:
        assert work_dreams.legacy_through(db)==known
        messages=list(work_dreams._messages(db,chat.active_session_id(),1,0))
        assert old not in [row['id'] for row in messages] and known in [row['id'] for row in messages]


def test_general_question_not_personalized_by_shared_noun():
    items = rows('我常住青岛','我的家乡在泉州','我周日去图书馆','我的早餐通常喝豆浆','介绍景点时分点说')
    assert select_memories(items,'帮我介绍青岛的景点')==[items[4]]
    assert not select_memories(items[:4],'豆浆有哪些好处')
    assert select_memories(items,'我老家在哪儿')==[items[1]]
    assert select_memories(items,'我星期天去哪儿')==[items[2]]
    assert select_memories(items,'我早饭一般喝什么')==[items[3]]


def test_disjoint_time_slots():
    items=rows('我午饭一般吃面条','我周三下午去游泳','我周三晚上去散步','我周五晚上去画室')
    for query,ids in [('我的早餐一般吃什么',set()),('我星期三晚上去哪儿',{3}),('我礼拜三下午和晚上有什么安排',{2,3}),('我星期五下午做什么',set())]:
        assert {m['id'] for m in select_memories(items,query)}==ids


def test_weekday_ranges_and_boundaries():
    items=rows('我周一到周五下午练琴','我周五至周二练舞','我周三晚上到达车站','我周六去画室')
    for query,ids in [('我星期三下午做什么',{1}),('我周日做什么',{2}),('我周五到周日做什么',{1,2,4}),('我周六到周一去哪儿',{1,2,4})]:
        assert {m['id'] for m in select_memories(items,query)}==ids


def test_ask_about_other_people_and_general_topics():
    items=rows('我寄包裹时喜欢上门取件','我喜欢在睡前读小说','我习惯在家吃饭','我习惯在公园散步')
    assert not select_memories(items,'我的室友寄包裹时喜欢上门取件吗')
    assert not select_memories(items,'小说有几种叙事视角')
    assert select_memories(items,'我什么时候喜欢看小说')==[items[1]]
    assert select_memories(items,'我习惯在什么地方散步')==[items[3]]


def test_personal_object_names_and_alternate_wording():
    items=rows('我养的狗叫汤圆','我养的猫叫小雨','我的名字是林安','我习惯按日期整理照片','我打草稿用铅笔')
    for query,index in [('我家狗狗叫什么',0),('我家猫咪叫什么名字',1),('我怎么整理相片',3),('我写初稿一般用什么笔',4)]:
        assert select_memories(items,query)==[items[index]]
    assert not select_memories(items,'我的室友怎么整理照片')


def test_personal_question_keeps_task_routes_for_requests():
    from personal_ai.personalization.chat_recall import personal_fact_question
    for text in ['我家狗狗叫什么？','我平常怎么整理相片？','我写初稿通常用什么笔？']:
        assert personal_fact_question(text)
    for text in ['我想查一下我常用什么软件','我平常怎么整理相片，帮我做个计划','我常用什么文档格式？','我喜欢什么请帮我搜一下','我同事喜欢什么']:
        assert not personal_fact_question(text)


def test_general_how_to_rules_and_distinct_meals():
    items=rows('我每周二游泳','我早餐一般吃水果','我宵夜通常喝牛奶')
    assert not select_memories(items,'如何自己学游泳')
    assert not select_memories(items,'游泳的规则是什么')
    assert select_memories(items,'我夜宵一般吃啥')==items[2:]
