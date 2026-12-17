import asyncio
import os
import pytest
from contextlib import nullcontext
from personal_ai.interfaces.cli.terminal import Composer
from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords


@pytest.mark.parametrize('bg,rgb', [((30,30,30),'99;168;248'),((255,255,255),'164;205;251')])
def test_question_panel(monkeypatch, bg, rgb, capsys):
    monkeypatch.delenv('NO_COLOR', raising=False)
    monkeypatch.setenv('FORCE_COLOR','1')
    monkeypatch.setenv('COLORTERM','truecolor')
    monkeypatch.setenv('TERM','xterm-256color')
    c=Composer();c.reset('未发草稿');c.background=bg;c.palette=None
    c.active=nullcontext
    c.size=lambda:os.terminal_size((98,30))
    keys=iter(['down','tab',('text','只说金额'),'enter'])
    c.key=lambda timeout:next(keys)
    assert c.ask_question('你说的是哪件事？',[('秋季预算','当前'),('春季预算','搁置')])==(1,'只说金额')
    output=capsys.readouterr().out
    assert '› 2. 春季预算' in output and '48;2;'+rgb in output
    assert c.text=='未发草稿'


def test_question_cancel_and_paste():
    c=Composer();c.reset('保留');c.active=nullcontext
    c.size=lambda:os.terminal_size((28,9))
    c.draw_bottom=lambda *a,**kw:None
    keys=iter(['up','paste_start',('text','自行更正'),'paste_end','enter'])
    c.key=lambda timeout:next(keys)
    assert c.ask_question('哪项工作？',[('甲','当前')])==(1,'自行更正')
    keys=iter(['down','escape'])
    assert c.ask_question('哪项工作？',[('甲','当前')]) is None
    assert c.text=='保留'

import asyncio
from stat import S_IMODE
from httpx import ASGITransport, AsyncClient

from personal_ai.adapters.wechat import ClawBot
from personal_ai.domain.calls import ToolCall
from personal_ai.interfaces.http.api import create_app
from personal_ai.interfaces.wechat import WeChatConnector
from personal_ai.persistence.database import Store
from personal_ai.runtime import ModelTurn, RuntimeService, RuntimeStore
from personal_ai.runtime.context import ContextBudget


AUTH = {'Authorization': 'Bearer local-test'}
PREFIX = '/integrations/wechat'


class LocalModel:
    async def send(self, messages, tools):
        return ModelTurn(text='工程回放回复')


class TencentReplay:
    def __init__(self):
        self.calls = []
        self.sent = []

    async def request(self, origin, endpoint, **values):
        self.calls.append((origin, endpoint, values))
        if endpoint == 'get_bot_qrcode':
            assert values['body'] == {'local_token_list': []}
            return {'qrcode': 'fixture-code', 'qrcode_img_content': 'fixture-content'}
        if endpoint == 'get_qrcode_status':
            query = values['query']
            assert query['qrcode'] == 'fixture-code'
            if 'verify_code' not in query:
                return {'status': 'confirmed_but_need_verifycode'}
            assert query['verify_code'] == '123456'
            return {'status': 'confirmed', 'ilink_user_id': 'owner', 'ilink_bot_id': 'bot',
                    'bot_token': 'fake-credential', 'baseurl': 'https://ilinkai.weixin.qq.com/'}
        assert values['token'] == 'fake-credential'
        if endpoint == 'getupdates':
            await asyncio.sleep(0.01)
            item = {'message_type': 1, 'from_user_id': 'owner', 'message_id': 1,
                    'context_token': 'ctx', 'item_list': [{'type': 1, 'text_item': {'text': '测试文字'}}]}
            return {'ret': 0, 'get_updates_buf': 'next', 'msgs': [item, item, item | {'group_id': 'group'}]}
        assert endpoint == 'sendmessage'
        self.sent.append(values['body']['msg'])
        return {'ret': 0}


def test_shared_question(tmp_path):
    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    class Replay(TencentReplay):
        incoming = []

        async def request(self, origin, endpoint, **kwargs):
            if endpoint == 'getupdates':
                messages, self.incoming = self.incoming, []
                return {'msgs': messages}
            return await super().request(origin, endpoint, **kwargs)

        def receive(self, number, text):
            self.incoming.append({'message_type': 1, 'from_user_id': 'owner', 'message_id': number,
                                  'context_token': 'ctx', 'item_list': [{'type': 1, 'text_item': {'text': text}}]})

        async def wait_for_replies(self, count):
            async with asyncio.timeout(4):
                while len(self.sent) < count:
                    await asyncio.sleep(0.05)
            return [row['item_list'][0]['text_item']['text'] for row in self.sent]

    async def run():
        state, inbox = tmp_path / 'state', tmp_path / 'inbox'
        state.mkdir()
        inbox.mkdir()
        records = ProactiveChatRecords(Store(state / 'tickets.sqlite3'))
        records.user_activity(content='先讨论春季预算，金额583元')
        records.user_activity(content='现在讨论秋季预算，金额927元')
        prompts = []

        async def runner(prompt):
            prompts.append(prompt)
            if len(prompts) in (3,5,6,7,8):
                return '请确认：排版？\n1. 横版\n2. 竖版'
            return f'日常回复 {len(prompts)}'

        replay = Replay()
        service = RuntimeService(RuntimeStore(Store(state / 'runtime.sqlite3')), LocalModel)
        app = create_app(state, inbox, 'local-test', runner=runner, runtime_service=service,
                         wechat_client=replay, context_budget=ContextBudget(20000, 1000))
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app),
                                                               base_url='http://test', headers=AUTH) as client:
            share = f'{PREFIX}/sessions/main/share'
            assert (await client.put(share)).status_code == 409
            (await client.post(f'{PREFIX}/binding')).raise_for_status()
            (await client.post(f'{PREFIX}/binding/poll', json={'pin': '123456'})).raise_for_status()
            replay.receive(1, '原微信任务历史标记')
            assert '工程回放回复' in (await replay.wait_for_replies(1))[-1]
            shared = (await client.put(share)).raise_for_status().json()['session_id']
            records.change_session('new')
            records.user_activity(content='先讨论保密预算，密码DUMMY_ONLY')
            replay.receive(2,'上次那个预算怎么样了？')
            menu=(await replay.wait_for_replies(2))[-1]
            assert '1. 秋季预算' in menu and '2. 春季预算' in menu and '保密' not in menu, menu
            assert not prompts
            replay.receive(3,'选第二个，只回复金额')
            assert (await replay.wait_for_replies(3))[-1]=='日常回复 1'
            assert '583元' in prompts[-1] and '只回复金额' in prompts[-1] and '927元' not in prompts[-1]
            assert 'DUMMY_ONLY' not in prompts[-1] and '上次那个预算' in prompts[-1]
            replay.receive(4,'上次那个预算怎么样了？')
            assert '2. 春季预算' in (await replay.wait_for_replies(4))[-1]
            replay.receive(5,'取消')
            assert '已取消' in (await replay.wait_for_replies(5))[-1]
            assert len(prompts)==1
            replay.receive(6,'上次那个预算怎么样了？')
            await replay.wait_for_replies(6)
            replay.receive(7,'1')
            assert (await replay.wait_for_replies(7))[-1]=='日常回复 2'
            assert '927元' in prompts[-1] and '583元' not in prompts[-1]
            replay.receive(8,'讨论排版')
            assert '回复编号' in (await replay.wait_for_replies(8))[-1]
            replay.receive(9,'2')
            assert (await replay.wait_for_replies(9))[-1]=='日常回复 4'
            assert '2. 竖版' in prompts[-1]
            replay.receive(10,'再问一次')
            await replay.wait_for_replies(10)
            replay.receive(11,'取消')
            assert '已取消' in (await replay.wait_for_replies(11))[-1]
            replay.receive(12,'上次那个预算怎么样了？')
            await replay.wait_for_replies(12)
            replay.receive(13,'2')
            assert '回复编号' in (await replay.wait_for_replies(13))[-1]
            replay.receive(14,'选第二个，只说金额')
            await replay.wait_for_replies(14)
            assert '583元' in prompts[-1] and '927元' not in prompts[-1]
            assert '2. 竖版' in prompts[-1] and '只说金额' in prompts[-1]
            replay.receive(15,'横版')
            await replay.wait_for_replies(15)
            assert '583元' in prompts[-1] and '927元' not in prompts[-1]
            records.user_activity(content='电脑发来新问题', session_id=shared)
            replay.receive(16,'2')
            assert '原问题已过期' in (await replay.wait_for_replies(16))[-1]
            assert records.messages(session_id=shared)[-1]['content']=='电脑发来新问题'
            replay.receive(17,'上次那个预算怎么样了？')
            await replay.wait_for_replies(17)
            await client.delete(share)
            replay.receive(18,'2')
            await replay.wait_for_replies(18)
            assert len(prompts)==8
            await service.shutdown()
    asyncio.run(run())

@pytest.mark.parametrize('select', ['up', ('text', '3')])
def test_replacement_autofocus_and_separate_drafts(select):
    composer = Composer()
    composer.active = nullcontext
    composer.size = lambda: os.terminal_size((80, 24))
    frames = []
    composer.draw_bottom = lambda size, lines, cursor: frames.append(([line.plain for line in lines], cursor))
    keys = iter([select, 'enter', ('text', '2'), ('text', '027 年'), 'down', ('text', '补充'), 'up', 'enter'])
    composer.key = lambda timeout: next(keys)
    assert composer.ask_question('哪一项？', [('甲','当前'),('乙','搁置')]) == (2, '2027 年')
    lines, cursor = frames[1]
    assert cursor and any('输入新的要求，按 Enter 发送' in line for line in lines)

@pytest.mark.parametrize('response,keys,expected', [
    ('请确认：排版？\n1. 横版｜说明\n2. 竖版', ['up', ('text','改成方形'), 'enter'], '改成方形'),
    ('请确认：排版？\n1. /exit\n2. /delete', ['down', 'enter'], '我选第2项'),
    ('请确认：日期？', [('text','2'), ('text','027'), 'enter'], '2027'),
    ('请选择？\n1. 甲\n2. 乙', ['escape'], None),
    ('示例\n```\n问什么？\n1. 甲\n2. 乙\n```', [], None),
    ('清单\n1. 甲\n2. 乙', [], None),
])
def test_interactive_question_submission(monkeypatch, response, keys, expected):
    from personal_ai.interfaces.cli.chat import runtime_chat
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setattr(Composer, 'available', True)
    monkeypatch.setattr(Composer, 'active', lambda _: nullcontext())
    keys=iter(keys)
    monkeypatch.setattr(Composer, 'key', lambda *_: next(keys))
    monkeypatch.setattr(Composer, 'read', lambda *_: '/exit')
    calls=[]
    def call_api(path, *, method='GET', body=None, **kwargs):
        if path.startswith(('/runtime/models','/runtime/skills/diagnostics')):
            return {'skill_directories_with_invalid_names': []}
        if method == 'POST':
            assert path == '/runtime/tasks/7/followup'
            calls.append(body['prompt'])
            return {}
        assert path == '/runtime/tasks/7'
        return {'id': 7, 'mode':'interactive','status':'completed','result':'已完成' if calls else response}
    runtime_chat(call_api, 7)
    assert calls == ([expected] if expected else [])


def test_daily_answer_is_bound_once(tmp_path):
    from fastapi.testclient import TestClient
    state, inbox = tmp_path/'state', tmp_path/'inbox'
    state.mkdir()
    inbox.mkdir()
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return '请确认：选哪个？\n1. 白色\n2. 蓝色'
    app = create_app(state, inbox, 'local-test', runner=runner, context_budget=ContextBudget(20000,1000))
    with TestClient(app, headers=AUTH) as client:
        def ask(**data):
            return client.post('/daily-chat', json=data)
        question = ask(prompt='帮我选颜色').raise_for_status().json()['message_id']
        answer = dict(prompt='我选第2项', answer_to=question)
        assert ask(**answer).status_code == 200
        assert ask(**answer).status_code == 409
        assert len(calls)==2
        assert len(client.get('/daily-chat').json()['messages'])==4


def test_question_in_long_handoff(tmp_path):
    from fastapi.testclient import TestClient
    state, inbox = tmp_path/'state', tmp_path/'inbox'
    state.mkdir()
    inbox.mkdir()
    calls = []
    async def runner(prompt):
        calls.append(prompt)
        return {1:'请确认：场地？\n1. 大厅\n2. 展台', 2:'请确认：日期是几号？'}.get(len(calls),'已记录')
    app = create_app(state, inbox, 'local-test', runner=runner, context_budget=ContextBudget(20000,1000))
    with TestClient(app, headers=AUTH) as client:
        def ask(prompt, **data):
            return client.post('/daily-chat', json=dict(prompt=prompt, **data)).raise_for_status().json()['message_id']
        first = ask('讨论活动')
        second = ask('我选第2项，补充要求：简洁', answer_to=first)
        ask('12号', answer_to=second)
        for i in range(5):
            ask(f'接着聊 {i}')
        active = client.get('/daily-chat/work-options').json()['current']
        client.post('/daily-chat/work',json=dict(action='continue',source=active['id'],last=active['last'])).raise_for_status()
        ask('上次决定了什么')
        assert all(text in calls[-1] for text in ['2. 展台','我选第2项','日期是几号','12号'])
