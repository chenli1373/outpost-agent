from fastapi.testclient import TestClient
import pytest
from personal_ai.interfaces.http.api import create_app
from personal_ai.runtime.context import ContextBudget
from personal_ai.interfaces.cli.handoff import handoff_intent, handle_handoff
from personal_ai.domain.work_dialogue import recall_target


@pytest.fixture
def dialogue(tmp_path):
    prompts=[]
    async def runner(prompt):
        prompts.append(prompt)
        if prompt.startswith('只判断'):
            return '1' if '出行' in prompt else '999'
        return '收到'
    (tmp_path/'inbox').mkdir()
    app=create_app(tmp_path,tmp_path/'inbox','token',runner=runner,context_budget=ContextBudget(20000,1000))
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        def talk(text,**kwargs):
            return client.post('/daily-chat',json={'prompt':text,**kwargs}).raise_for_status().json()
        def work(action,**kwargs):
            return client.post('/daily-chat/work',json={'action':action,**kwargs}).raise_for_status().json()
        talk('先讨论春游安排，预算583元')
        talk('现在讨论课程，代号K387')
        yield talk,work,client,prompts


def test_named_and_implicit(dialogue):
    talk,work,client,prompts=dialogue
    response=talk('对了，上次那个春游安排怎么样了？')
    assert response['work_changes'][-1]['number']==1
    assert len(prompts)==3 and '583' in prompts[-1] and 'K387' not in prompts[-1]
    talk('我们继续吧')
    assert len(prompts)==4 and '583' in prompts[-1]
    work('hold')
    assert 'work_question' in talk('我们继续吧') and len(prompts)==4


def test_recommend_confirm_and_replay(dialogue):
    talk,work,client,prompts=dialogue
    text='之前那个出行计划怎么样了？'
    q=talk(text)['work_question']
    assert q['suggested']==1 and 'K387' not in prompts[-1] and '583' not in prompts[-1]
    assert len(client.get('/daily-chat').json()['messages'])==4
    assert work('overview')['works'][0]['number']==2
    choice={'number':1,'stamp':q['stamp']}
    response=talk(text,work_selection=choice)
    assert '583' in prompts[-1] and 'K387' not in prompts[-1] and len(prompts)==4
    assert len(response['messages'])==6
    assert client.post('/daily-chat',json={'prompt':text,'work_selection':choice}).status_code==409
    assert len(client.get('/daily-chat').json()['messages'])==6


def test_decline_invalid_or_archived(dialogue):
    talk,work,client,prompts=dialogue
    q=talk('上次那个财务报表怎么样了？')['work_question']
    assert not q['suggested']
    work('finish')
    text='上次那个课程怎么样了？'
    assert client.post('/daily-chat',json={'prompt':text,'work_selection':{'stamp':q['stamp'],'number':2}}).status_code==409
    assert len(work('archives')['works'])==1
    assert '课程' not in str(talk(text)['work_question'])


def test_same_keyword_no_extra_call(dialogue):
    talk,work,client,prompts=dialogue
    work('start',text='秋游安排')
    q=talk('之前那个安排怎么样了？')['work_question']
    assert len(prompts)==2 and {row['number'] for row in q['works']}=={1,3}


def test_nearly_done_is_not_finished(dialogue):
    talk,work,client,prompts=dialogue
    def api(path,method,body):return client.post(path,json=body).raise_for_status().json()
    for index in (None,0,1):
        handle_handoff(api,handoff_intent('这个差不多了'),display=lambda _:None,choose=lambda *_:index,confirm=None)
        assert not work('archives')['works']
    assert work('overview')['works'][0]['state']=='搁置'
    assert handoff_intent('这个先放一下，我还有个事情')==('hold',{})


@pytest.mark.parametrize('text',['之前的不用了，换成另一个','如果上次那个方案怎么样了？','不要切回上次那个方案','还是按照之前说的来吧','上次那个会话怎么样了？'])
def test_do_not_recall(text):
    assert recall_target(text) is None


def test_another_topic_does_not_pollute_previous(dialogue):
    talk,work,client,prompts=dialogue
    result = talk('另外一件事，帮我整理读书清单，保留原文')
    assert result['work_changes'][0]['title']=='读书清单'
    assert 'K387' not in prompts[-1] and '583' not in prompts[-1]
    talk('顺便帮我查一下这个')
    assert work('overview')['works'][0]['title']=='读书清单'
    assert len(prompts)==4


@pytest.mark.parametrize('text',['之前，我跟你说过这件事','那个太贵了，换一个','之前那个不合适。','昨天，天气怎么样？'])
def test_no_false_recall(text):
    assert recall_target(text) is None
