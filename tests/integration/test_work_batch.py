import pytest
from fastapi.testclient import TestClient
from personal_ai.interfaces.http.api import create_app
from personal_ai.runtime.context import ContextBudget
from personal_ai.domain.work_dialogue import independent_requests


@pytest.mark.parametrize('text', ['两件事：写提醒；不要发出去','三件事：写提醒；整理笔记','两件事：写提醒；整理笔记，都简短点','如果我有两件事：写邮件；列清单','先整理文件，然后根据前面的结果写报告','请写一封邮件，另外不要发送','帮我做两件事：写邮件；整理笔记，两项都不要发出','这两件事一起处理','两件事：写材料；整理 @demo.txt'])
def test_stays_together(text):
    assert not independent_requests(text)


def test_select_and_cancel(tmp_path):
    prompts=[]
    async def runner(prompt):
        prompts.append(prompt)
        return '收到'
    (tmp_path/'inbox').mkdir()
    app=create_app(tmp_path,tmp_path/'inbox','token',runner=runner,context_budget=ContextBudget(20000,1000))
    with TestClient(app,headers={'Authorization':'Bearer token'}) as client:
        def ask(text,**extra):
            return client.post('/daily-chat',json=dict(prompt=text,**extra))
        text='帮我做两件事：写一段介绍，另外列一份学习清单'
        reply = ask(text).raise_for_status().json()
        assert 'work_question' not in reply and 'work_changes' not in reply
        assert len(prompts) == 1 and text in prompts[0]
        assert ask(text, workspace_routing=True).status_code == 409
        assert ask(text, batch_selection={'stamp':'a'*64,'number':1}).status_code == 409
        assert len(client.get('/daily-chat').json()['messages']) == 2


@pytest.mark.parametrize('text,expected', [('只在这里回复',True),('不发送只写正文',True),('只要文字，不要生成文件',True),('不要只写正文',False),('不能只讨论',False),('联网查，只在这里回复',False),('读取 @draft.txt，只写正文',False)])
def test_chat_only(text,expected):
    from personal_ai.domain.work_dialogue import chat_only
    assert chat_only(text)==expected
