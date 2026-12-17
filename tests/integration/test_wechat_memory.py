import asyncio
from test_wechat_api import (TencentReplay,RuntimeService,RuntimeStore,Store,LocalModel,create_app,ContextBudget,AsyncClient,ASGITransport,AUTH,PREFIX)
def test_wechat_channel_memory(tmp_path):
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
            return f'日常回复 {len(prompts)}' + (' mobile-marker' if 'mobile-marker' in prompt else '') + (' general-marker' if 'general-marker' in prompt else '')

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
            route='/daily-chat/memories/wechat'
            for k,scope in [('general','global'),('mobile','channel:wechat'),('private','private')]:
                (await client.post('/memories',json=dict(key=k,scope=scope,text=k+'-marker',kind='user'))).raise_for_status()
            (await client.put('/daily-chat/memories/sharing',json={'enabled':True})).raise_for_status()
            async def check(n,g,w):
                replay.receive(n,'测试消息'+str(n))
                await replay.wait_for_replies(n)
                assert ('general-marker' in prompts[-1])==g
                assert ('mobile-marker' in prompts[-1])==w
                assert 'private-marker' not in prompts[-1]
            async def grant(mode):
                data=(await client.get(route)).raise_for_status().json()
                body=dict(mode=mode,epoch=data['epoch'],expected_identity=data['memory_identity'])
                (await client.put(route,json=body)).raise_for_status()
                return body
            await check(2,False,False)
            await grant('channel')
            await check(3,False,True)
            stale=await grant('combined')
            await check(4,True,True)
            (await client.put(route,json={'mode':'off'})).raise_for_status()
            await check(5,False,False)
            assert '日常回复 1' in prompts[-1]
            assert records.last_recall() is None
            from personal_ai.personalization.memory import Memory
            assert Memory(records.store).personal_details(1)[0]['sent'] == 0
            await grant('channel')
            (await client.delete(share)).raise_for_status()
            (await client.put(share)).raise_for_status()
            assert (await client.put(route,json=stale)).status_code==409
            await check(6,False,False)
            await service.shutdown()
    asyncio.run(run())

def test_proactive_no_desktop_memory(tmp_path):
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
            (await client.post('/memories',json=dict(key='personal',scope='global',text='private-marker',kind='user'))).raise_for_status()
            (await client.put('/daily-chat/memories/sharing',json={'enabled':True})).raise_for_status()
            (await client.post(f'{PREFIX}/binding')).raise_for_status()
            (await client.post(f'{PREFIX}/binding/poll', json={'pin': '123456'})).raise_for_status()
            async with asyncio.timeout(4):
                while len(replay.sent) < 3:
                    await asyncio.sleep(0.05)
            texts = [row['item_list'][0]['text_item']['text'] for row in replay.sent]
            assert 'private-marker' not in prompts[-1]
            assert '[主动聊天]\n日常模型回放' in texts
            assert '微信主动聊天测试标记' in prompts[-1] and '电脑总会话私有标记' not in prompts[-1]
            assert (await client.get('/proactive-chat/session')).json()['id'] is not None

    asyncio.run(run())
