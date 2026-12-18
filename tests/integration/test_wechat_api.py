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


def test_authenticated_qr_pin_poll_reply_restart_and_unbind(tmp_path):
    async def run():
        state, inbox = tmp_path / 'state', tmp_path / 'inbox'
        state.mkdir()
        inbox.mkdir()
        replay = TencentReplay()
        service = RuntimeService(RuntimeStore(Store(state / 'runtime.sqlite3')), LocalModel)
        app = create_app(state, inbox, 'local-test', runtime_service=service, wechat_client=replay)
        account = state / 'wechat' / 'account.json'
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.post(f'{PREFIX}/binding')).status_code == 401
            assert (await client.get(f'{PREFIX}/voice')).status_code == 401
            assert replay.calls == []
            assert (await client.post(f'{PREFIX}/binding', headers=AUTH)).json() == {'qr_content': 'fixture-content'}
            assert (await client.post(f'{PREFIX}/binding/poll', headers=AUTH, json={})).json()['status'] == 'need_verifycode'
            assert (await client.post(f'{PREFIX}/binding/poll', headers=AUTH, json={'pin': '123456'})).json()['status'] == 'confirmed'
            assert S_IMODE(account.stat().st_mode) == 0o600
            assert (await client.post(f'{PREFIX}/binding', headers=AUTH)).status_code == 409
            async with asyncio.timeout(3):
                while not replay.sent:
                    await asyncio.sleep(0.05)
            sent, = replay.sent
            assert sent['context_token'] == 'ctx'
            assert sent['to_user_id'] == 'owner'
            assert sent['item_list'][0]['text_item']['text'].endswith('工程回放回复')
            status = (await client.get(PREFIX, headers=AUTH)).json()
            summary = status.pop('summary')
            assert '总会话' in summary and '微信排队 0 条' in summary and '语音识别已关闭' in summary
            assert 'fake-credential' not in summary and 'owner' not in summary and 'ctx' not in summary
            assert status == {'bound': True, 'connection': 'connected', 'delivery_issues': []}
            assert (await client.get(f'{PREFIX}/voice', headers=AUTH)).json() == {'records': []}
            assert 'fake-credential' not in str(status)

        second = TencentReplay()
        replacement = RuntimeService(service.runtime, LocalModel)
        app = create_app(state, inbox, 'local-test', runtime_service=replacement, wechat_client=second)
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            async with asyncio.timeout(3):
                while (await client.get(PREFIX, headers=AUTH)).json()['connection'] != 'connected':
                    await asyncio.sleep(0.05)
            updates = next(values for _, endpoint, values in second.calls if endpoint == 'getupdates')
            assert updates['body']['get_updates_buf'] == 'next'
            assert second.sent == []
            assert (await client.delete(f'{PREFIX}/binding', headers=AUTH)).json() == {'unbound': True}
            assert not account.exists()
            assert not (await client.get(PREFIX, headers=AUTH)).json()['bound']

    asyncio.run(run())


def test_quoted_text_and_typing_protocol(tmp_path, monkeypatch):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        inputs, requests = [], []

        class HeldModel:
            async def send(self, messages, tools):
                inputs.append([message.content for message in messages if message.role == 'user'][-1])
                started.set()
                await release.wait()
                return ModelTurn(text='引用回放成功')

        def text(value):
            return {'type': 1, 'text_item': {'text': value}}

        class Replay:
            async def request(self, origin, endpoint, *, body, **kwargs):
                requests.append((endpoint, body))
                if endpoint == 'getupdates':
                    return {'msgs': [{
                        'message_type': 1, 'from_user_id': 'owner', 'message_id': 1,
                        'context_token': 'quote-context', 'item_list': [
                            text('解释这两段引用') | {'ref_msg': {'message_item': text('/new')}},
                            text('旧文件不用重发') | {'ref_msg': {'message_item': {'type': 4,
                                                                                'file_item': {'file_name': '旧文件'}}}},
                        ],
                    }]}
                if endpoint == 'getconfig':
                    return {'typing_ticket': 'test-ticket'}
                if endpoint == 'sendtyping' and body['status'] == 2:
                    raise TimeoutError('模拟撤销提示超时')
                return {'ret': 0}

        account = {'origin': 'https://ilinkai.weixin.qq.com', 'owner': 'owner', 'token': 'fake'}
        bot = ClawBot(tmp_path / 'unused.json', client=Replay())
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), HeldModel)
        connector = bot.connector = WeChatConnector(service, bot)
        connector.bind('owner', 'owner')
        monkeypatch.setattr(bot, 'credentials', lambda _: account)
        bot.status = await bot.poll_once(connector.binding(), account)
        await bot.sync_typing()
        assert [endpoint for endpoint, _ in requests] == ['getupdates']
        receipt, = await connector.process_pending()
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert connector.binding()['selection'] == 'main'
            prompt, = inputs
            assert prompt.startswith('解释这两段引用\n旧文件不用重发')
            assert '"/new"' in prompt and '微信未提供可读的引用内容' in prompt
            await bot.sync_typing()
            await bot.sync_typing()
            assert requests[1:] == [
                ('getconfig', {'ilink_user_id': 'owner', 'context_token': 'quote-context'}),
                ('sendtyping', {'ilink_user_id': 'owner', 'typing_ticket': 'test-ticket', 'status': 1}),
            ]
            with monkeypatch.context() as patch:
                patch.setattr(service, 'pending_web_requests', lambda: [{'task_id': receipt.task_id}])
                await bot.sync_typing()
                assert requests[-1] == ('sendtyping', {'ilink_user_id': 'owner', 'typing_ticket': 'test-ticket', 'status': 2})
            await bot.sync_typing()
            assert requests[-1][1]['status'] == 1
        finally:
            release.set()
        await service.wait(receipt.task_id)
        await bot.sync_typing()
        assert requests[-1][1]['status'] == 2
        assert await connector.sync_replies() == 1
        assert requests[-1][0] == 'sendmessage'
        await service.shutdown()

    asyncio.run(run())



def test_native_tool_progress_is_opt_in_and_does_not_duplicate_uncertain_sends(tmp_path, monkeypatch):
    from personal_ai.interfaces.wechat import WeChatInbound

    async def run():
        sent = []

        class Replay:
            responses = {}

            async def request(self, origin, endpoint, *, body, **kwargs):
                assert endpoint == 'sendmessage'
                sent.append(body['msg'])
                kind = sent[-1]['item_list'][0]['type']
                return self.responses.get(kind, {'ret': 0})

        replay = Replay()
        bot = ClawBot(tmp_path / 'unused.json', client=replay)
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), LocalModel)
        connector = bot.connector = WeChatConnector(service, bot)
        connector.bind('owner', 'owner')
        monkeypatch.setattr(bot, 'credentials', lambda _: {'origin': 'https://ilinkai.weixin.qq.com',
                                                           'owner': 'owner', 'token': 'fake'})

        def receive(number, text):
            return connector.receive(WeChatInbound(str(number), 'owner', 'owner', text, context_token=f'ctx-{number}'))

        async def run_case(number, expected_types):
            sent.clear()
            receive(number, '回放任务')
            receipt, = await connector.process_pending()
            await service.wait(receipt.task_id)
            tool_id = service.runtime.record_tool_call(receipt.task_id, receipt.session_id,
                                                        ToolCall(f'fixture-{number}', 'web_fetch'), status='ok')
            await connector.sync_replies()
            items = [message['item_list'][0] for message in sent]
            assert [item['type'] for item in items] == expected_types
            assert all(message['context_token'] == f'ctx-{number}' for message in sent)
            if expected_types[0] == 11:
                assert items[0]['tool_call_start_item'] == {'tool_name': 'web_fetch', 'tool_call_id': str(tool_id)}
                result = next(item for item in items if item['type'] == 12)
                assert result['tool_call_result_item'] == (items[0]['tool_call_start_item'] | {'status': 'completed'})
            assert items[-1]['text_item']['text'].endswith('工程回放回复')
            assert await connector.sync_replies() == 0

        try:
            await run_case(1, [1, 1, 1])
            assert receive(2, '试用原生工具进度').status == 'notice'
            await connector.sync_replies()
            replay.responses = {11: {}, 12: {}}
            await run_case(3, [11, 12, 1])
            replay.responses = {11: {'ret': -1}, 12: {'ret': 'invalid'}}
            await run_case(4, [11, 1, 12, 1])
            issues = [row['status'] for row in connector.outbound() if row['kind'] == 'tool']
            assert issues == ['unknown']
            assert receive(5, '恢复文字工具进度').status == 'notice'
            await connector.sync_replies()
            await run_case(6, [1, 1, 1])
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_wechat_inbox_media_round_trip(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    from personal_ai.adapters import wechat_media
    from personal_ai.application.inbox_archive import InboxArchive

    content = b'\x89PNG\r\n\x1a\nfixture'
    cdn_posts, sent = [], []

    class Response(BytesIO):
        status = 200
        headers = {'x-encrypted-param': 'outbound-reference'}

    def open_cdn(request, timeout):
        assert request.full_url.startswith(wechat_media.CDN_BASE + '/')
        assert request.get_header('Authorization') is None
        if request.get_method() == 'GET':
            return Response(content)
        cdn_posts.append(request.data)
        return Response()

    monkeypatch.setattr(wechat_media, 'build_opener', lambda _: SimpleNamespace(open=open_cdn))

    class Replay:
        inline = False

        async def request(self, origin, endpoint, *, body, **kwargs):
            if endpoint == 'getupdates':
                item = {'message_type': 1, 'from_user_id': 'owner', 'message_id': 1,
                        'context_token': 'ctx', 'item_list': [{'type': 2, 'image_item': {
                            'media': {'encrypt_query_param': 'inbound-reference'}}}]}
                if self.inline:
                    item['message_id'] = 7
                    item['item_list'].append({'type': 1, 'text_item': {'text': '用 DeepSeek 看这张图：是什么颜色？'}})
                return {'msgs': [item, item]}
            if endpoint == 'getuploadurl':
                assert (body['media_type'], body['rawsize']) in {(1, len(content)), (3, len(b'fixed file version'))}
                return {'upload_param': 'outbound-slot'}
            assert endpoint == 'sendmessage'
            sent.append(body['msg']['item_list'][0])
            return {'ret': 0}

    async def run():
        from hashlib import sha256
        from personal_ai.interfaces.wechat import WeChatInbound

        db = Store(tmp_path / 'runtime.sqlite3')
        root = tmp_path / 'inbox'
        root.mkdir()
        inbox = InboxArchive(root, db)
        account = {'origin': 'https://ilinkai.weixin.qq.com', 'owner': 'owner', 'token': 'fake'}
        replay = Replay()
        bot = ClawBot(tmp_path / 'unused.json', client=replay, inbox=inbox)
        service = RuntimeService(RuntimeStore(db), LocalModel)
        connector = bot.connector = WeChatConnector(service, bot, prepare_image=lambda generation, name, _: bot.prepare_image(generation, name))
        connector.bind('owner', 'owner')
        monkeypatch.setattr(bot, 'credentials', lambda _: account)
        assert await bot.poll_once(connector.binding(), account) == 'connected'
        assert await connector.sync_replies() == 1
        name = '微信图片-1-1.png'
        assert name in sent[0]['text_item']['text']
        assert len(list(root.rglob('*.png'))) == 1
        connector.receive(WeChatInbound('2', 'owner', 'owner', f'把 {name} 发给我', context_token='ctx'))
        assert await connector.sync_replies() == 1
        image = sent[1]['image_item']
        assert image['media']['encrypt_query_param'] == 'outbound-reference'
        assert wechat_media._decrypt(cdn_posts[0], image['media']) == content
        connector.receive(WeChatInbound('3', 'owner', 'owner', f'用 DeepSeek 看图片「{name}」：描述图片', context_token='ctx'))
        receipt, = await connector.process_pending()
        await service.wait(receipt.task_id)
        user = next(message for message in service.runtime.messages(receipt.session_id) if message.role == 'user')
        assert user.content == '描述图片' and user.images[0].mime_type == 'image/png'
        assert await connector.sync_replies() == 1
        call = service.runtime.record_tool_call(receipt.task_id, receipt.session_id,
                                               ToolCall('fixture', 'write'), status='ok')
        artifact = service.runtime.record_artifact(receipt.task_id, receipt.session_id, kind='runtime_file', format='text',
                                                  content_ref='fixture://snapshot')
        payload = b'fixed file version'
        with db.session() as cursor:
            cursor.execute('INSERT INTO runtime_file_snapshots VALUES (?,?,?,?,?)',
                           (artifact['id'], call, '/test/report.txt', sha256(payload).hexdigest(), payload))
        connector.receive(WeChatInbound('4', 'owner', 'owner', f'把本任务产物 {artifact["id"]} 发给我', context_token='ctx'))
        assert await connector.sync_replies() == 1
        assert sent[-1]['file_item']['file_name'] == 'report.txt'
        assert wechat_media._decrypt(cdn_posts[-1], sent[-1]['file_item']['media']) == payload
        connector.receive(WeChatInbound('5', 'owner', 'owner', '新建一个会话', context_token='ctx'))
        connector.receive(WeChatInbound('6', 'owner', 'owner', f'回传本任务产物 {artifact["id"]}', context_token='ctx'))
        assert await connector.sync_replies() == 2
        assert '没有找到当前会话' in sent[-1]['text_item']['text']
        replay.inline = True
        assert await bot.poll_once(connector.binding(), account) == 'connected'
        inline, = await connector.process_pending()
        await service.wait(inline.task_id)
        user = next(message for message in service.runtime.messages(inline.session_id) if message.role == 'user')
        assert user.content == '是什么颜色？' and user.images[0].mime_type == 'image/png'
        await service.shutdown()

    asyncio.run(run())


def test_wechat_proactive_reply_reuses_independent_history(tmp_path):
    state, inbox = tmp_path / 'state', tmp_path / 'inbox'
    state.mkdir()
    inbox.mkdir()
    prompts = []

    async def runner(prompt):
        prompts.append(prompt)
        return '日常模型回放'

    class Replay(TencentReplay):
        async def request(self, origin, endpoint, **kwargs):
            if endpoint == 'getupdates':
                def message(number, text):
                    return {'message_type': 1, 'from_user_id': 'owner', 'message_id': number,
                            'context_token': 'ctx', 'item_list': [{'type': 1, 'text_item': {'text': text}}]}
                return {'msgs': [message(1, '打开主动聊天'), message(2, '微信主动聊天测试标记'), message(3, '回到总会话')]}
            return await super().request(origin, endpoint, **kwargs)

    from personal_ai.persistence.repositories.proactive_chat import ProactiveChatRecords

    ProactiveChatRecords(Store(state / 'tickets.sqlite3')).user_activity(content='电脑总会话私有标记')
    replay = Replay()
    service = RuntimeService(RuntimeStore(Store(state / 'runtime.sqlite3')), LocalModel)
    async def run():
        app = create_app(state, inbox, 'local-test', runner=runner, runtime_service=service,
                         wechat_client=replay, context_budget=ContextBudget(20000, 1000))
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app),
                                                               base_url='http://test', headers=AUTH) as client:
            (await client.post(f'{PREFIX}/binding')).raise_for_status()
            (await client.post(f'{PREFIX}/binding/poll', json={'pin': '123456'})).raise_for_status()
            async with asyncio.timeout(4):
                while len(replay.sent) < 3:
                    await asyncio.sleep(0.05)
            texts = [row['item_list'][0]['text_item']['text'] for row in replay.sent]
            assert '[主动聊天]\n日常模型回放' in texts
            assert '微信主动聊天测试标记' in prompts[-1] and '电脑总会话私有标记' not in prompts[-1]
            assert (await client.get('/proactive-chat/session')).json()['id'] is not None

    asyncio.run(run())


def test_daily_main_share_pins_history_and_revokes_access(tmp_path):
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
        records.user_activity(content='预先共享的历史标记')
        prompts = []

        async def runner(prompt):
            prompts.append(prompt)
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
            listed = (await client.get(f'{PREFIX}/sessions')).json()['message']
            assert '总会话（当前）' in listed and '微信任务会话' in listed
            replay.receive(20, '打开微信任务会话')
            replay.receive(21, '回到总会话')
            assert (await replay.wait_for_replies(3))[-2:] == ['已切换到 微信任务会话。', '已切换到 总会话。']
            records.change_session('new')
            records.user_activity(content='未共享的另一个电脑会话标记')
            replay.receive(2, '来自微信的共享消息')
            replay.receive(2, '来自微信的共享消息')
            assert (await replay.wait_for_replies(4))[-1] == '日常回复 1'
            assert '预先共享的历史标记' in prompts[-1] and '未共享的另一个电脑会话标记' not in prompts[-1]
            assert '原微信任务历史标记' not in prompts[-1]
            history = (await client.get('/daily-chat', params={'session_id': shared})).json()['messages']
            assert [row['content'] for row in history] == ['预先共享的历史标记', '来自微信的共享消息', '日常回复 1']
            assert records.messages()[-1]['content'] == '未共享的另一个电脑会话标记'

            records.change_session('open', shared)
            (await client.post('/daily-chat', json={'prompt': '来自电脑的共享消息'})).raise_for_status()
            assert '来自微信的共享消息' in prompts[-1] and len(replay.sent) == 4
            records.change_session('archive')
            replay.receive(3, '归档后的消息')
            assert '重新共享' in (await replay.wait_for_replies(5))[-1] and len(prompts) == 2
            (await client.delete(share)).raise_for_status()
            replay.receive(4, '撤回后的消息')
            assert '工程回放回复' in (await replay.wait_for_replies(6))[-1]
            assert len(prompts) == 2
            await service.wait(1)
            await service.shutdown()

    asyncio.run(run())


def test_wechat_voice_opt_in_dedup_and_runtime_reply(tmp_path, monkeypatch):
    import os

    from personal_ai.interfaces.wechat import WeChatInbound

    async def run():
        calls, sent = [], []

        class Voice:
            timeout = False

            async def transcribe(self, data, *, on_dispatch):
                calls.append(('asr', data))
                on_dispatch(1.25)
                return '语音工程标记'

            async def synthesize(self, text, *, on_dispatch):
                calls.append(('tts', text))
                on_dispatch(len(text))
                if self.timeout:
                    raise TimeoutError('fixture synthesis timeout')
                return b'synthetic-audio'

        async def download(media):
            return b'voice-fixture'

        async def upload(client, account, name, data, kind):
            assert (name, data, kind) == ('Outpost朗读.wav', b'synthetic-audio', 4)
            return {'type': 4, 'file_item': {'file_name': name}}

        class Replay:
            timeout = False

            async def request(self, origin, endpoint, *, body, **kwargs):
                assert endpoint == 'sendmessage'
                if self.timeout:
                    raise TimeoutError('fixture send timeout')
                sent.append(body['msg']['item_list'][0])
                return {'ret': 0}

        replay = Replay()
        bot = ClawBot(tmp_path / 'unused.json', client=replay, media_download=download, media_upload=upload)
        bot.voice = Voice()
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), LocalModel)
        connector = bot.connector = WeChatConnector(service, bot)
        connector.bind('owner', 'owner')
        monkeypatch.setattr(bot, 'credentials', lambda _: {'origin': 'https://ilinkai.weixin.qq.com',
                                                           'owner': 'owner', 'token': 'fake'})
        audio = [{'media': {'encrypt_query_param': 'voice'}}]
        await bot._receive_voice(connector.binding(), 1, 'ctx', audio)
        assert calls == []
        connector.receive(WeChatInbound('2', 'owner', 'owner', '开启微信语音识别', context_token='ctx'))
        await bot._receive_voice(connector.binding(), 3, 'ctx', audio)
        await bot._receive_voice(connector.binding(), 3, 'ctx', audio)
        assert calls == [('asr', b'voice-fixture')]
        receipt, = await connector.process_pending()
        await service.wait(receipt.task_id)
        await connector.sync_replies()
        for number in ('4', '5'):
            connector.receive(WeChatInbound(number, 'owner', 'owner', '朗读上一条回复', context_token='ctx'))
            await connector.sync_replies()
        assert calls[-1] == ('tts', '工程回放回复') and len(calls) == 2
        assert sent[-1]['type'] == sent[-2]['type'] == 4
        cached, tts, asr = connector.voice_usage()
        assert (cached['status'], cached['quantity'], cached['delivery']) == ('cached', 0, 'sent')
        assert (tts['status'], tts['quantity'], tts['delivery']) == ('completed', len('工程回放回复'), 'sent')
        assert (asr['status'], asr['quantity'], asr['task_id']) == ('completed', 1.25, receipt.task_id)
        incoming, = list((bot.path.parent / 'voice').glob('*.audio'))
        synthesized, = list((bot.path.parent / 'voice').glob('*.wav'))
        assert incoming.read_bytes() == b'voice-fixture'
        replay.timeout = True
        connector.receive(WeChatInbound('6', 'owner', 'owner', '朗读上一条回复', context_token='ctx'))
        assert await connector.sync_replies() == 0
        assert (connector.voice_usage()[0]['status'], connector.voice_usage()[0]['delivery']) == ('cached', 'unknown')
        assert synthesized.exists() and len(calls) == 2
        replay.timeout = False
        os.utime(incoming, (0, 0))
        os.utime(synthesized, (0, 0))
        bot.expire_voice()
        assert not incoming.exists() and not synthesized.exists()
        bot.voice.timeout = True
        connector.receive(WeChatInbound('7', 'owner', 'owner', '朗读上一条回复', context_token='ctx'))
        await connector.sync_replies()
        assert sent[-1]['type'] == 1
        assert (connector.voice_usage()[0]['status'], connector.voice_usage()[0]['delivery']) == ('unknown', None)
        assert await connector.unbind()
        assert connector.voice_usage() == []
        await service.shutdown()

    asyncio.run(run())


def test_wechat_real_silk_conversion_and_deepseek_contract(monkeypatch):
    import json
    from io import BytesIO
    import wave

    from personal_ai.adapters.wechat_voice import WeChatVoice

    async def run():
        process = await asyncio.create_subprocess_exec(
            'node_modules/node/bin/node', '--input-type=module', '-e',
            "import {encode} from 'silk-wasm'; process.stdout.write((await encode(Buffer.alloc(6400), 16000)).data);",
            stdout=asyncio.subprocess.PIPE,
        )
        silk, _ = await asyncio.wait_for(process.communicate(), 10)
        assert process.returncode == 0
        wav = await WeChatVoice._decode_silk(silk)
        with wave.open(BytesIO(wav)) as stream:
            assert (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) == (16000, 1, 2)
            assert stream.getnframes() > 0
        voice = WeChatVoice()

        async def replay(operation, body, content_type, limit):
            if operation == 'asr':
                assert content_type.startswith('multipart/form-data; boundary=') and wav in body
                return b'{"text":"fixture","duration_ms":200}'
            assert operation == 'tts' and content_type == 'application/json'
            assert json.loads(body) == {'text': '测试', 'voice_id': 'stella', 'format': 'wav'}
            return wav

        monkeypatch.setattr(voice, '_request', replay)
        assert await voice.transcribe(wav) == 'fixture'
        assert await voice.synthesize('测试') == wav

    asyncio.run(run())


def test_wechat_document_requires_desktop_approval_and_pins_version(tmp_path, monkeypatch):
    from time import time

    import pytest

    from personal_ai.application.inbox_archive import InboxArchive
    from personal_ai.interfaces.wechat import WeChatInbound
    from personal_ai.persistence.database import StateConflict

    async def run():
        calls, sent = [], []

        class Replay:
            async def request(self, origin, endpoint, *, body, **kwargs):
                assert endpoint == 'sendmessage'
                sent.append(body['msg']['item_list'][0]['text_item']['text'])
                return {'ret': 0}

        class Documents:
            async def upload(self, key, suffix, purpose, data):
                calls.append(('upload', suffix, purpose, data))
                return f'file-fixture-{len(calls)}', int(time()) + 600, 1

            async def answer(self, key, file_id, question):
                calls.append(('answer', file_id, question))
                return '文档回放依据', {'total_tokens': 17}

            async def delete(self, key, file_id):
                calls.append(('delete', file_id))
                if file_id != 'file-fixture-1':
                    raise TimeoutError('fixture timeout')

        monkeypatch.setenv('DEEPSEEK_API_KEY', 'local-fixture-key')
        db = Store(tmp_path / 'runtime.sqlite3')
        root = tmp_path / 'inbox'
        root.mkdir()
        inbox = InboxArchive(root, db)
        bot = ClawBot(tmp_path / 'state' / 'wechat' / 'account.json', client=Replay(), inbox=inbox)
        bot.document_client = Documents()
        service = RuntimeService(RuntimeStore(db), LocalModel, max_turns=4)
        connector = bot.connector = WeChatConnector(service, bot, documents=bot)
        generation = connector.bind('owner', 'owner')
        monkeypatch.setattr(bot, 'credentials', lambda _: {'origin': 'https://ilinkai.weixin.qq.com',
                                                           'owner': 'owner', 'token': 'fake'})
        inbox.receive_wechat('报告.pdf', b'fake pdf', f'{generation}:1:0')

        def receive(number, text):
            return connector.receive(WeChatInbound(str(number), 'owner', 'owner', text, context_token='ctx'))

        assert receive(0, '微信里能做什么？').status == 'notice'
        await connector.sync_replies()
        assert '读文档' in sent[-1]
        assert connector.receive(WeChatInbound('2', 'owner', 'owner', '读这份文档（图文）：首图说了什么？',
                                               context_token='ctx', intake_notice='已保存到 Inbox · 报告.pdf',
                                               attachment=('document', '报告.pdf'))).status == 'notice'
        await connector.process_document()
        assert calls == []
        request, = connector.document_requests()
        assert request['bytes'] == 8 and request['purpose'] == 'rich_layout_recognition'
        original_number = request['input_id']
        with pytest.raises(StateConflict):
            connector.decide_document(request['input_id'], approved=True, digest='0' * 64)
        connector.decide_document(request['input_id'], approved=True, digest=request['digest'])
        receive(3, '新建一个会话')
        await connector.process_document()
        assert [call[0] for call in calls] == ['upload', 'answer']
        first, = await connector.process_pending()
        await service.wait(first.task_id)
        assert service.runtime.model_call_progress(first.session_id) == (2, 1)
        user = next(message for message in service.runtime.messages(first.session_id) if message.role == 'user')
        assert '文档回放依据' in user.content and '首图说了什么？' in user.content
        assert connector.binding()['selection'] != 'main'
        receive(30, f'删除云文件 {original_number}')
        await connector.process_document()
        assert [call[0] for call in calls] == ['upload', 'answer']
        receive(4, '回到总会话')
        receive(5, '读文档（图文）「报告.pdf」：第二个问题？')
        request, = connector.document_requests()
        connector.decide_document(request['input_id'], approved=True, digest=request['digest'])
        await connector.process_document()
        assert [call[0] for call in calls] == ['upload', 'answer', 'answer']
        followup, = await connector.process_pending()
        await service.wait(followup.task_id)
        assert service.runtime.model_call_progress(first.session_id) == (4, 2)
        receive(60, '读文档「报告.pdf」：不要上传。')
        assert not connector.document_requests()
        receive(6, '读文档「报告.pdf」：再解释一下结论。')
        request, = connector.document_requests()
        connector.decide_document(request['input_id'], approved=True, digest=request['digest'])
        await connector.process_document()
        assert [call[0] for call in calls] == ['upload', 'answer', 'answer']
        for source in (7, 8):
            receive(source, f'请撤下 DeepSeek 云端文件申请 #{original_number}。')
        await connector.process_document()
        receive(9, f'删除云文件 {original_number}')
        await connector.process_document()
        assert calls[-1] == ('delete', 'file-fixture-1') and len(calls) == 4
        assert bot.document_bytes(generation, '报告.pdf') == b'fake pdf'
        await connector.sync_replies()
        assert any('当前会话没有这个编号' in message for message in sent)
        assert any('本机附件仍保留' in message for message in sent)
        assert any('正在等待删除' in message for message in sent)

        # A fresh upload may proceed after confirmed deletion. An uncertain
        # deletion blocks reuse without automatically repeating the deletion.
        service.max_turns = 12
        service.extend_model_budget(first.task_id, expected_total=4, total_limit=12)
        receive(10, '读文档（图文）「报告.pdf」：第三个问题？')
        request, = connector.document_requests()
        connector.decide_document(request['input_id'], approved=True, digest=request['digest'])
        await connector.process_document()
        assert [call[0] for call in calls[-2:]] == ['upload', 'answer']
        for source in (11, 12):
            receive(source, f'删除云文件 {request["input_id"]}')
            await connector.process_document()
        assert [call[0] for call in calls].count('delete') == 2
        receive(13, '读文档（图文）「报告.pdf」：删除未确认时的提问？')
        request, = connector.document_requests()
        connector.decide_document(request['input_id'], approved=True, digest=request['digest'])
        await connector.process_document()
        assert [call[0] for call in calls].count('upload') == 2
        await connector.sync_replies()
        assert any('云端删除状态未确认' in message for message in sent)
        await service.shutdown()

    asyncio.run(run())


def test_desktop_document_approval_api(tmp_path, monkeypatch):
    from hashlib import sha256

    from personal_ai.interfaces.wechat import WeChatInbound

    async def run():
        state, inbox = tmp_path / 'state', tmp_path / 'inbox'
        state.mkdir()
        inbox.mkdir()
        created = []

        class CaptureConnector(WeChatConnector):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        monkeypatch.setattr('personal_ai.interfaces.http.api.WeChatConnector', CaptureConnector)
        service = RuntimeService(RuntimeStore(Store(state / 'runtime.sqlite3')), LocalModel)
        launch, archive = tmp_path / 'workspace', tmp_path / 'archive'
        launch.mkdir()
        archive.mkdir()
        app = create_app(state, inbox, 'local-test', runtime_service=service, wechat_client=TencentReplay(),
                         launch_directory=launch, project_archive_root=archive)
        async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            connector, = created
            generation = connector.bind('owner', 'owner')
            payload = b'synthetic data'
            connector.documents.inbox.receive_wechat('测试.pdf', payload, f'{generation}:1:0')
            for number in ('20', '21'):
                connector.receive(WeChatInbound(number, 'owner', 'owner', '读文档「测试.pdf」：讲了什么？'))
            route = f'{PREFIX}/files'
            assert (await client.get(route)).status_code == 401
            first, second = (await client.get(route, headers=AUTH)).json()['requests']
            target = f'{route}/{first["input_id"]}'
            assert first['digest'] == sha256(payload).hexdigest()
            assert (await client.post(target, headers=AUTH, json={'approved': True, 'digest': '0' * 64})).status_code == 409
            approval = {'approved': True, 'digest': first['digest']}
            assert (await client.post(target, headers=AUTH, json=approval)).json() == {'approved': True}
            assert (await client.post(target, headers=AUTH, json=approval)).status_code == 409
            assert (await client.post(f'{route}/{second["input_id"]}', headers=AUTH,
                                      json={'approved': False})).json() == {'approved': False}
            assert (await client.get(route, headers=AUTH)).json() == {'requests': []}

    asyncio.run(run())


def test_scheduled_report_delivery_requires_a_current_task_grant(tmp_path, monkeypatch):
    from time import time

    from personal_ai.interfaces.wechat import WeChatInbound
    from personal_ai.policy.permissions import PermissionBroker

    async def run():
        state, inbox, project = (tmp_path / name for name in ('state', 'inbox', 'project'))
        for path in (state, inbox, project):
            path.mkdir()
        report = '工程测试简报' * 80
        model_inputs = []
        uploaded = []

        class ReportModel:
            async def send(self, messages, tools):
                model_inputs.append(messages[-1].content)
                return ModelTurn(text=report)

        async def upload(client, account, name, data, kind):
            uploaded.append((name, data, kind))
            return {'type': 4, 'file_item': {'file_name': name}}

        class Replay(TencentReplay):
            fail = None

            async def request(self, origin, endpoint, **values):
                if endpoint == 'getupdates':
                    await asyncio.sleep(.01)
                    return {'ret': 0, 'get_updates_buf': 'next', 'msgs': []}
                result = await super().request(origin, endpoint, **values)
                if endpoint == 'sendmessage' and self.fail:
                    if self.fail == 'unknown':
                        raise TimeoutError
                    return {'ret': -1}
                return result

        bots = []

        def replay_bot(*args, **kwargs):
            bot = ClawBot(*args, media_upload=upload, **kwargs)
            bots.append(bot)
            return bot

        monkeypatch.setattr('personal_ai.interfaces.http.api.ClawBot', replay_bot)
        runtime = RuntimeStore(Store(state / 'runtime.sqlite3'))
        service = RuntimeService(runtime, ReportModel, permission_factory=PermissionBroker)
        replay = Replay()
        app = create_app(state, inbox, 'local-test', runtime_service=service, wechat_client=replay)
        try:
            async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                await client.post(f'{PREFIX}/binding', headers=AUTH)
                assert (await client.post(f'{PREFIX}/binding/poll', headers=AUTH, json={'pin': '123456'})).json()['status'] == 'confirmed'
                connector = bots[0].connector
                handle = await service.submit('测试项目跟进', project_path=project)
                task_id = handle.task_id
                await service.wait(task_id)
                due = time()
                runtime.set_project_schedule(task_id, interval_seconds=20, due_at=due, repetitions=8)

                async def run_due(period):
                    await service.dispatch_project_schedules(due + period * 20, validate_model=lambda _: None)
                    await service.wait(task_id)

                def context(number, text='有哪些会话'):
                    connector.receive(WeChatInbound(str(number), 'owner', 'owner', text, context_token=f'context-{number}'))

                endpoint = f'{PREFIX}/reports/{task_id}'
                context(1)
                await connector.sync_replies()
                replay.sent.clear()
                await run_due(0)
                assert await connector.sync_replies() == 0
                assert (await client.get(endpoint)).status_code == 401
                settings = (await client.get(endpoint, headers=AUTH)).json()
                grant = {key: settings[key] for key in ('generation', 'revision')}
                assert (await client.put(endpoint, headers=AUTH, json=grant | {'confirmed': False})).status_code == 422
                assert (await client.put(endpoint, headers=AUTH, json=grant | {'confirmed': True})).json() == {'active': True}
                assert await connector.sync_replies() == 0
                await run_due(1)
                assert await connector.sync_replies() == 1
                assert await connector.sync_replies() == 0
                current, = (await client.get(endpoint, headers=AUTH)).json()['deliveries']
                number = current['artifact_id']
                text = replay.sent[-1]['item_list'][0]['text_item']['text']
                assert f'任务 #{task_id} · 定时简报 #{number}' in text and report not in text
                assert current['status'] == 'sent'
                context(2, f'麻烦把简报 #{number} 的全文发给我')
                await connector.sync_replies()
                assert uploaded == [(f'Outpost简报-{number}.txt', report.encode(), 4)]
                assert len(model_inputs) == 3

                replay.fail = 'rejected'
                await run_due(2)
                await connector.sync_replies()
                assert (await client.get(endpoint, headers=AUTH)).json()['deliveries'][0]['status'] == 'retry'
                before = len(replay.sent)
                await connector.sync_replies()
                assert len(replay.sent) == before
                replay.fail = None
                context(3)
                await connector.sync_replies()
                previous, retried = replay.sent[before - 1], replay.sent[-1]
                assert retried['client_id'] == previous['client_id']
                assert retried['item_list'] == previous['item_list']
                assert retried['context_token'] == 'context-3'
                assert len(model_inputs) == 4

                replay.fail = 'unknown'
                await run_due(3)
                await connector.sync_replies()
                assert (await client.get(endpoint, headers=AUTH)).json()['deliveries'][0]['status'] == 'unknown'
                replay.fail = None
                context(4)
                await connector.sync_replies()
                assert (await client.get(endpoint, headers=AUTH)).json()['deliveries'][0]['attempts'] == 1
                assert (await client.delete(endpoint, headers=AUTH)).json() == {'active': False}
                context(5, f'把简报 #{number} 全文发给我')
                await connector.sync_replies()
                assert len(uploaded) == 1
                await run_due(4)
                assert await connector.sync_replies() == 0

                assert (await client.put(endpoint, headers=AUTH, json=grant | {'confirmed': True})).status_code == 200
                await run_due(5)
                with runtime.store.session() as db:
                    db.execute("UPDATE runtime_events SET created_at='2000-01-01T00:00:00+00:00' WHERE id=(SELECT MAX(id) FROM runtime_events WHERE task_id=? AND type='project_schedule_result')", (task_id,))
                assert await connector.sync_replies() == 0
                assert (await client.get(endpoint, headers=AUTH)).json()['deliveries'][0]['status'] == 'expired'
                await run_due(6)
                assert connector._claim_report() is not None
                # Restart while the provider response is unresolved.
                recovered = WeChatConnector(service, connector.transport)
                assert recovered.report_settings(task_id)['deliveries'][0]['status'] == 'unknown'
                assert await recovered.sync_replies() == 0

                await client.delete(f'{PREFIX}/binding', headers=AUTH)
                await client.post(f'{PREFIX}/binding', headers=AUTH)
                await client.post(f'{PREFIX}/binding/poll', headers=AUTH, json={'pin': '123456'})
                assert (await client.put(endpoint, headers=AUTH, json=grant | {'confirmed': True})).status_code == 409
                context(6)
                await connector.sync_replies()
                await run_due(7)
                assert await connector.sync_replies() == 0
        finally:
            await service.shutdown()

    asyncio.run(run())


def test_wechat_invalid_text_ack_is_never_success_or_automatically_retried(tmp_path, monkeypatch):
    from personal_ai.interfaces.wechat import WeChatInbound

    class Replay:
        calls = 0

        async def request(self, *args, **kwargs):
            self.calls += 1
            return {'ret': False}

    async def run():
        replay = Replay()
        bot = ClawBot(tmp_path / 'account.json', client=replay)
        monkeypatch.setattr(bot, 'credentials', lambda _: {'origin': 'https://ilinkai.weixin.qq.com',
                                                           'owner': 'owner', 'token': 'fake'})
        service = RuntimeService(RuntimeStore(Store(tmp_path / 'runtime.sqlite3')), LocalModel)
        connector = bot.connector = WeChatConnector(service, bot)
        connector.bind('owner', 'owner')
        connector.receive(WeChatInbound('1', 'owner', 'owner', '/status', context_token='ctx'))
        assert await connector.sync_replies() == 0
        assert connector.outbound()[0]['status'] == 'unknown'
        assert await connector.sync_replies() == 0 and replay.calls == 1
        await service.shutdown()

    asyncio.run(run())


def test_work_hub_shared_task_confirmation_runs_only_selected_task(tmp_path, monkeypatch):
    from personal_ai.interfaces.wechat import WeChatInbound
    async def run():
        state, inbox = tmp_path / 'state', tmp_path / 'inbox'
        state.mkdir()
        inbox.mkdir()
        service = RuntimeService(RuntimeStore(Store(state / 'runtime.sqlite3')), LocalModel)
        connectors = []
        original = WeChatConnector.__init__
        def capture(self, *args, **kwargs):
            original(self, *args, **kwargs)
            connectors.append(self)
        monkeypatch.setattr(WeChatConnector, '__init__', capture)
        app = create_app(state, inbox, 'local-test', runtime_service=service, wechat_client=TencentReplay())
        async with app.router.lifespan_context(app):
            connector, = connectors
            connector.bind('owner', 'owner')
            hidden = await service.submit('电脑私有材料', start_paused=True)
            shared = await service.submit('已共享的任务', start_paused=True)
            connector.share_session(shared.task_id)
            def receive(n, text):
                return connector.receive(WeChatInbound(str(n),'owner','owner',text,context_token='ctx'))
            receive(1, '继续工作')
            assert service.status(shared.task_id)['status'] == 'paused'
            receive(2, '确认操作 1-1')
            await connector.process_pending()
            async with asyncio.timeout(3):
                await service.wait(shared.task_id)
            assert service.status(shared.task_id)['status'] == 'completed'
            assert service.status(hidden.task_id)['status'] == 'paused'
            assert receive(2, '确认操作 1-1').status == 'duplicate'
            await service.shutdown()
    asyncio.run(run())
